"""binance_client 单测 T62~T69 — fapi 归一化 / 符号映射 / 懒加载 / 重试降级 / 宇宙过滤。

不触网：FakeSession 注入 BinanceClient.session，按 URL 路径返回预置响应并记录请求。
"""

from __future__ import annotations

import os
import sys
import unittest
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(__file__))

from ict_scanner.binance_client import BinanceClient, BinanceError


class FakeResponse:
    def __init__(self, status_code=200, payload=None, headers=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeSession:
    """按路径分发表：{path: [FakeResponse, ...]}（逐次出队）；记录全部请求参数。"""

    def __init__(self, routes: dict[str, list[FakeResponse]]):
        self._routes = routes
        self.requests: list[tuple[str, dict]] = []

    def get(self, url, params=None, timeout=None):
        path = urlparse(url).path
        self.requests.append((path, dict(params or {})))
        queue = self._routes.get(path, [])
        if not queue:
            raise AssertionError(f"FakeSession 路由未预置: {path}")
        return queue.pop(0)


def _exch(symbols: list[dict]) -> FakeResponse:
    return FakeResponse(payload={"symbols": symbols})


def _tradifi(sym: str, base: str, contract="TRADIFI_PERPETUAL", status="TRADING") -> dict:
    return {"symbol": sym, "baseAsset": base, "contractType": contract, "status": status}


def _ticker(vols: dict[str, float]) -> FakeResponse:
    return FakeResponse(payload=[{"symbol": s, "quoteVolume": str(v)} for s, v in vols.items()])


def _klines(rows: list[list], status=200) -> FakeResponse:
    return FakeResponse(status_code=status, payload=rows)


def _client(routes: dict[str, list[FakeResponse]]) -> BinanceClient:
    c = BinanceClient()
    c.session = FakeSession(routes)
    return c


class TestBinanceClient(unittest.TestCase):
    # ------------------------------------------------------------------
    # T62 klines 归一化：fapi 12 字段数组 → HL-schema dict（t int / 价格 str 升序）
    # ------------------------------------------------------------------
    def test_t62_klines_normalized_to_hl_schema(self):
        row = [1700000000000, "100.5", "101", "100", "100.8", "12.5",
               "1700003599999", "1259.9", 100, "6.25", "629.95", "0"]
        c = _client({"/fapi/v1/klines": [_klines([row])]})

        out = c.get_klines("TSLAUSDT", "1h", 1)  # 裸名：归一化测试不涉映射（bn: 解析见 T63）

        self.assertEqual(out, [{"t": 1700000000000, "o": "100.5", "h": "101",
                                "l": "100", "c": "100.8", "v": "12.5"}],
                         "仅保留 HL-schema 6 字段，t 为 int、价格为 str")
        # 乱序输入 → 升序输出（调用方依赖）
        c2 = _client({"/fapi/v1/klines": [_klines([
            [1700003600000, "1", "1", "1", "1", "1", 0, 0, 0, 0, 0, 0], row])]})
        self.assertEqual([k["t"] for k in c2.get_klines("TSLAUSDT", "1h", 2)],
                         [1700000000000, 1700003600000])

    # ------------------------------------------------------------------
    # T63 bn: 符号还原：懒加载映射命中 / 未命中 fallback {base}USDT / 裸名透传
    # ------------------------------------------------------------------
    def test_t63_symbol_resolution_and_fallback(self):
        routes = {
            "/fapi/v1/exchangeInfo": [_exch([_tradifi("TSLAUSDT", "TSLA")])],
            "/fapi/v1/ticker/24hr": [_ticker({"TSLAUSDT": 9e6})],
            "/fapi/v1/klines": [_klines([]), _klines([]), _klines([])],
        }
        c = _client(routes)

        c.get_klines("bn:TSLA", "1h", 1)
        c.get_klines("bn:ZZZZ", "1h", 1)      # 映射未命中 → fallback
        c.get_klines("BTCUSDT", "1h", 1)      # 裸名透传

        kline_syms = [p["symbol"] for path, p in c.session.requests if path == "/fapi/v1/klines"]
        self.assertEqual(kline_syms, ["TSLAUSDT", "ZZZZUSDT", "BTCUSDT"],
                         "bn:TSLA→映射还原 / 未命中 fallback {base}USDT / 裸名透传")

    # ------------------------------------------------------------------
    # T64 懒加载单次：映射构建（exchangeInfo+ticker）全进程仅一次，后续 get_klines 零额外请求
    # ------------------------------------------------------------------
    def test_t64_symbol_map_lazy_loads_once(self):
        routes = {
            "/fapi/v1/exchangeInfo": [_exch([_tradifi("TSLAUSDT", "TSLA")])],
            "/fapi/v1/ticker/24hr": [_ticker({"TSLAUSDT": 9e6})],
            "/fapi/v1/klines": [_klines([]) for _ in range(3)],
        }
        c = _client(routes)
        for _ in range(3):
            c.get_klines("bn:TSLA", "1h", 1)

        n_exch = sum(1 for path, _ in c.session.requests if path == "/fapi/v1/exchangeInfo")
        n_ticker = sum(1 for path, _ in c.session.requests if path == "/fapi/v1/ticker/24hr")
        self.assertEqual((n_exch, n_ticker), (1, 1),
                         "懒加载缓存命中：映射请求恰各一次")

    # ------------------------------------------------------------------
    # T65 同 base 多 quote 留量高者；非 TradFi / 非 TRADING 过滤
    # ------------------------------------------------------------------
    def test_t65_get_tradfi_markets_filters_and_prefers_volume(self):
        routes = {
            "/fapi/v1/exchangeInfo": [_exch([
                _tradifi("TSLAUSDT", "TSLA"),
                _tradifi("TSLAUSDC", "TSLA"),                       # 同 base：量低者让位
                _tradifi("FOOUSDT", "FOO", contract="PERPETUAL"),   # 非 TradFi → 剔除
                _tradifi("BARUSDT", "BAR", status="SETTLING"),      # 非 TRADING → 剔除
                _tradifi("XAUUSDT", "XAU"),
            ])],
            "/fapi/v1/ticker/24hr": [_ticker({"TSLAUSDT": 5e6, "TSLAUSDC": 9e6, "XAUUSDT": 1e7})],
        }
        c = _client(routes)
        markets = c.get_tradfi_markets()

        self.assertEqual(sorted(markets), [("TSLA", "TSLAUSDC", 9e6), ("XAU", "XAUUSDT", 1e7)],
                         "非 TradFi/非 TRADING 剔除；同 base 留 quoteVolume 高者")
        # 预热生效：bn:TSLA 解析走 TSLAUSDC（量高者）
        routes["/fapi/v1/klines"] = [_klines([])]
        c.session = FakeSession(routes)
        c.get_klines("bn:TSLA", "1h", 1)
        kline_sym = [p["symbol"] for path, p in c.session.requests if path == "/fapi/v1/klines"][0]
        self.assertEqual(kline_sym, "TSLAUSDC")

    # ------------------------------------------------------------------
    # T66 ≥400 → BinanceError；请求异常重试 3 次耗尽 → BinanceError
    # ------------------------------------------------------------------
    def test_t66_http_error_raises_binance_error(self):
        c = _client({"/fapi/v1/klines": [_klines([], status=418)]})
        with self.assertRaises(BinanceError):
            c.get_klines("TSLAUSDT", "1h", 1)

    # ------------------------------------------------------------------
    # T67 429：Retry-After 头优先于退避表（补丁注入 time.sleep 观测等待序列）
    # ------------------------------------------------------------------
    def test_t67_429_respects_retry_after_header(self):
        waits: list[float] = []
        from ict_scanner import binance_client as bc

        original_sleep = bc.time.sleep
        bc.time.sleep = waits.append
        try:
            routes = {
                "/fapi/v1/klines": [
                    FakeResponse(status_code=429, payload=[], headers={"Retry-After": "7"}),
                    _klines([]),
                ],
            }
            c = _client(routes)
            c.get_klines("TSLAUSDT", "1h", 1)
            self.assertEqual(waits, [7.0], "429 必须优先读 Retry-After（7s），不用默认退避")
            self.assertEqual(len(c.session.requests), 2, "重试后第二次成功")
        finally:
            bc.time.sleep = original_sleep

    # ------------------------------------------------------------------
    # T68 非法标的：bn: 空资产 → BinanceError（防御）
    # ------------------------------------------------------------------
    def test_t68_invalid_symbol_raises(self):
        c = _client({})
        with self.assertRaises(BinanceError):
            c.get_klines("bn:", "1h", 1)

    # ------------------------------------------------------------------
    # T69 end_time 透传为 endTime；limit/interval 原样传 fapi
    # ------------------------------------------------------------------
    def test_t69_params_passthrough(self):
        routes = {
            "/fapi/v1/exchangeInfo": [_exch([_tradifi("TSLAUSDT", "TSLA")])],
            "/fapi/v1/ticker/24hr": [_ticker({"TSLAUSDT": 9e6})],
            "/fapi/v1/klines": [_klines([])],
        }
        c = _client(routes)
        c.get_klines("bn:TSLA", "4h", 100, end_time=1700000000000)

        path, params = c.session.requests[-1]
        self.assertEqual(params, {"symbol": "TSLAUSDT", "interval": "4h",
                                  "limit": 100, "endTime": 1700000000000})


if __name__ == "__main__":
    unittest.main()
