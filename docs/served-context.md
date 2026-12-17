# Discover the served context

Send GET /v1/models with an inference bearer key after a model or context change.
For chat, context_length and max_model_len report the same per-request token
window. The loaded row uses the active settings after a native slot probe where
available. Unloaded rows describe configured defaults. Unknown limits are omitted.
Skip capability rows when building a chat catalog. Reserve space for the answer.

OpenClaw's self-hosted discovery reads context_length and can record max_model_len
as a live serving limit. A custom provider must actually run discovery. For static
clients, pipe the authenticated response into
`python examples/served_limits.py opencode --output 4096` or use
`openclaw` in place of `opencode`. Merge the result into the matching provider's
models map (OpenCode) or the matching model entry by ID (OpenClaw). Preserve
other fields and reload the client configuration. Repeat after each change.
This produces a snapshot. Existing sessions may cache earlier limits.
