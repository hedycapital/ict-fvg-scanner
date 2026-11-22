"""ICT 流动性雷达 — FVG 缺口 + EQH/EQL 流动性扫荡双检测（Hyperliquid HIP-3）。

扫描 Hyperliquid HIP-3（Trade[XYZ]）30 分钟已收盘 K 线：
  fvg_detector         FVG 缺口形成（FORMATION，仅后台记录）与回补触及（MITIGATION，推送）
  liquidity_detector   EQH/EQL 流动性池扫荡 + 信号蜡烛确认（SWEEP，推送，
                       附 ⚡均线簇共振标注）—— keyshotvv「ICT+PA 流动性策略」移植
通过 Telegram 推送通知。
"""

__version__ = "3.0.0"
