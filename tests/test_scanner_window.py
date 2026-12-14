"""scanner 窗口机制单测（T11~T14, T43~T45, T46~T49）— 验证双周期 state 推进 /
悬空缺口 / 防轰炸 / 无新K线跳过 / 日线顺大势标注（惰性拉取 + 恰一次）/
周期独立游标 / 冷启动根数不足跳过。

不触网：MockMultiClient 鸭子类型注入 _process_symbol（按 interval 分队列）。
时间轴：默认 fixtures 为 30m 步长；双周期用 retime(seq, TF1H_MS / TF4H_MS) 回放。
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(__file__))

from fixtures import (
    MockMultiClient,
    TF1H_MS,
    TF4H_MS,
    append_candle,
    bull_fvg_sequence,
    candle_to_raw,
    daily_ma_sequence,
    eqh_sweep_sequence,
    make_candle,
    make_box,
    retime,
)

from ict_scanner.config import AppConfig
from ict_scanner.models import Direction, EventType
from ict_scanner.scanner import _daily_alignment, _process_symbol
from ict_scanner.state import ScanState

SYMBOL = "TESTUSDT"


def _config() -> AppConfig:
    return AppConfig(
        symbols=[SYMBOL],
        timeframes=["1h", "4h"],
        kline_limit_cold=1500,
        max_boxes=3,
        displacement_ratio=0.6,
    )


class TestScannerWindow(unittest.TestCase):
    # ------------------------------------------------------------------
    # T46 双周期冷启动：1h/4h 各自全量重算、只推各自最新 K 线事件、
    # rounds 双周期齐备、state 独立写回
    # ------------------------------------------------------------------
    def test_t46_dual_timeframe_cold_start(self):
        seq_h1 = retime(bull_fvg_sequence(), TF1H_MS)   # 1h 轴：k2 形成盒子（不推，防轰炸）
        seq_h4 = retime(bull_fvg_sequence(), TF4H_MS)
        client = MockMultiClient({
            "1h": [[candle_to_raw(c) for c in seq_h1]],
            "4h": [[candle_to_raw(c) for c in seq_h4]],
        })
        state = ScanState()
        out = _process_symbol(SYMBOL, _config(), client, state)

        self.assertIsNotNone(out)
        self.assertEqual(out.events, [], "冷启动不得推送历史事件（防轰炸，双周期同理）")
        self.assertEqual(sorted(out.rounds), ["1h", "4h"], "双周期 rounds 齐备")
        self.assertEqual(len(out.rounds["1h"].boxes), 1, "1h state 初始化为活跃盒子")
        self.assertEqual(len(out.rounds["4h"].boxes), 1, "4h state 独立初始化")
        self.assertEqual(out.rounds["1h"].last_open, seq_h1[-1].open_time)
        self.assertEqual(out.rounds["4h"].last_open, seq_h4[-1].open_time)
        self.assertEqual(out.last_close, seq_h4[-1].close,
                         "last_close 取 last_open 最新的周期（4h）收盘价")
        # 拉取序列：1h 冷启动 → 4h 冷启动（各 1 次，无日线——无 SWEEP）
        self.assertEqual(
            [(c["interval"], c["limit"]) for c in client.calls],
            [("1h", 1500), ("4h", 1500)],
        )

    # ------------------------------------------------------------------
    # T11/T47 热启动推进：1h 有新 K 线走 probe→窗口；4h 无新 K 线 probe 后跳过；
    # 窗口根数按 1h 周期换算；无重复 FORMATION
    # ------------------------------------------------------------------
    def test_t47_hot_start_1h_advances_4h_skips(self):
        seq = retime(bull_fvg_sequence(), TF1H_MS)  # k0..k3（1h 轴）
        c1 = MockMultiClient({
            "1h": [[candle_to_raw(c) for c in seq]],
            "4h": [[candle_to_raw(c) for c in seq]],   # 首轮 4h 也冷启动
        })
        state = ScanState()
        out1 = _process_symbol(SYMBOL, _config(), c1, state)
        self.assertIsNotNone(out1)
        for tf in ("1h", "4h"):
            r = out1.rounds[tf]
            state.set(SYMBOL, tf, r.last_open, r.boxes, r.pools)  # 模拟 run_scan 落盘

        # 第二轮：1h 新收盘 k4（不触及盒子）；4h 无新 K 线（probe 返回同 k3）
        k4_h1 = append_candle(seq, TF1H_MS, o=104.6, h=105, l=104.2, c=104.8)
        seq_h4_probe = [candle_to_raw(c) for c in seq[2:]]  # 4h probe：最新仍 k3
        c2 = MockMultiClient({
            "1h": [
                [candle_to_raw(x) for x in seq[3:] + [k4_h1]],   # 1h probe 2 根: k3,k4
                [candle_to_raw(x) for x in seq[2:] + [k4_h1]],   # 1h 窗口：下限 101 根（mock 返回 3 根）
            ],
            "4h": [seq_h4_probe],                                 # 4h probe：无新
        })
        out2 = _process_symbol(SYMBOL, _config(), c2, state)

        self.assertIsNotNone(out2)
        self.assertEqual(out2.events, [], "窗口重算不得重复推送上一窗口的 FORMATION")
        self.assertNotIn("4h", out2.rounds, "4h 无新 K 线 → 本轮 rounds 不含 4h")
        self.assertEqual(len(out2.rounds["1h"].boxes), 1, "悬空盒子必须延续到 state")
        self.assertEqual(out2.rounds["1h"].last_open, k4_h1.open_time, "1h 游标推进")
        self.assertEqual(out2.last_close, k4_h1.close, "last_close 取唯一有效周期收盘价")
        # 拉取序列：1h probe → 1h 窗口（101）→ 4h probe（无窗口——无新 K 线）
        self.assertEqual(
            [(c["interval"], c["limit"]) for c in c2.calls],
            [("1h", 2), ("1h", 101), ("4h", 2)],
        )

    # ------------------------------------------------------------------
    # T12 悬空缺口触及：state 中的窗口外盒子被新 K 线回补 → MITIGATION（周期打标）
    # ------------------------------------------------------------------
    def test_t12_dangling_box_mitigated(self):
        seq = retime(bull_fvg_sequence(), TF1H_MS)
        dangling = make_box(Direction.BULL, bottom=101, top=104, formed_at_index=2)

        state = ScanState()
        state.set(SYMBOL, "1h", seq[3].open_time, [dangling])

        k4 = append_candle(seq, TF1H_MS, o=103, h=103.5, l=100, c=100.5)
        c = MockMultiClient({
            "1h": [
                [candle_to_raw(x) for x in seq[3:] + [k4]],   # probe 2 根: k3,k4
                [candle_to_raw(x) for x in seq[2:] + [k4]],   # 窗口 3 根: k2,k3,k4
            ],
            "4h": [[candle_to_raw(x) for x in seq[2:]]],      # 4h probe：无新
        })
        out = _process_symbol(SYMBOL, _config(), c, state)

        self.assertEqual(len(out.events), 1)
        self.assertIs(out.events[0].event_type, EventType.MITIGATION)
        self.assertEqual(out.events[0].box, dangling)
        self.assertEqual(out.events[0].interval, "1h", "合并事件必须带周期标注")
        self.assertEqual(out.rounds["1h"].boxes, [], "回补后盒子必须从 state 移除")

    # ------------------------------------------------------------------
    # T13 无新已收盘 K 线：所有周期均无新 → 返回 None 跳过（重复 cron 场景）
    # ------------------------------------------------------------------
    def test_t13_no_new_closed_candle_skips(self):
        seq = retime(bull_fvg_sequence(), TF1H_MS)
        state = ScanState()
        state.set(SYMBOL, "1h", seq[3].open_time, [])
        state.set(SYMBOL, "4h", seq[3].open_time, [])

        c = MockMultiClient({
            "1h": [[candle_to_raw(c) for c in seq[2:]]],
            "4h": [[candle_to_raw(c) for c in seq[2:]]],
        })
        out = _process_symbol(SYMBOL, _config(), c, state)
        self.assertIsNone(out, "双周期均无新 K 线 → 整标的跳过")

    # ------------------------------------------------------------------
    # T14 冷启动只推最新一根上的事件：最新 K 线形成 FVG 则推送（带周期标注）
    # ------------------------------------------------------------------
    def test_t14_cold_start_pushes_only_latest_candle_events(self):
        # 专用序列：k0..k3，其中 k2/k3 各形成一个 bull FVG（4h 轴回放）
        k0 = make_candle(0, o=100, h=101, l=99, c=100.5)
        k1 = make_candle(1, o=100.5, h=106, l=100, c=105.5)  # 阳线 body=5 range=6 → 5 > 3.6 ✓
        k2 = make_candle(2, o=105.5, h=108, l=105, c=107.5)  # 阳线 body=2 range=3 → 2 > 1.8 ✓
        k3 = make_candle(3, o=109, h=112, l=109, c=111.5)    # c0: low=109 > k1.high=106 ✓
        # → FVG#1 在 k2 形成 (101,105)、FVG#2 在 k3 形成 (106,109)；k3 不回补 FVG#1
        seq = retime([k0, k1, k2, k3], TF4H_MS)

        c = MockMultiClient({
            "4h": [[candle_to_raw(x) for x in seq]],
            "1h": [[candle_to_raw(x) for x in retime([k0, k1, k2, k3], TF1H_MS)[:2]]],  # 1h 数据不足
        })
        state = ScanState()
        out = _process_symbol(SYMBOL, _config(), c, state)

        self.assertEqual(len(out.events), 1, "冷启动只推最新一根 K 线的事件")
        self.assertIs(out.events[0].event_type, EventType.FORMATION)
        self.assertEqual((out.events[0].box.bottom, out.events[0].box.top), (106.0, 109.0))
        self.assertEqual(out.events[0].candle_open_time, seq[3].open_time)
        self.assertEqual(out.events[0].interval, "4h", "事件周期标注 = 所属检测周期")
        self.assertEqual(out.last_close, seq[3].close)
        # state 初始化：4h 两个盒子（FVG#1 老在前，FVG#2 新在后）；1h 根数不足缺席
        self.assertNotIn("1h", out.rounds, "1h <3 根 → 该周期缺席")
        self.assertEqual(len(out.rounds["4h"].boxes), 2)
        self.assertEqual((out.rounds["4h"].boxes[0].bottom, out.rounds["4h"].boxes[0].top),
                         (101.0, 105.0))

    # ------------------------------------------------------------------
    # T43/T48 热启动含 SWEEP：双周期合并 pushable 含 SWEEP → 日线恰拉一次；
    # 拉取序列 1h probe→1h 窗口→4h probe→4h 窗口→1d；多头排列 → daily_trend=BULL
    # ------------------------------------------------------------------
    def test_t48_sweep_fetches_daily_trend_exactly_once(self):
        seq = eqh_sweep_sequence()  # k0..k6，k6 触发 SWEEP BEAR（扫 EQH）
        seq_h1 = retime(seq, TF1H_MS)
        seq_h4 = retime(seq, TF4H_MS)
        # 预置双周期游标到 k5（1h/4h 各自 open_time）
        state = ScanState()
        state.set(SYMBOL, "1h", seq_h1[5].open_time, [], [])
        state.set(SYMBOL, "4h", seq_h4[5].open_time, [], [])

        daily = [candle_to_raw(c) for c in daily_ma_sequence(110)]  # 多头排列
        c = MockMultiClient({
            "1h": [
                [candle_to_raw(x) for x in seq_h1[5:]],   # 1h probe 2 根: k5,k6
                [candle_to_raw(x) for x in seq_h1],       # 1h 窗口
            ],
            "4h": [
                [candle_to_raw(x) for x in seq_h4[5:]],   # 4h probe 2 根: k5,k6
                [candle_to_raw(x) for x in seq_h4],       # 4h 窗口
            ],
            "1d": [daily],                                 # 日线（恰一次）
        })
        out = _process_symbol(SYMBOL, _config(), c, state)

        self.assertIsNotNone(out)
        sweeps = [e for e in out.events if e.event_type is EventType.SWEEP]
        self.assertEqual(len(sweeps), 2, "1h/4h 各出 1 条 SWEEP（同 OHLC 语义双轴回放）")
        self.assertEqual(sorted(e.interval for e in sweeps), ["1h", "4h"],
                         "双周期 SWEEP 均带周期标注")
        self.assertIs(out.daily_trend, Direction.BULL,
                      "合并 pushable 含 SWEEP → 拉日线；MA20=110 > MA60≈103.33 → BULL")
        self.assertEqual(out.ma20_dev_pct, 0.0, "末根收盘=MA20=110 → 偏离 0%")
        # 拉取序列：1h probe→1h 窗口→4h probe→4h 窗口→1d（日线跨周期共享恰一次）
        self.assertEqual(
            [(c["interval"], c["limit"]) for c in c.calls],
            [("1h", 2), ("1h", 101), ("4h", 2), ("4h", 101), ("1d", 80)],
        )

    # ------------------------------------------------------------------
    # T44 无 SWEEP 不拉日线：pushable 仅 MITIGATION → calls 无 "1d"（惰性语义）
    # ------------------------------------------------------------------
    def test_t44_no_sweep_skips_daily_fetch(self):
        seq = retime(bull_fvg_sequence(), TF1H_MS)
        dangling = make_box(Direction.BULL, bottom=101, top=104, formed_at_index=2)
        state = ScanState()
        state.set(SYMBOL, "1h", seq[3].open_time, [dangling])
        state.set(SYMBOL, "4h", seq[3].open_time, [])

        k4 = append_candle(seq, TF1H_MS, o=103, h=103.5, l=100, c=100.5)
        c = MockMultiClient({
            "1h": [
                [candle_to_raw(x) for x in seq[3:] + [k4]],   # probe 2 根: k3,k4
                [candle_to_raw(x) for x in seq[2:] + [k4]],   # 窗口 3 根: k2,k3,k4
            ],
            "4h": [[candle_to_raw(x) for x in seq[2:]]],      # 4h probe：无新
        })
        out = _process_symbol(SYMBOL, _config(), c, state)

        self.assertEqual(len(out.events), 1)
        self.assertIs(out.events[0].event_type, EventType.MITIGATION,
                      "本场景 pushable 仅 MITIGATION")
        self.assertIsNone(out.daily_trend, "无 SWEEP → 不拉日线 → daily_trend=None")
        self.assertEqual([c["interval"] for c in c.calls], ["1h", "1h", "4h"],
                         "无 SWEEP 时不得出现日线请求")

    # ------------------------------------------------------------------
    # T49 4h 冷启动根数不足（<3 根已收盘）→ 该周期缺席，1h 正常处理（不拖死）
    # ------------------------------------------------------------------
    def test_t49_insufficient_candles_skips_timeframe(self):
        seq_h1 = retime(bull_fvg_sequence(), TF1H_MS)
        k4 = append_candle(seq_h1, TF1H_MS, o=104.6, h=105, l=104.2, c=104.8)
        state = ScanState()
        state.set(SYMBOL, "1h", seq_h1[3].open_time, [])

        c = MockMultiClient({
            "1h": [
                [candle_to_raw(x) for x in seq_h1[3:] + [k4]],   # 1h probe: k3,k4
                [candle_to_raw(x) for x in seq_h1[2:] + [k4]],   # 1h 窗口
            ],
            "4h": [[candle_to_raw(x) for x in retime(bull_fvg_sequence(), TF4H_MS)[:2]]],  # 仅 2 根
        })
        out = _process_symbol(SYMBOL, _config(), c, state)

        self.assertIsNotNone(out, "1h 有效 → 整标的不得缺席")
        self.assertNotIn("4h", out.rounds, "4h 根数不足 → 该周期缺席")
        self.assertIn("1h", out.rounds)

    # ------------------------------------------------------------------
    # T45 _daily_alignment 三态直测：多头 → BULL / 空头 → BEAR /
    # 全等（相对差 0 ≤ 容差）→ None / 不足 60 根 → None（诚实降级）
    # ------------------------------------------------------------------
    def test_t45_daily_alignment_states(self):
        tol = _config().ma_cluster_tolerance  # 0.003，与生产同源

        self.assertIs(_daily_alignment(daily_ma_sequence(110), tol), Direction.BULL,
                      "MA20=110 > MA60≈103.33 → 多头排列")
        self.assertIs(_daily_alignment(daily_ma_sequence(90), tol), Direction.BEAR,
                      "MA20=90 < MA60≈96.67 → 空头排列")
        self.assertIsNone(_daily_alignment(daily_ma_sequence(100), tol),
                          "MA20==MA60==100 → 缠绕（相对差 0 ≤ 容差）")
        self.assertIsNone(_daily_alignment(daily_ma_sequence(110)[:59], tol),
                          "不足 MA 慢线 60 根 → None（新上市标的诚实降级）")


if __name__ == "__main__":
    unittest.main()
