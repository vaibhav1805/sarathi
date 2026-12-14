"""The self-shaping loop: the planner picks the fewest stages, the floor stays, evidence adds stages."""

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from sarathi import scan, stages
from sarathi.backends import FakeBackend
from sarathi.commander import Commander, RunConfig
from sarathi.council import Council, FakeCouncil
from sarathi.store import Store

APPROVE = {"verdict": "approve", "reason": "fine", "findings": [], "add_checks": []}


def sig(prompt, **kw):
    return stages.Signals(prompt=prompt, **kw)


def plan_for(prompt, modes=None, size="auto", **kw):
    s = sig(prompt, **kw)
    return stages.finish(stages.rules_plan(s), s, modes or {}, size)


# --------------------------------------------------------------------------- the planner


def test_a_named_rename_with_callers_gets_the_smallest_loop():
    plan, warns = plan_for("rename payment /pay to /checkout", services=["payment"], callers=2)
    assert plan.kind == "change" and not warns
    assert plan.names() == ["contract", "plan_council", "work", "verify", "change_council", "security"]
    assert plan.plan_seats == ["impact", "security"]  # payment code gets a security seat
    assert plan.change_seats == ["impact"]
    skipped = {c.stage: c.reason for c in plan.skipped}
    assert "explore" in skipped and "design" in skipped


def test_a_trivial_change_skips_the_reviewers_but_keeps_the_floor():
    plan, _ = plan_for("fix the typo in README.md")
    assert plan.names() == ["contract", "work", "verify", "security"]
    assert {c.stage for c in plan.stages if c.source == "floor"} == set(stages.FLOOR)


def test_a_business_request_gets_research_and_design():
    plan, _ = plan_for("Let returning customers get 10% off their cart")
    assert plan.names()[:3] == ["explore", "research", "design"]
    assert "scope" in plan.plan_seats and "scope" in plan.change_seats
    assert stages.looks_business("Let returning customers get 10% off their cart")


def test_a_question_is_answered_with_no_floor():
    plan, _ = plan_for("Which services would break if payment dropped /pay?", services=["payment"], callers=2)
    assert plan.kind == "analysis" and plan.names() == ["explore", "research"]
    assert stages.looks_like_question("How many callers does payment have?")
    assert not stages.looks_like_question("Can you add a /health route?")  # a request phrased as a question


def test_sensitive_words_put_security_on_the_plan_gate_too():
    plan, _ = plan_for("store the session token in an httponly cookie")
    assert "security" in plan.plan_seats and "security" not in plan.change_seats  # the security stage covers changes


def test_flags_turn_stages_off_or_on():
    plan, warns = plan_for(
        "Let returning customers get 10% off their cart", {"design": "off", "research": "always", "explore": "off"}
    )
    assert not plan.has("design") and plan.has("research") and not plan.has("explore")
    assert any(c.stage == "design" and c.source == "flag" for c in plan.skipped)
    plan, _ = plan_for("rename x_y to x_z", {"design": "always"})
    assert plan.has("design")


def test_only_a_person_turns_security_off_and_the_run_says_so():
    plan, warns = plan_for("rename x_y to x_z", {"security": "off"})
    assert not plan.has("security") and plan.has("verify")
    assert warns and "security review is part of the floor" in warns[0]


def test_council_off_drops_both_gates_but_not_security():
    plan, _ = plan_for("rename payment /pay to /checkout", size="off", services=["payment"], callers=2)
    assert not plan.has("plan_council") and not plan.has("change_council") and plan.has("security")


def test_a_model_answer_is_used_and_the_floor_is_added_back():
    s = sig("tidy the checkout code")
    answer = {
        "kind": "change",
        "stages": [{"stage": "design", "reason": "the code has two checkout paths"}, {"stage": "bogus", "reason": "x"}],
        "plan_seats": ["tests"],
        "change_seats": ["security", "tests"],
        "note": "n",
    }
    plan = stages.from_model(answer, s)
    plan, _ = stages.finish(plan, s, {}, "auto")
    assert plan.planner == "model" and plan.has("design") and plan.has("plan_council")
    assert plan.change_seats == ["tests"]  # security is its own stage
    assert set(stages.FLOOR) <= set(plan.names())
    assert stages.from_model({"kind": "maybe"}, s) is None


