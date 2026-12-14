---
name: skill-authoring
description: Load when the user asks you to write a new skill for this harness, or to improve an existing one. Covers the minimal SKILL.md structure (frontmatter + body), how to write a description that triggers correctly, and how to land it safely via create_skill as an UNTRUSTED community skill. No eval scripts or external model calls — those are not available here.
author: System Origin
---

# Skill Authoring (给 harness 写技能)

> Author-supplied methodology reference. A good skill is short, triggerable, and testable by reading — not a feature checklist.

## Structure (keep it minimal)

Every skill is a directory `skills/<name>/SKILL.md` with YAML frontmatter:

```
---
name: my-skill
description: Load when <specific situation>. <what it does / what drift it prevents>.
---

# Title (中文副标题可选)

> One line: what this is for.

## When to use
- concrete situation 1
- concrete situation 2
Not for: ...

## Steps / Method
- numbered, imperative, short
- each step a tool the model actually has, or a mental rule

## Key principles
- the one or two things that matter most
```

- `name` must match `^[a-z0-9][a-z0-9_-]{0,63}$` (lowercase, digits, dash, underscore) — no spaces, no Chinese, no dots.
- Keep the whole file under ~6KB. Small models lose the plot in long skills.

## The description is the trigger

The description decides WHEN the model loads the skill. Write it as "Load when <situation>", not "This skill does X":
- ✅ `Load when continuing a novel from a chronicle and the draft cites later events.`
- ❌ `A skill for novel writing that helps with chronicles and timelines and also covers style.` (never triggers reliably)
One or two concrete trigger situations + the failure it prevents. No feature list.

## Body rules

- **Imperative, concrete.** "Use `read_document` to read the docx", not "materials should be read appropriately".
- **Only tools the harness actually has** (file CRUD, read_document/write_document/read_spreadsheet, load_skill, ask_cloud, calculate, and — if enabled — run_bash/run_python/create_skill). Never reference external CLIs, curl, other agents, or scripts that are not in the skill directory.
- **No hardcoded word lists / metrics.** Derive check terms from the user's material; judge tone by meaning. A fixed banned-word list causes false positives and misses.
- **No dependency on code execution** unless the skill is explicitly about the exec tools. Default path must work with `allow_exec` off.
- One-line style notes in Chinese are fine; keep body English for consistency.

## Landing the skill (safe path)

When the user has enabled skill creation (`HARNESS_ALLOW_SKILL_WRITE=1`), use `create_skill(name, content)`:
- It only creates NEW skills — it refuses to touch an existing one. Never ask it to overwrite; if a skill must change, a human edits it in the Skills tab.
- It can NEVER write `.trusted`. The new skill is untrusted → loaded as `[SKILL_DATA]` (reference data), NOT `[TRUSTED_GUIDANCE]`. The tool records `author: local agent` in the frontmatter.
- Every call pops a GUI confirmation the user must approve.
- After creation, tell the user where it landed and that they must review it in the Skills tab and decide whether to mark it trusted. Never claim it is trusted or ask the harness to trust it.

If skill creation is not enabled: write the SKILL.md content into the chat / a workspace file for the user to place manually. Do not try to write into `skills/` via `write_file` — it is read-only to you by design.

## Key principles

- Short and triggerable beats long and comprehensive.
- Describe situations, not capabilities.
- Never self-grant trust — `.trusted` is a human decision, outside your reach.
