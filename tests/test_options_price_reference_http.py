import asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.http_errors import option_error_response


def test_price_feasibility_is_not_service_outage():
    app = FastAPI()
    app.add_exception_handler(OptionDomainError, option_error_response)

    @app.get('/error/{code}')
    def fail(code: str):
        raise OptionDomainError(code, 'test price/reference condition')

    with TestClient(app) as client:
        for code, status in [('PRICE_REFERENCE_UNAVAILABLE', 422),
                             ('REFERENCE_SOURCE_UNAVAILABLE', 503),
                             ('OPTION_MARKET_UNAVAILABLE', 503),
                             ('OPTION_CALENDAR_DATE_UNAVAILABLE', 422),
                             ('OPTION_CALENDAR_TIMEZONE_UNAVAILABLE', 422),
                             ('BROKER_OPTIONS_TRANSPORT_UNAVAILABLE', 503),
                             ('REFERENCE_SOURCE_UNCONFIGURED', 503),
                             ('VERSION_CONFLICT', 409)]:
            response = client.get('/error/' + code)
            assert response.status_code == status
            assert response.json()['error']['code'] == code


def test_options_dependency_incident_keeps_safe_request_correlation(caplog):
    app = FastAPI()
    app.add_exception_handler(OptionDomainError, option_error_response)

    @app.get('/snapshots')
    def snapshots():
        try:
            raise OSError('private transport configuration')
        except OSError as cause:
            raise OptionDomainError('BROKER_OPTIONS_TRANSPORT_UNAVAILABLE', 'Runner unavailable', status=503) from cause

    with TestClient(app) as client:
        response = client.get('/snapshots')
    assert response.status_code == 503
    record = next(row for row in caplog.records if getattr(row, 'event', None) == 'options.dependency_unavailable')
    assert record.error_code == 'BROKER_OPTIONS_TRANSPORT_UNAVAILABLE' and record.cause_type == 'OSError'
    assert record.request_id
    assert 'private transport configuration' not in caplog.text


def test_incident_paths_keep_distinct_audit_categories():
    from ati_shared_sdk.common.audit_middleware import _classify_failure
    assert _classify_failure('infra', 503, '{"detail":{"code":"auth_unavailable"}}') == 'auth_store_unavailable'
    assert _classify_failure('market_data_pipeline', 503, 'Broker contract qualification timed out') == 'broker_qualification_unavailable'
    assert _classify_failure('infra', 503, '{"error":{"code":"BROKER_OPTIONS_TRANSPORT_UNAVAILABLE"}}') == 'broker_options_transport_unavailable'
    assert _classify_failure('infra', 403, '{"detail":{"code":"csrf_rejected"}}') == 'client_error'
