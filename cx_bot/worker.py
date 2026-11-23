from __future__ import annotations

import json
import random
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from .client import ChaoxingClient, LoginExpiredError, RequestError, RiskControlError
from .config import STATE_PATH, ensure_dirs, load_config
from .logger import get_logger
from .work import AnswerSolver, QuestionBank, build_work_submit_data, clean_text, parse_questions_from_work_html


class TaskState:
    """持久化任务状态，供后台线程和 Web 面板共享。"""

    def __init__(self) -> None:
        ensure_dirs()
        self.lock = threading.RLock()
        self.data: Dict[str, Any] = {
            "running": False,
            "phase": "idle",  # idle | logging_in | scanning | video | audio | document | quiz | paused | done | error
            "course_name": "",
            "course_id": "",
            "clazz_id": "",
            "current_chapter": "",
            "current_job": "",
            "progress_text": "",
            "started_at": None,
            "finished_at": None,
            "error": "",
            "counters": {
                "video_done": 0,
                "audio_done": 0,
                "document_done": 0,
                "quiz_done": 0,
                "quiz_skipped": 0,
                "chapters_scanned": 0,
                "cards_seen": 0,
                "errors": 0,
            },
            "last_update": time.time(),
        }
        self._load()
        # 上次运行遗留的进度不能冒充当前任务状态；进程启动时统一回到 idle。
        self.data["running"] = False
        if self.data.get("phase") in {"paused", "scanning", "video", "audio", "document", "quiz", "logging_in"}:
            self.data["phase"] = "idle"
        self.data["progress_text"] = ""
        self.data["error"] = ""
        self.save()

    def _load(self) -> None:
        if not STATE_PATH.exists():
            return
        try:
            saved = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                # 上次运行状态不自动恢复 running，避免进程重启后任务状态造假。
                saved["running"] = False
                saved["phase"] = "idle" if saved.get("phase") == "running" else saved.get("phase", "idle")
                self.data.update(saved)
        except Exception:
            pass

    def save(self) -> None:
        with self.lock:
            self.data["last_update"] = time.time()
            tmp = STATE_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(STATE_PATH)

    def update(self, **kwargs: Any) -> None:
        with self.lock:
            for k, v in kwargs.items():
                if k == "counters" and isinstance(v, dict):
                    self.data["counters"].update(v)
                else:
                    self.data[k] = v
            self.data["last_update"] = time.time()
        self.save()

    def inc(self, key: str, amount: int = 1) -> None:
        with self.lock:
            self.data["counters"][key] = self.data["counters"].get(key, 0) + amount
            self.data["last_update"] = time.time()
        self.save()

    def snapshot(self) -> Dict[str, Any]:
        with self.lock:
            return json.loads(json.dumps(self.data, ensure_ascii=False))


