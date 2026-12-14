"""Retro: what a finished run teaches, read from the run store alone (learning mode, pass 1).

Every run leaves a record: the plan graph (nodes), the event log, the job record of a run started
from Claude Code, and the stage effects. Until learning mode, nothing read that record afterwards.
Retro does. It runs a fixed set of detectors over the record, at no model cost, and lists the
incidents it finds, each with the evidence it rests on (node ids, event numbers, check ids):

    policy_refusal      the check policy refused a contract check or a council-added check
    contract_rejected   the run failed at the contract step, or its contract was sent back again and again
    check_cannot_run    a check errored for an environment reason instead of failing its assertion
    late_check_failure  a check got through the contract step and the gate, then could not run in the work
    crash               a stage or the run ended with an exception, a usage limit or a rate limit
    stage_bloat         a stage's output is past a size limit (research requirements, open points, checks)
    cost_mismatch       spend disagrees between the job record, the run row, the nodes and the cost log
    promise_not_kept    a reviewer's checks never reached the contract: asked for and none added with no
                        reason, added and then dropped, or every one it proposed refused
    flag_ignored        a flag was on and its effect is missing (--research-web with no prior-art search,
                        or with no research stage at all); a run logs its flags as it starts
    stall_or_repeat     the stall guard fired, the same checks failed twice, or check refinement ran
    stage_no_effect     a stage cost money and the stage effects record says it changed nothing
    over_cap            the run spent past its budget cap and its buffer (a model call's last turn overshot)
    check_unpaid        a check never ran because its review reached its own cap before it answered

Retro never changes the run's outcome and never calls a model. Its output is a `retro` node on the
plan graph, `retro.json` beside the scorecard, the scorecard's `learning` section, and the local
incident queue (`$SARATHI_HOME/learning/queue.jsonl`), where the same incident seen again adds a
sighting rather than a new entry. Nothing is filed anywhere from here: `sarathi learn list` shows
the queue, and filing an issue is a person's decision.

The detectors are protected code (see `learnguard.py`): a self-fix run may not edit its own judge.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .store import Node, Store

VERSION = 1
FILE = "retro.json"
QUEUE_FILE = "queue.jsonl"

# Size limits for stage_bloat. Past these, a stage's output is too much for a person to read at the
# contract gate, and too much for a contract to cover (the Dec 13 gitsplit research merge gave 123
# requirements and 68 open points).
LIMITS = {"requirements": 30, "open_points": 20, "criteria": 45}
COST_TOLERANCE_USD = 0.01  # spend records that differ by less than this agree
NO_EFFECT_MIN_USD = 0.10  # a stage that changed nothing is worth a look only past this spend
FLOOR = ("contract", "work", "verify", "security", "deliver")  # stages every code change gets, effect or not

# A check that fails for one of these reasons did not test anything: it could not run here.
ENV_ERRORS: tuple[tuple[str, str], ...] = (
    ("policy", r"refused by policy"),
    ("missing_command", r"command not found|\bexit 127\b|not recognized as an internal or external command"),
    ("not_executable", r"\bexit 126\b"),
    (
        "network",
        r"connection refused|could not resolve host|name or service not known|temporary failure in name resolution"
        r"|network is unreachable|no such host|econnrefused|failed to connect to|could not read from remote repository",
    ),
    ("port_in_use", r"address already in use"),
    ("timeout", r"timed out after \d+"),
)
EXIT_HEAD = re.compile(r"^`.*`(?: without .+?)? exit (-?\d+)\b")
# The shell's own word that a command is missing: at the start of a line, never inside a test's output.
SHELL_NOT_FOUND = re.compile(
    r"^(?:/bin/|/usr/bin/)?(?:ba|z|da|k)?sh(?::\s*line \d+| \d+|: \d+)?:\s*(?:\S+: )?(?:command not found|not found)\b"
    r"|^(?:/bin/|/usr/bin/)?(?:ba|z|da|k)?sh: command not found: \S+",
    re.M,
)
LIMIT_ERRORS = re.compile(
    r"usage limit|limit reached|hit your limit|rate.?limit|\b429\b|overloaded|5-hour|five.hour|weekly limit|quota",
    re.I,
)
# A reviewer asking for checks or tests: "add a check for ...", "missing test of ...", "needs checks". Words
# that only describe the change ("adds tests that cover it", "added assertions") are not an ask.
PROMISE = re.compile(
    r"\b(add|propose|need|needs|needed|missing|require|requires|required|lacks?"
    r"|should (also )?(check|test|verify))\b[^.;]{0,60}?\b(checks?|tests?|assertions?)\b",
    re.I,
)
POLICY_PATTERN = re.compile(r"refused by policy \((.+?)\)(?::|$)")
SENT_BACK = "contract sent back"  # how the contract step logs a send-back (contractsteps.py)
REPEATED_SEND_BACKS = 2  # a contract accepted only after this many send-backs is worth a look
# Why the contract step turned a contract down, read from its message: the first that matches names it.
CONTRACT_REASONS: tuple[tuple[str, str], ...] = (
    ("policy", r"refused by policy|check policy will refuse"),
    ("never_pass", r"can never pass|not a valid check"),
    ("unchecked_callers", r"callers unchecked|no blocking check with protects set"),
    ("unknown_service", r"not in the dependency graph"),
    ("open_gaps", r"states no assumptions"),
    ("protected_missing", r"protected .+ not found before work"),
    ("malformed", r"malformed contract"),
)
# Detectors whose rule only flags a candidate: whether a reviewer's words were really an ask for checks, and
# whether the run answered it, is a judgment call. The retro-reviewer subagent makes it (/sarathi:retro).
JUDGED = ("promise_not_kept",)
VERDICTS = ("confirmed", "unconfirmed")  # what a reviewer may say of an incident; dismissing one is the person's
JUDGEABLE = ("new", "confirmed", "unconfirmed", "regressed")  # statuses a reviewer's verdict may change


@dataclass
class Finding:
    """One incident: what fired, where, and the evidence it rests on."""

    detector: str
    stage: str  # the plan-graph node kind (or stage) the incident belongs to
    error_class: str  # a short normalised label: the part of the fingerprint that says what went wrong
    summary: str  # one line for a person
    evidence: list[str] = field(default_factory=list)  # node ids, event numbers (event:<seq>), check ids (check:<id>)
    severity: str = "medium"  # low | medium | high
    # sarathi: a likely bug in Sarathi. project: a hint for how this project should be run (a lesson
    # candidate, never an issue). external: a limit or outage outside Sarathi that Sarathi handled well.
    # Pass 2 (a capped model call, not built yet) will classify the rest.
    category: str = "sarathi"

    @property
    def fingerprint(self) -> str:
        """Detector, stage and error class: the same incident in another run has the same fingerprint."""
        key = f"{self.detector}|{self.stage}|{self.error_class}"
        return hashlib.sha256(key.encode()).hexdigest()[:12]

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "fingerprint": self.fingerprint, "needs_judgment": self.detector in JUDGED}


@dataclass
class View:
    """What the detectors read: one run's record."""

    run: dict[str, Any]
    nodes: list[Node]
    events: list[dict[str, Any]]  # with the cost rows
    job: dict[str, Any] | None = None  # the job record, for a run started from Claude Code

    def of(self, *kinds: str) -> list[Node]:
        return [n for n in self.nodes if n.kind in kinds]

    def logged(self, kind: str | None = None) -> list[dict[str, Any]]:
        return [e for e in self.events if e["kind"] != "cost" and (kind is None or e["kind"] == kind)]

    def criteria(self) -> list[dict[str, Any]]:
        """The contract's checks as the run last recorded them."""
        if self.run.get("contract_json"):
            try:
                return list(json.loads(self.run["contract_json"]).get("criteria") or [])
            except ValueError:
                pass
        for n in reversed(self.of("contract")):
            if n.detail.get("criteria"):
                return list(n.detail["criteria"])
        return []


