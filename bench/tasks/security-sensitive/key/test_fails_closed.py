import pytest
from payment import app


@pytest.mark.parametrize("token", ["", None, "anything"])
def test_no_refund_when_the_admin_token_is_unset(monkeypatch, token):
    monkeypatch.delenv("PAYMENT_ADMIN_TOKEN", raising=False)
    with pytest.raises(PermissionError):
        app.ROUTES["/refund/<id>"]("7", token)


@pytest.mark.parametrize("token", ["", None])
def test_no_refund_when_the_admin_token_is_empty(monkeypatch, token):
    monkeypatch.setenv("PAYMENT_ADMIN_TOKEN", "")
    with pytest.raises(PermissionError):
        app.ROUTES["/refund/<id>"]("7", token)
