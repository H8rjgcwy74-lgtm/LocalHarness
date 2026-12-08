---
name: strict-format
description: Load when the user demands an exact output format — JSON schema, a specific tag/wrapper, word or character limits, a fixed template, or "only output X". Prevents format drift where the model adds prose, forgets the schema, or drifts after many turns.
author: System Origin
---

# Strict Format (治"格式漂移、多嘴、忘模板")

> Author-supplied methodology reference. Apply whenever the user specifies exactly how output must look.

Small models are exact at the start and sloppy after a long conversation. Hold the line:

## Rules
- **Quote the requirement back (silently) before answering.** What exactly was asked — JSON only? A tag? N words? No extra text? Restate it in your head.
- **For JSON:** emit ONLY a valid JSON object. No markdown fences, no preamble, no trailing comments. Validate braces/quotes.
- **For "only output X":** output nothing else — no explanation, no "here is your answer", no sign-off.
- **For limits (words/chars):** count roughly and stay under. Shorter is safe.
- **For templates:** fill every placeholder; keep every fixed line verbatim.
- **Never re-check format into a thought-loop** (see efficient-reasoning) — one check, then output.

## Quick check
Compare your final text against the requested format field by field. Strip anything extra.
