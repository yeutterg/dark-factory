---
name: dark-factory-setup
description: Set up Dark Factory for a repository, configure its isolated stdio MCP server with strong Rex/completion-review defaults, and answer common implementation questions safely without cross-repo leakage.
---

# Dark Factory Setup & Implementation Guide

Use this skill when onboarding a repository to Dark Factory, connecting it via stdio MCP (for example from an orchestrator), or answering implementation questions during a run.

## 1. Strict Anti-Leakage Boundary

- **Never leak orchestrator/external context into a target repo:** Only pass `<owner>/<repo>`-scoped issue numbers, titles, descriptions, and plans to `work_start` and `work_plan`. Never include internal orchestrator IDs, URLs, private notes, or unrelated repository names.
- **Keep profiles, credentials, and state untracked:** Store `factory.toml`, `tokens.env`, and `state_dir` outside the repository (for example `~/.config/dark-factory/<slug>/`).
- **No manual checkout required:** By default `init-profile` configures `remote = "https://github.com/<owner>/<repo>.git"` so Dark Factory manages its own bare mirror and isolated per-attempt worktrees automatically.
- **Self-improvement stays repo-scoped:** Keep `[improvement]` scoped to `repository = "<owner>/<repo>"` (`quality_observer` writes local meta-observations under `state_dir/quality/<repo>/` only, never into the target repo).

## 2. Fast Setup with Strong Defaults (Zero Manual Clone, Auto Internal Tokens)

1. **Generate an isolated profile + auto-generated `0600` internal `tokens.env`:**
   ```bash
   dark-factory init-profile <owner>/<repo>
   ```
   This configures `remote = "https://github.com/<owner>/<repo>.git"`, pins `linux_bwrap.py` SHA-256, enables `rex` (`session = "Dark Factory"`, `autostart = true`, `scope = "attempts"`) and token-light `[completion_review]`, auto-generates `DF_OPERATOR_TOKEN` / `DF_CONTRIBUTOR_TOKEN` / `<PROJECT>_WORKER_TOKEN` into `~/.config/dark-factory/<slug>/tokens.env`, and prints the exact `mcpServers` JSON snippet (with no manual token copy needed).
2. **Export only external credentials (`GH_TOKEN` scoped to `<owner>/<repo>` + your harness auth) & verify:**
   ```bash
   export GH_TOKEN="github_pat_..."
   dark-factory --config ~/.config/dark-factory/<slug>/factory.toml preflight
   ```
3. **Start controller + worker (spawns windows in your Rex client):**
   ```bash
   dark-factory --config ~/.config/dark-factory/<slug>/factory.toml serve --worker
   ```
4. **Use the self-guiding MCP loop (`dark-factory --config ... mcp`):**
   Call `work_next({})` first — it tells you the configured repository, any active work item, what is missing, and the exact next tool to call (`work_start` -> `work_plan` -> `work_wait` -> `work_review_bundle`). Every `work_status` response also includes `next_step`.
   Never approve, accept, merge, or widen `allowed_paths` from a contributor or MCP client.

## 3. Answering Common Implementation Questions

When a coding agent stops or asks a question during `implement`:

1. **Refer back to the approved spec/plan and repo conventions first:**
   Check the approved `proposal` (`summary`, `approach`, `acceptance`), `factory/x-dark-factory.yaml`, and the repository's `AGENTS.md`. If the spec/plan already specifies the behavior, answer directly and cite that requirement.
2. **If open within approved scope, take the most robust, strongest choice:**
   - **Validation & error handling:** Use strict schema/type validation and explicit errors rather than permissive fallbacks or silent ignoring.
   - **Compatibility & safety:** Preserve existing public APIs/contracts, enforce explicit bounds/limits, and never weaken sandbox, auth, or path-scope checks.
   - **Tests & verification:** Add focused unit/integration tests covering edge cases and run the repo's full lint, typecheck, and test commands before finishing.
   - **No stubs or shortcuts:** Never leave `TODO` placeholders, mocked-out core logic, or skipped assertions.
3. **When to escalate to a human (`escalate_human`):**
   Escalate only when the question requires missing external credentials (`auth`), an expansion of `allowed_paths` / `routes` / `budgets` / permissions, or a breaking product decision outside the approved plan.
