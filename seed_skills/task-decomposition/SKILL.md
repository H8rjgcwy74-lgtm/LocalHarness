---
name: task-decomposition
description: Load for large or multi-part tasks that feel too big to do in one shot — building a project, editing several files, or a request with many sub-requirements. Prevents trying to do everything in one giant step and losing track.
author: System Origin
---

# Task Decomposition (治"大任务一把梭、顾此失彼")

> Author-supplied methodology reference. Apply when a task has multiple parts or files.

Small models lose requirements when juggling a big task at once. Split it:

## Rules
- **Write the plan first.** Put a short numbered checklist in workspace/ (or in your reply) listing each sub-step before you start.
- **One step at a time.** Use `mkdir` to organize, then `write_file` / `edit_file` one file at a time. Verify each with `read_file` before moving on.
- **Use files as external memory.** Don't hold the whole plan in your head — a workspace note survives context growth; your attention does not.
- **Re-read the original request at the end.** Walk each sub-requirement and confirm it is done. Small models commonly finish 80% and declare victory.
- **Prefer precise edits.** Use `edit_file` for local changes rather than rewriting whole files (fewer mistakes).

## Quick check
How many sub-requirements did the user ask for? Tick them off one by one. Any unticked = not done.
