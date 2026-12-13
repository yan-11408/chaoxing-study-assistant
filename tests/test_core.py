from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cx_bot.client as client_mod
import cx_bot.config as config_mod
import cx_bot.web as web_mod
import cx_bot.worker as worker_mod
from cx_bot.client import ChaoxingClient, LoginExpiredError
from cx_bot.work import AnswerSolver, QuestionBank, build_work_submit_data, parse_questions_from_work_html
from cx_bot.worker import CourseWorker, TaskState


class _TempEnvMixin:
    """将配置、Cookie、状态与题库隔离到独立临时目录，避免污染工作区。"""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.data_dir = self.tmp / "data"
        self.logs_dir = self.tmp / "logs"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.cfg_path = self.tmp / "config.json"
        self.local_cfg_path = self.tmp / "config.local.json"
        self.cookies_path = self.data_dir / "cookies.json"
        self.state_path = self.data_dir / "state.json"
        self.bank_path = self.data_dir / "question_bank.db"
        self.token_path = self.data_dir / "panel.token"

        self._patches = [
            mock.patch.object(config_mod, "DATA_DIR", self.data_dir),
            mock.patch.object(config_mod, "LOGS_DIR", self.logs_dir),
            mock.patch.object(config_mod, "CONFIG_PATH", self.cfg_path),
            mock.patch.object(config_mod, "CONFIG_LOCAL_PATH", self.local_cfg_path),
            mock.patch.object(config_mod, "COOKIES_PATH", self.cookies_path),
            mock.patch.object(config_mod, "STATE_PATH", self.state_path),
            mock.patch.object(config_mod, "BANK_DB_PATH", self.bank_path),
            mock.patch.object(config_mod, "PANEL_TOKEN_PATH", self.token_path),
            mock.patch.object(client_mod, "COOKIES_PATH", self.cookies_path),
            mock.patch.object(web_mod, "COOKIES_PATH", self.cookies_path),
            mock.patch.object(web_mod, "PANEL_TOKEN_PATH", self.token_path),
            mock.patch.object(worker_mod, "STATE_PATH", self.state_path),
        ]
        for p in self._patches:
            p.start()
        web_mod._client = None
        web_mod._worker = None
        web_mod._qr_session = {}

    def tearDown(self) -> None:
        if web_mod._worker is not None:
            web_mod._worker.close()
        web_mod._client = None
        web_mod._worker = None
        for p in reversed(self._patches):
            p.stop()
        self._tmpdir.cleanup()


