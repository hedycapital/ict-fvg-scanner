# ICT 流动性雷达（FVG 缺口 + EQH/EQL 扫荡）

**Hyperliquid HIP-3 Trade[XYZ]**（美股代币 / 大宗商品 / 外汇永续）+
**Binance TradFi 永续** 双数据源、**1h + 4h 双周期**检测扫描系统：

- **FVG 缺口**（TradingView Pine Script「ICT 大周期缺口雷达」1:1 移植）：
  检测缺口形成（仅后台记录）与**价格回补触及**（推送）
- **流动性扫荡**（keyshotvv「ICT+PA 流动性策略」移植）：检测 **EQH/EQL 流动性池**
  被刺穿收回的扫荡事件（推送），附**信号蜡烛确认**、**⚡均线簇共振**与
  **✅顺日线/⚠️逆日线排列**标注
- **双周期独立检测**：每周期独立游标/窗口/检测，事件合并推送
  （同标的每周期各 1 行代表事件，🕐1h/🕐4h 标注区分）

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
6. **顺大势**：「日线多头排列回调低多、空头排列反弹高空，不左右脑互博」
   → SWEEP 推送附日线 MA20/MA60 排列标注（✅顺日线 / ⚠️逆日线 / ➖缠绕），
   信息给人工决策、**不过滤**——标注是判断依据不是信号规则；
   只做拿掉关键流动性后出现反转迹象的交易，目标位按结构设（趋势单需额外进场条件）

## 数据源与标的宇宙

- **Hyperliquid HIP-3**：`api.hyperliquid.xyz` 公开 info 端点（无需密钥、不按地区封锁），
  canonical 名 `xyz:TSLA`
- **Trade[XYZ]（dex=xyz）**：约 143 个市场——美股代币（TSLA/NVDA/...）、ETF/指数
  （SP500/SOXL/...）、大宗商品（GOLD/SILVER/BRENTOIL/NATGAS/...）、外汇（EUR/GBP/JPY/...）
- **Binance TradFi 永续**：`fapi.binance.com` 公开行情（无需 API Key），
  `exchangeInfo` 过滤 `contractType=='TRADIFI_PERPETUAL'`（约 256 个），
  canonical 名 `bn:TSLA`；klines 12 字段数组 → HL-schema 归一化，下游零感知
- **重叠去重**：同 base（TSLA）只留 HL；`GOLD`（HL）与 `XAUUSD`（BN）命名不同各自保留
- 排除加密货币：两源均为非加密资产永续；主流币不在本系统扫描范围
- **流动性硬门槛 `MIN_VOLUME_USDC` 默认 10000000**（HL 用 USDC 口径 / BN 用 USDT
  口径的 24h quoteVolume，两源独立适用；keyshotvv 纪律：低量小众品种波动失控
  不交易；设 0 = 全市场），`TOP_N` 两源独立截断；白名单 `SYMBOLS` 显式指定时
  不受限（`bn:` 前缀路由 Binance 域，裸名默认 xyz 域）；BN 拉取失败自动降级
  HL-only（第二源不瘫痪主链路）

## TradingView 符号映射（推送链接）

| 标的 | TV 交易所符号 | 推送链接 |
|---|---|---|
| `xyz:TSLA` | `HIP3XYZ:TSLAUSDC.P` | `https://www.tradingview.com/chart/?symbol=HIP3XYZ%3ATSLAUSDC.P` |
| `xyz:GOLD` | `HIP3XYZ:GOLDUSDC.P` | 同规则 |
| `bn:TSLA` | `BINANCE:TSLAUSDT.P` | TV 交易所名 `BINANCE` + quote + `.P` |

HIP-3 规则：`HIP3` + dex 大写 为 TV 交易所名，合约后缀 `USDC.P`。仅 Trade[XYZ] 被 TV 收录。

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
每轮: 双源解析宇宙 → 按标的并发（bn: 前缀路由 Binance，否则 Hyperliquid）
      → 每周期独立 probe/窗口拉数 → FVG + 流动性双检测器重算 → 事件合并（🕐 打标）
      → Telegram 推送（评分/板块/折叠渲染，每标的每周期 1 行代表） → state 落盘
