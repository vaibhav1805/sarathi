---
name: here
description: Work on a coding task in this session under a Sarathi goal contract (assisted mode). Use when the person types /sarathi:here, or asks to have Sarathi's checks applied to work done right here instead of a background run.
argument-hint: <task>
---

The person wants this task done here, in this session, with Sarathi's goal contract deciding when it is done: $ARGUMENTS

Say once, in a sentence, that this is Sarathi's **assisted mode**: you do the work in this session, and
Sarathi adds a checked contract, a Stop hook that keeps you working until its checks pass, and a hook
that keeps you out of protected files. It has no per-call cost cap and no reviewers you can't see; for
those, the person can use `/sarathi:run` instead.

Everything you need is in this plugin's skills and the `sarathi` command. Never read Sarathi's own
source code, or any file outside this repo, to learn how Sarathi works or what a contract looks like.

0. **Put the task on record.** Run `sarathi here begin --prompt "<the person's request>"` before anything
   else. From then on, each time you finish a step below, run `sarathi here note <step> "<one line>"`
   (steps: `research`, `design`, `contract`, `work`, `review`) saying what was found or decided. The
   person's audit panel shows these rows, so keep them true and short. Sarathi logs the contract, the
   person's decision and every run of the checks by itself.
1. **Research first, always.** Use the `research` skill on every task, however small it looks: say what
   the request means, who it is for and what a finished version must do. For a new product, site or
   feature that includes the product and UX research the skill describes (who uses it, comparable
   products, what a professional version needs). Then record the findings with
   `sarathi here note research "<findings>"`. Sarathi refuses a contract until a research note of at
   least 80 characters is on record for the task.
   Then use the `design` skill for a new feature or an unclear change (skip design for small, plain
   fixes) and note it too. Keep both short; they feed the contract.
2. **Write the goal contract** with the `goal-contract` skill. `sarathi here schema` prints the JSON
   format and an example; use that, not Sarathi's source. Save the JSON to a temporary file outside
   the repo, then run `sarathi here propose <file> --prompt "<the person's request>"`. If Sarathi
   rejects it, fix what it names and propose again.
3. **Ask the person to approve.** Show them the contract Sarathi printed and ask them to type
   `! sarathi here approve` at their prompt (or `! sarathi here reject`). Never run `sarathi here
   approve`, `reject` or `stop` yourself, never write under Sarathi's state folder, and never say the
   contract is approved until `sarathi here status` says so. Wait for them.
4. **Do the work** the way the `work-to-contract` skill says. When you try to finish, Sarathi's Stop
   hook runs the contract's checks; if any fail it tells you which, and you keep going. Don't edit the
   checks or protected files to make them pass.
5. **Review before you report.** Once every check passes, run the reviewers as subagents on the change:
   `council-scope`, `council-tests` and, when the change touches other services, `council-impact`; and
   always `security-reviewer`. Note each verdict (`sarathi here note review "<seat>: <verdict>"`). Fix any
   blocker they raise, then finish again so the checks re-run.
6. **Report** in a few lines: what changed, that Sarathi's checks pass (or which still fail), anything
   the reviewers noted, and that nothing was committed or pushed unless the person asked.
