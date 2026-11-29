# ATI交易系统 · 共享 SDK

**研究、历史回放与本地执行共用同一套策略语义。**

[English](README.md) · [简体中文](README.zh-CN.md) · [产品网站](https://ati.broyustudio.com/) · [ATI Studio](https://ati.broyustudio.com/strategy-studio) · [视频资源](https://ati.broyustudio.com/resources)

本仓库提供 ATI 的策略契约、指标、工作流执行、风控／退出规则和历史回放的 Python 共享实现。消费者复用这些实现，避免研究与运行系统各自解释策略逻辑。

## 关联项目

| 项目 | 职责 |
| --- | --- |
| [algo-trader](https://github.com/winglight/algo-trader) | 本地策略执行、API、风控和券商集成 |
| [ati-frontend](https://github.com/winglight/ati-frontend) | 本地浏览器控制台 |
| **[ati-shared-sdk](https://github.com/winglight/ati-shared-sdk)** | 共享契约与执行核心，本仓库 |
| [ati-worker-orchestrator](https://github.com/winglight/ati-worker-orchestrator) | Worker、任务分配、租约和 Agent 连接器 |
| [安装器](https://github.com/winglight/algo-trader-ib) | 用户安装及离线工具发行入口 |

## 架构

```mermaid
flowchart TB
    Studio[ATI Studio 研究] --> Core[Shared SDK]
    Runtime[本地策略运行时] --> Core
    Worker[历史任务 Worker] --> Core
    Core --> Contracts[策略与模型契约]
    Core --> Signals[指标、信号与工作流语义]
    Core --> Risk[风控与退出引擎]
    Core --> Replay[历史回放与记账]
```

SDK 负责共享语义；调用方负责调度、凭据、数据访问和权限，Broker Runner 负责实际券商连接。共用代码不代表不同数据、费用假设和执行环境下的结果天然等价。

## 功能范围

| 领域 | 共享实现 | 当前边界 |
| --- | --- | --- |
| 规则策略 | 策略模型、工作流生成／校验、节点、指标与状态 | 消费者必须支持所需数据和节点契约 |
| ML 策略 | 模型包完整性、特征处理、候选过滤、信号评分、目标仓位和已支持模型内核 | 仅限已实现模型／特征契约；本地推理消费者当前接受 SHADOW / PAPER |
| 期权 | 合约／组合契约、估值与敞口计算、模型参考和执行记录 | **实验性：完整期权交易流程尚未全面测试**；计算可用不等于券商执行就绪 |
| 回放与模拟 | 历史执行、风控、退出、记账和证据辅助 | 当前独立离线 CLI 只支持有限单资产／单周期子集，不包含 ML、有状态及外部来源节点 |
| 优化 | 研究消费者复用的特征、回放与评估基础能力 | Studio 负责研究组织及科学验证，SDK 不是独立的托管优化产品 |
| MCP / Agent | 消费者复用的契约与授权相关基础能力 | MCP 服务端位于 Runtime／Studio，本包本身不是无权限限制的交易入口 |

源码公开目标包括可复用执行核心和对外集成契约。**P2 已将平台专属模型路由、内置提示词和 credits 定价移至私有平台。** 公共 wheel／源码包仅暂存本地包、公开 README 与许可证文件，阻止私有平台导入、内部文档及凭据。构建会核对 wheel 和源码归档中的许可证与源码目录一致。Git 历史和公开发布仍需单独验收。

## 开发与验证

需要 Python 3.11+：

```bash
python -m pip install -e ".[test]"
python -m pytest
```

SDK 与 Runtime／Worker 项目通过独立相邻仓库及声明的包或构建上下文集成。消费者不得维护另一份执行算法。共享语义改变时，需要验证 SDK 和受影响的直接消费者。

普通用户通过 [winglight/algo-trader-ib](https://github.com/winglight/algo-trader-ib) 一键安装完整 ATI 交易系统：

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/winglight/algo-trader-ib/main/scripts/install.sh)"
```

macOS、Linux 用户在系统终端执行；Windows 用户在 WSL 的 Linux 终端执行。单独安装 SDK 不会得到完整交易应用、行情订阅或 Studio 服务。

## 体验 ATI Studio

[ATI Studio](https://ati.broyustudio.com/strategy-studio)提供策略设计、Audit、受控实验、稳健性评审和研究证据管理。[产品网站](https://ati.broyustudio.com/)介绍以证据推进的研究流程，[当前套餐](https://ati.broyustudio.com/pricing)说明商业服务权限。

| 官方教程 | 中文 | English |
| --- | --- | --- |
| Studio 入门 | [观看](https://www.youtube.com/watch?v=cq6NVFWaqf8) | [Watch](https://www.youtube.com/watch?v=D6GvucbvlsE) |
| MCP：从灵感到研究证据 | [观看](https://www.youtube.com/watch?v=Ymm1XCHkg1g) | [Watch](https://www.youtube.com/watch?v=BN75Ad_sccQ) |
| 优化前理解 Audit 的 STOP | [观看](https://www.youtube.com/watch?v=m0PF7yp6ho8) | [Watch](https://www.youtube.com/watch?v=M7wuG5fHNFI) |

视频来自[官网资源库](https://ati.broyustudio.com/resources)。安装视频待录制，当前请使用文字安装说明。

## 源码公开与授权

ATI 自有代码已确认的政策是：个人使用本人资金和账户免费，包括交易获利；机构内部生产使用、对外商业服务、白标、嵌入及商业再分发需要单独书面授权。Studio 订阅、软件商用许可和按量资源分别提供权益。

明确适用本许可的 ATI 自有代码遵循 [ATI Source Available License 1.0](LICENSE)，另有[中文说明](LICENSE.zh-CN.md)。这是附带商用限制的**源码开放（source-available）**许可，不是 OSI 批准的开源许可证。完整许可证为正式依据，本文仅作摘要。依赖组件、另行许可的组件和已授权历史版本继续遵循各自适用条款，用户策略和数据仍归用户。商业授权请联系[官方支持](https://ati.broyustudio.com/support)。

## 后续开发计划

- [x] 发布 ATI Source Available License 1.0，并将许可文件纳入 Python 发行包。
- [ ] 完成公共执行核心与私有平台实现分离及发行验证。
- [ ] 加强策略、模型与结果的版本兼容契约。
- [ ] 扩展干净源码环境的回放／模拟及 ML 特征覆盖。
- [ ] 完成期权跨消费者与端到端验证，明确能力矩阵。
- [ ] 扩展因果回放一致性和研究—运行回归覆盖。
- [ ] 补充中英文开发示例及安装、升级视频。

以上为规划方向，不代表已交付或固定日期承诺。历史测试和模型输出不保证交易收益。


## Public package build / 公共组件构建（P2）

```sh
python scripts/build_public_package.py --check-only
python scripts/build_public_package.py --output /tmp/ati-sdk-public-build
# Same builder for the generic connector / 同一工具构建通用连接器：
python scripts/build_public_package.py --project ../ati-worker-orchestrator --output /tmp/ati-worker-public-build
```

Python 3.11+, setuptools >=77.0.3 and wheel must already be installed. These offline commands build a wheel, an sdist and a SHA-256 source/artifact manifest at the declared project version. The output directory must be empty. They never upload, increment a version or publish a Release. Dirty worktrees are explicitly marked as development artifacts. They do not replace an audit of repository history or a complete Runtime image installation.

需预先安装上述本地构建依赖；命令不联网安装依赖、不推送、不发布、不修改版本号。清单记录全部源码／产物哈希以及工作区是否有未提交改动，不能将开发产物冒充已发布版本。
