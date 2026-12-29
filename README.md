# FlashTape

自托管开源 **新闻驱动加密 + 美股多通道极速交易终端**。

> **设计目标**：零托管、零数据上传、纯异步轻量（零 `pandas`/`numpy`，常驻 `< 125MB` RAM，适配 1C1G VPS 或本机），将多源实时突发快讯、美股宏观/财报流、Polymarket 预测市场异动雷达、五通道行情/盘口与执行、AI 研判融合在一个全模块化自由拖拽的 Web `/trade` 工作台中。

---

## 核心特性

### 1. 全模块化自由拖拽工作台 + 多套主题皮肤（零构建原生 ES Modules）
- **4 套精选皮肤 + 自由配色工坊**：内置 **暗黑工业 / 极简亮白 / 护眼暖白 / 深蓝终端** 四套主题，顶栏 `皮肤` 按钮一键自定义主强调色、背景色、面板/K 线底色、国际（绿涨红跌）或亚洲（红涨绿跌）涨跌习惯与字号密度，TradingView Lightweight Charts 画布实时同步换肤并持久化至 `localStorage`。
- **任意模块自由换位**：按住 **快讯磁带流 / K 线画布 / L2 盘口 / 极速下单 / 底部持仓抽屉** 任意模块的 `⋮⋮` 拖拽握把拖至目标位置即可左右/上下互换（零 DOM 闪烁，支持一键左右镜像与一键复位，配置持久化至 `localStorage`）。
- **四向无极缩放**：全工作台 4 条分割线均采用 Pointer Capture 抗失焦拖拽 + `ResizeObserver` 60fps 实时重绘 K 线画布，双击任意分割线自动重置。
- **极致打板交互**：`⌘K` 全局极速指令面板（含换肤/布局/切盘）、全键盘反射热键（`/`、`j/k`、`1-4`、`Shift+B/S`、`b/r/x`）、快讯悬停防误点锁定、`rAF` 合帧盘口渲染与按钮乐观防重微态。

### 2. 五通道统一行情与执行引擎 (`market_adapter.py`, `execution_engine.py`)
- **HL（Hyperliquid 永续）**：全量链上加密永续 + **HIP-3 `xyz` 美股/贵金属 7×24 永续**（如 `xyz:NVDA`、`xyz:TSLA`、`xyz:AAPL`、`xyz:GOLD`），支持无提币权限 Agent Wallet 实盘。
- **OKX（OKX V5 永续）**：支持模拟盘与实盘 V5 签名下单、杠杆自动同步与合规 `ctVal`/`tickSz` 量化。
- **BN永续（Binance U 本位合约）**：全量加密永续 + `NVDA`/`TSLA`/`AAPL`/`MSFT`/`AMZN`/`META`/`GOOGL`/`SPY`/`QQQ`/`XAU` 等美股/贵金属永续，支持测试网与实盘。
- **BN现货（Binance 现货 1x）**：遇 451 自动降级 `data-api.binance.vision`，全量 USDT 现货与股票代币，自动锁定 1x 杠杆。
- **美股（US Equities）**：免 Key 直连 Yahoo Finance 盘前/盘中/盘后报价与 1m~1d K 线（支持搜索框回车直查任意美股代码），自动透视 **BN永续 / HL `xyz`** 7×24 镜像 L2 盘口并支持一键切盘。
- **高保真模拟盘与风控闭环**：默认 `Paper` 模式零 API Key 开箱即用；内置市价 / 保护 IOC（滑点护盾）/ 回调 Maker / SFP 反杀 / 限价 / TWAP 拆单、1% R 以损定仓、满 1R 自动推保本 + 追踪止盈、单日亏损熔断锁与打板战绩复盘。

### 3. 多源突发快讯 + 宏观/财报流 + Polymarket 雷达 (`news_engine.py`, `polymarket_radar.py`)
- **免 Key 多源直连**：Tree of Alpha（WS + REST）、Binance 官方上币/下架公告、Odaily、PANews，以及 **CNBC Markets / CNBC 财报 / MarketWatch / FinancialJuice** 美股宏观与财报实时流。
- **事件工程与自进化**：事件聚类去重、板块联动未动龙二推荐（Sympathy Graph）、辟谣感知本地规则打分、SQLite WAL 后台单写者批写事件事后收益统计，以及可选 AI 深度研判（兼容 Gemini / OpenAI / DeepSeek / 通义千问等任意 OpenAI 兼容接口）与 Keenable 原文交叉核验。
- **Polymarket 先验异动雷达**：追踪高流动性预测市场 5m/15m/1h 概率突变（Δpp），自动映射关联加密标的。

