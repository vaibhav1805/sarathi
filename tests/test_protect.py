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


def test_a_python_method_named_with_a_dot_is_found():
    # learnguard names methods as `Class.method`, the way its own parser keys them; pytest node ids use `::`.
    assert protect.split("src/x.py::GateSteps._security") == ("src/x.py", ["GateSteps", "_security"])
    dotted = protect.split("t.py::TestCart.test_add")
    assert protect.extract(PY, "t.py", dotted[1]) == protect.extract(PY, "t.py", ["TestCart", "test_add"])
    # a JS title may hold a dot, so only Python names are split on it
    assert protect.split("web/a.spec.js::adds 1.5 items") == ("web/a.spec.js", ["adds 1.5 items"])


def test_a_missing_protected_entry_is_an_error_not_a_warning(tmp_path):
    import pytest

    from sarathi.contract import GoalContract
    from sarathi.contractsteps import ContractSteps, ProtectedMissing

    (tmp_path / "k.py").write_text("def keep():\n    return 1\n")
    c = GoalContract.model_construct(goal="g", criteria=[], protected_paths=["k.py::keep", "k.py::gone", "k.py::Nope.m"])
    with pytest.raises(ProtectedMissing) as err:
        ContractSteps._add_auto_checks(c, tmp_path, False)
    assert "k.py::gone" in str(err.value) and "k.py::Nope.m" in str(err.value) and "k.py::keep" not in str(err.value)
