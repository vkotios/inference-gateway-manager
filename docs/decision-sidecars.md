# Decision workers

Configure auxiliary.decisions in the administrator JSON. Omit it to disable the feature.
Use the dashboard to enable the service and load one model. The existing auxiliary
restore policy applies. Disable stops the idle worker. If busy, retry after the current request completes (409). No implicit model
substitution occurs. Review thresholds whenever you select a different model.

```json
{
  "auxiliary": { "decisions": {
    "max_queue_depth": 8,
    "request_timeout_s": 30,
    "models": {
      "joey": {
        "backend": "llama_server", "plane": "cpu", "threads": 8,
        "runner": "/opt/decision/llama-server", "path": "/models/joey-1-Q4_K_M.gguf",
        "upstream_model": "joey-1", "context": 4096, "max_options": 10,
        "load_bytes": 3000000000, "request_bytes": 1500000000
      },
      "flash": {
        "backend": "gufo_decision", "plane": "gpu",
        "runner": "/opt/decision/gufo", "path": "/models/pplx-decider-flash-v1.3-Q8_0-bf16out.gguf",
        "upstream_model": "pplx-decider-flash-v1.3", "context": 8192,
        "load_bytes": 8000000000, "request_bytes": 3000000000
      }
    }
  }}
}
```

Budgets are example floors. Account for peak workspace, shared memory and device
allocations before enabling. CPU workers use an address-space limit. GPU drivers reserve large virtual ranges, so GPU admission relies on configured budgets and measured headroom. Disk size and RSS alone can miss GPU allocations.
For Elephant use a decision-enabled GGUF with llama_server and plane gpu.
Use a recent llama.cpp supporting the model tensor layout and System One.
Gufo requires a compatible pplx_decider extension installed for the runner.
The runner must stay in its own session with its listener. Gufo uses loopback
TCP, which other local users may reach directly. Use only on a trusted host.
llama-server uses a private Unix socket. Both run a synthetic question on load.

GET /api/services shows projected fit in decisions.footprints per model. Actual
loads recheck live memory. Use the usual control operations under
/api/services/decisions. Discover configured profiles and active_model using
GET /v1/systemone/models with the inference credential. Send POST /v1/systemone
with the same credential and a JSON body like this.

```json
{"model":"decision-active","state":"Please refund the duplicate payment.",
 "questions":{"refund":{"type":"noul","instructions":"Does the customer request a refund?"}}}
```

Use the selected ID to avoid alias changes. The text and JSON contract accepts
up to 32 named questions and a 1 MiB body. Use noul, choice (object criteria)
or score (array criteria). The runner checks the tokenized prompt including
templates. Unsupported shapes return 422. The worker returns native System One
answers. A full queue returns 429. The deadline includes waiting. Expired queued
calls leave the worker alone. An interrupted active request stops the worker to
end non-cancellable computation. Reload it if automatic restore is off.
Decision traffic does not consume chat slots. Chat loads may drain and suspend
the worker. A decision result should never grant permissions on its own.

## Select a context at load time

The profile's `context` is its default and remains the only choice for existing configurations. To enable additional sizes, add `context_options` inside that model. This example for `auxiliary.decisions.models` adds a 2048-token option to Joey. Verify the paths and memory budgets on your host.

```json
{
  "joey": {
    "backend": "llama_server", "plane": "cpu", "threads": 8,
    "runner": "/opt/decision/llama-server", "path": "/models/joey-1-Q4_K_M.gguf",
    "upstream_model": "joey-1", "context": 4096, "max_options": 10,
    "load_bytes": 3000000000, "request_bytes": 1500000000,
    "context_options": [
      {"context": 2048, "load_bytes": 3000000000, "request_bytes": 1500000000}
    ]
  }
}
```

Each additional size must be a unique integer from 128 through 131072 and must differ from the default `context`. Set both memory floors for every additional size. Test the intended state and questions together. The backbone's metadata alone cannot establish a working prompt size. The llama.cpp runner also sets batch and physical batch to the selected context.

Select the size in Decisions before loading, or POST `{"model":"joey","context":2048}` to `/api/services/decisions/load` with the control credential. Omit context for the default on a fresh load. Unload first to change a running worker. The usual restore policy remembers the selection and skips automatic restore if the size is removed.

Inspect `decisions.footprints[model].by_context` on `GET /api/services` for each size's estimated fit. Admission rechecks the selected size and current memory at load. `GET /v1/systemone/models` lists `contexts` and `default_context`. The active profile's `capabilities.max_context` reports its loaded size.
