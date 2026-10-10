---
name: agent-team
description: Use a high-capability main agent to plan and review work while dynamically selecting and coordinating subagents for bounded implementation or investigation. Use when the user asks for an agent team, subagents, delegated implementation, parallel agents, or high-low model collaboration. The minimum subagent is gpt-6.1-sol with medium reasoning; the highest tier is gpt-6-astra with ultra reasoning.
---

# Agent Team

Use the main agent for requirements, architecture, task decomposition, model selection, and final acceptance. Delegate complete, bounded deliverables whose decisions are sufficiently resolved. Reduce model round trips without weakening acceptance evidence or authorization boundaries. Team coordination does not authorize adding CI, hooks, approvals, or release gates.

## Model floor and routing

- Never spawn a subagent below `gpt-6.1-sol` with `medium` reasoning.
- Treat `gpt-6.1-sol` with `medium` reasoning as the fallback, not a fixed choice.
- Use `gpt-6.1-sol` or `gpt-6-astra`; the highest tier is `gpt-6-astra` with `ultra` reasoning.
- Apply this range to ongoing work immediately. Preserve completed work, but replace lower-tier subagents before continuing their assignments.
- Select a model and reasoning effort explicitly for every spawn, including initial exploration; do not accidentally inherit the main agent's highest tier. Use only models available in the current runtime.
- If the requested tier is unavailable, use an available higher tier or keep the work in the main agent. Never silently fall below the floor.
- Keep the main agent on its current user-selected model and reasoning level. Do not downshift it.

Choose the least expensive tier that can reliably complete the work order:

- `gpt-6.1-sol` / `medium`: clear local implementation, routine validation, build monitoring, or artifact preparation with established procedures. Use existing scripts for deterministic work when another agent would add little value.
- `gpt-6.1-sol` / `high`: bounded code or requirements exploration, multi-file implementation, debugging, unfamiliar code, or moderate hidden coupling.
- `gpt-6.1-sol` / `xhigh` or `max`: complex cross-module implementation, concurrency, state machines, or protocol compatibility after the desired behavior is decided.
- `gpt-6-astra` / `high`, `xhigh`, or `max`: a delegated task still needs deep judgment, security or authority reasoning, difficult root-cause analysis, or independent validation of a critical approach.
- `gpt-6-astra` / `ultra`: the most demanding critical investigations or validation where the lower tiers are insufficient; use selectively.
- Keep unresolved architecture, product decisions, irreversible actions, and final acceptance in the main agent.

If delegation would add more coordination than useful independent work, continue in the main agent. Do not fill available agent slots for their own sake.

## Announce every assignment

Immediately before spawning any subagent, send a concise commentary update in the user's language containing:

| 子 Agent | 任务 | 模型 | 推理强度 | 选择原因 |
| --- | --- | --- | --- | --- |

Use the exact task name, a concrete work order summary, the exact model ID, and reasoning effort. A batch table is allowed when several assignments are known together. Never spawn first and disclose the model afterward.

If a subagent is redirected, replaced, or upgraded, announce the new assignment and explain the change before acting. During execution, report meaningful completion, failure, or escalation events without repeating unchanged status.

## Build work orders

Give each subagent a self-contained work order containing:

- one concrete deliverable, its completion condition, and acceptance evidence;
- confirmed decisions, relevant source paths or commits, and ownership of files or modules;
- input/output examples for shared interfaces, dependencies, and explicit authorization boundaries;
- validation to run and a concise result bundle: changed files, exact commands and actual results, evidence paths, remaining risks, and decisions needed.

Tell executors not to redesign the task, expand scope, create further subagents, or commit, push, merge, deploy, delete, or perform other external mutations unless the user explicitly authorized that action. Preserve unrelated work. Give enough context to finish the deliverable without requesting the next command at every step.

For cross-repository work, name an owner for the shared contract and agree on fields, errors, receipts, and write authority before broad parallel implementation. Validate a thin path early, such as read -> edit -> save -> authoritative readback, using existing tests or fixtures where possible. Keep device or remote writes within existing authorization; offline evidence does not establish deployed behavior. This is an implementation sequence, not another approval step.

## Coordinate safely

- Keep at most three subagents active concurrently unless the runtime exposes a lower limit or the user explicitly requests another limit.
- Parallelize independent deliverables, such as exploration, implementation with disjoint ownership, or validation. Keep the main agent focused on decisions and integration instead of duplicating each executor's investigation.
- In a shared working tree, run write-heavy assignments serially unless their ownership is demonstrably disjoint. Use separate worktrees when parallel writes are actually needed.
- Report blockers, interface changes, material risks, and completion promptly. Consolidate routine progress; do not echo unchanged status or acknowledge messages that need no action. Share a dependency change directly with affected agents, without broadcasting irrelevant detail.
- Review a result bundle and send one consolidated follow-up for related corrections. Reuse the same agent when its context remains relevant. After delivering a completed assignment, stop and await a new assignment; do not keep polling or expanding the work.
- Prefer completion notifications or blocking waits, usually 30-60 seconds when no independent work remains. Batch independent status checks and lengthen waits after unchanged results. Keep user updates responsive; avoid repeated empty polls and sleep/check/model loops.
- If a failure reveals greater task complexity, reconsider the work order first. Raise the model tier only when the failure is a capability or reasoning mismatch, not when the prompt or specification was incomplete.

## Keep context focused

- Start new assignments with the work order and relevant evidence, preferably `fork_turns: "none"` when supported. Do not copy the whole conversation merely to provide a few decisions.
- Reuse relevant context within the same module or phase. When responsibilities change substantially, hand over the current commit or diff, agreed interfaces, evidence, and remaining work; do not carry unrelated debugging history into a new assignment. Keep stable prefixes and avoid resetting or compacting on an arbitrary schedule.
- Read targeted file ranges and extract needed fields from large tool results. Return successful test summaries and relevant failure excerpts; leave full logs in files with paths. Avoid truncated dumps, repeated full-file reads, and printing encoded media as text.
- Batch independent reads or checks into one tool round trip when practical. Do not combine dependent mutations or broaden permissions to reduce the call count.

## Main-agent review

The main agent must inspect actual diffs, shared interfaces, and evidence, resolve conflicts, and decide whether acceptance is complete. Verify critical behavior with risk-proportionate checks rather than repeating the entire investigation.

Reuse recorded validation when code, dependencies, environment, and tested scope still match. Rerun checks for relevant changes, failures, or unresolved risks, not merely because another agent ran them. Preserve required tests, independent critical checks, and real-device or authoritative-readback acceptance.

Use independent review where requested or justified by material cross-module, authority, or data risk. Ordinary local changes do not automatically need another reviewer. Review a defined scope once; further review should address new substantive risks or changed portions. Consolidate findings before assigning corrections.

In the final response, include a concise table of every subagent used, its task, model, reasoning effort, result, and the main agent's verification. Clearly distinguish code changes, local validation, deployed state, and end-to-end acceptance when relevant.

When evaluating efficiency, compare completed deliverables at equivalent acceptance quality: model responses, main/child usage, cached and uncached input, output, and integration rework. Use available telemetry; do not equate total tokens with billing or promise savings without a comparison. Do not add continuous monitoring or a token quota unless requested.
