# Sarathi docs

Sarathi is a control plane for your coding agent. It turns a request into
checks you approve, lets Claude Code do the work, runs the checks itself, and
ends on a branch or draft PR. New here? Start with the
[project README](../README.md).

## Where to start

- **Just looking?** [How it works](how-it-works.md), then
  [evidence](evidence.md) (real runs, including the ones that failed), then the
  [FAQ](faq.md) (how it differs from `/goal`, Ralph loops and Aider).
- **Trying it?** [Quickstart](quickstart.md), then
  [start from Claude Code](claude-code.md), [model access](model-access.md) and
  [budget](budget.md). Keep the [CLI reference](reference/cli.md) open.
- **Contributing?** [CONTRIBUTING](../CONTRIBUTING.md), then
  [how it works](how-it-works.md), [concepts](concepts.md),
  [the loop](loop.md), [design](design.md) and
  [learning mode](learning.md#fixing-sarathi-itself).

## All pages

| Use it | |
| --- | --- |
| [Quickstart](quickstart.md) | From the free demo to a real run on your repo, tickets, and reading a run afterwards |
| [Start from Claude Code](claude-code.md) | `sarathi init`, the plugin, `/sarathi:run` and `/sarathi:here`, who approves |
| [Model access](model-access.md) | Sign-in, API keys, gateways, Bedrock, Vertex, CI |
| [Cross-service changes](cross-service.md) | Caller checks with crossdep |

| Understand it | |
| --- | --- |
| [How it works](how-it-works.md) | One-page tour: the steps, the floor, the optional stages, the pieces |
| [The loop](loop.md) | How a run picks its stages, and what can be added during a run |
| [Concepts](concepts.md) | The contract, discovery, checks, hooks, replanning, plan graph, delivery |
| [Review council](council.md) | Read-only reviewers at the plan and change gates |
| [Budget and scorecard](budget.md) | The money pool, the reserve, the buffer, and what each run records |
| [Learning mode](learning.md) | The retro, the learning queue, lessons, and guarded self-fixes |

| Reference and project | |
| --- | --- |
| [CLI reference](reference/cli.md) | Every command, flag, default and exit code |
| [FAQ](faq.md) | Common questions, including what a run costs |
| [Evidence](evidence.md) | Real runs, their costs, and what failed |
| [Design](design.md) | Decisions, architecture, known limits, what comes next |
| [Security](../SECURITY.md) | What Sarathi promises, and how to report a problem |

## Words used in these docs

| Word | Meaning |
| --- | --- |
| Goal contract | The checks that define done for one request, which you approve before any code changes. [More](concepts.md#goal-contract) |
| Check | One thing that must hold: a command that must pass, a file that must exist, a pattern, or (advisory only) a reviewer's read |
| Floor | The stages every code change keeps: contract, work, verify, security review, with a budget cap |
| Loop planner | Picks the fewest stages a request needs and says why. [More](loop.md) |
| Gate | A point where reviewers read the plan (before you approve) or the change (before delivery) |
| Seat | One reviewer on the council, with one lens: scope, tests, impact, security or product |
| Stuck | A run that stopped because the same checks kept failing, attempts stopped improving, or high security findings survived 2 rounds |
| Retro | The free look back at the end of every run. [More](learning.md#the-retro) |
| Lesson | A note about your repo that later runs use, once you accept it. [More](learning.md#lessons) |
| Protected code | Parts of Sarathi a self-fix may never change. [More](learning.md#fixing-sarathi-itself) |
| crossdep | A separate open-source tool that maps which services call which. [More](cross-service.md) |