```

- **state.json**（version 4，按周期分桶）保存每标的每周期
  `最后处理K线时间 + 活跃盒子 + 活跃池`——窗口外的"悬空缺口 / 悬空池"
  依赖 state 注入才不漏检（关键设计）
- **标的为任务单元**：任一周期抛异常 → 整标的本轮缺席 → 两周期 state 都不推进
  → 下轮重扫不重复推送（失败隔离 + 先推送后落盘联合保证）
- **pending 摆动点不持久化**：单摆动点（待配对）有效期 = `MAX_POOL_AGE`，
  热启动窗口下限 = `max(MAX_POOL_AGE, MA慢线60) + 5` 保证其必落在重算窗口内，
  配对不漏（自愈式）
- **先推送后落盘**：推送失败 → 非零退出 → 不落盘 → 下轮窗口自动重推（宁重勿漏）
- **冷启动降级**：state 丢失时全量重算但只推最新一根的事件（防历史轰炸）；
  某周期已收盘根数 <3 → 该周期缺席不拖死其他周期
- **已收盘判定**：`开盘时间 + 周期ms <= now` 推导（HL/BN 均无 close_time 字段，
  不猜周期；周期换算统一走 `interval_to_ms`）
- **日线顺大势标注**：仅 pushable 含 SWEEP 的标的惰性拉 `1d`×80 根（每轮通常
  0~5 个请求），以最近一根**已收盘**日线算 MA20/MA60 排列 vs 扫荡预期方向 →
  ✅顺日线 / ⚠️逆日线；相对差 ≤ `MA_CLUSTER_TOLERANCE` 或不足 60 根已收盘日线
  → ➖缠绕（诚实降级）；标注仅 SWEEP 行，MITIGATION 行不标（缺口侧别无交易方向语义）
- **限速自愈**：单标的 429 失败不中断整轮，该标的 state 不推进 → 下轮自动补

## 推送 v4：共振评分 + 状态标签 + 板块联动 + 时效折叠

解决推送刷屏与信号质量混杂：旧事件堆积、单标的几十条刷屏、多空混杂无权重、
看不出区间是否仍可入场。**全部改动在展示层**（models/ranking/notifier 纯函数）——
过滤/折叠/评分只影响"怎么展示"，不影响"是否检测与补账"（宁重勿漏机制零改动）。

### 版式（v6.1：独立雷达 + 冷却 + 共振）

```
📡 ICT 流动性雷达 · 2026-12-14 12:05 (GMT+8) · 3 高优信号
过滤口径：S/A 级 · 顺日线排列 · SWEEP · 可入场（区间内/逼近） · 1H & 4H 独立雷达 [1/1]

🔥 【高优狙击区】（S/A 级 · 顺日线排列）
▸ GOLD 🕐1h 独立狙击 📊TV · 3714（现 3715.8 | +0.0%）
  └ 🔴 扫荡做空 ✅空头排列 ⚡均线簇 | 🟢 区间内 · 12-14 12:00 (5m前) · 🔗 同向高周期共振
▸ GOLD 🕐4h 独立狙击 📊TV · 3714（现 3715.8 | +0.0%）
  └ 🔴 扫荡做空 ✅空头排列 ⚡均线簇 | 🟢 区间内 · 12-14 12:00 (5m前) · 🔗 同向高周期共振
▸ TSLA 🕐4h 独立狙击 📊TV · 354（现 354.2 | +0.1%）
  └ 🔴 扫荡做空 ✅空头排列 | 🟢 区间内 · 12-14 12:00 (5m前)
