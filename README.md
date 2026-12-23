# Doubao2API (v0.2.1)

把**豆包（Doubao）网页版的生图与对话能力**包装成标准 OpenAI 兼容接口，并自带轻量原生 **Win32 系统托盘 + 浏览器管理控制台**。

不逆向加密签名，而是**由内置 Camoufox 浏览器携带真实设备身份执行请求**，签名与风控全部走豆包原生环境。

---

## 核心特性

- **纯 Win32 系统托盘 + 浏览器管理控制台**：采用纯 `ctypes` Win32 原生托盘图标（零 `.NET` / 零 `WebView2` / 无需 `pywebview`），极大降低常驻内存开销；在 Chrome（或系统默认浏览器）标签页中打开 9 大管理板块（日志、账户、接入、模型目录、冷却与请求、用量、服务配置、API 试用、版本），关闭网页标签页后 API 服务与 Camoufox 仍在托盘静默运行。
- **可靠的桌面生命周期保护**：
  - OS 级单实例互斥锁（防并发双开竞态），再次启动自动唤醒已有托盘控制台，本地通信默认绕过系统代理；
  - Windows Job Object 绑定子进程，程序崩溃、强杀或系统关机/注销时自动清理 `node.exe` 与全部 `camoufox.exe`，避免残留孤儿进程锁死 `data/browser_profile/parent.lock`；同时在拉起用户 Chrome 时脱离 Job，退出托盘不会误关你的浏览器；
  - 顶层崩溃兜底自动写入 `logs/crash.log` 并在无控制台模式弹窗提示，杜绝静默闪退。
- **模型与画面比例真正生效**：采用页面内直连（`fetch + chat_ability`）发送生图请求，支持精确指定 `Seedream 5.5` / `Seedream 5.0 Pro` / `Seedream 5.0 Flash` / `Seedream 4.5` / `Seedream 4.0` 以及 `16:9`、`9:16`、`1:1`、`4:3`、`3:2`、`21:9` 等比例（自动识别 `1536x864` 等像素尺寸并换算成比例）。
- **工作模式积分生图**：`model: "work"` 走账号积分通道，不受每日免费生图次数限制，支持 `reasoning_effort`（`low` / `medium` / `high` / `extra_high` / `max`）调节速度。
- **会话完全隔离**：每次生图和对话默认建立新会话，不同请求之间不会串上下文。
- **真实逐字流式对话**：`POST /v1/chat/completions` 支持 `stream: true` 实时逐字推送 SSE。
- **高可用与风控保护**：
  - 浏览器意外崩溃时自动退避重启恢复，不再死卡 503；
  - 遇到上游 `710022004` 风控或滑块校验时自动进入冷却倒计时保护，也可在界面一键解除；
  - 提取锁定的客户端 Cookie 时，仅删除本次自己创建的单个卷影快照，绝不误删系统还原点。

---

## 快速开始

### 0. 环境准备（首次使用）

需要 **Windows + Python 3.10+**。

- **方式 A（最省事：下载自带浏览器整合包）**：前往本仓库右侧 **Releases** 下载 `doubao2api-v0.2.1-windows-with-camoufox.zip` 并解压，然后安装 Python 依赖即可：
  ```powershell
  pip install -r requirements.txt
  ```
- **方式 B（从源码克隆）**：
  ```powershell
  pip install -r requirements.txt
  python -m camoufox fetch
  ```
  > 若当前目录下存在 `camoufox\camoufox.exe`，程序会优先使用内置浏览器；若不存在，会自动回退使用 `camoufox` 默认安装的浏览器（首次运行未下载时会自动拉取）。

### 1. 启动托盘服务（推荐）

- **方式一（无黑框静默启动到系统托盘）**：直接双击 **`启动桌面版.vbs`**（底层以 `--silent` 调用 `start.cmd`，缺 Python 或启动失败时弹窗报错而非隐藏挂起）
- **方式二（脚本启动）**：双击 **`start.cmd`**

