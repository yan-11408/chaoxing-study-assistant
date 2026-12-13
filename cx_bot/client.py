from __future__ import annotations

import base64
import hashlib
import json
import random
import re
import threading
import time
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from Crypto.Cipher import AES

from .config import COOKIES_PATH, QR_IMAGE_PATH, atomic_write_text, ensure_dirs, load_config
from .logger import get_logger

DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
LOGIN_AES_KEY = b"u2oh6Vu^HWe4_AES"


class LoginExpiredError(RuntimeError):
    """会话过期或需要重新登录。"""


class RiskControlError(RuntimeError):
    """触发平台风控或功能不可用，调用方应暂停任务。"""


class NotFoundError(RuntimeError):
    """资源不存在或已下架。"""


class QRTimeoutError(RuntimeError):
    """二维码已过期。"""


class RequestError(RuntimeError):
    def __init__(self, message: str, status_code: Optional[int] = None, url: Optional[str] = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.url = url


def _aes_pkcs7_b64(plain: str, key: bytes = LOGIN_AES_KEY) -> str:
    data = plain.encode("utf-8")
    pad_len = 16 - len(data) % 16
    data += bytes([pad_len]) * pad_len
    cipher = AES.new(key, AES.MODE_CBC, iv=key)
    return base64.b64encode(cipher.encrypt(data)).decode("ascii")


def _safe_host(url: str, default: str = "https://mooc1.chaoxing.com") -> str:
    parsed = urlparse(url)
    if parsed.scheme in ("http", "https") and parsed.netloc.endswith("chaoxing.com"):
        return f"{parsed.scheme}://{parsed.netloc}"
    return default


class ChaoxingClient:
    """学习通网页端 HTTP 协议客户端，仅使用当前用户主动授权的会话。"""

    def __init__(self, config: Optional[Dict[str, Any]] = None, console: bool = False) -> None:
        ensure_dirs()
        self.cfg = config or load_config()
        self.logger = get_logger()
        self.console = console
        self.session = requests.Session()
        self.session.trust_env = True
        self.timeout = int(self.cfg.get("request_timeout", 20))
        self.retry_times = int(self.cfg.get("retry_times", 3))
        self._state_lock = threading.RLock()
        self._request_lock = threading.RLock()
        self._last_request_at = 0.0
        self.uid: Optional[int] = None
        self.name: Optional[str] = None
        self.fid: Optional[int] = None
        self.school: Optional[str] = None
        self._restore_session()

    def update_config(self, config: Dict[str, Any]) -> None:
        """实时同步最新配置，避免面板修改课程或超时参数后仍沿用旧快照。"""
        with self._state_lock:
            self.cfg = dict(config)
            self.timeout = int(self.cfg.get("request_timeout", 20))
            self.retry_times = int(self.cfg.get("retry_times", 4))

    def clear_session(self) -> None:
        """清空内存中的登录态与 Cookie。"""
        with self._state_lock:
            with self._request_lock:
                self.session.cookies.clear()
            self.uid = None
            self.name = None
            self.fid = None
            self.school = None

    # ---------- 基础请求与登录 ----------

    @staticmethod
    def _default_headers() -> Dict[str, str]:
        return {
            "User-Agent": DESKTOP_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Connection": "keep-alive",
            "Upgrade-Insecure-Requests": "1",
        }

    def _restore_session(self) -> None:
        if not COOKIES_PATH.exists():
            return
        try:
            payload = json.loads(COOKIES_PATH.read_text(encoding="utf-8"))
            cookie_list = payload.get("cookies", []) if isinstance(payload, dict) else []
            for item in cookie_list:
                kwargs: Dict[str, Any] = {
                    "name": item["name"],
                    "value": item["value"],
                    "path": item.get("path", "/"),
                }
                if item.get("domain"):
                    kwargs["domain"] = item["domain"]
                self.session.cookies.set(**kwargs)
            if isinstance(payload, dict):
                self.uid = payload.get("uid") or self.uid
                self.name = payload.get("name") or self.name
        except Exception as exc:
            self.logger.warning("读取本地会话失败：%s", exc)

    def save_cookies(self) -> None:
        with self._state_lock:
            payload = {
                "saved_at": int(time.time()),
                "uid": self.uid,
                "name": self.name,
                "cookies": [
                    {
                        "name": c.name,
                        "value": c.value,
                        "domain": c.domain,
                        "path": c.path,
                    }
                    for c in self.session.cookies
                ],
            }
            atomic_write_text(COOKIES_PATH, json.dumps(payload, ensure_ascii=False, indent=2))

    def is_login(self) -> bool:
        """校验网页会话，并保存 Cookie。

        旧版示例中的 /account/name 当前会重定向到 passport404，不能把它
        当成唯一的登录校验。登录 Cookie 中的 _uid/UID 与扫码返回的 uid
        是同一账号标识；再访问 i.chaoxing.com 校验未跳转到登录页并建立完整会话。
        """
        try:
            cookie_uid = (
                self.session.cookies.get("_uid")
                or self.session.cookies.get("UID")
                or self.session.cookies.get("uid")
            )
            if not self.uid and cookie_uid:
                try:
                    self.uid = int(str(cookie_uid).strip())
                except (TypeError, ValueError):
                    self.uid = None
            if not self.uid:
                return False

            # 这些请求同时让服务端设置课程域所需的会话 Cookie；
            # 若明确重定向到登录页，则判定会话已失效，不再误报已登录。
            redirected_to_login = 0
            verified_ok = False
            for url in (
                "https://i.chaoxing.com/",
                "https://i.mooc.chaoxing.com/space/index",
            ):
                try:
                    resp = self.get(url, referer="https://passport2.chaoxing.com/login", retries=1)
                    if "passport2.chaoxing.com/login" in resp.url or 'id="loginForm"' in resp.text:
                        redirected_to_login += 1
                    else:
                        verified_ok = True
                except LoginExpiredError:
                    redirected_to_login += 1
                except Exception:
                    pass
            if not verified_ok and redirected_to_login > 0:
                self.uid = None
                return False
            self.save_cookies()
            return True
        except Exception as exc:
            self.logger.warning("登录会话校验失败：%s", exc)
            return False

    def login_password(self, phone: str, password: str) -> Dict[str, Any]:
        """网页端手机号密码登录，密码只经官方 AES 规则加密后提交。"""
        phone, password = phone.strip(), password
        if not phone or not password:
            return {"status": False, "mes": "请输入手机号和密码。"}
        self.clear_session()
        self.session.headers.update(self._default_headers())
        login_url = "https://passport2.chaoxing.com/login?fid=&newversion=true&refer=https%3A%2F%2Fi.chaoxing.com"
        html = self.get(login_url).text
        soup = BeautifulSoup(html, "html.parser")
        form: Dict[str, str] = {}
        for key in ("t", "fid", "refer", "forbidotherlogin", "doubleFactorLogin", "independentId", "independentNameId"):
            tag = soup.select_one(f"#{key}")
            form[key] = (tag.get("value", "") if tag else "") or ""
        if form.get("t", "true") == "true":
            phone = _aes_pkcs7_b64(phone)
            password = _aes_pkcs7_b64(password)
        data = {
            "fid": form.get("fid") or "-1",
            "uname": phone,
            "password": password,
            "refer": form.get("refer") or "https://i.chaoxing.com",
            "t": form.get("t") or "true",
            "forbidotherlogin": form.get("forbidotherlogin") or "0",
            "validate": "",
            "doubleFactorLogin": form.get("doubleFactorLogin") or "0",
            "independentId": form.get("independentId") or "0",
            "independentNameId": form.get("independentNameId") or "0",
        }
        result = self.post_json(
            "https://passport2.chaoxing.com/fanyalogin",
            data=data,
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Referer": login_url,
                "Origin": "https://passport2.chaoxing.com",
            },
        )
        if result.get("status"):
            self.get("https://i.chaoxing.com/", referer=login_url)
            if self.is_login():
                self.logger.info("账号登录成功。")
                return {"status": True, "uid": self.uid, "name": self.name}
            return {"status": False, "mes": "登录后未取得账号信息，请重新尝试。"}
        message = result.get("mes") or result.get("message") or result.get("msg") or "登录失败，请检查账号密码。"
        if result.get("needVcode") or result.get("vcode"):
            message += " 网页要求验证码，请改用扫码登录。"
        return {"status": False, "mes": message}

    def get_qr_code(self) -> Dict[str, Any]:
        """申请官方扫码登录二维码并保存为本地图片。"""
        self.clear_session()
        self.session.headers.update(self._default_headers())
        login_url = "https://passport2.chaoxing.com/login?fid=&newversion=true&refer=https%3A%2F%2Fi.chaoxing.com"
        html = self.get(login_url).text
        soup = BeautifulSoup(html, "html.parser")

        def value_of(element_id: str, default: str = "") -> str:
            tag = soup.select_one(f"#{element_id}")
            return (tag.get("value", default) if tag else default) or default

        uuid = value_of("uuid")
        enc = value_of("enc")
        if not uuid or not enc:
            raise RequestError("未取得登录二维码参数，请重试。")
        qr_url = f"https://passport2.chaoxing.com/createqr?uuid={uuid}&fid=-1"
        resp = self.get(qr_url, referer=login_url, binary=True)
        if not resp.content or len(resp.content) < 300:
            raise RequestError("二维码图片为空，请重试。")
        QR_IMAGE_PATH.write_bytes(resp.content)
        return {
            "status": True,
            "uuid": uuid,
            "enc": enc,
            "image_url": "/api/qr-image?t=" + str(int(time.time() * 1000)),
            "expires_in": 150,
            "qr_fields": {
                key: value_of(key, "0")
                for key in ("doubleFactorLogin", "forbidotherlogin", "fid", "refer")
            },
        }

    def check_qr_code(self, uuid: str, enc: str, fields: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        fields = fields or {}
        data = {
            "uuid": uuid,
            "enc": enc,
            "doubleFactorLogin": fields.get("doubleFactorLogin", "0"),
            "forbidotherlogin": fields.get("forbidotherlogin", "0"),
        }
        result = self.post_json(
            "https://passport2.chaoxing.com/getauthstatus/v2",
            data=data,
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Referer": "https://passport2.chaoxing.com/login",
                "Origin": "https://passport2.chaoxing.com",
            },
        )
        # type=4 表示手机已扫码、等待手机端确认；type=2 表示二维码失效；
        # type=6/7 表示取消或异常。原实现把这些状态全部当作普通失败，前端
        # 只显示“未登录”，看起来像扫码没有反应。
        if result.get("status"):
            # 扫码接口本身会返回 uid；始终以本次扫码返回的新 uid 覆盖，避免切号时残留旧 uid。
            if result.get("uid"):
                try:
                    self.uid = int(result["uid"])
                except (TypeError, ValueError):
                    pass
            if not self.is_login():
                raise LoginExpiredError("扫码成功但未取得登录 Cookie，请重新获取二维码后再试。")
            self.logger.info("扫码登录成功，uid=%s。", self.uid)
            result = {**result, "uid": self.uid, "name": self.name, "phase": "success"}
        else:
            qr_type = str(result.get("type", ""))
            phase_map = {
                "2": "expired",
                "3": "waiting_scan",
                "4": "waiting_confirm",
                "6": "cancelled",
                "7": "error",
            }
            result["phase"] = phase_map.get(qr_type, "waiting_scan")
            result["message"] = {
                "2": "二维码已失效，请重新获取。",
                "3": "二维码有效，请使用学习通 App 扫码。",
                "4": "已扫码，请在手机学习通上确认登录。",
                "6": "手机端取消了登录，请重新扫码。",
                "7": result.get("mes") or "扫码登录异常，请重新获取二维码。",
            }.get(qr_type, result.get("mes") or "等待扫码。")
        return result

    # ---------- 请求封装 ----------

    def _request(
        self,
        method: str,
        url: str,
        *,
        data: Optional[Any] = None,
        json_data: Optional[Any] = None,
        headers: Optional[Dict[str, str]] = None,
        params: Optional[Dict[str, Any]] = None,
        referer: Optional[str] = None,
        binary: bool = False,
        retries: Optional[int] = None,
    ) -> requests.Response:
        retries = self.retry_times if retries is None else max(1, retries)
        merged_headers = self._default_headers()
        merged_headers["Accept"] = "*/*" if binary else "application/json, text/javascript, */*; q=0.01"
        if referer:
            merged_headers["Referer"] = referer
        if headers:
            merged_headers.update(headers)
        last_exc: Optional[Exception] = None
        for attempt in range(retries):
            try:
                # 串行化共享 requests.Session 访问与轻量请求节流，避免多线程并发关闭连接池。
                with self._request_lock:
                    elapsed = time.monotonic() - self._last_request_at
                    if elapsed < 0.12:
                        time.sleep(0.12 - elapsed)
                    self._last_request_at = time.monotonic()
                    resp = self.session.request(
                        method,
                        url,
                        params=params,
                        data=data,
                        json=json_data,
                        headers=merged_headers,
                        timeout=self.timeout,
                        allow_redirects=True,
                    )
                if resp.status_code == 401:
                    raise LoginExpiredError(f"登录会话已失效（HTTP 401）：{url}")
                if resp.status_code in (429, 403) and attempt < retries - 1:
                    time.sleep(2.0 + attempt * 2 + random.random())
                    continue
                if resp.status_code >= 500 and attempt < retries - 1:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                if resp.status_code == 404:
                    raise NotFoundError(f"资源不存在（404）：{url}")
                if resp.status_code in (403, 429):
                    raise RiskControlError(f"请求被拒绝（HTTP {resp.status_code}）：{url}")
                resp.raise_for_status()
                return resp
            except (LoginExpiredError, NotFoundError, RiskControlError):
                raise
            except Exception as exc:
                last_exc = exc
                # 连接被远端重置（如 10054）时在锁内关闭失效连接池，保留 Cookie，指数退避重试
                with self._request_lock:
                    try:
                        self.session.close()
                    except Exception:
                        pass
                if attempt < retries - 1:
                    time.sleep(min(15.0, 1.5 * (2 ** attempt)))
        raise RequestError(f"请求失败：{method} {url}；{last_exc}", url=url)

    def get(self, url: str, *, referer: Optional[str] = None, headers: Optional[Dict[str, str]] = None,
            params: Optional[Dict[str, Any]] = None, binary: bool = False, retries: Optional[int] = None) -> requests.Response:
        merged = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8"}
        if headers:
            merged.update(headers)
        return self._request("GET", url, referer=referer, headers=merged, params=params, binary=binary, retries=retries)

    def get_json(self, url: str, *, referer: Optional[str] = None, headers: Optional[Dict[str, str]] = None,
                 params: Optional[Dict[str, Any]] = None, retries: Optional[int] = None) -> Dict[str, Any]:
        resp = self._request("GET", url, referer=referer, headers=headers, params=params, retries=retries)
        return self.parse_json(resp)

    def post(self, url: str, *, data: Optional[Any] = None, referer: Optional[str] = None,
             headers: Optional[Dict[str, str]] = None, retries: Optional[int] = None) -> requests.Response:
        return self._request("POST", url, data=data, referer=referer, headers=headers, retries=retries)

    def post_json(self, url: str, *, data: Optional[Any] = None, referer: Optional[str] = None,
                  headers: Optional[Dict[str, str]] = None, retries: Optional[int] = None) -> Dict[str, Any]:
        resp = self._request("POST", url, data=data, referer=referer, headers=headers, retries=retries)
        return self.parse_json(resp)

    @staticmethod
    def parse_json(resp: requests.Response) -> Dict[str, Any]:
        text = resp.text.strip()
        try:
            data = resp.json()
        except Exception:
            # 少量页面返回 JavaScript 变量或 JSONP。
            match = re.search(r"=\s*(\{.*\})\s*;?\s*$", text, re.S)
            callback = re.search(r"^[^(]+\((\{.*\})\)\s*;?$", text, re.S)
            if match or callback:
                try:
                    data = json.loads((match or callback).group(1))
                except Exception as exc:
                    raise RequestError(f"响应不是有效 JSON：{text[:160]}") from exc
            else:
                if "passport2.chaoxing.com/login" in text or "<title>登录" in text:
                    raise LoginExpiredError("登录会话已失效，请重新登录。")
                raise RequestError(f"响应不是 JSON（HTTP {resp.status_code}）：{text[:160]}")
        if not isinstance(data, dict):
            return {"status": True, "data": data}
        return data

    # ---------- 课程与章节 ----------

    def get_course_list(self) -> list[Dict[str, Any]]:
        """从官方我的课程页解析课程，不操作无关课程。"""
        # 旧版入口 i.chaoxing.com 会返回完整课程列表；新版 mooc2-ans 作为兜底。
        urls = [
            "https://i.chaoxing.com/base/courses",
            "https://i.chaoxing.com/visit/courses",
            "https://mooc2-ans.chaoxing.com/mooc2-ans/visit/courses",
            "https://mooc1.chaoxing.com/visit/courses",
            "https://i.mooc.chaoxing.com/space/index",
        ]
        resp: Optional[requests.Response] = None
        last_error: Optional[Exception] = None
        for url in urls:
            try:
                candidate = self.get(url, referer="https://i.chaoxing.com/")
                if "passport2.chaoxing.com/login" in candidate.url or "id=\"loginForm\"" in candidate.text:
                    raise LoginExpiredError("登录会话已失效，请重新登录。")
                if "studentcourse" in candidate.text or "courseid" in candidate.text:
                    resp = candidate
                    break
                if resp is None:
                    resp = candidate
            except LoginExpiredError:
                raise
            except Exception as exc:
                last_error = exc
        if resp is None:
            raise RequestError(f"课程列表读取失败：{last_error}")
        text = resp.text
        if "passport2.chaoxing.com/login" in resp.url or "id=\"loginForm\"" in text:
            raise LoginExpiredError("登录会话已失效，请重新登录。")
        soup = BeautifulSoup(text, "html.parser")
        courses: list[Dict[str, Any]] = []
        seen: set[Tuple[str, str]] = set()

        for a in soup.select('a[href]'):
            href = a.get("href", "")
            # 当前账号的课程页使用 /visit/stucoursemiddle，旧版才使用
            # /mycourse/studentcourse；两种入口都必须识别。
            if not any(path in href for path in ("mycourse/studentcourse", "visit/stucoursemiddle")):
                continue
            params = self._parse_query(href)
            course_id = params.get("courseid", "")
            clazz_id = params.get("clazzid", "")
            cpi = params.get("cpi", "")
            if not course_id or not clazz_id:
                continue
            container = a.find_parent(class_=re.compile("course|list|item|card")) or a
            title = ""
            # 优先使用课程链接自身的 title/文本，避免父容器里多个链接串名。
            if "coursename" in " ".join(a.get("class", [])).lower():
                title = a.get("title", "").strip() or a.get_text(" ", strip=True)
            if not title:
                for selector in (".course-name", ".courseName", ".title", "h3", "h4"):
                    tag = container.select_one(selector)
                    if tag:
                        title = tag.get("title", "").strip() or tag.get_text(" ", strip=True)
                        break
            if not title:
                title = a.get("title", "").strip() or a.get_text(" ", strip=True)
            title = re.sub(r"\s+", " ", title).strip()
            if len(title) > 120:
                title = a.get("title", "").strip() or title[:120]
            key = (course_id, clazz_id)
            if key not in seen:
                seen.add(key)
                courses.append({
                    "course_id": course_id,
                    "clazz_id": clazz_id,
                    "cpi": cpi,
                    "course_name": title or f"课程 {course_id}",
                    "url": urljoin(resp.url, href),
                })

        # 部分课程卡片的名称链接与课程 ID 分开渲染，直接按 li.courseItem
        # 读取 hidden courseId/classId，再取其中的 courseName。
        if not courses:
            for item in soup.select("li.courseItem, .courseItem"):
                course_tag = item.select_one('input[name="courseId"], input[name="courseid"]')
                class_tag = item.select_one('input[name="classId"], input[name="clazzid"]')
                link = item.select_one('a[href*="stucoursemiddle"], a[href*="studentcourse"]')
                if not link:
                    continue
                params = self._parse_query(link.get("href", ""))
                course_id = (course_tag.get("value", "") if course_tag else "") or params.get("courseid", "")
                clazz_id = (class_tag.get("value", "") if class_tag else "") or params.get("clazzid", "")
                if not course_id or not clazz_id or (course_id, clazz_id) in seen:
                    continue
                name_tag = item.select_one(".courseName, .course-name")
                title = (name_tag.get("title", "") or name_tag.get_text(" ", strip=True)) if name_tag else ""
                seen.add((course_id, clazz_id))
                courses.append({
                    "course_id": course_id,
                    "clazz_id": clazz_id,
                    "cpi": params.get("cpi", ""),
                    "course_name": title or f"课程 {course_id}",
                    "url": urljoin(resp.url, link.get("href", "")),
                })

        if not courses:
            # 新版页面可能使用 JSON 初始化数据，按 studentcourse URL 做兜底提取。
            pattern = re.compile(
                r"mycourse/studentcourse\?(?:[^\"'<>\s]*?courseid[=:](\d+)[^\"'<>\s]*?clazzid[=:](\d+)[^\"'<>\s]*)"
            )
            for m in pattern.finditer(text):
                course_id, clazz_id = m.group(1), m.group(2)
                if (course_id, clazz_id) not in seen:
                    seen.add((course_id, clazz_id))
                    courses.append({
                        "course_id": course_id,
                        "clazz_id": clazz_id,
                        "cpi": "",
                        "course_name": f"课程 {course_id}",
                        "url": f"https://mooc1.chaoxing.com/mycourse/studentcourse?courseid={course_id}&clazzid={clazz_id}",
                    })
        self.logger.info("共读取到 %d 门课程。", len(courses))
        return courses

    def choose_target_course(self) -> Dict[str, Any]:
        courses = self.get_course_list()
        if not courses:
            raise RequestError("未读取到课程，请确认当前账号的课程列表。")
        locked_course = str(self.cfg.get("locked_course_id", "")).strip()
        locked_clazz = str(self.cfg.get("locked_clazz_id", "")).strip()
        if locked_course:
            for c in courses:
                if str(c["course_id"]) == locked_course and (not locked_clazz or str(c["clazz_id"]) == locked_clazz):
                    return c
            raise RequestError("配置中锁定的目标课程不在当前账号课程列表内。")

        keywords = [str(k).strip() for k in self.cfg.get("target_course_keywords", []) if str(k).strip()]
        for keyword in keywords:
            matches = [c for c in courses if keyword.lower() in c.get("course_name", "").lower()]
            if matches:
                selected = matches[0]
                self.logger.info("已锁定目标课程：%s", selected["course_name"])
                return selected
        names = "、".join(c["course_name"] for c in courses[:20])
        if not keywords:
            raise RequestError(f"尚未锁定目标课程或设置课程关键词。请先在控制面板选择课程。当前课程：{names}")
        raise RequestError(f"课程列表中没有匹配“{keywords[0]}”的课程。当前课程：{names}")

    @staticmethod
    def _parse_query(url: str) -> Dict[str, str]:
        from urllib.parse import parse_qs
        query = parse_qs(urlparse(url).query)
        result = {k: v[0] for k, v in query.items() if v}
        # 兼容 data 属性中仅写参数片段的情况。
        if not result and ("courseid=" in url or "clazzid=" in url):
            result = {k: v[0] for k, v in parse_qs(url.lstrip("?")).items() if v}
        return result

    def get_chapter_list(self, course_id: str, clazz_id: str, cpi: str = "") -> list[Dict[str, Any]]:
        """读取课程章节任务点目录。

        学习通当前网页端主要使用 mooc2-ans 的 studentcourse 页面，再通过
        /mooc2-ans/mycourse/studentcourseAjax 或 /mooc-ans/mycourse/studentcourseAjax
        获取章节片段；不同课程会落到不同域名，因此这里做双域名兜底。
        """
        if not cpi:
            cpi = str(self.uid or self.session.cookies.get("_uid", ""))
        referer = (
            f"https://mooc2-ans.chaoxing.com/mycourse/studentcourse?courseid={course_id}&clazzid={clazz_id}&cpi={cpi}"
        )
        candidate_urls = [
            # 当前课程实际入口：先由 stucoursemiddle 换取 enc，再自动跳转到
            # studentcourse，该页面直接包含 studentstudy 章节链接。
            (
                "https://mooc1.chaoxing.com/visit/stucoursemiddle"
                f"?courseid={course_id}&clazzid={clazz_id}&cpi={cpi}&vc=1"
            ),
            (
                "https://mooc1.chaoxing.com/mooc-ans/mycourse/studentcourse"
                f"?courseId={course_id}&clazzid={clazz_id}&cpi={cpi}&ut=s"
            ),
            (
                "https://mooc2-ans.chaoxing.com/mooc2-ans/mycourse/studentcourseAjax"
                f"?courseid={course_id}&clazzid={clazz_id}&cpi={cpi}&ut=s&pageHeader=0"
            ),
            (
                "https://mooc1.chaoxing.com/mooc-ans/mycourse/studentcourseAjax"
                f"?courseid={course_id}&clazzid={clazz_id}&cpi={cpi}&ut=s&pageHeader=0"
            ),
        ]
        last_error: Optional[Exception] = None
        resp: Optional[requests.Response] = None
        for url in candidate_urls:
            try:
                candidate = self.get(url, referer=referer, headers={"X-Requested-With": "XMLHttpRequest"})
                if "passport2.chaoxing.com/login" in candidate.url or "id=\"loginForm\"" in candidate.text:
                    raise LoginExpiredError("登录会话已失效，请重新登录。")
                # 有效章节页通常包含 knowledge/cards、chapterId 或 knowledgeid。
                if any(x in candidate.text for x in ("knowledge/cards", "chapterId", "chapterid", "knowledgeid", "AttachmentSetting")):
                    resp = candidate
                    break
                if resp is None:
                    resp = candidate
            except LoginExpiredError:
                raise
            except Exception as exc:
                last_error = exc
        if resp is None:
            raise RequestError(f"章节列表读取失败：{last_error}")
        soup = BeautifulSoup(resp.text, "html.parser")
        chapters: list[Dict[str, Any]] = []
        seen: set[str] = set()

        def add_chapter(kid: str, title: str = "") -> None:
            kid = str(kid).strip()
            if not kid or not re.fullmatch(r"\d{2,}", kid) or kid in seen:
                return
            title = re.sub(r"\s+", " ", title or "").strip()[:180]
            seen.add(kid)
            chapters.append({"knowledge_id": kid, "chapter_title": title or f"章节 {kid}"})

        # 1) 当前账号实际章节链接：/mycourse/studentstudy?chapterId=...。
        # 每个链接就是一个小节，保留 aria-label 作为准确标题，同时携带 enc。
        for a in soup.select('a[href*="studentstudy"]'):
            href = a.get("href", "")
            params = self._parse_query(href)
            kid = params.get("chapterid") or params.get("chapterId") or ""
            title = a.get("aria-label") or a.get("title") or a.get_text(" ", strip=True)
            before = len(chapters)
            add_chapter(kid, title)
            if len(chapters) > before:
                chapters[-1]["url"] = urljoin(resp.url, href)
                chapters[-1]["enc"] = params.get("enc", "")

        # 2) 目录树节点：新版通常为 li/div 上的 chapterid/chapterId 属性。
        for tag in soup.select("[chapterid], [chapterId], [data-chapterid], [data-knowledgeid], [knowledgeid], [id^='chapter']"):
            kid = (
                tag.get("chapterid") or tag.get("chapterId") or tag.get("data-chapterid")
                or tag.get("data-knowledgeid") or tag.get("knowledgeid") or ""
            )
            if not kid:
                m = re.search(r"(?:chapter|knowledge)[_-]?(\d+)", tag.get("id", ""), re.I)
                kid = m.group(1) if m else ""
            title_tag = tag.select_one(".chapterName, .catalog_name, .catalog_title, .title, h3, h2, .chapter-title")
            title = title_tag.get_text(" ", strip=True) if title_tag else tag.get_text(" ", strip=True)
            add_chapter(kid, title)

        # 2) 直接解析 knowledge/cards 链接，链接里 knowledgeid 即章节 ID。
        for a in soup.select("a[href], iframe[src], [data-url], [data-href]"):
            link = a.get("href") or a.get("src") or a.get("data-url") or a.get("data-href") or ""
            if "knowledge/cards" not in link and "knowledgeid" not in link:
                continue
            params = self._parse_query(link)
            kid = params.get("knowledgeid") or params.get("chapterid") or params.get("chapterId") or ""
            add_chapter(kid, a.get_text(" ", strip=True))

        # 3) 仅当结构化解析未找到章节时，对原始 HTML/JS 做兜底扫描，避免混入脚本中的无关 ID。
        if not chapters:
            for m in re.finditer(r"(?:knowledgeid|chapterid|chapterId)[=:'\"\s]+(\d{2,})", resp.text, re.I):
                add_chapter(m.group(1))
        self.logger.info("章节目录共 %d 个章节。", len(chapters))
        return chapters

    def get_chapter_cards(self, course_id: str, clazz_id: str, knowledge_id: str, cpi: str = "", page: int = 0) -> Dict[str, Any]:
        """加载一个章节的 AttachmentSetting 卡片。

        真实页面里 mArg 是一个完整 JSON，包含 defaults/attachments；不能按普通 HTML
        标签猜测任务点，否则容易漏掉视频、文档和章节测验。
        """
        cpi = cpi or str(self.uid or self.session.cookies.get("_uid", ""))
        referer = (
            f"https://mooc2-ans.chaoxing.com/mycourse/studentcourse?courseid={course_id}&clazzid={clazz_id}&cpi={cpi}"
        )
        # mooc1 是旧版入口，mooc2-ans 是新版入口；两者路径相同，响应可能不同。
        urls = [
            (
                f"https://mooc1.chaoxing.com/mooc-ans/knowledge/cards?clazzid={clazz_id}"
                f"&courseid={course_id}&knowledgeid={knowledge_id}&num={page}&isPhone=0&control=true&cpi={cpi}"
            ),
            (
                f"https://mooc2-ans.chaoxing.com/mooc2-ans/knowledge/cards?clazzid={clazz_id}"
                f"&courseid={course_id}&knowledgeid={knowledge_id}&num={page}&isPhone=0&control=true&cpi={cpi}"
            ),
        ]
        resp: Optional[requests.Response] = None
        last_error: Optional[Exception] = None
        for url in urls:
            try:
                candidate = self.get(url, referer=referer, headers={"X-Requested-With": "XMLHttpRequest"})
                if "passport2.chaoxing.com/login" in candidate.url or "id=\"loginForm\"" in candidate.text:
                    raise LoginExpiredError("登录会话已失效，请重新登录。")
                if "mArg" in candidate.text or "AttachmentSetting" in candidate.text:
                    resp = candidate
                    break
                if resp is None:
                    resp = candidate
            except LoginExpiredError:
                raise
            except Exception as exc:
                last_error = exc
        if resp is None:
            raise RequestError(f"章节卡片读取失败：{last_error}")
        if "附件为空" in resp.text or ("mArg" not in resp.text and "AttachmentSetting" not in resp.text):
            return {"cards": [], "raw": resp.text, "empty": True}

        # 官方页面以 mArg=JSON; 初始化；部分卡片会以 mArg0 等形式拼接。
        # JSON 内部也可能出现字符串/嵌套对象，优先使用平衡括号，避免非贪婪正则截断。
        payloads: list[Dict[str, Any]] = []
        starts = [m.end() for m in re.finditer(r"\bmArg\w*\s*=\s*", resp.text)]
        for start in starts:
            raw = self._balanced_json(resp.text, start)
            if not raw:
                continue
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    payloads.append(obj)
            except Exception:
                continue
        if not payloads:
            # 对个别经过 HTML 转义的页面，先还原再解析。
            unescaped = resp.text.replace("&quot;", '"').replace("&#39;", "'").replace("&amp;", "&")
            for start in [m.end() for m in re.finditer(r"\bmArg\w*\s*=\s*", unescaped)]:
                raw = self._balanced_json(unescaped, start)
                if raw:
                    try:
                        obj = json.loads(raw)
                        if isinstance(obj, dict):
                            payloads.append(obj)
                    except Exception:
                        pass

        cards: list[Dict[str, Any]] = []
        for obj in payloads:
            defaults = obj.get("defaults") or {}
            attachments = obj.get("attachments") or []
            if not defaults and not attachments:
                continue
            for attachment in attachments:
                if not isinstance(attachment, dict):
                    continue
                item = dict(attachment)
                item["defaults"] = defaults
                item["knowledge_id"] = str(item.get("knowledgeid") or defaults.get("knowledgeid") or knowledge_id)
                # 归一化部分字段，后续处理器只读这些字段。
                prop = item.get("property") or {}
                if isinstance(prop, dict):
                    item.setdefault("objectid", prop.get("objectid") or prop.get("objectId"))
                    # 新版卡片不在 property.duration 中给时长，而是使用
                    # attachment.attDuration（秒）。历史进度 playTime/headOffset
                    # 为毫秒。此前 duration=None 导致上报 duration=0。
                    item["duration"] = (
                        prop.get("duration") or item.get("attDuration") or item.get("duration") or 0
                    )
                    item["play_time_sec"] = int(float(item.get("playTime") or item.get("headOffset") or 0) / 1000)
                    # 注意：dtoken 必须由 /ananas/status/{objectId} 返回（32位 hex），
                    # 绝不能把 26 位数字 mid 填进 dtoken，否则 multimedia/log 会直接报 404。
                    item["dtoken"] = item.get("dtoken") or ""
                cards.append(item)
        return {"cards": cards, "raw": resp.text, "empty": not cards, "has_page": bool(payloads)}

    def ensure_video_status(self, card: Dict[str, Any]) -> Dict[str, Any]:
        """调用官方 /ananas/status/{objectId} 接口补齐真实 dtoken 与权威 duration。"""
        defaults = card.get("defaults") or {}
        prop = card.get("property") or {}
        object_id = str(prop.get("objectid") or prop.get("objectId") or card.get("objectId") or card.get("objectid") or "")
        if not object_id:
            raise RequestError("媒体卡片缺少 objectId。")
        fid = str(defaults.get("fid") or defaults.get("cFid") or self.fid or self.session.cookies.get("fid") or "")
        url = f"https://mooc1.chaoxing.com/ananas/status/{object_id}?k={fid}&flag=normal&ro=0"
        ref = "https://mooc1.chaoxing.com/ananas/modules/video/index.html?v=2024-0614-1420"
        status_data = self.get_json(url, referer=ref, headers={"X-Requested-With": "XMLHttpRequest"})
        dtoken = str(status_data.get("dtoken") or "")
        duration = int(float(status_data.get("duration") or card.get("attDuration") or card.get("duration") or 0))
        if dtoken:
            card["dtoken"] = dtoken
        if duration > 0:
            card["duration"] = duration
        card["objectid"] = object_id
        card["objectId"] = object_id
        return status_data

    @staticmethod
    def _balanced_json(text: str, start: int) -> Optional[str]:
        if start >= len(text) or text[start] != "{":
            start = text.find("{", start, start + 20)
        if start < 0:
            return None
        depth, in_str, escape = 0, False, False
        for i in range(start, min(len(text), start + 3_000_000)):
            ch = text[i]
            if in_str:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start:i + 1]
        return None

    def get_knowledge_token(self, course_id: str, clazz_id: str, referer: str) -> str:
        resp = self.get(
            f"https://mooc1.chaoxing.com/mooc-ans/api/knowledge/token?courseid={course_id}&clazzid={clazz_id}",
            referer=referer,
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        m = re.search(r"['\"]?token['\"]?\s*[:=]\s*['\"]([a-fA-F0-9]{16,64})['\"]", resp.text)
        return m.group(1) if m else resp.text.strip().strip("\"'")

    # ---------- 视频、音频与文档 ----------

    def video_progress(
        self,
        card: Dict[str, Any],
        playing_time: int,
        *,
        is_drag: int = 0,
        report_url: Optional[str] = None,
        referer: Optional[str] = None,
        video_face_capture_enc: str = "",
        rt: Optional[float] = None,
        dtype: str = "Video",
    ) -> Dict[str, Any]:
        """按网页端 multimedia/log 的 md5 校验公式提交真实观看进度。

        该接口的 enc 是由 clazzId、uid、jobid、objectId、playingTime、固定盐、
        duration、clipTime 拼接后 MD5，不能随意伪造；服务端会同时校验时长和节奏。
        """
        defaults = card.get("defaults") or {}
        prop = card.get("property") or {}
        dtoken = str(card.get("dtoken") or card.get("token") or "")
        # 若 dtoken 为空或误填为纯数字 mid，立即通过 /ananas/status/{objectId} 获取真实 dtoken
        if not dtoken or dtoken.isdigit():
            self.ensure_video_status(card)
            dtoken = str(card.get("dtoken") or "")
        course_id = str(defaults.get("courseid") or card.get("courseid") or "")
        clazz_id = str(defaults.get("clazzId") or defaults.get("clazzid") or card.get("clazzid") or "")
        knowledge_id = str(defaults.get("knowledgeid") or card.get("knowledgeid") or "")
        job_id = str(card.get("jobid") or card.get("_jobid") or prop.get("jobid") or "")
        object_id = str(prop.get("objectid") or prop.get("objectId") or card.get("objectId") or card.get("objectid") or "")
        user_id = str(defaults.get("userid") or self.uid or self.session.cookies.get("_uid", ""))
        duration = int(float(card.get("duration") or prop.get("duration") or card.get("attDuration") or 0))
        if not all((course_id, clazz_id, knowledge_id, job_id, object_id, user_id, dtoken)) or duration <= 0:
            raise RequestError("媒体任务参数或 dtoken/duration 不完整，已跳过。")
        playing_time = max(0, min(int(playing_time), duration))
        # 注意：超星原生 otherInfo 本身常携带 '&courseId=...' 参数片段，必须原样透传，严禁对 '&' 和 '=' URL 编码。
        other_info = str(card.get("otherInfo") or card.get("otherinfo") or "")
        begins = int(card.get("begins") or 0)
        ends = int(card.get("ends") or 0)
        clip_end = (duration - ends) if (0 < ends < duration) else duration
        clip_time = f"{begins}_{clip_end}"
        enc_raw = (
            f"[{clazz_id}][{user_id}][{job_id}][{object_id}]"
            f"[{playing_time * 1000}][d_yHJ!$pdA~5][{duration * 1000}][{clip_time}]"
        )
        enc = hashlib.md5(enc_raw.encode("utf-8")).hexdigest()
        raw_rt = card.get("rt", 0.9) if rt is None else rt
        try:
            rt_val = float(raw_rt)
        except (TypeError, ValueError):
            rt_val = 0.9
        base = report_url or card.get("reportUrl") or defaults.get("reportUrl") or ""
        if not base:
            cpi = str(defaults.get("cpi") or "")
            base = f"https://mooc1.chaoxing.com/mooc-ans/multimedia/log/a/{cpi}" if cpi else "https://mooc1.chaoxing.com/multimedia/log"
        elif base.startswith("/"):
            base = "https://mooc1.chaoxing.com" + base
        url_base = base.rstrip("/") + "/" + dtoken
        sep = "&" if "?" in url_base else "?"
        v_face_enc = video_face_capture_enc or str(card.get("videoFaceCaptureEnc") or "")
        att_dur = int(card.get("attDuration") or duration)
        att_dur_enc = str(card.get("attDurationEnc") or "")

        def _build_log_url(cur_rt: float) -> str:
            return (
                f"{url_base}{sep}clazzId={clazz_id}&playingTime={playing_time}&duration={duration}"
                f"&clipTime={clip_time}&objectId={object_id}&otherInfo={other_info}&jobid={job_id}"
                f"&userid={user_id}&isdrag={is_drag}&view=pc&enc={enc}&rt={cur_rt}"
                f"&videoFaceCaptureEnc={v_face_enc}&dtype={dtype}&_t={int(time.time() * 1000)}"
                f"&attDuration={att_dur}&attDurationEnc={att_dur_enc}&courseEngineInfo=false"
            )

        ref = referer or (
            "https://mooc1.chaoxing.com/ananas/modules/video/index.html?v=2024-0614-1420"
        )
        try:
            result = self.get_json(_build_log_url(rt_val), referer=ref, headers={"X-Requested-With": "XMLHttpRequest"})
        except RiskControlError:
            # 部分课程要求 rt=1.0，自动切换并刷新时间戳重试一次
            alt_rt = 1.0 if rt_val != 1.0 else 0.9
            result = self.get_json(_build_log_url(alt_rt), referer=ref, headers={"X-Requested-With": "XMLHttpRequest"})
            card["rt"] = alt_rt
        if not result.get("status", False) and "isPassed" not in result:
            raise RequestError(f"媒体进度上报未通过：{result.get('mes') or result}")
        return result

    def audio_progress(self, card: Dict[str, Any], playing_time: int, *, is_drag: int = 0, referer: Optional[str] = None) -> Dict[str, Any]:
        return self.video_progress(
            card,
            playing_time,
            is_drag=is_drag,
            referer=referer or "https://mooc1.chaoxing.com/ananas/modules/audio/index.html",
            dtype="Audio",
        )

    def document_progress(self, card: Dict[str, Any], referer: Optional[str] = None) -> Dict[str, Any]:
        defaults = card.get("defaults") or {}
        params = {
            "jobid": card.get("jobid") or card.get("_jobid") or "",
            "knowledgeid": defaults.get("knowledgeid") or card.get("knowledgeid") or "",
            "courseid": defaults.get("courseid") or "",
            "clazzid": defaults.get("clazzId") or defaults.get("clazzid") or "",
            "jtoken": card.get("jtoken") or "",
            "checkMicroTopic": "true",
            "microTopicId": card.get("microTopicId") or "",
            "courseEngineInfo": "false",
            "_dc": int(time.time() * 1000),
        }
        result = self.get_json(
            "https://mooc1.chaoxing.com/mooc-ans/job/document",
            params=params,
            referer=referer or "https://mooc1.chaoxing.com/ananas/modules/pdf/index.html",
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        if not result.get("status"):
            raise RequestError(f"文档任务未完成：{result.get('mes') or result}")
        return result

    def work_progress(self, card: Dict[str, Any], referer: Optional[str] = None) -> Dict[str, Any]:
        """提交无答题要求的网页资源任务。"""
        defaults = card.get("defaults") or {}
        params = {
            "jobid": card.get("jobid") or card.get("_jobid") or "",
            "knowledgeid": defaults.get("knowledgeid") or card.get("knowledgeid") or "",
            "courseid": defaults.get("courseid") or "",
            "clazzid": defaults.get("clazzId") or defaults.get("clazzid") or "",
            "jtoken": card.get("jtoken") or "",
        }
        return self.get_json(
            "https://mooc1.chaoxing.com/mooc-ans/job/work",
            params=params,
            referer=referer,
            headers={"X-Requested-With": "XMLHttpRequest"},
        )

    # ---------- 作业/测验 ----------

    def get_question_list(self, course_id: str, clazz_id: str, cpi: str = "", page: int = 1) -> list[Dict[str, Any]]:
        """从课程作业入口获取当前账号可作答的章节测验。

        新版课程作业列表在 mooc2-ans，旧版在 mooc1；页面可能把状态放在相邻的
        span/div 中，所以这里按整行文本判断“未交/待做/去做”，避免重复提交已批阅作业。
        """
        cpi = cpi or str(self.uid or self.session.cookies.get("_uid", ""))
        referer = f"https://mooc1.chaoxing.com/mycourse/studentcourse?courseid={course_id}&clazzid={clazz_id}&cpi={cpi}"
        urls = [
            (
                "https://mooc2-ans.chaoxing.com/mooc2-ans/work/stu-work"
                f"?courseId={course_id}&classId={clazz_id}&cpi={cpi}&ut=s&page={page}&pageSize=50"
            ),
            (
                "https://mooc1.chaoxing.com/mooc-ans/work/stu-work"
                f"?courseId={course_id}&classId={clazz_id}&cpi={cpi}&ut=s&page={page}&pageSize=50"
            ),
        ]
        resp: Optional[requests.Response] = None
        last_error: Optional[Exception] = None
        for url in urls:
            try:
                candidate = self.get(url, referer=referer)
                if "passport2.chaoxing.com/login" in candidate.url or 'id="loginForm"' in candidate.text:
                    raise LoginExpiredError("登录会话已失效，请重新登录。")
                resp = candidate
                if "workId" in candidate.text or "workid" in candidate.text or "stu-work" in candidate.text:
                    break
            except LoginExpiredError:
                raise
            except Exception as exc:
                last_error = exc
        if resp is None:
            raise RequestError(f"作业列表读取失败：{last_error}")
        soup = BeautifulSoup(resp.text, "html.parser")
        works: list[Dict[str, Any]] = []
        seen: set[str] = set()
        for tag in soup.select("a[href], li[data-workid], div[data-workid], tr"):
            href = tag.get("href", "") or ""
            work_id = str(tag.get("data-workid", "") or "")
            if not work_id:
                m = re.search(r"(?:workId|workid)=(\d+)", href)
                work_id = m.group(1) if m else ""
            if not work_id or work_id in seen:
                continue
            row = tag if tag.name in ("li", "tr") else (tag.find_parent(["li", "tr"]) or tag)
            row_text = re.sub(r"\s+", " ", row.get_text(" ", strip=True))
            # 已完成、待批阅、已批阅的作业不重复作答；没有状态文字时保守跳过。
            if not any(x in row_text for x in ("未交", "待做", "去做", "未开始", "重做")):
                continue
            params = self._parse_query(href)
            title_tag = row.select_one(".work-name, .workName, .title, h3, h4") or tag
            title = re.sub(r"\s+", " ", title_tag.get_text(" ", strip=True)).strip()
            seen.add(work_id)
            works.append({
                "work_id": work_id,
                "course_id": params.get("courseId") or params.get("courseid") or course_id,
                "clazz_id": params.get("classId") or params.get("clazzid") or clazz_id,
                "cpi": params.get("cpi") or cpi,
                "title": title or f"作业 {work_id}",
                "url": urljoin(resp.url, href) if href else "",
            })
        return works

    def get_work_detail(self, work_id: str, course_id: str, clazz_id: str, cpi: str = "", card: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """获取章节测验的网页端初始化数据。

        章节卡片的正确入口是 /mooc-ans/api/work?api=1...，需要携带卡片返回的
        enc、jobid、knowledgeid、ktoken 等参数；独立作业才使用 doHomeWorkNew。
        """
        cpi = cpi or str(self.uid or self.session.cookies.get("_uid", ""))
        referer = f"https://mooc1.chaoxing.com/mooc-ans/work/doHomeWorkNew?workId={work_id}"
        if card:
            defaults = card.get("defaults") or {}
            prop = card.get("property") or {}
            params = {
                "api": "1",
                "workId": str(card.get("schoolid") or "") + "-" + str(work_id) if card.get("schoolid") else str(work_id),
                "jobid": card.get("jobid") or card.get("_jobid") or "",
                "originJobId": card.get("_jobid") or card.get("jobid") or "",
                "needRedirect": "true",
                "skipHeader": "true",
                "knowledgeid": defaults.get("knowledgeid") or card.get("knowledgeid") or "",
                "ktoken": defaults.get("ktoken") or "",
                "cpi": defaults.get("cpi") or cpi,
                "ut": "s",
                "clazzId": defaults.get("clazzId") or defaults.get("clazzid") or clazz_id,
                "enc": card.get("enc") or "",
                "utenc": card.get("utenc") or "",
                "courseid": defaults.get("courseid") or course_id,
                "mooc2": "1" if (card.get("mooc2") or defaults.get("mooc2")) else "0",
            }
            # 去掉空值，避免服务端把空串当作无效签名。
            params = {k: v for k, v in params.items() if v not in (None, "")}
            query = "&".join(f"{k}={requests.utils.quote(str(v), safe='')}" for k, v in params.items())
            url = "https://mooc1.chaoxing.com/mooc-ans/api/work?" + query
            referer = "https://mooc1.chaoxing.com/ananas/modules/work/index.html"
            resp = self.get(url, referer=referer, headers={"X-Requested-With": "XMLHttpRequest"})
            # 该接口常返回 HTML 片段，调用方需要时可直接使用 text；能解析 JSON 时也返回。
            try:
                return self.parse_json(resp)
            except RequestError:
                return {"status": True, "html": resp.text, "url": resp.url}
        url = (
            "https://mooc1.chaoxing.com/mooc-ans/api/work"
            f"?workId={work_id}&courseId={course_id}&classId={clazz_id}&k=0&cpi={cpi}"
            f"&ut=s&enc=&userId={self.uid or ''}&needOpenEnc=1&orig=0"
        )
        return self.get_json(url, referer=referer)

    def submit_work(self, url: str, data: Dict[str, Any], referer: str) -> Dict[str, Any]:
        return self.post_json(
            url,
            data=data,
            referer=referer,
            headers={"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"},
        )
