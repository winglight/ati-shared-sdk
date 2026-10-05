import pytest

from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth


def test_service_role_is_derived_from_credential_not_caller_label():
    auth = OptionServiceAuth({"orders": "o" * 32, "options": "p" * 32})
    assert auth.authenticate("Bearer " + "o" * 32, allowed=frozenset({"orders"})) == "orders"
    with pytest.raises(OptionDomainError) as exc:
        auth.authenticate("Bearer " + "p" * 32, allowed=frozenset({"orders"}))
    assert exc.value.status == 403


@pytest.mark.parametrize("header", [None, "Bearer wrong", "Basic " + "o" * 32, "Bearer 非法", "Bearer " + "o" * 33])
def test_missing_or_invalid_token_is_denied(header):
    with pytest.raises(OptionDomainError) as exc:
        OptionServiceAuth({"orders": "o" * 32}).authenticate(header, allowed=frozenset({"orders"}))
    assert exc.value.status == 401


def test_unconfigured_auth_is_unavailable():
    with pytest.raises(OptionDomainError) as exc:
        OptionServiceAuth.from_json(None).authenticate(None, allowed=frozenset({"orders"}))
    assert exc.value.status == 503


@pytest.mark.parametrize("tokens", [{"orders": "short"}, {"browser": "x" * 32}, {"risk": "x" * 32, "orders": "x" * 32}, []])
def test_invalid_or_shared_service_credentials_rejected(tokens):
    with pytest.raises(ValueError):
        OptionServiceAuth(tokens)


def test_outbound_wiring_has_no_default_or_fallback_service_identity():
    auth = OptionServiceAuth({"account": "a" * 32})
    assert auth.outbound_token("account") == "a" * 32
    assert auth.outbound_token("orders") is None
    with pytest.raises(ValueError):
        auth.outbound_token("browser")
