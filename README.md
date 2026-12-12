# 学习通后台刷课与测验助手 (Chaoxing Background Study Assistant)

轻量级、纯协议、零弹窗的超星学习通（Chaoxing / Xuexitong）后台学习与章节测验自动化工具。自带本机暗色系 Web 控制面板（默认 `http://127.0.0.1:18628`），后台进程脱离浏览器独立运行，不抢占屏幕焦点、不依赖重量级浏览器内核。

---

## 核心特性

- **纯协议静默挂机**：基于官方 Web 端接口与 `videojs-ext` 真实心跳状态机（`/ananas/status` 权威 `dtoken` + `isdrag=3/0/4` + `attDurationEnc` / `videoFaceCaptureEnc` 签名），关闭控制面板网页后后台依然持续推进。
- **智能防丢帧与自动补齐**：
  - 自动识别课程 `schooldoublespeed` / `doublespeed` 倍速限制，禁止倍速的课程自动锁定 `1.0x` 确保每次心跳 100% 落库；
  - 自动扣除 HTTP 网络往返耗时，严格将相邻心跳控制在服务端 60 秒窗口内（`<= 58s`）；
  - 若视频播放至末尾仍因历史丢包差少量累计时长未点亮 `isPassed`，自动从 `0s` 回绕补齐并在下一轮补漏巡检中复查；
  - 内置指数退避重连、线程安全会话锁与多轮补漏巡检（`max_chapter_rounds`），无惧夜间校园网/宽带闪断（`ConnectionResetError 10054`）。
- **多标签页完整扫描**：基于 `mArg` JSON 载荷存在性（`has_page`）翻页，完整覆盖含“学习目标”纯文本首页、多节视频/音频页及章节测验页的复杂章节结构。
- **三级题库与 AI 协同答题**：
  1. **本地 SQLite 题库缓存**（`data/question_bank.db`）：按题干与排序后选项文本哈希命中，防跨测验串答并自动重映射乱序选项；
  2. **自定义通用 JSON 题库接口**：可对接自建或第三方题库；
  3. **OpenAI / DeepSeek 兼容大模型兜底**：支持单选、多选、判断、填空客观题结构化 JSON 求解，支持设置最低置信覆盖率阈值（`auto` / `always_draft` 仅预演不交卷 / `always_submit`），未达阈值不盲目交卷。
- **隐私安全与配置分离**：
  - Web 控制面板仅绑定本机回环地址 `127.0.0.1`，校验本机 `Host` 头防 DNS Rebinding，并对所有写接口强制校验 `X-Panel-Token` 防止跨站调用；
  - 通过面板保存的配置（含锁定的课程、API Key、题库 Token 等）统一写入本地 `config.local.json`（已被 `.gitignore` 排除），仓库内的 `config.json` 始终保持脱敏纯净，不会污染 Git 工作区。

---

## 快速开始

### 1. 环境准备

需安装 **Python 3.10+**。
首次双击启动脚本时**会自动检测并静默安装缺失依赖**（自动回退清华 PyPI 镜像）；也可手动执行：

```bash
pip install -r requirements.txt
```

### 2. 启动服务

- **Windows 一键静默启动（推荐，开箱即用）**：
  - 直接双击 **`一键启动.vbs`** 或 **`一键启动.cmd`**：自动完成依赖检查、静默拉起 `pythonw` 后台守护进程，并在浏览器打开控制面板 `http://127.0.0.1:18628`。
  - 双击 **`创建桌面快捷方式.vbs`**：自动在当前电脑桌面生成 **“学习通一键启动”** 快捷方式，无论项目解压在哪个盘符都能直接双击桌面图标启动。
- **仅启动后台 / 停止后台**：
  - 双击 **`仅启动后台.cmd`**（或运行 `python 启动后台.py`）
  - 双击 **`停止后台.cmd`**（或运行 `python 停止后台.py`，携带本机 `data/panel.token` 通过 `/api/shutdown` 接口优雅退出）
- **命令行直接运行**：
  ```bash
  python -m cx_bot.web
  ```

