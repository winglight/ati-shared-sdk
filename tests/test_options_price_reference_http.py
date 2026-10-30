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
                             ('REFERENCE_SOURCE_UNCONFIGURED', 503),
                             ('VERSION_CONFLICT', 409)]:
            response = client.get('/error/' + code)
            assert response.status_code == status
            assert response.json()['error']['code'] == code
