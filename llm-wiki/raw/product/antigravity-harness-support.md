# Antigravity harness support

Approved: 2026-10-31

Adds Google Antigravity (the `agy` CLI) as a supported harness kind,
`antigravity`, in its own split service `tth-antigravity`.

- The split drives `agy acp`, the CLI's Agent Client Protocol stdio server.
  The subcommand is not listed in `agy --help`, but `agy acp --help` documents
  it and Google lists it in Zed's ACP registry. It was chosen over the two
  documented surfaces:
  - Headless print mode (`agy -p --input-format stream-json --output-format
    stream-json`) cannot ask for approval: it soft-denies tools that need
    one, skips `ask_question`, ends the session on any `control_request`, has
    no mid-turn message, and interrupts only by ending the process.
  - The Python SDK (`google-antigravity`, alpha) runs its own `localharness`
    runtime instead of `agy` and authenticates only with a Gemini API key or
    Vertex AI. It would not use a user's Google AI subscription or offer agy's
    model catalog.
- On agy 1.4.12, `agy acp` speaks ACP v1 with session load, resume, close and
  list. It asks for tool approval with `session/request_permission` (one-time
  allow and deny), asks `ask_question` questions as an `elicitation/create`
  form, answers `session/cancel`, and reports token usage on the prompt
  response. Model and thinking level are `configOptions` (`model`,
  `thought_level`); it advertises no modes.
- Sandboxes authenticate with the host's agy Google login,
  `~/.gemini/antigravity-cli/antigravity-oauth-token`. Like other logins, it is
  virtualized: the sandbox holds handles, and the policy gateway swaps in the
  real tokens on Google's Code Assist and token-refresh routes. A
  `GEMINI_API_KEY` passed into the sandbox is the fallback when no login is
  seeded.
- The change delivers the split, every proxy registration (kind, port, image,
  credentials, gateway routes, RTK rules), its unit tests, a live sandbox gate,
  the generated supported-harness table, and the wiki updates.
