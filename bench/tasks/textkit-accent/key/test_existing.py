from textkit import slugify


def test_basic():
    assert slugify("Hello World") == "hello-world"


def test_punctuation():
    assert slugify("  Ready, set... go!  ") == "ready-set-go"


def test_digits():
    assert slugify("Top 10 of 2024") == "top-10-of-2024"
