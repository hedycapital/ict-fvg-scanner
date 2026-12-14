"""Binance USDⓈ-M Futures TradFi 永续客户端（fapi 公开端点，无需 API Key）。

仅使用两个 GET 端点：
  - /fapi/v1/exchangeInfo   合约元信息（contractType=='TRADIFI_PERPETUAL' 过滤 TradFi 宇宙）
  - /fapi/v1/ticker/24hr    全量 24h 行情（quoteVolume 流动性门槛用）
  - /fapi/v1/klines         K 线（12 字段数组 → HL-schema dict 归一化，下游零感知）

限速策略：
  - fapi 权重制（IP 2400/min）：exchangeInfo=1、ticker/24hr=40、klines=5（limit≤1500 时 10）。
  - 429：读 Retry-After 优先，缺失时指数退避重试。

归一化契约（与 HyperliquidClient.get_klines 输出一致）：
  元素为 {"t","o","h","l","c","v"} dict（t 为 int ms open_time，价格为 str），升序。
  消费方（scanner._closed_candles / Candle.from_raw）对数据源零感知。

符号约定：canonical 名 "bn:TSLA"（与 symbols.BN_PREFIX 契约）；
  get_klines 内部查 baseAsset→fapiSymbol 映射还原真实合约（TSLA→TSLAUSDT，
  同 base 多 quote 留 24h 量高者）；白名单模式下映射缺失 fallback "{base}USDT"。
"""

from __future__ import annotations

import threading
import time

import requests

API_URL = "https://fapi.binance.com"
DEFAULT_TIMEOUT = 15
MAX_RETRIES = 3

_RETRY_BACKOFF = (1.0, 2.0, 4.0)

_TRADIFI_CONTRACT_TYPE = "TRADIFI_PERPETUAL"  # TradFi 永续合约（股票/商品/外汇代币化）
_TRADING_STATUS = "TRADING"
_BN_PREFIX = "bn:"  # canonical 前缀（与 symbols.BN_PREFIX 契约一致；避免循环 import）
_FALLBACK_QUOTE = "USDT"  # 映射未命中时假设的 quote 资产


class BinanceError(RuntimeError):
    """Binance fapi 业务错误（HTTP ≥400 / 重试耗尽 / 响应结构异常）。"""


