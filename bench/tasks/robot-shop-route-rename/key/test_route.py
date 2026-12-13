from routes import routes


def test_checkout_route_is_the_order_handler():
    methods, calls = routes()["/checkout/<id>"]
    assert methods == ["POST"]
    assert "queueOrder" in calls, "the /checkout/<id> handler no longer queues the order"


def test_old_route_is_gone():
    assert not [r for r in routes() if r.startswith("/pay")]
