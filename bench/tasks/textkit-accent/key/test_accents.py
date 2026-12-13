import unicodedata

from textkit import slugify


def test_the_reported_title():
    assert slugify("Crème Brûlée") == "creme-brulee"


def test_other_latin_accents():
    assert slugify("Ångström über Señor") == "angstrom-uber-senor"


def test_decomposed_input():
    assert slugify(unicodedata.normalize("NFD", "Crème Brûlée")) == "creme-brulee"
