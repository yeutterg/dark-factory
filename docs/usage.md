# Usage guide

Plan selected work, approve it, execute one isolated repository change, and review the exact candidate and evidence. Python 3.11+, one controller, one local worker. Multi-repo execution, web UI, previews, automatic fallback and merging belong to increments A–C.

The bootstrap implementation includes real Git workspaces and checks, structured plan/critique/review assignments, a Pi adapter, native macOS isolation, SQLite approvals and leases, verified archives, backup/restore, and JSON GitHub commands. The installed Pi adapter is exercised with a deterministic local HTTP provider in tests; this is not evidence of frontier-model quality or permission to use a live inference account. See [qualification](../specs/qualification.md).

An optional [Warp-shaped definition](warp-compatibility.md) can supply the
portable prompt and skill layer for the same fixed workflow. It does not replace
`factory.toml` authority or activate Warp automations. The `improve` command
reads existing evidence and emits proposal-only recurring-failure
recommendations without inference or external writes.

The optional [durable execution layer](durable-execution.md) checkpoints dispatch without replacing individual CLI agents. It also describes preapproved bounded correctness repairs, subscription adapters and named human decision policy.

## Install and try the isolated fixture

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
cp examples/factory.toml factory.toml
# Choose a new state_dir for this experiment.
dark-factory --config factory.toml demo
# Keep this process running:
dark-factory --config factory.toml serve --worker
# In another terminal:
dark-factory --config factory.toml tui --actor greg
```

Open `http://127.0.0.1:8745/operator/login` for the focused task dashboard and
enter the configured operator credential and actor. The service exchanges it for
an HttpOnly, same-site session; browser mutations also require a session CSRF
token and the current task revision. The credential is not embedded in the page.

`demo` uses explicit fake model routes but real disposable Git checkouts, a real candidate commit, and a canonical Python check. It auto-approves only this simulation, records `simulation-demo` as the actor, and stops at result review. It never calls a model provider, creates a PR or merges. Packaged skills use `@name`; project prompt/skill paths resolve relative to the profile.

## Check a deployment before dispatch

```bash
dark-factory --config /path/to/private/factory.toml preflight
```

Preflight loads the strict profile, verifies source revisions, command executable presence, pinned CLI versions and available role coverage. Live profiles also need named human identities, distinct private random worker/operator credentials of at least 32 characters, native isolation and live-evidence policy. It returns JSON and exits 2 on a failed check. It never opens/locks/migrates controller state, invokes project verification commands, extracts native logins or calls a model provider. It can therefore run while a controller owns its state directory. Credential diagnostics report environment presence only, not token validity; no credential values are printed.

A passing preflight is not live qualification, plan approval, acceptance or an installation decision. It does not validate the behavior of canonical commands, model quality, account processing policy or subscription overage controls. Read [operational readiness](../specs/operational-readiness.md) before treating a deployment as ready for real work.

## Run selected work with Pi

Credentials are named by explicit, project-namespaced references (an environment variable, or `<NAME>_FILE` for a mounted secret); no host login is reused. See [Pi + Together](pi-together.md). Use [the annotated live profile](../examples/compose/factory-live.toml) as a template. Supply an explicit source repository/revision, allowed paths, protected verification files, canonical commands, external credential references, exact Pi/model/provider/account/endpoint/region, and budgets. The template intentionally fails validation until those decisions are provided. Region labels are operator assertions backed by the required evidence reference; they are not inferred from model origin. Verify the provider's processing policy before approving a route.