### 4. 聪明钱雷达与跨所公开带单追踪 (`smart_money.py`, `js/smart_money.js`)
- **Hyperliquid 全网主网盈利榜（低内存流式裁剪）**：后台流式解析主网全量排行榜，自动过滤高频做市/刷量号，仅常驻精选 Top 150（`< 100KB` 内存），支持按日/周/月/全周期及 PnL/ROI/净值排序。
- **单地址 4 维深度透视**：一次性聚合目标地址的 **主网 + HIP-3 (`xyz`) 实时持仓**、**活跃限价挂单与 TP/SL 止损触发单**、**30d 成交胜率 / 盈亏因子 / 偏爱币种**，并支持一键切 K 线与一键跟多/跟空。
- **自动 Top + 自选持久化监控池与全链路联动**：默认自动追踪 Top 5 方向性盈利大户，支持手动添加任意 42 位 `0x` 地址及备注（持久化至 `data/smart_money_watch.json`，权限 `0600`）。后台每 25s 差分检测新开仓、加减仓（≥35%）、反手与全平异动，实时推入右侧 **Live Tape**（带独立「不含聪明钱」与「聪明钱」过滤开关），并在当前币种 K 线画布叠加聪明钱成本线、强平线与触发防线（受工具栏 `聪明钱线` 开关控制）。
- **原生免 Key 跨所带单直连 + 可选兼容聚合源**：内置原生免 Key Binance 合约带单（`portfolioId`）与 OKX 合约带单（`uniqueCode`）公开查询器；同时支持用户自行配置任意兼容 JSON 对手盘聚合源（支持 `FLASHTAPE_COMPARE_FEED_URL` 环境变量或 UI 输入，默认留空零第三方依赖）。

### 5. 高性能低延迟后端内核
- `ConnectionHub` 零队头阻塞（Zero-HOL）广播：每连接有界队列 + 单次 JSON 预序列化 + 紧凑 `book_tick` 载荷（单帧省流 63.8%）。
- `AlphaSQLiteStore` 单写者异步批量提交线程：主事件循环微秒级入队，零磁盘阻塞。
- `HyperliquidLiveStream` `FIRST_COMPLETED` 事件驱动 0ms 切币唤醒 + `AllMidsPriceRing` O(log N) 查价 + `MarketAdapter` Single-Flight 并发去重。

---

## 目录结构

```text
.
├── run_terminal.py                  # FlashTape 终端一键启动入口
├── requirements-terminal.txt        # 纯异步生产运行依赖（零 pandas/numpy）
├── requirements.txt                 # 完整开发与测试依赖（含 pytest）
├── scripts/
│   └── deploy.sh.example            # 脱敏版通用 Linux VPS + Cloudflare Tunnel 部署模板
├── src/
│   └── terminal/
│       ├── app.py                   # FastAPI 主服务、Zero-HOL WS 广播与密码锁中间件
│       ├── market_adapter.py        # 五通道行情、K线、纯 Python 筹码结构、L2 盘口与 WS 流
│       ├── execution_engine.py      # Paper 模拟盘 + OKX / HL / Binance(永续+现货) 实盘执行
│       ├── news_engine.py           # 加密 + 美股宏观/财报多源快讯与 AI 研判引擎
│       ├── alpha_store.py           # SQLite WAL 异步批写、事件聚类与板块联动图谱
│       ├── polymarket_radar.py      # Polymarket 预测市场异动雷达
│       ├── smart_money.py           # HL 盈利榜、4维地址透视、自动/自选监控池与跨所带单追踪
│       ├── keenable_enricher.py     # 可选外部原文交叉核验器
│       └── static/                  # 零构建原生 ES Modules 前端 (index.html, styles.css, js/*.js)
└── tests/                           # Pytest 自动化测试与金融不变量 / 性能 / AST 护栏门禁
```

---

## 快速开始

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-terminal.txt