```

- **独立雷达语义**：1H / 4H 是两套独立触发——1H 出了推 1H、4H 出了推 4H，
  同标的两档都出也各自成立（行标 `🕐{周期} 独立狙击` 单行转发自解释；
  头部口径行弃用"双周期"表述，避免误读为两档同时达标的门槛）。
- **同周期冷却**：同标的同周期冷却窗 = 周期时长 × `PUSH_COOLDOWN_FACTOR`(2)
  （1h→120min / 4h→480min）内不重复占行；冷却游标 `last_pushed_open_utc`
  由 scanner 推送成功后落盘（失败不落 → 下轮重推，宁重勿漏兼容）。
- **同向共振加分**：同标的 1H/4H 双行撞车且方向一致 → 行尾追加
  `🔗 同向高周期共振`（纯加分展示，非门槛；逆日线行被四重门槛拦截，
  异向双行不可能同现）。

分片头部：块1 全头 `[i/N]` 接过滤口径行，续块 `📡 ICT 流动性雷达（续）[i/N]`。
时间格式 `HH:MM (Xm前)` / 跨日 `MM-DD HH:MM (Xh前)`——**⏳ 补推标注退役**
（可展示事件必 ≤12h，`(X前)` 已表达陈旧度，双标注冗余）。

### 100 分共振评分（ranking.py，keyshotvv 方法论 1:1 量化）

| 维度 | 上限 | 细则 |
|---|---|---|
| 基础信号质量 | 40 | ✅顺日线 +20（仅 SWEEP；MITIGATION 无日线语义）/ ⚡均线簇 +10 / SWEEP +10 |
| 跨标的共振 | 40 | 同板块顺向 SWEEP 标的数 ≥2 +20；板块顺向 SWEEP 触发时间极差 ≤30min +10（31~60min +5）；板块广度（顺向 SWEEP 标的占比 ≥50%）+10 |
| 位置与风控 | 20（可负） | 状态 IN_ZONE +12 / NEAR +8 / AWAY −10 / BREAK −10；距参考位 ≤1% +8；\|dev\| > 5% 额外 −10（防极端行情追单） |

分级：**≥80 S / ≥60 A / 其余 B**。共振方向基准 = 当前标的日线排列
（同板块标的日线通常同向）；板块环境对板块内全部事件共享——逆日线 SWEEP
基础分缺 +20 自然沉底，**不折叠不隐藏**，高优区以"分数 ≥60 + ✅顺日线"
双重门槛硬性排除。板块方向统计按**代表事件**计（防单标的刷分）。

### 状态标签（models.zone_status，MITIGATION 区间 / SWEEP 池价两套口径）

| 标签 | MITIGATION（区间 lo~hi） | SWEEP（池价 ref） |
|---|---|---|
| 🟢 区间内 | lo ≤ p ≤ hi | \|p−ref\|/ref ≤ 0.15%（贴池 = 狙击窗） |
| 🟡 逼近 | 区间外距最近边界 ≤ 0.6% | 反向侧 ≤0.3% / 顺向侧 ≤0.6% |
| ⛔ 已失效 | 完整穿破 + 超 0.3% | 反向侧 > 0.3%（扫荡失败） |
| ⚪ 已远离 | 其余 | 顺向侧 > 0.6%（错过最佳盈亏比） |

### 时效折叠与代表事件制

- **时效**：事件距 now > 12h 或现价偏离参考位 > 3% → 陈旧——不详细渲染仅计折叠数；
  头部统计与板块分组均为新鲜口径，全陈旧标的在板块内以 `名称：[折叠 N 条]` 殿后一行
- **代表事件**：每标的取最高分事件为代表（参与高优区/共振统计/板块行），
  其余计入 `[折叠 N 条]`——单标的数十条事件不再刷屏刷分

板块映射（`SECTOR_MAP`）：idx 美股指数 / semis 半导体与存储 / mega 科技巨头与 AI /
commodity 大宗商品 / frontier 韩股加密前沿 / other 兜底（永远排最后）。

## 目录结构

```
ict_scanner/
  models.py            # 数据模型 + 展示层领域语义（ref_price/zone_status/interval_to_ms，无 I/O）
  config.py            # env 加载 + 自解析 .env（TIMEFRAMES 双周期 / BN_API_URL）
  hyperliquid_client.py # HL /info 客户端（candleSnapshot / metaAndAssetCtxs，429 退避）
  binance_client.py    # ★ BN fapi 客户端（TradFi 永续宇宙 + klines HL-schema 归一化）
  fvg_detector.py      # FVG Pine 1:1 移植核心（纯函数）
  liquidity_detector.py # ★ 流动性池 + 扫荡检测（keyshotvv 策略，纯函数；池龄按周期换算）
  ranking.py           # ★ 展示层评分（板块映射/100 分共振评分/时效折叠，纯函数）
  state.py             # state 原子读写（v4：标的×周期分桶；损坏降级冷启动）
  symbols.py           # 双源宇宙合并（HL 优先 + BN 补集去重 / 白名单 / 硬门槛 / 降级）
  notifier.py          # Telegram HTML 推送（双周期代表行 + 🕐 标注 + 分片 × 3 次重试）
  scanner.py           # 编排层（双周期独立游标/窗口 + 日线惰性共享 + DRY_RUN）
  cli.py / cli_verify.py / __main__.py
tests/                 # 90 个单测（FVG / 窗口 / 流动性 / 推送 / BN 客户端 / 宇宙合并 / state v4）
register_task.ps1 / run_scan.bat / run_scan_hidden.vbs   # Windows 任务计划链
```

## 本地运行

```bash
pip install -r requirements.txt