```bat
:: 首次或 Cookie 过期时，从豆包桌面客户端重新提取并启动托盘服务
start.cmd --refresh

:: 静默驻留托盘（启动时不自动弹出浏览器标签页）
start.cmd --minimized

:: 仅启动纯命令行后台服务（无托盘图标）
start.cmd --cli
```

- **托盘操作说明**：
  - **左键单击 / 双击** 托盘图标：在 Chrome（或默认浏览器）中打开管理控制台；
  - **右键菜单**：打开控制台、进程内重启浏览器内核、开关开机自启动、安全退出 Doubao2API。

服务默认监听 `http://127.0.0.1:2077`（默认面向本机使用，浏览器打开同一地址即可进入管理控制台）。

> **登录态获取方式**：
> 1. **自动提取**：先登录电脑上的豆包桌面客户端，在控制台右上角点击 **`+ 更新账户 -> 从豆包桌面客户端提取`**（若客户端正运行锁住数据库，需以管理员身份运行以创建临时卷影快照）；
> 2. **手动粘贴**：在控制台点击 **`+ 更新账户 -> 手动粘贴 Cookie / JSON`**，粘贴浏览器 `www.doubao.com` 的 `Cookie` 请求头或导出的 JSON 即可。

---

## OpenAI 兼容接口

- **Base URL**: `http://127.0.0.1:2077/v1`
- **API Key**: 默认免密（客户端随便填如 `sk-doubao`）；若在“服务配置”中设置了密钥，需传 `Authorization: Bearer <你的密钥>`。

### 1. 生图 (`POST /v1/images/generations`)

```bash
curl -X POST http://127.0.0.1:2077/v1/images/generations \
  -H "Content-Type: application/json" \
  -d '{
    "model": "seedream-5.5",
    "prompt": "一只戴着飞行员护目镜的柴犬坐在复古摩托跨斗里，日落海滨公路，写实摄影",
    "size": "16:9",
    "n": 1,
    "response_format": "b64_json"
  }'
```

| 字段 | 说明 |
|---|---|
| `prompt` | 画面提示词 |
| `model` | 免费额度：`seedream-5.5` / `seedream-5.0-pro` / `seedream-5.0-flash` / `seedream-4.5` / `seedream-4.0`<br>积分模式：`work`（别名 `doubao-work` / `seedream-work` / `credit`） |
| `size` | `auto`（默认）、比例（`16:9`、`9:16`、`1:1`、`4:3`、`3:2`、`21:9`）或像素尺寸（如 `1536x1024`，自动换算最近比例） |
| `n` | 返回张数（1~4；工作模式每次固定 1 张） |
| `response_format` | `b64_json`（默认）或 `url` |
| `reasoning_effort` | 仅工作模式有效：`low`（默认，约 30s）/ `medium`（约 54s）/ `high` / `extra_high` / `max` |

### 2. 对话 (`POST /v1/chat/completions`)

```bash
curl -X POST http://127.0.0.1:2077/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "doubao",
    "messages": [{"role": "user", "content": "用一句话介绍你自己"}],
    "stream": true
  }'
```

### 3. 其它接口

- `GET /v1/models` — 当前启用的模型列表
- `GET /healthz` — 服务与浏览器标签页健康状态

---

## 隐私与安全提示

请**切勿**将以下本地运行态文件上传至 Git 仓库、网盘或直接压缩分享给他人：

- **`session.json`**：缓存的豆包登录态 Cookie（含账号登录凭据）。
- **`data/browser_profile/`**：Camoufox 持久化浏览器配置目录，包含 `cookies.sqlite`、`key4.db`、`localStorage`、设备指纹及浏览器自动续期的完整登录态——**等同于直接交出账号登录权限，严禁外传或打包**。
- **`config.json`**：本地服务配置，可能包含你设置的 `api_key`、`admin_password` 等私有配置。
- **`logs/` 与 `data/`**：包含运行日志（含崩溃堆栈 `logs/crash.log`）、历史请求提示词与用量统计。

