# tth-antigravity

Antigravity harness split service for talktoharnesses.

A thin Django + django-ninja HTTP/SSE wrapper around this kind's
`HarnessAdapter`, speaking the shared `tth_types.split_api` contract to
tth-proxy. Run locally: `make serve` (port 8118). Health: `GET /v1/health`.

The adapter drives Google's `agy` CLI through `agy acp`, its Agent Client
Protocol stdio server (`agy acp --help`; the subcommand is not listed in
`agy --help`). Headless print mode was not used because it cannot ask for
approval, and the `google-antigravity` Python SDK was not used because it runs
its own runtime and only authenticates with a Gemini API key or Vertex AI.

- Models and thinking levels are the session's ACP `model` and
  `thought_level` configuration options, read at probe, and so are modes (the
  `mode` option). agy 1.4.12 advertises no modes; 1.5.14 advertises `default`,
  `accept-edits`, `auto` and `plan`, of which `accept-edits` and `auto` approve
  some actions inside agy without asking, and `plan` hands its plan to an
  execution model that edits.
- agy 1.5 sends ACP `usage_update` context-window figures (`used`, `size`),
  even before the first turn; they carry no token counts and are dropped.
- Approvals arrive as `session/request_permission`, and `ask_question` as an
  `elicitation/create` form. Interrupt is `session/cancel`, and resume is
  `session/resume` (reattaching without `session/load`'s async history replay).
- agy signs in silently from `~/.gemini/antigravity-cli/antigravity-oauth-token`.
  Failing that, a session request answered `-32000` authenticates with
  `gemini-api-key` from `GEMINI_API_KEY`.
- `tests/fixtures/agy-<version>-*.jsonl` are recorded transcripts of a scripted ACP
  client driving `agy acp`, with workspace paths replaced by `/workspace`.
