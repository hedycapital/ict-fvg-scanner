"""notifier 单测（T15~T20, T30, T40~T42, T46~T53）：推送白名单过滤 / 分片与 [i/N] 进度 /
高优区链接 / 版式要素与折叠 / 状态标签四态 / 100 分评分细则 / 分级与高优区收录 /
板块分组与共振统计 / 相对时间格式（⏳ 退役）。

v4 契约：所有 build_blocks 调用必须注入 now（BASE_TIME 系列为 2001 年陈旧事件，
不注入则全部被 12h 时效规则折叠 → 返回空列表）。
"""

from __future__ import annotations

import datetime as dt
import os
import sys
import unittest
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fixtures import BASE_TIME, STEP_MS, make_box, make_event, make_pool

from ict_scanner.models import Direction, EventType, FvgEvent, ZoneStatus, ref_price, zone_status
from ict_scanner.notifier import (
    TELEGRAM_LIMIT,
    _fmt_time_age,
    build_blocks,
    hyperliquid_url,
    tv_chart_symbol,
)
from ict_scanner.ranking import SectorContext, SweepRef, grade, score_event
from ict_scanner.scanner import SymbolOutcome

TZ = ZoneInfo("Asia/Shanghai")
# 默认注入时刻 = 事件后 30 分钟（age=STEP_MS → (30m前)，新鲜）
NOW = BASE_TIME + STEP_MS
AGE_12H_MS = 12 * 3_600_000  # 与 ranking.STALE_AGE_MS 同步


def _at(ms: int) -> dt.datetime:
    """ms 时间戳 → 与 TZ 同区的 aware datetime（build_blocks now 注入用）。"""
    return dt.datetime.fromtimestamp(ms / 1000, TZ)


def _report(outcomes, now_ms=NOW) -> str:
    """build_blocks 便捷包装：显式时区 + 注入 now → joined 文本。"""
    return "\n".join(build_blocks(outcomes, tz=TZ, now=_at(now_ms)))


def _outcome(symbol: str, n_events: int, event_type=EventType.MITIGATION,
             last_close: float = 100.0, daily_trend=None, now_ms=NOW,
             ma20_dev_pct=None) -> SymbolOutcome:
    """n_events 个新鲜事件（open_time = now_ms，box 逐个 +1 抬底）。"""
    events = [
        make_event(
            event_type,
            make_box(Direction.BULL, bottom=100 + i, top=110 + i, formed_at_index=i),
            age_ms=0,
            now_ms=now_ms,
        )
        for i in range(n_events)
    ]
    return SymbolOutcome(symbol, events, now_ms, events and [events[-1].box] or [],
                         [], last_close, daily_trend, ma20_dev_pct)


