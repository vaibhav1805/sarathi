# Budget and scorecard

Every run has one money pool and keeps a record of where the money went. This
page is the single home for both; other pages link here.

**On this page:** [At a glance](#at-a-glance) · [How the pool works](#how-the-pool-works) · [The stall guard](#the-stall-guard) · [The reserve](#the-reserve) · [The buffer](#the-buffer) · [Per-call caps](#per-call-caps) · [Where the money went](#where-the-money-went) · [Stopped runs](#stopped-runs) · [Scorecard](#scorecard)

## At a glance

| Setting | Default | What it does |
| --- | --- | --- |
| `--budget` | $200 | One pool for the whole run. Every model call spends from it |
| `--no-budget` | off | No cap and no reserve. Spend is still recorded; attempts and the stall guard still stop a run |
| Reserve | 5% of the cap, at least $0.10 ($10 at $200) | One security review round, kept back when the security review is on the plan. Delivery is git only and needs none |
| Per-call hold-back | $0.50, or 5% of the cap if less | Kept back from every call, because the SDK checks its cap only after a model turn |
| Smallest call | $0.10 | No model call starts with less left for it |
| `--budget-buffer` | $0 | Extra the run may spend only to finish work it already started |
| Stall guard | 2 attempts | Two attempts in a row that fail no fewer checks than the best so far stop the run as `stuck`, but only before its last attempt |
| Stage caps | none | `--explore-budget`, `--research-budget`, `--design-budget`, `--security-budget` set optional hard caps |
| Loop planner | $0.10 | The `--loop auto` planner call is capped at this |

The pool, the reserve, the buffer, `--no-budget` and the stall guard have run
only with scripted models, in tests. Real costs so far are in
[evidence](evidence.md).

## How the pool works

One budget covers the run (`--budget`, default $200). Every model call counts
against it: the loop planner (`--loop auto`, capped at $0.10), the discovery
agent and the relevance reviewers, research and design, the contract and
review checks, council seats, each attempt, each security review round, and
check refinement.

### One shared pool

No stage has a share of the budget. Discovery, research,
design, the council, the worker and review checks all spend from the same pool,
so a stage that needs more simply uses more, and the run stops when the pool is
used up. A stage flag (`--explore-budget`, `--research-budget`,
`--design-budget`) is an optional hard cap for that stage; it is never more than
what is left of the pool. The stage's node on the plan graph records its cap and
whether a flag or the pool set it.

### No call on less than $0.10

A model call that reaches its cap mid-answer is
paid for and gives nothing back, so no call starts with less than $0.10 left for
it. A stage with less is skipped with a warning. An attempt with less is not
started. A review check with less is not run; neither is one that reaches its
cap mid-answer, which the SDK reports as an error and Sarathi turns into a
failed check with that reason instead of a crash. When every check that failed
was a review check the budget could not pay for, the run stops as `over_budget`
with that reason instead of trying again, and leaves the change in the working
tree.

### No budget

`--no-budget` runs with no cap and no reserve: every stage may
spend what it needs. Spend is still recorded on every node and in the
scorecard, stage flags are still hard caps, and the run still stops after
`--max-attempts` or when it stalls. `--budget` and `--no-budget` together are an
error.

### The stall guard

When two attempts in a row fail at least as many checks as
the best attempt so far, the run stops as `stuck` and says so, with a budget or
without. Security review rounds don't count toward it. It only stops a run
before its last attempt, so with the default `--max-attempts 3` a run that
makes no progress ends `failed` instead.

### The reserve

A change that passes its checks still needs the security
review before it can be delivered. So when the security review is on the plan,
one round's cap is kept back as a reserve (5% of `--budget`, at least $0.10;
$10 at $200; or `--security-budget`). Delivery is git only and needs none. Attempts, optional
stages, the council and check refinement can only spend what is left after the
reserve. Before each attempt Sarathi checks that amount: if nothing is left, or
less than the last attempt cost, the run stops as `over_budget` before starting
an attempt it can't finish, and says so. The first attempt has no earlier cost
to go by, so it only needs $0.10 left to spend. The security review itself
only starts when one full round's cap is left (counting the buffer); with less,
the run stops as `over_budget` before it, says how much was left and how much a
round needs, and leaves the change in the working tree. When the change council
is picked but the money for optional work is gone by the time a change passes,
the council's review of the change is skipped with a warning, and the change
still goes on to the security review and delivery.

