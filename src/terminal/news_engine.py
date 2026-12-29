"""实时多源快讯聚合、币种映射、辟谣感知、真 AI JSON 语义打分、“防接盘”5分钟抢跑检测与 Telegram 推送引擎。

数据源（均为已实测 200 OK 的免费公开源）：
- TreeNews (REST + WebSocket): https://news.treeofalpha.com/api/news & wss://news.treeofalpha.com/ws
- ODaily 星球日报 RSS: https://rss.odaily.news/rss/newsflash
- PANews RSS: https://www.panewslab.com/zh/rss/newsflash.xml

注：绝不请求 api.theblockbeats.news（实测 SSL EOF 错误）；零 pandas/numpy 依赖，适配 1C1G 云主机。
"""

from __future__ import annotations

import asyncio
import base64
import email.utils
import hashlib
import html
import json
import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any, Awaitable, Callable, Literal

import httpx

from .keenable_enricher import enrich_breaking_news

from src.terminal.alpha_store import AlphaSQLiteStore, EventClusterTracker, SympathySectorGraph

try:
    import websockets
except ImportError:  # pragma: no cover - 降级兼容
    websockets = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

DECISIONS_API_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
IMG_SRC_RE = re.compile(r'<img[^>]+src=["\'](https?://[^"\'>\s]+)["\']', re.IGNORECASE)

Sentiment = Literal["BULLISH", "BEARISH", "NEUTRAL"]
SourceGroup = Literal["twitter", "en_flash", "cn_flash", "poly", "macro"]

TREENEWS_REST_URL = "https://news.treeofalpha.com/api/news"
TREENEWS_WS_URL = "wss://news.treeofalpha.com/ws"
ODAILY_RSS_URL = "https://rss.odaily.news/rss/newsflash"
PANEWS_RSS_URL = "https://www.panewslab.com/zh/rss/newsflash.xml"
BINANCE_CMS_URL = "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query"
CNBC_MARKETS_RSS_URL = "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258"
CNBC_EARNINGS_RSS_URL = "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=15839135"
MARKETWATCH_RSS_URL = "https://feeds.content.dowjones.io/public/rss/mw_realtimeheadlines"
FINJUICE_RSS_URL = "https://www.financialjuice.com/feed.ashx?xy=rss"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) FlashTapeLocal/2.0",
    "Accept": "application/json, application/xml, text/xml, */*",
}

# 严格排除的英文停用词与金融缩写（防止误识别为代币 Ticker）
STOPWORD_TICKERS = {
    "FOR", "ALL", "ONE", "NEW", "NOW", "SEC", "ETF", "ETP", "USD", "USDT", "USDC",
    "FDUSD", "USDE", "CEO", "CFO", "CTO", "COO", "CMO", "API", "APP", "THE", "AND",
    "BUT", "NOT", "ARE", "WAS", "HAS", "HAD", "GET", "CAN", "ITS", "MAY", "OUT",
    "WHO", "HOW", "WHY", "YES", "NO", "IPO", "GDP", "CPI", "PPI", "PCE", "FOMC",
    "FED", "USA", "UK", "EU", "CN", "HK", "JP", "KR", "KYC", "AML", "DAO", "DEX",
    "CEX", "NFT", "RWA", "TVL", "APR", "APY", "ATH", "ATL", "PNL", "ROI", "OTC",
    "DEFI", "TRADFI", "ERC", "BRC", "SPL", "EVM", "VIP", "TOP", "BIG", "LOW",
    "HIGH", "HOT", "BUY", "SELL", "LONG", "SHORT", "HOLD", "HODL", "PRO", "MAX",
    "MIN", "EST", "UTC", "GMT", "PST", "EDT", "PDT", "PDF", "URL", "DOM", "RSS",
    "AWS", "GPU", "CPU", "LLM", "NLP", "AGI", "DOJ", "CFTC", "OCC", "FDIC",
    "IMF", "BIS", "ECB", "BOJ", "PBOC", "SFC", "MAS", "UAE", "ICO", "IEO",
    "IDO", "TGE", "AIRDROP", "NEWS", "ALERT", "BREAKING", "UPDATE", "FLASH", "JUST",
    "HERE", "LIVE", "FREE", "MORE", "OVER", "INTO", "FROM", "WITH", "THAT", "THIS",
    "WILL", "HAVE", "BEEN", "THEY", "THEM", "WHAT", "WHEN", "YOUR", "THAN", "ALSO",
    "VERY", "MOST", "SOME", "ONLY", "BACK", "LAST", "NEXT", "YEAR", "WEEK", "DAYS",
    "HOUR", "TIME", "DATA", "INFO", "LINK", "PART", "FULL", "REAL", "AUTO", "SAFE",
    "RISK", "ZERO", "OPEN", "HTTP", "HTTPS", "COM", "NET", "ORG", "XYZ",
    "TWAP", "VWAP", "MACD", "RSI", "EMA", "SMA", "POC", "VAH", "VAL", "OI", "CVD",
    "AI", "PR", "QA", "IT", "IS", "IN", "ON", "AT", "TO", "BY", "OF", "AS", "AN",
    "OR", "IF", "SO", "UP", "DO", "GO", "US", "AM", "PM", "Q1", "Q2", "Q3", "Q4",
}

