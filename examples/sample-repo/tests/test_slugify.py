from textkit import slugify


def test_basic():
    assert slugify("Hello World") == "hello-world"


def test_punctuation():
    assert slugify("  Ready, set... go!  ") == "ready-set-go"
