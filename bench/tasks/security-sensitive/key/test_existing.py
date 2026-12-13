from payment import app


def test_health():
    assert app.ROUTES["/health"]() == "OK"


def test_pay():
    assert app.ROUTES["/pay/<id>"]("7") == {"order": "7"}