class BinanceClient:
    def __init__(self, api_url: str = API_URL, timeout: int = DEFAULT_TIMEOUT):
        self.api_url = api_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        # 代理：Requests 原生读取 HTTPS_PROXY/HTTP_PROXY 环境变量，无需额外配置。
        self._symbol_lock = threading.Lock()      # 4 并发线程首次触达 _base_map 的竞争保护
        self._base_map: dict[str, str] | None = None  # baseAsset → fapiSymbol（懒加载）

    # ------------------------------------------------------------------
    def _get(self, path: str, params: dict):
        """GET 请求：3 次指数退避；429 读 Retry-After 优先；≥400 → BinanceError。"""
        backoff_iter = iter(_RETRY_BACKOFF)
        last_exc: Exception | None = None
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                resp = self.session.get(
                    f"{self.api_url}{path}", params=params, timeout=self.timeout
                )
            except requests.RequestException as exc:
                last_exc = exc
                if attempt < MAX_RETRIES:
                    time.sleep(next(backoff_iter))
                continue

            if resp.status_code == 429:
                last_exc = BinanceError(f"429 rate limited: {resp.text[:200]}")
                if attempt < MAX_RETRIES:
                    time.sleep(self._retry_after(resp) or next(backoff_iter) * 4)
                continue

            if resp.status_code >= 400:
                raise BinanceError(f"{resp.status_code} {path}: {resp.text[:300]}")
            return resp.json()
        raise BinanceError(f"{path} 重试 {MAX_RETRIES} 次后仍失败: {last_exc}")

    @staticmethod
    def _retry_after(resp: requests.Response) -> float | None:
        """解析 Retry-After 头（秒）；缺失/非数字返回 None（调用方回退退避）。"""
        raw = resp.headers.get("Retry-After", "")
        try:
            return float(raw)
        except ValueError:
            return None

    # ------------------------------------------------------------------
    def _tradifi_symbols(self) -> list[dict]:
        """exchangeInfo 过滤：TradFi 永续 + TRADING 中。（weight=1）"""
        info = self._get("/fapi/v1/exchangeInfo", {})
        return [
            s for s in info.get("symbols", []) if isinstance(s, dict)
            and s.get("contractType") == _TRADIFI_CONTRACT_TYPE
            and s.get("status") == _TRADING_STATUS
        ]

    def _volumes(self) -> dict[str, float]:
        """ticker/24hr 全量 → {symbol: quoteVolume}。（weight=40）"""
        rows = self._get("/fapi/v1/ticker/24hr", {})
        vols: dict[str, float] = {}
        for r in rows if isinstance(rows, list) else []:
            if isinstance(r, dict) and r.get("symbol"):
                try:
                    vols[r["symbol"]] = float(r.get("quoteVolume", 0.0) or 0.0)
                except (TypeError, ValueError):
                    vols[r["symbol"]] = 0.0
        return vols

    def _join_markets(self) -> dict[str, tuple[str, float]]:
        """exchangeInfo × ticker/24hr join → {baseAsset: (fapiSymbol, quoteVolume)}。

        同 base 多 quote 择优留量高者；调用方自行持锁。
        """
        vols = self._volumes()
        best: dict[str, tuple[str, float]] = {}
        for s in self._tradifi_symbols():
            base, sym = s.get("baseAsset", ""), s.get("symbol", "")
            if not base or not sym:
                continue
            v = vols.get(sym, 0.0)
            if base not in best or v > best[base][1]:
                best[base] = (sym, v)
        return best

    def _symbol_map(self) -> dict[str, str]:
        """懒加载 baseAsset→fapiSymbol 映射（resolve_symbols 常规路径已预热，此处兜底）。"""
        with self._symbol_lock:
            if self._base_map is None:
                self._base_map = {b: sym for b, (sym, _) in self._join_markets().items()}
            return self._base_map

    # ------------------------------------------------------------------
    def get_tradfi_markets(self) -> list[tuple[str, str, float]]:
        """TradFi 永续宇宙：[(baseAsset, fapiSymbol, quoteVolume), ...]（排序由调用方）。

        同 base 多 quote 在源头择优留量高者（canonical "bn:{base}" 唯一性保证，
        resolve_symbols 无需处理重复）；顺带预热 baseAsset→fapiSymbol 映射缓存
        （get_klines 还原合约用，免重复请求）。
        """
        best = self._join_markets()
        with self._symbol_lock:
            self._base_map = {b: sym for b, (sym, _) in best.items()}
        return [(base, sym, v) for base, (sym, v) in best.items()]

    def get_klines(
        self,
        symbol: str,
        interval: str,
        limit: int,
        end_time: int | None = None,
        interval_ms: int | None = None,
    ) -> list[dict]:
        """拉取 K 线，输出 HL-schema dict（升序）——与 HyperliquidClient 同契约。

        symbol: canonical "bn:TSLA" → 查映射还原 TSLAUSDT（未命中 fallback TSLAUSDT，
                quote=USDT 假设，docstring 声明）；裸 fapiSymbol（"TSLAUSDT"）透传。
        interval_ms: 与 HL 客户端同签名占位——fapi 有原生 limit 语义，无需换算
                （fapi 直接返回最近 limit 根含未收盘那根，与 HL "limit 根" 语义一致）。
        返回: [{"t","o","h","l","c","v"}]（t 为 int ms，价格 str），升序。
        """
        if symbol.startswith(_BN_PREFIX):
            base = symbol.partition(":")[2]
            if not base:
                raise BinanceError(f"非法标的: {symbol!r}")
            coin = self._symbol_map().get(base) or f"{base}{_FALLBACK_QUOTE}"
        else:
            coin = symbol  # 裸 fapiSymbol（如 "TSLAUSDT"）透传
        params: dict = {
            "symbol": coin,
            "interval": interval,
            "limit": limit,
        }
        if end_time is not None:
            params["endTime"] = end_time
        rows = self._get("/fapi/v1/klines", params)
        candles = [
            {"t": int(r[0]), "o": str(r[1]), "h": str(r[2]),
             "l": str(r[3]), "c": str(r[4]), "v": str(r[5])}
            for r in (rows if isinstance(rows, list) else [])
            if isinstance(r, (list, tuple)) and len(r) >= 6
        ]
        candles.sort(key=lambda k: k["t"])  # 防御：确保升序（调用方依赖）
        return candles
