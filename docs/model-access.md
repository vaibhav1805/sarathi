# Model access

Sarathi drives Claude Code through the Claude Agent SDK, so it reaches a model
the same way Claude Code does.

## Running it yourself

**Nothing to set up.** If Claude Code works on your machine, Sarathi does too:
it uses your existing Claude Code sign-in. Environment variables, if you set
them, take precedence.

| Option | Set |
| --- | --- |
| Your Claude Code sign-in | nothing |
| Anthropic API | `ANTHROPIC_API_KEY` |
| A gateway or proxy (OpenRouter works) | `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN` |
| Amazon Bedrock | `CLAUDE_CODE_USE_BEDROCK=1` and your AWS credentials |
| Google Vertex AI | `CLAUDE_CODE_USE_VERTEX=1` and your Google credentials |

By default the SDK starts the Claude Code CLI bundled with it. To use the
`claude` you already have installed and signed in, pass
`--claude-cli "$(which claude)"` or set `SARATHI_CLAUDE_CLI`.

`sarathi init` checks that Claude Code is installed and has model access, and
reports only the names of variables it found, never their values. `init` makes
no model call itself; `init --docs` does, through `claude -p` unless you set
crossdep's own `CROSSDEP_MODEL` or `CROSSDEP_LLM`.

`--model` or `SARATHI_MODEL` picks the model; otherwise Claude Code's default is
used. `SARATHI_HOME` sets where the state database lives.

## Which steps call a model

Every model call goes through the same access, with the model above unless
noted. A run makes only the calls its [loop](loop.md) picks.

| Step | When | Tools | Cap |
| --- | --- | --- | --- |
| Loop planner | `--loop auto` (default); `rules` and `full` make no call | None | $0.10 |
| Discovery agent | When the planner picks `explore` | Sarathi's read-only lookups, MCP lookups | 10% of `--budget`, or `--explore-budget` |
| Relevance review | When discovery or a ticket found items, unless `--no-relevance` | None | not capped mid-call |
| Research | Business requests, or `--research always` | Read-only file tools, crossdep; web search and fetch only with `--research-web` | 6% of `--budget`, or `--research-budget` |
| Design | Business requests, new features, or after a failed attempt | Read-only file tools, crossdep | 6% of `--budget`, or `--design-budget` |
| Contract | Every code change, unless you pass `--contract` | Read-only file tools, crossdep | not capped mid-call |
| Council reviewers | When the planner picks a gate; `--council-model` | Read-only file tools | what is left of `--budget` after the reserve |
| Worker | Every code change | Claude Code's edit and shell tools, guarded | what is left of `--budget` after the reserve |
| Review checks, check refinement | When the contract has review checks; when the same checks fail twice | Read-only file tools | not capped mid-call |
| Security review | Every code change, once the checks pass; `--council-model` | Read-only file tools | 5% of `--budget` a round, or `--security-budget`; it may use `--budget-buffer` |

All of them count toward `--budget` (default $5). At $5 the shares are $0.50,
$0.30, $0.30 and $0.25. A stage with no flag may borrow up to one more share
from unspent budget; a flag sets a hard cap. One security round's cap is kept
back as a reserve. See [budget](concepts.md#budget). Caps are caps, not measured
costs; see [evidence](evidence.md) for what real runs cost.

## Building on Sarathi for others

If you ship something built on Sarathi to other people, such as a service, a
hosted agent or a team tool, its users need their own API key, gateway, Bedrock
or Vertex credentials. Anthropic's terms don't let third-party products offer
claude.ai sign-in, so a tool built on the SDK can't rely on a personal
subscription login.

## In CI

The repo's "Real model demo" workflow is manual only. It reads
`ANTHROPIC_API_KEY`, or `ANTHROPIC_BASE_URL` with `ANTHROPIC_AUTH_TOKEN`, from
repository secrets and caps the budget at $3. It runs the textkit demo or the robot-shop demo with
the default `--loop auto`, so the planner and the security review make calls
too.

## Credentials and checks

Sarathi never stores, prints or logs credentials. Contract checks run with
variables starting `ANTHROPIC_`, `CLAUDE_CODE_`, `AWS_SECRET` and `OPENROUTER`
removed from their environment. Other variables, including other AWS, Google
and GitHub credentials, and credential files in your home folder, stay
reachable, so run Sarathi in a container that holds only what the run needs.

**Next:** [CLI reference](reference/cli.md)
