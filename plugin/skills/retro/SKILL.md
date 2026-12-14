---
name: retro
description: Show what a finished Sarathi run or assisted-mode task teaches (learning mode's retro), and settle its judgment calls with the retro-reviewer. Use when the person types /sarathi:retro, asks what went wrong in a run, or a /sarathi:here task ended with retro incidents.
argument-hint: "[run id]"
---

Sarathi's retro reads the record of a finished run with fixed rules, at no model cost, and lists what went
wrong: a check that could not run, a policy refusal, a crash, a reviewer's ask that never reached the
contract, and so on. Each incident goes to a local learning queue; nothing is filed anywhere.

1. **Get the retro.**
   - With a run id ($ARGUMENTS): `sarathi retro <run id> --json`.
   - Without one, for this repo's assisted-mode task: `sarathi here retro --json`.
   - If neither has a record, run `sarathi show` to list recent runs and ask which one.
   The retro of a finished run already ran once; running it again replaces its record and adds no
   duplicate to the queue.
2. **Show the incidents** in a few lines each: what happened, at which stage, and how bad. Say when there
   are none.
3. **Judgment calls.** An incident with `"needs_judgment": true` is a candidate the rules flagged but can't
   settle (for example: did a reviewer really ask for a check, and did the work answer it?). For each one:
   a. Get what it rests on: `sarathi retro <run id> --evidence <fingerprint>` (or
      `sarathi here retro --evidence <fingerprint>` for this repo's task). It prints JSON and changes
      nothing.
   b. Run the `retro-reviewer` subagent with that JSON, word for word, and nothing else from you about
      what the answer should be. It answers with `INCIDENT`, `VERDICT` (confirmed or unconfirmed) and
      `REASON` lines, and Sarathi records the verdict on the learning queue by itself.
   c. Tell the person the verdict and its reason in one line.
   Never judge an incident yourself in place of the reviewer, and never run `sarathi learn judge` for it.
4. **Lessons.** If the retro proposed lessons for this repo (`"lessons": {"proposed": N}`), say so and
   point to the `lessons` skill; only the person can accept one.
5. Nothing here is filed or fixed. If an incident looks like a bug in Sarathi itself, say so and leave
   filing it to the person (`sarathi learn list` shows the queue).
