from sarathi import protect
from sarathi.policy import is_protected

PY = """
import pytest


def test_basic():
    assert 1


class TestCart:
    @pytest.mark.slow
    def test_add(self):
        assert 2

    def test_remove(self):
        assert 3
"""

GO = """package cart

func TestAddItem(t *testing.T) {
	if x := "}"; x == "" {
		t.Fatal("no")
	}
}

func TestOther(t *testing.T) {}
"""

JS = """describe('cart', () => {
  it('adds an item', () => {
    expect(add({ a: 1 })).toBe(1);
  });
  test("removes", function () { return 2; });
});
"""

JAVA = """class CartTest {
    @Test
    public void addsItem() {
        assertEquals(1, cart.size());
    }
    private int helper(int x) { return x; }
}
"""


def test_split():
    assert protect.split("tests/t.py") is None
    assert protect.split("tests/t.py::test_a") == ("tests/t.py", ["test_a"])
    assert protect.split("tests/t.py::C::test_a[1-2]") == ("tests/t.py", ["C", "test_a"])


def test_python_nodes():
    assert "assert 1" in protect.extract(PY, "t.py", ["test_basic"])
    add = protect.extract(PY, "t.py", ["TestCart", "test_add"])
    assert add.lstrip().startswith("@pytest.mark.slow") and "assert 2" in add and "assert 3" not in add
    assert protect.extract(PY, "t.py", ["test_add"]) is None  # needs its class
    assert protect.extract(PY, "t.py", ["nope"]) is None


def test_braced_languages():
    go = protect.extract(GO, "c_test.go", ["TestAddItem"])
    assert go.startswith("func TestAddItem") and 't.Fatal("no")' in go and "TestOther" not in go
    js = protect.extract(JS, "c.spec.js", ["adds an item"])
    assert "add({ a: 1 })" in js and "removes" not in js
    assert "return 2" in protect.extract(JS, "c.spec.js", ["removes"])
    java = protect.extract(JAVA, "CartTest.java", ["addsItem"])
    assert "assertEquals" in java and "helper" not in java


def test_snapshot_detects_change_and_removal(tmp_path):
    f = tmp_path / "tests" / "t.py"
    f.parent.mkdir()
    f.write_text(PY)
    before = protect.snapshot(tmp_path, "tests/t.py::TestCart::test_add")
    assert before
    f.write_text(PY + "\n\ndef test_new():\n    pass\n")  # unrelated edit
    assert protect.snapshot(tmp_path, "tests/t.py::TestCart::test_add") == before
    f.write_text(PY.replace("assert 2", "assert True"))
    assert protect.snapshot(tmp_path, "tests/t.py::TestCart::test_add") != before
    f.write_text("")
    assert protect.snapshot(tmp_path, "tests/t.py::TestCart::test_add") is None
    assert protect.snapshot(tmp_path, "../x.py::a") is None


def test_node_entries_leave_file_editable():
    assert not is_protected("tests/t.py", ["tests/t.py::test_basic"])
    assert is_protected("tests/t.py", ["tests/t.py", "tests/t.py::test_basic"])
