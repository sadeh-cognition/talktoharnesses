# Strict Review — Round 09

- **Date:** 2026-12-27
- **Branch:** `fix/actionable-runtime-probe-errors`
- **Base:** `master`
- **Reviewed HEAD:** `a897f10c8668aa8e84874580591337f64c568630`
- **Harness / Model:** Claude Code, claude-opus-5-6
- **Feature / Requirement:** Actionable runtime probe errors
- **User Decision:** fix all and commit

The round covers this branch in agentbahn and talktoharnesses together; agentbahn
holds the same record. All findings are in talktoharnesses.

## Findings and Decisions

### 1. The shared settings rule leaves out the mode and the model
- **Location:** talktoharnesses `tth-types/src/tth_types/offered_settings.py:L79-L105`, `src/talktoharnesses/application/service.py:L1440-L1454`, `tth-{antigravity,codex,cursor,muse,opencode,prime-agent}/src/*/harness/probe.py`, `tth-{grok,harness,prime-agent}/src/*/harness/adapter.py`
- **Summary:** Round 08 moved efforts and service tiers into `offered_settings`, but what counts as the default mode is still written out in the proxy and seven splits, and the model check in four places. Prime Agent has no copy of the rule and refuses `default`, which every other harness accepts.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `selected_mode`, `validate_mode` and `validate_model` in `offered_settings` replace the copies, and Prime Agent accepts `default` and an empty mode. talktoharnesses `67360149dfdb6dd995c2b51686b6ca6a92dad63a`.

### 2. A CLI that hangs during its probe reads "protocol error"
- **Location:** talktoharnesses `tth-*/src/*/service.py` (`probe`, `create_session`)
- **Summary:** All nine splits let the bare `TimeoutError` of a probe escape, so it becomes an internal error of the split and the client reads "protocol error", which names neither the harness nor a cause.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `probe_in_time` in the vendored `shared/probe_deadline.py` raises `runtime_timeout` with the new reason `probe`, worded "Prime Agent did not answer in time when it was probed; check that it runs where the harness runs". Other timeouts keep the generic message. Every split must carry `tests/test_probe_deadline.py`. talktoharnesses `67360149dfdb6dd995c2b51686b6ca6a92dad63a`.

### 3. Two refusals still read "provider incompatible"
- **Location:** talktoharnesses `tth-types/src/tth_types/mcp.py:L19-L38`, `src/talktoharnesses/application/service.py:L1420-L1437`
- **Summary:** Configured MCP servers on a harness that supports none, and a switch to a harness without a successful probe, build their `DomainError` by hand without a reason, so the client is not told what to change.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Both use `incompatible` with the new reasons `mcp_servers_unsupported` and `not_probed`, each with its wording. talktoharnesses `67360149dfdb6dd995c2b51686b6ca6a92dad63a`.

### 4. A test file grows past 1,000 lines
- **Location:** talktoharnesses `tth-harness/tests/test_harness_adapter.py`
- **Summary:** The branch takes the file from 990 to 1,067 lines with tests of refusals, which are a topic of their own.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The three tests and their helpers moved to `tth-harness/tests/test_harness_refusals.py`; the adapter's file is back to 990 lines. talktoharnesses `67360149dfdb6dd995c2b51686b6ca6a92dad63a`.
