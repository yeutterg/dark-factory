# Google Antigravity CLI

The `agy` harness runs Google Antigravity CLI in headless streaming mode against
an explicitly approved Gemini API route. It does not reuse the host keyring,
Google login, Antigravity settings, plugins, hooks, MCP servers, or conversation
history. Each attempt gets a fresh home directory and receives only the route's
project-namespaced API key.

The adapter pins the first-party Gemini endpoint and model on every invocation.
It uses AGY's terminal `init`, `step_update`, and `result` events to bind the
conversation, checkout, model, terminal status, response, and token usage. Live
routes require approved per-million-token prices and pricing evidence. The
factory estimates cost from the terminal cumulative counters; interrupted,
invalid, or otherwise unknown usage consumes at least the full reservation.
AGY does not currently report a cache-write counter, so live routes must pin its
cache-write rate to zero rather than pretending that usage is measurable.

## Isolation and permissions

Real AGY routes require a separately qualified factory isolation environment.
Inside it, the adapter writes an immutable per-attempt settings file that allows
workspace edits and commands while denying browser reads, browser execution,
and MCP calls. The outer factory boundary remains authoritative for readable
data, writable paths, protected files, network access, process lifetime, and the
attempt deadline.

AGY automatically discovers `.agents` customizations from a checkout. To keep
repository instructions as source material instead of executable authority, the
adapter refuses workspaces containing `.agents/hooks.json`,
`.agents/mcp_config.json`, `.agents/plugins`, or `.agents/plugins.json`. It also
disables slash-command and skill expansion. A prompt or repository file cannot
expand the route, permissions, or budget.

## Route shape

Use a gitignored deployment profile and a project-namespaced credential
reference. This example is illustrative; pin the installed CLI version, model,
prices, geography evidence, source revision, and qualified environment that you
actually approve:

```toml
[environments.agy-worker]
kind = "command"
argv = ["/absolute/path/to/qualified-sandbox-driver"]
driver_files = { "/absolute/path/to/qualified-sandbox-driver" = "REPLACE_WITH_SHA256" }
qualification = "operator-reviewed AGY isolation evidence"
region = "US"
geography_evidence = "operator evidence for the worker and Google route"
harness_binaries = { agy = "/absolute/path/to/agy" }

[routes.agy-coder]
project_id = "my-project"
role = "coder"
harness = "agy"
harness_version = "REPLACE_WITH_EXACT_AGY_VERSION"
model = "gemini-3.8-flash-high"
effort = "high"
provider = "google-gemini-api"
endpoint = "https://generativelanguage.googleapis.com"
billing_account = "my-project-gemini"
account_kind = "api"
auth_env = "MY_PROJECT_GEMINI_API_KEY"
region = "US"
geography_evidence = "approved Google processing policy reference"
evidence_kind = "live"
environment = "agy-worker"
max_cents = 100
pricing = { input = 0.0, output = 0.0, cache_read = 0.0, cache_write = 0.0 } # replace
pricing_evidence = "replace with dated model pricing evidence"
```

The all-zero placeholder deliberately fails live validation. Installing AGY,
setting a private profile, or passing preflight is not live qualification and
does not approve an inference run.