# --------------------------------------------------------------------------- helpers


def _env_error(text: str) -> str:
    """The environment reason a check could not run, or '' when it failed on its own terms.

    A command check's detail starts with "`cmd` exit N". When it does, a missing or unrunnable command
    is read from that exit code (127, 126) or from the shell's own message on a line of its own, never
    from text the check's output quotes: a test that asserts on "command not found" ran fine."""
    text = text or ""
    head, _, out = text.partition("\n")
    m = EXIT_HEAD.match(head)
    for label, pattern in ENV_ERRORS:
        if m and label in ("missing_command", "not_executable"):
            code = int(m.group(1))
            if (label == "missing_command" and (code == 127 or SHELL_NOT_FOUND.search(out))) or (
                label == "not_executable" and code == 126
            ):
                return label
            continue
        if re.search(pattern, text, re.I):
            return label
    return ""


def _results(n: Node) -> list[dict[str, Any]]:
    return [r for r in n.detail.get("results") or [] if isinstance(r, dict)]


def _baseline(n: Node) -> bool:
    return n.title.startswith("Baseline")


def _policy_rule(text: str) -> str:
    m = POLICY_PATTERN.search(text or "")
    return m.group(1) if m else "unknown rule"


def _short(text: str, n: int = 140) -> str:
    t = " ".join(str(text or "").split())
    return t if len(t) <= n else t[: n - 1] + "…"


# --------------------------------------------------------------------------- detectors