def test_a_given_contract_is_always_a_change():
    s = sig("What does this do?", given_contract=True)
    assert stages.rules_plan(s).kind == "change"
    assert (
        stages.from_model({"kind": "analysis", "stages": [], "plan_seats": [], "change_seats": [], "note": ""}, s).kind
        == "change"
    )


def test_full_mode_runs_every_stage():
    plan, _ = stages.finish(stages.full_plan(sig("rename x_y")), sig("rename x_y"), {}, "auto")
    assert plan.names() == list(stages.ORDER)


# --------------------------------------------------------------------------- in a run

CONTRACT = {
    "goal": "Rename old_name to new_name",
    "criteria": [
        {
            "id": "renamed",
            "description": "app.py defines new_name",
            "kind": "file_contains",
            "path": "app.py",
            "pattern": r"def new_name\(",
            "blocking": True,
        },
    ],
    "assumptions": ["the discount applies to the cart total"],
}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "app"
    r.mkdir()
    (r / "app.py").write_text("def old_name():\n    return 1\n")
    git = lambda *a: subprocess.run(["git", *a], cwd=r, check=True, capture_output=True)  # noqa: E731
    git("init", "-q", "-b", "main")
    git("-c", "user.name=t", "-c", "user.email=t@t", "add", ".")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return r


def rename(repo: Path, _turn: int) -> None:
    (repo / "app.py").write_text("def new_name():\n    return 1\n")


def rename_with_eval(repo: Path, _turn: int) -> None:
    (repo / "app.py").write_text("def new_name(x='1'):\n    return eval(x)\n")


def _run(repo, tmp_path, prompt, fb, answers=None, size="auto", **cfg):
    store = Store(tmp_path / "s.db")
    council = Council(FakeCouncil(answers or {}), size=size)
    cfg.setdefault("deliver", False)
    cfg.setdefault("explore", False)
    out = Commander(fb, store, RunConfig(**cfg), council=council).run(prompt, repo)
    return out, store, council.backend


def test_a_question_ends_with_an_answer_and_no_change(repo, tmp_path):
    fb = FakeBackend(
        CONTRACT,
        stage_answers={
            "research": [
                {
                    "summary": "s",
                    "requirements": [],
                    "open_questions": [],
                    "answer": "Only app.py defines old_name.",
                    "evidence": ["app.py:1"],
                }
            ]
        },
    )
    out, store, _ = _run(repo, tmp_path, "Where is old_name defined?", fb)
    assert out.status == "answered" and out.answer == "Only app.py defines old_name."
    assert "derive" not in fb.calls and "work" not in fb.calls
    assert [n.kind for n in store.nodes(out.run_id)] == ["context", "loop", "research", "answer", "loop", "retro"]
    assert (repo / "app.py").read_text() == "def old_name():\n    return 1\n"


def test_a_business_request_researches_and_designs_before_the_contract(repo, tmp_path):
    research = {
        "summary": "Returning customers get 10% off.",
        "requirements": ["only for customers with a past order"],
        "open_questions": ["does the discount stack with coupons?"],
        "answer": "",
        "evidence": [],
    }
    design = {
        "approach": "add a discount step in cart.py",
        "files": ["cart.py"],
        "conventions": ["money is in cents (cart.py)"],
        "alternatives": [{"option": "a coupon", "why_not": "customers would have to type it"}],
        "risks": [],
    }
    fb = FakeBackend(CONTRACT, steps=[rename], stage_answers={"research": [research], "design": [design]})
    out, store, fc = _run(repo, tmp_path, "Let returning customers get 10% off their cart", fb)
    assert out.status == "done", out.warnings
    assert fb.calls[:3] == ["research", "design", "derive"]
    seen = fb.context.render()
    assert "only for customers with a past order" in seen and "money is in cents" in seen
    assert "does the discount stack with coupons?" in fb.context.gaps  # the contract must state an assumption
    assert "add a discount step in cart.py" in fb.stage_asked[1][1] or "Returning customers" in fb.stage_asked[1][1]
    keys = [a["key"] for a in fc.asked]
    # research listed requirements, so the finished change is also reviewed against them (the product seat)
    assert keys == ["plan:scope", "change:scope", "change:product", "change:security"]
    assert "Loop for this code change" in fc.asked[0]["brief"]  # the plan gate sees the chosen stages
    product = next(a["brief"] for a in fc.asked if a["key"] == "change:product")
    assert "product requirements" in product and "only for customers with a past order" in product


