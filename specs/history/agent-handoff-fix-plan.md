# Agent-Handoff Pipeline: Fix Plan

Six phases, one PR each, fixing the remediation loop and approval gaps found in review of commits e557e8d and 13ecd6b. Remediation stays off until phase 5 passes.

## Decisions and ground rules

Three decisions are settled, so there are no open questions.

1. **Constitution:** amend it to allow operator-enabled remediation, at most 2 passes, inside the approved budget and deadline.
2. **Failed remediation:** restore the previous candidate and flag the failure.
3. **Early acceptance:** a human can accept while external reviews are still pending.

Ground rules:

- Work on a branch, not `main`, because the stop hook pushes the current branch.
- One PR per phase, merged in order.
- Keep `[remediation]` off until phase 5 passes.
- Every phase must pass ruff, mypy and the full test suite.
- Drain in-flight work before upgrading: any Python change invalidates existing approvals.

## Phases 0 and 1: harness, authority and approval

**Phase 0: test harness.** Script the fake remediator for change, no-op, broken check, scope violation, reviewer rejection, timeout and malformed output. Turn the review probes into failing tests, and land each with its fix.

**Phase 1: authority and approval.** Matters even with remediation off.

- **Opt-in:** `trigger_remediation` checks `enabled`, covering both `work_feedback` and the tick.
- **Execution mode:** dispatch, submit and status read the approved snapshot. `work_start` cannot change an existing root's mode; `work_plan` can only before the snapshot exists.
- **Routes:** one resolver for approval, dispatch, `work_routes`, `work_status` and `continuation()`. Approved roots read the pinned `effective_routes`. Reject planner and critic overrides at approval, since those stages have already run.
- **Reviewer independence:** the distinct-model check covers coder and remediator, including defaults. Remediators must be coder routes.
- **Diff access:** contributors must own the root to get its review bundle. Remove `diff_path` and mark truncated diffs.
- **Constitution:** add the amendment, and lower the `max_passes` config maximum from 5 to 2.

**Done when:** no contributor call can change what was approved or spend without opt-in.

## Phase 2: remediation mechanics

A remediation that changes code can currently never be accepted, because `accept()` fails with "candidate evidence is stale". This phase fixes that and the failure paths.

- **Acceptance blocker:** add a `superseded_by_remediation` job status. Once a pass has a verified candidate, the old check and review jobs stop being required. Cover passes that follow an earlier repair.
- **Safe failure:** store the prior candidate and job states on the pass. If any step fails, restore them and return to `awaiting_review` with a flag. Failed passes count toward the limit. Interruptions still use resume, and operator cancel still cancels.
- **Write access:** one shared `is_write_role()` helper for Pi, Codex, the worker and `cleanup.py`. Pi and Codex currently only allow writes for `role == "coder"`, so a remediator looks like a successful no-op. Test every write-capable adapter.
- **No-op detection:** compare the tree with the candidate, not just `git status`. A change the remediator committed itself is currently discarded.
- **Dispositions:** a missing or malformed result fails the pass. Only `applied` and reasoned `declined` close a finding. `needs_human` goes to the operator without retriggering. Reuse the fence handling in `parse_role`.
- **Budget:** reserve review money first, and refuse a pass that cannot fund both steps.

**Done when:** a remediation that changes code can be accepted, and every failure script leaves the earlier candidate acceptable.

## Phase 3: GitHub evidence

The GitHub REST comments payload has no `resolved` field, so resolved threads look open and replies become findings. Move to thread-level data.

- Fetch paginated GraphQL `reviewThreads`, and fail on incomplete data.
- Emit one finding per thread, with replies as context. Dedupe by thread across SHAs. Reopen only on a new reviewer reply.
- Require `required_reviewers` when remediation is enabled, and validate bot names.
- Cap comment size, and label comments as untrusted data in `remediator.md`.
- Limit remediation to contributor-started roots, and make sure each one's PR is updated. Exclude improvement roots.
- Update `code-host-contract.md`, which still says `push_branch` never updates a branch. Add contract and real-payload tests.

**Done when:** a GitHub-shaped fixture with resolved threads and replies produces exactly the open findings.

## Phase 4: handback and early acceptance

Handback waits for external reviewers, but a human can still accept early.

- Keep `awaiting_review`, with a per-candidate phase: `pending`, `settled`, `timed_out` or `capped`.
- Wait for all required reviewers or the timeout, then run one pass on the combined findings. PR publishing failures also time out.
- `ready_for_review`, `work_wait` and notifications follow the phase. `work_wait` is capped at 20 seconds server-side, and clients poll again.

**Early acceptance:**

- `accept` works while the phase is `pending`.
- The UI, TUI and CLI show which reviewers are outstanding and any open findings, then ask for confirmation. The CLI uses an explicit flag.
- The audit log and Packet 2 record who accepted, the candidate SHA, the phase, the outstanding reviewers and the open findings.
- Every existing `accept` check still applies: checks, independent review, manual gates and the required outside-review gate. Only the remediation wait is optional.
- Accepting and starting a pass are atomic: whichever commits first wins. Once a pass is running, acceptance waits for it to finish.
- Contributors still cannot accept.

**Done when:** tests cover accepting in each phase, both race orders, and a missing required outside review still blocking acceptance.

## Phase 5 and rollout: UI, docs, live qualification

- Replace the web JSON box with route dropdowns and inline errors. Show the remediation allowance in the approval packet.
- Add typed MCP schemas, the `[prompts] remediator` key and usage docs. Mark the spec implemented only now.
- Run live PRs with Pi, Codex and AGY covering a fix, a decline and a failed fix, in a separate checkout and state directory. Include one early acceptance.
- Enable `[remediation]` only after these runs pass.

**Done when:** all three harnesses complete the live scenarios without operator intervention beyond the approval and acceptance decisions.
