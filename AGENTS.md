# ATI Shared SDK Agent 说明

本仓库是独立共享 SDK，普通修改直接在当前默认分支完成，不要求新建功能分支，也不执行 Cloud 的“功能分支 → 合并 `main` → 生产发布”工作流。只有用户明确要求时才提交、推送、合并或发布。不得在根项目或 Cloud 中维护硬拷贝。

## 工作区布局

```text
algo-trader-intelligence/
  algo-trader/
  cloud/
  ati-shared-sdk/       # 当前仓库
  algo-trader-ib/
  winglight.github.io/
```

引用关系：

- `../algo-trader/packages/ati-shared-sdk -> ../../ati-shared-sdk`
- `../cloud/packages/ati-shared-sdk -> ../../ati-shared-sdk`
- Docker 构建通过 named context `ati_shared_sdk` 读取当前仓库。
- 容器运行时通常把当前仓库只读挂载到 `/app/packages/ati-shared-sdk`。

不得无故切换到临时分支，也不得把源码复制回两个调用仓库。修改 SDK 后必须同时验证根项目与 Cloud 的直接消费者。

## 开发与验证

- Python：3.11
- 包源码：`src/ati_shared_sdk`
- 测试：`tests`

```bash
pytest
```

## 单一策略运行时

Studio Backtest/Simulation、Report 与 Trading 必须消费本 SDK 的同一套节点、特征、状态机、Risk 和 EE 实现。服务适配层只负责数据获取、上下文绑定、执行/成交和持久化；不得复制算法或另建 Report 风控实现。新增支持能力应更新共享语义/上下文 registry，并验证至少一个真实原图在直接消费者上的信号、状态、风险决策和经济回放。不能只凭节点注册存在就忽略 adapter 缺失的上下文。

状态机使用 canonical 初态与明确、固定、可追溯的源起点；不得滑动 warmup 起点替代连续状态。精确增量必须复用共享 kernel checkpoint，不得截断 EMA/ATR 等递归历史假装等价。部署 SDK digest 需独立核实，源代码共享不代表已部署同版本。