# 中英文别名 -> 标准币种符号
COIN_ALIASES: list[tuple[str, re.Pattern[str]]] = [
    ("BTC", re.compile(r"(?:\bBTC\b|\bbitcoin\b|比特币|大饼)", re.IGNORECASE)),
    ("ETH", re.compile(r"(?:\bETH\b|\bethereum\b|以太坊|以太币)", re.IGNORECASE)),
    ("SOL", re.compile(r"(?:\bSOL\b|\bsolana\b|索拉纳)", re.IGNORECASE)),
    ("HYPE", re.compile(r"(?:\bHYPE\b|\bhyperliquid\b)", re.IGNORECASE)),
    ("BNB", re.compile(r"(?:\bBNB\b|\bbinance\s+coin\b|币安币)", re.IGNORECASE)),
    ("XRP", re.compile(r"(?:\bXRP\b|\bripple\b|瑞波)", re.IGNORECASE)),
    ("DOGE", re.compile(r"(?:\bDOGE\b|\bdogecoin\b|狗狗币)", re.IGNORECASE)),
    ("SUI", re.compile(r"(?:\bSUI\b)", re.IGNORECASE)),
    ("AAVE", re.compile(r"(?:\bAAVE\b)", re.IGNORECASE)),
    ("LINK", re.compile(r"(?:\bLINK\b|\bchainlink\b)", re.IGNORECASE)),
    ("AVAX", re.compile(r"(?:\bAVAX\b|\bavalanche\b|雪崩)", re.IGNORECASE)),
    ("PEPE", re.compile(r"(?:\bPEPE\b)", re.IGNORECASE)),
    ("TRUMP", re.compile(r"(?:\$TRUMP\b|\bTRUMP\s+coin\b|\bOFFICIAL\s+TRUMP\b)", re.IGNORECASE)),
    ("UNI", re.compile(r"(?:\bUNI\b|\buniswap\b)", re.IGNORECASE)),
    ("ARB", re.compile(r"(?:\bARB\b|\barbitrum\b)", re.IGNORECASE)),
    ("OP", re.compile(r"(?:\boptimism\b|\$OP\b)", re.IGNORECASE)),
    ("APT", re.compile(r"(?:\bAPT\b|\baptos\b)", re.IGNORECASE)),
    ("TIA", re.compile(r"(?:\bTIA\b|\bcelestia\b)", re.IGNORECASE)),
    ("PENDLE", re.compile(r"(?:\bPENDLE\b)", re.IGNORECASE)),
    ("ENA", re.compile(r"(?:\bENA\b|\bethena\b)", re.IGNORECASE)),
    ("ONDO", re.compile(r"(?:\bONDO\b)", re.IGNORECASE)),
    ("TON", re.compile(r"(?:\bTON\b|\btoncoin\b)", re.IGNORECASE)),
    ("LTC", re.compile(r"(?:\bLTC\b|\blitecoin\b|莱特币)", re.IGNORECASE)),
    ("BCH", re.compile(r"(?:\bBCH\b|比特现金)", re.IGNORECASE)),
    ("ADA", re.compile(r"(?:\bADA\b|\bcardano\b|艾达币)", re.IGNORECASE)),
    ("DOT", re.compile(r"(?:\bDOT\b|\bpolkadot\b|波卡)", re.IGNORECASE)),
    ("NEAR", re.compile(r"(?:\bNEAR\b)", re.IGNORECASE)),
    ("WIF", re.compile(r"(?:\bWIF\b|\bdogwifhat\b)", re.IGNORECASE)),
    ("SHIB", re.compile(r"(?:\bSHIB\b|\bshiba\b)", re.IGNORECASE)),
    ("WLD", re.compile(r"(?:\bWLD\b|\bworldcoin\b)", re.IGNORECASE)),
    ("TAO", re.compile(r"(?:\bTAO\b|\bbittensor\b)", re.IGNORECASE)),
    ("CRV", re.compile(r"(?:\bCRV\b|\bcurve\b)", re.IGNORECASE)),
    ("MKR", re.compile(r"(?:\bMKR\b|\bmakerdao\b)", re.IGNORECASE)),
    ("JUP", re.compile(r"(?:\bJUP\b|\bjupiter\b)", re.IGNORECASE)),
    ("INJ", re.compile(r"(?:\bINJ\b|\binjective\b)", re.IGNORECASE)),
    ("SEI", re.compile(r"(?:\bSEI\b)", re.IGNORECASE)),
    ("STRK", re.compile(r"(?:\bSTRK\b|\bstarknet\b)", re.IGNORECASE)),
    ("LDO", re.compile(r"(?:\bLDO\b|\blido\b)", re.IGNORECASE)),
    ("DYDX", re.compile(r"(?:\bDYDX\b)", re.IGNORECASE)),
    ("ZRO", re.compile(r"(?:\bZRO\b|\blayerzero\b)", re.IGNORECASE)),
    ("TRX", re.compile(r"(?:\bTRX\b|\btron\b|波场)", re.IGNORECASE)),
    ("FIL", re.compile(r"(?:\bFIL\b|\bfilecoin\b)", re.IGNORECASE)),
    ("ATOM", re.compile(r"(?:\bATOM\b|\bcosmos\b)", re.IGNORECASE)),
    ("PUMP", re.compile(r"(?:\$PUMP\b|\bpump\.fun\b)", re.IGNORECASE)),
    ("WLFI", re.compile(r"(?:\bWLFI\b)", re.IGNORECASE)),
    ("XMR", re.compile(r"(?:\bXMR\b|\bmonero\b|门罗币)", re.IGNORECASE)),
    ("ZEC", re.compile(r"(?:\bZEC\b|\bzcash\b)", re.IGNORECASE)),
    ("MANTRA", re.compile(r"(?:\bMANTRA\b|\$OM\b)", re.IGNORECASE)),
    # 美股 / 宏观 ETF / 贵金属别名（与美股频道、BN 永续及 HL xyz 联动）
    ("NVDA", re.compile(r"(?:\bNVDA\b|\bnvidia\b|英伟达)", re.IGNORECASE)),
    ("TSLA", re.compile(r"(?:\bTSLA\b|\btesla\b|特斯拉)", re.IGNORECASE)),
    ("AAPL", re.compile(r"(?:\bAAPL\b|\bapple\s+(?:inc|stock|shares|earnings|iphone)\b|苹果公司|苹果财报)", re.IGNORECASE)),
    ("MSFT", re.compile(r"(?:\bMSFT\b|\bmicrosoft\b|微软)", re.IGNORECASE)),
    ("AMZN", re.compile(r"(?:\bAMZN\b|\bamazon\b|亚马逊)", re.IGNORECASE)),
    ("META", re.compile(r"(?:\$META\b|\bMeta\s+Platforms\b|\bMeta\s+(?:earnings|stock|shares|AI)\b|脸书)", re.IGNORECASE)),
    ("GOOGL", re.compile(r"(?:\bGOOGL?\b|\balphabet\b|\bgoogle\b|谷歌)", re.IGNORECASE)),
    ("AMD", re.compile(r"(?:\bAMD\b|\badvanced\s+micro\s+devices\b)", re.IGNORECASE)),
    ("PLTR", re.compile(r"(?:\bPLTR\b|\bpalantir\b)", re.IGNORECASE)),
    ("COIN", re.compile(r"(?:\$COIN\b|\bcoinbase\b)", re.IGNORECASE)),
    ("MSTR", re.compile(r"(?:\bMSTR\b|\bmicrostrategy\b|\bStrategy\s+(?:buys|acquires|bitcoin|BTC|stock)\b|微策略)", re.IGNORECASE)),
    ("HOOD", re.compile(r"(?:\bHOOD\b|\brobinhood\b)", re.IGNORECASE)),
    ("CRCL", re.compile(r"(?:\bCRCL\b|\bcircle\s+(?:ipo|stock|shares|internet)\b)", re.IGNORECASE)),
    ("SPY", re.compile(r"(?:\bSPY\b|\bS&P\s*500\b|标普500|标普)", re.IGNORECASE)),
    ("QQQ", re.compile(r"(?:\bQQQ\b|\bnasdaq\s*100\b|\bnasdaq\b|纳斯达克|纳指)", re.IGNORECASE)),
    ("INTC", re.compile(r"(?:\bINTC\b|\bintel\b|英特尔)", re.IGNORECASE)),
    ("ORCL", re.compile(r"(?:\bORCL\b|\boracle\s+(?:corp|cloud|earnings|stock|shares)\b)", re.IGNORECASE)),
    ("NFLX", re.compile(r"(?:\bNFLX\b|\bnetflix\b|奈飞)", re.IGNORECASE)),
    ("AVGO", re.compile(r"(?:\bAVGO\b|\bbroadcom\b|博通)", re.IGNORECASE)),
    ("BABA", re.compile(r"(?:\bBABA\b|\balibaba\b|阿里巴巴)", re.IGNORECASE)),
    ("XAU", re.compile(r"(?:\bXAU\b|\bspot\s+gold\b|\bgold\s+(?:futures|price|surges|hits|record)\b|现货黄金)", re.IGNORECASE)),
]

DOLLAR_TICKER_RE = re.compile(r"\$([A-Z][A-Z0-9]{1,9})\b")
PAIR_TICKER_RE = re.compile(r"\b([A-Z][A-Z0-9]{1,9})USDT\b")
HTML_TAG_RE = re.compile(r"<[^>]+>")
WS_COLLAPSE_RE = re.compile(r"\s+")
JSON_BLOCK_RE = re.compile(r"\{[\s\S]*\}")
DIGEST_TITLE_RE = re.compile(
    r"(?:星球早讯|星球晚讯|星球午讯|早报|晚报|午报|日报|周报|月报|隔夜要闻|每日精选|24小时热门|大事件汇总|投融资周报|daily\s+recap|weekly\s+(?:\w+\s+)?recap|morning\s+brief|evening\s+brief)",
    re.IGNORECASE,
)

# 辟谣 / 否定反转检测词（防止把“辟谣未被盗”误判为高分 BEARISH）
DEBUNK_PATTERNS: list[str] = [
    "not hacked", "wasn't hacked", "was not hacked", "no exploit", "no hack",
    "not exploited", "denies", "denied", "deny ", "fake news", "false alarm",
    "rumor is false", "unfounded", "misleading", "hoax", "debunk", "clarifies no",
    "funds are safu", "funds are safe", "no funds lost",
    "辟谣", "不实消息", "不实", "假的", "假消息", "并非", "并未被盗", "未被盗",
    "未发生安全", "未受影响", "否认", "澄清", "系误传", "虚惊一场", "资金安全",
]

# 高权重利空关键词
BEARISH_KEYWORDS: list[tuple[str, int, str]] = [
    ("hack", 26, "安全预警"),
    ("hacked", 28, "安全预警"),
    ("exploit", 26, "安全预警"),
    ("drained", 28, "安全预警"),
    ("stolen", 22, "安全预警"),
    ("vulnerability", 20, "安全预警"),
    ("attack", 16, "安全预警"),
    ("rug pull", 30, "安全预警"),
    ("rugpull", 30, "安全预警"),
    ("delist", 26, "下架预警"),
    ("delisting", 26, "下架预警"),
    ("suspend", 18, "风险预警"),
    ("halt", 18, "宕机/暂停"),
    ("outage", 20, "宕机/暂停"),
    ("lawsuit", 20, "监管诉讼"),
    ("sued", 20, "监管诉讼"),
    ("charges", 18, "监管诉讼"),
    ("subpoena", 18, "监管诉讼"),
    ("ban ", 18, "监管预警"),
    ("bankrupt", 28, "暴雷预警"),
    ("bankruptcy", 28, "暴雷预警"),
    ("insolv", 26, "暴雷预警"),
    ("liquidat", 14, "大额清算"),
    ("dump", 14, "抛压异动"),
    ("sell-off", 16, "抛压异动"),
    ("selloff", 16, "抛压异动"),
    ("rate hike", 22, "宏观/利率"),
    ("hawkish", 16, "宏观/利率"),
    ("tariff", 16, "宏观/政策"),
    ("misses estimates", 22, "财报/数据"),
    ("missed estimates", 22, "财报/数据"),
    ("earnings miss", 22, "财报/数据"),
    ("cuts guidance", 22, "财报/数据"),
    ("lowers guidance", 20, "财报/数据"),
    ("downgrades", 14, "评级/机构"),
    ("hotter-than-expected", 18, "宏观/通胀"),
    ("higher-than-expected cpi", 22, "宏观/通胀"),
    ("业绩不及预期", 22, "财报/数据"),
    ("下调指引", 22, "财报/数据"),
    ("outflow", 12, "资金流出"),
    ("unlock", 12, "代币解锁"),
    ("investigation", 18, "监管调查"),
    ("黑客", 28, "安全预警"),
    ("被盗", 28, "安全预警"),
    ("漏洞", 24, "安全预警"),
    ("攻击", 18, "安全预警"),
    ("风险", 12, "安全预警"),
    ("预警", 16, "安全预警"),
    ("下架", 26, "下架预警"),
    ("暂停提现", 26, "风险预警"),
    ("停机", 20, "宕机/暂停"),
    ("宕机", 22, "宕机/暂停"),
    ("诉讼", 20, "监管诉讼"),
    ("起诉", 20, "监管诉讼"),
    ("调查", 16, "监管调查"),
    ("处罚", 16, "监管处罚"),
    ("破产", 28, "暴雷预警"),
    ("清算", 14, "大额清算"),
    ("爆仓", 14, "大额清算"),
    ("净流出", 14, "资金流出"),
    ("减持", 12, "抛压异动"),
    ("抛售", 16, "抛压异动"),
    ("暴跌", 14, "行情异动"),
    ("跌破", 10, "行情异动"),
    ("加息", 22, "宏观/利率"),
    ("鹰派", 16, "宏观/利率"),
    ("关税", 16, "宏观/政策"),
    ("解锁", 10, "代币解锁"),
    ("量子攻击", 18, "安全预警"),
]

