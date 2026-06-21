"""No-transaction tests for the Fuji facilitator discovery surface."""

from eth_account import Account
from fastapi.testclient import TestClient

from mandate_gateway.facilitator import FUJI_NETWORK, create_app


def make_client() -> TestClient:
    test_account = Account.create()
    app = create_app(facilitator_private_key=test_account.key.hex())
    return TestClient(app)


def test_health_reports_fuji() -> None:
    response = make_client().get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "network": FUJI_NETWORK}


def test_supported_lists_exact_fuji() -> None:
    response = make_client().get("/supported")

    assert response.status_code == 200
    supported = response.json()
    assert any(
        kind["scheme"] == "exact" and kind["network"] == FUJI_NETWORK
        for kind in supported["kinds"]
    )