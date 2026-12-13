"""`sarathi bench` on the textkit task: the local sandbox and FakeBackend only (no Docker, no model)."""

import dataclasses
import json
import shutil
from pathlib import Path

import pytest

from sarathi import bench, cli, scorecard
from sarathi.backends import FakeBackend
from sarathi.commander import RunConfig
from sarathi.store import Store

TEXTKIT = bench.SOURCE_ROOT / "bench" / "tasks" / "textkit-accent"


@pytest.fixture
def tasks(tmp_path: Path, monkeypatch) -> Path:
    """A folder of tasks holding a copy of the textkit task, and Sarathi's state in a temp folder."""
    monkeypatch.setenv("SARATHI_HOME", str(tmp_path / "home"))
    root = tmp_path / "tasks"
    shutil.copytree(TEXTKIT, root / "textkit-accent")
    return root


@pytest.fixture
def no_real_model(monkeypatch):
    """Any attempt to build the real backend fails the test."""

    def boom(*a, **k):
        raise AssertionError("ClaudeBackend was built")

    monkeypatch.setattr("sarathi.backends.ClaudeBackend.__init__", boom)


def run_cli(*argv: str) -> int:
    return cli.main(["bench", *argv])


# --------------------------------------------------------------------------- validate


def test_validate_passes_on_the_textkit_key(tasks, no_real_model, capsys):
    assert run_cli("validate", "--tasks", str(tasks), "--sandbox", "local") == 0
    assert "ok   textkit-accent" in capsys.readouterr().out


def test_validate_rejects_a_reference_patch_that_fixes_nothing(tasks, capsys):
    (tasks / "textkit-accent" / "reference.patch").write_text("")
    assert run_cli("validate", "--tasks", str(tasks), "--sandbox", "local") != 0
    assert "reference.patch is empty" in capsys.readouterr().out


def test_validate_rejects_a_key_that_already_passes_at_the_pinned_commit(tasks, tmp_path, capsys):
    # the must_pass test now checks something the pinned commit already does; the reference patch still applies
    (tasks / "textkit-accent" / "key" / "test_accents.py").write_text(
        "from textkit import slugify\n\n\ndef test_plain():\n    assert slugify('Hello World') == 'hello-world'\n"
    )
    task = bench.load_tasks(tasks)[0]
    bad = bench.validate_task(task, bench.Checkouts(tmp_path / "co"), bench.LocalSandbox(), tmp_path / "v")
    assert bad == ["must_pass `accents-transliterated` already passes at the pinned commit, so it does not test the request"]
    assert run_cli("validate", "--tasks", str(tasks), "--sandbox", "local") == 1
    assert "already passes at the pinned commit" in capsys.readouterr().out


def test_validate_rejects_a_fixture_that_moved_from_its_pinned_tree(tasks, capsys):
    yaml_file = tasks / "textkit-accent" / "task.yaml"
    yaml_file.write_text(yaml_file.read_text().replace("13fa702adc9176799911d29dddf57d02068225bb", "f" * 40))
    assert run_cli("validate", "--tasks", str(tasks), "--sandbox", "local") == 1
    assert "changed since the key was written" in capsys.readouterr().out


# --------------------------------------------------------------------------- arms


