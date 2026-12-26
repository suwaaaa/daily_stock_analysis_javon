<div align="center">

# 📈 股票智能分析系统（Vercel + Actions 部署版）

[![CI](https://github.com/suwaaaa/daily_stock_analysis_javon/actions/workflows/ci.yml/badge.svg)](https://github.com/suwaaaa/daily_stock_analysis_javon/actions/workflows/ci.yml)
[![每日股票分析](https://github.com/suwaaaa/daily_stock_analysis_javon/actions/workflows/00-daily-analysis.yml/badge.svg)](https://github.com/suwaaaa/daily_stock_analysis_javon/actions/workflows/00-daily-analysis.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![GitHub Actions](https://img.shields.io/badge/GitHub%20Actions-Ready-2088FF?logo=github-actions&logoColor=white)](https://github.com/suwaaaa/daily_stock_analysis_javon/actions)
[![Docker](https://img.shields.io/badge/Docker-Ready-2496ED?logo=docker&logoColor=white)](https://hub.docker.com/r/zhulinsen/daily_stock_analysis)

> A股 / 港股 / 美股 / 日股 / 韩股 / 台股的智能分析系统：Vercel Cron 定时派发 → GitHub Actions 抓数据 + AI 分析 → QQ 机器人 / 飞书 / Telegram 推送，并把每日结果归档到云端只读历史页。

简体中文 | [English](docs/README_EN.md) | [繁體中文](docs/README_CHT.md)

[**架构总览**](#-架构总览) · [**功能特性**](#-功能特性) · [**快速开始**](#-快速开始) · [**常用命令**](#-常用命令) · [**历史归档页**](#-历史归档页) · [**文档中心**](docs/INDEX.md) · [**完整指南**](docs/full-guide.md)

</div>

> [!NOTE]
> 本仓库是 [ZhuLinsen/daily_stock_analysis](https://github.com/ZhuLinsen/daily_stock_analysis)（MIT）的部署分支，在上游基础上增加了 **Vercel 定时派发、Telegram 持仓截图与文字入账、只读总览页与分析历史归档页、板块轮动快照、业绩预期确定性回补、筹码分布开关** 等能力。上游 README 的赞助与联系方式未在此保留，项目归属与许可声明保留在文末。

## 🏗️ 架构总览

```
        ┌──────────────────────────┐   cron: 01:45 / 06:30 UTC (周一至五)
        │  Vercel（Hobby）          │ ───────────dispatch──────────▶ ┌─────────────────────────┐
        │  • /api/cron/daily-analysis│                                │  GitHub Actions         │
        │  • /api/telegram/webhook  │ ◀──────────归档 POST────────── │  每日股票分析            │
        │  • /overview 总览+归档页   │                                │  抓行情 / 新闻 / 基本面  │
        │  • Upstash KV 存储        │                                │  LLM 分析 → 报告         │
        └───────────┬──────────────┘                                └───────────┬─────────────┘
                    │                                                            │
         持仓快照 / 历史记录                                        企业微信 / 飞书 / Telegram
                    │                                                            │
         手机发给 Telegram bot 的持仓截图 ──▶ Vision 识别 ──▶ Upstash KV ──▶ 派发时传给 Actions
```

三层各司其职：**Vercel 只做调度、鉴权、存储与只读展示**；**GitHub Actions 承担全部计算**（LLM、数据源、报告生成）；推送走各渠道 webhook。没有 Vercel 也能跑，只是少了云端定时与历史页。

## ✨ 功能特性

| 能力 | 覆盖内容 |
|------|----------|
| AI 决策报告 | 核心结论、评分、趋势、买卖点位、风险警报、催化因素、操作检查清单、业绩预期 |
| 多市场数据聚合 | A股、港股、美股、日股、韩股、台股、ETF；行情、K 线、技术指标、新闻、公告、基本面；市场边界见 [市场支持](docs/market-support.md) |
| 持仓联动分析 | 每日分析自动带上持仓数量 / 成本 / 浮盈，持仓股票即使不在自选也会被纳入；持仓从 Upstash KV 或本地台账读取 |
| 持仓入库 | 手机把东方财富持仓截图、成交记录截图或文字（`买入 600519 100股 1500`）发给 Telegram bot 即写入云端，电脑关机也不影响；或本地 `scripts/import_portfolio_screenshot.py` 导入 |
| 只读总览页 | 浏览器用 token 打开 `/overview`：持仓、最新量化因子、板块轮动与历史趋势一页看完；每块都带可展开的「指标说明」，解释各列口径 |
| 历史归档只读页 | Actions 跑完把当日结果 POST 到 Vercel（Upstash），浏览器用 token 打开 `/overview?tab=history` 翻看趋势、评分、均线、量比、筹码、ATR、60 日回撤 |
| 实时行情页 | 浏览器用 token 打开 `/live`：持仓 + 量化快照逐只显示现价、涨跌额、涨跌幅、成交量、成交额与行情时间，30 秒自动刷新；行情源不可达时显式报错、不补数 |
| 板块轮动快照 | `python main.py --sector-rotation` 采集当日板块涨跌与资金流并入库；数据源按东财 → 新浪 → 同花顺回退，缺失指标显示「-」，不补 0 或估算 |
| 确定性回补 | LLM 漏写业绩预期时，用已披露的业绩预告 / 快报补齐并标注 `earnings_outlook_source=fundamental_pipeline`，避免整段消失 |
| Web / 桌面工作台 | 手动分析、任务进度、历史报告、完整 Markdown、回测、持仓、配置管理、浅色 / 深色主题（React + Electron） |
| Agent 策略问股 | 多轮追问，均线、缠论、波浪、趋势、量化因子、热点、事件、成长、预期等 20 种内置策略，覆盖 Web / Bot / API |
| 智能导入与补全 | 图片、CSV/Excel、剪贴板导入；股票代码 / 名称 / 拼音 / 别名补全 |
| 自动化与推送 | GitHub Actions、Vercel Cron、Docker、本地定时任务、FastAPI 服务；QQ 机器人 / 飞书 / Telegram / Discord / Slack / 邮件 |

> 字段契约、数据源优先级、交易纪律、基本面超时语义、Web/API 行为等细节见 [完整配置与部署指南](docs/full-guide.md)。

### 技术栈与数据来源

| 类型 | 支持 |
|------|------|
| AI 模型 | Gemini、DeepSeek、OpenAI 兼容接口、Anthropic Claude、Modelflare、x6.ai、Ollama 本地模型等 |
| 行情数据 | [TickPlus（推荐）](http://www.tickplus.org/register?reg=5433cf922395)、AkShare、Tushare、Pytdx、Baostock、YFinance、Longbridge |
| 新闻搜索 | SerpAPI、Tavily、Bocha、Brave、MiniMax、SearXNG |
| 社交舆情 | Stock Sentiment API（Reddit / X / Polymarket，仅美股，可选） |
| 存储 | SQLite（本地 / Actions workspace）、Upstash Redis（Vercel 侧的持仓与历史） |

> 项目默认内置 AkShare、Baostock、YFinance 等免费行情源，可零配置运行；免费源受上游限流与网络波动影响，稳定性不保证。长期定时或批量分析建议配置 TickPlus / Tushare / Longbridge 等 token 型数据源，适用市场与 fallback 规则见 [数据源配置](docs/full-guide.md#数据源配置)。

## 🚀 快速开始

### 方式一：GitHub Actions（核心链路，必配）

> 5 分钟完成，零成本，不需要服务器。

**1. Fork 仓库**：点击右上角 `Fork`（顺手点个 Star ⭐）。

**2. 配置 Secrets**：`Settings` → `Secrets and variables` → `Actions` → `New repository secret`。

AI 模型（至少一个）：

| Secret | 说明 | 必填 |
|--------|------|:----:|
| `GEMINI_API_KEY` | Google Gemini，兼作持仓截图 Vision 模型 | **推荐** |
| `MODELFLARE_KEY` / `LLM_X6AI_API_KEY` | 第三方聚合网关，低成本接入多家模型 | 可选 |
| `OPENAI_API_KEY` + `OPENAI_BASE_URL` + `OPENAI_MODEL` | OpenAI 兼容接口（DeepSeek、通义千问等） | 可选 |
| `ANTHROPIC_API_KEY` | Anthropic Claude | 可选 |

自选股（必填）：

| Secret | 说明 |
|--------|------|
| `STOCK_LIST` | 如 `600519,hk00700,AAPL,7203.T,005930.KS,2330.TW`；已登记指数用 `sh000016`、`930606.CSI` 这类显式代码 |

通知渠道（至少一个）：`WECHAT_WEBHOOK_URL`、`FEISHU_WEBHOOK_URL`、`TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`、`DISCORD_WEBHOOK_URL`、`SLACK_BOT_TOKEN` + `SLACK_CHANNEL_ID`、`EMAIL_SENDER` + `EMAIL_PASSWORD`。

新闻源（推荐至少一个，显著影响舆情与催化质量）：`SERPAPI_API_KEYS`、`TAVILY_API_KEYS`、`BOCHA_API_KEYS`、`BRAVE_API_KEYS`、`MINIMAX_API_KEYS`、`SEARXNG_BASE_URLS`。

行情增强（可选）：`TICKPLUS_API_KEY`（A 股 / ETF 首选）、`TUSHARE_TOKEN`（A 股历史）、`LONGBRIDGE_OAUTH_CLIENT_ID` + `LONGBRIDGE_OAUTH_TOKEN_CACHE_B64`（港股 / 美股字段）。

**3. 启用 Actions**：`Actions` 标签 → `I understand my workflows, go ahead and enable them`。

**4. 手动跑一次**：`Actions` → `每日股票分析` → `Run workflow`。输入项：`运行模式`（默认 `full`）、`强制运行`（跳过交易日检查）、`持仓快照 JSON`（Vercel 派发时自动填，手工触发留空）。

> 筹码分布在 Actions 中默认关闭（`ENABLE_CHIP_DISTRIBUTION=false`，接口不稳定会拖慢分析）。需要时在 `Variables` 里设为 `true`，否则报告与 `/overview?tab=history` 的筹码列为「不可用」。

### 方式二：Vercel 云端（定时派发 + 持仓截图 + 历史归档，可选）

Vercel 不跑分析，只负责**按时触发 Actions、接收持仓截图与文字台账、展示历史**。仓库根目录已带 `app.py`、`vercel.json`、`requirements.txt`，本地执行 `npx vercel --prod` 即可部署（约 1~2 分钟）。

**1. 环境变量**（Vercel 项目 → Settings → Environment Variables）：

| 变量 | 作用 |
|------|------|
| `CRON_SECRET` | 定时触发鉴权：Vercel Cron 调起时会自动带 `Authorization: Bearer <CRON_SECRET>`；手动派发用 `/api/cron/daily-analysis?token=<CRON_SECRET>&force_run=true` |
| `GITHUB_DISPATCH_TOKEN` + `GITHUB_REPOSITORY` | 用 fine-grained PAT（`actions:write`）触发 `workflow_dispatch`，仓库写成 `用户名/仓库名` |
| `GEMINI_API_KEY` | 截图识别的 Vision 模型 |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_WEBHOOK_SECRET` / `TELEGRAM_INGEST_CHAT_IDS` | 持仓截图入口；只接受白名单会话，见 [Telegram webhook 说明](docs/full-guide.md#手机截图入口telegram--vercel--github-actions可选) |
| `HISTORY_SYNC_TOKEN` / `HISTORY_VIEW_TOKEN` | 历史归档写入 / 浏览器查看，读写分离 |
| `KV_REST_API_URL` + `KV_REST_API_TOKEN` | 接 Upstash Redis（Vercel Marketplace 一键集成后自动注入，代码也接受 `UPSTASH_REDIS_REST_*`） |

**2. GitHub 侧接线**：Secret `HISTORY_SYNC_TOKEN`（与 Vercel 同值）、Variable `HISTORY_SYNC_URL=https://<你的域名>/api/history/sync`；`GITHUB_DISPATCH_TOKEN` 需要 `actions:write` 权限。

**3. 注册 Telegram webhook**：

```bash
curl "https://api.telegram.org/bot<token>/setWebhook" \
  -d "url=https://<你的-vercel-域名>/api/telegram/webhook" \
  -d "secret_token=<TELEGRAM_WEBHOOK_SECRET>"
```

**4. 定时任务**：`vercel.json` 已内置两个工作日 cron（周一至五，UTC 01:45 / 06:30，对应北京时间 09:45 / 14:30），周末不跑；Vercel Cron 调起时会自动带 `Authorization: Bearer <CRON_SECRET>`，不需要手填，也不要在 401 排查时误删这两条。GitHub 侧自带的 schedule 已注释，避免重复跑；随时想手动跑一次用 `/api/cron/daily-analysis?token=<CRON_SECRET>&force_run=true`。

> 没配 KV 时截图入口返回 503，cron 仍按普通分析派发，不影响主链路。

### 方式三：本地运行 / Docker

Windows 源码安装建议用较短路径（如 `C:\dsa`），依赖路径过长时见 [安装排障](docs/FAQ.md#windows-依赖安装路径过长)。

```bash
git clone https://github.com/suwaaaa/daily_stock_analysis_javon.git && cd daily_stock_analysis_javon

pip install -r requirements.txt

cp .env.example .env   # 填 STOCK_LIST、模型 Key、通知渠道
```

```bash
python main.py              # 按 .env 的 STOCK_LIST 全量分析并推送
python main.py --debug      # 调试日志
python main.py --dry-run    # 只取数据、不调 AI
python main.py --stocks 600519,hk00700,AAPL --no-notify
python main.py --market-review
python main.py --with-portfolio   # 带上本地持仓台账一起分析
python main.py --doctor     # 只读自检：配置、模型、存储、通知（--json 输出机器可读）
```

Docker、云服务器、桌面端打包分别见 [完整指南](docs/full-guide.md)、[部署指南](docs/DEPLOY.md)、[桌面端打包](docs/desktop-package.md)。

### 本地 Web 工作台

```bash
python main.py --webui        # 启动服务并立即分析一次
python main.py --webui-only   # 只起服务，不自动分析（等价 --serve-only）
```

访问 `http://127.0.0.1:8000`（API 文档 `/docs`，OpenAPI `/openapi.json`），10 个页面：首页（含历史报告与趋势抽屉）、持仓、决策信号、选股、数据中心、回测、提醒、用量、策略问股、设置。

## 🧭 常用命令

| 命令 | 作用 |
|------|------|
| `python main.py` | 全量分析 + 推送 |
| `--debug` / `--dry-run` | 调试日志 / 只取数据不调 AI |
| `--stocks 600519,hk00700` | 指定标的，默认不推送 |
| `--with-portfolio` / `--portfolio` | 带上持仓台账分析 / 查看持仓 |
| `--market-review` | 仅大盘复盘 |
| `--force-run` | 跳过交易日检查强制运行 |
| `--schedule` | 本地定时模式 |
| `--backtest` / `--etf-rotation` | 历史回测 / ETF 轮动信号（不调 LLM） |
| `--webui` / `--webui-only` | 启动 Web 工作台 |
| `--doctor [--json]` | 只读自检，不产生网络请求以外的副作用 |

## 🤖 Agent 策略问股

配置任一可用模型 Key 后，Web `/chat` 即可追问；`AGENT_MODE=false` 可整体关闭。

- 内置均线金叉、缠论、波浪理论、多头趋势、热点题材、事件驱动、成长质量、预期重估等策略
- 可调用实时行情、K 线、技术指标、新闻、风险信息
- 多轮追问、会话导出、转发到通知渠道、后台执行
- 支持自定义策略文件（实验性多 Agent 编排）

参数、成本护栏与多 Agent 模式见 [LLM 配置指南](docs/LLM_CONFIG_GUIDE.md)；只读 MCP 服务（`python -m src.mcp_server`）见 [完整指南](docs/full-guide.md)。

## 📊 历史归档页

Actions 每次运行都是全新 workspace，SQLite 跑完即丢；归档方案把结果搬到云端：

- 分析结束后工作流执行 `scripts/export_history_for_archive.py`，把最近 24 小时的 `analysis_history` 压成 v1 载荷，POST 到 `/api/history/sync`
- Vercel 写入 Upstash：`history:index`（有序集）+ `history:run:<id>`（JSON，180 天 TTL），索引保留最近 200 次
- 浏览器首次打开 `https://<域名>/overview?token=<HISTORY_VIEW_TOKEN>` 会种 HttpOnly Cookie，之后直接访问 `/overview` 即可：上排是持仓、量化因子、板块轮动、历史趋势四张卡，下方各表右上角的「指标说明」可展开查看每一列的算法口径
- 页面按「宁缺勿造」展示：数据源缺失的列显示 `-`，不会用 0 或估算值填充
- 实时行情页 `/live` 与总览共用同一令牌：持仓与最新量化快照里的每只标的显示现价、涨跌额、涨跌幅、今开/最高/最低、成交量（万手）、成交额（亿元）与行情时间，每 30 秒自动刷新；`GET /api/live/quotes?codes=600519,560860` 返回同源 JSON 供脚本取用
- 三个页面都内置 Vercel Web Analytics 与 Speed Insights 脚本（只在 Vercel 平台注入，本地/平板后端不加载）：在 Dashboard → 项目 → **Analytics** 打开开关即开始采集访问量与真实用户性能，开关生效无需重新部署
- 页面按批次切换、按代码 / 名称筛选，列包含 **趋势、评分、建议、均线、量比、筹码、ATR、60 日回撤、持仓**，表头上方有折叠的「指标说明」

| 列 | 含义 |
|----|------|
| 趋势 / 评分 / 建议 | 技术面判断、0-100 情绪评分、当日操作建议 |
| 均线 / 量比 | 均线排列、当日量 ÷ 5 日均量（>1 放量） |
| 筹码 | 集中度健康度；数据源关闭或异常时显示不可用 |
| ATR | 平均真实波幅（14 日）÷ 现价 ×100%，衡量波动与止损距离 |
| 60 日回撤 | 现价相对 60 日最高价的跌幅 |
| 持仓 | 数量 / 成本 / 浮盈，仅持仓股显示 |

边界：归档不含新闻正文、提示词与密钥；摘要截断 600 字；单次载荷上限 512KB，超出从最旧丢；归档失败不阻塞分析（`continue-on-error`）。持仓行含成本与浮盈，token 等同持仓视角，请不要外传完整 URL。

## 📸 持仓图片导入

**手机端（推荐）**：先按 [Telegram webhook 说明](docs/full-guide.md#手机截图入口telegram--vercel--github-actions可选) 配置**你自己的** Telegram bot 并指向 `/api/telegram/webhook`；之后把东方财富持仓截图（图片消息，≤5MB）发给该 bot，Vercel 用 Vision 识别后写入 Upstash 并回复「已更新 N 条持仓」；发成交记录截图（「成交记录 / 历史成交 / 交割单」页）也行，持仓识别为空时会自动按成交逐笔入账；也可以直接发文字如 `买入 600519 100股 1500`、`入金 5000`，由 Vercel 解析后写入云端台账（`portfolio:tg:*`），无需本地机器常驻；发送 `/holdings` 查看当前快照。下一次 cron 派发时这份持仓会作为 `holdings_json` 传给 Actions，分析自动带上数量与成本。

**本地**：

```bash
python scripts/import_portfolio_screenshot.py ~/Desktop/eastmoney.png         # 预览识别结果
python scripts/import_portfolio_screenshot.py ~/Desktop/eastmoney.png --apply  # 确认写入
```

- 截图只有结果没有交易历史，写入方式是按数量与成本生成一笔带 `portfolio-screenshot:` 前缀的买入；重复导入会替换上次截图生成的交易，不累加、不动手工录入
- 只处理 Telegram `photo` 消息；同一 update 用 KV 在途去重，避免重试导致重复识别
- 持仓只经 dispatch input 传递，不写仓库文件、不进日志；介意敏感性时改用本地入口

## 📬 推送效果

```
🎯 2026-12-05 决策仪表盘
共分析4只股票 | 🟢买入:1 🟡观望:2 🔴卖出:1

📊 分析结果摘要
🟡 贵州茅台(600519): 观望 | 评分 58 | 震荡
...

⚪ 贵州茅台 (600519)
持仓100股 成本1400.00 现价1485.00 浮盈+8500.00(+6.07%)
📰 重要信息速览
💭 舆情情绪: ...
📊 业绩预期: 业绩预告：预计 2026 年净利润同比增长 ...
📈 均线排列: 多头排列 | 趋势强度: 中等 | 多头: 是
📊 量比: 1.32 | 量能: 温和放量 | 换手率: 0.42%
🔍 筹码: 集中度 18.6%，筹码集中（健康）
🚨 风险警报: ...
✨ 利好催化: ...
```

大盘复盘推送包含主要指数、涨跌家数、领涨 / 领跌板块，样例见 [完整指南](docs/full-guide.md)。

## 📚 文档导航

| 想了解 | 先看 |
|--------|------|
| 项目能做什么 | 本 README → [完整配置与部署指南](docs/full-guide.md) |
| 第一次跑起来 | [小白客户端安装与配置](docs/beginner-client-setup.md) |
| 配置模型渠道 | [LLM 配置指南](docs/LLM_CONFIG_GUIDE.md) |
| 配置推送通知 | [通知能力基线](docs/notifications.md) |
| 部署到服务器 / 云 | [部署指南](docs/DEPLOY.md) |
| 市场与数据源边界 | [市场支持与边界](docs/market-support.md)、[数据源稳定性](docs/data-source-stability.md) |
| Bot / IM 接入 | [Bot 命令与接入](docs/bot-command.md) |
| 作为 Agent 插件使用 | [OpenClaw 集成](docs/openclaw-skill-integration.md)、[插件市场清单](.agents/plugins/marketplace.json) |
| 排查问题 | [FAQ](docs/FAQ.md)、[数据源故障处理](docs/data-source-stability.md) |
| 参与开发 | [贡献指南](docs/CONTRIBUTING.md) |

## ❓ 常见问题

- **报告 / 历史页的筹码列是「不可用」？** Actions 默认 `ENABLE_CHIP_DISTRIBUTION=false`，在仓库 `Variables` 里设为 `true` 后重跑。
- **业绩预期一栏时有时无？** 优先用模型输出；模型没写时用 AkShare 已披露的业绩预告 / 快报补齐并标 `earnings_outlook_source=fundamental_pipeline`；两者都没有才省略。
- **`/overview?tab=history` 打不开或空白？**（旧 `/history` 链接会自动跳转到这里） 先确认 `HISTORY_VIEW_TOKEN` 正确、Upstash 已连通、至少有一次归档写成功；token 首次访问会种 Cookie，之后可省略。
- **免费行情源报错 / 限流？** 属于上游波动，配置 `TICKPLUS_API_KEY`（A 股）或 `TUSHARE_TOKEN` 可显著提升稳定性。
- **Vercel 部署后模型调用失败？** Vercel 函数只做轻量调度；若把重分析放上去会超时，分析请在 Actions 或本地跑。

## 📄 License、致谢与免责声明

本项目基于 [ZhuLinsen/daily_stock_analysis](https://github.com/ZhuLinsen/daily_stock_analysis)（MIT License，© 2026 ZhuLinsen）二次开发，遵循同样的 [MIT License](LICENSE)。感谢上游作者的持续维护；本分支的云端调度、持仓截图入库与历史归档等增量改动同样以 MIT 发布。

本项目仅供学习和研究使用，不构成任何投资建议。股市有风险，投资需谨慎。作者不对使用本项目产生的任何损失负责。
