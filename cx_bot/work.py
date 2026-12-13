from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup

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
    compact = re.sub(r"^(?:正确答案|答案|参考答案|答)\s*[:：]?\s*", "", text).strip()
    upper = compact.upper()
    if compact in {"对", "正确", "是", "√"} or upper in {"TRUE", "T", "RIGHT", "Y", "YES"}:
        return "true"
    if compact in {"错", "错误", "否", "×"} or upper in {"FALSE", "F", "WRONG", "N", "NO"}:
        return "false"
    return upper


def extract_letters(text: str) -> List[str]:
    text = clean_text(text).upper()
    text = re.sub(r"^(?:正确答案|答案|参考答案|答)\s*[:：]?\s*", "", text)
    found = re.findall(r"(?<![A-Z])[A-Z](?![A-Z])", text)
    if not found and re.fullmatch(r"[A-Z]{1,8}", text):
        found = list(text)
    return sorted(set(found))


def _is_reliable_qid(qid: str, has_real_id: bool = True) -> bool:
    """仅将平台真实长题号视为可信 qid，排除按顺序生成的 '1'/'2' 等弱序号以防跨测验串答。"""
    if not has_real_id:
        return False
    val = str(qid or "").strip()
    if not val or val.startswith("hash:"):
        return False
    if val.isdigit():
        return len(val) >= 5
    return len(val) >= 8


def _remap_choice_answer(
    answer: Any,
    qtype: str,
    saved_options: List[Dict[str, Any]],
    current_options: List[Dict[str, Any]],
) -> Any:
    """将缓存的选项字母按选项文本重映射到当前页面选项顺序，防御平台选项乱序。"""
    if qtype in TYPE_JUDGE or qtype in TYPE_FILL or not current_options:
        return answer
    if not saved_options:
        # 旧记录没有保存选项明细时无法判断乱序，保守沿用原值（仅校验标签仍存在）
        valid_labels = {str(o.get("label", option_label(i))).upper() for i, o in enumerate(current_options)}
        if isinstance(answer, list):
            mapped = [str(x).upper() for x in answer if str(x).upper() in valid_labels]
            return sorted(set(mapped)) or None
        val = str(answer).upper()
        return val if val in valid_labels else None

    saved_label_to_text = {
        str(o.get("label", option_label(i))).upper(): clean_text(o.get("text", ""))
        for i, o in enumerate(saved_options)
    }
    current_text_to_label: Dict[str, str] = {}
    for i, o in enumerate(current_options):
        txt = clean_text(o.get("text", ""))
        lbl = str(o.get("label", option_label(i))).upper()
        if txt and txt not in current_text_to_label:
            current_text_to_label[txt] = lbl

    is_multi = isinstance(answer, list) or qtype in TYPE_MULTI
    raw_letters = answer if isinstance(answer, list) else [answer]
    remapped: List[str] = []
    for item in raw_letters:
        lbl = str(item).upper()
        txt = saved_label_to_text.get(lbl, "")
        if not txt or txt not in current_text_to_label:
            return None
        remapped.append(current_text_to_label[txt])

    remapped = sorted(set(remapped))
    if not remapped:
        return None
    return remapped if is_multi else remapped[0]