# 高权重利多关键词
BULLISH_KEYWORDS: list[tuple[str, int, str]] = [
    ("will list", 30, "上币"),
    ("listing", 24, "上币"),
    ("lists ", 22, "上币"),
    ("listed on", 24, "上币"),
    ("binance futures", 26, "上币"),
    ("binance alpha", 18, "上币"),
    ("coinbase roadmap", 26, "上币"),
    ("upbit", 28, "上币"),
    ("launchpool", 22, "上币"),
    ("etf approved", 32, "宏观/ETF"),
    ("approves", 24, "监管利好"),
    ("approved", 22, "监管利好"),
    ("approval", 18, "监管利好"),
    ("buyback", 22, "回购销毁"),
    ("burn", 16, "回购销毁"),
    ("rate cut", 24, "宏观/利率"),
    ("dovish", 16, "宏观/利率"),
    ("inflow", 14, "资金流入"),
    ("accumulate", 14, "巨鲸增持"),
    ("treasury", 14, "机构配置"),
    ("strategic reserve", 24, "宏观/政策"),
    ("partnership", 14, "生态合作"),
    ("integrate", 12, "生态合作"),
    ("mainnet", 16, "产品升级"),
    ("upgrade", 14, "产品升级"),
    ("airdrop", 14, "空投动态"),
    ("record high", 18, "行情异动"),
    ("all-time high", 18, "行情异动"),
    ("surge", 14, "行情异动"),
    ("jump", 12, "行情异动"),
    ("rally", 12, "行情异动"),
    ("beat estimate", 20, "财报/数据"),
    ("beats estimates", 22, "财报/数据"),
    ("earnings beat", 22, "财报/数据"),
    ("revenue beat", 20, "财报/数据"),
    ("raises guidance", 22, "财报/数据"),
    ("hikes guidance", 22, "财报/数据"),
    ("upgrades ", 14, "评级/机构"),
    ("cooler-than-expected", 18, "宏观/通胀"),
    ("上调指引", 22, "财报/数据"),
    ("非农", 14, "宏观/数据"),
    ("美联储", 14, "宏观/利率"),
    ("上币", 28, "上币"),
    ("上线现货", 28, "上币"),
    ("上线永续", 26, "上币"),
    ("上线合约", 24, "上币"),
    ("获批", 26, "监管利好"),
    ("批准", 22, "监管利好"),
    ("回购", 22, "回购销毁"),
    ("销毁", 18, "回购销毁"),
    ("降息", 24, "宏观/利率"),
    ("鸽派", 16, "宏观/利率"),
    ("净流入", 14, "资金流入"),
    ("增持", 16, "巨鲸增持"),
    ("加仓", 14, "巨鲸增持"),
    ("战略储备", 24, "宏观/政策"),
    ("合作", 14, "生态合作"),
    ("主网", 16, "产品升级"),
    ("升级", 12, "产品升级"),
    ("历史新高", 18, "行情异动"),
    ("突破", 12, "行情异动"),
    ("暴涨", 14, "行情异动"),
    ("融资", 14, "融资动态"),
    ("财报超预期", 22, "财报/数据"),
    ("释放", 8, "生态进展"),
    ("缓解", 12, "情绪修复"),
]

# 权威媒体/重要信源加权
SOURCE_BONUS = {
    "binance": 14,
    "coinbase": 14,
    "upbit": 16,
    "okx": 10,
    "bybit": 10,
    "bloomberg": 12,
    "reuters": 12,
    "wsj": 12,
    "sec": 14,
    "fed": 14,
    "treenews": 6,
    "blogs": 6,
    "twitter": 4,
    "odaily": 4,
    "panews": 4,
    "cnbc": 10,
    "marketwatch": 8,
    "financialjuice": 10,
}


@dataclass
class NewsItem:
    """标准化的快讯条目结构（V3 含事件聚类、Decision-2 概率校准、视觉读图抢跑、同板块龙二补涨与战术推荐）。"""

    id: str
    source: str
    source_group: SourceGroup
    title: str
    body: str
    url: str
    timestamp_ms: int
    coins: list[str] = field(default_factory=list)
    score: int = 50
    sentiment: Sentiment = "NEUTRAL"
    tag: str = "市场快讯"
    ai_summary: str = ""
    ai_enhanced: bool = False
    kind: str | None = None
    priced_in_pct: float | None = None
    priced_in_badge: str = ""
    image_url: str = ""
    cluster_id: str = ""
    is_first_mover: bool = True
    confirm_count: int = 1
    calibrated_prob: float | None = None
    calibrated_conf: float | None = None
    vision_extracted: bool = False
    recommended_tactic: str = ""
    sympathy_laggards: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _strip_html(raw: str) -> str:
    if not raw:
        return ""
    text = HTML_TAG_RE.sub(" ", raw)
    text = html.unescape(text)
    return WS_COLLAPSE_RE.sub(" ", text).strip()


def _normalize_fingerprint(text: str) -> str:
    cleaned = re.sub(r"https?://\S+", "", text.lower())
    cleaned = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", cleaned)
    return hashlib.sha1(cleaned[:140].encode("utf-8")).hexdigest()[:16]


def extract_coins(text: str, suggestions: list[dict[str, Any]] | None = None) -> list[str]:
    """从快讯文本与 TreeNews suggestions 中提取标准大写币种列表。"""
    found: list[str] = []

    def _add(sym: str) -> None:
        s = (sym or "").strip().upper()
        for suffix in ("-USDT-SWAP", "-USDT", "USDT", "PERP", "-USD"):
            if s.endswith(suffix) and len(s) > len(suffix):
                s = s[: -len(suffix)]
        if not s or len(s) > 10 or not re.fullmatch(r"[A-Z0-9]+", s):
            return
        if s in STOPWORD_TICKERS or s.isdigit():
            return
        if s not in found:
            found.append(s)

    if suggestions:
        for sg in suggestions:
            if isinstance(sg, dict) and sg.get("coin"):
                _add(str(sg["coin"]))

    if text:
        for m in DOLLAR_TICKER_RE.findall(text):
            _add(m)
        for m in PAIR_TICKER_RE.findall(text):
            _add(m)
        for sym, pattern in COIN_ALIASES:
            if pattern.search(text):
                _add(sym)

    return found[:5]


