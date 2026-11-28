import importlib.util
from pathlib import Path
import tarfile
import zipfile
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


def test_public_build_preserves_license_texts_in_both_artifacts(tmp_path):
    project = Path(__file__).parents[1]
    output = tmp_path / "artifacts"
    manifest = builder.build(project, output)
    expected = {
        name: (project / name).read_bytes() for name in ("LICENSE", "LICENSE.zh-CN.md")
    }
    assert manifest["licenseExpression"] == "LicenseRef-ATI-Source-Available-1.0"
    wheel = next(output.glob("*.whl"))
    with zipfile.ZipFile(wheel) as archive:
        for name, content in expected.items():
            members = [item for item in archive.namelist() if item.endswith("/licenses/" + name)]
            assert len(members) == 1
            assert archive.read(members[0]) == content
    with tarfile.open(next(output.glob("*.tar.gz"))) as archive:
        for name, content in expected.items():
            members = [item for item in archive.getmembers() if item.name.split("/", 1)[-1] == name]
            assert len(members) == 1
            assert archive.extractfile(members[0]).read() == content

    # An accidentally stripped license must invalidate an otherwise built wheel.
    stripped = tmp_path / "stripped.whl"
    with zipfile.ZipFile(wheel) as original, zipfile.ZipFile(stripped, "w") as altered:
        for item in original.infolist():
            if not item.filename.endswith("/licenses/LICENSE"):
                altered.writestr(item, original.read(item.filename))
    with pytest.raises(ValueError, match="Wheel license file missing or changed"):
        builder.inspect_wheel(stripped, manifest["component"], manifest["version"], expected)
