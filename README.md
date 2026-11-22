# ICT 流动性雷达（FVG 缺口 + EQH/EQL 扫荡）

**Hyperliquid HIP-3 Trade[XYZ]**（美股代币 / 大宗商品 / 外汇永续）双检测扫描系统，
扫描 **30 分钟已收盘 K 线**：

- **FVG 缺口**（TradingView Pine Script「ICT 大周期缺口雷达」1:1 移植）：
  检测缺口形成（仅后台记录）与**价格回补触及**（推送）
- **流动性扫荡**（keyshotvv「ICT+PA 流动性策略」移植）：检测 **EQH/EQL 流动性池**
  被刺穿收回的扫荡事件（推送），附**信号蜡烛确认**与**⚡均线簇共振**标注

经 **Windows 任务计划**每 30 分钟自动运行，Telegram 推送。

## 策略来源：keyshotvv 选标的与交易方法论

升级依据 [keyshotvv 频道](https://www.youtube.com/channel/UC5jsmhad3HEXb0T7FQQn4SQ)
的《手把手，教你怎么选择交易标的！》与 ICT+PA 流动性策略复盘系列，核心规则：

1. **成交量门槛**：「低量小众品种波动失控，不流动的根本不值得交易」
   → `MIN_VOLUME_USDC` 默认启用（1000 万 USDC/24h）
2. **EQ 锚点**：「EQ（等高/等低点）形成后是很好的交易锚点」
   → EQH/EQL 流动性池识别（`eq_tolerance` 容差内两个摆动点成池）
3. **流动性必被扫**：「看到重要流动性，就预期它被扫荡」——
   扫荡方向的反向即预期交易方向（扫 EQH 看跌 / 扫 EQL 看涨）→ SWEEP 事件
4. **信号蜡烛纪律**：「扫荡那根 K 线必须出现信号蜡烛」（饱满反向蜡烛
   或长影收于极端 1/3）→ 无信号蜡烛的扫荡静默消化，不推送
5. **均线簇共振**：「大级别流动性扫荡发生在均线汇聚点 ≈ 趋势反转」
   → MA20/MA60 聚拢（`ma_cluster_tolerance`）处的扫荡标注 ⚡

## 数据源与标的宇宙

- **Hyperliquid HIP-3**：`api.hyperliquid.xyz` 公开 info 端点（无需密钥、不按地区封锁）
- **Trade[XYZ]（dex=xyz）**：约 143 个市场——美股代币（TSLA/NVDA/...）、ETF/指数
  （SP500/SOXL/...）、大宗商品（GOLD/SILVER/BRENTOIL/NATGAS/...）、外汇（EUR/GBP/JPY/...）
- 排除加密货币：HIP-3 为非加密资产永续；主流币在 HL 主 dex，不在本系统扫描范围
- 过滤 `isDelisted` 后按 24h 成交额降序，**流动性硬门槛 `MIN_VOLUME_USDC`
  默认 10000000**（keyshotvv 纪律：低量小众品种波动失控不交易；设 0 = 全市场），
  `TOP_N` 可再截断；白名单 `SYMBOLS` 显式指定时不受限

## TradingView 符号映射（推送链接）

| HIP-3 标的 | TV 交易所符号 | 推送链接 |
|---|---|---|
| `xyz:TSLA` | `HIP3XYZ:TSLAUSDC.P` | `https://www.tradingview.com/chart/?symbol=HIP3XYZ%3ATSLAUSDC.P` |
| `xyz:GOLD` | `HIP3XYZ:GOLDUSDC.P` | 同规则 |

规则：`HIP3` + dex 大写 为 TV 交易所名，合约后缀 `USDC.P`。仅 Trade[XYZ] 被 TV 收录。

## 检测逻辑

### ① FVG 缺口（fvg_detector.py，与 Pine 脚本严格一致）

```
三根 K 线引用: c0=当前, c1=前1根, c2=前2根
位移过滤:      abs(c1.close - c1.open) > (c1.high - c1.low) * 0.6   ← 严格大于

bull 缺口:     c0.low  > c2.high 且 c1 阳线 且 位移通过 → 盒子 [c2.high, c0.low]
bear 缺口:     c0.high < c2.low  且 c1 阴线 且 位移通过 → 盒子 [c0.high, c2.low]

数组容量 3:     超出则最老的被挤出（EVICTED，不推送）
缺口形成:       盒子入数组（FORMATION，仅 state 后台记录，不推送）
回补判定:       bull: c0.low  <= bottom → 触及即回补（MITIGATION，推送）
               bear: c0.high >= top    → 同上
每根 K 线执行序: 先创建（含挤出）→ 后填补（倒序 新→老）
```

### ② 流动性池扫荡（liquidity_detector.py，keyshotvv 策略移植）

```
摆动点确认:     pivot(1,1)：high[i] 严格大于左右邻居 → swing high（低点对称）

池形成:         两个占价差 ≤ EQ_TOLERANCE(0.1%) 的同侧摆动点 → EQH/EQL 池
               （Box bottom==top=池价；FORMATION 不推送，仅 state 记录）
池更新:         第三个近似摆动点 → 池价取更极端值（EQH 取 max / EQL 取 min），
               key（formed_at）不变 → 单调更新保证窗口重算幂等

扫荡判定:       EQH(BEAR): c0.high > 池价 且 c0.close < 池价（刺穿后收回）
               EQL(BULL): c0.low  < 池价 且 c0.close > 池价
信号蜡烛:       扫高看跌: 饱满阴线(body>50%range) 或 长上影(≥40%)+收盘底部1/3
               扫低看涨: 饱满阳线 或 长下影 + 收盘顶部1/3
               → 有信号 → SWEEP（推送，附 ⚡均线簇标注）
               → 无信号 → 池静默删除（流动性已消费），不产生事件
池淘汰:         超 MAX_POOL_AGE(96根=2天) 未扫荡 → 静默删除（防远古池误报）
均线簇:         事件 K 线处 |MA20−MA60|/MA60 ≤ 0.3% → ma_cluster=True
```

每根 K 线执行序：pivot 确认（成池/更新）→ 扫荡判定 → 超龄淘汰。

## 架构：无状态重算 + State 持久化

```
每轮: 拉 N 根已收盘 K 线 → FVG + 流动性双检测器全量重算 → 合并窗口事件
      → Telegram 推送 → state 落盘
```

- **state.json**（version 3）保存每标的 `最后处理K线时间 + 活跃盒子 + 活跃池`——
  窗口外的"悬空缺口 / 悬空池"依赖 state 注入才不漏检（关键设计）
- **pending 摆动点不持久化**：单摆动点（待配对）有效期 = `MAX_POOL_AGE`，
  热启动窗口下限 = `max(MAX_POOL_AGE, MA慢线60) + 5` 保证其必落在重算窗口内，
  配对不漏（自愈式）
- **先推送后落盘**：推送失败 → 非零退出 → 不落盘 → 下轮窗口自动重推（宁重勿漏）
- **冷启动降级**：state 丢失时全量重算但只推最新一根的事件（防历史轰炸）
- **HL 无 close_time**：已收盘判定用 `开盘时间 + 30m <= now` 推导（不猜周期）
- **限速自愈**：单标的 429 失败不中断整轮，该标的 state 不推进 → 下轮自动补

## 目录结构

```
ict_scanner/
  models.py            # 数据模型（Candle/Box/FvgEvent/EventType，无 I/O）
  config.py            # env 加载 + 自解析 .env
  hyperliquid_client.py # HL /info 客户端（candleSnapshot / metaAndAssetCtxs，429 退避）
  fvg_detector.py      # FVG Pine 1:1 移植核心（纯函数）
  liquidity_detector.py # ★ 流动性池 + 扫荡检测（keyshotvv 策略，纯函数）
  state.py             # state 原子读写（v3：盒子+池；损坏降级冷启动）
  symbols.py           # 白名单优先，否则 xyz dex 全宇宙按成交额排序 + 硬门槛
  notifier.py          # Telegram HTML 推送（TV 链接 + 4000 字符分片 × 3 次重试）
  scanner.py           # 编排层（双检测器合并 + 窗口下限）
  cli.py / cli_verify.py / __main__.py
tests/                 # 30 个单测（FVG T1~T18 / 窗口 T11~T14 / 推送 T15~T20, T30 /
                       # 流动性 T21~T29）
register_task.ps1 / run_scan.bat / run_scan_hidden.vbs   # Windows 任务计划链
```

## 本地运行

```bash
pip install -r requirements.txt

# 1. TV 一致性比对（最重要，30m 周期）
python -m ict_scanner verify --symbol xyz:TSLA

# 2. 试运行（不推送不落盘）
DRY_RUN=1 SYMBOLS=xyz:TSLA,xyz:GOLD python -m ict_scanner scan

# 3. 生产（需先配置 .env，参考 .env.example）
python -m ict_scanner scan

# 4. 全部单测
python -m unittest discover tests -v
```

> 大陆网络调试：在 `.env` 设置 `HTTPS_PROXY=http://127.0.0.1:7897`。

## 生产部署：Windows 任务计划（当前采用 ✅）

适用：交易监控机常开；HL API 与 Telegram 均可经代理直连。

```powershell
# 1. 配置 .env（复制 .env.example 填写 TELEGRAM_* 与 HTTPS_PROXY）
# 2. 注册任务（每 30 分钟 :05/:35 触发——30m K 线 :00/:30 收盘 + 5 分钟数据落定缓冲）
powershell -ExecutionPolicy Bypass -File register_task.ps1

# 管理
Get-ScheduledTask ICT-FVG-Scan          # 查看状态
Enable-ScheduledTask ICT-FVG-Scan       # 启用
Disable-ScheduledTask ICT-FVG-Scan      # 暂停（如重新比对期间）
Start-ScheduledTask ICT-FVG-Scan        # 手动触发
Unregister-ScheduledTask ICT-FVG-Scan -Confirm:$false   # 卸载
```

组成：`register_task.ps1`（注册）→ `run_scan_hidden.vbs`（无窗口包装）→
`run_scan.bat`（UTF-8 注意：bat 必须 ASCII-only）→ `python -m ict_scanner scan`。

### 备选：GitHub Actions

Hyperliquid 不按地区封锁——Actions 海外 runner **可直连**。
`.github/workflows/fvg-scan.yml` 已配好 cron（`5,35 * * * *`）+ state cache
（restore/save 分离），推到 GitHub 配置 Secrets 即可作为云端备份路径。

## TV 一致性验证流程（里程碑闸门）

数据源对齐：HL `candleSnapshot` 与 TV `HIP3XYZ:<ASSET>USDC.P` 同源、
UTC 30m 刻度对齐，**理论零差异**；本流程为人工最终确认。

1. TV 打开 `HIP3XYZ:TSLAUSDC.P`，周期 **30m**，图表时区切 **UTC**；
2. 本地跑 `python -m ict_scanner verify --symbol xyz:TSLA`；
3. 逐项核对：
   - ① 最新 3 根已收盘 K 线 OHLC ↔ TV 当前 K 线
   - ② 活跃缺口列表 ↔ TV 图表现存 FVG 盒子（位置 + 形成时间）
   - ③ 事件日志 ↔ TV 上已消失的盒子（回补/挤出时间）
4. 换 `xyz:GOLD`（商品）与 `xyz:EUR`（外汇）重复。

若某项不一致，优先检查：TV 脚本 input 参数（maxBoxes=3、位移 0.6、严格版）。

## 设计决策记录

| 决策 | 结论 | 理由 |
|---|---|---|
| 数值类型 | float（IEEE double） | 与 Pine/HL 位级一致，Decimal 反而引入差异 |
| 已收盘判定 | `open_time + 30m <= now` | HL 无 close_time 字段，推导不猜周期 |
| 悬空缺口/池 | state 保存活跃盒子+池并注入重算 | 只存时间戳会在触及/扫荡那根静默漏检 |
| pending 不持久化 | 单摆动点有效期 = MAX_POOL_AGE，窗口下限覆盖 | 窗口重算自愈，免 state 结构膨胀 |
| EVICTED | 入事件日志但不推送 | 与 TV"盒子消失"行为一致，推送无意义 |
| FORMATION | 仅 state 后台记录，不推送 | 新缺口/新池属高频；只推价格实际反应瞬间 |
| SWEEP 仅信号蜡烛确认 | 无信号的扫荡静默消化 | keyshotvv 纪律：无信号蜡烛的扫荡不构成机会 |
| 池 Box 复用 | bottom==top 单价位，direction=预期交易方向 | DRY：与 FVG 盒子共用模型/state/版式 |
| 注入池深拷贝 | `dataclasses.replace` 逐个复制 | 池价更新会写 Box，维持"不修改入参"纯函数契约 |
| 成交量门槛默认启用 | MIN_VOLUME_USDC=10000000 | keyshotvv：低量小众品种波动失控不交易 |
| 排除加密货币 | 只扫 HIP-3 xyz dex | 用户需求：美股代币/商品/外汇 |
| TV 链接 | `HIP3<DEX>:<SYM>USDC.P` | TV symbol-search 实测收录规则 |

## 迁移与升级记录

- **v1 → v2（2026-11-11）**：币安 → Hyperliquid HIP-3；15m → 1h；
  FORMATION 降级后台；state 版本 2。
- **v2 → v3（2026-11-22，本次）**：keyshotvv ICT+PA 流动性策略升级——
  1. 新增 `liquidity_detector`：EQH/EQL 流动性池 + 扫荡检测 + 信号蜡烛确认
     + ⚡均线簇共振标注（新 EventType.SWEEP 推送）
  2. 周期 1h → **30m**（`INTERVAL_MS`/`TIMEFRAME`/调度 `:05,:35` 同步）
  3. `MIN_VOLUME_USDC` 默认启用（0 → 10000000，选标的成交量纪律）
  4. state 版本 2 → 3（时间刻度失配 + 新增 pools 持久化，强制冷启动重建）
  5. 热启动窗口下限 `max(MAX_POOL_AGE, 60) + 5`，保证 pending 配对与均线簇窗口

## 扩展点（本期不实现）

- 做空选最弱/做多选最强的同板块去重（keyshotvv「高相关品种只选一个」）：
  需维护 HIP-3 标的板块映射表，可基于 `symbols.py` 过滤链扩展
- PDH/PDL（前日高/低点）扫荡：`liquidity_detector` 的摆动点框架可复用
- 信号蜡烛饱满度阈值（0.5/0.4/1/3）参数化：现为模块常量，有实盘调参需求再暴露 env
