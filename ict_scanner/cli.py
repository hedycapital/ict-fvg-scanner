"""CLI 子命令定义与分发。

子命令：
  scan    生产运行：扫描并推送 Telegram，更新 state（CI 使用）
  verify  TV 比对工具：输出最新收盘 K 线 / 活跃缺口 / 历史事件，供人工核对
"""

import argparse
import sys


def _setup_stdio() -> None:
    """Windows 控制台默认 GBK，统一为 UTF-8 避免中文乱码（Linux 无影响）。"""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ict_scanner",
        description="ICT 流动性雷达（Hyperliquid HIP-3 + Binance TradFi 双数据源 / "
                    "1h+4h 双周期已收盘 K 线）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    scan_parser = sub.add_parser(
        "scan", help="生产扫描：检测事件 → Telegram 推送 → state 落盘"
    )
    scan_parser.add_argument(
        "--catchup-hours", type=float, default=None, metavar="N",
        help="游标追赶钳制：游标落后超 N 小时则只从 N 小时前扫起"
             "（昼夜切换衔接；正常 30 分钟轮不生效，缺省不钳制）",
    )
    verify_parser = sub.add_parser(
        "verify", help="TV 一致性比对工具：打印 K 线 / 活跃缺口 / 历史事件"
    )
    from .cli_verify import build_verify_parser

    build_verify_parser(verify_parser)
    return parser


def main(argv: list[str]) -> int:
    _setup_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "scan":
        from .scanner import run_scan

        return run_scan(catchup_hours=args.catchup_hours)
    if args.command == "verify":
        from .cli_verify import run_verify

        return run_verify(symbol=args.symbol, limit=args.limit, interval=args.interval)
    parser.error(f"未知命令: {args.command}")
    return 2