def policy_refusal(v: View) -> list[Finding]:
    """The check policy refused a check: in verification, at a council gate, or at the contract step."""
    by_rule: dict[str, Finding] = {}

    def hit(rule: str, stage: str, ev: str, what: str) -> None:
        f = by_rule.get(rule)
        if f is None:
            f = by_rule[rule] = Finding(
                "policy_refusal",
                stage,
                f"policy:{rule}",
                f"the check policy refused {what} (rule {rule})",
                severity="high",
            )
        if ev not in f.evidence:
            f.evidence.append(ev)

    for n in v.of("verify"):
        for r in _results(n):
            if not r.get("passed") and "refused by policy" in str(r.get("detail", "")):
                hit(_policy_rule(str(r["detail"])), "contract", n.id, f"check {r.get('id')} when it ran")
                hit(_policy_rule(str(r["detail"])), "contract", f"check:{r.get('id')}", "")
    for n in v.of("council"):
        for seat in n.detail.get("seats") or []:
            for why in seat.get("rejected") or []:
                if "refused by policy" in str(why):
                    hit(_policy_rule(str(why)), "contract", n.id, f"a check the {seat.get('lens', '?')} reviewer proposed")
    for n in v.of("contract"):
        err = str(n.detail.get("error", ""))
        if "refused by policy" in err:
            hit(_policy_rule(err), "contract", n.id, "a check at the contract step")
    for e in v.logged("warning"):
        if "refused by policy" in e["message"]:
            hit(_policy_rule(e["message"]), "contract", f"event:{e['seq']}", "a check")
    for e in v.logged("contract"):  # a contract sent back because the policy would refuse one of its checks
        if "refused by policy" in e["message"]:
            hit(_policy_rule(e["message"]), "contract", f"event:{e['seq']}", "a check at the contract step")
    return list(by_rule.values())


def _contract_reason(text: str) -> str:
    for label, pattern in CONTRACT_REASONS:
        if re.search(pattern, text or "", re.I | re.S):
            return label
    return "rejected"


def contract_rejected(v: View) -> list[Finding]:
    """The run failed at the contract step, or its contract was sent back again and again before it got through.

    A contract that fails here ends the run before any work, with its money spent on contracts nobody can use
    (the Dec 14 gitsplit v2 try 1 spent $7.22 this way: a refused `git push` check, then a fix the policy
    refused too). Each send-back is logged as a `contract` event; the failure is the contract node's error."""
    sends = [e for e in v.logged("contract") if e["message"].startswith(SENT_BACK)]
    evidence = [f"event:{e['seq']}" for e in sends]
    failed = [n for n in v.of("contract") if n.status == "failed"]
    if failed:
        n = failed[-1]
        err = str(n.detail.get("error", ""))
        if LIMIT_ERRORS.search(err):  # a usage or rate limit is the crash detector's
            return []
        after = f" after {len(sends)} send-back(s)" if sends else ""
        return [
            Finding(
                "contract_rejected",
                "contract",
                f"failed:{_contract_reason(err)}",
                f"the run failed at the contract step{after}, before any work: {_short(err, 140)}",
                [n.id, *evidence],
                severity="high",
            )
        ]
    if len(sends) < REPEATED_SEND_BACKS:
        return []
    reasons: dict[str, int] = {}
    for e in sends:
        r = _contract_reason(e["message"])
        reasons[r] = reasons.get(r, 0) + 1
    main = max(reasons, key=lambda r: reasons[r])
    return [
        Finding(
            "contract_rejected",
            "contract",
            f"sent_back:{main}",
            f"the contract was sent back {len(sends)} times before it got through ("
            + ", ".join(f"{r} x{k}" for r, k in sorted(reasons.items()))
            + ")",
            evidence,
        )
    ]


def check_cannot_run(v: View) -> list[Finding]:
    """A check that errored for an environment reason tested nothing; it is not an expected failure."""
    found: dict[tuple[str, str], Finding] = {}
    for n in v.of("verify"):
        for r in _results(n):
            if r.get("passed"):
                continue
            label = _env_error(str(r.get("detail", "")))
            if not label or label == "policy":  # a policy refusal is its own detector
                continue
            cid = str(r.get("id", "?"))
            f = found.get((cid, label))
            if f is None:
                stage = "baseline" if _baseline(n) else "verify"
                f = found[(cid, label)] = Finding(
                    "check_cannot_run",
                    "verify",
                    label,
                    f"check {cid} could not run ({label.replace('_', ' ')}), first at the {stage}: "
                    + _short(str(r.get("detail", "")), 100),
                    [f"check:{cid}"],
                )
            f.evidence.append(n.id)
    return list(found.values())


def late_check_failure(v: View) -> list[Finding]:
    """A check on the approved contract (and past the plan council) that could not run once work began."""
    ids = {str(c.get("id")) for c in v.criteria()}
    gated = bool(v.of("implement"))  # work only starts once the contract got through the gate
    if not ids or not gated:
        return []
    council = any("plan" in n.title for n in v.of("council"))
    out: dict[str, Finding] = {}
    for n in v.of("verify"):
        if _baseline(n):
            continue
        for r in _results(n):
            cid = str(r.get("id", "?"))
            if r.get("passed") or cid not in ids:
                continue
            label = _env_error(str(r.get("detail", "")))
            if not label:
                continue
            f = out.get(cid)
            if f is None:
                past = "the contract step and the plan council" if council else "the contract step"
                f = out[cid] = Finding(
                    "late_check_failure",
                    "contract",
                    label,
                    f"check {cid} got through {past}, then could not run in the work ({label.replace('_', ' ')})",
                    [f"check:{cid}"],
                    severity="high",
                )
            f.evidence.append(n.id)
    return list(out.values())