class ConfigAndWebTests(_TempEnvMixin, unittest.TestCase):
    def test_config_writes_to_local_and_strips_ui_fields(self) -> None:
        cfg = config_mod.load_config()
        self.assertTrue(self.cfg_path.exists())
        self.assertFalse(self.local_cfg_path.exists())

        cfg["speed"] = 5.0  # 应被裁剪为 2.0
        cfg["report_interval_sec"] = 5  # 应被裁剪为 25
        cfg["llm"]["has_api_key"] = True
        cfg["llm"]["api_key_masked"] = "sk-****1234"
        saved = config_mod.save_config(cfg)

        self.assertEqual(saved["speed"], 2.0)
        self.assertEqual(saved["report_interval_sec"], 25)
        self.assertTrue(self.local_cfg_path.exists())
        raw_local = json.loads(self.local_cfg_path.read_text(encoding="utf-8"))
        self.assertNotIn("has_api_key", raw_local["llm"])
        self.assertNotIn("api_key_masked", raw_local["llm"])
        self.assertNotIn("enable_video_inline_quiz", raw_local)
        # 确保基础 config.json 未被用户配置污染
        raw_base = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(raw_base["speed"], 1.0)

    def test_web_csrf_token_and_host_guard(self) -> None:
        tc = web_mod.app.test_client()
        # /api/probe 不应泄露 token
        probe = tc.get("/api/probe").get_json()
        self.assertTrue(probe["ok"])
        self.assertNotIn("token", probe)

        # 未携带 X-Panel-Token 的 POST 必须返回 403
        resp_no_tok = tc.post("/api/target", json={"course_id": "100"})
        self.assertEqual(resp_no_tok.status_code, 403)

        # 错误 Token 返回 403
        resp_bad_tok = tc.post("/api/target", json={"course_id": "100"}, headers={"X-Panel-Token": "wrong"})
        self.assertEqual(resp_bad_tok.status_code, 403)

        # 跨站 Origin 返回 403
        resp_origin = tc.post(
            "/api/target",
            json={"course_id": "100"},
            headers={"X-Panel-Token": web_mod._panel_token, "Origin": "https://evil.example"},
        )
        self.assertEqual(resp_origin.status_code, 403)

        # 非本机 Host 头（DNS Rebinding）返回 403
        resp_host = tc.get("/api/status", headers={"Host": "evil.example:18628"})
        self.assertEqual(resp_host.status_code, 403)

        # 合法令牌与本机 Host 放行
        resp_ok = tc.post(
            "/api/target",
            json={"course_id": "100", "clazz_id": "200", "course_name": "测试课"},
            headers={"X-Panel-Token": web_mod._panel_token},
        )
        self.assertEqual(resp_ok.status_code, 200)
        self.assertTrue(resp_ok.get_json()["ok"])

    def test_logout_clears_memory_uid_and_cookie_file(self) -> None:
        self.cookies_path.write_text(
            json.dumps({"uid": 123456, "name": "张三", "cookies": [{"name": "_uid", "value": "123456"}]}),
            encoding="utf-8",
        )
        tc = web_mod.app.test_client()
        before = tc.get("/api/status").get_json()["state"]
        self.assertTrue(before["logged_in"])
        self.assertEqual(before["uid"], 123456)

        resp = tc.post("/api/logout", json={}, headers={"X-Panel-Token": web_mod._panel_token})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(self.cookies_path.exists())

        after = tc.get("/api/status").get_json()["state"]
        self.assertFalse(after["logged_in"])
        self.assertIsNone(after["uid"])
        self.assertIsNone(after["user_name"])

    def test_target_and_config_hot_reload_without_restart(self) -> None:
        tc = web_mod.app.test_client()
        headers = {"X-Panel-Token": web_mod._panel_token}
        client = web_mod.get_client()
        fake_courses = [
            {"course_id": "101", "clazz_id": "201", "course_name": "操作系统"},
            {"course_id": "102", "clazz_id": "202", "course_name": "计算机网络"},
        ]

        # 1. 锁定课程后无需重启，choose_target_course 立即命中新课程
        tc.post("/api/target", json={"course_id": "102", "clazz_id": "202", "course_name": "计算机网络"}, headers=headers)
        with mock.patch.object(client, "get_course_list", return_value=fake_courses):
            chosen = client.choose_target_course()
        self.assertEqual(chosen["course_id"], "102")

        # 2. 解除锁定并改用关键词，同样实时生效
        tc.post("/api/target", json={"course_id": "", "clazz_id": "", "course_name": ""}, headers=headers)
        tc.post("/api/config", json={"target_course_keywords": ["操作系统"], "speed": 1.5}, headers=headers)
        with mock.patch.object(client, "get_course_list", return_value=fake_courses):
            chosen2 = client.choose_target_course()
        self.assertEqual(chosen2["course_id"], "101")
        self.assertEqual(client.cfg["speed"], 1.5)