# 1. TV 一致性比对（默认 1h 周期；bn: 前缀自动路由 Binance 数据源）
python -m ict_scanner verify --symbol xyz:TSLA
python -m ict_scanner verify --symbol bn:TSLA --interval 1h --limit 500

# 2. 试运行（不推送不落盘）
DRY_RUN=1 SYMBOLS=xyz:TSLA,bn:XAU python -m ict_scanner scan

# 3. 生产（需先配置 .env，参考 .env.example）
python -m ict_scanner scan

# 4. 全部单测
python -m unittest discover tests -v
```

> 大陆网络调试：在 `.env` 设置 `HTTPS_PROXY=http://127.0.0.1:7897`。

## 全量仪表盘（dashboard.html）

每轮扫描末尾自动生成 `dashboard.html`（与 state.json 同目录），浏览器打开即看、60s 自动刷新。
与 TG 推送互补：**TG 只给 S/A 级四重门槛达标行，仪表盘看全部**——

- 全量标的（含本轮未刷新的 state 静态快照，标"·本轮未刷新"；含已掉出宇宙的残留标的）
- 全部事件（含 B 级/逆日线/已远离/冷却等被 TG 滤除的），每条标注未推送主因 `[B级·52分]` / `[逆日线]` / `[冷却中]` / `[已推送]`
- 评分与 TG 同源（`ranking.score_event`）——仪表盘分数即推送门槛分数，可互证
- v2 监控矩阵：三行降噪卡片（来源徽章 BN 琥珀 / HL 青紫、S/A 左色条）、板块
  手风琴（有信号默认展开）、筛选 chips + 搜索、排序（默认/成交额/信号优先/来源）、
  点击卡片弹详情（全事件表/上次触发/复制代号）
- **断档警示**：>40min 未成功扫描 → 顶栏红色警示（上次成功时点 + 分钟数，
  全天生效——v3 起本机为唯一推送源，无窗口交接）
- 防闪烁：localStorage 上轮快照 diff → 变化卡片 1.2s 边框过渡 + "本轮变动 N 项"
- 头部统计：universe（HL/BN 分布）、触发/S·A 标的数、下轮扫描倒计时 + 进度条、
  暂停/立即刷新控制

## 生产部署：本机 24/7 间歇唤醒（v3，2026-12-15 起 ✅）

> **调度沿革**：v1 昼夜分工（CI 白班 + 本地夜班，2026-12-04~12-14）实测
> GitHub schedule 每天仅 ~1 次成功触发（84 runs 可查）；v2 双保险 cron
> （每 10 分钟 6 槽）push 后 4 个槽位连续零触发——新 cron 注册延迟到 UTC
> 整点挂载 + 高负载丢弃依旧，密化无解。两次实证后 v3 起彻底放弃 schedule，
> 本机 24/7 间歇唤醒为**唯一推送源**（state 单一真相源，零重复推送）。

| 北京时间 | 责任方 | 机制 |
|---|---|---|
| 全天 :05/:35（每 30min） | 本机 `ICT-FVG-Scan` | 单 Once 触发器 + 30min 无限重复 + WakeToRun（白天睡眠中唤醒 ~2min 扫描后回睡）+ StartWhenAvailable（睡眠错过补跑，`--catchup-hours 1` 钳制防积压轰炸） |
| 21:00–08:10 | `ICT-KeepAwake` | WakeToRun 唤醒 + `SetThreadExecutionState` 保活 11h10m（夜班连续跑，兜底过期后自然回睡） |
| 08:00 | `ICT-Sleep` | 用户闲置 ≥10min → 停保活 + 睡眠（进入白天间歇唤醒模式；用户活跃则跳过） |
| GitHub Actions | 退役 | schedule 已删，仅 `workflow_dispatch` 手动诊断（默认 `dry_run=true` 安全跑） |

- **重复触发无害**：热启动 probe 无新 K 线 → 空轮不推送；同周期冷却窗
  （interval×2）内已推事件标"冷却中"。
- **StartBoundary 对齐下一 ：05/:35**：任意时刻重注册天然无断档（无需救援触发器，
  v2 的窗口救援逻辑随昼夜分工一并退役）。
- **dashboard 断档警示**：`dashboard.html` 仅在扫描成功后覆盖写 →
  `generated` 即最近成功扫描时间；>40min 未更新 → 顶栏红色警示（全天生效）。

### 游标衔接（--catchup-hours 1）