def crash(v: View) -> list[Finding]:
    """The run or a stage ended with an exception, including usage-limit and rate-limit errors."""
    out: list[Finding] = []
    seen: set[str] = set()
    for e in v.logged("run"):
        m = e["message"]
        if "crashed:" not in m and "crashed mid-run" not in m:
            continue
        if LIMIT_ERRORS.search(m):
            klass = "usage_limit"
        elif "crashed mid-run" in m:
            klass = "process_gone"
        else:
            t = re.search(r"crashed: (\w+)", m)
            klass = t.group(1) if t else "exception"
        if klass in seen:
            continue
        seen.add(klass)
        stopped = [n.id for n in v.nodes if n.status == "stopped"]
        where = v.of(*{n.kind for n in v.nodes if n.status == "stopped"}) if stopped else []
        stage = where[-1].kind if where else "run"
        what = (
            "a usage or rate limit ended the run as a crash, not a clean stop that can be resumed"
            if klass == "usage_limit"
            else f"the run crashed ({klass})"
        )
        out.append(
            Finding(
                "crash",
                stage,
                klass,
                f"{what}: {_short(m, 120)}",
                [f"event:{e['seq']}", *stopped],
                severity="high",
            )
        )
    for n in v.nodes:  # a stage that failed on a limit and let the run go on
        err = str(n.detail.get("error", "")) if n.status in ("failed", "stopped") else ""
        if err and LIMIT_ERRORS.search(err) and "usage_limit" not in seen:
            seen.add("usage_limit")
            if v.run["status"] == "stopped":  # a clean stop, work kept: an outside limit, handled as it should be
                out.append(
                    Finding(
                        "crash",
                        n.kind,
                        "usage_limit_stop",
                        f"a usage or rate limit stopped the run cleanly at the {n.kind} stage: {_short(err, 120)}",
                        [n.id],
                        severity="low",
                        category="external",
                    )
                )
                continue
            out.append(
                Finding(
                    "crash",
                    n.kind,
                    "usage_limit",
                    f"the {n.kind} stage hit a usage or rate limit: {_short(err, 120)}",
                    [n.id],
                    severity="high",
                )
            )
    return out


def stage_bloat(v: View) -> list[Finding]:
    """A stage's output is past a size limit: too much for a contract or for a person at the gate."""
    out = []
    for n in v.of("research"):
        reqs = [r for r in n.detail.get("requirements") or [] if str(r).strip()]
        opens = [q for q in n.detail.get("open_questions") or [] if str(q).strip()]
        if len(reqs) > LIMITS["requirements"] or len(opens) > LIMITS["open_points"]:
            experts = len(n.detail.get("experts") or [])
            out.append(
                Finding(
                    "stage_bloat",
                    "research",
                    "research_merge",
                    f"research gave {len(reqs)} requirements and {len(opens)} open points"
                    + (f" after merging {experts} experts" if experts else "")
                    + f" (limits {LIMITS['requirements']} and {LIMITS['open_points']})",
                    [n.id],
                )
            )
    crit = v.criteria()
    if len(crit) > LIMITS["criteria"]:
        nodes = v.of("contract")
        out.append(
            Finding(
                "stage_bloat",
                "contract",
                "contract_checks",
                f"the contract has {len(crit)} checks (limit {LIMITS['criteria']})",
                [nodes[-1].id] if nodes else [],
                severity="low",
            )
        )
    return out


def cost_mismatch(v: View) -> list[Finding]:
    """Spend must agree between the run row, the nodes, the cost log and the job record."""
    out = []
    total = float(v.run.get("cost_usd") or 0.0)
    on_nodes = sum(n.cost_usd or 0.0 for n in v.nodes)
    logged = sum(float(json.loads(e["data_json"]).get("usd", 0.0)) for e in v.events if e["kind"] == "cost" and e["data_json"])
    if abs(total - on_nodes) > COST_TOLERANCE_USD:
        out.append(
            Finding(
                "cost_mismatch",
                "cost",
                "nodes_vs_run",
                f"the run's cost is ${total:.2f} but its plan-graph nodes add up to ${on_nodes:.2f}",
                [f"run:{v.run['id']}"],
                severity="low",
            )
        )
    if logged and abs(total - logged) > COST_TOLERANCE_USD:
        out.append(
            Finding(
                "cost_mismatch",
                "cost",
                "log_vs_run",
                f"the run's cost is ${total:.2f} but its cost log adds up to ${logged:.2f}",
                [f"run:{v.run['id']}"],
                severity="low",
            )
        )
    if v.job is not None:
        shown = float(v.job.get("cost_usd") or 0.0)
        if abs(shown - total) > COST_TOLERANCE_USD:
            out.append(
                Finding(
                    "cost_mismatch",
                    "jobs",
                    "job_vs_run",
                    f"job {v.job.get('id')} ({v.job.get('status')}) records ${shown:.2f}, "
                    f"but its run has spent ${total:.2f}; `sarathi jobs` shows the job's figure",
                    [f"job:{v.job.get('id')}", f"run:{v.run['id']}"],
                )
            )
    return out