### 3. 登录与使用

1. 在控制面板选择 **扫码登录**（使用学习通 App 扫码并在手机端确认）或 **手机号密码登录**（密码经官方 AES-CBC `u2oh6Vu^HWe4_AES` 规则加密传输，会话保存在本地 `data/cookies.json`）。
2. 点击 **读取课程列表**，在下拉框中选择目标课程并点击 **锁定此课程**（或在右侧配置课程名称关键词自动匹配），修改即时生效无需重启。
3. 点击 **开始**，即可关闭浏览器窗口后台运行。面板支持实时进度查看、暂停、继续与停止。

---

## 配置说明 (`config.json` / `config.local.json`)

所有通过 Web 面板保存的个性化配置统一保存在 `config.local.json` 中，并优先于 `config.json` 生效：

```json
{
  "target_course_keywords": [],
  "locked_course_id": "",
  "locked_clazz_id": "",
  "locked_course_name": "",
  "web_host": "127.0.0.1",
  "web_port": 18628,
  "speed": 1.0,
  "report_interval_sec": 58,
  "enable_video": true,
  "enable_audio": true,
  "enable_document": true,
  "enable_quiz": true,
  "quiz_submit_mode": "auto",
  "quiz_min_confidence_ratio": 0.8,
  "max_chapter_rounds": 3,
  "request_timeout": 20,
  "retry_times": 4,
  "llm": {
    "enabled": false,
    "provider_name": "DeepSeek / OpenAI 兼容接口",
    "base_url": "https://api.deepseek.com/v1",
    "api_key": "",
    "model": "deepseek-chat",
    "temperature": 0.1,
    "timeout": 45
  },
  "tiku": {
    "enabled": false,
    "provider": "generic_json",
    "url": "",
    "method": "POST",
    "token": "",
    "question_field": "question",
    "type_field": "type",
    "options_field": "options",
    "headers": {}
  }
}
```

---

## 运行单元测试

```bash
python -m unittest discover -s tests -v
```

---

## 目录结构

```text
.
├── cx_bot/
│   ├── __init__.py      # 包版本标识
│   ├── client.py        # 学习通登录、章节目录、卡片解析、音视频心跳与测验协议客户端
│   ├── config.py        # 配置加载、校验、原子写盘与 config.local.json 覆盖机制
│   ├── logger.py        # 环形内存日志缓冲与滚动文件日志
│   ├── web.py           # 本机 Flask 控制面板 API、CSRF 令牌保护与守护生命周期接口
│   ├── work.py          # 测验 HTML 表单解析、防串答/抗乱序本地题库与 LLM/题库求解器
│   └── worker.py        # 后台任务状态机、视频/音频防丢帧循环与多轮补漏巡检器
├── templates/
│   └── index.html       # 响应式暗色系单页控制面板
├── tests/
│   └── test_core.py     # 核心模块与 Web 接口自动化回归测试
├── config.json          # 开源通用默认配置（不含任何私有密钥）
├── config.example.json  # 配置模板示例
├── requirements.txt     # Python 依赖清单
├── 一键启动.vbs         # Windows 无黑框一键启动器（含 Python 环境与依赖自愈）
├── 一键启动.cmd         # 批处理一键启动入口
├── 一键启动.py          # 依赖自检、守护进程拉起与健康探测核心脚本
├── 创建桌面快捷方式.vbs # 在当前电脑桌面一键生成“学习通一键启动”快捷方式
├── 仅启动后台.cmd       # 仅启动后台服务（不自动弹浏览器）
├── 启动后台.py          # 后台守护进程启动脚本
├── 停止后台.cmd         # 批处理优雅停止入口
├── 停止后台.py          # 后台守护进程优雅停止脚本
└── LICENSE              # MIT 开源许可证
```

---

## 免责声明

本项目仅用于 Python 网络协议分析与自动化测试技术交流。使用者应遵守所在院校及平台的教学管理规定，因不当使用造成的任何后果由使用者自行承担。
