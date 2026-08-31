"""Stable, user-actionable protocol for Strategy SPEC upgrade failures."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class SpecUpgradeStep(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    step_id: str = Field(alias="stepId")
    title: str
    title_zh: str = Field(alias="titleZh")
    description: str
    description_zh: str = Field(alias="descriptionZh")


class SpecUpgradeGuidance(BaseModel):
    """Versioned error detail shared by Cloud Studio and Local Runtime."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    schema_version: Literal["spec-upgrade-guidance.v1"] = Field(
        default="spec-upgrade-guidance.v1",
        alias="schemaVersion",
    )
    code: Literal["spec_upgrade_required"] = "spec_upgrade_required"
    message: str
    message_zh: str = Field(alias="messageZh")
    retryable: bool = True
    workflow_id: str | None = Field(default=None, alias="workflowId")
    workflow_version: int | None = Field(default=None, alias="workflowVersion")
    package_id: int | None = Field(default=None, alias="packageId")
    deployment_id: int | None = Field(default=None, alias="deploymentId")
    current_contract: str | None = Field(default=None, alias="currentContract")
    required_contract: str | None = Field(default=None, alias="requiredContract")
    technical_reason: str | None = Field(default=None, alias="technicalReason")
    steps: list[SpecUpgradeStep] = Field(min_length=1)


class SpecUpgradeRequiredError(RuntimeError):
    """Carries structured guidance across service and HTTP client boundaries."""

    def __init__(self, guidance: SpecUpgradeGuidance) -> None:
        super().__init__(guidance.message)
        self.guidance = guidance


def cloud_workflow_upgrade_guidance(
    *,
    workflow_id: str,
    workflow_version: int,
    technical_reason: str,
) -> SpecUpgradeGuidance:
    return SpecUpgradeGuidance(
        message=(
            f"Workflow {workflow_id} v{workflow_version} uses an older Strategy SPEC contract "
            "that cannot be exported automatically."
        ),
        messageZh=f"Workflow {workflow_id} v{workflow_version} 使用了无法自动升级的旧版 Strategy SPEC 契约。",
        workflowId=workflow_id,
        workflowVersion=workflow_version,
        currentContract="persisted-workflow-version",
        requiredContract="current-strategy-spec",
        technicalReason=technical_reason,
        steps=[
            SpecUpgradeStep(
                stepId="open_cloud_workflow",
                title="Open the workflow in Cloud Studio",
                titleZh="在 Cloud Studio 打开该 Workflow",
                description=f"Open workflow {workflow_id} and select its latest version.",
                descriptionZh=f"打开 workflow {workflow_id}，并选择最新版本。",
            ),
            SpecUpgradeStep(
                stepId="review_and_save",
                title="Review Runtime Specs and save a new version",
                titleZh="检查 Runtime Specs 并保存新版本",
                description=(
                    "Open the Risk / EE editors, review highlighted compatibility changes, "
                    "then save the workflow to create a contract-compatible version."
                ),
                descriptionZh=(
                    "打开 Risk / EE 编辑器，检查标出的兼容性变更，然后保存 workflow，"
                    "生成符合当前契约的新版本。"
                ),
            ),
            SpecUpgradeStep(
                stepId="check_updates_again",
                title="Check updates again in Local Runtime",
                titleZh="在本地 Runtime 再次检查更新",
                description="Return to /spec-runtime, select the strategy, and click Check Updates again.",
                descriptionZh="返回本地交易系统 /spec-runtime，选择该策略，再次点击 Check Updates。",
            ),
            SpecUpgradeStep(
                stepId="install_update",
                title="Install the compatible version",
                titleZh="安装兼容版本",
                description="When the new version appears, click Update and retry the original operation.",
                descriptionZh="看到新版本后点击 Update，然后重试原操作。",
            ),
        ],
    )


def local_runtime_upgrade_guidance(
    *,
    package_id: int,
    deployment_id: int,
    workflow_id: str | None,
    technical_reason: str,
) -> SpecUpgradeGuidance:
    return SpecUpgradeGuidance(
        message="The installed strategy version uses an older Strategy SPEC contract.",
        messageZh="当前安装的策略版本使用了旧版 Strategy SPEC 契约。",
        workflowId=workflow_id,
        packageId=package_id,
        deploymentId=deployment_id,
        currentContract="installed-strategy-spec",
        requiredContract="current-runtime-spec",
        technicalReason=technical_reason,
        steps=[
            SpecUpgradeStep(
                stepId="check_updates",
                title="Check for a strategy update",
                titleZh="检查策略更新",
                description="On /spec-runtime, select this strategy and click Check Updates.",
                descriptionZh="在 /spec-runtime 选择该策略，然后点击 Check Updates。",
            ),
            SpecUpgradeStep(
                stepId="install_update",
                title="Install the latest compatible version",
                titleZh="安装最新兼容版本",
                description="If an update is available, click Update and wait for the import to finish.",
                descriptionZh="如果发现更新，点击 Update，并等待导入完成。",
            ),
            SpecUpgradeStep(
                stepId="update_deployment",
                title="Point the deployment to the new version",
                titleZh="把 Deployment 切换到新版本",
                description="Edit this deployment, select the newly installed version, and save it.",
                descriptionZh="编辑当前 deployment，选择刚安装的新版本并保存。",
            ),
            SpecUpgradeStep(
                stepId="retry_runtime_view",
                title="Retry the Runtime operation",
                titleZh="重试 Runtime 操作",
                description="Reopen Risk / EE. If no update exists, update and save the workflow in Cloud Studio first.",
                descriptionZh="重新打开 Risk / EE；如果没有可用更新，请先在 Cloud Studio 更新并保存该 workflow。",
            ),
        ],
    )