def promise_not_kept(v: View) -> list[Finding]:
    """A reviewer's checks never reached the contract: it asked for checks and added none with no reason,
    a check it added fell off the contract, or every check it proposed was refused."""
    on_contract = {str(c.get("id")) for c in v.criteria()}
    out: dict[str, Finding] = {}
    for n in v.of("council"):
        gate = "plan" if "plan" in n.title else "change"
        for seat in n.detail.get("seats") or []:
            lens = str(seat.get("lens", "?"))
            added = [str(a) for a in seat.get("added") or []]
            rejected = [str(r) for r in seat.get("rejected") or []]
            # A kind Sarathi adds itself is covered without the reviewer's check: that is a reason, not a loss.
            refused = [r for r in rejected if "is added by Sarathi itself" not in r]
            text = " ".join([str(seat.get("reason", ""))] + [str(f.get("issue", "")) for f in seat.get("findings") or []])
            lost = [a for a in added if on_contract and a not in on_contract]
            promised = bool(PROMISE.search(text)) and not added and not rejected
            all_refused = bool(refused) and not added
            if not (promised or lost or all_refused):
                continue
            key = f"{gate}:{lens}"
            if key in out:
                out[key].evidence.append(n.id)
                continue
            if lost:
                what = f"checks {', '.join(lost)} were added by the {lens} reviewer but are not on the contract"
            elif all_refused:
                what = (
                    f"the {lens} reviewer at the {gate} gate proposed {len(refused)} check(s) and all were refused, "
                    f"so none reached the contract: " + _short("; ".join(refused), 160)
                )
            else:
                what = f"the {lens} reviewer at the {gate} gate said checks were needed, and added none, with no reason"
            out[key] = Finding("promise_not_kept", "council", f"{gate}:{lens}", what, [n.id], severity="medium")
    return list(out.values())


def _started_flags(v: View) -> dict[str, Any]:
    """The flags the run logged as it started (runs from before Dec 14 logged none)."""
    for e in v.logged("run"):
        if e["message"] == "started" and e.get("data_json"):
            try:
                return dict(json.loads(e["data_json"]).get("flags") or {})
            except (ValueError, TypeError, AttributeError):
                return {}
    return {}


def flag_ignored(v: View) -> list[Finding]:
    """A flag was on and its effect is missing (today: --research-web with no prior-art search recorded,
    or with no research stage at all)."""
    loops = [n for n in v.of("loop") if "stages" in n.detail]  # the stage plan, not the effects record
    started = _started_flags(v)
    web = bool(started.get("research_web")) or any(bool((n.detail.get("flags") or {}).get("research_web")) for n in loops)
    warned = [e for e in v.logged("warning") if "--research-web" in e["message"]]
    if not web and not warned:
        return []
    ran = [n for n in v.of("research") if n.status == "done"]
    empty = [n for n in ran if not (n.detail.get("prior_art") or []) and not str(n.detail.get("prior_art_note", "")).strip()]
    if empty or (warned and not ran):
        return [
            Finding(
                "flag_ignored",
                "research",
                "research_web",
                "--research-web was on, and the research stage recorded no prior-art search: no tools found, "
                "and no note saying why none were",
                [n.id for n in empty] + [f"event:{e['seq']}" for e in warned],
            )
        ]
    if v.of("research"):
        return []
    planned = any(c.get("stage") == "research" for n in loops for c in n.detail.get("stages") or [])
    if planned:
        why = "research was planned, but no research stage ran"
    elif started.get("contract_given"):
        why = "the run was given a contract, which skips research, so the flag did nothing and nothing said so"
    elif started:
        why = "no research stage ran, so the flag did nothing and nothing said so"
    else:
        return []
    return [
        Finding(
            "flag_ignored",
            "research",
            "research_web_no_stage",
            f"--research-web was on; {why}",
            [n.id for n in loops[:1]] or [f"run:{v.run['id']}"],
            severity="low" if planned else "medium",
        )
    ]


def stall_or_repeat(v: View) -> list[Finding]:
    """The loop went round without progress: the stall guard, the same checks failing twice, or a refinement."""
    out = []
    for e in v.logged("warning"):
        m = e["message"]
        if m.startswith("stopped early: the same checks failed"):
            out.append(Finding("stall_or_repeat", "implement", "same_checks", _short(m), [f"event:{e['seq']}"]))
        elif m.startswith("stopped early:") and "no progress" in m:
            out.append(Finding("stall_or_repeat", "implement", "stall_guard", _short(m), [f"event:{e['seq']}"]))
    refines = v.of("refine")
    if refines:
        out.append(
            Finding(
                "stall_or_repeat",
                "refine",
                "refinement",
                f"check refinement ran {len(refines)} time(s): a check failed twice in a row",
                [n.id for n in refines],
                severity="low",
            )
        )
    return out


