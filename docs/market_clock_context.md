# REQ-166：纯行情时钟与账户状态分离

`feature.state_machine` 可显式选择：

```json
{"marketClockContext":{"version":"bar_clock.v1","timezone":"America/New_York"}}
```

提供六个保留字段：`marketLocalDate`、`marketBarStartTime`、`marketBarCloseTime`、`marketTimestampEpoch`、`marketBarEndEpoch`、`marketLocalWeekday`（ISO 1–7）。日期归属起始时刻；UTC 起始时间加固定 TF 得到结束时刻，再分别转换纽约时区，因此 DST 回拨仍有唯一 epoch。Epoch 不截断微秒。

输入必须是显式已闭合的 canonical start-labelled bar，含 aware timestamp、symbol、fixed timeframe。缺闭合标记、naive 时间、矛盾 interval、未知版本/时区或伪造保留字段都拒绝。`availableAt`/revision 元数据原样保留，既有因果截断仍由 FeatureFrame/warmup 调用链负责；此 provider 不读墙上时间、不补交易日或历史仓位。

纯时钟不注入 flat、quantity、pending 或账户快照。保留 `executionPositionContext` 的节点仍需真实执行 provider，不能因选择市场时钟而获准暖身账户状态。市场节点可使用既有 market-only priming；warmup 不运行信号、Risk、EE 或订单评分。每个 checkpoint 绑定 symbol/TF/版本/时区；跨 scope 或旧缺失 scope 必须 replay。非 opt-in 的旧 config hash 不改变。

## 离线验证

- provider/compiler：DST、跨日、weekday、微秒、closed flag、naive、保留名、双 context、checkpoint scope。
- BBE-65/66/68/69 原计划 fixtures：只在测试副本中以 AST 变换五个纯时间 Name。51 个合成观察 RTH 日、缺日及春 DST；保持原 50 日门；比较完整市场依赖闭包与 1024 warmup 分页、逐 bar、JSON checkpoint 恢复。没有市场收益结论。
- 下游 signal metadata 的生产迁移不属于 SDK 自动变更；Cloud 必须定点验证 provider 绑定及授权/CAS，并保留参数、费用、数量和持仓约束。此能力不会自动迁移/运行任何 Study。
- 根项目原始消费者测试 9 通过；1 个旧 `runtimeSpecs.orderSpec` schema 失败在未修改 SDK baseline 同样重现。加纯时钟 opt-in wrapper 后对应 9 项仍通过；未修放宽旧 schema。
- Cloud 直接消费由配套 change 验证；SDK 合并不表示部署或线上验收。
