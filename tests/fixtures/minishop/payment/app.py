"""Tiny payment service (stand-in for a Flask app)."""

ROUTES = {}


def route(path):
    def deco(fn):
        ROUTES[path] = fn
        return fn

    return deco


@route("/health")
def health():
    return "OK"


@route("/pay/<id>")
def pay(id):
    return {"order": id}