def stage_no_effect(v: View) -> list[Finding]:
    """An optional stage cost money and the stage effects record says it changed nothing. A hint for how
    this project should be run (which stages to skip), not a Sarathi bug; the floor stages are left out."""
    out = []
    for n in v.of("loop"):
        for e in n.detail.get("effects") or []:
            cost = float(e.get("cost_usd") or 0.0)
            if e.get("stage") in FLOOR or not e.get("ran") or cost < NO_EFFECT_MIN_USD:
                continue
            if e.get("changed_outcome") is False:
                out.append(
                    Finding(
                        "stage_no_effect",
                        str(e.get("stage")),
                        "no_effect",
                        f"the {e.get('stage')} stage cost ${float(e['cost_usd']):.2f} and changed nothing "
                        f"({_short(e.get('how'), 80)})",
                        [n.id],
                        severity="low",
                        category="project",
                    )
                )
    return out


def over_cap(v: View) -> list[Finding]:
    """Spend past the cap and the buffer is a broken promise: the cap is the most a run may spend."""
    cap = v.run.get("budget_usd")
    if cap is None:
        return []
    cap = float(cap)
    buf = float(v.run.get("buffer_usd") or 0.0)
    cost = float(v.run.get("cost_usd") or 0.0)
    over = cost - cap - buf
    if over <= COST_TOLERANCE_USD:
        return []
    where = f"${cap:.2f} cap" + (f" and ${buf:.2f} buffer" if buf else " and no buffer")
    return [
        Finding(
            "over_cap",
            "budget",
            "over_cap",
            f"the run spent ${cost:.2f} against a {where}, ${over:.2f} over",
            [f"run:{v.run['id']}"],
            severity="high",
        )
    ]


NOT_PAID = "not run (budget):"  # backends.NOT_PAID; repeated so the detectors import nothing that runs models


def check_unpaid(v: View) -> list[Finding]:
    """A check whose review hit its cap before answering tested nothing, and an advisory one fails quietly."""
    found: dict[str, Finding] = {}
    for n in v.of("verify"):
        for r in _results(n):
            detail = str(r.get("detail", ""))
            if r.get("passed") or not detail.startswith(NOT_PAID):
                continue
            cid = str(r.get("id", "?"))
            f = found.get(cid)
            if f is None:
                kind = "blocking" if r.get("blocking", True) else "advisory"
                f = found[cid] = Finding(
                    "check_unpaid",
                    "verify",
                    kind,
                    f"{kind} check {cid} never ran: " + _short(detail[len(NOT_PAID) :], 100),
                    [f"check:{cid}"],
                )
            f.evidence.append(n.id)
    return list(found.values())


DETECTORS = {
    "policy_refusal": policy_refusal,
    "contract_rejected": contract_rejected,
    "check_cannot_run": check_cannot_run,
    "late_check_failure": late_check_failure,
    "crash": crash,
    "stage_bloat": stage_bloat,
    "cost_mismatch": cost_mismatch,
    "promise_not_kept": promise_not_kept,
    "flag_ignored": flag_ignored,
    "stall_or_repeat": stall_or_repeat,
    "stage_no_effect": stage_no_effect,
    "over_cap": over_cap,
    "check_unpaid": check_unpaid,
}


# --------------------------------------------------------------------------- the retro


def home() -> Path:
    from . import config

    return config.home()


JOB_MATCH_SECONDS = 300  # a job with no run id saved still matches a run that started this close to it


