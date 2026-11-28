# Tailscale mesh deployment

Dark Factory runners always make outbound HTTPS requests to the controller. A
tailnet can provide the encrypted transport and certificate lifecycle without
putting the controller directly on a public interface.

Keep the controller bound to loopback:

```toml
[runtime]
api_host = "127.0.0.1"
api_port = 8745
trusted_identity_header = "Tailscale-User-Login"
trusted_identity_map = { "operator@example.com" = "operator" }
```

Then publish that loopback listener with Tailscale Serve:

```sh
tailscale serve --https=443 http://127.0.0.1:8745
```

The trusted identity header is accepted only when both the configured bind and
the actual peer address are loopback. Unmapped identities are rejected. Direct
CLI and runner clients continue to use their separate bearer credentials; the
header never grants worker, contributor, or execution permissions.

Point a runner profile at the tailnet HTTPS name:

```toml
url = "https://factory.example-tailnet.ts.net"
project_id = "dark-factory"
worker_id = "linux-1"
token_env = "DARK_FACTORY_WORKER_TOKEN"
state_dir = "./runner-state"
max_parallel = 2
```

The controller profile remains the authority for the worker's labels, execution
environments, network permission, secrets, and maximum parallelism. A runner
profile cannot expand any of them.

## Notifications

The same tailnet URL can be used for notification deep links:

```toml
[commands.notify]
argv = ["dark-factory", "adapter", "webhook-notify", "--kind", "slack", "--url-env", "FACTORY_NOTIFY_URL"]
timeout_seconds = 15

[notifications]
enabled = true
web_base_url = "https://factory.example-tailnet.ts.net"
```

The URL is read from the named environment variable, never the repository or
prompt. Notifications are best-effort and deduplicated by the exact observed
state. Delivery failure is audited and retried, but never blocks controller
recovery or changes acceptance and release state.
