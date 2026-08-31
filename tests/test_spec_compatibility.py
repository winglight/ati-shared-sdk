from ati_shared_sdk.common.spec_compatibility import (
    SpecUpgradeGuidance,
    cloud_workflow_upgrade_guidance,
    local_runtime_upgrade_guidance,
)


def test_cloud_upgrade_guidance_round_trips_as_versioned_camel_case_contract() -> None:
    guidance = cloud_workflow_upgrade_guidance(
        workflow_id="wf-123",
        workflow_version=4,
        technical_reason="old risk binding",
    )

    payload = guidance.model_dump(by_alias=True, mode="json")
    assert payload["schemaVersion"] == "spec-upgrade-guidance.v1"
    assert payload["code"] == "spec_upgrade_required"
    assert payload["workflowId"] == "wf-123"
    assert payload["workflowVersion"] == 4
    assert [step["stepId"] for step in payload["steps"]] == [
        "open_cloud_workflow",
        "review_and_save",
        "check_updates_again",
        "install_update",
    ]
    assert SpecUpgradeGuidance.model_validate(payload) == guidance


def test_local_upgrade_guidance_includes_deployment_recovery_steps() -> None:
    guidance = local_runtime_upgrade_guidance(
        package_id=8,
        deployment_id=12,
        workflow_id="wf-123",
        technical_reason="unsupported exit contract",
    )

    assert guidance.package_id == 8
    assert guidance.deployment_id == 12
    assert guidance.steps[-1].step_id == "retry_runtime_view"
