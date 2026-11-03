from ati_shared_sdk import __version__


def test_package_version():
    assert __version__ == "0.2.0rc10"


def test_cloud_llm_is_not_distributed():
    from pathlib import Path
    import ati_shared_sdk

    root = Path(ati_shared_sdk.__file__).parent
    assert not (root / "llm").exists()
    assert not (root / "common/cloud_credit_pricing.py").exists()
