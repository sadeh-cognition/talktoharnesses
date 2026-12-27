# Strict Review — Round 11

- **Date:** 2026-12-27
- **Branch:** `fix/actionable-runtime-probe-errors`
- **Base:** `master`
- **Reviewed HEAD:** `4d65b528ac63dcd415d3d2c5dd60e4859aef2f71`
- **Harness / Model:** Claude Code, claude-opus-5-6
- **Feature / Requirement:** Actionable runtime probe errors
- **User Decision:** fix all and commit

The round covers this branch in agentbahn and talktoharnesses together; agentbahn
holds the same record. All findings are in talktoharnesses.

## Findings and Decisions

### 1. Agentbahn users never see the "did not answer in time" message
- **Location:** talktoharnesses `src/talktoharnesses/client.py:L231`, `L454`; `tth-*/src/*/service.py` (`probe`)
- **Summary:** The split names a hanging harness after 60 s, but the client gives up after its default 30 s, which Agentbahn uses. Chat and activation then answer 502 with an empty reason, and a probe that would succeed after 30 s fails the same way.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `probe_harness` waits at least `PROBE_TIMEOUT_SECONDS` (180 s) when no timeout is given, which covers the proxy's 60 s wait for the sandbox and its 90 s request to the split. A test compares the four limits. The rule for an unset timeout, which importing and forking a transcript each spelled out, is `_timeout_of_at_least`. A server answering after 35 s now gives Agentbahn's chat and activation the split's message. talktoharnesses `cabedd9d6167a8948fdefd416d4a62fe196287ed`.

### 2. A failed MCP connection in OpenCode still reads "provider incompatible"
- **Location:** talktoharnesses `tth-opencode/src/tth_opencode/harness/adapter.py:L496-L501`
- **Summary:** The adapter knows which configured MCP server did not connect, but raises the error without a reason, so the client sees only the generic text.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The new reason `mcp_server_unreachable` names the server and says to check its URL, its credentials and that it can be reached. A name outside the characters `HarnessMcpServer` allows is left out. talktoharnesses `cabedd9d6167a8948fdefd416d4a62fe196287ed`.

### 3. The `<provider>/<model>` rule is written three times
- **Location:** talktoharnesses `tth-opencode/src/tth_opencode/harness/adapter.py:L91-L101`, `tth-prime-agent/src/tth_prime_agent/harness/adapter.py:L467-L477`, `tth-harness/src/tth_harness/providers/registry.py:L77-L87`
- **Summary:** Three splits have the same split, check and `MODEL_WITHOUT_PROVIDER` error, and the drift check does not compare them.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `tth_types.offered_settings.split_provider_model` replaces the three copies. talktoharnesses `cabedd9d6167a8948fdefd416d4a62fe196287ed`.

### 4. Round 10 left the same probe block twice in every split
- **Location:** talktoharnesses `tth-*/src/*/service.py` (`probe`, `create_session`)
- **Summary:** Each of the nine splits repeats the probe with its deadline and the MCP check, so a change can miss one of the two.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Each `service.py` probes through `_probe_adapter`, which holds both. A session create that takes over a probe no longer repeats the MCP check: the probe made it for the same configuration. talktoharnesses `cabedd9d6167a8948fdefd416d4a62fe196287ed`.

### 5. The readiness probe still hides unexpected failures
- **Location:** talktoharnesses `src/talktoharnesses/application/readiness.py:L112-L117`, `L194-L199`
- **Summary:** The background probe logs any unexpected exception as `provider_incompatible` and drops its cause, which round 10 fixed in `probe_harness` only.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Both places log the exception itself, and a failed probe its harness. talktoharnesses `cabedd9d6167a8948fdefd416d4a62fe196287ed`.
