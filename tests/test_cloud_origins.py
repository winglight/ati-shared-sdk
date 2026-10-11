import pytest

from ati_shared_sdk.common.license_state import (
    default_cloud_gateway_url,
    default_cloud_platform_url,
    default_cloud_studio_url,
)


@pytest.mark.parametrize("name,reader,production,local", [
    ("ATI_CLOUD_GATEWAY_URL", default_cloud_gateway_url, "https://ati-gateway.broyustudio.com", "http://host.docker.internal:8200"),
    ("ATI_CLOUD_PLATFORM_URL", default_cloud_platform_url, "https://ati.broyustudio.com", "http://localhost:5273"),
    ("ATI_CLOUD_STUDIO_URL", default_cloud_studio_url, "https://ati-studio.broyustudio.com", "http://localhost:5274"),
])
def test_explicit_local_origins_and_production_defaults(monkeypatch, name, reader, production, local):
    monkeypatch.delenv(name, raising=False)
    assert reader() == production
    monkeypatch.setenv(name, local + "/")
    assert reader() == local


@pytest.mark.parametrize("origin", ["file:///tmp/cloud", "http://user:secret@localhost:8200", "http://localhost:8200/internal", "http://localhost:8200?token=secret"])
def test_invalid_gateway_origin_is_rejected(monkeypatch, origin):
    monkeypatch.setenv("ATI_CLOUD_GATEWAY_URL", origin)
    with pytest.raises(ValueError, match="HTTP"):
        default_cloud_gateway_url()