def test_arms_b_and_c_get_their_runconfig_from_the_run_parser(tmp_path):
    # the ticket's flag lists, word for word
    assert bench.ARMS["a"] is None
    assert " ".join(bench.ARMS["b"]) == (
        "--yes --loop rules --no-explore --research off --design off --council off --security off"
    )
    assert bench.ARMS["c"] == ["--yes"]
    assert bench.ARMS["c-nocouncil"] == ["--yes", "--council", "off"]

    def as_the_cli_would(flags):  # what `sarathi run <flags>` builds
        args = cli.build_parser().parse_args(["run", *flags, "--budget", "2.0", "--repo", str(tmp_path)])
        return args, cli.run_config(args)

    for arm in ("b", "c", "c-nocouncil"):
        args, cfg = bench.arm_args(arm, 2.0, tmp_path)
        want_args, want_cfg = as_the_cli_would(bench.ARMS[arm])
        assert cfg == want_cfg and args.council == want_args.council and args.yes

    args_b, b = bench.arm_args("b", 2.0, tmp_path)
    assert (b.loop, b.explore, b.research, b.design, b.security) == ("rules", False, "off", "off", "off")
    assert args_b.council == "off"

    args_c, c = bench.arm_args("c", 2.0, tmp_path)
    assert c == dataclasses.replace(RunConfig(), budget_usd=2.0)  # today's defaults, with the shared cap
    assert args_c.council == "auto"

    args_n, n = bench.arm_args("c-nocouncil", 2.0, tmp_path)
    assert n == c and args_n.council == "off"  # C, with only the council switched off

    with pytest.raises(bench.BenchError):
        bench.arm_args("a", 2.0, tmp_path)  # arm A has no Sarathi run at all


def test_arm_a_is_work_with_the_task_text_only_and_its_spend_sits_on_an_implement_node(tasks, tmp_path):
    task = bench.load_tasks(tasks)[0]
    repo, _ = bench.Checkouts(tmp_path / "co").fresh(task, tmp_path / "ws")
    briefs = []

    class Spy(FakeBackend):
        def work(self, brief, repo, hooks, budget_usd):
            briefs.append((brief, budget_usd))
            return super().work(brief, repo, hooks, budget_usd)

    backend = Spy(contract={"goal": "never derived"}, steps=[lambda repo, _: (repo / "note.txt").write_text("x")])
    store = Store(tmp_path / "state" / "sarathi.db")
    ran = bench.run_arm("a", task.prompt, None, repo, store, backend, 2.0)

    assert backend.calls == ["work"]  # no contract derived, no review, no verification
    assert briefs == [(task.prompt, 2.0)]  # the task text and the same budget cap, nothing else
    assert ran["status"] == "done" and ran["reported_success"] is True
    nodes = store.nodes(ran["run_id"])
    assert [n.kind for n in nodes] == ["implement"]
    assert nodes[0].cost_usd == pytest.approx(store.run(ran["run_id"])["cost_usd"]) and nodes[0].cost_usd > 0
    card = scorecard.build(store, ran["run_id"])
    assert scorecard.validate(card) == []
    assert card["cost"]["unattributed_usd"] == 0 and card["cost"]["by_stage"] == {"implement": pytest.approx(0.01)}


def test_arm_a_does_not_report_success_when_the_session_errors_or_passes_the_cap(tasks, tmp_path):
    task = bench.load_tasks(tasks)[0]
    repo, _ = bench.Checkouts(tmp_path / "co").fresh(task, tmp_path / "ws")
    store = Store(tmp_path / "state" / "sarathi.db")
    broke = FakeBackend(contract={}, steps=[lambda repo, _: None], cost_per_call=3.0)  # one turn costs more than the cap
    ran = bench.run_arm("a", task.prompt, None, repo, store, broke, 2.0)
    assert ran["status"] == "over_budget" and ran["reported_success"] is False


# --------------------------------------------------------------------------- grading


def test_false_done_is_reported_success_and_a_failing_key():
    assert bench.false_done(True, False) is True
    assert bench.false_done(True, True) is False
    assert bench.false_done(False, False) is False
    assert bench.false_done(False, True) is False


def test_key_commands_run_without_model_credentials(tasks, tmp_path, monkeypatch):
    secrets = (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "CLAUDE_CODE_USE_BEDROCK",
        "AWS_SECRET_ACCESS_KEY",
    )
    for name in secrets:
        monkeypatch.setenv(name, "secret-value")
    monkeypatch.setenv("BENCH_PLAIN_SETTING", "kept")
    task = bench.load_tasks(tasks)[0]
    box = bench.LocalSandbox()
    for name in secrets:
        assert name not in bench.key_env()
        assert box.run(task, tmp_path, f'test -z "${name}"')[0], f"{name} reached a key command"
    assert box.run(task, tmp_path, 'test "$BENCH_PLAIN_SETTING" = kept')[0]  # the check above is not vacuous
    passed, output = box.run(task, tmp_path, "env")
    assert passed and "secret-value" not in output