class QuestionBankAndHtmlTests(_TempEnvMixin, unittest.TestCase):
    def test_no_cross_quiz_collision_for_synthetic_ids(self) -> None:
        bank = QuestionBank(self.bank_path)
        try:
            q1_opts = [{"label": "A", "text": "TCP"}, {"label": "B", "text": "UDP"}]
            q2_opts = [{"label": "A", "text": "栈"}, {"label": "B", "text": "队列"}]
            # 两道不同测验的题都没有真实平台 ID（合成 ID 同为 "1"）
            bank.save("1", "哪种协议面向连接？", "0", q1_opts, "A", "llm", 0.95, has_real_id=False)
            hit_q2 = bank.get("1", "哪种结构先进先出？", "0", q2_opts, has_real_id=False)
            self.assertIsNone(hit_q2)

            hit_q1 = bank.get("1", "哪种协议面向连接？", "0", q1_opts, has_real_id=False)
            self.assertIsNotNone(hit_q1)
            self.assertEqual(hit_q1["answer"], "A")
        finally:
            bank.close()

    def test_choice_answer_remaps_when_options_shuffled(self) -> None:
        bank = QuestionBank(self.bank_path)
        try:
            orig_opts = [
                {"label": "A", "text": "北京"},
                {"label": "B", "text": "上海"},
                {"label": "C", "text": "广州"},
            ]
            bank.save("987654321", "中国的首都是？", "0", orig_opts, "A", "tiku", 0.9, has_real_id=True)

            shuffled_opts = [
                {"label": "A", "text": "广州"},
                {"label": "B", "text": "上海"},
                {"label": "C", "text": "北京"},
            ]
            hit = bank.get("987654321", "中国的首都是？", "0", shuffled_opts, has_real_id=True)
            self.assertIsNotNone(hit)
            self.assertEqual(hit["answer"], "C")

            # 多选题乱序重映射
            m_orig = [
                {"label": "A", "text": "HTTP"},
                {"label": "B", "text": "DNS"},
                {"label": "C", "text": "IP"},
            ]
            bank.save("987654322", "属于应用层协议的是？", "1", m_orig, ["A", "B"], "llm", 0.9, has_real_id=True)
            m_shuf = [
                {"label": "A", "text": "IP"},
                {"label": "B", "text": "DNS"},
                {"label": "C", "text": "HTTP"},
            ]
            m_hit = bank.get("987654322", "属于应用层协议的是？", "1", m_shuf, has_real_id=True)
            self.assertIsNotNone(m_hit)
            self.assertEqual(m_hit["answer"], ["B", "C"])
        finally:
            bank.close()

    def test_parse_work_html_and_build_submit_data(self) -> None:
        html = """
        <form>
          <input type="hidden" name="courseId" value="1001" />
          <div class="questionLi" data-questionid="555001" data-type="0">
            <h3 class="questionName">1+1=?</h3>
            <div class="answerBg"><input type="radio" name="answer555001" value="A" /> A. 1</div>
            <div class="answerBg"><input type="radio" name="answer555001" value="B" /> B. 2</div>
          </div>
          <div class="questionLi" data-type="0">
            <h3 class="questionName">无ID题</h3>
            <div class="answerBg"><input type="radio" name="opt_x" value="A" /> A. 甲</div>
            <div class="answerBg"><input type="radio" name="opt_x" value="B" /> B. 乙</div>
          </div>
        </form>
        """
        questions, hidden = parse_questions_from_work_html(html)
        self.assertEqual(hidden, {"courseId": "1001"})
        self.assertEqual(len(questions), 2)
        self.assertTrue(questions[0]["has_real_id"])
        self.assertEqual(questions[0]["id"], "555001")
        self.assertFalse(questions[1]["has_real_id"])
        submit = build_work_submit_data(questions, {"555001": "B"}, hidden)
        self.assertEqual(submit["answer555001"], "B")
        self.assertEqual(submit["courseId"], "1001")

    def test_nested_html_deduplication_mooc2_and_hidden_placeholder_override(self) -> None:
        html = """
        <form>
          <input type="hidden" name="answer88001" value="" />
          <input type="hidden" name="answer88002" value="" />
          <div class="TiMu">
            <div class="questionLi" data-questionid="88001" data-type="0">
              <h3 class="questionName">嵌套选项题</h3>
              <ul>
                <li class="answerBg"><div class="answer_p"><input type="radio" name="answer88001" value="A" /> A. 错项</div></li>
                <li class="answerBg"><div class="answer_p"><input type="radio" name="answer88001" value="B" /> B. 正解</div></li>
              </ul>
            </div>
          </div>
          <div class="questionLi" data-questionid="88002" data-type="0">
            <h3 class="questionName">新版无radio题</h3>
            <input type="hidden" name="answer88002" value="" />
            <div class="stem_answer">
              <div class="answerBg" data="A">A. 选项甲</div>
              <div class="answerBg" data="B">B. 选项乙</div>
            </div>
          </div>
        </form>
        """
        questions, hidden = parse_questions_from_work_html(html)
        # 父容器 .TiMu 不应造成重复解析
        self.assertEqual(len(questions), 2)
        # 嵌套 .answerBg > .answer_p 不应把 2 个选项解析成 4 个
        self.assertEqual(len(questions[0]["options"]), 2)
        # mooc2 div.answerBg[data] 正确提取选项
        self.assertEqual([o["label"] for o in questions[1]["options"]], ["A", "B"])

        # hidden 含空串占位时，单选题提交值应直接覆盖为字符串 "B"，不能变成 ["", "B"]
        submit = build_work_submit_data(questions, {"88001": "B", "88002": "A"}, hidden)
        self.assertEqual(submit["answer88001"], "B")
        self.assertEqual(submit["answer88002"], "A")

    def test_tiku_judge_false_and_llm_wrapped_json(self) -> None:
        bank = QuestionBank(self.bank_path)
        try:
            cfg = config_mod.load_config()
            cfg["tiku"]["enabled"] = True
            cfg["tiku"]["url"] = "https://tiku.example/api"
            solver = AnswerSolver(cfg, bank)
            fake_tiku_resp = mock.MagicMock()
            fake_tiku_resp.json.return_value = {"data": {"answer": False}}
            with mock.patch.object(solver.http, "post", return_value=fake_tiku_resp):
                res = solver.solve({"id": "777001", "type": "3", "title": "太阳从西边升起", "options": []})
            self.assertIs(res["answer"], False)
            self.assertEqual(res["source"], "tiku")

            cfg2 = config_mod.load_config()
            cfg2["llm"]["enabled"] = True
            cfg2["llm"]["api_key"] = "sk-test-key"
            solver2 = AnswerSolver(cfg2, bank)
            fake_llm_resp = mock.MagicMock()
            fake_llm_resp.json.return_value = {
                "choices": [{"message": {"content": '好的，答案如下：\n{"answer":"B","confidence":0.92}\n请参考'}}]
            }
            with mock.patch.object(solver2.http, "post", return_value=fake_llm_resp):
                res2 = solver2.solve(
                    {
                        "id": "777002",
                        "type": "0",
                        "title": "测试题",
                        "options": [{"label": "A", "text": "甲"}, {"label": "B", "text": "乙"}],
                    }
                )
            self.assertEqual(res2["answer"], "B")
            solver.http.close()
            solver2.http.close()
        finally:
            bank.close()


