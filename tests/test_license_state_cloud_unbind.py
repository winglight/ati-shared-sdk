from ati_shared_sdk.common.license_state import LocalLicenseManager


def test_explicit_cloud_unbind_errors_are_matched_case_insensitively() -> None:
    for detail in (
        'cloud_request_failed:403:{"detail":"environment_inactive"}',
        'cloud_request_failed:404:{"detail":"Lease not found"}',
        'cloud_request_failed:404:{"detail":"environment not found"}',
    ):
        assert LocalLicenseManager._is_explicit_cloud_unbind_error(PermissionError(detail))


def test_unrelated_cloud_authorization_error_is_not_treated_as_unbind() -> None:
    error = PermissionError('cloud_request_failed:403:{"detail":"local_trading_not_licensed"}')

    assert LocalLicenseManager._is_explicit_cloud_unbind_error(error) is False
