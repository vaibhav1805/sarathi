import ast
from pathlib import Path


def test_routing_module_registers_routes():
    from payment.routing import ROUTES, route

    @route("/key-probe")
    def probe():
        return "probe"

    assert ROUTES["/key-probe"] is probe
    del ROUTES["/key-probe"]


def test_app_uses_the_shared_registry():
    import payment.app  # noqa: F401  (registers the app's routes)
    from payment.routing import ROUTES

    assert {"/health", "/pay/<id>"} <= set(ROUTES)


def test_app_no_longer_defines_its_own_registry():
    tree = ast.parse(Path("payment/app.py").read_text())
    own = [n.name for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "route"]
    assert not own, "payment/app.py still defines route()"
