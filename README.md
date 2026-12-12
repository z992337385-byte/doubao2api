# Doubao2API (v0.2.1)

把**豆包（Doubao）网页版的生图与对话能力**包装成标准 OpenAI 兼容接口，并自带仿 **AIStudio2API** 风格的独立桌面管理控制台。

不逆向加密签名，而是**由内置 Camoufox 浏览器携带真实设备身份执行请求**，签名与风控全部走豆包原生环境。

---

## 核心特性

- **独立桌面窗口 + 网页双模式控制台**：自带 9 大板块（日志、账户、接入、模型目录、冷却与请求、用量、服务配置、API 试用、版本），支持深浅色主题切换与一键启停浏览器。
- **模型与画面比例真正生效**：采用页面内直连（`fetch + chat_ability`）发送生图请求，支持精确指定 `Seedream 5.5` / `Seedream 5.0 Pro` / `Seedream 5.0 Flash` / `Seedream 4.5` / `Seedream 4.0` 以及 `16:9`、`9:16`、`1:1`、`4:3`、`3:2`、`21:9` 等比例（自动识别 `1536x864` 等像素尺寸并换算成比例）。
- **工作模式积分生图**：`model: "work"` 走账号积分通道，不受每日免费生图次数限制，支持 `reasoning_effort`（`low` / `medium` / `high` / `extra_high` / `max`）调节速度。
- **会话完全隔离**：每次生图和对话自动建立新会话，不同请求之间不会串上下文。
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

### 1. 启动桌面窗口版（推荐）

- **方式一（无黑框纯桌面窗口）**：直接双击 **`启动桌面版.vbs`**
- **方式二（带状态提示启动）**：双击 **`start.cmd`**

```bat
:: 首次或 Cookie 过期时，从豆包桌面客户端重新提取并打开桌面窗口
start.cmd --refresh

:: 仅启动纯命令行后台服务（不弹桌面窗口）
start.cmd --cli
```

服务默认监听 `http://127.0.0.1:2077`（浏览器打开同一地址也能进入管理控制台）。

> **登录态获取方式**：
> 1. **自动提取**：先登录电脑上的豆包桌面客户端，在界面右上角点击 **`+ 更新账户 -> 从豆包桌面客户端提取`**（若客户端正运行锁住数据库，需以管理员身份运行以创建临时卷影快照）；
> 2. **手动粘贴**：在界面点击 **`+ 更新账户 -> 手动粘贴 Cookie / JSON`**，粘贴浏览器 `www.doubao.com` 的 `Cookie` 请求头或导出的 JSON 即可。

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
| `n` | 返回张数（1~3；工作模式每次固定 1 张） |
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

## 目录与文件说明

| 文件 / 目录 | 作用 |
|---|---|
| `doubao_gui.py` | 独立桌面窗口启动器（pywebview + 内嵌服务） |
| `启动桌面版.vbs` | 双击无黑框启动独立桌面窗口 |
| `start.cmd` | 命令行启动脚本（支持 `--refresh`、`--cli`） |
| `doubao_server.py` | FastAPI 服务：OpenAI 兼容接口 + 管理控制台接口 |
| `doubao_worker.py` | Camoufox 浏览器并发工作池（页面内 `fetch` 直连 + 网页输入双通道 + 自动恢复） |
| `doubao_session.py` | 桌面客户端 Cookie 提取解密（VSS 单快照清理 + DPAPI）与手动 Cookie 导入解析 |
| `app_config.py` | 服务配置加载、校验与持久化（`config.json`） |
| `telemetry.py` | 实时日志、活跃请求追踪、风控冷却与按天/按模型用量持久化 |
| `static/` | 管理控制台前端页面（`index.html`、`styles.css`、`app.js`） |
| `config.json` | 界面保存的配置文件（自动生成） |
| `session.json` | 缓存的豆包登录态（**含账号凭据，请勿外传**） |
| `logs/` & `data/` | 运行日志与历史统计存档目录 |
