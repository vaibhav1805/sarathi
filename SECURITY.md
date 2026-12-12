# Security policy

Sarathi runs a coding agent, and the shell commands in a goal contract, on your
machine. These are the promises it makes:

1. **It never stores, logs or passes on model credentials.** Contract checks run
   with variables starting `ANTHROPIC_`, `CLAUDE_CODE_`, `AWS_SECRET` and
   `OPENROUTER` removed from their environment.
2. **The worker can't deliver.** File edits outside the repo or to protected
   paths are denied, and shell commands matching `git push`, `gh pr merge`,
   `gh pr create`, `sudo` or hard resets are blocked by pattern.
3. **Discovery only reads.** The discovery agent has no shell and no file
   writes; local commands go through a read-only allowlist and MCP tools are
   allowed only when they read as lookups. Sarathi never adds or signs in to an
   MCP server.
4. **Sarathi never merges.** At most it pushes a branch and opens a *draft* pull
   request, and only with `--pr`.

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
- **Secret-file guards are patterns, not a sandbox.** Every agent's file tools,
  review-council reviewers included, are refused secret-looking files, and the
  worker's shell is refused commands that name one or print credentials. A
  script that reads a secret indirectly, or a content search across the repo,
  can still reach one.
- **Delivery commits the whole working tree.** Every non-ignored change is
  committed on `sarathi/<run>`, and pushed with `--pr`. Start from a clean
  checkout.
- The Claude Code CLI that the Agent SDK bundles has its own security model and
  terms; see Anthropic's documentation.

## Reporting a vulnerability

Please don't open a public issue. Use GitHub's private vulnerability reporting on
this repository, and include the Sarathi version (`sarathi --version`), what you
ran, and what happened that shouldn't have. You should hear back within a week.

## Supported versions

Sarathi is pre-alpha. Fixes go into the latest version on `main`.