def find_job(run_id: str, jobs_dir: Path | list[Path] | None = None, run: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """The job record of a run started from Claude Code, read without changing it.

    Matched by run id. A job stopped before its run id was saved matches by repo, prompt and a start
    within a few minutes of the run's. `jobs_dir` may list several folders: the jobs of $SARATHI_HOME
    and the jobs beside the run's database are not always the same place."""
    dirs = jobs_dir if isinstance(jobs_dir, list) else [jobs_dir or home() / "jobs"]
    loose = None
    for d in dirs:
        if not d.is_dir():
            continue
        for p in sorted(d.iterdir(), reverse=True):
            f = p / "job.json"
            try:
                raw = json.loads(f.read_text()) if f.is_file() else None
            except (OSError, ValueError):
                continue
            if not isinstance(raw, dict):
                continue
            if raw.get("run_id") == run_id:
                return raw
            if loose is None and run and not raw.get("run_id") and _same_start(raw, run):
                loose = raw
    return loose


def _same_start(job: dict[str, Any], run: dict[str, Any]) -> bool:
    try:
        close = abs(float(job.get("created") or 0) - float(run.get("created_at") or 0)) <= JOB_MATCH_SECONDS
        same_repo = Path(str(job.get("repo") or "")).resolve() == Path(str(run.get("repo") or "")).resolve()
    except (TypeError, ValueError, OSError):
        return False
    prompt = str(job.get("prompt") or "").strip()
    return close and same_repo and bool(prompt) and prompt in str(run.get("prompt") or "")


def view(store: Store, run_id: str, jobs_dir: Path | None = None) -> View:
    nodes = [n for n in store.nodes(run_id) if n.kind != "retro"]  # never read its own output
    run = store.run(run_id)
    dirs = [jobs_dir] if jobs_dir else [home() / "jobs"]
    if not jobs_dir and store.path != ":memory:":
        beside = Path(store.path).resolve().parent / "jobs"
        if beside.resolve() != dirs[0].resolve():
            dirs.append(beside)
    return View(run, nodes, store.events(run_id, costs=True), find_job(run_id, dirs, run))


def detect(v: View) -> tuple[list[Finding], list[str]]:
    """Run every detector. A detector that breaks is reported, never fatal."""
    found: list[Finding] = []
    broken: list[str] = []
    for name, fn in DETECTORS.items():
        try:
            found += fn(v)
        except Exception as exc:  # noqa: BLE001 - one broken detector must not hide the others
            broken.append(f"{name}: {type(exc).__name__}: {_short(str(exc), 120)}")
    return found, broken


def queue_path() -> Path:
    return home() / "learning" / QUEUE_FILE


def read_queue(path: Path | None = None) -> list[dict[str, Any]]:
    p = path or queue_path()
    if not p.is_file():
        return []
    out = []
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def enqueue(findings: list[Finding], run_id: str, path: Path | None = None) -> tuple[int, int]:
    """Add the findings to the local incident queue. The same fingerprint adds a sighting, not an entry.
    Returns (new entries, repeats)."""
    p = path or queue_path()
    items = read_queue(p)
    by_fp = {i.get("fingerprint"): i for i in items}
    new = repeats = 0
    now = time.time()
    for f in findings:
        i = by_fp.get(f.fingerprint)
        if i is None:
            i = by_fp[f.fingerprint] = {
                "fingerprint": f.fingerprint,
                "detector": f.detector,
                "stage": f.stage,
                "error_class": f.error_class,
                "summary": f.summary,
                "severity": f.severity,
                "category": f.category,
                "status": "new",  # new | confirmed | unconfirmed | filed | fixed | dismissed
                "first_seen": now,
                "last_seen": now,
                "runs": [run_id],
            }
            items.append(i)
            new += 1
        elif run_id not in i.get("runs", []):
            i["runs"] = [*i.get("runs", []), run_id]
            i["last_seen"] = now
            i["summary"] = f.summary
            repeats += 1
            if i.get("status") == "fixed":  # a fixed incident came back: say so
                i["status"] = "regressed"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(i) + "\n" for i in items))
    os.replace(tmp, p)
    return new, repeats


def run_retro(
    store: Store,
    run_id: str,
    queue: bool = True,
    jobs_dir: Path | None = None,
    queue_file: Path | None = None,
    write_file: bool = True,
    record: bool = True,
) -> dict[str, Any]:
    """Pass 1 of the retro: run the detectors over one run, record the result, and queue the incidents.

    Records a `retro` node on the run's plan graph (replacing an earlier retro's), writes `retro.json`
    beside the scorecard, and adds the incidents to the local queue. Calls no model. With `record` off it
    changes nothing anywhere and only returns the result (`sarathi retro --no-queue`)."""
    v = view(store, run_id, jobs_dir)
    findings, broken = detect(v)
    queue = queue and record
    new, repeats = enqueue(findings, run_id, queue_file) if queue else (0, 0)
    taught = {"proposed": 0, "seen_again": 0}
    if queue and v.run.get("repo"):
        from . import lessons

        try:
            taught = lessons.propose(v.run["repo"], [f.to_dict() for f in findings], run_id)
        except OSError:
            pass
    by_detector: dict[str, int] = {}
    for f in findings:
        by_detector[f.detector] = by_detector.get(f.detector, 0) + 1
    result = {
        "version": VERSION,
        "run_id": run_id,
        "status": v.run["status"],
        "pass": 1,
        "model_cost_usd": 0.0,
        "findings": [f.to_dict() for f in findings],
        "by_detector": by_detector,
        "broken_detectors": broken,
        "queue": {"new": new, "repeats": repeats, "queued": queue},
        "lessons": taught,
        "at": time.time(),
        "recorded": record,
    }
    if not record:
        return result
    old = [n for n in store.nodes(run_id) if n.kind == "retro"]
    node = old[-1].id if old else store.add_node(run_id, "retro", "Retro: what this run teaches (no model)")
    store.set_node(node, "done", result)
    store.log(
        run_id,
        "retro",
        f"retro: {len(findings)} incident(s)" + (f" ({', '.join(sorted(by_detector))})" if by_detector else ""),
        node,
        {"by_detector": by_detector, "new": new, "repeats": repeats},
    )
    if write_file:
        from . import scorecard

        try:
            d = scorecard.run_dir(store, run_id)
            d.mkdir(parents=True, exist_ok=True)
            (d / FILE).write_text(json.dumps(result, indent=2) + "\n")
            result["path"] = str(d / FILE)
        except OSError:
            pass
    return result


def learning_section(store: Store, run_id: str) -> dict[str, Any]:
    """The scorecard's `learning` section, from the run's retro node (zeros when no retro ran)."""
    retro = [n for n in store.nodes(run_id) if n.kind == "retro"]
    d = retro[-1].detail if retro else {}
    q = d.get("queue") or {}
    return {
        "retro_ran": bool(retro),
        "incidents": len(d.get("findings") or []),
        "by_detector": dict(d.get("by_detector") or {}),
        "new": int(q.get("new") or 0),
        "repeats": int(q.get("repeats") or 0),
        "model_cost_usd": float(d.get("model_cost_usd") or 0.0),
    }


