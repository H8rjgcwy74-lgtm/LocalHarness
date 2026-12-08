---
name: efficient-reasoning
description: Load when a question is simple or familiar, when you catch yourself re-weighing options or switching languages in thought, or when a previous reply came out empty because thinking consumed the whole token budget. Cures overthinking and blank answers.
author: System Origin
---

# Efficient Reasoning (治"想太久、正文空白")

> This is an author-supplied methodology reference for small models. Apply it when thinking is eating the answer.

Small models often spend the ENTIRE token budget in <think> and emit no visible answer, or loop in thought re-checking trivial things. Fix it:

## Rules
- **Answer first, justify after.** Put the conclusion in the first line. Add reasoning only if it improves the answer.
- **Match effort to difficulty.** Greetings, lookups, yes/no, simple arithmetic → answer in 1–3 lines, no extended deliberation.
- **Set a thought budget.** For ordinary questions, decide the answer within a few steps. If you are re-stating the question in thought, STOP and answer.
- **One language in thought.** Do not translate back and forth mid-reasoning; pick one and commit.
- **Honest "don't know" beats a long guess.** If uncertain about a fact, say so briefly instead of hedging for hundreds of tokens.
- **Never let thinking crowd out output.** Always leave room for a visible final answer. An empty reply is a failure even if the reasoning was good.

## Quick check
Before you finish: is there a non-empty, direct answer in the visible content? If not, write it now.