停机重启（睡眠唤醒/断电重开）后游标落后超过 1h 时，只从 1h 前扫起，
跳过停机期积压。正常运行 30 分钟间隔 < 1h，钳制永不生效，零影响。

```powershell
# 1. 配置 .env（复制 .env.example 填写 TELEGRAM_* 与 HTTPS_PROXY）
# 2. 注册 24/7 间歇唤醒扫描任务（每 30min :05/:35 + WakeToRun + StartWhenAvailable）
powershell -ExecutionPolicy Bypass -File register_task.ps1
# 3. 注册 21:00 唤醒保活（夜班连续跑） + 08:00 空闲睡眠移交
powershell -ExecutionPolicy Bypass -File register_daynight.ps1

# 管理
Get-ScheduledTask ICT-*                  # 查看任务状态
Enable-ScheduledTask ICT-FVG-Scan        # 启用
Disable-ScheduledTask ICT-FVG-Scan       # 暂停（如重新比对期间）
Start-ScheduledTask ICT-FVG-Scan         # 手动触发
Unregister-ScheduledTask ICT-KeepAwake -Confirm:$false   # 卸载保活任务
Unregister-ScheduledTask ICT-Sleep -Confirm:$false       # 卸载睡眠任务
Unregister-ScheduledTask ICT-FVG-Scan -Confirm:$false    # 卸载扫描任务
```

组成：`register_task.ps1` + `register_daynight.ps1`（注册）→
`keepawake.ps1`（21:00 唤醒保活）/ `sleep.ps1`（08:00 空闲移交）→
`run_scan_hidden.vbs`（无窗口包装）→ `run_scan.bat`（UTF-8 注意：bat 必须
ASCII-only）→ `python -m ict_scanner scan --catchup-hours 1`。

前置检查（一次性）：

1. **允许唤醒计时器**：`powercfg /waketimers`；台式机接电默认允许，笔记本
   电池模式常默认禁用 → 电源选项里为当前计划启用"允许唤醒计时器"
2. **代理软件**：睡眠唤醒进程不重启，代理在线即可；睡眠唤醒（非冷开机），
   代理无需开机自启
3. **全天保持睡眠/休眠，勿手动关机**：WakeToRun 只能唤醒睡眠/休眠，冷关机状态
   唤不醒（若需冷开机改为 BIOS RTC，另行设置）

### CI 诊断说明（schedule 已退役）

Hyperliquid 不按地区封锁——Actions 海外 runner **可直连**（无需代理）。
schedule 两次实证不可用（v1 高负载丢弃 ~1 次/天；v2 双保险 cron 注册延迟
+ 丢弃依旧）后彻底删除，CI 侧 state 缓存随之闲置。诊断用途：
Actions 页手动 **Run workflow**，默认勾 `dry_run=true`（只扫描打印，
不推送不落盘，与本机 state 零冲突）；不勾的真跑仅用于 CI 独立部署场景
（届时应先停用本机 `ICT-FVG-Scan`，否则两侧 state 独立必然重复推送）。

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
| 日线排列标注 | 仅 SWEEP 行标注、不过滤 | 标注是判断依据不是信号规则；逆大势过滤留给人工（与偏离度哲学一致） |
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
- **v3.1（2026-11-30）**：调度本地为主 / CI 手动兜底（workflow 删
  schedule，仅保留 workflow_dispatch）+ 推送附现价偏离度
  （📌现价 = 最新收盘 vs 事件触发边，`+x.x%` 正负号恒显）
- **v3.2（2026-11-30）**：SWEEP 推送附日线排列标注（✅顺日线/⚠️逆日线/➖缠绕）
  ——顺大势纪律落地为决策辅助信息（标注不过滤）；惰性拉 `1d`×80（仅含 SWEEP
  标的，零 SWEEP 轮次零额外请求）；缠绕容差复用 `MA_CLUSTER_TOLERANCE`；
  不足 60 根已收盘日线降级缠绕
- **v4（2026-12-01）**：推送重构——100 分共振评分 + 状态标签 + 板块联动 +
  时效折叠。`ranking.py`（板块映射/评分/时效/代表事件制）+ `models.py`
  （`ref_price`/`ZoneStatus`/`zone_status` 提升为领域语义）+ notifier 纯渲染重写
  （高优狙击区/板块段/`[i/N]` 分片进度/`(Xm前)` 相对时间，⏳ 退役）。
  **检测器/scanner 数据流/state 宁重勿漏机制零改动**；评分阈值均为模块常量
  （有调参需求再暴露 env）