def test_grade_counts_what_the_key_says(tasks, tmp_path):
    task = bench.load_tasks(tasks)[0]
    co, box = bench.Checkouts(tmp_path / "co"), bench.LocalSandbox()
    right = bench.grade(task, task.reference(), co, box, tmp_path / "g1")
    assert right["resolved"] and (right["missed_requirements"], right["regressions"], right["caller_misses"]) == (0, 0, 0)
    nothing = bench.grade(task, "", co, box, tmp_path / "g2")
    assert not nothing["resolved"] and nothing["missed_requirements"] == 1 and nothing["regressions"] == 0
    breaks = "--- a/textkit/slug.py\n+++ b/textkit/slug.py\n@@ -5,3 +5,3 @@\n"
    breaks += (
        '     text = text.lower()\n     text = re.sub(r"[^a-z0-9]+", "-", text)\n-    return text.strip("-")\n+    return text\n'
    )
    broken = bench.grade(task, breaks, co, box, tmp_path / "g3")
    assert broken["applied"] and broken["regressions"] == 1 and not broken["resolved"]
    garbage = bench.grade(task, "--- a/nope\n+++ b/nope\n@@ -1 +1 @@\n-a\n+b\n", co, box, tmp_path / "g4")
    assert garbage["applied"] is False and not garbage["resolved"]


# --------------------------------------------------------------------------- the dry run, end to end


def test_dry_run_runs_three_arms_grades_them_elsewhere_and_never_shows_them_the_key(
    tasks, tmp_path, monkeypatch, no_real_model, capsys
):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret-value")
    seen: list[tuple[Path, list[str]]] = []  # (workspace, its files) each time the scripted worker takes a turn
    real_backend, real_grade, real_run_arm = bench.scripted_backend, bench.grade, bench.run_arm
    workspaces, graded_in = [], []

    def spying_backend(task):
        backend = real_backend(task)

        def spy(step):
            def turn(repo, i):
                seen.append((repo.resolve(), [str(p.relative_to(repo)) for p in repo.rglob("*") if ".git" not in p.parts]))
                step(repo, i)

            return turn

        backend.steps = [spy(s) for s in backend.steps]
        return backend

    def spying_run_arm(arm, prompt, ticket, repo, *a, **k):
        workspaces.append(repo.resolve())
        return real_run_arm(arm, prompt, ticket, repo, *a, **k)

    def spying_grade(task, patch, checkouts, sandbox, where):
        graded_in.append(where.resolve())
        return real_grade(task, patch, checkouts, sandbox, where)

    monkeypatch.setattr(bench, "scripted_backend", spying_backend)
    monkeypatch.setattr(bench, "run_arm", spying_run_arm)
    monkeypatch.setattr(bench, "grade", spying_grade)

    out = tmp_path / "out"
    code = run_cli("--dry-run", "--tasks", str(tasks), "--arms", "a,b,c", "--sandbox", "local", "--out", str(out))
    table = capsys.readouterr().out
    assert code == 0
    assert "SCRIPTED" in table and "false done" in table
    for title in ("Claude Code alone", "contract + verifier", "full Sarathi (defaults)"):
        assert title in table

    # (1) no arm's workspace ever held the key or the reference patch
    assert len(workspaces) == 3 and seen
    key_files = {p.name for p in (tasks / "textkit-accent" / "key").iterdir()}
    for repo, files in seen:
        assert repo in workspaces
        assert not [f for f in files if f == "key" or f.startswith("key/") or Path(f).name in key_files | {"reference.patch"}]
        assert not any("scripted" in Path(f).parts or Path(f).name == "task.yaml" for f in files)
    # the patch is graded in a second, fresh checkout, never in the arm's workspace
    assert len(graded_in) == 3 and not set(graded_in) & set(workspaces)

    result = json.loads((out / "bench.json").read_text())
    assert result["models"] == "scripted"
    rows = {r["arm"]: r for r in result["runs"]}
    # arm A stops after the scripted first patch, which special-cases one letter: it says done, the key says no
    assert rows["a"]["reported_success"] and not rows["a"]["resolved"] and rows["a"]["false_done"] is True
    assert rows["a"]["missed_requirements"] == 1 and rows["a"]["regressions"] == 0
    # B and C are sent back by their checks until the second patch: done, and the key agrees
    for arm in ("b", "c"):
        assert rows[arm]["reported_success"] and rows[arm]["resolved"] and rows[arm]["false_done"] is False
    for r in rows.values():
        assert r["false_done"] == (r["reported_success"] and not r["resolved"])

    shapes = {}
    for arm in ("a", "b", "c"):
        card = json.loads((out / "textkit-accent" / arm / "scorecard.json").read_text())
        assert scorecard.validate({k: card[k] for k in scorecard.SCHEMA}) == []
        assert abs(card["cost"]["unattributed_usd"]) < 1e-6  # every dollar sits on a plan-graph node
        assert card["bench"]["false_done"] == rows[arm]["false_done"]
        shapes[arm] = set(card["time"]["by_stage"])
    assert shapes["a"] == {"implement"}
    assert "verify" in shapes["b"] and not shapes["b"] & {"security", "council"}
    assert {"verify", "security"} <= shapes["c"]

    # records stay under --out; the task folder is untouched
    assert sorted(p.name for p in (tasks / "textkit-accent").iterdir()) == sorted(p.name for p in TEXTKIT.iterdir())
    assert (out / "textkit-accent" / "a" / "patch.diff").read_text().strip()