如需向他人分享或发布整合包，请务必使用下文提供的白名单安全打包脚本 `scripts/build_release.py`，不要手动压缩整个项目文件夹。

---

## 开发测试与安全打包

### 运行测试与代码检查

项目通过 `pyproject.toml` 统一配置 `pytest` 与 `ruff`：

```powershell
# 安装开发工具（可选）
pip install pytest ruff

# 运行自动化测试
pytest

# 运行静态语法与风格检查
ruff check .
```

### 白名单安全打包 (`scripts/build_release.py`)

发布或分享压缩包时，请使用仓库内置的显式白名单打包脚本。脚本仅从白名单收集源码（可选附带干净的 `camoufox/` 运行时），并在写出 zip 前及落盘前**严格断言**包内绝不含 `session.json`、`config.json`、`data/`、`logs/`、`*.bak*`、`*.sqlite*`、`.env*`、`*.corrupt*` 等任何敏感或运行态文件，一旦命中即刻中止退出：

```powershell
# 1. 仅打包纯净源码发布包（默认输出到 dist/）
python scripts/build_release.py

# 2. 连同本地干净的 camoufox/ 浏览器一起打包为整合包
python scripts/build_release.py --with-camoufox

# 3. 演练检查白名单与安全断言（不写出文件）
python scripts/build_release.py --dry-run

# 4. 指定输出路径或对已有压缩包执行安全复检
python scripts/build_release.py --output dist/doubao2api-release.zip
python scripts/build_release.py --verify-zip dist/doubao2api-release.zip
```

---

## 目录与文件说明

| 文件 / 目录 | 作用 |
|---|---|
| `doubao_gui.py` | 轻量原生 Win32 系统托盘启动器（`ctypes` 托盘 + Windows Job Object + 单实例互斥锁 + 内嵌 FastAPI/uvicorn，无需 `pywebview`/WebView2） |
| `启动桌面版.vbs` | 双击无黑框调用 `start.cmd --silent` 启动系统托盘服务 |
| `start.cmd` | 统一 Python 探测启动脚本（自动优先 `.venv`/`venv`/`python\`/`py -3`，支持 `--refresh`、`--minimized`、`--cli`、`--silent`） |
| `doubao_server.py` | FastAPI 服务：OpenAI 兼容接口 + 浏览器管理控制台接口 |
| `doubao_worker.py` | Camoufox 浏览器并发工作池（页面内 `fetch` 直连 + 网页输入双通道 + 自动恢复） |
| `doubao_session.py` | 桌面客户端 Cookie 提取解密（VSS 单快照清理 + DPAPI）与手动 Cookie 导入解析 |
| `app_config.py` | 服务配置加载、校验与持久化（`config.json`） |
| `telemetry.py` | 实时日志、活跃请求追踪、风控冷却与按天/按模型用量持久化 |
| `static/` | 浏览器管理控制台前端页面（`index.html`、`styles.css`、`app.js`） |
| `assets/` | 托盘图标等桌面静态资源（`doubao2api.ico`） |
| `scripts/build_release.py` | 显式白名单安全打包脚本（严格拦截敏感与运行态文件） |
| `pyproject.toml` | `pytest` 与 `ruff` 测试及代码检查配置 |
| `config.json` | 界面保存的本地服务配置（自动生成，**可能含密钥，请勿外传**） |
| `session.json` | 缓存的豆包登录态（**含账号凭据，请勿外传**） |
| `data/browser_profile/` | Camoufox 持久化浏览器配置目录（**含完整登录态 Cookie 与设备指纹，严禁外传**） |
| `logs/` & `data/` | 运行日志（含 `crash.log`）与历史统计存档目录（**请勿外传**） |