def test_a_research_gap_without_an_assumption_sends_the_contract_back(repo, tmp_path):
    research = {"summary": "s", "requirements": [], "open_questions": ["which customers count?"], "answer": "", "evidence": []}
    bare = {k: v for k, v in CONTRACT.items() if k != "assumptions"}
    fb = FakeBackend(bare, revisions=[CONTRACT], steps=[rename], stage_answers={"research": [research]})
    out, *_ = _run(repo, tmp_path, "Let returning customers get 10% off their cart", fb, design="off")
    assert out.status == "done" and fb.calls.count("derive") == 2
    assert "which customers count?" in fb.feedback[1]


def test_security_sends_high_findings_back_and_notes_the_rest(repo, tmp_path):
    high = {
        "verdict": "object",
        "reason": "eval on input",
        "add_checks": [],
        "findings": [{"severity": "blocker", "level": "high", "issue": "eval() on a caller's string", "evidence": "app.py:2"}],
    }
    low = {
        "verdict": "approve",
        "reason": "ok",
        "add_checks": [],
        "findings": [{"severity": "note", "level": "low", "issue": "no type hints", "evidence": "app.py:1"}],
    }
    fb = FakeBackend(CONTRACT, steps=[rename_with_eval, rename])
    out, store, fc = _run(repo, tmp_path, "rename old_name to new_name", fb, {"change:security": [high, low]})
    assert out.status == "done" and out.attempts == 2
    assert (repo / "app.py").read_text() == "def new_name():\n    return 1\n"
    replans = [e["message"] for e in store.events(out.run_id) if e["kind"] == "replan"]
    assert "council-security" in replans[0]
    assert out.security_notes == [{"severity": "note", "level": "low", "issue": "no type hints", "evidence": "app.py:1"}]
    body = Commander._pr_body(out.contract, out.report, out.run_id, loop=out.loop, notes=out.security_notes)
    assert "[low] no type hints (app.py:1)" in body and "Loop for this code change" in body
    fx = {e.stage: e for e in out.effects}
    assert fx["security"].changed_outcome is True and fx["security"].ran


def test_medium_findings_never_block(repo, tmp_path):
    medium = {
        "verdict": "object",
        "reason": "r",
        "add_checks": [],
        "findings": [{"severity": "blocker", "level": "medium", "issue": "logs the user id", "evidence": "app.py:2"}],
    }
    fb = FakeBackend(CONTRACT, steps=[rename])
    out, *_ = _run(repo, tmp_path, "rename old_name to new_name", fb, {"change:security": [medium]})
    assert out.status == "done" and out.attempts == 1 and out.security_notes[0]["level"] == "medium"


def test_security_stops_the_run_after_its_rounds(repo, tmp_path):
    high = {
        "verdict": "object",
        "reason": "r",
        "add_checks": [],
        "findings": [{"severity": "blocker", "level": "critical", "issue": "eval on input", "evidence": "app.py:2"}],
    }
    fb = FakeBackend(CONTRACT, steps=[rename_with_eval] * 5)
    out, *_ = _run(
        repo,
        tmp_path,
        "rename old_name to new_name",
        fb,
        {"change:security": [high]},
        stop_on_repeat=False,
        max_attempts=5,
        security_rounds=1,
        design="off",
    )
    assert out.status == "stuck" and any("after 1 round" in w for w in out.warnings)
    assert "eval on input" in out.report.summary()


