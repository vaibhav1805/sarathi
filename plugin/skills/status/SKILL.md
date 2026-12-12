---
name: status
description: Show where Sarathi runs stand. Use when the person asks how a Sarathi run is going, or types /sarathi:status.
argument-hint: "[job id]"
---

If a job id is given ($ARGUMENTS), call the `sarathi` MCP server's `run_status` tool with it.
Otherwise call `list_runs`, then `run_status` for the newest run that is not finished.

Answer in a few lines: the state, the cost so far, what it waits on, and the branch or PR when done.
If a run is waiting for approval, call `approve_contract` so the person sees the dialog again;
never approve it yourself.
