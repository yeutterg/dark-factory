# Specification: Agent-Handoff Multi-Model Pipeline

Status: **draft specification (not yet implemented).** Extends [spec.md](spec.md) and [pipeline-plan.md](pipeline-plan.md).

## Purpose

Enable a bookend workflow where a developer's interactive coding agent (e.g. Google Antigravity CLI, Claude Code, Codex CLI) collaborates with the human to plan work, hands execution off to Dark Factory's multi-model native-CLI pipeline, and receives the verified result back for a final intent-aligned review before human acceptance.

```
Main coding agent (interactive)
  └─ Plan with human, choose approved stage routes, hand off via MCP
        │
        ▼
Dark Factory (autonomous, sandboxed, native CLIs per stage)
  ├─ Critique        (e.g. Claude Code / Opus)
  ├─ Human Approve   (pins plan, criteria, budget, and stage routes)
  ├─ Implement       (e.g. Pi / DeepSeek Flash)
  ├─ Build & Test    (canonical repo pipeline + checks)
  ├─ PR & External   (open/update draft PR; wait for Bugbot / Devin Review)
  ├─ Remediate       (bounded loop: triage & apply external findings, re-check, re-verify SHA)
  └─ Ready for Review
        │
        ▼
Main coding agent (interactive, via MCP)
  └─ Fetch review bundle, automatically review against original intent & plan,
     present concise verdict to human (or submit follow-up feedback / checkout)
        │
        ▼
Human Accept & Merge (recorded operator decision)
```

Core premise: native terminal coding agents are the best harnesses for their respective models. Dark Factory orchestrates them in headless, isolated, budgeted attempts while the developer's interactive coding agent owns the high-context bookends (initial planning and final review).

---

## Constitutional Alignment & Trust Boundaries

Every invariant in [.specify/memory/constitution.md](../.specify/memory/constitution.md) remains intact:

1. **Human approval owns intent.** The interactive coding agent holds only the contributor credential (`runtime.contributor_token_env`). It may create work, submit a draft plan, request routes from the approved catalog, inspect status/review bundles, and optionally submit follow-up patches. It can never approve plans, expand budgets/permissions, waive checks, or accept work.
2. **Models judge; code enforces.** Route selection, budget caps, geography checks, reviewer independence, remediation attempt limits, and commit-SHA evidence binding are enforced in controller code.
3. **No route or permission expansion.** Interactive route selection may only pick from routes explicitly defined, qualified, and enabled by the operator in `factory.toml`. Prompts and MCP arguments can never supply ad-hoc model names, endpoints, credentials, environments, or higher spending limits.
4. **Pinned at approval.** Selected stage routes are included in Packet 1 and hashed into `approved_digest`. Once approved, neither config reloads nor MCP calls can widen routes, budget, or permissions for the in-flight root.
5. **Evidence has exact inputs.** Every remediation commit invalidates prior check and external-review evidence; acceptance requires green checks and resolved external reviews on the exact final candidate SHA.

---

## 1. Execution Modes & Plan Handoff

Decouple *who drafts the plan* from *who implements the code*.

### Data model
Extend `external_work` (in `src/dark_factory/control/external_work.py` and SQLite schema) with:
- `execution_mode`: `"factory"` | `"external"` (default `"external"` for backward compatibility with existing `work-start` callers; recommended `"factory"` for MCP handoffs).
- `requested_routes_json`: optional JSON map of `{role: route_id}` requested by the contributor prior to plan approval.

### Dispatch behavior
- When `execution_mode == "external"`: existing behavior is preserved (`implement` waits for `work-submit`).
- When `execution_mode == "factory"`:
  - `plan`: if `proposal_json` was supplied via `work-plan`, consume it as the plan draft; otherwise dispatch the factory's `planner` route.
  - `critique`: always dispatched to the root's selected `critic` route (fresh context, native CLI).
  - `approve`: human approves Packet 1 (plan + critique + pinned stage routes + budget).
  - `implement`: dispatched to the root's selected `coder` route (native CLI in isolated sandbox) rather than waiting for `work-submit`.
  - `build` / `test` / `review`: run through the normal universal pipeline.

---

## 2. Per-Root Route Selection (MCP + UI/TUI)

Operators configure a catalog of approved routes in `factory.toml` under `[routes.<id>]` and default mappings under `[role_routes]`.