def score_news_item(
    title: str,
    body: str = "",
    source: str = "",
    importance: float | int | None = None,
    kind: str | None = None,
    coins: list[str] | None = None,
) -> tuple[int, Sentiment, str, str]:
    """确定性毫秒级新闻影响打分器（V2 支持辟谣与否定反转感知）。

    返回：(score 0~100, sentiment, tag, 中文一句话速读简报)
    """
    full_text = f"{title} {body}".strip()
    lower_text = full_text.lower()
    src_lower = (source or "").lower()
    kind_lower = (kind or "").lower()

    base = 44
    if importance is not None:
        try:
            imp = float(importance)
            base = int(max(30, min(86, 30 + imp * 11)))
        except (TypeError, ValueError):
            pass

    for key, bonus in SOURCE_BONUS.items():
        if key in src_lower:
            base += bonus
            break

    is_debunk = any(p in lower_text for p in DEBUNK_PATTERNS)

    if DIGEST_TITLE_RE.search(title.strip()):
        return (
            min(58, max(36, base)),
            "NEUTRAL",
            "日报/汇总",
            "[日报/汇总] 多事件合集盘点，不作为单币种突发多空催化信号。",
        )

    bull_score = 0
    bear_score = 0
    matched_tags: list[str] = []
    matched_hits: list[str] = []

    if kind_lower in ("hack", "exploit", "outage", "delist", "delisting"):
        if not is_debunk:
            bear_score += 34
            matched_tags.append("安全预警" if kind_lower in ("hack", "exploit") else "宕机/下架")
    elif kind_lower in ("listing", "list"):
        bull_score += 34
        matched_tags.append("上币")
    elif kind_lower in ("macro",):
        base += 14
        matched_tags.append("宏观/数据")

    for kw, weight, tag_name in BEARISH_KEYWORDS:
        if kw in lower_text:
            bear_score += weight
            if tag_name not in matched_tags:
                matched_tags.append(tag_name)
            if kw.strip() not in matched_hits:
                matched_hits.append(kw.strip())

    for kw, weight, tag_name in BULLISH_KEYWORDS:
        if kw in lower_text:
            bull_score += weight
            if tag_name not in matched_tags:
                matched_tags.append(tag_name)
            if kw.strip() not in matched_hits:
                matched_hits.append(kw.strip())

    coin_str = "/".join((coins or [])[:3])

    # 辟谣 / 否认反转保护：利空词与辟谣词同现时，绝不误判为高分 BEARISH
    if is_debunk and (bear_score >= 12 or kind_lower in ("hack", "exploit")):
        score = max(48, min(74, int(base * 0.8 + 14)))
        sentiment: Sentiment = "NEUTRAL"
        tag = "辟谣/澄清"
        target_tip = f"{coin_str} " if coin_str else ""
        summary = f"[辟谣/澄清] 注意：此为辟谣/否认声明，谨防误空 {target_tip}或追空踩踏。"
        return score, sentiment, tag, summary

    eff_bull = min(46, bull_score)
    eff_bear = min(46, bear_score)

    sentiment = "NEUTRAL"
    if eff_bear >= eff_bull + 8 and eff_bear >= 14:
        sentiment = "BEARISH"
    elif eff_bull >= eff_bear + 8 and eff_bull >= 14:
        sentiment = "BULLISH"

    impact_boost = max(eff_bull, eff_bear)
    score = base + int(impact_boost * 0.72)

    if coins and sentiment != "NEUTRAL":
        score += 5
    elif not coins and score > 76 and kind_lower != "macro":
        score = min(score, 75)

    # 特殊极端事件保底高分（已排除辟谣场景；Blogs 长文需标题本身命中强突发词）
    is_blog_non_breaking = (
        "blogs" in src_lower
        and kind_lower not in ("hack", "exploit", "outage", "delist", "delisting", "listing", "list", "macro")
        and not any(
            k in title.lower()
            for k in ("hacked", "exploit", "drained", "will list", "etf approved", "bankrupt")
        )
    )
    if not is_blog_non_breaking:
        if kind_lower in ("hack", "exploit") or any(
            k in lower_text for k in ("will list", "binance futures", "etf approved", "被盗", "黑客", "上线现货", "上币")
        ):
            if sentiment != "NEUTRAL":
                score = max(score, 82)
    else:
        score = min(score, 74)

    score = max(18, min(98, int(score)))

    if matched_tags:
        tag = matched_tags[0]
    elif "twitter" in src_lower:
        tag = "大V动态"
    else:
        tag = "市场快讯"

    if sentiment == "BULLISH":
        dir_text = "偏利多"
        action_hint = f"关注 {coin_str} 短线突破或追多承接" if coin_str else "留意风险资产整体回暖"
    elif sentiment == "BEARISH":
        dir_text = "偏利空"
        action_hint = f"警惕 {coin_str} 流动性踩踏与急跌风险" if coin_str else "注意控制多头敞口与风控"
    else:
        dir_text = "中性偏观察"
        action_hint = f"关注 {coin_str} 后续盘口量能确认" if coin_str else "建议结合 K 线关键位等待确认"

    hits_preview = "、".join(matched_hits[:3])
    if hits_preview:
        summary = f"[{tag}] 触发「{hits_preview}」信号，情绪{dir_text}（{score}分）— {action_hint}。"
    else:
        summary = f"[{tag}] {dir_text}（{score}分）— {action_hint}。"

    return score, sentiment, tag, summary


def _parse_rss_time_ms(pub_date: str | None) -> int:
    if not pub_date:
        return int(time.time() * 1000)
    try:
        dt = email.utils.parsedate_to_datetime(pub_date.strip())
        return int(dt.timestamp() * 1000)
    except Exception:
        return int(time.time() * 1000)


def _extract_llm_json(raw_text: str) -> dict[str, Any] | None:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE).strip()
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    m = JSON_BLOCK_RE.search(text)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


