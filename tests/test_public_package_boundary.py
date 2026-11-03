import importlib.util
from pathlib import Path
import pytest

spec = importlib.util.spec_from_file_location(
    "public_builder", Path(__file__).parents[1] / "scripts/build_public_package.py"
)
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)


@pytest.mark.parametrize(
    "name,source",
    [
        ("ati_shared_sdk/llm/prompts.py", b"pass"),
        ("ati_shared_sdk/ati_cloud_llm/service.py", b"pass"),
        ("ati_shared_sdk/common/cloud_credit_pricing.py", b"pass"),
        ("ati_shared_sdk/docs/studio.md", b"private"),
        ("ati_shared_sdk/.env", b"token=private"),
        ("../secrets.py", b"pass"),
        ("ati_shared_sdk/key.pem", b"private"),
        ("ati_shared_sdk/service.py", b"from ati_cloud_llm import service"),
        (
            "ati_shared_sdk/service.py",
            b"from ati_shared_sdk.llm.service import _builtin_prompt_templates",
        ),
        ("ati_shared_sdk/service.py", b"import cloud_common.ai_subject"),
        ("ati_shared_sdk/service.py", b'x="-----BEGIN PRIVATE KEY-----"'),
    ],
)
def test_forbidden_package_material_fails_closed(name, source):
    with pytest.raises(ValueError):
        builder.checked_file(name, source)


def test_runtime_contract_and_protocol_are_public():
    builder.checked_file(
        "ati_shared_sdk/common/workflow_runtime/llm_contract.py", b"from pydantic import BaseModel"
    )
    builder.checked_file(
        "ati_shared_sdk/common/options/oauth_scopes.py", b'SCOPES=("local-options:read",)'
    )


def test_real_current_sdk_source_has_no_private_platform_dependency():
    report = builder.check_source(Path(__file__).parents[1])
    assert report["ok"] and report["checkedFiles"] > 100


def test_docker_context_admits_only_package_namespace_not_legacy_runtime_data():
    lines=(Path(__file__).parents[1]/'.dockerignore').read_text().splitlines()
    assert lines[0]=='**' and '!src/ati_shared_sdk/**' in lines
    assert '!src/**' not in lines
