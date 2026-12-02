---
name: dark-factory-setup
description: Set up Dark Factory for a repository, configure its isolated stdio MCP server with strong Rex/completion-review defaults, and answer common implementation questions safely without cross-repo leakage.
---

# Dark Factory Setup & Implementation Guide

Use this skill when onboarding a repository to Dark Factory, connecting it via stdio MCP (for example from an orchestrator), or answering implementation questions during a run.

## 1. Strict Anti-Leakage Boundary

- **Never leak orchestrator/external context into a target repo:** Only pass `<owner>/<repo>`-scoped issue numbers, titles, descriptions, and plans to `work_start` and `work_plan`. Never include internal orchestrator IDs, URLs, private notes, or unrelated repository names.
- **Keep profiles, credentials, and state untracked:** Store `factory.toml`, `state_dir`, and tokens outside the repository (for example `~/.config/dark-factory/<repo>/factory.toml` and `~/.local/state/dark-factory/<repo>`).
- **Use a dedicated checkout:** Point `[sources."<owner>/<repo>"].path` at a separate clean clone rather than your active interactive editing tree.
- **Self-improvement stays repo-scoped:** Keep `[improvement]` scoped to `repository = "<owner>/<repo>"` (`quality_observer` writes local meta-observations under `state_dir/quality/<repo>/` only, never into the target repo).

## 2. Fast Setup with Strong Defaults

1. **Initialize the repository pipeline (on `main`):**
   ```bash
   dark-factory init-repo /path/to/dedicated-checkout
   # Edit factory/x-dark-factory.yaml to match the repo's build/test/lint commands, commit to main, then:
   dark-factory pipeline-validate /path/to/dedicated-checkout
   ```
2. **Generate an isolated profile with strong defaults (`rex` + `local-bwrap` + `completion_review`):**
   ```bash
   dark-factory init-profile <owner>/<repo> --checkout /path/to/dedicated-checkout
   ```
   This pins `linux_bwrap.py` SHA-256, configures `rex` (`session = "Dark Factory"`, `autostart = true`, `scope = "attempts"`), enables token-light `[completion_review]`, and prints the exact `mcpServers` JSON snippet.
3. **Export credentials & run preflight:**
   ```bash
   export DF_OPERATOR_TOKEN="$(openssl rand -hex 24)"
   export DF_CONTRIBUTOR_TOKEN="$(openssl rand -hex 24)"
   export GH_TOKEN="github_pat_..."   # fine-grained PAT scoped ONLY to <owner>/<repo>
   dark-factory --config ~/.config/dark-factory/<repo>/factory.toml preflight
   ```
4. **Start controller + worker (spawns windows in your Rex client):**
   ```bash
   dark-factory --config ~/.config/dark-factory/<repo>/factory.toml serve --worker
   ```
5. **Run contributor workflow via MCP (`dark-factory --config ... mcp`):**
   `work_routes` -> `work_start` -> `work_plan` -> *(human approves)* -> `work_checkout` / `work_submit` (external mode) or wait (factory mode) -> `work_status` / `work_review_bundle`.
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