def test_security_rounds_hold_with_the_default_stuck_stop(repo, tmp_path):
    """The same security finding twice is not a broken check: the default stuck stop leaves it to the rounds."""
    high = {
        "verdict": "object",
        "reason": "r",
        "add_checks": [],
        "findings": [{"severity": "blocker", "level": "critical", "issue": "eval on input", "evidence": "app.py:2"}],
    }
    fb = FakeBackend(CONTRACT, steps=[rename_with_eval] * 5)
    out, *_ = _run(repo, tmp_path, "rename old_name to new_name", fb, {"change:security": [high]}, max_attempts=5, design="off")
    assert out.status == "stuck" and any("after 2 round" in w for w in out.warnings)
    assert not any("same checks failed on two attempts" in w for w in out.warnings)
    assert out.attempts == 3


def test_security_off_is_the_persons_choice(repo, tmp_path):
    fb = FakeBackend(CONTRACT, steps=[rename])
    out, store, fc = _run(repo, tmp_path, "rename old_name to new_name", fb, security="off")
    assert out.status == "done" and not any(a["key"].endswith("security") for a in fc.asked)
    assert any("security review is part of the floor" in w for w in out.warnings)


def test_without_a_council_the_backend_reviews_security(repo, tmp_path):
    fb = FakeBackend(CONTRACT, steps=[rename])
    out = Commander(fb, Store(tmp_path / "s.db"), RunConfig(deliver=False, explore=False)).run(
        "rename old_name to new_name", repo
    )
    assert out.status == "done" and "seat:change:security" in fb.calls


def test_no_budget_runs_every_stage_uncapped(repo, tmp_path):
    fb = FakeBackend(CONTRACT, steps=[rename])
    out, store, _ = _run(repo, tmp_path, "rename old_name to new_name", fb, budget_usd=None)
    assert out.status == "done" and store.run(out.run_id)["budget_usd"] is None
    assert not any("capped at" in w for w in out.warnings)


def test_a_failed_attempt_adds_the_design_stage_once(repo, tmp_path):
    def nothing(repo, _turn):
        pass

    fb = FakeBackend(CONTRACT, steps=[nothing, rename])
    out, store, _ = _run(repo, tmp_path, "rename old_name to new_name", fb, stop_blocks=0)
    assert out.status == "done" and out.attempts == 2 and fb.calls.count("design") == 1
    loop = [n for n in store.nodes(out.run_id) if n.kind == "loop"]
    assert loop[1].title.startswith("Add the design stage: attempt 1 failed")
    assert "Attempt 1 failed these checks" in fb.stage_asked[0][1]
    fx = {e.stage: e for e in out.effects}
    assert fx["design"].changed_outcome is True and fx["verify"].changed_outcome is True
    plan = json.loads(json.dumps(out.loop.to_dict()))
    assert any(c["stage"] == "design" and c["source"] == "escalation" for c in plan["stages"])


def test_callers_found_by_discovery_add_the_impact_seat(minishop, minishop_graph, tmp_path):
    from sarathi.ticket import read
    from test_commander_ticket import ISSUE, WITH_ASSUMPTIONS, rename_everything

    fb = FakeBackend(contract=WITH_ASSUMPTIONS, steps=[rename_everything])
    store = Store(tmp_path / "s.db")
    fc = FakeCouncil({})
    cmd = Commander(fb, store, RunConfig(deliver=False, explore=False), graph=minishop_graph, council=Council(fc))
    out = cmd.run("", minishop, ticket=read(ISSUE))
    assert out.status == "done", out.warnings
    assert "impact" in out.loop.plan_seats


def test_the_record_of_stage_effects_is_on_the_plan_graph(repo, tmp_path):
    fb = FakeBackend(CONTRACT, steps=[rename])
    out, store, _ = _run(repo, tmp_path, "rename old_name to new_name", fb)
    last = [n for n in store.nodes(out.run_id) if n.kind != "retro"][-1]
    assert last.kind == "loop" and last.title == "Record which stages changed the outcome"
    rows = {e["stage"]: e for e in last.detail["effects"]}
    assert rows["security"]["changed_outcome"] is False and rows["verify"]["changed_outcome"] is False