PYTHONPATH=. python run_terminal.py --host 127.0.0.1 --port 8787
# 浏览器打开 http://127.0.0.1:8787/trade
```

进入终端后点击右上角 **设置** 可按需配置：
- 访问密码锁（公网通过隧道访问时强烈建议开启）
- 交易模式（默认 `paper` 模拟盘；实盘支持 Binance 永续/现货、Hyperliquid Agent Wallet、OKX V5）
- 可选 AI 模型（兼容 OpenAI / Gemini / DeepSeek 接口）与 Telegram 高分快讯推送

### 云端轻量部署（VPS + Cloudflare Tunnel）

```bash
cp scripts/deploy.sh.example scripts/deploy.sh
chmod +x scripts/deploy.sh
DEPLOY_HOST="ubuntu@your-server-ip" ./scripts/deploy.sh
```

> `scripts/deploy.sh` 已被加入 `.gitignore`，避免个人服务器地址误提交。

---

## 运行测试与护栏门禁

```bash
pip install -r requirements.txt
PYTHONPATH=. pytest -v
```

---

## 隐私、实盘边界与安全防护

### 实盘执行能力边界（透明约定）
- **原生交易所 TP/SL 与自动撤旧保护单**：
  - **OKX V5**：通过 `attachAlgoOrds` 原子附带（市价与限价单均原生绑定主单，成交后激活、平仓自动失效）；
  - **Hyperliquid**：市价/保护 IOC 主单成交后挂原生 `reduce_only` 触发止损/止盈单；全平/反手时自动撤销遗留保护单；限价单未成交时不预发必然被拒的独立止损单并显式提示；
  - **Binance 永续**：遵循 2025-12-09 币安接口变更，止损/止盈单走 **`POST /fapi/v1/algoOrder`**（`algoType=CONDITIONAL` + `triggerPrice`），全平/反手时自动调 `DELETE /fapi/v1/algoOpenOrders` 与 `DELETE /fapi/v1/allOpenOrders` 清理遗留保护单；限价单未成交时不预发独立止损单；
  - **Binance 现货**：不支持原子附带止损，成交后显式提示前往交易所挂 OCO 保护。
- **精度、拒单与订单类型白名单**：OKX 全程使用 `Decimal` 按 `lotSz`/`minSz` 向下量化，原生支持小数张（严禁把不足 1 张凑整放大成 1 张）；Hyperliquid 与 OKX 子回执严格校验 `statuses[].error` / `sCode`，拒单绝不误报成交；实盘限价单返回 `is_resting=True` 并明确显示「限价单已挂出等待成交」；实盘严格白名单放行 `MARKET`/`LIMIT`/`PROTECTED_IOC`/`PULLBACK_MAKER`，强硬拦截 `SFP_FADE` 等 Paper 条件单防止误按市价立即成交。
- **实盘单日亏损熔断锁（Fail-Closed + 磁盘持久化）**：日内 UTC 锚点持久化至 `data/live_risk_state.json`（重启不重算）；每次实盘开新仓及「一键反手」前均强制拉取交易所实时净值（不依赖过期缓存），网络异常读不到余额时严格 Fail-Closed 拦截开新仓、永不拦截 `reduce_only` 平仓；后台循环定时同步实盘净值。
- **Paper 专用功能**：自动 1R 推保本/追踪止盈、本地自动 TWAP 拆单与「SFP 反杀」仅在 `Paper` 模拟盘生效，实盘前后端均已强禁用。

### 安全与密钥零静默原则
- **Host 白名单防 DNS Rebinding + 同源防 CSRF / CSWSH**：全部路由强制校验 Host 白名单（默认仅放行本机回环 `127.0.0.1`/`localhost`/`::1` 及 `FLASHTAPE_ALLOWED_HOSTS`；仅开启密码锁后额外允许 `*.trycloudflare.com`），即使攻击者把恶意域名解析到 `127.0.0.1` 使 `Origin == Host` 也会被立刻 `403`/`4403` 拦截；`/api/*` 与 `/ws/stream` 同时强检 `Origin` / `Sec-Fetch-Site`。
- **全通道统一防爆破与安全 Cookie**：`/api/auth/login`、`/api/auth/status`、`/ws/stream` 及 **`X-Terminal-Password` 请求头** 共享同一套按源 IP 的滑动窗口限流锁（5 分钟连错 5 次锁定 300 秒，返回 `429 Retry-After`）；密码环境变量同时支持 `FLASHTAPE_AUTH_PASSWORD`（推荐）与 `TERMINAL_PASSWORD`；会话 Cookie 强制 `HttpOnly`、`SameSite=Strict`，HTTPS 自动 `Secure`。
- **绝不静默读取本机 `~/.env`**：启动与部署脚本默认绝不读取或上传 `~/.env` 中的 `GEMINI_API_KEY`（仅显式设 `FLASHTAPE_ENABLE_ENV_LLM=1` 或在 Web 设置页主动填写才启用）。
- **全量精确锁版本依赖**：`requirements-terminal.txt` 锁定直接依赖，`requirements-terminal.lock` 锁定全部 39 个直接 + 间接传递依赖（支持 `pip install -r requirements-terminal.lock` 100% 确定性复现）。
- **密钥零托管**：本仓库不包含任何个人 API Key、钱包私钥、交易所凭证、浏览器 Cookie 或服务器 IP；运行时密钥仅保存在本地 `data/terminal_secrets.json`（权限 `0600`），默认被 `.gitignore` 严格忽略。实盘接入时 Hyperliquid 请使用**无提币权限的 Agent Wallet**，Binance / OKX 请关闭提币并绑定 IP 白名单。

## 风险免责声明

本项目仅供信息聚合、行情分析与交易纪律辅助，**不构成任何投资建议**。加密货币、衍生品及美股交易具有高风险，请在充分使用模拟盘验证后再谨慎评估实盘操作。

## License

[MIT](LICENSE)
