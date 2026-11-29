# ATI Trading System · Shared SDK

Product names: **ATI Trading System** (English) / **ATI交易系统** (Chinese). Cloud Studio is a separate product: ATI Strategy Studio / ATI策略研究. Local Runtime and SDK identify components.

**One set of strategy semantics for research, replay and local execution.**

[English](README.md) · [简体中文](README.zh-CN.md) · [Product](https://ati.broyustudio.com/) · [ATI Studio](https://ati.broyustudio.com/strategy-studio) · [Resources](https://ati.broyustudio.com/resources)

The common Python implementation behind ATI's strategy contracts, indicators, workflow execution, risk / exit rules and historical replay. Consumers reuse this code so that research and runtime do not silently implement different strategy logic.

## Related projects

| Project | Responsibility |
| --- | --- |
| [algo-trader](https://github.com/winglight/algo-trader) | Local strategy execution, APIs, risk and broker integration |
| [ati-frontend](https://github.com/winglight/ati-frontend) | Local browser console |
| **[ati-shared-sdk](https://github.com/winglight/ati-shared-sdk)** | Shared contracts and execution core; this repository |
| [ati-worker-orchestrator](https://github.com/winglight/ati-worker-orchestrator) | Workers, placement, leases and Agent connectors |
| [Installer](https://github.com/winglight/algo-trader-ib) | Reviewed user installation and offline-tool distribution |

## Architecture

```mermaid
flowchart TB
    Studio[ATI Studio research] --> Core[Shared SDK]
    Runtime[Local strategy runtime] --> Core
    Worker[Historical worker] --> Core
    Core --> Contracts[Strategy and model contracts]
    Core --> Signals[Indicators, signals and workflow semantics]
    Core --> Risk[Risk and exit engines]
    Core --> Replay[Historical replay and accounting]
```

The SDK implements common semantics. Its callers own their task scheduling, credentials, data access and permissions; Broker Runner owns the actual broker connection. Reusing a library does not make different data, cost assumptions or execution environments equivalent.

## Capabilities

| Area | Shared implementation | Current boundary |
| --- | --- | --- |
| Rule strategies | Strategy models, workflow generation / validation, nodes, indicators and state | Consumers must support the required data and node contracts |
| ML strategies | Model-package integrity, feature processing, candidate filtering, signal scoring, target positions and supported model kernels | Implemented model / feature contracts only; the local inference consumer currently admits SHADOW / PAPER |
| Options | Instrument / combination contracts, valuation and exposure calculations, model references and execution records | **Experimental: complete options trading has not been fully tested**; a calculation is not broker execution readiness |
| Replay and simulation | Historical execution, risk, exits, accounting and evidence helpers | Current standalone offline CLI is a restricted single-asset / single-timeframe subset, excluding ML, stateful and external-source nodes |
| Optimization | Common features, replay and evaluation primitives used by research consumers | Studio owns research organization and scientific validation; the SDK is not a standalone hosted optimizer |
| MCP / Agents | Shared contracts and authorization-related primitives for supported consumers | Actual MCP servers live in Runtime / Studio; this package is not an unrestricted trading endpoint |

The public-source target includes the reusable execution core and external integration contracts. **P2 moves platform-specific LLM routing, prompt catalogs and credits pricing into the private platform.** Public wheel/source builds stage only the local package, public READMEs and the license files, and reject private platform imports, internal documentation and credentials. The build verifies that the wheel and source archive contain the same license files as the source checkout. Repository history and publication still require their separate release review.

## Develop and validate

Python 3.11+:

```bash
python -m pip install -e ".[test]"
python -m pytest
```

Use a sibling checkout with the runtime / worker projects and their declared package or build-context integration. Do not maintain hard copies of execution algorithms in consumers. A change to shared semantics requires tests in the SDK and the affected direct consumers.

End users can install the complete ATI trading system through [winglight/algo-trader-ib](https://github.com/winglight/algo-trader-ib):

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/winglight/algo-trader-ib/main/scripts/install.sh)"
```

Run it in a macOS or Linux terminal, or a WSL Linux terminal on Windows. This package alone is not a complete trading application, market-data subscription or Studio deployment.

## Explore ATI Studio

Use [ATI Studio](https://ati.broyustudio.com/strategy-studio) for strategy design, Audit, controlled experiments, robustness review and research evidence. The [product website](https://ati.broyustudio.com/) explains the evidence-first workflow; [current plans](https://ati.broyustudio.com/pricing) describe commercial service access.

| Official tutorial | English | 简体中文 |
| --- | --- | --- |
| Studio introduction | [Watch](https://www.youtube.com/watch?v=D6GvucbvlsE) | [观看](https://www.youtube.com/watch?v=cq6NVFWaqf8) |
| MCP: ideas to research evidence | [Watch](https://www.youtube.com/watch?v=BN75Ad_sccQ) | [观看](https://www.youtube.com/watch?v=Ymm1XCHkg1g) |
| Read an Audit STOP before optimization | [Watch](https://www.youtube.com/watch?v=M7wuG5fHNFI) | [观看](https://www.youtube.com/watch?v=m0PF7yp6ho8) |

Video links come from the [official resource library](https://ati.broyustudio.com/resources). Installation videos are planned and not yet recorded; use the written installation guide.

## Source availability and licensing

ATI's confirmed policy for its own code is free personal use with one's own funds / accounts, including trading profits. Institutional production use and external commercial services, white-label products, embedding or commercial redistribution require separate written authorization. Studio subscriptions are separate from software commercial licenses and metered resources.

ATI-owned code offered under this license is governed by the [ATI Source Available License 1.0](LICENSE), with a [Chinese explanation](LICENSE.zh-CN.md). This is **source-available** with commercial-use restrictions, not an OSI-approved open source license. The complete license controls; this README is a summary. Dependencies, separately licensed components and previously licensed versions retain their applicable terms. User strategies and data remain the user's assets. Ask [official support](https://ati.broyustudio.com/support) about commercial licensing.

## Roadmap

- [x] Publish ATI Source Available License 1.0 and include it in Python distributions.
- [ ] Complete public execution-core / private platform separation and release validation.
- [ ] Strengthen versioned strategy, model and result compatibility contracts.
- [ ] Expand clean-source replay / simulation and supported ML feature coverage.
- [ ] Complete options cross-consumer and end-to-end validation with clear capability matrices.
- [ ] Expand causal replay parity and research-to-runtime regression coverage.
- [ ] Publish bilingual developer examples and installation / upgrade recordings.

These are planned directions rather than completed features or delivery-date promises. Historical tests and model outputs do not guarantee trading returns.


## Public package build / 公共组件构建（P2）

```sh
python scripts/build_public_package.py --check-only
python scripts/build_public_package.py --output /tmp/ati-sdk-public-build
# Same builder for the generic connector / 同一工具构建通用连接器：
python scripts/build_public_package.py --project ../ati-worker-orchestrator --output /tmp/ati-worker-public-build
```

Python 3.11+, setuptools >=77.0.3 and wheel must already be installed. These offline commands build a wheel, an sdist and a SHA-256 source/artifact manifest at the declared project version. The output directory must be empty. They never upload, increment a version or publish a Release. Dirty worktrees are explicitly marked as development artifacts. They do not replace an audit of repository history or a complete Runtime image installation.

需预先安装上述本地构建依赖；命令不联网安装依赖、不推送、不发布、不修改版本号。清单记录全部源码／产物哈希以及工作区是否有未提交改动，不能将开发产物冒充已发布版本。