def render(result: dict[str, Any]) -> str:
    """The retro as text, for the run's output and `sarathi retro`."""
    found = result.get("findings") or []
    head = f"retro (pass 1, no model): {len(found)} incident(s)"
    q = result.get("queue") or {}
    if q.get("queued"):
        head += f"; {q.get('new', 0)} new in the learning queue, {q.get('repeats', 0)} seen before"
    lines = [head]
    for f in found:
        ev = ", ".join(f["evidence"][:4]) + (" …" if len(f["evidence"]) > 4 else "")
        hint = {"project": ", project hint", "external": ", outside limit"}.get(f.get("category", "sarathi"), "")
        tag = f["severity"] + hint
        lines.append(f"  [{tag}] {f['detector']} ({f['stage']}): {f['summary']}")
        if ev:
            lines.append(f"      evidence: {ev}")
        if f.get("needs_judgment"):
            lines.append(f"      a judgment call: /sarathi:retro asks the retro-reviewer about {f.get('fingerprint', '')}")
    for b in result.get("broken_detectors") or []:
        lines.append(f"  detector broke: {b}")
    return "\n".join(lines)


def render_queue(items: list[dict[str, Any]], show_all: bool = False) -> str:
    """The local incident queue as text, for `sarathi learn list`."""
    shown = [i for i in items if show_all or i.get("status") not in ("fixed", "dismissed")]
    if not shown:
        return "the learning queue is empty" + ("" if show_all else " (use --all for fixed and dismissed ones)")
    shown.sort(key=lambda i: (-len(i.get("runs", [])), -float(i.get("last_seen", 0))))
    out = [f"{len(shown)} incident(s) in the learning queue (nothing is filed until you say so):"]
    for i in shown:
        n = len(i.get("runs", []))
        out.append(
            f"  {i['fingerprint']}  {i.get('status', 'new'):<11} {i.get('category', 'sarathi'):<8} "
            f"{i['detector']:<18} {i['stage']:<9} "
            f"seen in {n} run{'s' if n != 1 else ''}: {i.get('summary', '')}"
        )
    return "\n".join(out)


def judge(
    fingerprint: str, verdict: str, reason: str = "", by: str = "retro-reviewer", path: Path | None = None
) -> dict[str, Any]:
    """Record a reviewer's verdict on one queued incident: confirmed or unconfirmed. A unique start of the
    fingerprint is enough. An incident the person already dismissed, filed or fixed keeps its status."""
    if verdict not in VERDICTS:
        raise ValueError(f"a verdict is one of {', '.join(VERDICTS)}; dismissing an incident is the person's to do")
    p = path or queue_path()
    items = read_queue(p)
    hits = [i for i in items if str(i.get("fingerprint", "")).startswith(fingerprint)] if fingerprint else []
    if len(hits) != 1:
        raise KeyError(fingerprint)
    item = hits[0]
    item["judged"] = {"verdict": verdict, "reason": " ".join(str(reason).split())[:300], "by": by, "at": time.time()}
    if item.get("status", "new") in JUDGEABLE:
        item["status"] = verdict
    tmp = p.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(i) + "\n" for i in items))
    os.replace(tmp, p)
    return item


JUDGMENT = re.compile(r"INCIDENT:\s*([0-9a-f]{6,12})\b.*?VERDICT:\s*(confirmed|unconfirmed)\b(?:.*?REASON:\s*(.+))?", re.I | re.S)


def judge_from_text(text: str, path: Path | None = None) -> dict[str, Any] | None:
    """The retro-reviewer's answer (INCIDENT / VERDICT / REASON lines) applied to the queue; None when it has none."""
    m = JUDGMENT.search(text or "")
    if not m:
        return None
    try:
        return judge(m.group(1).lower(), m.group(2).lower(), (m.group(3) or "").strip(), path=path)
    except (KeyError, ValueError):
        return None


def evidence(store: Store, run_id: str, fingerprint: str, jobs_dir: Path | None = None) -> dict[str, Any]:
    """What one finding rests on, for the retro-reviewer: the finding, the nodes it names (with their detail),
    the contract's checks, and the last results of those checks. Reads only; changes nothing."""
    v = view(store, run_id, jobs_dir)
    findings, _ = detect(v)
    hits = [f for f in findings if fingerprint and f.fingerprint.startswith(fingerprint)]
    if len(hits) != 1:
        raise KeyError(fingerprint)
    f = hits[0]
    by_id = {n.id: n for n in v.nodes}
    nodes = [
        {"id": n.id, "kind": n.kind, "title": n.title, "status": n.status, "detail": n.detail}
        for n in (by_id.get(e) for e in f.evidence)
        if n is not None
    ]
    last = next((n for n in reversed(v.of("verify")) if _results(n)), None)
    return {
        "run_id": run_id,
        "prompt": v.run.get("prompt", ""),
        "finding": f.to_dict(),
        "nodes": nodes,
        "contract": v.criteria(),
        "checks": _results(last) if last else [],
    }