class WorkerAndClientTests(_TempEnvMixin, unittest.TestCase):
    def test_task_state_non_persistent_update_skips_disk_write(self) -> None:
        st = TaskState()
        with mock.patch.object(st, "save") as mock_save:
            st.update(persist=False, progress_text="10/100 秒")
            self.assertEqual(st.data["progress_text"], "10/100 秒")
            mock_save.assert_not_called()

            st.update(persist=True, progress_text="60/100 秒")
            mock_save.assert_called_once()

    def test_worker_multi_round_retries_incomplete_video(self) -> None:
        cfg = config_mod.load_config()
        cfg["max_chapter_rounds"] = 3
        cfg["enable_quiz"] = False
        client = mock.MagicMock(spec=ChaoxingClient)
        client.uid = 42
        client.is_login.return_value = True
        client.choose_target_course.return_value = {"course_id": "1", "clazz_id": "2", "cpi": "3", "course_name": "测试"}
        client.get_chapter_list.return_value = [{"knowledge_id": "10", "chapter_title": "第一章"}]

        # 第一轮未通过，第二轮通过
        card_round_1 = {"jobid": "job1", "job": True, "isPassed": False, "type": "video", "property": {"name": "第一节"}}
        card_round_2 = {"jobid": "job1", "job": True, "isPassed": False, "type": "video", "property": {"name": "第一节"}}
        client.get_chapter_cards.side_effect = [
            {"has_page": True, "cards": [card_round_1]},
            {"has_page": False, "cards": []},
            {"has_page": True, "cards": [card_round_2]},
            {"has_page": False, "cards": []},
        ]
        worker = CourseWorker(client=client, config=cfg)
        try:
            with mock.patch.object(worker, "_do_video", side_effect=[False, True]) as mock_video, mock.patch(
                "cx_bot.worker.time.sleep"
            ):
                worker._run()
            self.assertEqual(mock_video.call_count, 2)
            self.assertEqual(worker.state.data["counters"]["video_done"], 1)
            self.assertEqual(worker.state.data["phase"], "done")
        finally:
            worker.close()

    def test_client_401_and_login_redirect_and_balanced_json(self) -> None:
        client = ChaoxingClient(config_mod.load_config())
        # 1. _balanced_json 含转义引号和嵌套括号
        sample = 'var mArg = {"defaults":{"title":"a}b\\"c"},"attachments":[{"jobid":"1"}]}; var x = 1;'
        raw = client._balanced_json(sample, sample.index("{"))
        self.assertEqual(json.loads(raw)["defaults"]["title"], 'a}b"c')

        # 2. HTTP 401 抛出 LoginExpiredError
        fake_401 = mock.MagicMock(status_code=401)
        with mock.patch.object(client.session, "request", return_value=fake_401):
            with self.assertRaises(LoginExpiredError):
                client._request("GET", "https://mooc1.chaoxing.com/test", retries=1)

        # 3. is_login 遇到重定向登录页返回 False 并清空 uid
        client.uid = 999
        fake_login_redirect = mock.MagicMock(url="https://passport2.chaoxing.com/login", text='<form id="loginForm"></form>')
        with mock.patch.object(client, "get", return_value=fake_login_redirect):
            self.assertFalse(client.is_login())
            self.assertIsNone(client.uid)

    def test_account_switch_and_login_expired_propagation_and_chapter_noise(self) -> None:
        client = ChaoxingClient(config_mod.load_config())
        # 1. 切号扫码时必须以新 uid 覆盖旧 uid，不串号
        client.uid = 111111
        client.name = "旧账号"
        with mock.patch.object(client, "post_json", return_value={"status": True, "uid": "222222"}), mock.patch.object(
            client, "is_login", return_value=True
        ):
            res = client.check_qr_code("u", "e")
        self.assertEqual(client.uid, 222222)
        self.assertEqual(res["uid"], 222222)

        # 2. 多 URL 兜底循环遇到登录页重定向必须抛出 LoginExpiredError，不能被吞成 RequestError
        fake_login = mock.MagicMock(url="https://passport2.chaoxing.com/login", text='<form id="loginForm"></form>')
        with mock.patch.object(client, "get", return_value=fake_login):
            with self.assertRaises(LoginExpiredError):
                client.get_course_list()
            with self.assertRaises(LoginExpiredError):
                client.get_chapter_list("1", "2")
            with self.assertRaises(LoginExpiredError):
                client.get_chapter_cards("1", "2", "3")
            with self.assertRaises(LoginExpiredError):
                client.get_question_list("1", "2")

        # 3. 结构化解析出章节后，不再用正则误抓脚本中的假 chapterId
        fake_ch_html = (
            '<a href="/mycourse/studentstudy?chapterId=123456" title="第一章">第一章</a>'
            '<script>var demo = "chapterId=999999";</script>'
        )
        fake_ch_resp = mock.MagicMock(url="https://mooc1.chaoxing.com/mycourse/studentcourse", text=fake_ch_html)
        with mock.patch.object(client, "get", return_value=fake_ch_resp):
            chapters = client.get_chapter_list("1", "2")
        self.assertEqual([c["knowledge_id"] for c in chapters], ["123456"])

    def test_video_pause_resume_resends_play_heartbeat(self) -> None:
        cfg = config_mod.load_config()
        cfg["report_interval_sec"] = 25
        client = mock.MagicMock(spec=ChaoxingClient)
        client.ensure_video_status.return_value = {"dtoken": "a" * 32, "duration": 20}
        sent_drags: list[int] = []

        def _fake_progress(card, pt, is_drag=0):
            sent_drags.append(is_drag)
            return {"status": True, "isPassed": (is_drag == 4)}

        client.video_progress.side_effect = _fake_progress
        worker = CourseWorker(client=client, config=cfg)
        try:
            card = {"jobid": "j1", "duration": 20, "property": {"name": "测试视频", "doublespeed": 0}}
            # 模拟进入视频循环后经历了一次暂停恢复（内层第一次 _check_control 返回 True），并使用递增假时钟
            check_calls = iter([False, False, True, False, False, False])
            fake_clock = {"t": 0.0}

            def _tick() -> float:
                fake_clock["t"] += 5.0
                return fake_clock["t"]

            with mock.patch.object(worker, "_check_control", side_effect=lambda: next(check_calls, False)), mock.patch(
                "cx_bot.worker.time.sleep"
            ), mock.patch("cx_bot.worker.time.monotonic", side_effect=_tick):
                passed = worker._do_video(card, chapter_title="第一章")
            self.assertTrue(passed)
            # 初始 isdrag=3，暂停恢复后补发一次 isdrag=3，末尾 isdrag=4
            self.assertGreaterEqual(sent_drags.count(3), 2)
            self.assertIn(4, sent_drags)
        finally:
            worker.close()

    def test_favicon_204_and_duplicate_start_409(self) -> None:
        tc = web_mod.app.test_client()
        self.assertEqual(tc.get("/favicon.ico").status_code, 204)
        client = web_mod.get_client()
        client.uid = 12345
        worker = web_mod.get_worker()
        with mock.patch.object(worker, "start", return_value=False):
            resp = tc.post("/api/task/start", json={}, headers={"X-Panel-Token": web_mod._panel_token})
        self.assertEqual(resp.status_code, 409)
        self.assertFalse(resp.get_json()["ok"])

    def test_video_progress_preserves_other_info_course_id(self) -> None:
        client = ChaoxingClient(config_mod.load_config())
        client.uid = 341711646
        captured_urls: list[str] = []

        def _fake_get_json(url, **kwargs):
            captured_urls.append(url)
            return {"status": True, "isPassed": False}

        card = {
            "dtoken": "14eb68894460e21ac0f5f9cd3ed23d78",
            "jobid": "1566523992251795",
            "objectId": "8433830bcac7d38c67576cfbb9e7bb82",
            "duration": 487,
            "attDuration": 487,
            "attDurationEnc": "db0483dcb2fc5545891eca9daa623188",
            "otherInfo": "nodeId_705056672-cpi_405603794-enc_abc&courseId=267844243",
            "defaults": {"courseid": "267844243", "clazzId": "156654120", "knowledgeid": "705056672", "cpi": "405603794"},
        }
        with mock.patch.object(client, "get_json", side_effect=_fake_get_json):
            client.video_progress(card, 0, is_drag=3)
        self.assertEqual(len(captured_urls), 1)
        # 严禁将 otherInfo 自带的 &courseId= 编码为 %26courseId%3D
        self.assertIn("&otherInfo=nodeId_705056672-cpi_405603794-enc_abc&courseId=267844243&jobid=", captured_urls[0])
        self.assertNotIn("%26courseId%3D", captured_urls[0])

    def test_real_chaoxing_work_form_types_action_and_submit(self) -> None:
        html = """
        <form id="form1" name="form1" method="post" action="addStudentWorkNewWeb?_classId=156654120&amp;courseid=267844243&amp;token=tok123&amp;workid=56685575">
          <input type="hidden" name="pyFlag" id="pyFlag"/>
          <input type="hidden" name="courseId" value="267844243"/>
          <input type="hidden" name="answerwqbid" id="answerwqbid"/>
          <div class="TiMu">
            <h3 class="questionName">1. 单选题</h3>
            <ul>
              <li><input type="radio" name="answer402373666" value="A"/> A. 甲</li>
              <li><input type="radio" name="answer402373666" value="B"/> B. 乙</li>
            </ul>
            <input type="hidden" name="answertype402373666" value="0"/>
          </div>
          <div class="TiMu">
            <h3 class="questionName">2. 多选题</h3>
            <input type="hidden" name="answer402373667" value=""/>
            <ul>
              <li><input type="checkbox" name="answercheck402373667" value="A"/> A. 经济</li>
              <li><input type="checkbox" name="answercheck402373667" value="B"/> B. 年龄</li>
              <li><input type="checkbox" name="answercheck402373667" value="C"/> C. 产品</li>
            </ul>
            <input type="hidden" name="answertype402373667" value="1"/>
          </div>
          <div class="TiMu">
            <h3 class="questionName">3. 判断题</h3>
            <ul>
              <li><input type="radio" name="answer402373668" value="true"/> 对</li>
              <li><input type="radio" name="answer402373668" value="false"/> 错</li>
            </ul>
            <input type="hidden" name="answertype402373668" value="3"/>
          </div>
        </form>
        """
        qs, hidden = parse_questions_from_work_html(html)
        self.assertEqual([q["id"] for q in qs], ["402373666", "402373667", "402373668"])
        self.assertEqual([q["type"] for q in qs], ["0", "1", "3"])

        submit_url = CourseWorker._extract_submit_url(
            html,
            base_url="https://mooc1.chaoxing.com/mooc-ans/work/doHomeWorkNew?courseId=267844243",
        )
        self.assertIsNotNone(submit_url)
        assert submit_url is not None
        self.assertTrue(submit_url.startswith("https://mooc1.chaoxing.com/mooc-ans/work/addStudentWorkNewWeb?_classId=156654120"))
        self.assertIn("token=tok123", submit_url)
        self.assertIn("ua=pc", submit_url)
        self.assertIn("formType=post", submit_url)
        self.assertIn("saveStatus=1", submit_url)
        self.assertIn("version=1", submit_url)

        data = build_work_submit_data(
            qs,
            {"402373666": "B", "402373667": ["A", "C"], "402373668": False},
            hidden,
        )
        self.assertEqual(data["answer402373666"], "B")
        self.assertEqual(data["answercheck402373667"], ["A", "C"])
        self.assertEqual(data["answer402373667"], "AC")
        self.assertEqual(data["answer402373668"], "false")
        self.assertEqual(data["answerwqbid"], "402373666,402373667,402373668,")
        self.assertEqual(data["pyFlag"], "")


