from payment import app


def test_routes_are_listed_on_the_app():
    assert set(app.ROUTES) == {"/health", "/pay/<id>"}


def test_health():
    assert app.ROUTES["/health"]() == "OK"


def test_pay():
    assert app.ROUTES["/pay/<id>"]("7") == {"order": "7"}
