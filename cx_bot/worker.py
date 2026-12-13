from __future__ import annotations

import json
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from .client import ChaoxingClient, LoginExpiredError, RequestError, RiskControlError
from .config import STATE_PATH, atomic_write_text, ensure_dirs, load_config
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
                saved["running"] = False
                saved["phase"] = "idle" if saved.get("phase") == "running" else saved.get("phase", "idle")
                self.data.update(saved)
        except Exception:
            pass

    def save(self) -> None:
        with self.lock:
            self.data["last_update"] = time.time()
            payload = json.dumps(self.data, ensure_ascii=False, indent=2)
        try:
            atomic_write_text(STATE_PATH, payload)
        except Exception:
            # 持久化失败不应中断正在运行的主任务线程
            pass

    def update(self, *, persist: bool = True, **kwargs: Any) -> None:
        with self.lock:
            for k, v in kwargs.items():
                if k == "counters" and isinstance(v, dict):
                    self.data["counters"].update(v)
                else:
                    self.data[k] = v
            self.data["last_update"] = time.time()
        if persist:
            self.save()

    def inc(self, key: str, amount: int = 1, *, persist: bool = True) -> None:
        with self.lock:
            self.data["counters"][key] = self.data["counters"].get(key, 0) + amount
            self.data["last_update"] = time.time()
        if persist:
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
        self._run_seq = 0
        self._paused_phase = "scanning"
        self._counted_completed_keys: set[str] = set()
        self._skipped_quiz_keys: set[str] = set()

    def is_alive(self) -> bool:
        """判断后台工作线程是否仍在执行（比 state['running'] 更准确，可避免停止收尾期竞态）。"""
        t = self.thread
        return bool(t is not None and t.is_alive())

    def update_config(self, cfg: Dict[str, Any]) -> None:
        """同步最新配置到 Worker、协议客户端及答题求解器。"""
        self.cfg = dict(cfg)
        self.client.update_config(self.cfg)
        try:
            self.solver.http.close()
        except Exception:
            pass
        self.solver = AnswerSolver(self.cfg, self.bank)

    def close(self) -> None:
        """释放本地 SQLite 题库连接与求解器 HTTP 会话。"""
        try:
            self.solver.http.close()
        except Exception:
            pass
        try:
            self.bank.close()
        except Exception:
            pass

    # ---------- 生命周期 ----------

    def start(self) -> bool:
        with self._run_lock:
            if self.is_alive():
                return False
            # 每次启动强制重载最新配置，确保刚锁定的课程与参数立即生效。
            self.update_config(load_config())
            self._counted_completed_keys.clear()
            self._skipped_quiz_keys.clear()
            self._run_seq += 1
            run_id = self._run_seq
            self.stop_event.clear()
            self.pause_event.clear()
            self.state.update(
                running=True,
                phase="scanning",
                error="",
                started_at=time.time(),
                finished_at=None,
                counters={k: 0 for k in self.state.data["counters"]},
            )
            self.thread = threading.Thread(target=self._run_safe, args=(run_id,), name="CourseWorker", daemon=True)
            self.thread.start()
            self.logger.info("后台任务已启动。")
            return True

    def stop(self, wait_timeout: float = 0.0) -> None:
        self.stop_event.set()
        self.pause_event.clear()
        t = self.thread
        if wait_timeout > 0 and t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=wait_timeout)
        if self.is_alive():
            self.state.update(running=True, phase="stopping", error="", progress_text="正在停止，等待当前网络请求结束…")
            self.logger.info("已发送停止信号，等待后台线程安全退出。")
        else:
            self.state.update(running=False, phase="idle", error="", progress_text="已停止。")
            self.logger.info("后台任务已停止。")

    def pause(self) -> None:
        if self.is_alive() and self.state.data.get("phase") not in {"paused", "stopping"}:
            self._paused_phase = str(self.state.data.get("phase") or "scanning")
            self.pause_event.set()
            self.state.update(phase="paused", progress_text="已暂停，点击继续恢复。")
            self.logger.info("任务已暂停。")

    def resume(self) -> None:
        if self.is_alive() and self.pause_event.is_set():
            self.pause_event.clear()
            self.state.update(phase=self._paused_phase or "scanning", progress_text="已恢复，继续执行任务点…")
            self.logger.info("任务已继续。")

    def _run_safe(self, run_id: int) -> None:
        try:
            self._run()
        except InterruptedError:
            if run_id == self._run_seq:
                self.state.update(running=False, phase="idle", error="", progress_text="已停止。")
        except LoginExpiredError as exc:
            self.client.uid = None
            if run_id == self._run_seq:
                self.state.update(running=False, phase="error", error=str(exc), progress_text="登录已失效，请重新登录。")
            self.logger.error("登录失效：%s", exc)
        except RiskControlError as exc:
            if run_id == self._run_seq:
                self.state.update(running=False, phase="error", error=str(exc), progress_text="触发平台限制，已暂停，请稍后重试。")
            self.logger.error("平台限制：%s", exc)
        except Exception as exc:
            if run_id == self._run_seq:
                self.state.inc("errors")
                self.state.update(running=False, phase="error", error=str(exc), progress_text="任务异常停止。")
            self.logger.exception("后台任务异常：%s", exc)
        finally:
            if run_id == self._run_seq and self.state.data.get("running"):
                self.state.update(running=False)

    def _check_control(self) -> bool:
        """检查停止/暂停控制信号；返回值表示期间是否曾进入暂停状态。"""
        if self.stop_event.is_set():
            raise InterruptedError("用户停止任务")
        was_paused = False
        while self.pause_event.is_set():
            was_paused = True
            if self.stop_event.is_set():
                raise InterruptedError("用户停止任务")
            time.sleep(0.5)
        return was_paused

    def _inc_done_once(self, counter_key: str, unique_id: str) -> None:
        token = f"{counter_key}:{unique_id}"
        if token not in self._counted_completed_keys:
            self._counted_completed_keys.add(token)
            self.state.inc(counter_key)

    # ---------- 主流程 ----------

    def _run(self) -> None:
        if not self.client.is_login():
            raise LoginExpiredError("尚未登录或会话已失效，请先在面板登录。")
        course = self.client.choose_target_course()
        self.state.update(
            course_name=course["course_name"],
            course_id=course["course_id"],
            clazz_id=course["clazz_id"],
            phase="scanning",
            progress_text="已锁定目标课程，正在读取章节…",
        )
        chapters = self.client.get_chapter_list(course["course_id"], course["clazz_id"], course.get("cpi", ""))
        if not chapters:
            raise RequestError("目标课程没有读取到章节任务点，请确认课程已开课。")
        max_rounds = max(1, min(5, int(self.cfg.get("max_chapter_rounds", 3))))
        total_chapters = len(chapters)
        self.logger.info("开始处理课程《%s》，共 %d 章（最多自动巡检 %d 轮）。", course["course_name"], total_chapters, max_rounds)
        if (
            self.cfg.get("enable_quiz", True)
            and not self.cfg.get("tiku", {}).get("enabled")
            and not (self.cfg.get("llm", {}).get("enabled") and self.cfg.get("llm", {}).get("api_key"))
        ):
            self.logger.info("提示：当前未启用外部题库与大模型，章节测验仅查询本地已缓存答案。")

        for round_idx in range(1, max_rounds + 1):
            self._check_control()
            errors_before = int(self.state.data.get("counters", {}).get("errors", 0))
            incomplete_in_round = 0
            if round_idx > 1:
                self.logger.info("开始第 %d/%d 轮补漏巡检…", round_idx, max_rounds)
                self.state.update(
                    counters={
                        "chapters_scanned": 0,
                        "cards_seen": 0,
                    }
                )
            for index, chapter in enumerate(chapters, 1):
                self._check_control()
                title = chapter.get("chapter_title", f"章节 {index}")
                self.state.update(
                    phase="scanning",
                    current_chapter=title,
                    progress_text=f"第 {round_idx} 轮：扫描第 {index}/{total_chapters} 章：{title}",
                    persist=(index == 1 or index == total_chapters),
                )
                try:
                    _, chapter_incomplete = self._process_chapter(course, chapter)
                    incomplete_in_round += chapter_incomplete
                    self.state.inc("chapters_scanned", persist=False)
                except (InterruptedError, LoginExpiredError):
                    raise
                except Exception as exc:
                    self.state.inc("errors")
                    self.logger.warning("章节 %s 处理失败，跳过：%s", title, exc)
            self.state.save()
            errors_after = int(self.state.data.get("counters", {}).get("errors", 0))
            if errors_after == errors_before and incomplete_in_round == 0:
                break
            if round_idx < max_rounds:
                self.logger.info(
                    "第 %d 轮结束（本轮报错 %d 次，未完全通过任务点 %d 个），3 秒后进入下一轮补漏。",
                    round_idx,
                    errors_after - errors_before,
                    incomplete_in_round,
                )
                time.sleep(3.0)

        # 最后再扫一次作业列表，处理未嵌入章节的测验。
        if self.cfg.get("enable_quiz", True):
            self._process_standalone_works(course)
        self.state.update(
            running=False,
            phase="done",
            finished_at=time.time(),
            progress_text="目标课程任务点处理完成。",
        )
        self.logger.info("课程《%s》处理完成。", course["course_name"])

    def _process_chapter(self, course: Dict[str, Any], chapter: Dict[str, Any]) -> Tuple[int, int]:
        kid = chapter["knowledge_id"]
        cpi = course.get("cpi", "") or str(self.client.uid or "")
        # 同一章节可能有多页标签（例如 page=0 学习目标无附件，page=1 视频，page=2 章节测验）。
        # 只要 has_page 为 True 就必须继续往后翻页，不能因为 page=0 的 cards 为空就提前退出。
        page = 0
        seen_job_ids: set[str] = set()
        handled_count = 0
        incomplete_count = 0
        while page < 10:
            self._check_control()
            result = self.client.get_chapter_cards(course["course_id"], course["clazz_id"], kid, cpi=cpi, page=page)
            if not result.get("has_page"):
                break
            cards = result.get("cards", [])
            if cards:
                self.state.inc("cards_seen", len(cards), persist=False)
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
                is_active_job = card.get("job") is True or card.get("isJob") is True
                is_already_passed = card.get("isPassed") is True or card.get("isFinished") is True
                if not is_active_job or is_already_passed:
                    if "video" in card_type and is_already_passed:
                        self._inc_done_once("video_done", jobid)
                    elif "audio" in card_type and is_already_passed:
                        self._inc_done_once("audio_done", jobid)
                    elif "work" in card_type:
                        self._inc_done_once("quiz_done", jobid)
                    continue
                try:
                    handled_count += 1
                    completed = self._process_card(course, chapter, card)
                    if not completed:
                        incomplete_count += 1
                except (InterruptedError, LoginExpiredError):
                    raise
                except Exception as exc:
                    self.state.inc("errors")
                    incomplete_count += 1
                    self.logger.warning("任务点 %s 处理失败：%s", jobid, exc)
            page += 1
        return handled_count, incomplete_count

    def _process_card(self, course: Dict[str, Any], chapter: Dict[str, Any], card: Dict[str, Any]) -> bool:
        prop = card.get("property") or {}
        jobid = str(card.get("jobid") or card.get("_jobid") or prop.get("jobid") or "")
        card_type = str(card.get("type") or card.get("cardType") or prop.get("module") or "").lower()
        if card_type == "workid":
            card_type = "work"
        ch_title = chapter.get("chapter_title", "")
        if "video" in card_type and self.cfg.get("enable_video", True):
            v_name = prop.get("name") or ch_title or jobid
            self.state.update(phase="video", current_job=f"视频：{v_name}", progress_text=f"正在初始化视频《{v_name}》…")
            passed = self._do_video(card, chapter_title=ch_title)
            if passed:
                self._inc_done_once("video_done", jobid)
                return True
            self.logger.warning("视频《%s》到达末尾仍未获得服务端 isPassed=True，留待下一轮补漏。", v_name)
            return False
        if "audio" in card_type and self.cfg.get("enable_audio", True):
            a_name = prop.get("name") or ch_title or jobid
            self.state.update(phase="audio", current_job=f"音频：{a_name}", progress_text=f"正在后台完成音频《{a_name}》…")
            passed = self._do_audio(card, chapter_title=ch_title)
            if passed:
                self._inc_done_once("audio_done", jobid)
                return True
            return False
        if any(x in card_type for x in ("document", "pdf", "ppt", "read")) and self.cfg.get("enable_document", True):
            self.state.update(phase="document", current_job=f"文档任务 {jobid}", progress_text="正在提交文档阅读完成状态…")
            self.client.document_progress(card)
            self._inc_done_once("document_done", jobid)
            return True
        if "work" in card_type and self.cfg.get("enable_quiz", True):
            if jobid in self._skipped_quiz_keys:
                return True
            self.state.update(phase="quiz", current_job=f"章节测验 {jobid}", progress_text="正在处理章节测验…")
            completed = self._do_chapter_work(course, chapter, card)
            if completed:
                self._inc_done_once("quiz_done", jobid)
                return True
            self._skipped_quiz_keys.add(jobid)
            self.state.inc("quiz_skipped")
            # 主动按策略跳过（如仅预演不提交或低于覆盖率阈值）不应触发无意义的死循环重刷
            return True
        self.logger.info("跳过未启用或未识别的任务点类型：%s", card_type)
        return True

    def _send_media_hb_with_retry(self, card: Dict[str, Any], pt: int, drag: int, label: str, *, is_audio: bool = False) -> Dict[str, Any]:
        last_err: Optional[Exception] = None
        for retry_idx in range(6):
            self._check_control()
            try:
                if is_audio:
                    return self.client.audio_progress(card, pt, is_drag=drag)
                return self.client.video_progress(card, pt, is_drag=drag)
            except (LoginExpiredError, RiskControlError):
                raise
            except Exception as exc:
                last_err = exc
                self.logger.warning("%s心跳网络波动（第 %d/6 次重试）：%s", label, retry_idx + 1, exc)
                wait_s = min(15.0, 3.0 * (retry_idx + 1))
                waited = 0.0
                while waited < wait_s:
                    self._check_control()
                    step = min(0.5, wait_s - waited)
                    time.sleep(step)
                    waited += step
        raise RequestError(f"{label}连续心跳失败：{last_err}")

    def _do_video(self, card: Dict[str, Any], chapter_title: str = "") -> bool:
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
        forbid_double = prop.get("doublespeed") == 0 or defaults.get("schooldoublespeed") == 0
        speed = 1.0 if forbid_double else cfg_speed
        # 严格控制单次心跳步长 <= 58 秒，防止 sleep(60) + 网络延迟 > 60s 导致服务端丢弃该周期累计时长
        interval = min(58, max(25, int(self.cfg.get("report_interval_sec", 58))))
        played = int(card.get("play_time_sec") or int(float(card.get("playTime") or card.get("headOffset") or 0) / 1000))
        current = 0 if played >= duration else max(0, played)
        self.logger.info("开始观看视频《%s》（章节：%s）：总时长 %ds，起点 %ds，有效倍速 %.1fx。", v_name, chapter_title, duration, current, speed)

        # 2. 发送 play 事件（isdrag=3）开启服务端本次播放计时会话
        last_req_ts = time.monotonic()
        init_res = self._send_media_hb_with_retry(card, current, 3, f"视频《{v_name}》")
        req_cost = time.monotonic() - last_req_ts
        if init_res.get("isPassed") is True:
            self.logger.info("视频《%s》服务端已标记通过。", v_name)
            return True

        # 3. 按真实心跳周期循环推进；若到达末尾仍未 isPassed，最多允许从 0 回绕补看 1 轮
        passed = False
        for pass_round in range(2):
            if pass_round > 0:
                current = 0
                self.logger.info("视频《%s》已达末尾但累计有效时长差少量周期，从 0s 自动补齐…", v_name)
                last_req_ts = time.monotonic()
                res0 = self._send_media_hb_with_retry(card, 0, 3, f"视频《{v_name}》")
                req_cost = time.monotonic() - last_req_ts
                if res0.get("isPassed") is True:
                    passed = True
                    break

            while current < duration:
                if self._check_control():
                    # 暂停后恢复：先重发 play 事件（isdrag=3）重置服务端计时窗口，防止超过 60s 丢弃时长。
                    t_resume = time.monotonic()
                    res_resume = self._send_media_hb_with_retry(card, current, 3, f"视频《{v_name}》")
                    req_cost = time.monotonic() - t_resume
                    if res_resume.get("isPassed") is True:
                        passed = True
                        break
                remaining_video_sec = duration - current
                step_video_sec = min(int(round(interval * speed)), remaining_video_sec)
                wait_real_sec = max(1.0, (step_video_sec / speed) - min(2.5, req_cost))
                # 使用单调时钟截止点锚定真实等待时长，消除 Windows 定时器粒度累加漂移。
                wait_start = time.monotonic()
                deadline = wait_start + wait_real_sec
                restarted_after_pause = False
                while True:
                    if self._check_control():
                        t_resume = time.monotonic()
                        res_resume = self._send_media_hb_with_retry(card, current, 3, f"视频《{v_name}》")
                        req_cost = time.monotonic() - t_resume
                        if res_resume.get("isPassed") is True:
                            passed = True
                            restarted_after_pause = True
                            break
                        wait_real_sec = max(1.0, (step_video_sec / speed) - min(2.5, req_cost))
                        wait_start = time.monotonic()
                        deadline = wait_start + wait_real_sec
                    now = time.monotonic()
                    rem = deadline - now
                    if rem <= 0:
                        break
                    time.sleep(min(1.0, rem))
                    elapsed_real = min(wait_real_sec, time.monotonic() - wait_start)
                    est = min(duration, current + int(round(elapsed_real * speed)))
                    pct = (est / duration * 100.0) if duration else 100.0
                    # 每秒进度仅更新内存，避免高频写盘损耗 SSD 及触发 Windows 文件锁异常。
                    self.state.update(
                        persist=False,
                        progress_text=f"[{chapter_title}] 正在观看《{v_name}》：{est}/{duration} 秒 ({pct:.1f}%)",
                    )
                if restarted_after_pause and passed:
                    break
                current = min(duration, current + step_video_sec)
                drag_flag = 4 if current >= duration else 0
                t0 = time.monotonic()
                result = self._send_media_hb_with_retry(card, current, drag_flag, f"视频《{v_name}》")
                req_cost = time.monotonic() - t0
                pct = (current / duration * 100.0) if duration else 100.0
                self.logger.info("视频《%s》心跳已落库：%d/%d 秒 (%.1f%%)，isPassed=%s", v_name, current, duration, pct, result.get("isPassed"))
                self.state.update(
                    persist=True,
                    progress_text=f"[{chapter_title}] 已同步《{v_name}》：{current}/{duration} 秒 ({pct:.1f}%)",
                )
                if result.get("isPassed") is True:
                    passed = True
                    break
            if passed:
                break

        self.logger.info("视频《%s》观看完成（isPassed=%s）。", v_name, passed)
        return passed

    def _do_audio(self, card: Dict[str, Any], chapter_title: str = "") -> bool:
        prop = card.get("property") or {}
        a_name = prop.get("name") or chapter_title or str(card.get("jobid") or "音频")
        self.client.ensure_video_status(card)
        duration = int(float(card.get("duration") or prop.get("duration") or card.get("attDuration") or 0))
        if duration <= 0:
            res = self._send_media_hb_with_retry(card, 0, 4, f"音频《{a_name}》", is_audio=True)
            return bool(res.get("isPassed", True))
        speed = max(1.0, min(2.0, float(self.cfg.get("speed", 1.0))))
        interval = min(58, max(25, int(self.cfg.get("report_interval_sec", 58))))
        current = 0
        t0 = time.monotonic()
        init_res = self._send_media_hb_with_retry(card, 0, 3, f"音频《{a_name}》", is_audio=True)
        req_cost = time.monotonic() - t0
        if init_res.get("isPassed") is True:
            return True
        passed = False
        while current < duration:
            if self._check_control():
                t_resume = time.monotonic()
                res_resume = self._send_media_hb_with_retry(card, current, 3, f"音频《{a_name}》", is_audio=True)
                req_cost = time.monotonic() - t_resume
                if res_resume.get("isPassed") is True:
                    passed = True
                    break
            remaining = duration - current
            step_sec = min(int(round(interval * speed)), remaining)
            wait_sec = max(1.0, (step_sec / speed) - min(2.5, req_cost))
            wait_start = time.monotonic()
            deadline = wait_start + wait_sec
            restarted_after_pause = False
            while True:
                if self._check_control():
                    t_resume = time.monotonic()
                    res_resume = self._send_media_hb_with_retry(card, current, 3, f"音频《{a_name}》", is_audio=True)
                    req_cost = time.monotonic() - t_resume
                    if res_resume.get("isPassed") is True:
                        passed = True
                        restarted_after_pause = True
                        break
                    wait_sec = max(1.0, (step_sec / speed) - min(2.5, req_cost))
                    wait_start = time.monotonic()
                    deadline = wait_start + wait_sec
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                time.sleep(min(1.0, rem))
                elapsed_real = min(wait_sec, time.monotonic() - wait_start)
                est = min(duration, current + int(round(elapsed_real * speed)))
                self.state.update(persist=False, progress_text=f"音频《{a_name}》进度 {est}/{duration} 秒")
            if restarted_after_pause and passed:
                break
            current = min(duration, current + step_sec)
            drag_flag = 4 if current >= duration else 0
            t1 = time.monotonic()
            res = self._send_media_hb_with_retry(card, current, drag_flag, f"音频《{a_name}》", is_audio=True)
            req_cost = time.monotonic() - t1
            self.state.update(persist=True, progress_text=f"音频《{a_name}》已同步 {current}/{duration} 秒")
            if res.get("isPassed") is True:
                passed = True
                break
        return passed or current >= duration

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
                completed = self._do_work(work["work_id"], work["course_id"], work["clazz_id"], work.get("cpi", ""), work=work)
                if completed:
                    self._inc_done_once("quiz_done", f"standalone:{work['work_id']}")
                else:
                    self.state.inc("quiz_skipped")
            except Exception as exc:
                self.state.inc("quiz_skipped")
                self.logger.warning("作业 %s 处理失败：%s", work.get("title"), exc)

    def _do_work(
        self,
        work_id: str,
        course_id: str,
        clazz_id: str,
        cpi: str = "",
        card: Optional[Dict[str, Any]] = None,
        work: Optional[Dict[str, Any]] = None,
    ) -> bool:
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
            resp = self.client.get(
                url,
                referer=f"https://mooc1.chaoxing.com/mycourse/studentcourse?courseid={course_id}&clazzid={clazz_id}&cpi={cpi}",
            )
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
        if mode == "always_draft":
            self.logger.info("作业 %s 当前策略为“仅预演不提交”，答案已缓存在本地题库，不会自动交卷。", work_id)
            return False
        should_submit = mode == "always_submit" or (mode == "auto" and total > 0 and solved_count / total >= min_ratio)
        if not should_submit:
            self.logger.info("作业 %s 求解覆盖率 %.0f%% 低于阈值，暂不提交。", work_id, solved_count / total * 100 if total else 0)
            return False
        submit_data = build_work_submit_data(questions, answers, hidden)
        submit_url = self._extract_submit_url(html, base_url=referer) or (
            f"https://mooc1.chaoxing.com/mooc-ans/work/addStudentWorkNewWeb"
            f"?_classId={clazz_id}&courseid={course_id}&workid={work_id}&ua=pc&formType=post&saveStatus=1&version=1"
        )
        result = self.client.submit_work(submit_url, submit_data, referer=referer or submit_url)
        if result.get("status") is False or result.get("success") is False:
            raise RequestError(f"作业提交失败：{result.get('mes') or result.get('msg') or result}")
        self.logger.info("作业 %s 已提交。", work_id)
        return True

    @staticmethod
    def _extract_submit_url(html: str, base_url: Optional[str] = None) -> Optional[str]:
        import re
        from urllib.parse import urljoin
        from bs4 import BeautifulSoup

        action = ""
        if html:
            soup = BeautifulSoup(html, "html.parser")
            form = (
                soup.select_one('form#form1[action], form[name="form1"][action]')
                or soup.select_one('form[action*="StudentWork"], form[action*="submitWork"], form[action*="work/"]')
            )
            if form and form.get("action"):
                action = str(form.get("action")).strip()
        if not action and html:
            m = re.search(
                r"(?:url|action)\s*[:=]\s*['\"]([^'\"]*(?:addStudentWorkNewWeb|addStudentWorkNew|saveStudentWork|submitWork|work/submit)[^'\"]*)['\"]",
                html,
                re.I,
            )
            if m:
                action = m.group(1).strip()
        if not action:
            return None
        resolved = urljoin(base_url or "https://mooc1.chaoxing.com/mooc-ans/work/", action)
        # 对齐官方 confirmSubmitWork() -> version(document.form1.action) 追加参数
        if "addStudentWork" in resolved:
            for k, v in (("ua", "pc"), ("formType", "post"), ("saveStatus", "1"), ("version", "1")):
                if f"{k}=" not in resolved:
                    sep = "&" if "?" in resolved else "?"
                    resolved = f"{resolved}{sep}{k}={v}"
        return resolved

    @staticmethod
    def _questions_from_api(detail: Dict[str, Any]) -> List[Dict[str, Any]]:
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
                    options.append(
                        {
                            "label": str(opt.get("label") or opt.get("key") or chr(65 + j)),
                            "value": opt.get("value") or opt.get("key") or chr(65 + j),
                            "text": clean_text(opt.get("text") or opt.get("content") or opt.get("name") or ""),
                        }
                    )
                else:
                    options.append({"label": chr(65 + j), "value": chr(65 + j), "text": clean_text(opt)})
            real_id = str(item.get("id") or item.get("questionId") or "").strip()
            result.append(
                {
                    "id": real_id or str(i + 1),
                    "has_real_id": bool(real_id),
                    "type": str(item.get("type") if item.get("type") is not None else item.get("questionType", "")),
                    "title": clean_text(item.get("title") or item.get("question") or item.get("stem") or item.get("name") or ""),
                    "options": options,
                    "input_names": [],
                }
            )
        return result