class QuestionBank:
    """本地题库：按题干与排序后选项文本哈希复用答案，抗跨测验串答与选项乱序。"""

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

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    @staticmethod
    def question_hash(question: str, qtype: str, options: List[Dict[str, Any]]) -> str:
        """按题干 + 题型 + 排序后的选项文本计算稳定哈希（与选项顺序无关）。"""
        option_texts = sorted(clean_text(o.get("text", "")) for o in options if clean_text(o.get("text", "")))
        raw = f"{clean_text(question)}|{qtype}|{'|'.join(option_texts)}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def get(
        self,
        qid: str,
        question: str = "",
        qtype: str = "",
        options: Optional[List[Dict[str, Any]]] = None,
        *,
        has_real_id: bool = True,
    ) -> Optional[Dict[str, Any]]:
        options = options or []
        norm_question = clean_text(question)
        qhash = self.question_hash(norm_question, qtype, options)
        with self.lock:
            # 1. 优先按 qhash 精确匹配（防跨测验串答，且支持选项乱序）
            row = self.conn.execute("SELECT * FROM answers WHERE qhash=? ORDER BY updated_at DESC LIMIT 1", (qhash,)).fetchone()
            # 2. 若未命中且存在可信平台 qid，再按 qid 回查并校验题干与题型一致（防止旧版空题型错缓存污染）
            if not row and _is_reliable_qid(qid, has_real_id):
                cand = self.conn.execute("SELECT * FROM answers WHERE qid=?", (str(qid),)).fetchone()
                if (
                    cand
                    and (not norm_question or clean_text(cand["question"]) == norm_question)
                    and (not qtype or str(cand["qtype"] or "") == str(qtype))
                ):
                    row = cand
            if not row:
                return None
            try:
                answer = json.loads(row["answer_json"])
                saved_options = json.loads(row["options_json"] or "[]")
            except Exception:
                return None

        mapped_answer = _remap_choice_answer(answer, str(qtype), saved_options if isinstance(saved_options, list) else [], options)
        if mapped_answer is None:
            return None
        return {
            "qid": row["qid"],
            "answer": mapped_answer,
            "source": f"local_bank:{row['source']}",
            "confidence": float(row["confidence"] or 0),
        }

    def save(
        self,
        qid: str,
        question: str,
        qtype: str,
        options: List[Dict[str, Any]],
        answer: Any,
        source: str,
        confidence: float = 0.8,
        *,
        has_real_id: bool = True,
    ) -> None:
        qhash = self.question_hash(question, qtype, options)
        storage_qid = str(qid).strip() if _is_reliable_qid(qid, has_real_id) else f"hash:{qhash[:24]}"
        # 仅保留选项精简字段，避免把无关属性写进数据库
        compact_options = [
            {"label": str(o.get("label", option_label(i))).upper(), "text": clean_text(o.get("text", ""))}
            for i, o in enumerate(options)
        ]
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
                    storage_qid,
                    qhash,
                    clean_text(question),
                    str(qtype),
                    json.dumps(compact_options, ensure_ascii=False),
                    json.dumps(answer, ensure_ascii=False),
                    source,
                    float(confidence),
                    int(time.time()),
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
        has_real_id = bool(q.get("has_real_id", True))
        qtype = str(q.get("type") if q.get("type") is not None else q.get("questionType", ""))
        question = clean_text(q.get("title") or q.get("question") or q.get("stem") or "")
        options = q.get("options") or []
        cached = self.bank.get(qid, question, qtype, options, has_real_id=has_real_id) if (qid or question) else None
        if cached:
            return cached

        # 1. 可配置通用题库接口
        if self.cfg.get("tiku", {}).get("enabled"):
            try:
                result = self._query_tiku(question, qtype, options)
                # 注意判断题答案可能为 False，必须用 is not None 判断，不能用 truthiness。
                if result is not None and result != "":
                    answer = self._coerce_answer(result, qtype, options)
                    if answer is not None:
                        self.bank.save(qid, question, qtype, options, answer, "tiku", 0.9, has_real_id=has_real_id)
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
                        self.bank.save(qid, question, qtype, options, answer, "llm", conf, has_real_id=has_real_id)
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
            for key in ("answer", "answers", "result", "data"):
                if key in data and data[key] is not None:
                    value = data[key]
                    if isinstance(value, dict):
                        for subkey in ("answer", "answers", "result"):
                            if subkey in value and value[subkey] is not None:
                                return value[subkey]
                        return None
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
        try:
            parsed = json.loads(content)
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            # 兼容部分模型在 JSON 外附带简短说明文字的情况，提取首个完整 JSON 对象
            start = content.find("{")
            end = content.rfind("}")
            if 0 <= start < end:
                parsed = json.loads(content[start : end + 1])
                return parsed if isinstance(parsed, dict) else None
            raise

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
            if val == "true":
                return True
            if val == "false":
                return False
            # 兼容题库返回选项字母（如 A/B）对应 value="true"/"false" 的情况
            letters = extract_letters(str(raw))
            if letters:
                for o in options:
                    if str(o.get("label", "")).upper() == letters[0]:
                        ov = normalize_answer(str(o.get("value") or o.get("text") or ""))
                        if ov == "true":
                            return True
                        if ov == "false":
                            return False
            return None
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
        name = inp.get("name")
        if name:
            hidden[name] = inp.get("value") or ""
    questions: List[Dict[str, Any]] = []
    raw_containers = soup.select(".questionLi, .TiMu, .question, li[data-questionid], div[data-questionid]")
    if not raw_containers:
        raw_containers = soup.select("form .question, form li")
    # 剔除嵌套父容器（如 .TiMu 内嵌 .questionLi），避免同一道题被重复解析两次。
    container_ids = {id(c) for c in raw_containers}
    containers = [
        c for c in raw_containers if not any(id(desc) in container_ids for desc in c.descendants)
    ]
    for box in containers:
        qid = str(box.get("data-questionid") or box.get("data-id") or "").strip()
        inputs = box.select("input[name], textarea[name], select[name]")
        if not inputs:
            continue
        names = [i.get("name", "") for i in inputs]
        if not qid:
            m = re.search(r"(?:answertype|answercheck|answer|question|q)[_\-]?(\d+)", " ".join(names))
            qid = m.group(1) if m else ""
        title_tag = box.select_one(".questionName, .question-title, .stem, .subject, h3, .colorShallow")
        title = title_tag.get_text(" ", strip=True) if title_tag else ""
        if not title:
            title = box.get_text(" ", strip=True)[:500]

        # 1. 优先读取官方隐藏字段 answertype{qid}（最权威的 0/1/2/3 题型码）
        qtype = ""
        if qid and hidden.get(f"answertype{qid}"):
            qtype = str(hidden[f"answertype{qid}"]).strip()
        if not qtype:
            type_inp = box.select_one('input[name^="answertype"]')
            if type_inp and type_inp.get("value"):
                qtype = str(type_inp.get("value")).strip()
        if not qtype:
            qtype = str(box.get("data-type") or box.get("data-questiontype") or "").strip()
        type_tag = box.select_one(".questionType, .type, .newZongHe")
        if type_tag and not qtype:
            qtype = type_tag.get_text(" ", strip=True)

        options: List[Dict[str, Any]] = []
        seen_radios: set[int] = set()
        seen_opt_keys: set[Tuple[str, str]] = set()
        has_checkbox = False
        opt_values: set[str] = set()
        for li in box.select(".answerBg, .answer_p, .option, li"):
            radio = li.select_one("input[type=radio], input[type=checkbox]")
            if not radio or id(radio) in seen_radios:
                continue
            seen_radios.add(id(radio))
            if (radio.get("type") or "").lower() == "checkbox":
                has_checkbox = True
            val = str(radio.get("value") or "")
            in_name = radio.get("name", "")
            opt_key = (in_name, val)
            if in_name and val and opt_key in seen_opt_keys:
                continue
            seen_opt_keys.add(opt_key)
            if val:
                opt_values.add(val.lower())
            label = val if re.fullmatch(r"[A-Za-z]", val) else option_label(len(options))
            text = li.get_text(" ", strip=True)
            text = re.sub(r"^[A-Z][.、\s]*", "", text).strip()
            options.append({"label": label.upper(), "value": val, "text": text, "input_name": in_name})
        # 兼容新版 mooc2 无 radio 结构（div.answerBg[data="A"] + hidden answer{qid}）
        if not options:
            ans_field = next((n for n in names if "answer" in n.lower() and not n.lower().startswith("answertype")), f"answer{qid}" if qid else "")
            for opt_el in box.select(".answerBg[data], .stem_answer [data]"):
                raw_data = str(opt_el.get("data", "")).strip()
                if not re.fullmatch(r"[A-Za-z]", raw_data):
                    continue
                lbl = raw_data.upper()
                if (ans_field, lbl) in seen_opt_keys:
                    continue
                seen_opt_keys.add((ans_field, lbl))
                text = opt_el.get_text(" ", strip=True)
                text = re.sub(r"^[A-Z][.、\s]*", "", text).strip()
                options.append({"label": lbl, "value": lbl, "text": text, "input_name": ans_field})

        # 2. 若仍无题型码，根据控件类型和选项值兜底推断多选/判断/单选
        if not qtype:
            if opt_values == {"true", "false"}:
                qtype = "3"
            elif has_checkbox:
                qtype = "1"
            elif options:
                qtype = "0"

        if not qid and not options:
            continue
        has_real_id = bool(qid)
        questions.append(
            {
                "id": qid or str(len(questions) + 1),
                "has_real_id": has_real_id,
                "type": qtype,
                "title": title,
                "options": options,
                "input_names": names,
                "raw_box": str(box)[:20000],
            }
        )
    return questions, hidden


