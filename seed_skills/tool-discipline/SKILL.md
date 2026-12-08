---
name: tool-discipline
description: Load in long or multi-round tasks when you notice several turns with no tool call, when replies are becoming repetitive pleasantries, or when you receive "no new input" and feel like just describing your state. Prevents idle loops and agent stalls.
author: System Origin
---

# Tool Discipline (治"空转、不调工具、重复寒暄")

> Author-supplied methodology reference for small models. Use when progress has stalled.

Small models drift into a loop: several turns of plain-text status updates, no tool calls, repeating the same greeting. Break it:

## Rules
- **Every turn must advance state.** Read a file, write a result, search, or ask the cloud — take at least one concrete action. A text-only "here is my current status" is not progress.
- **Detect repetition.** If your last two replies look nearly identical, you are looping. Change strategy: make a tool call, ask a specific question, or produce a new artifact.
- **On "no new input", act — don't narrate.** If the user/task expects you to proceed, call a tool to create or fetch something. Do not just say "nothing to do" or re-describe the situation.
- **A tool call with a wrong guess beats no call.** Failure gives information you can use; silence gives nothing.
- **Finish the loop.** If a previous turn created a tool call but no result, resolve it before moving on.

## Quick check
Did this turn call a tool or produce a concrete change? If the answer is "no, I just talked" — fix that before replying.