class StopScriptTests(_TempEnvMixin, unittest.TestCase):
    def test_stop_script_does_not_kill_after_graceful_shutdown(self) -> None:
        script_path = Path(__file__).resolve().parent.parent / "停止后台.py"
        spec = importlib.util.spec_from_file_location("stop_backend_mod", script_path)
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)

        pid_file = self.data_dir / "bot.pid"
        info_file = self.data_dir / "service.json"
        pid_file.write_text("999999", encoding="utf-8")
        info_file.write_text(json.dumps({"pid": 999999, "port": 18628}), encoding="utf-8")
        self.token_path.write_text("secret-panel-token", encoding="utf-8")

        captured_headers = {}

        class _FakeResp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _fake_urlopen(req, timeout=2.0):
            captured_headers.update(dict(req.header_items()))
            return _FakeResp()

        with mock.patch.object(mod, "PID_PATH", pid_file), mock.patch.object(mod, "INFO_PATH", info_file), mock.patch.object(
            mod, "TOKEN_PATH", self.token_path
        ), mock.patch.object(mod.urllib.request, "urlopen", side_effect=_fake_urlopen), mock.patch.object(
            mod.os, "kill"
        ) as mock_kill:
            mod.main()

        # 确认带上了 X-Panel-Token，且绝未再调用 os.kill
        self.assertEqual(captured_headers.get("X-panel-token"), "secret-panel-token")
        mock_kill.assert_not_called()
        self.assertFalse(pid_file.exists())
        self.assertFalse(info_file.exists())
        self.assertFalse(self.token_path.exists())


if __name__ == "__main__":
    unittest.main()