def test_a_model_planner_answer_drives_the_run(repo, tmp_path):
    answer = {
        "kind": "change",
        "stages": [{"stage": "design", "reason": "two ways to do it"}],
        "plan_seats": [],
        "change_seats": [],
        "note": "small rename",
    }
    fb = FakeBackend(CONTRACT, steps=[rename], loop_answer=answer)
    out, *_ = _run(repo, tmp_path, "rename old_name to new_name", fb)
    assert out.loop.planner == "model" and fb.calls[:2] == ["plan_loop", "design"]


# --------------------------------------------------------------------------- scanners


def _tool(bindir: Path, name: str, script: str) -> None:
    p = bindir / name
    p.write_text("#!/bin/sh\n" + script)
    p.chmod(p.stat().st_mode | stat.S_IEXEC)


def test_scanners_that_are_not_installed_are_skipped(repo, monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    assert scan.scan(repo, ["app.py"]).ran == []


def test_gitleaks_output_never_keeps_the_secret(repo, tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    # a fake gitleaks that reports one leak, with the secret, at the --report-path it was given
    _tool(
        bindir,
        "gitleaks",
        'while [ "$1" ]; do case "$1" in --report-path) shift; R="$1";; --source) shift; S="$1";; esac; shift; done\n'
        'printf \'[{"RuleID":"aws-key","File":"%s/app.py","StartLine":2,"Secret":"AKIAREALSECRET","Match":"k=AKIAREALSECRET"}]\''
        ' "$S" > "$R"\n',
    )
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    res = scan.scan(repo, ["app.py"])
    assert res.ran == ["gitleaks"] and res.findings[0].path == "app.py" and res.findings[0].rule == "aws-key"
    assert "AKIAREALSECRET" not in json.dumps(res.to_dict()) + res.render()


def test_semgrep_runs_only_with_the_repos_own_rules(repo, tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _tool(bindir, "semgrep", 'echo "$@" > "$(dirname "$0")/args"; echo \'{"results": []}\'\n')
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    assert scan.scan(repo, ["app.py"]).ran == []
    (repo / ".semgrep.yml").write_text("rules: []\n")
    assert scan.scan(repo, ["app.py"]).ran == ["semgrep"]
    args = (bindir / "args").read_text()
    assert "--metrics off" in args and str(repo / ".semgrep.yml") in args


# --------------------------------------------------------------------------- command line


def test_loop_flags_reach_the_run_config(monkeypatch):
    from sarathi import cli
    from sarathi.commander import RunConfig

    seen = {}

    def grab(args):
        seen.update(cli._context_cfg(args))
        return 0

    for cmd in ("run", "contract"):
        monkeypatch.setattr(cli, f"cmd_{cmd}", grab)
        argv = [cmd, "x", "--loop", "rules", "--design", "off", "--research", "always", "--security", "off"]
        argv += ["--research-web", "--security-rounds", "1", "--no-scanners", "--design-budget", "0.1"]
        assert cli.main(argv) == 0
        cfg = RunConfig(**seen)
        assert (cfg.loop, cfg.design, cfg.research, cfg.security) == ("rules", "off", "always", "off")
        assert cfg.research_web and cfg.security_rounds == 1 and not cfg.scanners and cfg.design_budget_usd == 0.1


def test_a_new_tool_with_web_search_gets_a_prior_art_look(repo, tmp_path):
    research = {
        "summary": "a git tool for concurrent agents",
        "requirements": ["each agent gets its own branch"],
        "open_questions": [],
        "answer": "",
        "evidence": [],
        "prior_art": [{"name": "git worktree", "what": "several checkouts of one repo", "fit": "borrow from it"}],
    }
    fb = FakeBackend(CONTRACT, steps=[rename], stage_answers={"research": [research]})
    prompt = "Build a new CLI tool that lets concurrent agents share one git repo"
    out, store, _ = _run(repo, tmp_path, prompt, fb, research_web=True, design="off")
    assert out.status == "done", out.warnings
    asked = dict(fb.stage_asked)["research"]
    assert stages.PRIOR_ART_ASK in asked
    assert "Prior art (existing tools):" in fb.context.research and "git worktree" in fb.context.research
    research_fx = next(e for e in out.effects if e.stage == "research")
    assert "1 existing tool(s) found" in research_fx.how


def _research(**extra):
    return {
        "summary": "a git tool for concurrent agents",
        "requirements": ["each agent gets its own branch"],
        "open_questions": [],
        "answer": "",
        "evidence": [],
        **extra,
    }


def test_web_search_asks_for_prior_art_however_the_request_is_worded(repo, tmp_path):
    # issue #36: a request that names its tool ("build gitsplit, ...") missed the wording rule and got no look
    art = [{"name": "git worktree", "what": "several checkouts of one repo", "fit": "borrow from it"}]
    fb = FakeBackend(CONTRACT, steps=[rename], stage_answers={"research": [_research(prior_art=art)]})
    prompt = "Build gitsplit, git for concurrent agents"
    assert not stages.looks_new_tool(prompt)
    out, _, _ = _run(repo, tmp_path, prompt, fb, research="always", research_web=True, design="off")
    assert out.status == "done", out.warnings
    assert stages.PRIOR_ART_ASK in dict(fb.stage_asked)["research"]
    assert "git worktree" in fb.context.research
    assert "1 existing tool(s) found" in next(e for e in out.effects if e.stage == "research").how


def test_a_prior_art_search_that_found_nothing_records_why(repo, tmp_path):
    note = "searched for multi-agent git branching tools; none keep a shared integrated ref"
    fb = FakeBackend(CONTRACT, steps=[rename], stage_answers={"research": [_research(prior_art=[], prior_art_note=note)]})
    out, _, _ = _run(repo, tmp_path, "Build gitsplit", fb, research="always", research_web=True, design="off")
    assert "Prior art: none found. " + note in fb.context.research
    assert "no existing tools found" in next(e for e in out.effects if e.stage == "research").how
    assert not any("prior art" in w for w in out.warnings)


def test_a_research_answer_with_no_prior_art_record_is_warned(repo, tmp_path):
    fb = FakeBackend(CONTRACT, steps=[rename], stage_answers={"research": [_research()]})
    out, store, _ = _run(repo, tmp_path, "Build gitsplit", fb, research="always", research_web=True, design="off")
    assert any("recorded neither what it found nor why it found nothing" in w for w in out.warnings)
    assert "no prior-art search recorded" in next(e for e in out.effects if e.stage == "research").how


def test_no_prior_art_ask_without_web_search(repo, tmp_path):
    fb = FakeBackend(CONTRACT, steps=[rename], stage_answers={"research": [_research()]})
    out, _, _ = _run(repo, tmp_path, "Build a new CLI tool for agents", fb, research="always", design="off")
    assert stages.PRIOR_ART_ASK not in dict(fb.stage_asked)["research"]
    assert not any("prior art" in w for w in out.warnings)


def test_no_prior_art_look_without_web_search(repo, tmp_path):
    plan, _ = plan_for("Build a new CLI tool that lets concurrent agents share one git repo")
    skipped = {c.stage: c.reason for c in plan.skipped}
    assert "research" not in plan.names() and "--research-web" in skipped["research"]


def test_research_names_angles_and_a_council_of_experts_answers_them(repo, tmp_path):
    research = {
        "summary": "Returning customers get a discount.",
        "requirements": ["only for customers with a past order"],
        "open_questions": [],
        "answer": "",
        "evidence": ["cart.py:1"],
        "angles": [
            {"angle": "users", "expert": "a retention marketer", "question": "who counts as returning?"},
            {"angle": "risks", "expert": "a fraud analyst", "question": "how could it be abused?"},
        ],
    }
    users = {"summary": "Returning means one paid order.", "requirements": ["show the saving in the cart"],
             "open_questions": ["do refunds count?"], "answer": "", "evidence": []}  # fmt: skip
    risks = {"summary": "Guest checkouts could fake history.", "requirements": ["guests never get it"],
             "open_questions": [], "answer": "", "evidence": []}  # fmt: skip
    fb = FakeBackend(CONTRACT, steps=[rename], stage_answers={"research": [research, users, risks]})
    out, store, fc = _run(repo, tmp_path, "Let returning customers get 10% off their cart", fb, design="off")
    assert out.status == "done", out.warnings
    asks = [ask for stage, ask in fb.stage_asked if stage == "research"]
    assert len(asks) == 3 and "Angle: users" in asks[1] and "You are: a fraud analyst" in asks[2]
    seen = fb.context.render()  # the experts' requirements reach the contract and the worker
    assert "show the saving in the cart" in seen and "guests never get it" in seen
    assert "Expert on risks (a fraud analyst): Guest checkouts could fake history." in seen
    assert "do refunds count?" in fb.context.gaps
    logged = [e["message"] for e in store.events(out.run_id) if e["kind"] == "research"]
    assert logged[0] == "research angles: users, risks" and logged[1].startswith("expert on users (a retention marketer)")
    product = next(a["brief"] for a in fc.asked if a["key"] == "change:product")
    assert "guests never get it" in product  # the product reviewer judges the change against all of them


def test_a_product_objection_sends_the_work_back(repo, tmp_path):
    research = {"summary": "s", "requirements": ["show the saving in the cart"], "open_questions": [], "answer": "",
                "evidence": []}  # fmt: skip
    objects = {"verdict": "object", "reason": "the saving is never shown (cart.py)", "findings": [], "add_checks": []}
    fine = {"verdict": "approve", "reason": "every requirement is met", "findings": [], "add_checks": []}
    fb = FakeBackend(CONTRACT, steps=[rename, rename], stage_answers={"research": [research]})
    out, store, fc = _run(
        repo, tmp_path, "Let returning customers get 10% off their cart", fb,
        answers={"change:product": [objects, fine]}, design="off",
    )  # fmt: skip
    assert out.status == "done", out.warnings
    assert out.attempts == 2  # the objection failed the report, so the worker went again
    assert [a["key"] for a in fc.asked].count("change:product") == 2


def test_the_research_council_merge_drops_repeats_and_caps_what_reaches_the_contract(repo, tmp_path):
    # the Dec 13 gitsplit build: four experts' answers merged into 123 requirements and 68 open points, all of
    # which went into the contract and the plan gate. Repeats are dropped and each list is capped, every
    # expert keeping a fair share; the rest stays in the research record.
    angles = [{"angle": f"a{i}", "expert": f"expert {i}", "question": "?"} for i in range(4)]
    lead = {"summary": "s", "requirements": ["Agents work in parallel", "a submit never loses work"],
            "open_questions": ["which git versions?"], "answer": "", "evidence": [], "angles": angles}  # fmt: skip
    experts = [
        {
            "summary": f"expert {i}",
            "requirements": ["agents  work in parallel.", *[f"requirement {i}-{j}" for j in range(15)]],
            "open_questions": ["Which git versions?", *[f"question {i}-{j}" for j in range(10)]],
            "answer": "",
            "evidence": [],
        }
        for i in range(4)
    ]
    fb = FakeBackend(CONTRACT, steps=[rename], stage_answers={"research": [lead, *experts]})
    out, store, _ = _run(repo, tmp_path, "Build gitsplit, git for concurrent agents", fb, research="always", design="off")
    assert out.status == "done", out.warnings
    seen = fb.context.render()
    reqs = [line for line in fb.context.research.splitlines() if line.startswith("- requirement ")]
    assert len(reqs) == stages.MAX_REQUIREMENTS - 2  # the lead's two first, then the experts in turn
    assert all(f"requirement {i}-0" in seen for i in range(4))  # every expert is heard
    assert fb.context.research.lower().count("agents work in parallel") == 1  # a repeat in other words is dropped
    assert len(fb.context.gaps) <= stages.MAX_OPEN_POINTS
    assert sum("git versions" in g.lower() for g in fb.context.gaps) == 1
    assert any("left out of the contract" in w for w in out.warnings)
    detail = next(n for n in store.nodes(out.run_id) if n.kind == "research").detail
    assert len(detail["requirements"]) + len(detail["more_requirements"]) == 2 + 4 * 15  # nothing is lost


def test_merge_points_takes_sources_in_turn_and_drops_repeats():
    kept, left = stages.merge_points([["A", "b"], ["a.", "c", "d"], ["e"]], cap=3)
    assert kept == ["A", "c", "e"] and left == ["b", "d"]