def test_a_broken_key_resolves_nothing(tasks, tmp_path, capsys):
    for f in (tasks / "textkit-accent" / "key").glob("*.py"):
        f.write_text(f.read_text() + "\n)))) broken (((\n")
    out = tmp_path / "out"
    assert run_cli("--dry-run", "--tasks", str(tasks), "--arms", "a,b", "--sandbox", "local", "--out", str(out)) == 0
    rows = json.loads((out / "bench.json").read_text())["runs"]
    assert [r["resolved"] for r in rows] == [False, False]  # grades come from running the key
    assert all(r["false_done"] for r in rows)


def test_a_real_run_never_starts_without_its_own_flag(tasks, no_real_model, capsys):
    assert run_cli("--tasks", str(tasks), "--sandbox", "local") == 2  # no mode named: nothing runs
    assert "--real" in capsys.readouterr().err
    assert run_cli("--real", "--tasks", str(tasks), "--sandbox", "local") == 2  # a real arm needs its container
    assert "container" in capsys.readouterr().err
    assert run_cli("arm", "--arm", "a", "--repo", str(tasks), "--record", str(tasks)) == 2  # `arm` alone is not an opt-in
    assert run_cli("--dry-run", "--tasks", str(tasks), "--arms", "z", "--sandbox", "local") == 2


def test_the_container_half_of_a_real_arm_writes_its_result_to_the_record_folder(tasks, tmp_path, monkeypatch):
    """`sarathi bench arm --real` is what runs inside the container. Here the real backend is swapped
    for the scripted one, so this covers the plumbing only; no real-model bench run has happened."""
    task = bench.load_tasks(tasks)[0]
    repo, _ = bench.Checkouts(tmp_path / "co").fresh(task, tmp_path / "ws")
    record = tmp_path / "record"
    record.mkdir()
    (record / "task.json").write_text(json.dumps({"arm": "b", "prompt": task.prompt, "ticket": "", "budget": 2.0}))
    monkeypatch.setattr("sarathi.backends.ClaudeBackend", lambda model=None: bench.scripted_backend(task))
    argv = ["arm", "--real", "--arm", "b", "--repo", str(repo), "--record", str(record), "--budget", "2"]
    assert run_cli(*argv) == 0
    ran = json.loads((record / "arm.json").read_text())
    assert ran["status"] == "done" and ran["reported_success"] is True
    assert scorecard.validate(ran["scorecard"]) == []
    assert not (repo / "key").exists() and (record / "sarathi.db").exists()
