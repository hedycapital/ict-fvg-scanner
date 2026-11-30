"""Telegram 推送：HTML 消息、4000 字符分片、3 次重试。

时序契约（与 scanner 约定）：send_scan_report 失败必须抛异常，
调用方以此决定是否落盘（先推送后落盘，宁重勿漏）。
"""

from __future__ import annotations

import datetime as dt
import html
import time
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests

from .config import AppConfig
from .models import INTERVAL_MS, PUSHABLE_EVENT_TYPES, Direction, EventType, FvgEvent
from .scanner import SymbolOutcome

TELEGRAM_LIMIT = 4000      # 官方上限 4096，留余量
MAX_ATTEMPTS = 3
_RETRY_BACKOFF = (2.0, 4.0, 8.0)

# 事件类型 → (图标, 动作词)：
#   回补 = 价格实际触及缺口（形成仅后台记录不推送）
#   扫荡 = 流动性被猎取 + 信号蜡烛确认（keyshotvv 策略核心反转前兆）
_EVENT_TAG = {
    EventType.MITIGATION: ("🎯", "回补"),
    EventType.SWEEP: ("🔥", "扫荡"),
}
# (事件类型, 缺口方向) → 展示标签：语义按事件类型分派，消除"BULL=做多"歧义——
#   MITIGATION 的 direction = 缺口侧别：BULL 缺口在价格下方 → 回补 = 价格回踩下方多头需求区
#   SWEEP 的 direction = 预期交易方向：扫 EQL（BULL）看涨 / 扫 EQH（BEAR）看跌
_DIR_TAG = {
    (EventType.MITIGATION, Direction.BULL): "🟢多头区",
    (EventType.MITIGATION, Direction.BEAR): "🔴空头区",
    (EventType.SWEEP, Direction.BULL): "🟢做多",
    (EventType.SWEEP, Direction.BEAR): "🔴做空",
}


def hyperliquid_url(coin: str) -> str:
    """HIP-3 标的 → Hyperliquid 交易页："xyz:TSLA" → app.hyperliquid.xyz/trade/xyz:TSLA。

    HL 前端路由与 candleSnapshot 的 coin 标识一致（{dex}:{asset} 冒号分隔，已实测验证），
    无需转换，直接拼接。
    """
    return f"https://app.hyperliquid.xyz/trade/{quote(coin, safe=':')}"


def tv_chart_symbol(coin: str) -> str:
    """HIP-3 标的 → TradingView 交易所符号："xyz:TSLA" → "HIP3XYZ:TSLAUSDC.P"。

    TV 收录规则（已实测验证）：HIP3 + dex大写 为交易所名，合约后缀 USDC.P。
    仅 Trade[XYZ]（xyz dex）被 TV 收录；其他 dex 无对应图表。
    """
    dex, _, asset = coin.partition(":")
    return f"HIP3{dex.upper()}:{asset}USDC.P"


def tv_chart_url(coin: str) -> str:
    return f"https://www.tradingview.com/chart/?symbol={quote(tv_chart_symbol(coin), safe='')}"


def _fmt_ts(ms: int, tz: dt.tzinfo, now: dt.datetime, today: str = "") -> str:
    """事件时间 HH:MM（显式时区，不依赖运行环境系统时区）。

    跨日补账窗口的事件自动带日期前缀避免歧义；
    陈旧事件追加 ⏳ 延迟标注：确认时刻 = 开盘 + INTERVAL_MS（收盘确认），
    距 now 超 40 分钟（一个周期 + 10 分钟缓冲）即视为补推，一眼可辨新鲜度。
    """
    t = dt.datetime.fromtimestamp(ms / 1000, tz)
    s = t.strftime("%H:%M")
    if today and t.strftime("%m-%d") != today:
        s = t.strftime("%m-%d ") + s
    delay_min = (now - t).total_seconds() / 60 - INTERVAL_MS / 60_000
    if delay_min > 40:
        if delay_min < 60:
            s += f" ⏳+{int(delay_min)}m"
        else:
            s += f" ⏳+{int(delay_min // 60)}h"
    return s


def _fmt_price(v: float) -> str:
    return f"{v:g}"


def _fmt_range(bottom: float, top: float) -> str:
    """价格区间等宽高亮：池（bottom==top）显示单价位，缺口显示区间。"""
    if bottom == top:
        return _fmt_price(bottom)
    return f"{_fmt_price(bottom)}–{_fmt_price(top)}"


def _ref_price(ev: FvgEvent) -> float:
    """现价偏离度参考位 = 事件触发边：MITIGATION BULL 触及 bottom / BEAR 触及 top /
    SWEEP 池价（bottom==top）。统一式 BULL→bottom / BEAR→top；展示层职责，不改 Box 模型。"""
    b = ev.box
    return b.bottom if b.direction is Direction.BULL else b.top


def _trend_tag(trend: Direction | None, ev: FvgEvent) -> str:
    """顺大势标注：日线排列 vs SWEEP 预期交易方向（box.direction）。None=缠绕/数据不足。"""
    if trend is None:
        return " ➖缠绕"
    return " ✅顺日线" if trend is ev.box.direction else " ⚠️逆日线"