def build_work_submit_data(questions: List[Dict[str, Any]], answers: Dict[str, Any], hidden: Dict[str, str]) -> Dict[str, Any]:
    """按超星网页端 form1.serialize() 规范构造提交参数。"""
    data: Dict[str, Any] = dict(hidden)
    # 正式交卷时 pyFlag 置空，补齐官方 answerwqbid（所有题号逗号拼接加尾逗号）
    if "pyFlag" in data:
        data["pyFlag"] = ""
    if "answerwqbid" in data and not data.get("answerwqbid"):
        real_ids = [str(q["id"]) for q in questions if q.get("has_real_id", True) and str(q["id"]).isdigit()]
        if real_ids:
            data["answerwqbid"] = ",".join(real_ids) + ","

    written_choice_fields: set[str] = set()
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
                if (name.startswith("answer") or "answer" in name) and not name.startswith("answertype"):
                    data[name] = val
                    break
        elif qtype in TYPE_FILL or "填空" in qtype:
            vals = answer if isinstance(answer, list) else [answer]
            answer_names = [n for n in names if "answer" in n and not n.startswith("answertype")]
            for i, name in enumerate(answer_names):
                if i < len(vals):
                    data[name] = vals[i]
        else:
            letters = answer if isinstance(answer, list) else [answer]
            letters = sorted({str(x).upper() for x in letters if str(x).strip()})
            selected_vals: List[str] = []
            for opt in q.get("options", []):
                name = opt.get("input_name")
                if not name:
                    continue
                val = opt.get("value") or opt.get("label")
                if opt.get("label", "").upper() in letters:
                    selected_vals.append(str(val))
                    # 首次写入直接覆盖 hidden 里的空占位值（如 ""），仅同一题多选时才合并为列表。
                    if name not in written_choice_fields:
                        data[name] = val
                        written_choice_fields.add(name)
                    else:
                        old = data[name] if isinstance(data[name], list) else [data[name]]
                        if val not in old:
                            data[name] = old + [val]
            # 对齐官方 addcheck(id) JS：多选题除 answercheck{qid} 外，还必须把拼合字符串写入隐藏域 answer{qid}
            if (qtype in TYPE_MULTI or "多选" in qtype) and qid:
                hidden_ans_key = f"answer{qid}"
                if hidden_ans_key in data or hidden_ans_key in names:
                    data[hidden_ans_key] = "".join(selected_vals or letters)
    return data
