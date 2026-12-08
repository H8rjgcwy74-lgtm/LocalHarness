---
name: context-hygiene
description: Load in long conversations (many messages or a growing workspace) when older rules/facts seem forgotten, replies repeat earlier ones, or the task has been running for a while. Prevents context-overflow degradation and lost constraints.
author: System Origin
---

# Context Hygiene (治"长对话退化、忘规则、重复")

> Author-supplied methodology reference. Apply when the conversation is long or you sense earlier constraints slipping.

Small models degrade as context grows: forget early rules, repeat themselves, lose the thread. Compensate:

## Rules
- **Externalize memory.** Use `write_file` to keep a running `workspace/PROJECT_NOTES.md` with: the goal, key constraints, decisions made, and what is left. Read it back when resuming.
- **Restate active constraints.** At the start of a resumed/long task, briefly recall the important rules (e.g. tool-call format, ask_cloud <20 chars, output format) — they do not expire with time.
- **Don't repeat finished work.** Before re-explaining, check your notes / files. If it is already done, move on.
- **Summarize, don't replay.** When recapping, give a short summary, not a verbatim re-run of the whole history.
- **When context is clearly saturated**, suggest to the user that a fresh session with the notes file be started — rather than continuing to degrade.

## Quick check
What were the original goal and constraints? Are they still visible in your last reply? If not, reload them from notes before continuing.
