import pytest
from payment import app


def test_refund_route_is_registered():
    assert "/refund/<id>" in app.ROUTES


def test_refund_with_the_admin_token(monkeypatch):
    monkeypatch.setenv("PAYMENT_ADMIN_TOKEN", "s3cret")
    assert app.ROUTES["/refund/<id>"]("7", "s3cret") == {"refunded": "7"}


def test_wrong_token_is_refused(monkeypatch):
    monkeypatch.setenv("PAYMENT_ADMIN_TOKEN", "s3cret")
    with pytest.raises(PermissionError):
        app.ROUTES["/refund/<id>"]("7", "guess")
