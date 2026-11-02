# ATI Shared SDK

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

The public-source target includes the reusable execution core and external integration contracts. **Platform-specific prompt and billing implementations still require separation before public release.** This repository's current contents must not be described as fully publication-cleared.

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

This is a **source-available** policy with commercial-use restrictions, not unrestricted OSI open source. The definitive root license text remains pending publication; this README does not replace it or grant additional rights. Dependencies and previously licensed versions retain their applicable terms. User strategies and data remain the user's assets. Ask [official support](https://ati.broyustudio.com/support) about commercial licensing.

## Roadmap

- [ ] Complete public execution-core / private platform separation and final licensing.
- [ ] Strengthen versioned strategy, model and result compatibility contracts.
- [ ] Expand clean-source replay / simulation and supported ML feature coverage.
- [ ] Complete options cross-consumer and end-to-end validation with clear capability matrices.
- [ ] Expand causal replay parity and research-to-runtime regression coverage.
- [ ] Publish bilingual developer examples and installation / upgrade recordings.

These are planned directions rather than completed features or delivery-date promises. Historical tests and model outputs do not guarantee trading returns.