### Policy & validation rules
1. **Catalog-only:** Every requested `route_id` in `route_overrides` must exist in `cfg.routes`.
2. **Role capability:** `role` must be supported by the route's harness adapter and match `route.role` (preserving existing `execution/policy.py` rules, including the simulation-fake exception).
3. **Geography & qualification:** Selected routes must satisfy all live/simulation evidence, geography, and isolated-environment qualification checks required for the project.
4. **Independence:** When `require_independent_review` is active, the selected `critic` (if configured) and `reviewer` routes must remain independent of the selected `coder` route according to controller policy.
5. **Budget ceiling:** Selecting routes cannot raise the root's approved `max_cents` ceiling; each route's own `max_cents` remains enforced.

### Two selection surfaces over one mechanism
- **Interactive via MCP (at kickoff):**
  1. The main coding agent calls `work_routes` to retrieve the operator-approved catalog (filtered to safe metadata: `route_id`, `role`, `harness`, `model`, `effort`, `max_cents`, `is_default`, `evidence_kind` — never credentials, paths, or secrets).
  2. The main agent presents choices (or defaults) to the user during planning and passes `route_overrides` to `work_plan`.
  3. The controller validates `route_overrides` immediately and rejects invalid or unapproved combinations before critique starts.
- **TUI / Web UI (at Packet 1 approval):**
  - Packet 1 displays the effective route per stage (`critic`, `coder`, `remediator`, `reviewer`) and highlights any non-default selection.
  - Before recording `approve`, the operator may override any stage route from the same approved catalog via TUI/Web UI/CLI (`approve --route coder=...`).
  - Recording `approve` freezes the final route map into the root snapshot and `approved_digest`.

---

## 3. External PR Review Collection & Bounded Remediation

After `implement`, `build`, and `test` pass on a candidate commit, the factory pushes the candidate branch and opens/updates the draft PR.

### Configuration (`factory.toml`)
Add an optional `[remediation]` policy block (disabled unless configured or enabled per project):
```toml
[remediation]
enabled = true
max_passes = 2                    # hard code-enforced cap per root
wait_timeout_seconds = 900        # max time to wait for external reviewers per SHA
poll_interval_seconds = 30
required_reviewers = ["cursor-bugbot", "devin-ai-integration"]
# Optional dedicated route; falls back to the root's coder or reviewer-capable write route
default_route = "agy-remediator"
```

### Collecting actionable findings
Extend the code-host adapter contract (`docs/code-host-contract.md`) and `src/dark_factory/control/review.py` so PR evidence includes not only top-level check runs, commit statuses, and review states (`APPROVED` / `CHANGES_REQUESTED`), but also **unresolved review threads and inline comments** bound to `head_sha` (since bots such as Cursor Bugbot and Devin Review frequently submit findings under `COMMENTED` state).

Normalized finding record:
- `thread_id`, `author`, `commit_id`, `path`, `line`, `body`, `url`, `resolved` (bool).

### Bounded remediation loop
1. **Wait for external signals:** Poll (bounded by `wait_timeout_seconds`) until required external checks/reviewers have reported on the exact candidate `head_sha`.
2. **Assess:**
   - If all required external checks/reviews pass and there are zero unresolved actionable findings from required reviewers → transition to `ready_for_review` (handback).
   - If findings exist and `remediation_passes < max_passes` and root budget/deadline allow → dispatch a bounded `remediate` job using the root's pinned `remediator` route (e.g. `agy` with Gemini) inside an isolated workspace checked out at `head_sha`.
3. **Remediate attempt:**
   - Receives the approved plan, candidate diff, and the structured list of unresolved external findings.
   - Outputs code changes (if valid) and a structured disposition per `thread_id` (`applied`, `declined_with_reason`, `needs_human`).
   - Protected-path, diff-size, and scope rules apply identically to `implement`.
4. **Re-verify:**
   - If the remediator produced a new commit: run canonical `build` and `test` on the new SHA, push the updated commit to the draft PR, post concise disposition replies (if enabled by adapter), and return to step 1 for the new SHA.
   - If all findings were `declined_with_reason` with no code change, or `max_passes` is reached, or `wait_timeout_seconds` expires → do not loop further; transition to `ready_for_review` with unresolved items explicitly flagged in the review bundle.

---

## 4. Handback & Automated Review in the Main Coding Agent

Once the factory pipeline reaches `ready_for_review` (all checks green and external reviews clean, or remediation cap reached with explicit flags), the work is handed back to the originating coding agent.

### MCP Tool Surface (`src/dark_factory/mcp.py`)

All tools remain strictly contributor-scoped:

