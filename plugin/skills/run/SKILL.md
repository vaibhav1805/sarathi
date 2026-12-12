---
name: run
description: Hand a coding task to Sarathi, which derives a goal contract, gets the person's approval and works until its own checks pass. Use when the person asks to have Sarathi do a task, or types /sarathi:run.
argument-hint: <task>
---

Hand this task to Sarathi: $ARGUMENTS

1. Pick the repo. Sarathi works in one git repo per run. Use the repo this session runs in unless the
   task is plainly about another repo in the same workspace; if you can't tell which, ask the person.
2. Call the `start_run` tool of the `sarathi` MCP server with:
   - `task`: the person's request in their own words, plus facts they stated in this conversation.
     Don't add requirements, files or checks of your own; Sarathi reads the repo and asks what it needs.
   - `repo`: the path from step 1.
   - `budget_usd` or `open_pr` only if the person gave them.
3. Sarathi shows the person the goal contract in an approval dialog. Only the person answers it.
   Never run `sarathi approve`, never write an `approval.json`, and never answer for them. If the tool
   says the dialog could not be shown, show the person the contract and tell them to run
   `sarathi approve <job>` in their own terminal.
4. Tell the person in a line or two what happened: approved and running (with the job id), rejected,
   or waiting. Offer to check on it with `run_status`; don't poll in a loop.

If the `sarathi` tools are missing, tell the person to run `sarathi init` in their workspace (or
`pip install sarathi-agent` first) and restart Claude Code.