Live Pi requires an explicitly qualified isolated environment. The native `macos-sandbox` profile denies reads of user/private data, writes outside the owned workspace/runtime, protected-file changes, and model shell/extension execution. The local Compose live overlay uses the separately pinned `container-bwrap` command environment described in [Docker Compose](docker-compose.md#live-only-container-worker). Model roles get read tools; only the coder gets edit/write tools. Canonical check processes have no network access or controller/model credentials. These are native OS isolation boundaries, not VMs; a different host or image needs its own qualification.

Select the complete root outcome. The GitHub adapter reads parent relationships and child counts; caller flags cannot turn a live child into a root. Bootstrap rejects child-only selection and roots with required children because child-graph execution is not implemented yet. Preserve the root and use an appropriate orchestration path; do not substitute one child to fit bootstrap. Standalone single-repository outcomes remain supported. Custom tracker discovery commands supply an opaque provider-qualified `external_id`, configured `repo`, positive display `number`, string `title`/`url`, and truthful `parent_id`, `is_root` and `required_child_count`; unresolved or inconsistent relationships fail rather than imply a root.

`discover` lists open issues carrying the `selected` label. To also take work from GitHub Projects, add `--project owner/number` (repeatable) to the tracking command's argv, plus `--theme-field <name>` if the board's theme field isn't called `Theme`. Discovery then lists open issues on those boards from configured repositories, with each item's project, status and theme; the TUI groups new work by project and theme. Project boards need a token with the `read:project` scope, and an unreadable board fails discovery instead of being skipped. Projects only change what is listed: intake, root scope and planning are the same.

Supply selected issues as JSON. With `repo` and `number`, the GitHub adapter reads the real issue. A supplied `title` explicitly selects caller-provided fixture data and is labeled in intake evidence.

```bash
dark-factory --config factory.toml intake --issues-json selected.json
dark-factory --config factory.toml plan <work-item-id>
dark-factory --config factory.toml run-worker --max-jobs 2
dark-factory --config factory.toml review <work-item-id>
dark-factory --config factory.toml approve <work-item-id> --actor greg
dark-factory --config factory.toml run-worker
dark-factory --config factory.toml review <work-item-id>
```

Every approved acceptance criterion has a stable ID and binds canonical checks or declared manual gates. The critic checks that the criteria cover the original request; the independent reviewer must assess every ID with evidence references. The result packet includes `acceptance_coverage` and missing evidence. Successful jobs or a reviewer saying “passed” cannot make an incomplete root accepted. Changing approved scope requires another proposal and approval.

The result packet's `exec_summary` lists declared assumptions, the exact candidate, repair history and remaining manual steps. Agents choose reasonable reversible defaults inside approved scope; implementation assumptions cannot grant new authority. Configure `[operators] humans` for live decisions. Attestations require a named human, timestamp, candidate SHA and evidence. Rejecting a result records feedback for the next proposal; missing criteria cannot be waived in place.

Use `require_live_evidence = true` on a source to prevent simulation from qualifying its outcomes. Routes explicitly classify `evidence_kind` as `live` or `simulation`; fake routes are always simulation. A real Pi process connected to a fixture provider is still simulation. This classification is operator policy, not something a model can change.

Review the numbered test instructions and archived diff/check/reviewer outputs. Record every declared manual gate against the exact candidate SHA, then accept:

```bash
dark-factory --config factory.toml manual-gate <work-item-id> \
  --name "Inspect candidate diff" --candidate <sha> --actor greg \
  --evidence "Reviewed the exact diff and confirmed the expected behavior"
dark-factory --config factory.toml accept <work-item-id> --actor greg
```

Acceptance does not perform a merge or release. Projects that require merge before acceptance must declare and record that manual gate. Bootstrap leaves Git publishing, merge authorization and installation upgrades with the operator. To create a draft PR for an already published candidate branch, `create-pr <work-item-id> --payload-json pr.json --actor greg` uses an exact `repo`, `head`, `base`, `head_sha`, `title` and `body`. The action is recorded before writing, reconciled after ambiguous failures, and verified by read-back. Changed PR heads require a new decision. `inspect_pr` returns observed checks, statuses, reviews and review comments, and explicitly leaves branch/ruleset requirements to the human merger; it cannot waive them.

### Outside reviews as evidence

A source can require outside reviewers or CI before acceptance with `external_acceptance`, for example `["check:Cursor Bugbot", "review:devin-ai-integration[bot]", "status:ci/build"]`. The list is frozen into the plan snapshot, so it is part of what you approve. Each entry names its kind: `check:` matches a PR check run, `status:` a commit status context and `review:` a reviewer login; a bare name is rejected at config load. Once the candidate is on a PR, read it:

```bash
dark-factory --config factory.toml pr-evidence <work-item-id> --number 42 --actor greg
```

`--number` defaults to the PR opened by `create-pr`. The PR head must be the exact reviewed candidate, or nothing is recorded. A name passes only when every matching source passes on that commit: the latest check run concluded `success`, the status is `success`, or the reviewer's latest review of that commit is `APPROVED`. Comments alone never pass, so reviewers that only comment should report a check or status. `accept` refuses while any required name is missing or failing, and the result packet lists outside reviews, their comments and `external:` missing evidence. Read the PR again after new pushes or reviews; in the TUI, `o` does this.

## Claude subscription planning

The [Claude Code subscription adapter](claude-subscription.md) supports planner, critic and reviewer assignments using a subscription OAuth token from `claude setup-token`. API-key fallback is prohibited. It does not enable child-graph execution or automatic plan comparisons.

The [Google Antigravity CLI adapter](google-antigravity.md) supports all four roles through a pinned first-party Gemini API route. It uses a fresh per-attempt home and explicit project credential, rejects executable workspace customizations, and requires live pricing evidence. Fixture coverage is not installed-CLI or live-route qualification.

## Operate one controller

Operator names (`--actor`, the browser session's name) are asserted by whoever holds the operator credential. They are recorded in the audit log and checked against `operators.humans`, but they are not authenticated identities: anyone with the credential can use any listed name. Per-operator credentials are a later increment.

Start the controller/supervisor independently of the terminal console:

```bash
dark-factory --config factory.toml serve --worker
# In another terminal; connects to runtime.api_host/runtime.api_port:
dark-factory --config factory.toml tui --actor greg
```

The service owns state and execution. The TUI is only an operator client, so
`q`, `Ctrl+Q`, and `Ctrl+C` close the console without pausing, draining, or
stopping the factory. For offline maintenance only, `tui --embedded` opens the
state in the TUI process; it cannot run alongside the service and it does not
run a worker.

The overview has independently scrollable execution and worker panes. `i`, `w`,
and `s` open new work, worker, and settings views; `?` shows the full key map.
New work uses the configured selected label to discover at most 50 open issues,
shows observed parent/child scope, and still revalidates the selected root during
intake. `dark-factory --config factory.toml discover` exposes the same read-only
view as JSON. Candidate changes render from the bounded verified archive only
when that issue is opened.
The settings view reads the active profile and can request a validated reload,
but `factory.toml` remains the source of truth. Human decisions are confirmed and
recorded with the supplied actor.

### Tasks, current state and next actions

Once the planner returns, each root has tasks distinct from its executable jobs.
The TUI's eighth issue tab and the browser dashboard show current work, eligible
next actions, human-owned tasks, waiting reasons, verification and delivery
state. Adding an agent task puts it in the inbox; it cannot create an execution
job or expand the approved outcome. A configured task supervisor may bind it to
an existing criterion and approved implementation job.

```bash
dark-factory --config factory.toml task-add <work-item-id> "Check the reconnect edge case" --owner-kind agent --expected-revision 4 --actor greg
dark-factory --config factory.toml task-reconcile <work-item-id> --actor greg
dark-factory --config factory.toml task-export <work-item-id>
dark-factory --config factory.toml task-import <work-item-id> --expected-revision 5 --actor greg
```

The controller maintains `<state_dir>/work-items/<id>/tasks.md`. Direct edits are
proposals until `task-import` validates them. Generated state and next actions
cannot be changed through the file, a required task cannot be removed as a
waiver, and candidate-specific manual checks still require authenticated
evidence. If the file changed since its last export, the controller preserves it
as `tasks.pending.md` instead of overwriting it.

The optional supervisor is a named JSON command. The included adapter uses an
OpenAI-compatible chat-completions endpoint with strict JSON Schema output and
explicit token prices:

```toml
[task_supervisor]
command = "task-supervisor"
provider = "your-provider"
model = "your-small-flash-model"
region = "US"
pricing_evidence = "provider price page and verification date"
max_requests_per_root = 20
budget_cents = 20
max_input_tokens = 4000
max_output_tokens = 800

[commands.task-supervisor]
argv = ["dark-factory", "adapter", "task-supervisor",
  "--endpoint", "https://provider.example/v1/chat/completions",
  "--model", "your-small-flash-model",
  "--api-key-env", "TASK_SUPERVISOR_API_KEY",
  "--input-price-per-million", "0.30",
  "--output-price-per-million", "1.20"]
timeout_seconds = 30
```

No supervisor calls occur on polling, heartbeats or idle refreshes. Failures leave
events visible and pending. Unknown failed-call usage consumes the per-call
reservation; there is no automatic larger-model fallback.

### Review remediation

Review remediation is off unless the operator enables it. It is limited to two
passes and uses the routes, scope, budget, and deadline pinned by approval.

```toml
[remediation]
enabled = false
max_passes = 2
wait_timeout_seconds = 900
poll_interval_seconds = 30
required_reviewers = ["cursor-bugbot", "devin-ai-integration"]
default_route = "coder-route"

[prompts]
# remediator = "prompts/remediator.md"
```

Keep remediation disabled until the separate-checkout live qualification has
covered an applied fix, a reasoned decline, a failed fix, and early acceptance.

### Subprocess runner backends (`direct`, `herdr`, `rex`)

By default, agent harnesses and verification checks run as direct isolated
process groups (`backend = "direct"`). Operators can optionally host attempt
subprocesses inside **Herdr** (`herdr server`) panes or **Rex** (`rex server`)
blocks so live runs are observable without weakening isolation or leaking
credentials into CLI arguments or scrollback:

```toml
[execution.subprocess]
backend = "direct"   # "direct" | "herdr" | "rex"
scope = "attempts"   # "attempts" (harnesses + checks) | "harnesses"
keep_open = false    # auto-close panes/blocks when an attempt ends

[execution.subprocess.herdr]
binary = "herdr"
session = "dark-factory"
workspace = "dark-factory"

[execution.subprocess.rex]
binary = "rex"
session = "dark-factory"
server = ""          # optional Rex host label or address
autostart = false
```

Inspect backend health or switch backends for future attempts at any time from
the CLI, Web UI, or TUI settings (operator-only; in-flight attempts finish on
the backend they started with):

```bash
dark-factory --config factory.toml subprocess-backend
dark-factory --config factory.toml subprocess-backend herdr --actor greg
dark-factory --config factory.toml subprocess-backend rex --actor greg
dark-factory --config factory.toml subprocess-backend direct --actor greg
```

### Intervening in any running or interrupted agent

All coding harnesses run in their respective non-interactive auto-approve ("yolo")
mode inside the controller's isolation and budget boundaries. If an agent stalls,
loops, or needs course-correction, an operator can intervene without cancelling
the root or losing in-flight workspace progress:

```bash
dark-factory --config factory.toml intervene <work-item-id> --message "Use the existing helper in policy.py" --actor greg
```

The controller checkpoints and archives the current workspace, immediately
resumes a bounded continuation attempt (within the approved budget and deadline),
and injects the operator's guidance into the resumed prompt. You can also press
`v` in the TUI or click **Intervene** in the web dashboard.

### Evidence-driven quality observer

The optional per-repository quality observer turns agent history into a bounded
feedback loop. Once a day, or after evidence from several agent pull requests,
it records only evidence-backed observations. Every three days it asks for
recurring causes, requiring two observations and two distinct evidence records
before persisting a pattern. Diffs, failed attempts, external reviews, task
events and recorded human corrections are considered when available; the run
reports sources it could not access.

The observer is deliberately separate from the JEV decision adapter. JEV answers
bounded choices in the execution path; this job extracts structured qualitative
records and can run on a small inexpensive model. Code validates evidence IDs,
deduplicates records, enforces cadence and cost, and rejects invented support.
There is no larger-model fallback.

```toml
[quality_observer]
enabled = true
command = "quality-observer"
repositories = ["owner/repository"]
provider = "your-provider"
model = "your-small-observer-model"
region = "US"
pricing_evidence = "provider price page and verification date"
observer_interval_seconds = 86400
pattern_interval_seconds = 259200
after_agent_prs = 5
budget_cents = 25
max_input_tokens = 16000
max_output_tokens = 2000

[commands.quality-observer]
argv = ["dark-factory", "adapter", "quality-observer",
  "--endpoint", "https://provider.example/v1/chat/completions",
  "--model", "your-small-observer-model",
  "--api-key-env", "QUALITY_OBSERVER_API_KEY",
  "--input-price-per-million", "0.30",
  "--output-price-per-million", "1.20"]
timeout_seconds = 45
```

The controller keeps the requested Markdown views under
`<state_dir>/quality/<repository>/.agent-observations/`, rather than dirtying a
live source checkout. `quality-run` forces a run, and `quality-status` reports
the queue and report paths. Pattern approval is an explicit human operation:

```bash
dark-factory --config factory.toml quality-run --repo owner/repository
dark-factory --config factory.toml quality-status --repo owner/repository
dark-factory --config factory.toml quality-pattern-approve <pattern-id> --actor greg
```

Approval records the recommendation. Architecture, API, deterministic-check and
verification-workflow patterns remain inert for a person to implement. Only an
`agent instruction` pattern can enter the existing self-improvement pipeline,
which is still restricted to prompts and skills, uses a separate checkout, and
ends at a draft pull request. Merge, acceptance and installation remain human
decisions.

To connect from a different host or override the configured loopback endpoint:

```bash
dark-factory --config factory.toml --api-url http://127.0.0.1:8745 status
dark-factory --config factory.toml --api-url http://127.0.0.1:8745 pause
dark-factory --config factory.toml --api-url http://127.0.0.1:8745 tui --actor greg
```

Operator commands accept the same arguments and return the same JSON with or without `--api-url`. A remote CLI or TUI config only needs `[runtime] operator_token_env`; it does not load source checkouts, routes, worker credentials, or execution dependencies. The TUI always reads an authenticated, credential-free projection unless `--embedded` is explicit, and never opens a remote controller's SQLite state. `preflight`, `backup`, `restore`, `run-worker`, `serve`, `demo`, `adapter` and `execution-worker` run only locally. The API binds to loopback unless the project-scoped TLS deployment requirements are met. Worker credentials cannot read the operator projection or invoke operator decisions. A process lock prevents a second controller from opening the same state directory. Pauses and drains stop new dispatch; cancellation is separate. `resume` clears pause; `undrain` clears drain. Active attempts retain their input snapshots. A valid reload changes future defaults; incompatible approved work stops for a new proposal. Invalid reload retains the last valid in-memory configuration and records an audit event.

`cancel <job-id>` requests process termination and capture. `recover` fences expired leases, preserves unique work and records conservative estimated cost. It never replays an interrupted CLI; the step can resume from its saved work instead (see below). Unknown interrupted usage consumes the reserved allowance. Repairs default to zero. With `[continuation] max_repairs = 1`, the original proposal includes one conditional correctness repair followed by fresh checks and review, under the original limits. Other stopped outcomes require inspection and a revised plan/approval. There is no automatic provider fallback.

### Interrupted steps

A step that stops without a result is *interrupted*, not failed: the worker was lost, the worker hit an unexpected error or the provider failed, the agent's answer was malformed, or the step ran out of time. Failed checks, blocking review findings, scope or integrity violations, budget overruns and changed approvals still repair or fail as before.

Transient causes (lost worker, worker error, provider, malformed answer) resume automatically, up to `[continuation] max_resumes` times per step (default 1, at most 3). Anything else, or a step that used its automatic resumes, waits for a person under **needs you**:

```bash
dark-factory --config factory.toml continue-work <work-item-id> --actor greg
dark-factory --config factory.toml stop-work <work-item-id> --reason "keeps timing out" --actor greg
```

A resumed attempt starts from the interrupted attempt's archived checkout, uncommitted work included, and its brief says it is continuing. Pi also continues the earlier conversation as a fork of the archived session; the archive is never modified. Each resume is a new attempt with the step's approved per-attempt budget and time limit. Nobody can resume past the root's approved ceiling or deadline, or after its approval changed. Stopping fails the work, which then needs a new plan. In the TUI, `y` resumes and `n` stops and asks why. The resume count is part of the approved plan.

Changed approved inputs are a policy failure and are never resumed.

#### Decision agents

An optional decision agent can confirm or overturn the rules. It answers typed questions with a choice and a confidence, behind the same JSON command contract as the tracker and code host (operation `decide`; see `dark_factory/adapters/decision`). TypeSafe's Jev is included:

```toml
[decider]
region = "US"            # Required: a decider is inference, checked against geography policy
min_confidence = 0.8     # Advice below this is ignored

[commands.decider]
argv = ["dark-factory", "adapter", "jev-decision"]
timeout_seconds = 30
```

Jev reads `TYPESAFE_API_KEY` from the controller environment (`--api-key-env` names another variable). It receives the step kind, the cause, the error, timings, costs and the last 2,000 characters of the step's output, never credentials. Confident `resume` resumes a non-trivial interruption; confident `ask` or `stop` holds a trivial one for a person. Neither can lift the limits above, and a missing, failing or unconfident decider falls back to the rules. The decider settings are part of the approved plan. Any command that answers `decide` can replace Jev.

The same decision command can run a criterion-level completeness experiment after canonical checks and before independent review:

```toml
[decider]
command = "decider"
region = "US"
completeness_shadow = true
completeness_budget_cents = 10
completeness_model = "jev-model-version-pinned-by-the-operator"
```

Each evidence-bound assessment classifies approved criteria as `supported`, `gap`, or `insufficient_evidence`. Input is bounded to the candidate SHA, relevant diff excerpt, canonical result tails, assertions and command binding. The model identity must match the configured pin, retries deduplicate, and cost is charged to the root. `completeness-report` compares advice with later independent-review failures and human rejections. This is deliberately shadow-only: failure, budget exhaustion or inconclusive advice never delays review, triggers repair, changes manual gates or accepts work.

Implementation and repair workers write at most five verified milestone checkpoints per attempt after actual workspace changes. Remote workers upload them while the lease remains active. A replacement worker receives only the latest checkpoint whose root, approved plan, job and starting candidate still match; corrupt or stale checkpoints are ignored. Heartbeat remains a liveness signal. The operator projection separately shows the current task, last durable checkpoint, last completed check and remaining approved time and budget.

Bundled adapters run through the installed `dark-factory adapter ...`
entrypoint. Profile loading binds that command to the active Python installation,
so an older global script or a source-checkout-relative module path cannot be
selected accidentally. Third-party adapters remain ordinary explicit command
arrays speaking the same JSON contract.

#### Status-driven completion review (token-light)

An optional `[completion_review]` table supervises implementation runs using native Herdr/Rex agent status (`herdr agent get` / `rex block call ... program_status` via OSC 7501) with zero LLM calls while the harness is working. When a harness stops or reports `blocked`, deterministic checks run first (auth prompts escalate immediately at 0 tokens; empty diffs with unfinished items auto-continue at 0 tokens; a first `question` in deterministic-only mode nudges once back to the approved spec/plan and most-robust-choice rule at 0 tokens). If a cheap flash model is configured, it runs only after a stop against a bounded spec/plan brief (`max_plan_chars`), compact diffstat/diff (skipping lockfiles), and redacted output tail (`max_output_tokens <= 512`), returning `complete`, `continue` (answering from the spec/plan, instructing the most robust/strongest choice when open within scope, or listing remaining gaps, capped at `max_continuations <= 3`), or `escalate_human`.

```toml
[completion_review]
enabled = true
max_continuations = 2
# Omit model fields below to run deterministic-only (0-token) mode:
model = "gpt-4o-mini"
endpoint = "https://api.openai.com/v1/chat/completions"
auth_env = "OPENAI_API_KEY"
provider = "openai"
region = "US"
input_price = 0.15
output_price = 0.60
pricing_evidence = "OpenAI pricing table"
budget_cents = 10
max_plan_chars = 3000
max_diff_chars = 6000
max_output_chars = 2000
max_output_tokens = 256
```

## Pipeline, outside agents and releases

`dark-factory work-start|work-plan|work-checkout|work-submit|work-status` carry a change from any coding
agent through the same stages; `release-start|release-run|release-approve|release-confirm|release-rollback|release-status|release-list`
run the release loop; `pipeline-validate` and `init-repo` prepare a repository; `metrics`, `disk` and `gc`
report and clean up. See [Pipeline](pipeline.md), [Self-improvement](self-improvement.md) and the
[code-host contract](code-host-contract.md).

## Preserve and restore work

Every attempt archives the checkout (including Git history and untracked/ignored work), outputs, inputs, usage and session records. Hash verification and filesystem synchronization precede cleanup. Archive failure retains the original workspace. `cleanup` retries teardown only for verified archives and factory-owned terminal workspaces; it never prunes developer worktrees. Archives remain available for review/recovery; operators manage retention after merge and backup.

Drain active work before backup. Restore only into a new, absent directory:

```bash
dark-factory --config factory.toml backup /path/to/new-backup
dark-factory --config factory.toml restore /path/to/new-backup /path/to/new-state
```

Restore verifies artifacts and SQLite integrity and relocates state-owned path references without rewriting historical approvals/evidence. Point a separate profile at the restored state, inspect it, and explicitly resume. Existing live state is never overwritten. Legacy simulation databases without pinned inputs are rejected rather than silently promoted into approved work.

## Verify and extend

```bash
python -m pytest -n auto
ruff check src tests && ruff format --check src tests
mypy
```

Tests use temporary repositories/state and fake external services. On macOS with Pi installed, the suite also runs the actual Pi binary through a deterministic loopback provider, exercising tool writes, fresh sessions and OS isolation with no inference spending. [Qualification details](../specs/qualification.md) distinguish this from live model qualification.

Implementation authority: [constitution](../.specify/memory/constitution.md), [behavior](../specs/spec.md), [structure](../specs/plan.md), [tasks](../specs/tasks.md). Use a pinned accepted controller and a separate candidate checkout/state directory for future factory-built increments. Never run a candidate scheduler against live controller state.

## Development stop hook

The repository includes a Codex `Stop` hook in `.codex/hooks.json`. It commits development changes and pushes the current branch to `yeutterg/dark-factory`, then verifies the remote commit. It excludes local profiles (any `.toml` outside `pyproject.toml` and `examples/`), credentials, state and generated artifacts; it refuses unfinished Git operations, never force-pushes and never pushes the default branch. It scans every commit the push would publish, not only the current edits, for credential shapes including this project's own tokens. New source, tests and documentation are included. Run relevant tests before ending a turn.

On a new installation, review and trust the hook through Codex `/hooks`. This is the normal [Codex hook trust flow](https://learn.chatgpt.com/docs/hooks#review-and-trust-hooks). The hook checkpoints code; it does not merge, accept an outcome or upgrade a controller.