| Tool | Purpose |
| --- | --- |
| `work_routes` | List approved routes grouped by role (`critic`, `coder`, `remediator`, `reviewer`), with safe metadata and defaults. |
| `work_start` | Create/find root for `(repo, number)` with optional `execution_mode` (`"factory"` \| `"external"`). |
| `work_plan` | Submit draft `proposal`, optional `execution_mode`, and optional `route_overrides` (`{role: route_id}`). Triggers critique. |
| `work_status` | Return current stage, active route, check/remediation progress, blockers, and whether human approval or final review is needed. |
| `work_wait` | Bounded long-poll (`work_item_id`, `until_states`, `timeout_seconds`) returning when the root reaches a target state (e.g. `awaiting_approval`, `ready_for_review`, `blocked`, `failed`) or times out. |
| `work_review_bundle` | Return the commit-bound review packet for the main coding agent: `candidate_sha`, `base_sha`, `pr_url`, `approved_plan`, `diff` (or patch artifact ref), `check_results`, `external_reviews`, `remediation_log` (findings + dispositions), and `unresolved_items`. |
| `work_feedback` | *(Optional follow-up)* Submit structured review findings from the main coding agent to request one bounded factory remediation pass (subject to remaining root budget/cap), or direct the user to `work_checkout` + `work_submit` for local edits. |
| `work_checkout` / `work_submit` | Existing local-worktree escape hatch if the human + main agent choose to apply final tweaks directly. |

### Main-agent review flow
1. After `work_plan`, the main agent reports that critique/approval is pending (or waits via `work_wait` / background task / notification).
2. When the root reaches `ready_for_review`, the main agent automatically calls `work_review_bundle(work_item_id)`.
3. Using its full original conversation context, the main agent reviews:
   - Adherence to the original intent and approved acceptance criteria.
   - Code quality, edge cases, and diff cleanliness.
   - How Bugbot/Devin findings were resolved (and whether any `declined_with_reason` or `unresolved_items` need attention).
4. The main agent presents a concise verdict to the user (Packet 2 summary + recommendation).
5. The human records final `accept` (and merges) via TUI, Web UI, or CLI.

---

## 5. Implementation Scope (Modules Touched)

- `src/dark_factory/config.py`, `src/dark_factory/execution/policy.py`: validate `[remediation]` config and per-root `route_overrides` against approved catalog.
- `src/dark_factory/store.py`: schema migration for `external_work.execution_mode`, `external_work.requested_routes_json`, root pinned route overrides, and remediation pass/finding records.
- `src/dark_factory/control/external_work.py`: respect `execution_mode = "factory"` during `implement` dispatch; expose `work_routes`, `work_wait`, `work_review_bundle`, and `work_feedback`.
- `src/dark_factory/control/review.py` & GitHub code-host adapter: fetch PR inline review threads/comments bound to `head_sha`; evaluate unresolved findings; drive bounded remediation loop.
- `src/dark_factory/mcp.py`: expose new contributor-only MCP tools with strict schema validation.
- `src/dark_factory/ui/`: display and allow pre-approval editing of per-stage routes in Packet 1; display remediation history and external finding dispositions in Packet 2.

---

## Acceptance Criteria

1. **Plan handoff to factory execution:** A root created via `work_start(execution_mode="factory")` and `work_plan(proposal=...)` runs `critic`, pauses for human `approve`, and then dispatches `implement` to the factory's `coder` route without waiting for `work_submit`.
2. **Approved-only route selection:** `work_routes` exposes only operator-approved routes (no secrets/paths). `work_plan(route_overrides=...)` accepts valid approved routes, rejects unknown/unqualified/wrong-role/non-independent routes, and pins the final selection into `approved_digest`.
3. **UI/TUI route override before approval:** An operator can inspect and change proposed stage routes in Packet 1 before approving; post-approval config reloads or MCP calls cannot alter pinned routes for an in-flight root.
4. **External finding remediation loop:** Unresolved inline review threads from configured external reviewers on `head_sha` trigger at most `remediation.max_passes` bounded remediation attempts. Each new commit re-runs canonical `build` and `test` and re-verifies external reviewers against the new SHA; stale approvals never carry over.
5. **Handback review bundle:** When checks and external reviews settle (or remediation cap is hit), the root transitions to `ready_for_review` and `work_review_bundle` returns the exact candidate SHA, diff, check evidence, and external finding dispositions.
6. **Privilege boundary preserved:** No MCP tool can approve a plan, expand budgets/routes, waive checks, or record human acceptance.
