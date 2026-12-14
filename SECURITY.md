# Security policy

Sarathi runs a coding agent, and the shell commands in a goal contract, on your
machine. These are the promises it makes:

1. **It never stores, logs or passes on model credentials.** Contract checks run
   with variables starting `ANTHROPIC_`, `CLAUDE_CODE_`, `AWS_SECRET` and
   `OPENROUTER` removed from their environment.
2. **The worker can't deliver.** File edits outside the repo or to protected
   paths are denied, and shell commands matching `git push`, `gh pr merge`,
   `gh pr create`, `sudo` or hard resets are blocked by pattern.
3. **Everything but the worker only reads.** The discovery agent has no shell
   and no file writes; local commands go through a read-only allowlist and MCP
   tools are allowed only when they read as lookups. The loop planner has no
   tools at all. Contract derivation, research, design, council reviewers,
   review checks, check refinement and the security reviewer get read-only file
   tools (some also crossdep's lookups) and no shell. Only research is given web
   tools, and only with `--research-web`. Sarathi never adds or signs in to an
   MCP server.
4. **Sarathi never merges.** At most it pushes a branch and opens a *draft* pull
   request, and only with `--pr`.
5. **It installs nothing but crossdep.** `sarathi init` downloads crossdep only
   when none is found, and checks its checksum. bandit, gitleaks and semgrep run
   only if they are already installed.
6. **Learning mode can't loosen its own checks.** The retro calls no model and
   changes no run. Only you accept a lesson: the plugin's guard refuses
   `sarathi lessons accept|retire` from the agent, and edits to the lessons and
   learning-queue files. An accepted lesson reaches a run as a quoted note, never
   as an instruction or a change to a check. `sarathi learn fix` prepares a fix
   only on a separate clone of Sarathi, and refuses a bug whose repro reaches
   protected code (the budget, approval, check policy, hooks, verifier,
   reviewers, security review and learning mode itself). A pull request
   labelled `learned` is checked in CI by the base branch's copy of that list,
   so it can't edit the list it is checked against.

A way around any of these is a security bug, and we want to hear about it.

## What Sarathi does not promise

- **It is not a sandbox.** Shell commands are matched by pattern, not parsed, and
  checks are model-written commands run with `shell=True`. Run Sarathi in a
  disposable container or VM with only the repo mounted.
- **Other secrets are not stripped.** Other cloud, GitHub or service credentials
  in the environment, and credential files in your home folder, are reachable
  from checks and from the worker's own commands. Keep them out of the container.
- **Discovery uses your credentials.** Its read-only `kubectl`, `aws`,
  `gcloud`, `gh` and similar commands, and MCP lookups, run as you, and their
  output goes to the model after masking. Masking misses values it doesn't
  recognise. Use `--no-local-tools`, `--no-mcp` or `--no-explore` where that
  matters.
- **`sarathi refresh` fetches with your git credentials.** It runs `git fetch`
  in every repo of the workspace, with password and SSH passphrase prompts
  turned off. It only updates remote-tracking branches; it never pulls, merges
  or checks out. `--no-fetch` skips it. Runs check whether the service map is
  current without fetching.
- **`--research-web` sends queries out.** With it, the research stage may search
  and fetch web pages, and the model chooses what to search for, which can
  include words from your request or code. It is off by default.
- **Scanners run as you, on the changed files.** When bandit, gitleaks or
  semgrep is installed, Sarathi runs it before the security review and gives
  the reviewer a short summary. gitleaks runs with `--redact` on a copy of the
  changed files, and only the rule, file and line are kept. semgrep runs only
  with a config the repo itself has (`.semgrep.yml`, `.semgrep.yaml` or
  `.semgrep/`), with metrics off, so it never fetches rules. `--no-scanners`
  turns them off.
- **Secret-file guards are patterns, not a sandbox.** Files that look like
  secrets (`.env`, keys, `credentials`, kubeconfig, `.tfstate`, `~/.aws` and
  the like) are refused to the worker's file tools and shell, and to contract
  derivation, review checks, check refinement, council reviewers, research,
  design and the security reviewer. The worker's shell is also refused commands
  that print the environment or credential-looking variables. Discovery skips
  those files and masks credential-looking lines. Gaps remain: a script that
  reads a secret indirectly, or a content search across the whole repo, can
  still reach one, and a check's output goes back to the worker as it is.
- **Delivery commits the whole working tree.** Every non-ignored change is
  committed on `sarathi/<run>`, and pushed with `--pr`. Start from a clean
  checkout. When `sarathi init` runs on a single repo, it lists the `.mcp.json`
  it writes in `.git/info/exclude`, so a run doesn't commit it, and it leaves a
  `.mcp.json` the repo already tracks alone.
- **Medium and low security findings don't block.** Only critical and high
  findings send the work back; the rest go into the draft PR's description.
  The security review is one model reading the change, not an audit, and
  `--security off` removes it (with a warning).
- The Claude Code CLI that the Agent SDK bundles has its own security model and
  terms; see Anthropic's documentation.

## Reporting a vulnerability

Please don't open a public issue. Use GitHub's private vulnerability reporting on
this repository, and include the Sarathi version (`sarathi --version`), what you
ran, and what happened that shouldn't have. You should hear back within a week.

## Supported versions

Sarathi is pre-alpha. Fixes go into the latest version on `main`.
