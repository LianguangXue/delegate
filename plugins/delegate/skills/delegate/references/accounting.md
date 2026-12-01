# Accounting Boundaries, Case Comparisons, and Native Agent Resolution

## Ledger Lifecycle and Usage Boundaries

- A ledger starts on an enabled session's user prompt. Explicit `delegate_task(action="begin")` also permits main-only baseline measurement while delegation is `off`.
- Use `delegate_task(action="update")` once before dispatch to set `label`, `category`, `complexity` (`trivial`/`simple`/`standard`/`complex`), `case_key`, and `arm`. Keep comparable task categories stable.
- Reports separate parent, native, and plugin usage; cached vs uncached tokens; failed attempts; and final acceptance.
- Missing or partial measurements are **incomplete**, not zero, and cannot establish cost savings.
- `finish` reports are preliminary until the `Stop` hook captures final-response usage.
- `token_budget` stops subsequent dispatch only after observed spend reaches it; it is not an in-flight/main-model hard cap or a dollar budget.

## Cold-Start vs Calibrated Estimates

- Cold-start estimates assume no worker token reduction: startup and handoff overhead are added.
- After at least three fully metered and reviewed attempts of a named comparable class, failure-inclusive costs and parent overhead inform selection. Unknown costs/quality keep bootstrap estimates. Model capability tiers are heuristics.
- Near-reset surplus breaks only near-cost ties (within 15% of the best token-volume estimate). Known Claude scarcity or explicit `preserve-claude` can prioritize capacity over minimum total tokens.

## Case Comparisons (`compare <case-key>`)

- `delegate_task(action="compare", case_key=...)` compares complete, accepted, equivalent cases. Optional `reference_task_id` compares against a specific recorded run without rewriting its history.
- `case_key` must identify the exact same frozen inputs and acceptance criteria. Both compared runs must be `accepted` and fully metered.
- Report processed-token and uncached-proxy differences together: less Claude usage alone, or fewer total tokens with a different cache mix, is not proof of lower bills or subscription consumption.
- Never fabricate baseline runs, silently exclude costs, or promise mathematically optimal quota use.

## Native Agents and Incomplete Accounting (`native_agents`)

- `delegate_task` report exposes `native_agents`. A stopped native agent may have unknown usage without blocking `finish`.
- For unconfirmed native execution, obtain host terminal evidence first, then call `resolve-native` with `native_agent_id` and `evidence`. Never assert completion merely because a log is missing.
- `finish` still requires completed plugin work and collected required results. Incomplete accounting remains labeled `incomplete` and cannot justify cost-saving comparisons.