### The buffer

`--budget-buffer` (default 0) is an amount the run may spend on
top of `--budget`, only to finish work it already started: an attempt in
flight, the security review of a change that passed, and delivery. No new
attempt, optional stage or council review starts on the buffer. When a run uses
it, the run prints a warning and the amount is stored with the run. With no
buffer, a change that passes with the cap already spent stops as `over_budget`
before the security review, undelivered, with the reason.

### Per-call caps

Contract derivation, check refinement and the relevance review are not capped
mid-call. The worker gets what is left after the reserve as the SDK's
`max_budget_usd`, and each capped stage gets its cap the same way. So does each
review check: it gets what is left after the reserve, or, when it re-checks a
change with the security findings, what is left of the cap and the buffer. A
review check with less than $0.10 left is not run, and fails with that reason. The
SDK checks after a model turn, so one turn can go over. So the pool keeps one
turn's worth back from every call, $0.50 or 5% of the cap, whichever is less,
and a run ends inside its cap and buffer. If a run still spends past them, it
says so in a warning, and the retro flags it as `over_cap`.

### Where the money went

Every dollar sits on a plan-graph node, including the
planner, the relevance review, contract derivation, review checks (on the
verification that ran them) and check refinement. `sarathi show <run>` prints
spend by stage, the cap, the buffer used and the reserve. When money stopped
the run, its last line says why, and the same reason is in the run's warnings
and log.

### Stopped runs

The SDK reports what a model call cost only when the call finishes. If a run is
killed mid-call (Ctrl-C, `kill`, a stopped job), that call's dollars are not in
the run's cost. Sarathi records the tokens the call had used so far on the
run's log instead, and marks the run `stopped`. A run whose process died without
a chance to say so (`kill -9`, a crash, a closed laptop) is marked `stopped` the
next time any `sarathi` command opens the state file.

### `sarathi contract`

`sarathi contract` uses the default $200 pool. Discovery, research and design
spend from it unless their flags set hard caps, the planner is capped at $0.10,
and contract derivation and the plan-gate council are not capped mid-call.
For the cheapest first look, pass
`--loop rules --no-explore --research off --design off --council off`.

## Scorecard

Every run measures itself. When a run ends it writes `scorecard.json`, and
`sarathi show <run>` prints it:

| Field | What it records |
| --- | --- |
| `checks` | Blocking checks passed of the total at the last verification, how many failed before any work (the baseline), the attempts, and how often the Stop hook and the verifier each sent the work back |
| `findings` | Council and security findings: raised, fixed (a blocking finding the same reviewer no longer raised when it looked again), dismissed (it did not block; kept as a note) and still open |
| `stages` | Which stages ran, what each cost and which changed the outcome (the run's `stage_effects`) |
| `cost` | The total, the spend per stage, spend that is on no stage (`unattributed_usd`, 0 for new runs), the cap, the buffer and how much of it was used, and the reserve |
| `questions` | Gates that asked you (the contract approval, a check a reviewer wanted replaced), how many you approved, and contract edits (checks refined, checks reviewers added) |
| `time` | Wall clock in all and per stage |
| `learning` | What the run's retro found: incidents by detector, how many were new to the learning queue and how many seen before, and its model cost (0: the retro calls no model). See `sarathi retro` |

The scorecard is kept in the run store, **outside the repo the run changed**:
`runs/<run id>/scorecard.json` beside the state file (so under `$SARATHI_HOME`
by default), and on the run's row in the state file. If the state file is
inside the repo, the file goes under `$SARATHI_HOME` instead. It is built from
the plan graph and the log alone, so `sarathi show` can also print one for a
run that was stopped or crashed.

The `learning` section is new in scorecard version 2.

A scorecard has no baseline. It says what one run did; it can't show that
Sarathi did better than Claude Code alone.