def build_blocks(outcomes: list[SymbolOutcome], tz: dt.tzinfo | None = None) -> list[str]:
    """构建消息块（每块 ≤ 4000 字符）：标的为最小分组单元，块内按事件追加。

    tz：推送显示时区；None → Asia/Shanghai。CI runner 系统时区恒为 UTC，
    显式时区消除与用户本地时间的恒定 8 小时偏差。

    版式契约：
      标题行（轮次时间 + 标的数 + 事件数，续块重复）
      ── 每标的：链接标题行（含事件数）+ 树状缩进事件行
      事件行要素：动作(回补/扫荡) · 方向语义标签(多头区/空头区=缺口侧别；
                  做多/做空=扫荡预期交易方向) · 价格（区间或池价单值）·
                  ⚡均线簇标注 · 顺大势标注(✅顺日线/⚠️逆日线/➖缠绕 =
                  日线MA20/60排列 vs 扫荡预期方向，仅SWEEP行) ·
                  📌现价(偏离度%) = 最新收盘 vs 事件触发边 ·
                  时间(⏳+Xm/Xh = 补推陈旧事件)
      无可推送事件 → 返回空列表（不发消息）
    """
    if tz is None:
        tz = ZoneInfo("Asia/Shanghai")
    # 推送白名单过滤：MITIGATION / SWEEP 触达推送（FORMATION/EVICTED/无信号扫荡为内部事件）
    groups = [
        (o, [e for e in o.events if e.event_type in PUSHABLE_EVENT_TYPES])
        for o in outcomes
    ]
    groups = [(o, evs) for o, evs in groups if evs]
    if not groups:
        return []  # 全轮无可推送事件：不发空消息
    n_events = sum(len(evs) for _, evs in groups)
    now = dt.datetime.now(tz)  # aware datetime，随 tz 显式转换
    tz_label = f"GMT{now.utcoffset().total_seconds() / 3600:+g}"
    header = (
        "📡 <b>ICT 流动性雷达</b>\n"
        f"{now.strftime('%Y-%m-%d %H:%M')} {tz_label} · {len(groups)} 标的 · {n_events} 事件"
    )
    today = now.strftime("%m-%d")

    blocks: list[str] = []
    current = header
    for outcome, pushable in groups:
        # 标的名 → HL 交易页（直达交易）；📊TV 后缀 → TradingView 图表（看图分析）
        display = html.escape(outcome.symbol.partition(":")[2] or outcome.symbol)
        hl = hyperliquid_url(outcome.symbol)
        tv = tv_chart_url(outcome.symbol)
        n = len(pushable)
        lines = [f'\n<b><a href="{hl}">{display}</a></b> <a href="{tv}">📊TV</a> · {n} 事件']
        for i, ev in enumerate(pushable):
            icon, action = _EVENT_TAG[ev.event_type]
            branch = "└" if i == n - 1 else "├"
            b = ev.box
            ma = " ⚡均线簇" if ev.ma_cluster else ""
            sweep_tag = _trend_tag(outcome.daily_trend, ev) if ev.event_type is EventType.SWEEP else ""
            # 现价偏离度：最新收盘 vs 事件触发边，收推即可判断还能否入场
            ref = _ref_price(ev)
            dev = (outcome.last_close - ref) / ref * 100
            lines.append(
                f"{branch} {icon} <b>{action}</b> {_DIR_TAG[(ev.event_type, b.direction)]} "
                f"<code>{_fmt_range(b.bottom, b.top)}</code>{ma}{sweep_tag}"
                f" · 📌现价 <code>{_fmt_price(outcome.last_close)}</code>（{dev:+.1f}%）"
                f" · {_fmt_ts(ev.candle_open_time, tz, now, today)}"
            )
        chunk = "\n".join(lines) + "\n"
        if len(current) + len(chunk) > TELEGRAM_LIMIT:
            blocks.append(current)
            current = header + chunk
        else:
            current += chunk
    blocks.append(current)  # groups 非空，current 必含事件内容
    return blocks


def _send_message(token: str, chat_id: str, text: str) -> None:
    """单条消息发送，3 次指数退避重试，全部失败抛异常。"""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    last_err: Exception | None = None
    for attempt in range(MAX_ATTEMPTS):
        try:
            resp = requests.post(url, json=payload, timeout=15)
            if resp.status_code == 200:
                return
            last_err = RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
        except requests.RequestException as exc:
            last_err = exc
        if attempt < MAX_ATTEMPTS - 1:
            time.sleep(_RETRY_BACKOFF[attempt])
    raise RuntimeError(f"Telegram 推送失败（已重试 {MAX_ATTEMPTS} 次）: {last_err}")


def send_scan_report(config: AppConfig, outcomes: list[SymbolOutcome]) -> None:
    """推送全部事件。任一分片失败即抛异常（scanner 依赖此决定是否落盘）。"""
    blocks = build_blocks(outcomes, ZoneInfo(config.timezone))
    for i, block in enumerate(blocks, 1):
        _send_message(config.telegram_bot_token, config.telegram_chat_id, block)
        print(f"[notify] 分片 {i}/{len(blocks)} 已发送")