class TestNotifier(unittest.TestCase):
    def test_t15_formation_evicted_not_pushed(self):
        outcome = _outcome("xyz:BTC", 0)
        outcome.events = [
            FvgEvent(EventType.FORMATION, make_box(Direction.BULL, 100, 104), BASE_TIME),
            FvgEvent(EventType.EVICTED, make_box(Direction.BEAR, 90, 95), BASE_TIME),
        ]
        joined = _report([outcome])
        self.assertNotIn("100–104", joined, "FORMATION 仅后台记录，不得推送")
        self.assertNotIn("90–95", joined, "EVICTED 事件不得出现在推送内容中")

    def test_t20_layout_elements(self):
        """版式：轮次统计行、动作词、方向色标、触发价等宽、代表事件制折叠标注。"""
        outcome = _outcome("xyz:TSLA", 2, EventType.MITIGATION)
        joined = _report([outcome])
        self.assertIn(" · 2 事件", joined, "头部必须带轮次事件数统计（新鲜口径）")
        self.assertIn(" · 1 标的 · 2 事件", joined, "头部必须带轮次标的数统计")
        self.assertIn("过滤口径：近 12h · 偏离≤3% · 高优=顺日线排列共振≥60分",
                      joined, "头部必须带过滤口径声明")
        self.assertIn("<b>回补</b>", joined, "动作词必须加粗")
        self.assertIn("🟢 <b>回补</b>多头区", joined,
                      "MITIGATION BULL 必须显示 🟢 + 回补多头区（缺口侧别语义）")
        self.assertIn("<code>100–110</code>", joined,
                      "MITIGATION 触发区间必须等宽高亮（缺口区间语义）")
        self.assertIn("└ <b><a href=", joined, "唯一标的必须用 └ 缩进")
        self.assertIn("[折叠 1 条]", joined,
                      "2 事件取 1 代表 → 其余 1 条计入折叠标注（代表事件制）")
        self.assertNotIn("高优狙击区", joined,
                         "MITIGATION 无日线语义 → 永不进高优狙击区")

    def test_t16_chunking_over_limit(self):
        # 30 个标的 × 30 事件：每标的 1 代表行 + [折叠 29 条] ≈ 仍远超 4000 字符 → 分片
        outcomes = [_outcome(f"xyz:SYM{i}", 30) for i in range(30)]
        blocks = build_blocks(outcomes, tz=TZ, now=_at(NOW))
        self.assertGreater(len(blocks), 1, "超长内容必须分片")
        for b in blocks:
            self.assertLessEqual(len(b), TELEGRAM_LIMIT)

    # ------------------------------------------------------------------
    # T19 链接：标的名 → HL 交易页，📊TV 后缀 → TV 图表，均可点击。
    # v4 版式 TV 链接位于高优狙击区 ▸ 行 → fixture 用顺日线 SWEEP（A 级）进高优区
    # ------------------------------------------------------------------
    def test_t19_hyperliquid_and_tv_links(self):
        self.assertEqual(
            hyperliquid_url("xyz:TSLA"),
            "https://app.hyperliquid.xyz/trade/xyz:TSLA",
        )
        self.assertEqual(tv_chart_symbol("xyz:TSLA"), "HIP3XYZ:TSLAUSDC.P")
        self.assertEqual(tv_chart_symbol("xyz:GOLD"), "HIP3XYZ:GOLDUSDC.P")

        # 顺日线 SWEEP + ⚡ + 贴池（IN_ZONE）= 60 分 A 级 → 进高优狙击区（▸ 行含双链接）
        pool = make_pool(Direction.BULL, 100.0)
        ev = make_event(EventType.SWEEP, pool, ma_cluster=True)
        outcome = SymbolOutcome("xyz:TSLA", [ev], NOW, [], [pool], 100.05, Direction.BULL)
        joined = _report([outcome])
        self.assertIn(
            "https://app.hyperliquid.xyz/trade/xyz:TSLA",
            joined,
            "标的名必须链接到 HL 交易页",
        )
        self.assertIn(
            "https://www.tradingview.com/chart/?symbol=HIP3XYZ%3ATSLAUSDC.P",
            joined,
            "高优区 ▸ 行必须保留可点击的 TV 图表后缀链接",
        )
        self.assertIn(">TSLA</a>", joined, "链接显示名应为去除 dex 前缀的资产名")
        self.assertIn("📊TV</a>", joined, "TV 后缀链接必须带 📊TV 标识")

    # ------------------------------------------------------------------
    # T30 扫荡版式：色标+扫荡做空、池价单值显示、⚡均线簇、树状缩进
    # ------------------------------------------------------------------
    def test_t30_sweep_layout(self):
        pool = make_pool(Direction.BEAR, 176.56)
        sweep = make_event(EventType.SWEEP, pool, ma_cluster=True)
        # 空头排列（BEAR）vs 扫 EQH 看跌（BEAR）→ ✅空头排列；现价 175 顺向偏离 0.88% → 已远离
        outcome = SymbolOutcome("xyz:GOLD", [sweep], NOW, [], [pool],
                                last_close=175.0, daily_trend=Direction.BEAR)

        joined = _report([outcome])
        self.assertIn("🔴 <b>扫荡</b>做空", joined,
                      "扫 EQH 必须显示 🔴 + 扫荡做空（预期交易方向语义）")
        self.assertIn("<code>176.56</code>", joined, "池价必须单值显示")
        self.assertNotIn("176.56–176.56", joined, "池（bottom==top）不得显示区间格式")
        self.assertIn("⚡", joined, "ma_cluster=True 必须带均线簇标注")
        self.assertIn("✅空头排列", joined, "空头排列 + 扫 EQH 看跌 → 同向排列标注")
        self.assertIn("└ <b><a href=", joined, "唯一标的必须用 └ 缩进")
        self.assertIn("⚪ 已远离", joined, "顺向偏离 0.88% > 0.6% → 已远离状态标签")

        # 无均线簇标注时不出现 ⚡
        sweep2 = make_event(EventType.SWEEP, pool, ma_cluster=False)
        outcome2 = SymbolOutcome("xyz:GOLD", [sweep2], NOW, [], [pool],
                                 last_close=175.0, daily_trend=Direction.BEAR)
        joined2 = _report([outcome2])
        self.assertNotIn("⚡", joined2, "ma_cluster=False 不得出现均线簇标注")

    # ------------------------------------------------------------------
    # T40 相对时间格式：HH:MM (Xm前) / (Xh前) / 跨日 MM-DD 前缀；⏳ 退役；
    # 时效过滤生效性：真实 now 下远古 fixture → 全部折叠 → 不发消息
    # ------------------------------------------------------------------
    def test_t40_time_age_and_freshness_filter(self):
        # BASE_TIME = 1_000_000_000_000 ms = 2001-09-09 01:46:40 UTC → GMT+8 09:46
        # 1) 同日分钟级：(35m前)，显式时区转换与系统时区无关
        s = _fmt_time_age(BASE_TIME, TZ, _at(BASE_TIME + 35 * 60_000))
        self.assertEqual(s, "09:46 (35m前)")

        # 2) 小时级向下取整：(2h前)
        s2 = _fmt_time_age(BASE_TIME, TZ, _at(BASE_TIME + 2 * 3_600_000 + 30 * 60_000))
        self.assertEqual(s2, "09:46 (2h前)")

        # 3) 跨日事件带 MM-DD 日期前缀（前缀 = 事件自身日期 09-09，now 已是 09-10）
        next_day = _at(BASE_TIME + 24 * 3_600_000)
        s3 = _fmt_time_age(BASE_TIME, TZ, next_day, today=next_day.strftime("%m-%d"))
        self.assertRegex(s3, r"^09-09 09:46 \(24h前\)$", "跨日必须带 MM-DD 前缀 + 小时级陈旧度")

        # 4) 时效过滤生效性：不注入 now（真实时钟）→ 2001 年事件全部陈旧 → 无消息
        blocks = build_blocks([_outcome("xyz:TSLA", 1)])
        self.assertEqual(blocks, [], "远古事件距真实 now 必然超 12h → 全部过滤不发消息")

        # 5) ⏳ 标注退役：新鲜事件渲染中不得再出现 ⏳
        joined = _report([_outcome("xyz:TSLA", 1)])
        self.assertNotIn("⏳", joined, "⏳ 补推标注已退役（(X前) 已表达陈旧度）")

    # ------------------------------------------------------------------
    # T41 现价偏离度：板块行状态段以 (±X.X%) 形式呈现，正负号恒显，位于时间戳之前
    # ------------------------------------------------------------------
    def test_t41_last_close_deviation(self):
        # BULL 缺口区间 100–110，触发边 = bottom = 100（ref_price 语义）
        joined = _report([_outcome("xyz:TSLA", 1, last_close=101.0)])
        self.assertIn("(+1.0%)", joined, "现价 101 vs ref=100 必须显示 +1.0%，正号恒显")
        self.assertIn("<code>101</code>", joined, "现价必须与价格等宽格式一致（<code> 套裹）")
        line = next(l for l in joined.split("\n") if "(+1.0%)" in l)
        self.assertLess(line.find("(+1.0%)"), line.rfind(" · "),
                        "偏离度必须位于时间戳之前（事件行最后一个 · 分隔段为时间戳）")

        joined2 = _report([_outcome("xyz:TSLA", 1, last_close=99.0)])
        self.assertIn("(-1.0%)", joined2, "现价 99 vs ref=100 必须显示 -1.0%，负号恒显")

    # ------------------------------------------------------------------
    # T42 触发边语义：models.ref_price 四组合直测——MITIGATION BULL→bottom /
    # BEAR→top；SWEEP→池价（bottom==top，方向无关）
    # ------------------------------------------------------------------
    def test_t42_ref_price_trigger_edge(self):
        bull_gap = make_box(Direction.BULL, bottom=100, top=110)
        bear_gap = make_box(Direction.BEAR, bottom=100, top=110)
        pool_bull = make_pool(Direction.BULL, 176.56)
        pool_bear = make_pool(Direction.BEAR, 176.56)

        self.assertEqual(
            ref_price(FvgEvent(EventType.MITIGATION, bull_gap, BASE_TIME)), 100.0,
            "MITIGATION BULL 触发边 = bottom（价格回踩下方缺口）",
        )
        self.assertEqual(
            ref_price(FvgEvent(EventType.MITIGATION, bear_gap, BASE_TIME)), 110.0,
            "MITIGATION BEAR 触发边 = top（价格回抽上方缺口）",
        )
        self.assertEqual(
            ref_price(FvgEvent(EventType.SWEEP, pool_bull, BASE_TIME)), 176.56,
            "SWEEP BULL 参考位 = 池价",
        )
        self.assertEqual(
            ref_price(FvgEvent(EventType.SWEEP, pool_bear, BASE_TIME)), 176.56,
            "SWEEP BEAR 参考位 = 池价",
        )

    # ------------------------------------------------------------------
    # T46 日线排列标注四态：日线排列 vs SWEEP 预期交易方向（box.direction）
    #   多头+BULL → ✅多头排列 / 多头+BEAR → ⚠️逆 / None → ➖缠绕 / 空头+BEAR → ✅空头排列
    # ------------------------------------------------------------------
    def test_t46_trend_tag_four_states(self):
        pool_bull = make_pool(Direction.BULL, 100.0)
        pool_bear = make_pool(Direction.BEAR, 100.0)

        def sweep_outcome(trend, pool) -> SymbolOutcome:
            ev = make_event(EventType.SWEEP, pool, now_ms=NOW)
            return SymbolOutcome("xyz:GOLD", [ev], NOW, [], [pool], 99.0, trend)

        j = _report([sweep_outcome(Direction.BULL, pool_bull)])
        self.assertIn("✅多头排列", j, "多头排列 + 扫 EQL 看涨 → 同向排列")
        j = _report([sweep_outcome(Direction.BULL, pool_bear)])
        self.assertIn("⚠️逆日线排列", j, "多头排列 + 扫 EQH 看跌 → 逆排列（不折叠，评分沉底）")
        j = _report([sweep_outcome(None, pool_bull)])
        self.assertIn("➖缠绕", j, "缠绕/数据不足 → 诚实标注缠绕")
        j = _report([sweep_outcome(Direction.BEAR, pool_bear)])
        self.assertIn("✅空头排列", j, "空头排列 + 扫 EQH 看跌 → 同向排列")

    # ------------------------------------------------------------------
    # T47 MITIGATION 行不带顺大势标注：理念只约束扫荡交易方向，
    # MITIGATION 方向标签是缺口侧别语义，无交易方向含义
    # ------------------------------------------------------------------
    def test_t47_mitigation_no_trend_tag(self):
        outcome = _outcome("xyz:TSLA", 1, EventType.MITIGATION,
                           daily_trend=Direction.BULL)  # 排列已知也不标注
        joined = _report([outcome])
        # 头部口径行含"顺日线排列"字样 → 断言用带 emoji 的完整事件标注
        self.assertNotIn("✅多头排列", joined, "MITIGATION 行不得出现排列标注")
        self.assertNotIn("✅空头排列", joined, "MITIGATION 行不得出现排列标注")
        self.assertNotIn("⚠️逆日线排列", joined, "MITIGATION 行不得出现逆排列标注")
        self.assertNotIn("➖缠绕", joined, "MITIGATION 行不得出现缠绕标注")
        self.assertIn("🟢 <b>回补</b>多头区", joined, "MITIGATION 保持缺口侧别语义标签")

    # ------------------------------------------------------------------
    # T48 zone_status 四态直测：MITIGATION 区间内/逼近/穿破/远离 +
    # SWEEP 贴池/反向失败穿破/顺向远离（models 纯函数，无渲染）
    # ------------------------------------------------------------------
    def test_t48_zone_status_four_states(self):
        bull_gap = make_box(Direction.BULL, bottom=100, top=110)
        bear_gap = make_box(Direction.BEAR, bottom=100, top=110)
        pool_bear = make_pool(Direction.BEAR, 100.0)
        pool_bull = make_pool(Direction.BULL, 100.0)
        mit, sweep = EventType.MITIGATION, EventType.SWEEP

        # MITIGATION BULL（区间 100~110，预期踩 lo=100）
        self.assertIs(zone_status(FvgEvent(mit, bull_gap, BASE_TIME), 105.0), ZoneStatus.IN_ZONE)
        self.assertIs(zone_status(FvgEvent(mit, bull_gap, BASE_TIME), 99.8), ZoneStatus.NEAR,
                      "区间下方距边界 0.2% ≤ 0.6% → 逼近")
        self.assertIs(zone_status(FvgEvent(mit, bull_gap, BASE_TIME), 110.5), ZoneStatus.NEAR,
                      "区间上方距边界 0.45% ≤ 0.6% → 逼近（距最近边界口径）")
        self.assertIs(zone_status(FvgEvent(mit, bull_gap, BASE_TIME), 99.0), ZoneStatus.BREAK,
                      "完整穿破 lo 且超 0.3%（99 < 99.7）→ 失效")
        self.assertIs(zone_status(FvgEvent(mit, bull_gap, BASE_TIME), 112.0), ZoneStatus.AWAY,
                      "距边界 1.8% > 0.6% → 已远离")

        # MITIGATION BEAR（区间 100~110，预期抽 hi=110）
        self.assertIs(zone_status(FvgEvent(mit, bear_gap, BASE_TIME), 105.0), ZoneStatus.IN_ZONE)
        self.assertIs(zone_status(FvgEvent(mit, bear_gap, BASE_TIME), 110.2), ZoneStatus.NEAR,
                      "越过 hi 未超 0.3%（110.2 < 110.33）→ 逼近")
        self.assertIs(zone_status(FvgEvent(mit, bear_gap, BASE_TIME), 110.5), ZoneStatus.BREAK,
                      "完整穿破 hi 且超 0.3% → 失效")
        self.assertIs(zone_status(FvgEvent(mit, bear_gap, BASE_TIME), 89.5), ZoneStatus.AWAY)

        # SWEEP BEAR（池 @100，预期方向 = 看跌；反向 = 价格在池上方）
        self.assertIs(zone_status(FvgEvent(sweep, pool_bear, BASE_TIME), 100.1), ZoneStatus.IN_ZONE,
                      "|偏离| 0.1% ≤ 0.15% → 贴池狙击窗")
        self.assertIs(zone_status(FvgEvent(sweep, pool_bear, BASE_TIME), 100.2), ZoneStatus.NEAR,
                      "反向侧 0.2% ≤ 0.3% → 逼近")
        self.assertIs(zone_status(FvgEvent(sweep, pool_bear, BASE_TIME), 100.4), ZoneStatus.BREAK,
                      "反向侧 > 0.3% → 扫荡失败")
        self.assertIs(zone_status(FvgEvent(sweep, pool_bear, BASE_TIME), 99.5), ZoneStatus.NEAR,
                      "顺向侧 0.5% ≤ 0.6% → 逼近")
        self.assertIs(zone_status(FvgEvent(sweep, pool_bear, BASE_TIME), 99.0), ZoneStatus.AWAY,
                      "顺向侧 > 0.6% → 错过最佳盈亏比")

        # SWEEP BULL 镜像（反向 = 价格在池下方）
        self.assertIs(zone_status(FvgEvent(sweep, pool_bull, BASE_TIME), 99.6), ZoneStatus.BREAK,
                      "BULL 反向侧 0.4% > 0.3% → 扫荡失败")
        self.assertIs(zone_status(FvgEvent(sweep, pool_bull, BASE_TIME), 100.5), ZoneStatus.NEAR,
                      "BULL 顺向侧 0.5% → 逼近")

    # ------------------------------------------------------------------
    # T49 评分细则：基础 40（顺20+⚡10+SWEEP10）/ 共振 20+10+10 / 位置 12+8 /
    # 半分极差 +5 / 共振共享（MITIGATION / 逆日线）/ 扣分路径（AWAY、BREAK、dev>5%）
    # ------------------------------------------------------------------
    def test_t49_score_breakdown(self):
        t0 = NOW
        pool_bear = make_pool(Direction.BEAR, 100.0)
        ev_ma = make_event(EventType.SWEEP, pool_bear, now_ms=t0, ma_cluster=True)
        out_bear = SymbolOutcome("xyz:DRAM", [ev_ma], t0, [], [pool_bear], 100.1, Direction.BEAR)

        # 基础 40 + 位置 20（贴池 IN_ZONE +12、dev 0.1%≤1% +8），ctx 空 → 共振 0 → 60
        self.assertEqual(
            score_event(ev_ma, out_bear, SectorContext((), 1)), 60,
            "顺20+⚡10+SWEEP10+贴池12+贴价8 = 60",
        )

        # 满分 100：板块内另一顺向 SWEEP 标的（≥2 标的 +20、同时刻极差 +10、广度 100% +10）
        ctx_full = SectorContext((
            SweepRef("xyz:DRAM", Direction.BEAR, t0),
            SweepRef("xyz:SMSN", Direction.BEAR, t0),
        ), 2)
        self.assertEqual(score_event(ev_ma, out_bear, ctx_full), 100, "满分框架 1:1")

        # 极差 31~60min → 半分 +5 → 95；仅自己一个顺向 → 极差 0 分、无 +20、广度 50% +10 → 70
        ctx_part = SectorContext((
            SweepRef("xyz:DRAM", Direction.BEAR, t0),
            SweepRef("xyz:SMSN", Direction.BEAR, t0 + 45 * 60_000),
        ), 2)
        self.assertEqual(score_event(ev_ma, out_bear, ctx_part), 95, "极差 45min → +5")
        ctx_single = SectorContext((SweepRef("xyz:DRAM", Direction.BEAR, t0),), 2)
        self.assertEqual(score_event(ev_ma, out_bear, ctx_single), 70,
                         "仅 1 个顺向标的：无 +20、无极差分、广度 1/2=50% → +10")

        # MITIGATION 无日线语义：基础 0，仅位置（IN_ZONE 12；dev 5% 不含边界无加分）
        gap = make_box(Direction.BULL, bottom=100, top=110)
        mit = make_event(EventType.MITIGATION, gap, now_ms=t0)
        out_mit = SymbolOutcome("xyz:DRAM", [mit], t0, [], [], 105.0, Direction.BULL)
        self.assertEqual(
            score_event(mit, out_mit, SectorContext((), 1)), 12,
            "MITIGATION 无顺日线/⚡/SWEEP 分 → 仅 IN_ZONE +12",
        )

        # 逆日线 SWEEP：基础缺 +20（10+10），板块共振环境共享（20+10+10），位置 20 → 80
        ctx_r2 = SectorContext((
            SweepRef("xyz:DRAM", Direction.BEAR, t0),
            SweepRef("xyz:SMSN", Direction.BEAR, t0),
        ), 2)
        self.assertEqual(score_event(ev_ma, out_bear, ctx_r2), 100)  # 顺日线对照组
        pool_bull = make_pool(Direction.BULL, 100.0)
        ev_rev = make_event(EventType.SWEEP, pool_bull, now_ms=t0, ma_cluster=True)
        out_rev = SymbolOutcome("xyz:DRAM", [ev_rev], t0, [], [pool_bull], 100.1, Direction.BEAR)
        self.assertEqual(
            score_event(ev_rev, out_rev, ctx_r2), 80,
            "逆日线 SWEEP：基础20+共振40+位置20 = 80（自然沉底于 S 门槛之下）",
        )

        # 扣分路径：AWAY −10（顺向 1%>0.6%，dev≤1% +8）→ 38
        ev_away = make_event(EventType.SWEEP, pool_bear, now_ms=t0, ma_cluster=True)
        out_away = SymbolOutcome("xyz:DRAM", [ev_away], t0, [], [pool_bear], 99.0, Direction.BEAR)
        self.assertEqual(score_event(ev_away, out_away, SectorContext((), 1)), 38)
        # BREAK −10（反向 0.5% > 0.3% 扫荡失败）→ 38
        out_break = SymbolOutcome("xyz:DRAM", [ev_away], t0, [], [pool_bear], 100.5, Direction.BEAR)
        self.assertEqual(score_event(ev_away, out_break, SectorContext((), 1)), 38)
        # 极端行情：顺向 |dev| 6% > 5% → AWAY −10 再额外 −10 → 20
        out_extreme = SymbolOutcome("xyz:DRAM", [ev_away], t0, [], [pool_bear], 94.0, Direction.BEAR)
        self.assertEqual(score_event(ev_away, out_extreme, SectorContext((), 1)), 20)

    # ------------------------------------------------------------------
    # T50 分级阈值 + 高优狙击区收录：≥80 S / ≥60 A / 其余 B；
    # B 级顺日线与逆日线 S 分均不得进高优区（分数 + 顺日线双重门槛）
    # ------------------------------------------------------------------
    def test_t50_grade_and_hero_zone(self):
        self.assertEqual(grade(80), "S")
        self.assertEqual(grade(79), "A")
        self.assertEqual(grade(60), "A")
        self.assertEqual(grade(59), "B")

        # 正例：2 个 semis 顺日线 SWEEP（⚡+贴池+同时刻共振）= 各 100 分 S 级 → 进高优区
        def sweep_sym(symbol: str) -> SymbolOutcome:
            pool = make_pool(Direction.BEAR, 100.0)
            ev = make_event(EventType.SWEEP, pool, now_ms=NOW, ma_cluster=True)
            return SymbolOutcome(symbol, [ev], NOW, [], [pool], 100.1, Direction.BEAR)

        joined = _report([sweep_sym("xyz:DRAM"), sweep_sym("xyz:SMSN")])
        self.assertIn("🔥 <b>【高优狙击区】</b>（S/A 级 · 顺日线排列）", joined, "S 级顺日线排列必须进高优区")
        self.assertIn("▸ <b><a href=", joined, "高优区必须用 ▸ 概览行版式")

        # B 级顺日线（孤立 SWEEP 38 分）→ 不进高优区
        pool = make_pool(Direction.BEAR, 176.56)
        ev_b = make_event(EventType.SWEEP, pool, now_ms=NOW, ma_cluster=True)
        out_b = SymbolOutcome("xyz:GOLD", [ev_b], NOW, [], [pool], 175.0, Direction.BEAR)
        self.assertNotIn("高优狙击区", _report([out_b]), "B 级分数门槛拦截")

        # 逆日线 S 分不进高优区：逆日线标的 80 分（共振共享）但无 ✅顺日线；
        # 板块内 2 个顺向标的错峰 2h 互拉共振 → 各 58 分 B 级也不进 → 整段省略
        pool_a = make_pool(Direction.BULL, 100.0)   # 逆日线标的：扫 EQL 看涨 vs 空头排列
        ev_a = make_event(EventType.SWEEP, pool_a, now_ms=NOW, ma_cluster=True)
        out_a = SymbolOutcome("xyz:DRAM", [ev_a], NOW, [], [pool_a], 100.1, Direction.BEAR)

        def bear_sym(symbol: str, at_ms: int) -> SymbolOutcome:
            p = make_pool(Direction.BEAR, 100.0)
            e = make_event(EventType.SWEEP, p, now_ms=at_ms)  # 无 ⚡、远离（顺向 1%）→ 58 分
            return SymbolOutcome(symbol, [e], NOW, [], [p], 99.0, Direction.BEAR)

        out_b1 = bear_sym("xyz:SMSN", NOW)
        out_b2 = bear_sym("xyz:KIOXIA", NOW - 2 * 3_600_000)
        joined3 = _report([out_a, out_b1, out_b2])
        self.assertNotIn("高优狙击区", joined3,
                         "逆日线 S 分 + B 级顺日线 → 双重门槛全部拦截，高优区整段省略")
        self.assertIn("⚠️逆日线排列", joined3, "逆日线不折叠不隐藏：板块行保留 ⚠️逆日线排列标注")

    # ------------------------------------------------------------------
    # T54 价格叛逃警示：信号方向与价格相对日线 MA20 位置矛盾 → 追加警示
    #（EWY 实案回归：空头排列 MA20<MA60 但价格已站上 MA20 +7.17% → 排列滞后）
    # ------------------------------------------------------------------
    def test_t54_trend_tag_price_defection_warning(self):
        pool_bear = make_pool(Direction.BEAR, 100.0)
        ev_bear = make_event(EventType.SWEEP, pool_bear, now_ms=NOW)

        # 空头排列 + 扫 EQH 看跌 + 价格站上 MA20（+7.17%）→ 同向排列 + 叛逃警示
        out = SymbolOutcome("xyz:EWY", [ev_bear], NOW, [], [pool_bear], 99.0,
                            Direction.BEAR, ma20_dev_pct=7.17)
        j = _report([out])
        self.assertIn("✅空头排列 ⚠️价格在MA20上方", j,
                      "空头排列做空 + 价格站上日线 MA20 → 排列滞后警示")

        # 镜像：多头排列 + 扫 EQL 看涨 + 价格跌破 MA20 → 叛逃警示
        pool_bull = make_pool(Direction.BULL, 100.0)
        ev_bull = make_event(EventType.SWEEP, pool_bull, now_ms=NOW)
        out2 = SymbolOutcome("xyz:FOO", [ev_bull], NOW, [], [pool_bull], 101.0,
                             Direction.BULL, ma20_dev_pct=-3.0)
        j2 = _report([out2])
        self.assertIn("✅多头排列 ⚠️价格在MA20下方", j2,
                      "多头排列做多 + 价格跌破日线 MA20 → 排列滞后警示")

        # 价格位置与信号方向一致 → 无警示
        out3 = SymbolOutcome("xyz:BAR", [ev_bear], NOW, [], [pool_bear], 99.0,
                             Direction.BEAR, ma20_dev_pct=-2.0)
        self.assertNotIn("价格在MA20", _report([out3]), "价格在 MA20 下方做空 → 位置一致无警示")

        # ma20_dev_pct=None（未拉日线/数据不足）→ 无警示（诚实降级）
        out4 = SymbolOutcome("xyz:BAZ", [ev_bear], NOW, [], [pool_bear], 99.0, Direction.BEAR)
        self.assertNotIn("价格在MA20", _report([out4]), "无 MA20 偏离数据 → 不臆测警示")

    # ------------------------------------------------------------------
    # T55 高优狙击区入场时机门槛：AWAY/BREAK 无狙击价值 → 不得进高优区
    #（KORU 实案回归：A 级顺日线排列但顺向偏离 1% 已远离 → 拦截）
    # ------------------------------------------------------------------
    def test_t55_hero_zone_requires_entry_timing(self):
        # 2 个 semis 顺日线排列 SWEEP，现价顺向偏离 1% → AWAY：
        # 顺20+⚡10+SWEEP10+共振40（≥2+极差+广度）+贴价8+AWAY(-10) = 78 分 A 级
        # → 分数/排列门槛均过，仅入场时机拦截（改动前会进高优区）
        def sweep_away(symbol: str) -> SymbolOutcome:
            pool = make_pool(Direction.BEAR, 100.0)
            ev = make_event(EventType.SWEEP, pool, now_ms=NOW, ma_cluster=True)
            return SymbolOutcome(symbol, [ev], NOW, [], [pool], 99.0, Direction.BEAR)

        joined = _report([sweep_away("xyz:DRAM"), sweep_away("xyz:SMSN")])
        self.assertNotIn("高优狙击区", joined, "AWAY（错过最佳盈亏比）→ 不得进高优狙击区")
        self.assertIn("⚪ 已远离", joined, "板块行仍正常展示，状态标签保留")

    # ------------------------------------------------------------------
    # T56 板块字典完整性与归属：SECTOR_MAP value 均在展示序内；
    # 关键标的归属抽查（2025-12 官方 metaAndAssetCtxs 全宇宙校验后重组）；
    # 未入典标的 → other 兜底（动态上新诚实降级）
    # ------------------------------------------------------------------
    def test_t56_sector_map_integrity_and_coverage(self):
        from ict_scanner.ranking import SECTOR_MAP, SECTOR_ORDER, sector_of

        order_keys = {k for k, _, _ in SECTOR_ORDER}
        self.assertTrue(set(SECTOR_MAP.values()) <= order_keys,
                        "所有映射 value 必须是 SECTOR_ORDER 已定义板块（渲染序完整性）")

        # 关键归属抽查：产业相关性优先，地域映射独立成板块
        cases = {
            "xyz:SKHX": "semis",      # SK 海力士：韩股按产业属性归半导体
            "xyz:SOXL": "semis",      # 半导体主题 ETF 与产业共振
            "xyz:MSTR": "crypto",     # BTC 财库 → 加密板块（自 frontier 迁出）
            "xyz:HOOD": "crypto",     # 金融科技 → 加密
            "xyz:EWY": "frontier",    # 区域 ETF → 前沿与新经济
            "xyz:TQQQ": "idx",        # 杠杆指数 ETF → 股指
            "xyz:EUR": "macro",       # 外汇与商品合并宏观板块（美元-商品联动）
            "xyz:CAMBRICON": "asia",  # 寒武纪 → 亚太映射（地域资金联动优先）
            "xyz:LLY": "health",      # 药企 → 医药健康
        }
        for sym, want in cases.items():
            self.assertEqual(sector_of(sym), want, f"{sym} 板块归属")

        # 动态上新未入典 → other 兜底（防误归板块污染共振评分）
        self.assertEqual(sector_of("xyz:NEWCOIN"), "other")

    # ------------------------------------------------------------------
    # T51 折叠：同标的非代表事件计数、标的内陈旧事件计入折叠、
    # 全陈旧标的整行折叠（板块有新鲜事件时殿后展示）
    # ------------------------------------------------------------------
    def test_t51_fold_lines(self):
        # 场景1：标的内 1 新鲜 + 2 陈旧（age > 12h）→ 代表行 [折叠 2 条]
        fresh = make_event(EventType.SWEEP, make_pool(Direction.BEAR, 100.0), now_ms=NOW)
        stale1 = make_event(EventType.MITIGATION, make_box(Direction.BULL, 100, 110),
                            age_ms=AGE_12H_MS + STEP_MS, now_ms=NOW)
        stale2 = make_event(EventType.MITIGATION, make_box(Direction.BULL, 100, 112),
                            age_ms=AGE_12H_MS + 2 * STEP_MS, now_ms=NOW)
        out = SymbolOutcome("xyz:DRAM", [fresh, stale1, stale2], NOW, [], [], 100.1, None)
        joined = _report([out])
        self.assertIn("[折叠 2 条]", joined, "3 条 pushable 展示 1 代表 → 折叠 2 条（含陈旧）")
        self.assertNotIn("100–112", joined, "陈旧事件不得详细渲染")

        # 场景2：全陈旧标的 → 整行折叠，跟随有新鲜事件的板块殿后展示
        fresh_semis = make_event(EventType.SWEEP, make_pool(Direction.BEAR, 100.0), now_ms=NOW)
        out_fresh = SymbolOutcome("xyz:DRAM", [fresh_semis], NOW, [], [], 100.1, None)
        stale_a = make_event(EventType.MITIGATION, make_box(Direction.BULL, 100, 110),
                             age_ms=AGE_12H_MS + STEP_MS, now_ms=NOW)
        stale_b = make_event(EventType.MITIGATION, make_box(Direction.BULL, 100, 112),
                             age_ms=AGE_12H_MS + 2 * STEP_MS, now_ms=NOW)
        out_stale = SymbolOutcome("xyz:SMSN", [stale_a, stale_b], NOW, [], [], 100.0, None)
        joined2 = _report([out_fresh, out_stale])
        self.assertIn("└ <b><a href=", joined2, "板块末行必须用 └ 缩进")
        self.assertIn("SMSN</a></b>：[折叠 2 条]", joined2,
                      "全陈旧标的整行折叠（名称：[折叠 N 条] 格式）")
        self.assertNotIn("SMSN (<code>", joined2, "全陈旧标的不得有详细事件行")
        # 头部统计 = 新鲜口径：陈旧标的与事件不计入
        self.assertIn(" · 1 标的 · 1 事件", joined2, "头部统计只计新鲜标的/事件")

    # ------------------------------------------------------------------
    # T52 板块分组 + 共振统计：SECTOR_ORDER 序、标题方向共振统计
    # （3/4 偏空 → 共振度高）、未映射标的归 other 板块
    # ------------------------------------------------------------------
    def test_t52_sector_grouping_and_sentiment(self):
        def sweep_sym(symbol: str, direction: Direction) -> SymbolOutcome:
            pool = make_pool(direction, 100.0)
            ev = make_event(EventType.SWEEP, pool, now_ms=NOW)
            return SymbolOutcome(symbol, [ev], NOW, [], [pool], 100.05, None)

        # 4 个 semis 代表事件：3 BEAR + 1 BULL → 3/4 偏空（75%）→ 共振度高
        outcomes = [
            sweep_sym("xyz:DRAM", Direction.BEAR),
            sweep_sym("xyz:SMSN", Direction.BEAR),
            sweep_sym("xyz:KIOXIA", Direction.BEAR),
            sweep_sym("xyz:SNXX", Direction.BULL),
            sweep_sym("xyz:FOO", Direction.BULL),  # 未映射 → other
        ]
        joined = _report(outcomes)
        self.assertIn("💾 <b>半导体与存储</b>（3/4 偏空 · 共振度高）",
                      joined, "板块标题必须带代表事件方向分布统计")
        self.assertIn("🔎 <b>其他</b>", joined, "未映射标的必须归入 other 兜底板块")
        # 展示序：semis(idx 之前无其他板块有事件) → … → other 殿后
        self.assertLess(joined.find("半导体与存储"), joined.find("🔎 <b>其他</b>"),
                        "other 兜底板块必须排在最后")

        # 2/4 同向（50%）→ 共振中；<2 条代表 → 无统计括号
        outcomes2 = [
            sweep_sym("xyz:DRAM", Direction.BEAR),
            sweep_sym("xyz:SMSN", Direction.BEAR),
            sweep_sym("xyz:KIOXIA", Direction.BULL),
            sweep_sym("xyz:SNXX", Direction.BULL),
        ]
        joined2 = _report(outcomes2)
        self.assertIn("（2/4 偏多 · 共振中）", joined2,
                      "同向占比 50% → 共振中（2/2 平局按偏多口径）")
        joined3 = _report([sweep_sym("xyz:DRAM", Direction.BEAR)])
        title_line = next(l for l in joined3.split("\n") if "半导体与存储" in l)
        self.assertNotIn("（", title_line, "<2 条代表 → 板块标题不得带共振统计括号")

    # ------------------------------------------------------------------
    # T53 分片进度契约：块1 全头 [1/N]（含过滤口径行），续块（续）[i/N]
    # ------------------------------------------------------------------
    def test_t53_chunk_progress_headers(self):
        outcomes = [_outcome(f"xyz:SYM{i}", 30) for i in range(30)]
        blocks = build_blocks(outcomes, tz=TZ, now=_at(NOW))
        self.assertGreater(len(blocks), 1, "需要多块才能验证进度头")
        self.assertIn("📡 <b>ICT 流动性雷达</b> · ", blocks[0], "块1 全头标题")
        self.assertIn("过滤口径：近 12h", blocks[0], "块1 必须带过滤口径行")
        self.assertIn("[1/2]", blocks[0], "块1 必须带 [1/N] 进度标号")
        self.assertIn("📡 <b>ICT 流动性雷达</b>（续）[2/2]", blocks[1],
                      "续块短头必须带（续）与 [i/N] 进度标号")
        for b in blocks:
            self.assertLessEqual(len(b), TELEGRAM_LIMIT)


if __name__ == "__main__":
    unittest.main()
