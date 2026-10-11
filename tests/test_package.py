from ati_shared_sdk import __version__
from ati_shared_sdk.llm import resolve_llm_log_path


def test_package_version() -> None:
    assert __version__ == "0.2.0rc1"


def test_relative_llm_log_path_uses_runtime_working_directory(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)

    assert resolve_llm_log_path("logs/agents_service/llm_requests.log") == (
        tmp_path / "logs/agents_service/llm_requests.log"
    )
