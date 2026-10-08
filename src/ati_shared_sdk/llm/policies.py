"""Business scenes, stage policies and trusted dispatch context.

Membership belongs to the application. A caller supplies an authoritative
subject using ``llm_routing_context``; prompt variables never set routing policy.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any, Iterator, Mapping, Sequence


@dataclass(frozen=True, slots=True)
class LlmRoutingSubject:
    tenant_id: str
    user_id: str
    membership: str
    is_admin: bool = False
    is_authenticated: bool = True
    is_trial: bool = False

    @property
    def is_free(self) -> bool:
        return not self.is_admin and (not self.is_authenticated or self.is_trial or
                                      self.membership in {"free", "guest", "trial", "trialing"})


_subject: ContextVar[LlmRoutingSubject | None] = ContextVar("llm_routing_subject", default=None)


@contextmanager
def llm_routing_context(subject: LlmRoutingSubject) -> Iterator[None]:
    token = _subject.set(subject)
    try:
        yield
    finally:
        _subject.reset(token)


def current_llm_routing_subject() -> LlmRoutingSubject | None:
    return _subject.get()


@dataclass(frozen=True, slots=True)
class LlmStagePolicy:
    stage_id: str
    name: str
    modules: tuple[str, ...]
    level: str
    capability_group: str = "text"
    preferred_provider_id: str | None = None
    stream: bool | None = None
    thinking: str | None = None
    max_output_tokens: int | None = None
    timeout_seconds: int | None = None

    def __post_init__(self) -> None:
        if self.level not in {"L1", "L2"} or self.capability_group not in {"text", "vision"}:
            raise ValueError("Invalid stage level or capability group")
        if self.stage_id == "prepare" and self.level != "L1":
            raise ValueError("Strategy preparation must use L1")
        if self.thinking not in {None, "default", "enabled", "disabled"}:
            raise ValueError("Invalid stage thinking mode")
        for value in (self.max_output_tokens, self.timeout_seconds):
            if value is not None and (isinstance(value, bool) or value < 1):
                raise ValueError("Stage token and timeout bounds must be positive")

    def to_payload(self) -> dict[str, Any]:
        return {"stageId": self.stage_id, "name": self.name, "modules": list(self.modules),
                "defaultLevel": self.level, "capabilityGroup": self.capability_group,
                "preferredProviderId": self.preferred_provider_id, "stream": self.stream,
                "thinking": self.thinking, "maxOutputTokens": self.max_output_tokens,
                "timeoutSeconds": self.timeout_seconds}


@dataclass(frozen=True, slots=True)
class LlmScenePolicy:
    scene_id: str
    name: str
    stages: tuple[LlmStagePolicy, ...]
    enabled: bool = True

    def to_payload(self) -> dict[str, Any]:
        return {"sceneId": self.scene_id, "name": self.name, "enabled": self.enabled,
                "stages": [stage.to_payload() for stage in self.stages]}


def default_scene_policies() -> tuple[LlmScenePolicy, ...]:
    strategy = LlmScenePolicy("strategy.generate", "策略生成 · Studio / Audit", (
        LlmStagePolicy("prepare", "定义与范围规划", (
            "agents_strategy_studio_v2_intent", "agents_strategy_studio_v2_intent_with_algorithm",
            "strategy_audit_definition_completion", "strategy_audit_scope_planning", "strategy.preparation"), "L1"),
        LlmStagePolicy("generate", "Core Graph 生成", (
            "agents_strategy_studio_v2_workflow_generation", "strategy_audit_workflow_generation",
            "strategy_research_workflow", "strategy.workflow.generate"), "L2"),
    ))
    definitions = (
        ("strategy.revise", "Workflow 修改", "agents_strategy_studio_v2_workflow_revision", "L2"),
        ("strategy.repair", "Workflow 修复", "agents_strategy_studio_v2_workflow_repair", "L2"),
        ("strategy.evaluate", "策略可行性评估", "strategy_research_evaluation", "L1"),
        ("strategy.idea", "Idea 适用性", "strategy_audit_idea_suitability", "L1"),
        ("strategy.branch", "Audit 分支建议", "strategy_audit_branch_selection", "L2"),
        ("backtest.evaluate", "回测评估", "strategy_backtest_evaluation", "L1"),
        ("backtest.optimize", "回测优化", "strategy_backtest_optimization", "L2"),
        ("simulation.evaluate", "模拟评估", "strategy_simulation_evaluation", "L1"),
        ("simulation.optimize", "模拟优化", "strategy_simulation_optimization", "L2"),
        ("research.review", "统一研究阶段评审", "strategy_unified_stage_review", "L1"),
        ("agent.sample", "历史 Agent 信号样本", "strategy_studio_agent_signal_sample", "L2"),
        ("agent.review", "Agent 阶段评审", "strategy_studio_agent_stage_review", "L1"),
        ("research.hosted", "Research V3 Hosted Assessment", "research_v3_hosted_assessment", "L2"),
        ("options.recommend", "期权方案推荐", "studio_options_recommendation", "L2"),
        ("options.review", "期权方案有效性复核", "studio_options_validity_review", "L2"),
        ("ipo.research", "IPO 招股书分析", "strategy_ipo_research", "L2"),
        ("runtime.daily", "Runtime 日报", "strategy_spec_runtime_daily_report", "L1"),
        ("runtime.periodic", "Runtime 周期报告", "strategy_spec_runtime_periodic_report", "L1"),
        ("agent.decision", "本地 Agent 实时决策", "decision.agent_signal", "L2"),
        ("news.sentiment", "新闻情绪", "news-sentiment-default", "L1"),
        ("news.trade", "新闻交易信号", "news-llm-trade-default", "L2"),
        ("trade.audit", "本地交易审计", "audit", "L1"),
        ("image.extract", "图片证据提取", "strategy_image_evidence_extract", "L1"),
    )
    return (strategy, *(LlmScenePolicy(sid, name, (LlmStagePolicy(
        "invoke", name, (module,), level, "vision" if sid == "image.extract" else "text"),))
        for sid, name, module, level in definitions))


@dataclass(frozen=True, slots=True)
class LlmAiPolicy:
    # Existing configuration migrates without silently changing its model.
    routing_enabled: bool = False
    free_members_l1_only: bool = False
    version: int = 1
    scenes: tuple[LlmScenePolicy, ...] = ()

    def __post_init__(self) -> None:
        if self.version < 1:
            raise ValueError("Invalid AI policy version")
        if not self.scenes:
            object.__setattr__(self, "scenes", default_scene_policies())
        ids = [scene.scene_id for scene in self.scenes]
        bindings = [module for scene in self.scenes for stage in scene.stages for module in stage.modules]
        if len(set(ids)) != len(ids) or len(set(bindings)) != len(bindings):
            raise ValueError("Scene IDs and module bindings must be unique")

    def to_payload(self) -> dict[str, Any]:
        return {"routingEnabled": self.routing_enabled, "freeMembersL1Only": self.free_members_l1_only,
                "version": self.version, "scenes": [scene.to_payload() for scene in self.scenes]}

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any] | None) -> LlmAiPolicy:
        if payload is None:
            return cls()
        scenes = []
        for item in payload.get("scenes", []):
            stages = tuple(LlmStagePolicy(
                stage_id=stage["stageId"], name=stage["name"], modules=tuple(stage["modules"]),
                level=stage["defaultLevel"], capability_group=stage.get("capabilityGroup", "text"),
                preferred_provider_id=stage.get("preferredProviderId"), stream=stage.get("stream"),
                thinking=stage.get("thinking"), max_output_tokens=stage.get("maxOutputTokens"),
                timeout_seconds=stage.get("timeoutSeconds"),
            ) for stage in item["stages"])
            if not stages or len({stage.stage_id for stage in stages}) != len(stages):
                raise ValueError("Scene must have unique, nonempty stages")
            scenes.append(LlmScenePolicy(item["sceneId"], item["name"], stages, item.get("enabled", True)))
        return cls(routing_enabled=payload.get("routingEnabled", False),
                   free_members_l1_only=payload.get("freeMembersL1Only", False),
                   version=int(payload.get("version", 1)), scenes=tuple(scenes))

    def resolve(self, module: str, template_id: str | None = None, *, scene_id: str | None = None,
                stage_id: str | None = None) -> tuple[LlmScenePolicy, LlmStagePolicy]:
        binding = template_id if module == "news" else module
        # Existing persisted policies predate scope-only planning. It remains the
        # same preparation stage and must retain its disabled/settings state.
        if (binding == "strategy_audit_scope_planning"
                and not any(binding in stage.modules for scene in self.scenes for stage in scene.stages)):
            binding = "strategy_audit_definition_completion"
        for scene in self.scenes:
            for stage in scene.stages:
                matched = binding in stage.modules
                if scene_id is not None:
                    matched = scene.scene_id == scene_id and stage.stage_id == stage_id and (
                        binding in stage.modules or (module == "news" and scene.scene_id.startswith("news.")))
                if matched:
                    if not scene.enabled:
                        raise ValueError("AI_SCENE_DISABLED")
                    return scene, stage
        raise ValueError("AI_SCENE_UNREGISTERED: " + module)

    def candidates(self, providers: Sequence[Any], module: str, template_id: str | None,
                   subject: LlmRoutingSubject | None, *, scene_id: str | None = None, stage_id: str | None = None) -> tuple[list[Any], LlmScenePolicy, LlmStagePolicy, str]:
        scene, stage = self.resolve(module, template_id, scene_id=scene_id, stage_id=stage_id)
        if self.free_members_l1_only and (subject is None or not subject.membership):
            raise ValueError("AI_SUBJECT_REQUIRED")
        level = "L1" if self.free_members_l1_only and subject and subject.is_free else stage.level
        candidates = [provider for provider in providers if provider.enabled and
                      provider.level == level and provider.capability_group == stage.capability_group]
        candidates.sort(key=lambda provider: (
            provider.provider_id != stage.preferred_provider_id, provider.priority, provider.provider_id))
        if not candidates:
            raise ValueError("AI_LEVEL_UNAVAILABLE: " + level + "/" + stage.capability_group)
        effective = [replace(provider, **{key: value for key, value in {
            "stream": stage.stream, "thinking": stage.thinking,
            "max_output_tokens": stage.max_output_tokens, "timeout_seconds": stage.timeout_seconds,
        }.items() if value is not None}) for provider in candidates]
        return effective, scene, stage, level
