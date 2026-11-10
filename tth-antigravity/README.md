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
  `thought_level` configuration options, read at probe. agy 1.4.12 advertises
  no modes.
- Approvals arrive as `session/request_permission`, and `ask_question` as an
  `elicitation/create` form. Interrupt is `session/cancel`, and resume is
  `session/load`.
- agy signs in silently from `~/.gemini/antigravity-cli/antigravity-oauth-token`.
  Failing that, a session request answered `-32000` authenticates with
  `gemini-api-key` from `GEMINI_API_KEY`.
- `tests/fixtures/agy-1.4.12-*.jsonl` are recorded transcripts of a scripted ACP
  client driving `agy acp`, with workspace paths replaced by `/workspace`.
