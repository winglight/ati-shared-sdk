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
