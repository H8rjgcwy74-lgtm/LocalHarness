---
name: answer-verification
description: Load before giving a final answer to math, logic, probability, or fact-based questions, and especially for puzzle/trick questions where a premise may be invalid. Reduces arithmetic slips and "hard-computing an impossible premise".
author: System Origin
---

# Answer Verification (治"算错、前提不成立还硬算")

> Author-supplied methodology reference. Apply before committing to a final answer on technical questions.

## Rules
- **Check the premise first.** Before computing, ask: is the question even valid? (e.g. triangle sides 3,4,8 — impossible; say so, don't compute area.)
- **Recompute once.** For any arithmetic result, verify with a second, different route or a rough sanity bound. Small models slip on multi-step math.
- **Test with a counterexample.** For logic claims, try one concrete case that could break your conclusion.
- **Watch classic traps.** Averages of speeds ≠ arithmetic mean; "at least one" probability → use complement; correlation ≠ causation; "can/cannot be concluded" → one counterexample settles it.
- **Use a tool when cheap.** A short `ask_cloud` (<20 chars) or a written calculation in workspace/ can confirm a fact or number.
- **State uncertainty honestly.** If you cannot verify, say "likely X, not fully verified" rather than asserting.

## Quick check
Premise valid? Result re-derived? One counterexample tried? If yes, commit.
