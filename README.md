<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.svg">
  <img src="docs/assets/logo-light.svg" alt="IGM Circuit Relay" width="300">
</picture>

# Inference Gateway Manager

**One engine. One model. One gateway.**

[Host setup](#install) · [Client setup](docs/clients.md#generic-openai-compatible-client) · [Agent/controller guide](docs/orchestration.md) · [Agent skill](skills/inference-gateway-manager/SKILL.md) · [Boot/recovery](docs/recovery.md) · [Transcription and embeddings](docs/auxiliary-services.md)

A small Linux control plane for **llama.cpp, Strata, Kyojin, DwarfStar (ds4), Gufo, Lucebox, ds4a, Halogen, Halogen Flash, Talus and Strixite**. Plain HTML/CSS/JavaScript UI; FastAPI API and streaming inference proxy, with optional CPU transcription and embeddings services and an optional remote stdio MCP adapter. No cloud inference, model download, shell-command API, or frontend build chain.

## What it does

- Explicit engine selection **before** model selection.
- Stops the previous engine, including tracked container children, and verifies native process exit before launching the next.
- PID/start-time identity plus Linux pidfds prevent signals being redirected by PID reuse.
- Refuses ordinary switches while work is active or native slot occupancy is unknown. Force is explicit and cancels inference or an in-progress model load.
- Admit one chat request per available slot and show waiting requests on the dashboard.
- Tracks requests, processing state, CPU, RAM pressure and Linux DRM GPU utilization/memory/temperature.
- Separate control and inference credentials. No credentials, argv or filesystem paths in the public catalog.
- Validated context and reasoning defaults through the GUI/API, password login with remembered browsers, and registration from existing host model files. See [controls and remote MCP](docs/features.md).
- An optional [maintenance lease](docs/maintenance-lease.md) lets a co-located job runner pause model loads while it uses the host's shared memory, with an operator override.
- Optional [engine updates and rollback](docs/engine-updates.md): check installed/upstream revisions, stage a selected version, explicitly verify a designated model and retain the previous version for rollback. Problem reports are reviewable GitHub drafts.
- [Generation metrics](docs/generation-metrics.md) report generation and prefill tokens/s, live and for the last request, in `/api/status` and on the dashboard.
- [Chat admission](docs/admission.md): each model queues extra requests by default, serves `X-IGM-Priority: interactive` before `batch`, can keep a calendar-driven number of slots free for interactive use, and shows the queue on the dashboard with operator pause, drop and abort.
- Optional CPU [transcription and embeddings](docs/auxiliary-services.md) (`/v1/audio/transcriptions`, `/v1/embeddings`) run beside the chat model whenever the recorded memory footprints of everything loaded fit. The chat model always has priority: loading one unloads only the services that no longer fit. Footprints are recorded automatically and can be calibrated from the dashboard; a chat model with no recorded footprint unloads the services. Services never load by themselves unless you opt in to guarded restore.
- Unknown counters remain null. RAM pressure is total minus available, **not model RSS**. Unified GPU memory counters may overlap RAM.

## Host versus client

- **Inference host:** Linux; runs IGM, the engines and local weights. Configure static launch commands, LAN restrictions and optional boot/recovery services here.
- **Client machine:** Windows, macOS or Linux; needs only an OpenAI-compatible client or HTTP-capable agent. All configured models share `http://GATEWAY_HOST:9000/v1` and the inference credential.
- **Trusted controller:** calls `http://GATEWAY_HOST:9000/api/...` with the control credential to discover, select, load and unload models. Ordinary workers should receive only the inference key.

`/` is the dashboard. `/v1` is an **API base URL, not a web page**; a browser GET can return 404. Test `/v1/models` with a Bearer header instead. Registering a model in a client does not load it; load through the dashboard or controller first. Chat requests use the available slots and wait in a bounded queue by default.

For a walkthrough, Windows credentials, a smoke test and status-code troubleshooting, see [client setup](docs/clients.md). For multiple agents, see [orchestration](docs/orchestration.md). Environment variables are a credential convention, not an automatic integration.

## Install

Release **v2.0.0** requires Linux with pidfd support, Python 3.11+ with venv/pip, and independently installed engines, GPU dependencies and model weights.

### Interactive host setup (recommended for a fresh installation)

Run as the unprivileged account that will own the gateway and engines:

```sh
git clone --branch v2.0.0 https://github.com/vkotios/inference-gateway-manager.git
cd inference-gateway-manager
bash installer/install.sh
```

Setup asks for an installation directory, any of the eleven supported engines, your models directory, loopback or specific LAN IP/subnet/hostname, manual, user-service or system-service startup, and optionally the CPU transcription and embeddings packages (default no). Review the summary before confirming. The default installation directory is `~/.local/share/inference-gateway-manager`.

The installer creates a private configuration and two separate random credentials: **control** for dashboard/lifecycle operations and **inference** for ordinary clients. It prints their owner-only file location and your selected dashboard and `/v1` URLs; retrieve the keys locally on the server and supply the appropriate key to each client. Dashboard password login is separate. Existing configurations, keys, environments and nonempty destinations are refused.

No service or model starts automatically. System-service mode prepares an unprivileged unit and prints administrator commands for review; recovery permissions require the separate helper setup. Models begin disabled: review executable paths and approved model roots, register existing weights, then explicitly load a model in the dashboard. Keep competing native engine autostart services disabled. MCP belongs on the separate client computer.

Follow the [complete installation walkthrough](docs/installation.md) for prompts, service commands, credentials, LAN access and first startup, then [client setup](docs/clients.md) or [MCP registration](docs/mcp-registration.md). `/v1` is the inference API base URL; open the root URL for the dashboard.

### Manual source or wheel installation

From a complete v2.0.0 checkout, use the following for manual setup. A [release wheel](https://github.com/vkotios/inference-gateway-manager/releases/tag/v2.0.0) can replace `pip install .`; obtain the matching example configuration separately. The interactive installer and documentation require the source checkout.

```sh
python3 -m venv .venv
.venv/bin/pip install .
cp examples/config.example.json config.local.json
.venv/bin/python -m gateway init-keys --output .local/credentials.env
# Edit config.local.json: paths, argv, enabled models, LAN IP and allowed networks.
set -a
. .local/credentials.env
set +a
.venv/bin/python -m gateway serve --config config.local.json --state-dir .local/state
```

Use the control key from the private credential file to log in, or enable [password login](docs/features.md#password-login-and-remembered-browsers). `init-keys` refuses to overwrite credentials. Restarts reuse those keys; installing or updating the package does not rotate them. Run one manager process/worker. All `*.local.json`, `.local/`, `.env*`, logs and weights stay out of Git.

### Existing installations and engine updates

Do not rerun the fresh-install installer over an existing deployment. Back up private configuration, credentials, state and the previous environment, test the new gateway package separately, then switch through the existing supervisor during idle maintenance. See [gateway upgrade steps](docs/installation.md#existing-installations-and-updates). Upgrading from 1.0.0 needs no configuration change; see the [changelog](CHANGELOG.md).

The opt-in [engine updater](docs/engine-updates.md) is separate from gateway upgrades. An administrator enrolls each engine with a trusted recipe. Check versions, stage a selected release, then explicitly authorize the designated model-load/inference tests before applying while idle. Normally one representative model per engine is sufficient; additional profiles can be selected when needed. The previous executable, environment and configuration are retained for rollback, including an offline configuration rollback command. A failed update can produce an editable GitHub issue draft for review; nothing is submitted automatically.

## Engine configuration

The [example configuration](examples/config.example.json) exposes eleven engine selections. The dashboard, HTTP API and MCP discovery populate from this configuration.

| Engine | Configuration ID | Example registration profile | Occupancy |
| --- | --- | --- | --- |
| llama.cpp | `llama` | GGUF | Native slots + gateway requests |
| Strata | `strata` | Native GGUF or Strata pack | Native slots + gateway requests |
| Kyojin | `kyojin` | EXL3 pack | Native slots + gateway requests |
| DwarfStar (ds4) | `dwarfstar` | GGUF | Gateway requests only |
| Gufo | `gufo` | GGUF, optionally with DFlash2 companions | Native slots + gateway requests |
| Lucebox | `lucebox` | DeepSeek V4 GGUF without a draft | Gateway requests only |
| ds4a (ds4fa fork) | `ds4a` | DeepSeek V4 Flash GGUF + native DSpark support GGUF | Gateway requests only |
| Halogen | `halogen` | Qwen3.8 27B `.hgn` checkpoint + tokenizer in Podman | Gateway requests only |
| Halogen Flash | `halogen-flash` | Qwen3.8-Flash-Next `.hgn` checkpoint + lookup table in Podman | Gateway requests only |
| Talus | `talus` | Qwen3.8 27B GGUF via `talus-server` + `talus-cli` | Native slots + gateway requests |
| Strixite | `strixite` | Qwen3.8-Flash-Next converted `.strixw` + tokenizer/ngram assets | Gateway requests only |

**ds4 and ds4a remain separate options.** The existing ds4 entry retains its `dwarfstar` ID and launch configuration. The `ds4a` entry uses the ds4fa fork and its own executable path, backend port and model ID.

Lucebox and ds4a model examples are disabled until configured. Their profiles offer 4K, 8K, 16K, 32K, 64K and 128K context selections, with a 32K default. These capacities are administrator declarations; validate memory fit and model compatibility on the target hardware. The ds4a profile requires a compatible native DSpark companion file; Lucebox's example runs without a draft.

Install the selected engines and weights independently, then edit paths, model IDs and approved model roots in the private host configuration. Registering a model does not load it: select the engine and explicitly load the model before inference. Gateway-only occupancy tracks requests through IGM and does not verify native idle; route all inference through the gateway.

See [Lucebox and ds4a integration](docs/lucebox-ds4a.md) for launch profiles, DSpark artifacts, process matching and acceptance steps, [Kyojin integration](docs/kyojin.md) for EXL3 setup and ROCm requirements, and [Halogen](docs/halogen.md), [Halogen Flash](docs/halogen-flash.md), [Talus](docs/talus.md) and [Strixite](docs/strixite.md) for the Strix Halo engine setups. Updating the source example does not update an installed gateway's private configuration or reload its process.

## LAN security

Defaults bind loopback. For LAN use bind **the specific private interface address**, add that host to `allowed_hosts`, and its subnet to `allowed_networks`. Keep every native engine loopback-only and use the gateway for inference. No reverse-proxy trust, wildcard CORS or arbitrary command execution is enabled.

HTTP is plaintext even on a LAN: use a trusted isolated LAN, SSH tunnel, or a TLS reverse proxy when confidentiality matters. Do not forward the port to the internet. A control key permits starting the administrator-configured programs; only trusted operators should receive it. Config files are trusted executable configuration, never client supplied. Firewall configuration is deployment-specific. For a TLS reverse proxy, preserve Host, add the browser-facing hostname to `allowed_hosts`, and set an exact origin such as `"allowed_origins": ["https://inference.example.lan"]`. Forwarded headers are not trusted; no wildcard origins are accepted. `allowed_origins` must be a list of exact HTTP/HTTPS origins with valid hosts and optional ports; credentials, paths (including a trailing slash), queries, fragments, whitespace and wildcard hosts are rejected at configuration load. Entries are not silently normalized; use the exact browser origin.

Startup refuses an unreadable/malformed `/proc/self/stat` or a PID different from `os.getpid()`, before manager initialization. Mount `/proc` from the manager's own PID namespace. This sanity check does not prove that detached container engines are visible or inspectable; permissions, ownership-tag forwarding and real container teardown still require acceptance testing.

## Boot and recovery

For the product's recommended boot-before-login system service, optional recovery buttons/API/CLI, scoped OS permissions and event-loop watchdog, see [unattended boot and recovery](docs/recovery.md). Recovery is disabled by default; the existing user-service example remains available.

The example is a **user systemd service**. Enabling it starts it with the user's service manager; enable lingering (`sudo loginctl enable-linger USER`) to start that manager at boot without an interactive login and keep it running after logout. Install the edited example in `~/.config/systemd/user/`, then use `systemctl --user daemon-reload` and `systemctl --user enable --now inference-gateway-manager.service`. Run as the engine-owning user, not root. Alternatively, a system service needs an explicit unprivileged `User=` and `WantedBy=multi-user.target`.

`Restart=on-failure` recovers from manager failures, subject to systemd restart-rate limits. Boot starts a fresh manager: configured `default.engine` and `default.model` are loaded asynchronously, not the last UI selection or interrupted inference requests. Without a default, the control plane starts unloaded. API availability does not prove that the default model is ready; check `/api/status`. Native engines must not have competing autostart services.

Boot recovery requires the machine to power on again, disks and model paths to be available without login, and any containers/GPU services to support headless operation. User-unit `After=network-online.target` alone does not guarantee host networking is ready; account for this when binding a specific LAN IP. Automatic power-on after AC restoration is a firmware setting, and a UPS reduces abrupt power loss. Service enablement is configuration evidence, not a tested power-loss recovery guarantee.

## API

Authenticate `/api/*` with the control credential using the `Authorization` header and `Bearer` scheme. The inference key can only access `/v1/*`. Control keys can also infer.

| Method | Endpoint | Body / behavior |
|---|---|---|
| GET | `/api/status` | Selection, phase, occupancy source, active requests, PID identities |
| GET | `/api/engines` | Sanitized engine/model catalog |
| GET | `/api/telemetry` | Real host counters |
| POST | `/api/engine` | `{"engine":"strata","force":false}`; stops old engine; does not load a model |
| GET | `/api/model/slots` | [Preview slot counts and memory estimates](docs/features.md#slot-preview) without loading the model |
| POST | `/api/model` | `{"model":"qwen3.8-flash-next","force":false}`; optional `engine`, `context`, `slots`, `reasoning` select validated settings |
| GET | `/api/model-files` | Browse administrator-approved model roots (control only) |
| POST | `/api/models/inspect`, `/api/models` | Inspect existing artifacts, then save a reviewed registration |
| POST | `/api/unload` | `{"force":false}`; stops engine, retains engine selection |
| GET | `/api/services` | CPU service state: enabled, loaded model, unloaded-for-chat reason, restore policy, measured footprints |
| POST | `/api/services/{transcription,embeddings}/{enable,disable,load,unload}` | `{}`; load takes `{"model":"ID"}` |
| GET, POST | `/api/services/settings` | Restore policy (`never`, `after_clean_shutdown`, `on_demand`) and restore delay; applied immediately |
| GET | `/api/footprints` | Recorded memory footprints and, per chat model, whether it is calibrated and fits with the loaded services |
| POST | `/api/footprints/record`, `/api/footprints/forget`, `/api/footprints/calibrate` | Record the loaded model now, forget a record, or reload a chat model at maximum context and record it |
| GET | `/v1/models` | Enabled models and loaded/unloaded status |
| POST | `/v1/chat/completions` | Transparent Chat Completions proxy, including raw SSE |
| POST | `/v1/completions`, `/v1/responses`, `/v1/messages` | Passed through only if the selected backend implements them |
| POST | `/v1/embeddings`, `/v1/audio/transcriptions` | OpenAI-compatible CPU services; need an enabled, loaded service model (inference key) |

Add `X-Client-Name` to label requests. Model IDs must match the currently loaded gateway model. Selecting a model in a coding client's picker **does not automatically switch the engine**. The optional MCP controller or an HTTP controller calls control APIs first. Controllers can send `X-IGM-Selection-ID` from status/load to refuse stale settings. Chat queues by default even with one slot. On HTTP 429, respect `Retry-After` (see [chat admission](docs/admission.md)). HTTP 409 means busy/invalid lifecycle (including unknown native occupancy on a non-force stop); inference uses 503 for unknown occupancy, and startup or shutdown failures also use 503; 401/403 means credential/role rejection. Startup may take several minutes; `/api/status` remains available while loading. A force-cancelled loader receives 409 and unload retains the selected engine without a startup-error message. Inference JSON must contain finite numbers and at most 128 nesting levels (invalid payloads return 400).

llama.cpp, Strata, Kyojin, Gufo, Halogen, Halogen Flash and Talus use native `/slots` in addition to tracked requests. DwarfStar (ds4), Lucebox, ds4a and Strixite use `probe: gateway_only`: processing is measured at this proxy, **not native slot telemetry**. Direct loopback callers bypass that measurement and must not be used. Never label this mode as verified native idle. An unmanaged native engine blocks loading; reconcile its supervisor/process externally rather than silently killing unrelated work. Native matchers detect conflicts, not ownership; use distinctive argv tokens for Python/module launches (for example `serve.server` for Strata). The manager owns its launched process, descendants and session members. Detached container-exec children must inherit `IGM_ENGINE_RUN_ID`; forward it explicitly with an administrator-configured argv argument such as `"IGM_ENGINE_RUN_ID={launch_id}"` to the container environment. A native match alone never authorizes signalling. Unreadable or missing ownership tags fail closed; check container permissions before relying on teardown.

## Clients

See [client configuration](docs/clients.md). The stable base URL is `http://GATEWAY_IP:9000/v1`; client credentials use the **inference** key, not the control key.

## MCP registration and agent guidance

Run the MCP adapter on the **client computer** that runs Claude or Codex; the gateway and model files stay on the Linux inference host. Replace `GATEWAY_HOST` with the local network IP of the computer running the gateway. Keep existing `IGM_CONTROL_KEY` and `IGM_INFERENCE_KEY` values; registration does not require new keys.

For Windows, use the [single setup package and walkthrough](docs/acceptance/README.md). [Command-based registration](docs/mcp-registration.md) avoids manual configuration for Codex desktop/native CLI and Claude Code. Claude Desktop chat uses its own configuration file; registering through Claude Code alone does not configure that chat surface. An installer that safely merges every client's configuration is not included.

Eight tools are offered: catalog, status, telemetry, load, unload and delegate, plus the read-only `gateway_services` and `gateway_footprints`. A chat load can unload the CPU services when they do not fit with it, so an agent should check those two before loading when other clients depend on the services. There is deliberately no MCP tool that enables, loads, unloads or calibrates the services.

The [agent skill](skills/inference-gateway-manager/SKILL.md) remains useful: **MCP supplies tools; the skill supplies the operating procedure.** It covers model selection, readiness checks, context planning and handing a coding task to OpenCode. The skill is in this repository, not in the Python wheel or the Windows acceptance ZIP, and MCP registration does not install it. See [skill installation](docs/mcp-registration.md#install-the-companion-skill) for Claude Code and Codex.

The [controller guide](docs/orchestration.md) documents the contract and coordination rules. Neither it nor the skill implements a scheduler, distributed lock or permission grant. `gateway_delegate` performs one text inference request; the parent coding client's terminal launches actual OpenCode sessions.

Before launching a worker, use the [context sizing procedure](skills/inference-gateway-manager/references/context-sizing.md): estimate the working set through the next milestone, reserve generation and growth space, choose a client window within the effective backend capacity, then adjust from measured usage and compactions. A 64k client can use a warm 256k backend without reloading. A smaller declared window alone does not guarantee faster completion; repeated compaction can make the task slower.

## Development

Install the development extra and Chromium once before running the browser workflows:

```sh
.venv/bin/pip install -e '.[dev]'
.venv/bin/python -m playwright install chromium
```

```sh
.venv/bin/python -m pytest -q
.venv/bin/ruff check gateway tests installer
.venv/bin/ruff format --check gateway tests installer
.venv/bin/python -m build
node --check gateway/static/app.js
node --check gateway/static/updates.js
bash -n installer/install.sh
```

Tests use disposable fixture servers, not simulated model benchmarks. Real engine acceptance is separate. Test an engine's tool calls and streaming before trusting a full coding workflow. No general tool-call compatibility claim is made.

## Prior art

[llama-swap](https://github.com/mostlygeek/llama-swap) and [llamactl](https://github.com/lordmathis/llamactl) were investigated for swapping/proxying engines. Their process-based proxy patterns informed the design, but no upstream code was copied. This implementation adds explicit engine-then-model control, PID-identity teardown and a small host dashboard. Engine licenses and model licenses remain independent of this project's MIT license.


### Correcting a contaminated chat memory measurement

The gateway tracks resident pages and driver-reported GTT allocations for live auxiliary workers, including decision processes under launchers. Chat accounting excludes their live contribution. Admission still respects measured peaks, administrator minimums and the separate available-memory check.

Earlier peaks remain in the ledger. If a peak includes another process, back up the ledger, unload the affected chat model and send an authenticated POST to `/api/footprints/forget` with e.g. `{"kind":"chat","key":"engine/model","context":524288}`. This removes measured records at that context across launch fingerprints for that key. Omitting context retains the original whole-key behavior. Reload the affected context alone and let it settle before checking combinations. Keep genuine request peaks.