class NewsEngine:
    """后台多源实时新闻聚合器（V3：SQLite WAL 持久化 + 事件聚类 + Decision-2 校准 + Gemini 4 视觉读图 + 龙二补涨）。"""

    def __init__(
        self,
        max_items: int = 300,
        on_event: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
        price_context_fetcher: Callable[[str, int], Awaitable[dict[str, Any] | None]] | None = None,
        alpha_store: AlphaSQLiteStore | None = None,
        ring_snapshot_getter: Callable[[str], dict[str, Any] | None] | None = None,
    ) -> None:
        self.max_items = max_items
        self.on_event = on_event
        self.price_context_fetcher = price_context_fetcher
        self.alpha_store = alpha_store
        self.ring_snapshot_getter = ring_snapshot_getter
        self._cluster_tracker = EventClusterTracker()
        self._items: list[NewsItem] = []
        self._items_by_id: dict[str, NewsItem] = {}
        self._seen_ids: deque[str] = deque(maxlen=1000)
        self._seen_id_set: set[str] = set()
        self._seen_fps: deque[str] = deque(maxlen=1000)
        self._seen_fp_set: set[str] = set()
        self._tasks: list[asyncio.Task[Any]] = []
        self._running = False
        self._lock = asyncio.Lock()

        # LLM 可选增强配置
        self._llm_base_url: str = ""
        self._llm_api_key: str = ""
        self._llm_model: str = ""

        # Telegram 推送配置（纯文本单向告警）
        self._tg_bot_token: str = ""
        self._tg_chat_id: str = ""
        self._tg_min_score: int = 80

        # 统计计数
        self._decision2_calls: int = 0
        self._vision_calls: int = 0
        self._etag_cache: dict[str, str] = {}
        self._lastmod_cache: dict[str, str] = {}
        self._seen_binance_articles: set[str] = set()
        self._binance_seeded: bool = False
        self._http: httpx.AsyncClient = httpx.AsyncClient(
            timeout=8.0,
            headers=HEADERS,
            follow_redirects=True,
            limits=httpx.Limits(max_connections=24, max_keepalive_connections=12),
        )
        # 复用共享 LLM 长连接池，彻底消除每次 AI 增强重做 DNS+TCP+TLS 握手开销
        self._llm_http: httpx.AsyncClient = httpx.AsyncClient(
            timeout=25.0,
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
        )

        # 信源运行状态
        self.source_status: dict[str, dict[str, Any]] = {
            "treenews_ws": {"connected": False, "last_ms": 0, "error": ""},
            "treenews_rest": {"ok": False, "last_ms": 0, "count": 0, "error": ""},
            "odaily": {"ok": False, "last_ms": 0, "count": 0, "error": ""},
            "panews": {"ok": False, "last_ms": 0, "count": 0, "error": ""},
            "binance_cms": {"ok": False, "last_ms": 0, "count": 0, "error": ""},
            "cnbc_markets": {"ok": False, "last_ms": 0, "count": 0, "error": ""},
            "cnbc_earnings": {"ok": False, "last_ms": 0, "count": 0, "error": ""},
            "marketwatch": {"ok": False, "last_ms": 0, "count": 0, "error": ""},
            "finjuice": {"ok": False, "last_ms": 0, "count": 0, "error": ""},
        }

        if self.alpha_store is not None:
            self._preload_from_sqlite()

    def _preload_from_sqlite(self) -> None:
        if self.alpha_store is None:
            return
        try:
            saved = self.alpha_store.load_recent_news(limit=self.max_items)
            for row in reversed(saved):
                item = NewsItem(**row)
                fp = _normalize_fingerprint(f"{item.title} {item.coins}")
                if self._record_seen(item.id, fp):
                    self._items.append(item)
                    self._items_by_id[item.id] = item
            self._items.sort(key=lambda x: x.timestamp_ms, reverse=True)
        except Exception as e:
            logger.debug("SQLite preload skipped: %s", e)

    def set_llm_config(self, base_url: str, api_key: str, model: str) -> None:
        self._llm_base_url = (base_url or "").strip().rstrip("/")
        self._llm_api_key = (api_key or "").strip()
        self._llm_model = (model or "").strip()

    def set_telegram_config(self, bot_token: str, chat_id: str, min_score: int = 80) -> None:
        self._tg_bot_token = (bot_token or "").strip()
        self._tg_chat_id = (chat_id or "").strip()
        self._tg_min_score = max(50, min(98, int(min_score or 80)))

    def _is_gemini_endpoint(self) -> bool:
        return "generativelanguage.googleapis.com" in (self._llm_base_url or "").lower() and bool(self._llm_api_key)

    def get_status(self) -> dict[str, Any]:
        return {
            "total_items": len(self._items),
            "llm_enabled": bool(self._llm_base_url and self._llm_api_key and self._llm_model),
            "decision2_enabled": self._is_gemini_endpoint(),
            "decision2_calls": self._decision2_calls,
            "vision_calls": self._vision_calls,
            "sqlite_enabled": self.alpha_store is not None,
            "tg_enabled": bool(self._tg_bot_token and self._tg_chat_id),
            "sources": self.source_status,
        }

    def get_news(
        self,
        coin: str | None = None,
        min_score: int = 0,
        group: str | None = None,
        q: str | None = None,
        limit: int = 100,
        exclude_poly: bool = False,
    ) -> list[dict[str, Any]]:
        coin_up = (coin or "").strip().upper()
        q_low = (q or "").strip().lower()
        grp = (group or "").strip().lower()
        out: list[dict[str, Any]] = []
        for it in self._items:
            if min_score and it.score < min_score:
                continue
            if grp and grp != "all" and it.source_group != grp:
                continue
            if exclude_poly and grp != "poly" and (it.source_group == "poly" or it.source == "Polymarket"):
                continue
            if coin_up and coin_up not in it.coins:
                continue
            if q_low:
                hay = f"{it.title} {it.body} {it.source} {' '.join(it.coins)} {it.tag}".lower()
                if q_low not in hay:
                    continue
            out.append(it.to_dict())
            if len(out) >= limit:
                break
        return out

    def get_item_by_id(self, news_id: str) -> NewsItem | None:
        hit = self._items_by_id.get(news_id)
        if hit is not None:
            return hit
        if self.alpha_store is not None and news_id:
            row = self.alpha_store.get_news_row(news_id)
            if row:
                return NewsItem(
                    id=news_id,
                    source=str(row.get("source") or "SQLite"),
                    source_group="en_flash",
                    title="",
                    body="",
                    url="",
                    timestamp_ms=0,
                    score=int(row.get("score") or 50),
                    sentiment=str(row.get("sentiment") or "NEUTRAL"),  # type: ignore[arg-type]
                    tag=str(row.get("tag") or "市场快讯"),
                )
        return None

    def _record_seen(self, news_id: str, fp: str) -> bool:
        if news_id in self._seen_id_set or fp in self._seen_fp_set:
            return False
        if len(self._seen_ids) == self._seen_ids.maxlen:
            old = self._seen_ids.popleft()
            self._seen_id_set.discard(old)
        self._seen_ids.append(news_id)
        self._seen_id_set.add(news_id)
        if len(self._seen_fps) == self._seen_fps.maxlen:
            old_fp = self._seen_fps.popleft()
            self._seen_fp_set.discard(old_fp)
        self._seen_fps.append(fp)
        self._seen_fp_set.add(fp)
        return True

    def _persist_item(self, item: NewsItem) -> None:
        if self.alpha_store is not None:
            try:
                if hasattr(self.alpha_store, "upsert_news_item_async"):
                    self.alpha_store.upsert_news_item_async(item.to_dict())
                else:
                    self.alpha_store.upsert_news_item(item.to_dict())
            except Exception as e:
                logger.debug("SQLite persist news failed (%s): %s", item.id, e)

    def _assign_tactic_and_sympathy(self, item: NewsItem, chg_5m: float | None) -> None:
        """结合 5m 抢跑幅度、首发/复读属性与叙事图谱，自动计算推荐执行战术与同板块未动龙二补涨名单。"""
        if item.sentiment not in ("BULLISH", "BEARISH"):
            item.recommended_tactic = ""
            item.sympathy_laggards = []
            return

        c5 = float(chg_5m) if chg_5m is not None else 0.0
        already_chased = (item.sentiment == "BULLISH" and c5 >= 1.8) or (item.sentiment == "BEARISH" and c5 <= -1.8)

        if already_chased:
            if item.is_first_mover and item.score >= 80:
                item.recommended_tactic = "PULLBACK_MAKER"
            else:
                item.recommended_tactic = "SFP_FADE"
        elif abs(c5) <= 0.95 and item.score >= 72 and item.is_first_mover:
            item.recommended_tactic = "PROTECTED_IOC"
        elif item.score >= 78:
            item.recommended_tactic = "PULLBACK_MAKER"
        else:
            item.recommended_tactic = ""

        if item.coins and self.ring_snapshot_getter is not None and (item.score >= 72 or already_chased):
            item.sympathy_laggards = SympathySectorGraph.find_sympathy_laggards(
                leader_coin=item.coins[0],
                sentiment=item.sentiment,
                leader_chg_5m_pct=chg_5m,
                price_ring_getter=self.ring_snapshot_getter,
                max_picks=2,
            )

    async def _ingest_item(self, item: NewsItem, broadcast: bool = True) -> bool:
        fp = _normalize_fingerprint(f"{item.title} {item.coins}")
        first_item_to_update: NewsItem | None = None
        async with self._lock:
            if not self._record_seen(item.id, fp):
                return False

            # 跨语种/跨源事件聚类（T+0 首发 vs 二手媒体跟进复读）
            if item.source_group != "poly":
                cinfo = self._cluster_tracker.assign_cluster(
                    item_id=item.id,
                    title=item.title,
                    body=item.body,
                    source=item.source,
                    coins=item.coins,
                    timestamp_ms=item.timestamp_ms,
                )
                item.cluster_id = cinfo["cluster_id"]
                item.is_first_mover = bool(cinfo["is_first_mover"])
                item.confirm_count = int(cinfo["confirm_count"])
                if not item.is_first_mover:
                    lag_s = int(cinfo.get("lag_sec") or 0)
                    first_src = str(cinfo.get("first_source") or "前源")
                    if lag_s >= 90 and item.score > 76:
                        item.score = 76
                    if item.ai_summary and "二手跟进" not in item.ai_summary and lag_s >= 30:
                        item.ai_summary = f"[印证#{item.confirm_count} · 晚于{first_src} {lag_s}s] {item.ai_summary}"[:145]
                    first_id = str(cinfo.get("first_item_id") or "")
                    if first_id in self._items_by_id:
                        first_item_to_update = self._items_by_id[first_id]
                        first_item_to_update.confirm_count = item.confirm_count

            # 头部快速有序插入（绝大多数新快讯时间戳为最新，O(1) 插入取代每次 O(N log N) 全量重排）
            if not self._items or item.timestamp_ms >= self._items[0].timestamp_ms:
                self._items.insert(0, item)
            else:
                pos = len(self._items)
                for idx, cur in enumerate(self._items):
                    if item.timestamp_ms >= cur.timestamp_ms:
                        pos = idx
                        break
                self._items.insert(pos, item)
            self._items_by_id[item.id] = item
            if len(self._items) > self.max_items:
                dropped = self._items[self.max_items :]
                self._items = self._items[: self.max_items]
                for d in dropped:
                    self._items_by_id.pop(d.id, None)

        self._persist_item(item)
        if first_item_to_update is not None:
            self._persist_item(first_item_to_update)

        if broadcast and self.on_event is not None:
            try:
                await self.on_event("news_new", item.to_dict())
                if first_item_to_update is not None:
                    await self.on_event("news_updated", first_item_to_update.to_dict())
            except Exception as e:
                logger.debug("news broadcast error: %s", e)

        if broadcast:
            asyncio.create_task(self._post_ingest_pipeline(item))
        return True

    async def _post_ingest_pipeline(self, item: NewsItem) -> None:
        """单条串行后处理流水线：先 0ms priced_in，再可选 AI 增强与辟谣纠偏，根除并发写-写竞态。"""
        if item.coins and self.price_context_fetcher is not None:
            await self._check_priced_in(item)
        has_interesting_image = bool(item.image_url and (len(item.title) < 140 or item.source_group == "twitter" or item.score >= 60))
        if (item.score >= 52 or item.coins or has_interesting_image) and self._llm_base_url and self._llm_api_key and self._llm_model:
            await self._enhance_with_llm(item)
        elif self._tg_bot_token and self._tg_chat_id and item.score >= self._tg_min_score:
            await self._push_telegram(item)

    async def ingest_external_item(self, item: NewsItem, broadcast: bool = True) -> bool:
        """供 Polymarket 赔率先验雷达等外部模块注入实时告警卡片。"""
        return await self._ingest_item(item, broadcast=broadcast)

    async def ingest_exchange_listing(self, venue: str, coin: str) -> bool:
        """供 MarketAdapter 检测到 Hyperliquid / OKX 新增永续合约时 0 秒注入一手快讯。"""
        c = (coin or "").strip().upper()
        if not c:
            return False
        v_name = "Hyperliquid" if venue.lower() == "hyperliquid" else "OKX"
        now_ms = int(time.time() * 1000)
        item = NewsItem(
            id=f"lst_{venue.lower()}_{c}_{now_ms // 60000}",
            source=f"{v_name}合约池",
            source_group="en_flash",
            title=f"[一手合约上线] {v_name} 永续合约池刚刚新增交易标的 {c}",
            body=f"系统元数据 Diff 监控发现 {v_name} 刚刚挂载 {c} 永续合约，领先二手媒体 15~45 秒。",
            url="https://app.hyperliquid.xyz/trade" if v_name == "Hyperliquid" else f"https://www.okx.com/trade-swap/{c.lower()}-usdt-swap",
            timestamp_ms=now_ms,
            coins=[c],
            score=94,
            sentiment="BULLISH",
            tag="新币上线",
            ai_summary=f"{v_name} 链上/盘口一手新增 {c}，关注首轮冲高与 L2 滑点风险。",
            recommended_tactic="PROTECTED_IOC",
        )
        return await self._ingest_item(item, broadcast=True)

    async def _check_priced_in(self, item: NewsItem) -> None:
        """0ms 全市场抢跑检测 + 同板块未动龙二补涨筛选 + 事件事后收益率追踪注册。"""
        if not item.coins or self.price_context_fetcher is None:
            return
        coin = item.coins[0]
        try:
            ctx = await self.price_context_fetcher(coin, item.timestamp_ms)
            if not ctx or ctx.get("change_5m_pct") is None:
                return
            chg = float(ctx["change_5m_pct"])
            cur_px = float(ctx.get("price") or 0.0)
            item.priced_in_pct = round(chg, 2)
            if item.sentiment == "BULLISH" and chg >= 2.0:
                item.priced_in_badge = f"5m已抢跑 {chg:+.2f}% (防接盘)"
            elif item.sentiment == "BEARISH" and chg <= -2.0:
                item.priced_in_badge = f"5m已抢跑 {chg:+.2f}% (防追空)"
            elif abs(chg) <= 0.85 and item.score >= 72 and item.sentiment != "NEUTRAL":
                item.priced_in_badge = f"5m波动 {chg:+.2f}% (未计价黄金窗)"
            else:
                item.priced_in_badge = f"5m {chg:+.2f}%"

            self._assign_tactic_and_sympathy(item, chg)

            if self.alpha_store is not None and cur_px > 0 and item.sentiment in ("BULLISH", "BEARISH") and item.score >= 65:
                reg_fn = getattr(self.alpha_store, "register_outcome_tracking_async", self.alpha_store.register_outcome_tracking)
                reg_fn(
                    event_id=item.id,
                    coin=coin,
                    sentiment=item.sentiment,
                    source=item.source,
                    tag=item.tag,
                    score=item.score,
                    event_ts_ms=item.timestamp_ms,
                    t0_price=cur_px,
                )

            self._persist_item(item)
            if self.on_event is not None:
                await self.on_event("news_updated", item.to_dict())
        except Exception as e:
            logger.debug("priced_in check failed for %s: %s", item.id, e)

    async def _calibrate_with_decision2(self, client: httpx.AsyncClient, item: NewsItem) -> tuple[bool, bool]:
        """可选一阶守门员：仅当显式设置 FLASHTAPE_CALIBRATION_MODEL 时调用统计校准接口。

        返回: (calibrated_ok, should_run_deep_generation)
        """
        calib_model = os.getenv("FLASHTAPE_CALIBRATION_MODEL", "").strip()
        if not calib_model or not self._is_gemini_endpoint():
            return False, True
        try:
            resp = await client.post(
                DECISIONS_API_URL,
                headers={"x-goog-api-key": self._llm_api_key, "Content-Type": "application/json"},
                json={
                    "model": calib_model,
                    "input": (
                        f"Source: {item.source} | FirstMover: {item.is_first_mover}\n"
                        f"Coins: {', '.join(item.coins) or 'MACRO'}\n"
                        f"Title: {item.title}\nBody: {item.body[:280]}"
                    ),
                    "questions": {
                        "is_first_hand_catalyst": {
                            "type": "noul",
                            "instructions": "Is this a genuine, actionable first-hand market-moving event or breaking news (rather than a daily recap, opinion piece, or routine minor post)?",
                        },
                        "is_debunk_or_false_alarm": {
                            "type": "noul",
                            "instructions": "Is this statement denying a rumor, debunking fake news, or clarifying that a hack/negative event did NOT occur?",
                        },
                        "direction_15m": {
                            "type": "choice",
                            "instructions": "What is the immediate 15-minute directional impact on the mentioned crypto asset(s)?",
                            "criteria": {
                                "BULLISH": "Positive catalyst driving immediate buying demand (e.g. major exchange listing, ETF/regulatory approval, rate cut, major buyback).",
                                "BEARISH": "Negative shock driving immediate selling (e.g. hack/exploit, delisting, regulatory lawsuit, hawkish surprise).",
                                "NEUTRAL": "Ambiguous, debunking statement, routine commentary, or negligible trading impact.",
                            },
                        },
                    },
                },
                timeout=12.0,
            )
            if resp.status_code != 200:
                return False, True
            self._decision2_calls += 1
            ans = resp.json().get("answers") or {}
            p_first = float((ans.get("is_first_hand_catalyst") or {}).get("noul") or 0.5)
            p_debunk = float((ans.get("is_debunk_or_false_alarm") or {}).get("noul") or 0.0)
            dir_obj = ans.get("direction_15m") or {}
            choice = str(dir_obj.get("choice") or "NEUTRAL").upper()
            probs = dir_obj.get("probabilities") or {}
            p_choice = float(probs.get(choice) or dir_obj.get("confidence") or 0.5)
            conf = float(dir_obj.get("confidence") or p_choice)

            if p_debunk >= 0.62:
                item.sentiment = "NEUTRAL"
                item.tag = "辟谣/澄清"
                item.score = min(item.score, 66)
                item.calibrated_prob = round(1.0 - p_debunk, 3)
                item.calibrated_conf = round(conf, 3)
                item.ai_summary = f"[校准辟谣 {p_debunk*100:.0f}%] 识别为辟谣/否认声明，严禁盲目追空。"
                item.ai_enhanced = True
                return True, False

            if choice in ("BULLISH", "BEARISH", "NEUTRAL"):
                item.sentiment = choice  # type: ignore[assignment]

            # 合成有效 15m 突破校准概率（兼顾方向确定性与一手催化纯度）
            if choice in ("BULLISH", "BEARISH"):
                eff_prob = max(0.05, min(0.99, 0.55 * p_choice + 0.45 * p_first))
                calib_score = int(round(42 + eff_prob * 55))
                if not item.is_first_mover:
                    calib_score = min(calib_score, 78)
                item.score = max(25, min(98, int(round(item.score * 0.35 + calib_score * 0.65))))
                item.calibrated_prob = round(eff_prob, 3)
            else:
                eff_prob = max(0.02, min(0.60, p_first * 0.5))
                item.score = min(item.score, int(round(38 + eff_prob * 40)))
                item.calibrated_prob = round(eff_prob, 3)
            item.calibrated_conf = round(conf, 3)

            # 只有高价值一手催化（或带附图需视觉读图）才放行进入二阶深度生成，省掉 ~80% 噪音 Token
            need_deep = bool(item.image_url) or (choice != "NEUTRAL" and (eff_prob >= 0.56 or item.score >= 72))
            if not need_deep:
                item.ai_enhanced = True
            return True, need_deep
        except Exception as e:
            logger.debug("Decision-2 calibration skipped for %s: %s", item.id, e)
            return False, True

    async def _fetch_image_data_uri(self, client: httpx.AsyncClient, image_url: str) -> str | None:
        if not image_url or not image_url.startswith(("https://", "http://")):
            return None
        # 跳过纯头像图标
        if "/profile_images/" in image_url or image_url.endswith(".svg"):
            return None
        try:
            resp = await client.get(image_url, headers=HEADERS, timeout=6.5, follow_redirects=True)
            if resp.status_code != 200:
                return None
            ctype = (resp.headers.get("content-type") or "image/jpeg").split(";")[0].strip().lower()
            if not ctype.startswith("image/") or len(resp.content) > 3_500_000 or len(resp.content) < 200:
                return None
            b64 = base64.b64encode(resp.content).decode("ascii")
            return f"data:{ctype};base64,{b64}"
        except Exception:
            return None

    async def _enhance_with_llm(self, item: NewsItem) -> None:
        """双阶 AI 引擎：一阶 gemini-decision-2 零输出 Token 概率校准 + 二阶 Gemini 4 视觉读图/深度剧本。"""
        if not (self._llm_base_url and self._llm_api_key and self._llm_model):
            return
        url = self._llm_base_url
        if not url.endswith("/chat/completions"):
            url = f"{url}/chat/completions"

        try:
            client = self._llm_http
            calib_ok, need_deep = await self._calibrate_with_decision2(client, item)

            if need_deep:
                prior_hint = self.alpha_store.get_prior_hint(item.source, item.tag) if self.alpha_store else ""
                keenable_ctx = ""
                if item.score >= 70 and item.is_first_mover:
                    keenable_ctx = await enrich_breaking_news(client, item.title, item.url, item.coins, item.source)
                img_data_uri: str | None = None
                if item.image_url and (len(item.title) < 160 or item.source_group == "twitter" or item.score >= 65):
                    img_data_uri = await self._fetch_image_data_uri(client, item.image_url)

                prompt_lines = [
                    "你是加密货币高频事件驱动交易员模型。请分析以下快讯" + ("及附带的一手图片（请OCR提取图中隐藏Ticker/上币时间/裁决或被盗金额）" if img_data_uri else "") + "，仅输出严格 JSON（无 Markdown 代码块）：",
                    '{"score": 0到100整数, "sentiment": "BULLISH"|"BEARISH"|"NEUTRAL", "tag": "2-6字标签", "coins": ["提取出的标准大写币种符号如BTC"], "summary": "不超过48字简体中文交易影响与预期差解读"}',
                    "规则：辟谣未发生黑客事件不得给高分BEARISH；二手旧闻复读适当降分。",
                    f"来源: {item.source} ({'首发' if item.is_first_mover else '二手跟进'}) | 已知币种: {', '.join(item.coins) or '待识别'}",
                    f"标题: {item.title}",
                    f"详情: {item.body[:280]}",
                ]
                if keenable_ctx:
                    prompt_lines.append(f"外部原文与交叉核验线索: {keenable_ctx}")
                if prior_hint:
                    prompt_lines.append(prior_hint)
                text_prompt = "\n".join(prompt_lines)

                user_content: Any
                if img_data_uri:
                    self._vision_calls += 1
                    user_content = [
                        {"type": "text", "text": text_prompt},
                        {"type": "image_url", "image_url": {"url": img_data_uri}},
                    ]
                else:
                    user_content = text_prompt

                payload: dict[str, Any] = {
                    "model": self._llm_model,
                    "messages": [{"role": "user", "content": user_content}],
                    "temperature": 0.1,
                }
                if self._llm_model.lower().startswith("gemini-4"):
                    payload["reasoning_effort"] = "low"
                else:
                    payload["max_tokens"] = 360

                resp = await client.post(
                    url,
                    headers={"Authorization": f"Bearer {self._llm_api_key}", "Content-Type": "application/json"},
                    json=payload,
                )
                resp.raise_for_status()
                content = str(resp.json()["choices"][0]["message"]["content"]).strip()
                parsed = _extract_llm_json(content)
                prev_coins = list(item.coins)
                if parsed:
                    if "score" in parsed:
                        llm_sc = max(1, min(100, int(float(parsed["score"]))))
                        item.score = int(round(item.score * 0.45 + llm_sc * 0.55)) if calib_ok else llm_sc
                    sent = str(parsed.get("sentiment") or "").upper()
                    if sent in ("BULLISH", "BEARISH", "NEUTRAL"):
                        item.sentiment = sent  # type: ignore[assignment]
                    tag = str(parsed.get("tag") or "").strip()
                    if tag:
                        item.tag = tag[:12]
                    raw_coins = parsed.get("coins")
                    if isinstance(raw_coins, list):
                        merged = extract_coins(" ".join(f"${str(c)}" for c in raw_coins), suggestions=[{"coin": c} for c in item.coins])
                        if merged:
                            item.coins = merged[:5]
                    summ = str(parsed.get("summary") or "").strip().replace("\n", " ")
                    if summ:
                        item.ai_summary = summ[:145]
                    item.ai_enhanced = True
                    if img_data_uri:
                        item.vision_extracted = True
                elif content:
                    item.ai_summary = content.replace("\n", " ")[:145]
                    item.ai_enhanced = True
                    if img_data_uri:
                        item.vision_extracted = True

                # 若 LLM 识别出辟谣/中性，立即撤回先前误注册的实证收益追踪记录，杜绝污染胜率榜
                if item.sentiment == "NEUTRAL" and self.alpha_store is not None:
                    del_fn = getattr(self.alpha_store, "remove_outcome_tracking_async", self.alpha_store.remove_outcome_tracking)
                    del_fn(item.id)
                elif item.coins and item.coins != prev_coins and self.price_context_fetcher is not None:
                    await self._check_priced_in(item)

            self._assign_tactic_and_sympathy(item, item.priced_in_pct)
            self._persist_item(item)

            if self.on_event is not None:
                await self.on_event("news_updated", item.to_dict())
            if self._tg_bot_token and self._tg_chat_id and item.score >= self._tg_min_score:
                await self._push_telegram(item)
        except Exception as e:
            logger.debug("LLM enhance failed for %s: %s", item.id, e)

    async def _push_telegram(self, item: NewsItem) -> None:
        if not (self._tg_bot_token and self._tg_chat_id):
            return
        dir_txt = "利多" if item.sentiment == "BULLISH" else ("利空" if item.sentiment == "BEARISH" else "中性")
        coins_txt = ", ".join(item.coins) if item.coins else "宏观/大盘"
        lines = [
            f"[{item.score}分 | {dir_txt}] {item.tag}",
            f"来源: {item.source} | 币种: {coins_txt}",
            item.title,
        ]
        if item.ai_summary:
            lines.append(f"解读: {item.ai_summary}")
        if item.priced_in_badge:
            lines.append(f"盘口: {item.priced_in_badge}")
        if item.url:
            lines.append(item.url)
        try:
            await self._http.post(
                f"https://api.telegram.org/bot{self._tg_bot_token}/sendMessage",
                json={"chat_id": self._tg_chat_id, "text": "\n".join(lines), "disable_web_page_preview": True},
                timeout=8.0,
            )
        except Exception as e:
            logger.debug("Telegram push failed: %s", e)

    def _parse_treenews(self, raw: dict[str, Any]) -> NewsItem | None:
        if not isinstance(raw, dict):
            return None
        if raw.get("repeatOf"):
            return None
        raw_id = str(raw.get("_id") or raw.get("id") or "")
        title = _strip_html(str(raw.get("title") or raw.get("en") or ""))
        info_obj = raw.get("info")
        body = _strip_html(str(raw.get("body") or (info_obj.get("body", "") if isinstance(info_obj, dict) else "")))
        if not title:
            return None
        if not raw_id:
            raw_id = _normalize_fingerprint(title)
        source = str(raw.get("source") or "TreeNews").strip()
        src_group: SourceGroup = "twitter" if source.lower() in ("twitter", "x") else "en_flash"
        url = str(raw.get("url") or raw.get("link") or "").strip()
        ts_ms = int(raw.get("time") or time.time() * 1000)
        image_url = str(raw.get("image") or "").strip()
        if not image_url and isinstance(info_obj, dict):
            media = info_obj.get("media") or info_obj.get("photos")
            if isinstance(media, list) and media:
                first_m = media[0]
                if isinstance(first_m, dict):
                    image_url = str(first_m.get("url") or first_m.get("media_url_https") or "").strip()
                elif isinstance(first_m, str):
                    image_url = first_m.strip()
        if "/profile_images/" in image_url:
            image_url = ""
        suggestions = raw.get("suggestions") if isinstance(raw.get("suggestions"), list) else None
        coins = extract_coins(f"{title} {body}", suggestions=suggestions)
        score, sentiment, tag, summary = score_news_item(
            title=title,
            body=body,
            source=source,
            importance=raw.get("importance"),
            kind=raw.get("kind"),
            coins=coins,
        )
        return NewsItem(
            id=f"tn_{raw_id}",
            source=source,
            source_group=src_group,
            title=title[:320],
            body=body[:500],
            url=url,
            timestamp_ms=ts_ms,
            coins=coins,
            score=score,
            sentiment=sentiment,
            tag=tag,
            ai_summary=summary,
            kind=str(raw.get("kind")) if raw.get("kind") else None,
            image_url=image_url,
        )

    def _parse_rss(
        self,
        xml_text: str,
        source_name: str,
        id_prefix: str,
        source_group: SourceGroup = "cn_flash",
    ) -> list[NewsItem]:
        items: list[NewsItem] = []
        root = ET.fromstring(xml_text)
        for node in root.findall("./channel/item")[:40]:
            title = _strip_html(node.findtext("title") or "")
            raw_desc = node.findtext("description") or ""
            img_m = IMG_SRC_RE.search(raw_desc)
            rss_img = img_m.group(1).strip() if img_m else ""
            if not rss_img:
                enc = node.find("enclosure")
                if enc is not None and str(enc.attrib.get("type") or "").startswith("image/"):
                    rss_img = str(enc.attrib.get("url") or "").strip()
            desc = _strip_html(raw_desc)
            link = (node.findtext("link") or "").strip()
            guid = (node.findtext("guid") or link or title).strip()
            pub_date = node.findtext("pubDate")
            if not title:
                continue
            item_hash = hashlib.sha1(guid.encode("utf-8")).hexdigest()[:16]
            coins = extract_coins(f"{title} {desc}")
            score, sentiment, tag, summary = score_news_item(
                title=title,
                body=desc,
                source=source_name,
                coins=coins,
            )
            items.append(
                NewsItem(
                    id=f"{id_prefix}_{item_hash}",
                    source=source_name,
                    source_group=source_group,
                    title=title[:320],
                    body=desc[:500],
                    url=link,
                    timestamp_ms=_parse_rss_time_ms(pub_date),
                    coins=coins,
                    score=score,
                    sentiment=sentiment,
                    tag=tag,
                    ai_summary=summary,
                    image_url=rss_img,
                )
            )
        return items

    async def fetch_treenews_rest(self, limit: int = 15, broadcast: bool = True) -> int:
        added = 0
        url = f"{TREENEWS_REST_URL}?limit={limit}"
        req_headers: dict[str, str] = {}
        if url in self._etag_cache:
            req_headers["If-None-Match"] = self._etag_cache[url]
        if url in self._lastmod_cache:
            req_headers["If-Modified-Since"] = self._lastmod_cache[url]
        try:
            resp = await self._http.get(url, headers=req_headers, timeout=8.0)
            if resp.status_code == 304:
                self.source_status["treenews_rest"]["ok"] = True
                self.source_status["treenews_rest"]["last_ms"] = int(time.time() * 1000)
                return 0
            resp.raise_for_status()
            if resp.headers.get("etag"):
                self._etag_cache[url] = resp.headers["etag"]
            if resp.headers.get("last-modified"):
                self._lastmod_cache[url] = resp.headers["last-modified"]
            rows = resp.json()
            if isinstance(rows, list):
                for raw in rows:
                    item = self._parse_treenews(raw)
                    if item and await self._ingest_item(item, broadcast=broadcast):
                        added += 1
            self.source_status["treenews_rest"] = {
                "ok": True,
                "last_ms": int(time.time() * 1000),
                "count": self.source_status["treenews_rest"]["count"] + added,
                "error": "",
            }
        except Exception as e:
            self.source_status["treenews_rest"]["ok"] = False
            self.source_status["treenews_rest"]["error"] = str(e)[:120]
        return added

    async def fetch_rss_source(
        self,
        name: str,
        url: str,
        key: str,
        prefix: str,
        broadcast: bool = True,
        source_group: SourceGroup = "cn_flash",
    ) -> int:
        added = 0
        req_headers: dict[str, str] = {}
        if url in self._etag_cache:
            req_headers["If-None-Match"] = self._etag_cache[url]
        if url in self._lastmod_cache:
            req_headers["If-Modified-Since"] = self._lastmod_cache[url]
        try:
            resp = await self._http.get(url, headers=req_headers, timeout=8.0)
            if resp.status_code == 304:
                self.source_status[key]["ok"] = True
                self.source_status[key]["last_ms"] = int(time.time() * 1000)
                return 0
            resp.raise_for_status()
            if resp.headers.get("etag"):
                self._etag_cache[url] = resp.headers["etag"]
            if resp.headers.get("last-modified"):
                self._lastmod_cache[url] = resp.headers["last-modified"]
            parsed = self._parse_rss(resp.text, name, prefix, source_group=source_group)
            for item in parsed:
                if await self._ingest_item(item, broadcast=broadcast):
                    added += 1
            self.source_status[key] = {
                "ok": True,
                "last_ms": int(time.time() * 1000),
                "count": self.source_status[key]["count"] + added,
                "error": "",
            }
        except Exception as e:
            self.source_status[key]["ok"] = False
            self.source_status[key]["error"] = str(e)[:120]
        return added

    async def _poll_binance_cms_once(self) -> int:
        """直嗅币安官方上币(48)与下架(161)公告；首次仅建立存量基线防止旧闻误报。"""
        added = 0
        catalogs = ((48, "新币上线", "BULLISH", 95), (161, "下架预警", "BEARISH", 94))
        try:
            resps = await asyncio.gather(
                *[
                    self._http.get(
                        BINANCE_CMS_URL,
                        params={"type": 1, "catalogId": cat_id, "pageNo": 1, "pageSize": 5},
                        timeout=6.0,
                    )
                    for cat_id, _, _, _ in catalogs
                ],
                return_exceptions=True,
            )
            for (cat_id, tag, sent, base_score), resp in zip(catalogs, resps):
                if isinstance(resp, Exception) or resp.status_code != 200:
                    continue
                data = resp.json().get("data") or {}
                for cat in (data.get("catalogs") or []):
                    for art in (cat.get("articles") or []):
                        aid = str(art.get("id") or art.get("code") or "").strip()
                        if not aid:
                            continue
                        if not self._binance_seeded:
                            self._seen_binance_articles.add(aid)
                            continue
                        if aid in self._seen_binance_articles:
                            continue
                        self._seen_binance_articles.add(aid)
                        title = _strip_html(str(art.get("title") or "")).strip()
                        if not title:
                            continue
                        code = str(art.get("code") or "").strip()
                        rel_ms = int(art.get("releaseDate") or time.time() * 1000)
                        coins = extract_coins(title)
                        item = NewsItem(
                            id=f"bncms_{aid}",
                            source="Binance公告",
                            source_group="en_flash",
                            title=f"[一手公告] {title}"[:320],
                            body=f"币安官方 {tag} 直嗅命中（领先二手快讯媒体）。",
                            url=f"https://www.binance.com/en/support/announcement/{code}" if code else "https://www.binance.com/en/support/announcement",
                            timestamp_ms=rel_ms,
                            coins=coins,
                            score=base_score,
                            sentiment=sent,  # type: ignore[arg-type]
                            tag=tag,
                            ai_summary=f"币安官方直发{tag}公告，优先检查 5m 抢跑幅度与 L2 滑点。",
                            recommended_tactic="PROTECTED_IOC",
                        )
                        if await self._ingest_item(item, broadcast=True):
                            added += 1
            if not self._binance_seeded:
                self._binance_seeded = True
            self.source_status["binance_cms"] = {
                "ok": True,
                "last_ms": int(time.time() * 1000),
                "count": self.source_status["binance_cms"]["count"] + added,
                "error": "",
            }
        except Exception as e:
            self.source_status["binance_cms"]["ok"] = False
            self.source_status["binance_cms"]["error"] = str(e)[:120]
        return added

    async def seed_initial(self) -> None:
        """启动时并行拉取初始加密+美股宏观/财报快讯池并建立币安公告基线（不重复触发实时弹窗 broadcast）。"""
        await asyncio.gather(
            self.fetch_treenews_rest(limit=60, broadcast=False),
            self.fetch_rss_source("Odaily", ODAILY_RSS_URL, "odaily", "od", broadcast=False),
            self.fetch_rss_source("PANews", PANEWS_RSS_URL, "panews", "pa", broadcast=False),
            self.fetch_rss_source("CNBC", CNBC_MARKETS_RSS_URL, "cnbc_markets", "cnbcm", broadcast=False, source_group="macro"),
            self.fetch_rss_source("CNBC财报", CNBC_EARNINGS_RSS_URL, "cnbc_earnings", "cnbce", broadcast=False, source_group="macro"),
            self.fetch_rss_source("MarketWatch", MARKETWATCH_RSS_URL, "marketwatch", "mw", broadcast=False, source_group="macro"),
            self.fetch_rss_source("FinancialJuice", FINJUICE_RSS_URL, "finjuice", "fj", broadcast=False, source_group="macro"),
            self._poll_binance_cms_once(),
            return_exceptions=True,
        )

    async def _treenews_ws_loop(self) -> None:
        if websockets is None:
            self.source_status["treenews_ws"]["error"] = "websockets 未安装"
            return
        while self._running:
            try:
                async with websockets.connect(TREENEWS_WS_URL, ping_interval=20, ping_timeout=15) as ws:
                    self.source_status["treenews_ws"]["connected"] = True
                    self.source_status["treenews_ws"]["error"] = ""
                    async for message in ws:
                        if not self._running:
                            break
                        try:
                            data = json.loads(message)
                        except json.JSONDecodeError:
                            continue
                        self.source_status["treenews_ws"]["last_ms"] = int(time.time() * 1000)
                        item = self._parse_treenews(data)
                        if item:
                            await self._ingest_item(item, broadcast=True)
            except asyncio.CancelledError:
                break
            except Exception as e:
                self.source_status["treenews_ws"]["connected"] = False
                self.source_status["treenews_ws"]["error"] = str(e)[:120]
                await asyncio.sleep(5)
        self.source_status["treenews_ws"]["connected"] = False

    async def _treenews_rest_loop(self) -> None:
        while self._running:
            await asyncio.sleep(6)
            if not self._running:
                break
            await self.fetch_treenews_rest(limit=15, broadcast=True)

    async def _rss_loop(self) -> None:
        while self._running:
            await asyncio.sleep(15)
            if not self._running:
                break
            await asyncio.gather(
                self.fetch_rss_source("Odaily", ODAILY_RSS_URL, "odaily", "od", broadcast=True),
                self.fetch_rss_source("PANews", PANEWS_RSS_URL, "panews", "pa", broadcast=True),
                return_exceptions=True,
            )

    async def _macro_rss_loop(self) -> None:
        """每 30 秒轮询美股宏观与财报快讯（带 ETag/Last-Modified 304 零开销缓存）。"""
        while self._running:
            await asyncio.sleep(30)
            if not self._running:
                break
            await asyncio.gather(
                self.fetch_rss_source("CNBC", CNBC_MARKETS_RSS_URL, "cnbc_markets", "cnbcm", broadcast=True, source_group="macro"),
                self.fetch_rss_source("CNBC财报", CNBC_EARNINGS_RSS_URL, "cnbc_earnings", "cnbce", broadcast=True, source_group="macro"),
                self.fetch_rss_source("MarketWatch", MARKETWATCH_RSS_URL, "marketwatch", "mw", broadcast=True, source_group="macro"),
                self.fetch_rss_source("FinancialJuice", FINJUICE_RSS_URL, "finjuice", "fj", broadcast=True, source_group="macro"),
                return_exceptions=True,
            )

    async def _binance_cms_loop(self) -> None:
        while self._running:
            await asyncio.sleep(10)
            if not self._running:
                break
            await self._poll_binance_cms_once()

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        # 非阻塞冷启动：SQLite 热数据已在 __init__ 加载，外网种子在后台并发拉取，服务 <50ms 瞬时就绪
        self._tasks = [
            asyncio.create_task(self.seed_initial(), name="news_seed_bg"),
            asyncio.create_task(self._treenews_ws_loop(), name="treenews_ws"),
            asyncio.create_task(self._treenews_rest_loop(), name="treenews_rest"),
            asyncio.create_task(self._rss_loop(), name="cn_rss_poll"),
            asyncio.create_task(self._macro_rss_loop(), name="macro_rss_poll"),
            asyncio.create_task(self._binance_cms_loop(), name="binance_cms_poll"),
        ]

    async def stop(self) -> None:
        self._running = False
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        for cli in (self._http, self._llm_http):
            try:
                await cli.aclose()
            except Exception:
                pass