- **v6（2026-12-14，本次）**：Binance TradFi 双数据源 + 1h/4h 双周期——
  1. 新增 `binance_client.py`：fapi TradFi 永续宇宙（`TRADIFI_PERPETUAL` 约 256 个）
     + klines HL-schema 归一化（下游零感知）；canonical 名 `bn:{base}`
  2. 周期 30m → **1h+4h 双周期**：`TIMEFRAMES` 配置；每周期独立游标/窗口/检测，
     事件合并推送（同标的每周期各 1 行代表，🕐 标注区分）
  3. `INTERVAL_MS` 常量 → `interval_to_ms()`；`MAX_POOL_AGE` 保持 bar 语义按周期换算
  4. state 版本 3 → 4（标的×周期分桶嵌套结构，强制冷启动重建）
  5. 推送：事件按周期分组选代表（每标的最多 2 行）；头部口径改"高优信号"（行数）；
     BN 标的链接 → `binance.com/en/futures/{base}USDT` + TV `BINANCE:{base}USDT.P`
  6. 宇宙合并：HL 优先 + BN 按 base 去重补集；BN 拉取失败降级 HL-only；
     `SECTOR_MAP` 预补录 BN 独有 base（贵金属对/FX 对/QQQ/SPY），DRY_RUN dump
     未入典清单辅助人工补典

- **v6.1（2026-12-14，本次）**：推送语义修正——独立雷达 + 冷却 + 共振
  1. 文案：头部 `· 🕐1h/4h 双周期` 退役（易误读为两档同时达标门槛）→
     `· 1H & 4H 独立雷达`；行标改 `🕐{周期} 独立狙击`（独立周期并行监控）
  2. 同周期冷却：同标的同周期冷却窗 = 周期 × `PUSH_COOLDOWN_FACTOR`(2)
     （1h→120min / 4h→480min）内不重复占行；冷却游标 `last_pushed_open_utc`
     入 state 单元（可选字段，无版本升级），scanner 推送成功后写回
  3. 同向共振：同标的 1H/4H 双行同向 → 行尾 `🔗 同向高周期共振` 加分标注
     （非门槛；顺日线门槛保证异向双行不可能同现）
  4. notifier 契约：`build_report` 返回 `(blocks, pushed_refs)`，
     `send_scan_report` 返回 refs 供 scanner 落盘（先推送后落盘兼容）

- **v6.2（2026-12-14，本次）**：本地 24/7 全天接管——CI schedule 退役
  1. 实测 GitHub schedule 每天仅 ~1 次成功触发（其余高负载丢弃/延迟），
     "CI 白班"从未真正运行，白天长期扫描真空
  2. `ICT-FVG-Scan` 窗口 20:05-08:00 → **24/7**（单 Once 触发器 + 30min
     无限重复，StartBoundary 对齐下一 :05/:35，天然无断档，救援触发器退役）
  3. `ICT-Sleep` 退役（不再 08:00 睡眠移交）；`ICT-KeepAwake` 保留
     （夜间电力兜底）；睡眠错过槽位由 StartWhenAvailable + catchup 钳制兜底
  4. workflow 删 schedule，保留 workflow_dispatch 手动诊断兜底

- **v6.3（2026-12-15）**：调度三连跳定稿——本机 24/7 间歇唤醒（v3）
  1. 上午恢复昼夜分工 v2：CI 双保险白班（每 10 分钟 6 槽）+ 本机夜班
  2. push 后 4 个槽位连续零触发（GitHub API 证实 workflow active、远端
     HEAD 正确）→ 新 cron 注册延迟到 UTC 整点 + 高负载丢弃，密化无解，
     schedule 两次实证不可用后彻底放弃
  3. v3 定稿：本机 24/7 间歇唤醒唯一推送源（state 单一真相源，零重复）；
     workflow 删 schedule（dispatch 默认 dry_run=true 安全诊断）；
     dashboard 断档警示改全天生效（无窗口交接语义）

## 扩展点（本期不实现）

- 同板块内标的排序自定义（现统一代表事件评分降序）
- 跨轮评分缓存（每轮现算，纯内存，无需持久化）
- PDH/PDL（前日高/低点）扫荡：`liquidity_detector` 的摆动点框架可复用
- 信号蜡烛饱满度阈值（0.5/0.4/1/3）参数化：现为模块常量，有实盘调参需求再暴露 env
