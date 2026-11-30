"""测试夹具：K 线 / 盒子 / 流动性池构造辅助。

时间戳从 1_000_000_000_000 起，每根 +30 分钟（1_800_000 ms），与生产周期一致。
价格用简单十进制值，人工可验证。
"""

from __future__ import annotations

from ict_scanner.models import Box, Candle, Direction, EventType, FvgEvent

BASE_TIME = 1_000_000_000_000
STEP_MS = 1_800_000  # 30 分钟（与生产 INTERVAL_MS 一致）
DAILY_STEP_MS = 86_400_000  # 1 天（与生产日线 _DAILY_INTERVAL_MS 一致）


def make_candle(index: int, o: float, h: float, l: float, c: float) -> Candle:
    """按序号构造 K 线：index 0 为窗口第一根，open_time 随序号递增。"""
    assert h >= max(o, c) and l <= min(o, c), f"K 线 #{index} 非法: OHLC={o},{h},{l},{c}"
    assert h >= l
    return Candle(
        open_time=BASE_TIME + index * STEP_MS,
        open=o,
        high=h,
        low=l,
        close=c,
        volume=1.0,
        close_time=BASE_TIME + index * STEP_MS + STEP_MS - 1,
    )


def make_box(
    direction: Direction,
    bottom: float,
    top: float,
    formed_at_index: int = 0,
) -> Box:
    """构造注入用 FVG 盒子（formed_at_open_time 按 index 换算）。"""
    return Box(
        direction=direction,
        bottom=bottom,
        top=top,
        formed_at_open_time=BASE_TIME + formed_at_index * STEP_MS,
    )


def make_pool(direction: Direction, price: float, formed_at_index: int = 0) -> Box:
    """构造注入用流动性池（bottom == top = 池价，EQH/EQL 单价位语义）。"""
    return Box(
        direction=direction,
        bottom=price,
        top=price,
        formed_at_open_time=BASE_TIME + formed_at_index * STEP_MS,
    )


def make_event(
    event_type: EventType,
    box: Box,
    age_ms: int = 0,
    now_ms: int = BASE_TIME,
    ma_cluster: bool = False,
) -> FvgEvent:
    """构造注入用事件：open_time = now_ms − age_ms（相对注入 now，时效过滤测试可控）。

    v4 推送时效规则（12h / 偏离 3%）以 now 为基准判定，
    测试用 age_ms 精确控制事件的新鲜 / 陈旧边界。
    """
    return FvgEvent(event_type, box, now_ms - age_ms, ma_cluster)


def candle_to_raw(c: Candle) -> dict:
    """Candle → Hyperliquid candleSnapshot dict 格式（scanner/_closed_candles 解析用）。"""
    return {
        "t": c.open_time,
        "o": str(c.open),
        "h": str(c.high),
        "l": str(c.low),
        "c": str(c.close),
        "v": str(c.volume),
    }


def bull_fvg_sequence() -> list[Candle]:
    """标准 bull FVG 场景 k0..k2：形成盒子 (bottom=101, top=104)。

    k3 为后续无关 K 线（非位移、不填补），供窗口推进用例续接。
    """
    return [
        make_candle(0, o=100, h=101, l=99, c=100.5),
        make_candle(1, o=100.5, h=104, l=100, c=103.5),
        make_candle(2, o=104, h=105, l=104, c=104.5),
        make_candle(3, o=104.5, h=104.8, l=104.2, c=104.6),
    ]


def eqh_sweep_sequence() -> list[Candle]:
    """EQH 池形成 + 信号蜡烛扫荡全链路场景 k0..k6：

    k1/k4 等高点（103 / 103.05，差 0.048% ≤ 容差 0.1%）→ k5 确认成 BEAR 池 @103.05；
    k6 上冲 103.5 收回 100（长上影 3.5/4.3 ≥ 0.4，收盘位于底部 1/3）→ SWEEP BEAR。
    """
    return [
        make_candle(0, o=100, h=101, l=99, c=100),
        make_candle(1, o=100, h=103, l=100, c=102.5),
        make_candle(2, o=102.5, h=102.6, l=100.5, c=101),
        make_candle(3, o=101, h=102.9, l=100.8, c=102),
        make_candle(4, o=102, h=103.05, l=101.0, c=101.2),
        make_candle(5, o=101.2, h=101.8, l=99, c=99.5),
        make_candle(6, o=99.5, h=103.5, l=99.2, c=100),
    ]


def eql_sweep_sequence() -> list[Candle]:
    """EQL 池形成 + 信号蜡烛扫荡全链路场景 k0..k6（eqh_sweep_sequence 镜像）：

    k1/k4 等低点（97 / 96.95）→ k5 确认成 BULL 池 @96.95；
    k6 下刺 96.5 收回 99（长下影 2.5/2.9 ≥ 0.4，收盘位于顶部 1/3）→ SWEEP BULL。
    """
    return [
        make_candle(0, o=100, h=101, l=99, c=100.5),
        make_candle(1, o=100.5, h=100.6, l=97, c=97.5),
        make_candle(2, o=97.5, h=99.5, l=97.4, c=99),
        make_candle(3, o=99, h=99.2, l=97.1, c=98.5),
        make_candle(4, o=98.5, h=98.9, l=96.95, c=98.8),
        make_candle(5, o=98.8, h=100, l=98, c=99.2),
        make_candle(6, o=99.2, h=99.4, l=96.5, c=99),
    ]


def daily_ma_sequence(last20_close: float, base_close: float = 100.0) -> list[Candle]:
    """65 根日线：前 45 根 close=base，后 20 根 close=last20，步长 1 天（BASE_TIME 起）。

    直接供 _daily_alignment 消费：MA20 = last20（末 20 根全为 last20），
    MA60 = (40*base + 20*last20)/60（末 60 根 = 40 根 base + 20 根 last20）。
    多头:110（110 > 103.33）/ 空头:90 / 缠绕:100（全等 → 相对差 0）。
    65 ≥ 60 根 → 不触发数据不足降级（不足 60 根场景在测试内切片构造）。
    BASE_TIME 为 2001 年远古戳，_closed_candles 真实 now 过滤也不裁末根。
    """
    closes = [base_close] * 45 + [last20_close] * 20
    return [
        Candle(
            open_time=BASE_TIME + i * DAILY_STEP_MS,
            open=close,
            high=close,
            low=close,
            close=close,
            volume=1.0,
            close_time=BASE_TIME + i * DAILY_STEP_MS + DAILY_STEP_MS - 1,
        )
        for i, close in enumerate(closes)
    ]


class MockClient:
    """鸭子类型替代 HyperliquidClient：按调用顺序返回预置 klines，记录调用参数。"""

    def __init__(self, responses: list[list[list]]):
        self._responses = responses
        self.calls: list[dict] = []

    def get_klines(self, symbol: str, interval: str, limit: int, end_time=None,
                   interval_ms=None) -> list[list]:
        self.calls.append({"symbol": symbol, "interval": interval, "limit": limit})
        idx = len(self.calls) - 1
        if idx >= len(self._responses):
            raise AssertionError("MockClient 响应队列耗尽")
        return self._responses[idx]