class CourseWorker:
    """后台单线程任务执行器，所有网络动作都在线程内完成，不打开任何窗口。"""

    def __init__(self, client: Optional[ChaoxingClient] = None, config: Optional[Dict[str, Any]] = None) -> None:
        self.cfg = config or load_config()
        self.client = client or ChaoxingClient(self.cfg)
        self.logger = get_logger()
        self.state = TaskState()
        self.bank = QuestionBank()
        self.solver = AnswerSolver(self.cfg, self.bank)
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.thread: Optional[threading.Thread] = None
        self._run_lock = threading.Lock()
        self._last_report_ts = 0.0
        self._paused_phase = "scanning"

    # ---------- 生命周期 ----------

    def start(self) -> bool:
        with self._run_lock:
            if self.thread and self.thread.is_alive():
                return False
            self.stop_event.clear()
            self.pause_event.clear()
            self.state.update(
                running=True, phase="scanning", error="", started_at=time.time(), finished_at=None,
                counters={k: 0 for k in self.state.data["counters"]},
            )
            self.thread = threading.Thread(target=self._run_safe, name="CourseWorker", daemon=True)
            self.thread.start()
            self.logger.info("后台任务已启动。")
            return True

    def stop(self) -> None:
        self.stop_event.set()
        self.pause_event.clear()
        self.state.update(running=False, phase="idle", error="", progress_text="已停止。")
        self.logger.info("后台任务已停止。")

    def pause(self) -> None:
        if self.state.data.get("running") and self.state.data.get("phase") != "paused":
            self._paused_phase = str(self.state.data.get("phase") or "scanning")
            self.pause_event.set()
            self.state.update(phase="paused", progress_text="已暂停，点击继续恢复。")
            self.logger.info("任务已暂停。")

    def resume(self) -> None:
        if self.state.data.get("running") and self.pause_event.is_set():
            self.pause_event.clear()
            self.state.update(phase=self._paused_phase or "scanning", progress_text="已恢复，继续执行任务点…")
            self.logger.info("任务已继续。")

    def _run_safe(self) -> None:
        try:
            self._run()
        except InterruptedError:
            self.state.update(running=False, phase="idle", error="", progress_text="已停止。")
        except LoginExpiredError as exc:
            self.client.uid = None
            self.state.update(running=False, phase="error", error=str(exc), progress_text="登录已失效，请重新登录。")
            self.logger.error("登录失效：%s", exc)
        except RiskControlError as exc:
            self.state.update(running=False, phase="error", error=str(exc), progress_text="触发平台限制，已暂停，请稍后重试。")
            self.logger.error("平台限制：%s", exc)
        except Exception as exc:
            self.state.inc("errors")
            self.state.update(running=False, phase="error", error=str(exc), progress_text="任务异常停止。")
            self.logger.exception("后台任务异常：%s", exc)
        finally:
            if self.state.data.get("running"):
                self.state.update(running=False)

    def _check_control(self) -> None:
        if self.stop_event.is_set():
            raise InterruptedError("用户停止任务")
        while self.pause_event.is_set():
            if self.stop_event.is_set():
                raise InterruptedError("用户停止任务")
            time.sleep(0.5)

    # ---------- 主流程 ----------

    def _run(self) -> None:
        if not self.client.is_login():
            raise LoginExpiredError("尚未登录或会话已失效，请先在面板登录。")
        course = self.client.choose_target_course()
        self.state.update(
            course_name=course["course_name"], course_id=course["course_id"], clazz_id=course["clazz_id"],
            phase="scanning", progress_text="已锁定目标课程，正在读取章节…",
        )
        chapters = self.client.get_chapter_list(course["course_id"], course["clazz_id"], course.get("cpi", ""))
        if not chapters:
            raise RequestError("目标课程没有读取到章节任务点，请确认课程已开课。")
        max_rounds = max(1, min(5, int(self.cfg.get("max_chapter_rounds", 3))))
        total_chapters = len(chapters)
        self.logger.info("开始处理课程《%s》，共 %d 章（最多自动巡检 %d 轮）。", course["course_name"], total_chapters, max_rounds)

        for round_idx in range(1, max_rounds + 1):
            self._check_control()
            errors_before = int(self.state.data.get("counters", {}).get("errors", 0))
            active_handled = 0
            if round_idx > 1:
                self.logger.info("开始第 %d/%d 轮补漏巡检…", round_idx, max_rounds)
                self.state.update(
                    counters={
                        **self.state.data["counters"],
                        "chapters_scanned": 0,
                        "cards_seen": 0,
                        "video_done": 0,
                        "quiz_done": 0,
                    }
                )
            for index, chapter in enumerate(chapters, 1):
                self._check_control()
                title = chapter.get("chapter_title", f"章节 {index}")
                self.state.update(
                    phase="scanning", current_chapter=title,
                    progress_text=f"扫描第 {index}/{total_chapters} 章：{title}",
                )
                try:
                    active_handled += self._process_chapter(course, chapter)
                    self.state.inc("chapters_scanned")
                except InterruptedError:
                    raise
                except Exception as exc:
                    self.state.inc("errors")
                    self.logger.warning("章节 %s 处理失败，跳过：%s", title, exc)
            errors_after = int(self.state.data.get("counters", {}).get("errors", 0))
            if errors_after == errors_before and active_handled == 0:
                break
            if errors_after == errors_before and round_idx >= 1:
                # 本轮所有待办任务点均已零报错完成，无需额外轮次
                break
            time.sleep(3.0)

        # 最后再扫一次作业列表，处理未嵌入章节的测验。
        if self.cfg.get("enable_quiz", True):
            self._process_standalone_works(course)
        self.state.update(
            running=False, phase="done", finished_at=time.time(),
            progress_text="目标课程任务点处理完成。",
        )
        self.logger.info("课程《%s》处理完成。", course["course_name"])

    def _process_chapter(self, course: Dict[str, Any], chapter: Dict[str, Any]) -> int:
        kid = chapter["knowledge_id"]
        cpi = course.get("cpi", "") or str(self.client.uid or "")
        # 同一章节可能有多页标签（例如 page=0 学习目标无附件，page=1 视频，page=2 章节测验）。
        # 只要 has_page 为 True 就必须继续往后翻页，不能因为 page=0 的 cards 为空就提前退出。
        page = 0
        seen_job_ids: set[str] = set()
        handled_count = 0
        while page < 10:
            self._check_control()
            result = self.client.get_chapter_cards(course["course_id"], course["clazz_id"], kid, cpi=cpi, page=page)
            if not result.get("has_page"):
                break
            cards = result.get("cards", [])
            if cards:
                self.state.inc("cards_seen", len(cards))
            for card in cards:
                self._check_control()
                prop = card.get("property") or {}
                jobid = str(card.get("jobid") or card.get("_jobid") or prop.get("jobid") or "")
                card_type = str(card.get("type") or card.get("cardType") or prop.get("module") or "").lower()
                unique_key = jobid or f"{card_type}:{card.get('mid') or card.get('objectId') or page}"
                if unique_key in seen_job_ids:
                    continue
                seen_job_ids.add(unique_key)
                if not jobid:
                    continue
                # 官方判定：仅当 card.job === True（或 isJob === True）且 isPassed !== True 时才是待完成任务点。
                # 已完成的章节测验或视频在 mArg.attachments 中 job 为 None/False 或 isPassed 为 True。
                is_active_job = (card.get("job") is True or card.get("isJob") is True)
                is_already_passed = (card.get("isPassed") is True or card.get("isFinished") is True)
                if not is_active_job or is_already_passed:
                    if "video" in card_type and is_already_passed:
                        self.state.inc("video_done")
                    elif "work" in card_type:
                        self.state.inc("quiz_done")
                    continue
                try:
                    handled_count += 1
                    self._process_card(course, chapter, card)
                except InterruptedError:
                    raise
                except Exception as exc:
                    self.state.inc("errors")
                    self.logger.warning("任务点 %s 处理失败：%s", jobid, exc)
            page += 1
        return handled_count

    def _process_card(self, course: Dict[str, Any], chapter: Dict[str, Any], card: Dict[str, Any]) -> None:
        prop = card.get("property") or {}
        card_type = str(card.get("type") or card.get("cardType") or prop.get("module") or "").lower()
        if card_type == "workid":
            card_type = "work"
        ch_title = chapter.get("chapter_title", "")
        if "video" in card_type and self.cfg.get("enable_video", True):
            v_name = prop.get("name") or ch_title or str(card.get("jobid"))
            self.state.update(phase="video", current_job=f"视频：{v_name}", progress_text=f"正在初始化视频《{v_name}》…")
            self._do_video(card, chapter_title=ch_title)
            self.state.inc("video_done")
        elif "audio" in card_type and self.cfg.get("enable_audio", True):
            self.state.update(phase="audio", current_job=f"音频任务 {card.get('jobid')}", progress_text="正在后台完成音频任务…")
            self._do_audio(card)
            self.state.inc("audio_done")
        elif any(x in card_type for x in ("document", "pdf", "ppt", "read")) and self.cfg.get("enable_document", True):
            self.state.update(phase="document", current_job=f"文档任务 {card.get('jobid')}", progress_text="正在提交文档阅读完成状态…")
            self.client.document_progress(card)
            self.state.inc("document_done")
        elif "work" in card_type and self.cfg.get("enable_quiz", True):
            self.state.update(phase="quiz", current_job=f"章节测验 {card.get('jobid')}", progress_text="正在处理章节测验…")
            completed = self._do_chapter_work(course, chapter, card)
            if completed:
                self.state.inc("quiz_done")
            else:
                self.state.inc("quiz_skipped")
        else:
            self.logger.info("跳过未启用或未识别的任务点类型：%s", card_type)

    def _do_video(self, card: Dict[str, Any], chapter_title: str = "") -> None:
        prop = card.get("property") or {}
        defaults = card.get("defaults") or {}
        v_name = prop.get("name") or chapter_title or str(card.get("jobid") or "视频")
        # 1. 先调用 /ananas/status/{objectId} 获取真实 32 位 dtoken 与权威 duration
        self.client.ensure_video_status(card)
        duration = int(float(card.get("duration") or prop.get("duration") or card.get("attDuration") or 0))
        if duration <= 0:
            raise RequestError("视频卡片缺少有效时长（attDuration/duration），已跳过。")
        cfg_speed = max(1.0, min(2.0, float(self.cfg.get("speed", 1.0))))
        # 若课程明确配置 doublespeed=0 / schooldoublespeed=0，服务端会拒绝倍速心跳落库，必须按 1.0x 推进
        forbid_double = (prop.get("doublespeed") == 0 or defaults.get("schooldoublespeed") == 0)
        speed = 1.0 if forbid_double else cfg_speed
        # 严格控制单次心跳步长 <= 58 秒，防止 sleep(60) + 网络延迟 > 60s 导致服务端丢弃该周期累计时长
        interval = min(58, max(25, int(self.cfg.get("report_interval_sec", 58))))
        played = int(card.get("play_time_sec") or int(float(card.get("playTime") or card.get("headOffset") or 0) / 1000))
        # 对齐官方 video_index.js：若历史进度已达末尾但尚未 isPassed，重置为 0 补齐缺失时长
        current = 0 if played >= duration else max(0, played)
        self.logger.info("开始观看视频《%s》（章节：%s）：总时长 %ds，起点 %ds，有效倍速 %.1fx。", v_name, chapter_title, duration, current, speed)

        def _send_hb_with_retry(pt: int, drag: int) -> Dict[str, Any]:
            last_err: Optional[Exception] = None
            for retry_idx in range(6):
                self._check_control()
                try:
                    return self.client.video_progress(card, pt, is_drag=drag)
                except (LoginExpiredError, RiskControlError):
                    raise
                except Exception as exc:
                    last_err = exc
                    self.logger.warning("视频《%s》心跳网络波动（第 %d/6 次重试）：%s", v_name, retry_idx + 1, exc)
                    time.sleep(min(15.0, 3.0 * (retry_idx + 1)))
            raise RequestError(f"视频《{v_name}》连续心跳失败：{last_err}")

        # 2. 发送 play 事件（isdrag=3）开启服务端本次播放计时会话
        last_req_ts = time.monotonic()
        init_res = _send_hb_with_retry(current, 3)
        req_cost = time.monotonic() - last_req_ts
        if init_res.get("isPassed") is True:
            self.logger.info("视频《%s》服务端已标记通过。", v_name)
            return

        # 3. 按真实心跳周期循环推进；若到达末尾仍未 isPassed，最多允许从 0 回绕补看 1 轮
        passed = False
        for pass_round in range(2):
            if pass_round > 0:
                current = 0
                self.logger.info("视频《%s》已达末尾但累计有效时长差少量周期，从 0s 自动补齐…", v_name)
                last_req_ts = time.monotonic()
                res0 = _send_hb_with_retry(0, 3)
                req_cost = time.monotonic() - last_req_ts
                if res0.get("isPassed") is True:
                    passed = True
                    break

            while current < duration:
                self._check_control()
                remaining_video_sec = duration - current
                step_video_sec = min(int(round(interval * speed)), remaining_video_sec)
                # 扣除上一次 HTTP 请求耗时，确保两次心跳到达服务端间隔严格 <= 58s
                wait_real_sec = max(1.0, (step_video_sec / speed) - min(2.5, req_cost))
                waited = 0.0
                while waited < wait_real_sec:
                    self._check_control()
                    sleep_slice = min(1.0, wait_real_sec - waited)
                    time.sleep(sleep_slice)
                    waited += sleep_slice
                    est = min(duration, current + int(round(waited * speed)))
                    pct = (est / duration * 100.0) if duration else 100.0
                    self.state.update(
                        progress_text=f"[{chapter_title}] 正在观看《{v_name}》：{est}/{duration} 秒 ({pct:.1f}%)"
                    )
                current = min(duration, current + step_video_sec)
                drag_flag = 4 if current >= duration else 0
                t0 = time.monotonic()
                result = _send_hb_with_retry(current, drag_flag)
                req_cost = time.monotonic() - t0
                pct = (current / duration * 100.0) if duration else 100.0
                self.logger.info("视频《%s》心跳已落库：%d/%d 秒 (%.1f%%)，isPassed=%s", v_name, current, duration, pct, result.get("isPassed"))
                self.state.update(
                    progress_text=f"[{chapter_title}] 已同步《{v_name}》：{current}/{duration} 秒 ({pct:.1f}%)"
                )
                if result.get("isPassed") is True:
                    passed = True
                    break
            if passed:
                break

        self.logger.info("视频《%s》观看完成（isPassed=%s）。", v_name, passed)

    def _do_audio(self, card: Dict[str, Any]) -> None:
        prop = card.get("property") or {}
        duration = int(float(prop.get("duration") or card.get("duration") or 0))
        if duration <= 0:
            self.client.audio_progress(card, 0)
            return
        speed = max(1.0, min(2.0, float(self.cfg.get("speed", 1.0))))
        interval = int(self.cfg.get("report_interval_sec", 58))
        current = 0
        while current < duration:
            self._check_control()
            wait_sec = min(float(interval), max(0.5, (duration - current) / speed))
            time.sleep(wait_sec)
            current = min(duration, current + max(1, int(round(wait_sec * speed))))
            self.client.audio_progress(card, current)
            self.state.update(progress_text=f"音频进度 {current}/{duration} 秒")

    # ---------- 作业与测验 ----------

    def _do_chapter_work(self, course: Dict[str, Any], chapter: Dict[str, Any], card: Dict[str, Any]) -> bool:
        prop = card.get("property") or {}
        work_id = str(card.get("workid") or card.get("workId") or prop.get("workid") or prop.get("workId") or "")
        if not work_id:
            self.logger.info("章节测验卡片缺少 workId，跳过：%s", card.get("jobid"))
            return False
        course_id = course["course_id"]
        clazz_id = course["clazz_id"]
        cpi = course.get("cpi", "") or str(self.client.uid or "")
        return bool(self._do_work(work_id, course_id, clazz_id, cpi, card=card))

    def _process_standalone_works(self, course: Dict[str, Any]) -> None:
        try:
            works = self.client.get_question_list(course["course_id"], course["clazz_id"], course.get("cpi", ""))
        except Exception as exc:
            self.logger.info("读取独立作业列表失败（可能该课程无独立作业）：%s", exc)
            return
        for work in works:
            self._check_control()
            try:
                self.state.update(phase="quiz", current_job=work.get("title", "作业"), progress_text="正在处理独立作业…")
                self._do_work(work["work_id"], work["course_id"], work["clazz_id"], work.get("cpi", ""), work=work)
                self.state.inc("quiz_done")
            except Exception as exc:
                self.state.inc("quiz_skipped")
                self.logger.warning("作业 %s 处理失败：%s", work.get("title"), exc)

    def _do_work(self, work_id: str, course_id: str, clazz_id: str, cpi: str = "", card: Optional[Dict[str, Any]] = None, work: Optional[Dict[str, Any]] = None) -> bool:
        """读取题目、求解并按网页端原始表单提交。"""
        if card:
            detail = self.client.get_work_detail(work_id, course_id, clazz_id, cpi, card=card)
            html = detail.get("html", "") if isinstance(detail, dict) else ""
            if html and ("<title>查看已批阅作业</title>" in html or "已完成</span>" in html or "待批阅</span>" in html):
                self.logger.info("章节测验 %s 已处于完成/已批阅状态，无需重做。", work_id)
                return True
            if not html and isinstance(detail, dict):
                questions = self._questions_from_api(detail)
                hidden = {}
            else:
                questions, hidden = parse_questions_from_work_html(html)
            referer = detail.get("url") if isinstance(detail, dict) else None
        else:
            url = (
                f"https://mooc1.chaoxing.com/mooc-ans/work/doHomeWorkNew?workId={work_id}"
                f"&courseId={course_id}&classId={clazz_id}&cpi={cpi}&ut=s"
            )
            resp = self.client.get(url, referer=f"https://mooc1.chaoxing.com/mycourse/studentcourse?courseid={course_id}&clazzid={clazz_id}&cpi={cpi}")
            html = resp.text
            if "<title>查看已批阅作业</title>" in html or "已完成</span>" in html or "待批阅</span>" in html:
                self.logger.info("作业 %s 已完成，跳过。", work_id)
                return True
            questions, hidden = parse_questions_from_work_html(html)
            referer = url
        if not questions and not card:
            # 仅针对独立作业尝试 JSON API 兜底；章节测验无 enc 调用该接口必返 403。
            try:
                detail = self.client.get_work_detail(work_id, course_id, clazz_id, cpi)
                questions = self._questions_from_api(detail)
                hidden = hidden or {}
            except Exception as exc:
                self.logger.info("作业 %s 无题目或无需作答：%s", work_id, exc)
                return False
        if not questions:
            self.logger.info("作业 %s 未解析到待答题目，跳过。", work_id)
            return False
        answers: Dict[str, Any] = {}
        unresolved = 0
        for q in questions:
            self._check_control()
            solved = self.solver.solve(q)
            if solved.get("answer") is not None:
                answers[str(q["id"])] = solved["answer"]
            else:
                unresolved += 1
        total = len(questions)
        solved_count = total - unresolved
        self.logger.info("作业 %s 共 %d 题，已求解 %d 题，未解 %d 题。", work_id, total, solved_count, unresolved)
        min_ratio = float(self.cfg.get("quiz_min_confidence_ratio", 0.8))
        mode = self.cfg.get("quiz_submit_mode", "auto")
        should_submit = mode == "always_submit" or (mode == "auto" and total > 0 and solved_count / total >= min_ratio)
        submit_data = build_work_submit_data(questions, answers, hidden)
        if mode == "always_draft":
            self.logger.info("作业 %s 按配置只保存草稿，不提交。", work_id)
            return False
        if not should_submit:
            self.logger.info("作业 %s 求解覆盖率 %.0f%% 低于阈值，暂不提交。", work_id, solved_count / total * 100 if total else 0)
            return False
        submit_url = self._extract_submit_url(html) or (
            f"https://mooc1.chaoxing.com/mooc-ans/work/saveStudentWork?workId={work_id}&courseId={course_id}&classId={clazz_id}"
        )
        result = self.client.submit_work(submit_url, submit_data, referer=referer or submit_url)
        if result.get("status") is False or result.get("success") is False:
            raise RequestError(f"作业提交失败：{result.get('mes') or result.get('msg') or result}")
        self.logger.info("作业 %s 已提交。", work_id)
        return True

    @staticmethod
    def _extract_submit_url(html: str) -> Optional[str]:
        import re
        m = re.search(r"(?:url|action)\s*[:=]\s*['\"]([^'\"]*(?:saveStudentWork|submitWork|work/submit)[^'\"]*)['\"]", html, re.I)
        if m:
            u = m.group(1)
            return u if u.startswith("http") else "https://mooc1.chaoxing.com" + (u if u.startswith("/") else "/" + u)
        return None

    @staticmethod
    def _questions_from_api(detail: Dict[str, Any]) -> List[Dict[str, Any]]:
        # 兼容多种 JSON 作业结构，提取题干、选项、题型。
        raw = detail.get("data") if isinstance(detail.get("data"), (list, dict)) else detail
        items: List[Any] = []
        if isinstance(raw, list):
            items = raw
        elif isinstance(raw, dict):
            for key in ("questions", "questionList", "list", "data", "workQuestionList"):
                if isinstance(raw.get(key), list):
                    items = raw[key]
                    break
        result = []
        for i, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            opts = item.get("options") or item.get("optionList") or []
            options = []
            for j, opt in enumerate(opts):
                if isinstance(opt, dict):
                    options.append({"label": str(opt.get("label") or opt.get("key") or chr(65+j)), "value": opt.get("value") or opt.get("key") or chr(65+j), "text": clean_text(opt.get("text") or opt.get("content") or opt.get("name") or "")})
                else:
                    options.append({"label": chr(65+j), "value": chr(65+j), "text": clean_text(opt)})
            result.append({
                "id": str(item.get("id") or item.get("questionId") or i+1),
                "type": str(item.get("type") if item.get("type") is not None else item.get("questionType", "")),
                "title": clean_text(item.get("title") or item.get("question") or item.get("stem") or item.get("name") or ""),
                "options": options,
                "input_names": [],
            })
        return result
