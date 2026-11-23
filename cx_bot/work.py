from __future__ import annotations

import hashlib
import json
import re
import threading
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup

from .client import ChaoxingClient, RequestError
from .logger import get_logger

# 题型码 -> 中文标签，覆盖常见客观题；其他题型保留原文供人工处理。
QUESTION_TYPE_NAMES = {
    "0": "单选题",
    "1": "多选题",
    "2": "填空题",
    "3": "判断题",
    "4": "简答题",
    "5": "名词解释",
    "6": "论述题",
    "7": "计算题",
    "10": "完形填空",
    "11": "阅读理解",
    "14": "连线题",
    "15": "排序题",
}
TYPE_SINGLE = {"0", "单选", "单选题", "single", "single_choice"}
TYPE_MULTI = {"1", "多选", "多选题", "multiple", "multiple_choice"}
TYPE_FILL = {"2", "填空", "填空题", "fill", "blank"}
TYPE_JUDGE = {"3", "判断", "判断题", "judge", "true_false"}


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    value = value.replace("&nbsp;", " ").replace("&amp;", "&")
    value = re.sub(r"<br\s*/?>", "\n", value, flags=re.I)
    value = re.sub(r"<[^>]+>", "", value)
    value = re.sub(r"[\u00a0\u3000]", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def option_label(index: int) -> str:
    if 0 <= index < 26:
        return chr(65 + index)
    return str(index + 1)


def normalize_answer(text: str) -> str:
    text = clean_text(text)
    # 判断题同义归一化，先保留中文再统一大小写，避免 clean_text 对中文的兼容问题。
    compact = re.sub(r"^(?:正确答案|答案|参考答案|答)\s*[:：]?\s*", "", text).strip()
    upper = compact.upper()
    if compact in {"对", "正确", "是", "√"} or upper in {"TRUE", "T", "RIGHT", "Y", "YES"}:
        return "true"
    if compact in {"错", "错误", "否", "×"} or upper in {"FALSE", "F", "WRONG", "N", "NO"}:
        return "false"
    return upper


def extract_letters(text: str) -> List[str]:
    text = clean_text(text).upper()
    # 去掉“答案：”前缀
    text = re.sub(r"^(?:正确答案|答案|参考答案|答)\s*[:：]?\s*", "", text)
    found = re.findall(r"(?<![A-Z])[A-Z](?![A-Z])", text)
    # 选项字母必须在 A-Z 范围内，且不能从长英文单词里乱抓。
    if not found and re.fullmatch(r"[A-Z]{1,8}", text):
        found = list(text)
    return sorted(set(found))


class QuestionBank:
    """本地题库：命中过的答案可复用，未命中时交给外部接口或大模型。"""

    def __init__(self, db_path=None) -> None:
        import sqlite3
        from .config import BANK_DB_PATH, ensure_dirs

        ensure_dirs()
        self.db_path = db_path or BANK_DB_PATH
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS answers (
                qid TEXT PRIMARY KEY,
                qhash TEXT NOT NULL,
                question TEXT,
                qtype TEXT,
                options_json TEXT,
                answer_json TEXT,
                source TEXT,
                confidence REAL DEFAULT 0,
                updated_at INTEGER
            )
            """
        )
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_qhash ON answers(qhash)")
        self.conn.commit()

    @staticmethod
    def question_hash(question: str, qtype: str, options: List[Dict[str, Any]]) -> str:
        option_text = "|".join(f"{o.get('label','')}:{clean_text(o.get('text',''))}" for o in options)
        raw = f"{clean_text(question)}|{qtype}|{option_text}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def get(self, qid: str, question: str = "", qtype: str = "", options: Optional[List[Dict[str, Any]]] = None) -> Optional[Dict[str, Any]]:
        options = options or []
        qhash = self.question_hash(question, qtype, options)
        with self.lock:
            row = self.conn.execute("SELECT * FROM answers WHERE qid=? OR qhash=?", (str(qid), qhash)).fetchone()
            if not row:
                return None
            try:
                answer = json.loads(row["answer_json"])
            except Exception:
                return None
            return {
                "qid": row["qid"],
                "answer": answer,
                "source": f"local_bank:{row['source']}",
                "confidence": float(row["confidence"] or 0),
            }

    def save(self, qid: str, question: str, qtype: str, options: List[Dict[str, Any]], answer: Any, source: str, confidence: float = 0.8) -> None:
        import time

        qhash = self.question_hash(question, qtype, options)
        with self.lock:
            self.conn.execute(
                """
                INSERT INTO answers(qid,qhash,question,qtype,options_json,answer_json,source,confidence,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(qid) DO UPDATE SET qhash=excluded.qhash, question=excluded.question,
                    qtype=excluded.qtype, options_json=excluded.options_json, answer_json=excluded.answer_json,
                    source=excluded.source, confidence=excluded.confidence, updated_at=excluded.updated_at
                """,
                (
                    str(qid), qhash, clean_text(question), qtype,
                    json.dumps(options, ensure_ascii=False), json.dumps(answer, ensure_ascii=False),
                    source, confidence, int(time.time()),
                ),
            )
            self.conn.commit()


class AnswerSolver:
    """答题求解器：本地题库 -> 可配置通用题库接口 -> OpenAI 兼容大模型。"""

    def __init__(self, config: Dict[str, Any], bank: Optional[QuestionBank] = None) -> None:
        self.cfg = config
        self.bank = bank or QuestionBank()
        self.logger = get_logger()
        self.http = requests.Session()
        self.http.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})

    def solve(self, q: Dict[str, Any]) -> Dict[str, Any]:
        qid = str(q.get("id") or q.get("questionId") or q.get("qid") or "")
        qtype = str(q.get("type") if q.get("type") is not None else q.get("questionType", ""))
        question = clean_text(q.get("title") or q.get("question") or q.get("stem") or "")
        options = q.get("options") or []
        cached = self.bank.get(qid, question, qtype, options) if qid else None
        if cached:
            return cached

        # 1. 可配置通用题库接口
        if self.cfg.get("tiku", {}).get("enabled"):
            try:
                result = self._query_tiku(question, qtype, options)
                if result:
                    answer = self._coerce_answer(result, qtype, options)
                    if answer is not None:
                        self.bank.save(qid, question, qtype, options, answer, "tiku", 0.9)
                        return {"answer": answer, "source": "tiku", "confidence": 0.9}
            except Exception as exc:
                self.logger.warning("题库接口查询失败：%s", exc)

        # 2. 大模型兜底
        if self.cfg.get("llm", {}).get("enabled") and self.cfg.get("llm", {}).get("api_key"):
            try:
                result = self._query_llm(question, qtype, options)
                if result:
                    answer = self._coerce_answer(result.get("answer"), qtype, options)
                    if answer is not None:
                        conf = float(result.get("confidence", 0.75))
                        self.bank.save(qid, question, qtype, options, answer, "llm", conf)
                        return {"answer": answer, "source": "llm", "confidence": conf, "reason": result.get("reason", "")}
            except Exception as exc:
                self.logger.warning("大模型答题失败：%s", exc)

        return {"answer": None, "source": "unresolved", "confidence": 0.0}

    def _query_tiku(self, question: str, qtype: str, options: List[Dict[str, Any]]) -> Any:
        cfg = self.cfg.get("tiku", {})
        url = cfg.get("url", "").strip()
        if not url:
            return None
        headers = {"Content-Type": "application/json"}
        headers.update(cfg.get("headers") or {})
        token = cfg.get("token", "")
        if token:
            headers.setdefault("Authorization", f"Bearer {token}")
        payload = {
            cfg.get("question_field", "question"): question,
            cfg.get("type_field", "type"): qtype,
            cfg.get("options_field", "options"): [o.get("text", "") for o in options],
        }
        if cfg.get("method", "POST").upper() == "GET":
            resp = self.http.get(url, params=payload, headers=headers, timeout=20)
        else:
            resp = self.http.post(url, json=payload, headers=headers, timeout=20)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict):
            # 常见返回结构：{data:{answer:...}} / {answer:...} / {result:...}
            for key in ("answer", "answers", "result", "data"):
                if key in data:
                    value = data[key]
                    if isinstance(value, dict):
                        return value.get("answer") or value.get("answers") or value.get("result")
                    return value
        return data

    def _query_llm(self, question: str, qtype: str, options: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        cfg = self.cfg.get("llm", {})
        base = cfg.get("base_url", "https://api.deepseek.com/v1").rstrip("/")
        url = base + "/chat/completions"
        type_name = QUESTION_TYPE_NAMES.get(qtype, qtype or "客观题")
        opt_lines = "\n".join(f"{o.get('label', option_label(i))}. {o.get('text','')}" for i, o in enumerate(options))
        prompt = (
            "你是严谨的在线课程客观题答题器。只输出 JSON，不要 Markdown，不要额外解释。\n"
            f"题型：{type_name}\n题目：{question}\n选项：\n{opt_lines}\n"
            "返回格式：{\"answer\":\"A\"}，多选返回{\"answer\":[\"A\",\"C\"]}，"
            "判断题返回{\"answer\":true}或{\"answer\":false}，填空题返回{\"answer\":[\"空1\",\"空2\"]}。"
            "可增加 confidence（0到1）和 reason 字段。不要编造不存在的选项。"
        )
        resp = self.http.post(
            url,
            headers={"Authorization": f"Bearer {cfg['api_key']}", "Content-Type": "application/json"},
            json={
                "model": cfg.get("model", "deepseek-chat"),
                "temperature": float(cfg.get("temperature", 0.1)),
                "messages": [
                    {"role": "system", "content": "你只负责返回题目答案 JSON。"},
                    {"role": "user", "content": prompt},
                ],
                "response_format": {"type": "json_object"},
            },
            timeout=int(cfg.get("timeout", 45)),
        )
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"].strip()
        content = re.sub(r"^```(?:json)?|```$", "", content, flags=re.I).strip()
        return json.loads(content)

    @staticmethod
    def _coerce_answer(raw: Any, qtype: str, options: List[Dict[str, Any]]) -> Any:
        if raw is None:
            return None
        qtype = str(qtype)
        labels = [str(o.get("label", option_label(i))).upper() for i, o in enumerate(options)]
        if qtype in TYPE_JUDGE:
            if isinstance(raw, bool):
                return raw
            val = normalize_answer(str(raw))
            return True if val == "true" else False if val == "false" else None
        if qtype in TYPE_FILL:
            if isinstance(raw, list):
                return [clean_text(x) for x in raw]
            return [clean_text(raw)]
        if qtype in TYPE_MULTI:
            if isinstance(raw, list):
                letters = []
                for item in raw:
                    letters.extend(extract_letters(str(item)) or [str(item).upper()])
            else:
                letters = extract_letters(str(raw))
            letters = [x for x in letters if x in labels]
            return sorted(set(letters)) or None
        # 单选默认
        if isinstance(raw, list):
            raw = raw[0] if raw else ""
        letters = extract_letters(str(raw))
        if letters and letters[0] in labels:
            return letters[0]
        val = str(raw).strip().upper()
        return val if val in labels else None


def parse_questions_from_work_html(html: str) -> Tuple[List[Dict[str, Any]], Dict[str, str]]:
    """解析章节测验/作业 HTML，返回题目及隐藏表单字段。"""
    soup = BeautifulSoup(html, "html.parser")
    hidden: Dict[str, str] = {}
    for inp in soup.select("input[type=hidden][name]"):
        hidden[inp.get("name")] = inp.get("value", "")
    questions: List[Dict[str, Any]] = []
    # 每题通常包在 .questionLi / .TiMu / .question 中，按 input name 前缀识别。
    containers = soup.select(".questionLi, .TiMu, .question, li[data-questionid], div[data-questionid]")
    if not containers:
        containers = soup.select("form .question, form li")
    for box in containers:
        qid = box.get("data-questionid") or box.get("data-id") or ""
        inputs = box.select("input[name], textarea[name], select[name]")
        if not inputs:
            continue
        names = [i.get("name", "") for i in inputs]
        # 从 answer{id} / answer{id}_ 等命名中识别题号
        if not qid:
            m = re.search(r"(?:answer|question|q)[_\-]?(\d+)", " ".join(names))
            qid = m.group(1) if m else ""
        title_tag = box.select_one(".questionName, .question-title, .stem, .subject, h3, .colorShallow")
        title = title_tag.get_text(" ", strip=True) if title_tag else ""
        if not title:
            # 取题目容器的文本，去掉选项文本
            title = box.get_text(" ", strip=True)[:500]
        qtype = box.get("data-type") or box.get("data-questiontype") or ""
        type_tag = box.select_one(".questionType, .type, .newZongHe")
        if type_tag and not qtype:
            qtype = type_tag.get_text(" ", strip=True)
        options: List[Dict[str, Any]] = []
        for idx, li in enumerate(box.select(".answerBg, .answer_p, .option, li")):
            radio = li.select_one("input[type=radio], input[type=checkbox]")
            if not radio:
                continue
            val = radio.get("value", "")
            label = val if re.fullmatch(r"[A-Za-z]", val or "") else option_label(len(options))
            text = li.get_text(" ", strip=True)
            text = re.sub(r"^[A-Z][.、\s]*", "", text).strip()
            options.append({"label": label.upper(), "value": val, "text": text, "input_name": radio.get("name", "")})
        if not qid and not options:
            continue
        questions.append({
            "id": qid or str(len(questions) + 1),
            "type": qtype,
            "title": title,
            "options": options,
            "input_names": names,
            "raw_box": str(box)[:20000],
        })
    return questions, hidden


def build_work_submit_data(questions: List[Dict[str, Any]], answers: Dict[str, Any], hidden: Dict[str, str]) -> Dict[str, Any]:
    """按网页表单命名构造提交参数，未作答题目保持原值，避免覆盖。"""
    data: Dict[str, Any] = dict(hidden)
    for q in questions:
        qid = str(q["id"])
        if qid not in answers or answers[qid] is None:
            continue
        answer = answers[qid]
        qtype = str(q.get("type", ""))
        names = q.get("input_names") or []
        if qtype in TYPE_JUDGE or "判断" in qtype:
            val = "true" if answer is True else "false"
            for name in names:
                if name.startswith("answer") or "answer" in name:
                    data[name] = val
                    break
        elif qtype in TYPE_FILL or "填空" in qtype:
            vals = answer if isinstance(answer, list) else [answer]
            answer_names = [n for n in names if "answer" in n]
            for i, name in enumerate(answer_names):
                if i < len(vals):
                    data[name] = vals[i]
        else:
            letters = answer if isinstance(answer, list) else [answer]
            letters = [str(x).upper() for x in letters]
            # 单选/多选的选项 input 名称和 value 已在解析时保存
            for opt in q.get("options", []):
                name = opt.get("input_name")
                if not name:
                    continue
                val = opt.get("value") or opt.get("label")
                if opt.get("label", "").upper() in letters:
                    # requests 支持同名字段传列表
                    if name in data:
                        old = data[name] if isinstance(data[name], list) else [data[name]]
                        data[name] = old + [val]
                    else:
                        data[name] = val
    return data
