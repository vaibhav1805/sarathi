from routes import routes


def test_health_and_metrics_routes_stay():
    found = routes()
    assert found["/health"][0] == ["GET"]
    assert found["/metrics"][0] == ["GET"]


def test_one_order_route():
    assert len([r for r, (_, calls) in routes().items() if "queueOrder" in calls]) == 1
