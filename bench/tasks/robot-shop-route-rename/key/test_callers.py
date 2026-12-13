from pathlib import Path


def check(path):
    text = Path(path).read_text()
    assert "/api/payment/checkout/" in text, f"{path} does not call the new route"
    assert "/api/payment/pay/" not in text, f"{path} still calls the old route"


def test_web():
    check("web/static/js/controller.js")


def test_load_gen():
    check("load-gen/robot-shop.py")
