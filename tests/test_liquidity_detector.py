"""liquidity_detector 单测 T21~T29 — EQH/EQL 池生命周期与扫荡全部边界。

运行: python -m unittest discover tests -v
"""

from __future__ import annotations

import copy
import unittest

from fixtures import (
    eqh_sweep_sequence,
    eql_sweep_sequence,
    make_candle,
    make_pool,
)

from ict_scanner.liquidity_detector import detect_liquidity_events
from ict_scanner.models import Direction, EventType


def _types(events):
    return [e.event_type for e in events]


class TestLiquidityDetector(unittest.TestCase):
    # ------------------------------------------------------------------
    # T21 EQH 全链路：等高双顶成池 → 上冲刺穿收回 + 信号蜡烛 → SWEEP BEAR
    # ------------------------------------------------------------------
    def test_t21_eqh_pool_sweep_with_signal(self):
        seq = eqh_sweep_sequence()  # k0..k6

        r = detect_liquidity_events(seq, eq_tolerance=0.001)

        self.assertEqual(_types(r.events), [EventType.SWEEP],
                         "池形成不推送；仅扫荡出事件")
        ev = r.events[0]
        self.assertIs(ev.box.direction, Direction.BEAR, "扫高 = BEAR（预期下跌）")
        self.assertEqual((ev.box.bottom, ev.box.top), (103.05, 103.05),
                         "池价 = 两个等高点的更极端值")
        self.assertEqual(ev.candle_open_time, seq[6].open_time)
        self.assertIs(ev.ma_cluster, False, "7 根 < MA60 窗口，不标注均线簇")
        self.assertEqual(r.boxes, [], "本检测器不产 FVG 盒子")
        self.assertEqual(r.pools, [], "被扫荡的池必须从快照移除")

    # ------------------------------------------------------------------
    # T22 无信号蜡烛的扫荡：池静默删除，不产生事件（"无信号蜡烛不入场"纪律）
    # ------------------------------------------------------------------
    def test_t22_sweep_without_signal_silent(self):
        seq = eqh_sweep_sequence()[:-1]  # k0..k5：成池 @103.05
        # k6 上冲刺穿但收盘留在 K 线中部（无饱满蜡烛、无收于极端 1/3 的影线）
        k6 = make_candle(6, o=102.8, h=103.5, l=102.3, c=102.9)

        r = detect_liquidity_events(seq + [k6], eq_tolerance=0.001)

        self.assertEqual(r.events, [], "无信号蜡烛的扫荡不得产生事件")
        self.assertEqual(r.pools, [], "流动性已被消费，池必须静默删除")

    # ------------------------------------------------------------------
    # T23 悬空池注入：state 恢复的窗口外池被新 K 线扫荡 → SWEEP（防漏检）
    # ------------------------------------------------------------------
    def test_t23_dangling_pool_injection(self):
        dangling = make_pool(Direction.BEAR, 105.0, formed_at_index=-3)
        # 窗口首根上冲刺穿 105 收回 101（长上影 + 收盘底部 1/3 → 信号蜡烛）
        k0 = make_candle(0, o=100, h=106, l=99.5, c=101)

        r = detect_liquidity_events([k0], initial_pools=[dangling])

        self.assertEqual(_types(r.events), [EventType.SWEEP],
                         "窗口外形成的悬空池被扫荡必须产生事件")
        self.assertEqual((r.events[0].box.bottom, r.events[0].box.top), (105.0, 105.0))
        self.assertEqual(r.events[0].candle_open_time, k0.open_time)
        self.assertEqual(r.pools, [])

    # ------------------------------------------------------------------
    # T24 池价更新：第三个近似 swing 强化堆积 → 池价取更极端值，key 不变
    # （窗口前 2 根不得刺穿注入池价：pivot 注册在 i≥2 才激活，更早刺穿会
    #   先触发无信号扫荡把池消费掉）
    # ------------------------------------------------------------------
    def test_t24_pool_price_update_extreme(self):
        pool = make_pool(Direction.BEAR, 100.04, formed_at_index=2)
        seq = [
            make_candle(0, o=100.0, h=100.02, l=99.8, c=100.01),
            make_candle(1, o=100.02, h=100.06, l=99.9, c=100.05),  # 刺穿但收盘未收回 → 不扫荡
            make_candle(2, o=100.03, h=100.04, l=99.85, c=99.95),  # 确认 swing (1, 100.06)
        ]

        r = detect_liquidity_events(seq, initial_pools=[pool], eq_tolerance=0.001)

        self.assertEqual(r.events, [], "池价更新不出事件")
        self.assertEqual(len(r.pools), 1, "近似 swing 不得新建重复池")
        self.assertEqual(r.pools[0].top, 100.06, "池价必须更新为更极端值（max）")
        self.assertEqual(r.pools[0].formed_at_open_time, pool.formed_at_open_time,
                         "池 key（formed_at）必须保持不变（窗口重算幂等前提）")

    # ------------------------------------------------------------------
    # T25 超龄淘汰：池存活超过 max_pool_age 根 → 静默消失（防远古池误报）
    # ------------------------------------------------------------------
    def test_t25_pool_expired_silently(self):
        pool = make_pool(Direction.BEAR, 105.0, formed_at_index=0)
        # 3 根无关 K 线（max_pool_age=1：k1 时 age=1 允许，k2 时 age=2 > 1 淘汰）
        seq = [
            make_candle(0, o=104, h=104.5, l=103.8, c=104.2),
            make_candle(1, o=104.2, h=104.7, l=104, c=104.5),
            make_candle(2, o=104.5, h=104.9, l=104.2, c=104.6),
        ]

        r = detect_liquidity_events(seq, initial_pools=[pool], max_pool_age=1)

        self.assertEqual(r.events, [], "超龄淘汰不得产生事件")
        self.assertEqual(r.pools, [], "超龄池必须静默移除")

    # ------------------------------------------------------------------
    # T26 均线簇标注：MA20/MA60 聚拢处扫荡 → ma_cluster=True；趋势分离 → False
    # ------------------------------------------------------------------
    def test_t26_ma_cluster_annotation(self):
        # 正例：60 根平盘（MA20 ≈ MA60 = 100）+ 悬空池扫荡
        flat = [make_candle(i, o=100, h=100.2, l=99.8, c=100) for i in range(60)]
        sweep = make_candle(60, o=100, h=101.5, l=99.9, c=100.1)
        pool = make_pool(Direction.BEAR, 100.5, formed_at_index=55)

        r = detect_liquidity_events(flat + [sweep], initial_pools=[pool])
        self.assertEqual(len(r.events), 1)
        self.assertIs(r.events[0].ma_cluster, True,
                      "均线聚拢处的扫荡必须标注 ma_cluster")

        # 反例：60 根趋势上行（MA20 远离 MA60）
        trend = [make_candle(i, o=100 + i * 0.5, h=101 + i * 0.5,
                             l=99.5 + i * 0.5, c=100.5 + i * 0.5) for i in range(60)]
        sweep2 = make_candle(60, o=130, h=133, l=129, c=130)
        pool2 = make_pool(Direction.BEAR, 132.0, formed_at_index=55)

        r2 = detect_liquidity_events(trend + [sweep2], initial_pools=[pool2])
        self.assertEqual(len(r2.events), 1)
        self.assertIs(r2.events[0].ma_cluster, False,
                      "均线发散处的扫荡不得标注 ma_cluster")

    # ------------------------------------------------------------------
    # T27 EQL 全链路：等低双底成池 → 下刺收回 + 信号蜡烛 → SWEEP BULL
    # ------------------------------------------------------------------
    def test_t27_eql_pool_sweep_bull(self):
        seq = eql_sweep_sequence()  # k0..k6

        r = detect_liquidity_events(seq, eq_tolerance=0.001)

        self.assertEqual(_types(r.events), [EventType.SWEEP])
        ev = r.events[0]
        self.assertIs(ev.box.direction, Direction.BULL, "扫低 = BULL（预期上涨）")
        self.assertEqual((ev.box.bottom, ev.box.top), (96.95, 96.95),
                         "池价 = 两个等低点的更极端值（min）")
        self.assertEqual(r.pools, [])

    # ------------------------------------------------------------------
    # T28 pending 过期：摆动点挂起超龄后被清空，不再与后续近似点成池
    # ------------------------------------------------------------------
    def test_t28_pending_expired_no_pool(self):
        seq = [
            make_candle(0, o=100, h=101, l=99, c=100),
            make_candle(1, o=100, h=103, l=100, c=102.5),    # swing high 候选 (1, 103)
            make_candle(2, o=102.5, h=102.6, l=100.5, c=101),  # 确认 pending
            # 4 根上行小K线：i=6 时 pending age = 5 > 3 → 清空
            make_candle(3, o=101, h=101.2, l=100.6, c=101),
            make_candle(4, o=101, h=101.4, l=100.8, c=101.2),
            make_candle(5, o=101.2, h=101.6, l=101, c=101.4),
            make_candle(6, o=101.4, h=101.8, l=101.2, c=101.6),
            make_candle(7, o=101.6, h=103.02, l=101.5, c=101.8),  # 新 swing high 候选
            make_candle(8, o=101.8, h=102, l=101.4, c=101.9),     # 确认 (7, 103.02)
        ]

        r = detect_liquidity_events(seq, eq_tolerance=0.001, max_pool_age=3)

        self.assertEqual(r.events, [], "过期 pending 不得与后续近似点成池")
        self.assertEqual(r.pools, [], "pending 过期后必须从头累积（不追溯配对）")

    # ------------------------------------------------------------------
    # T29 纯函数回归：确定性 + 无入参修改
    # ------------------------------------------------------------------
    def test_t29_pure_function_guarantees(self):
        seq = eqh_sweep_sequence()
        init = [make_pool(Direction.BEAR, 103.04, formed_at_index=2)]

        seq_snapshot = copy.deepcopy(seq)
        init_snapshot = copy.deepcopy(init)
        r1 = detect_liquidity_events(seq, init)
        r2 = detect_liquidity_events(seq, init)

        self.assertEqual(r1.events, r2.events, "相同输入必须产出相同事件")
        self.assertEqual(r1.pools, r2.pools)
        self.assertEqual(seq, seq_snapshot, "入参 K 线不得被修改")
        self.assertEqual(init, init_snapshot, "入参初始池不得被修改")

    # ------------------------------------------------------------------
    # T61 池龄按真实周期换算：age = 时间差 // interval_ms（多周期调用契约）。
    # 池 formed_at index 0、max_pool_age=1、flat 无关 K 线：
    #   4h（interval_ms=14_400_000）→ index 8（距 4h）age=1 存活；
    #   index 16（距 8h）age=2 淘汰；同序列按默认 30m → index 8 时 age=8 早淘汰。
    # ------------------------------------------------------------------
    def test_t61_pool_age_scaled_by_interval_ms(self):
        def flat(i: int):
            return make_candle(i, o=104, h=104.5, l=103.8, c=104.2)

        alive = detect_liquidity_events(
            [flat(i) for i in range(9)],
            initial_pools=[make_pool(Direction.BEAR, 105.0, formed_at_index=0)],
            max_pool_age=1, interval_ms=14_400_000,
        )
        self.assertEqual([p.bottom for p in alive.pools], [105.0],
                         "index 8 距形成恰 4h → age=1 ≤ max_pool_age → 存活")

        dead = detect_liquidity_events(
            [flat(i) for i in range(17)],
            initial_pools=[make_pool(Direction.BEAR, 105.0, formed_at_index=0)],
            max_pool_age=1, interval_ms=14_400_000,
        )
        self.assertEqual(dead.pools, [], "index 16 距形成 8h → age=2 > 1 → 淘汰")

        legacy = detect_liquidity_events(
            [flat(i) for i in range(9)],
            initial_pools=[make_pool(Direction.BEAR, 105.0, formed_at_index=0)],
            max_pool_age=1,  # 默认 interval_ms=1_800_000（30m）
        )
        self.assertEqual(legacy.pools, [],
                         "默认 30m 换算：index 8 → age=8 早淘汰（周期语义差异锚定）")


if __name__ == "__main__":
    unittest.main()
