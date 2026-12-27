# Strict Review — Round 06

- **Date:** 2026-12-26
- **Branch:** `fix/actionable-runtime-probe-errors`
- **Base:** `master`
- **Reviewed HEAD:** `306511d9d0af8bb8d55f8284e288f2fe36321772`
- **Harness / Model:** Claude Code, claude-opus-5-6
- **Feature / Requirement:** Actionable runtime probe errors
- **User Decision:** fix all and commit

The round covers this branch in agentbahn and talktoharnesses together; agentbahn
holds the same record. All findings are in talktoharnesses.

## Findings and Decisions

### 1. The "is this value offered?" check is written out by hand in ten places
- **Location:** talktoharnesses `src/talktoharnesses/application/service.py:L1440-L1465`, `src/talktoharnesses/providers/effort.py:L69,L86`, `tth-*/src/*/shared/effort.py:L35`, `harness/probe.py` of antigravity, cursor, muse and opencode
- **Summary:** Each place repeated the membership test and the raise with the same list; the branch gave them one error but left the rule copied.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `require_offered` in `tth_types/errors.py` checks and raises; all ten places call it, as do Claude's mode and Prime Agent's effort checks. talktoharnesses `ed4d91a6e9a49af8c7385d47c9abec6f39d5a52a`.

### 2. The `tth-harness` runtime was left out
- **Location:** talktoharnesses `tth-harness/src/tth_harness/harness/adapter.py:L61-L71,L300-L306`, `tth-harness/src/tth_harness/providers/registry.py:L35-L50,L75-L83`
- **Summary:** An unsupported mode, an unreachable provider relay, no configured provider and a malformed model name still read "provider incompatible".
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The mode and provider use the shared setting errors; new reasons `provider_relay_failed`, `no_model` and `model_without_provider` (also used by Prime Agent) word the rest, and messages call the kind "tth-harness". talktoharnesses `ed4d91a6e9a49af8c7385d47c9abec6f39d5a52a`.

### 3. Cursor and Antigravity refuse settings without explanation at session start
- **Location:** talktoharnesses `tth-cursor/src/tth_cursor/harness/control.py:L114-L124`, `tth-cursor/src/tth_cursor/harness/adapter.py:L463-L470,L576-L583`, `tth-antigravity/src/tth_antigravity/harness/control.py:L245-L255`, `tth-antigravity/src/tth_antigravity/harness/adapter.py:L588-L594`
- **Summary:** TalkToHarnesses' own checks knew the refused value but set no reason, and Cursor's probe never checked the model. Round 04 kept the generic message only for models the CLI itself rejects.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Both sessions refuse a model, mode, effort or Cursor model parameter through the shared setting errors, and Cursor's probe checks the configured model. Malformed Cursor selectors stay generic. talktoharnesses `ed4d91a6e9a49af8c7385d47c9abec6f39d5a52a`.

### 4. Claude's message for yolo plus a mode is false
- **Location:** talktoharnesses `tth-claude/src/tth_claude/harness/adapter.py:L112-L120`
- **Summary:** It said Claude does not offer the mode, when the mode only cannot be combined with yolo.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** New reason `conflicting_settings` names the mode and yolo; Cursor's effort beside a thought-level model parameter uses it too. talktoharnesses `ed4d91a6e9a49af8c7385d47c9abec6f39d5a52a`.

### 5. A refused effort blames the model when the whole harness is the limit
- **Location:** talktoharnesses `tth-*/src/*/shared/effort.py:L35-L42`, `src/talktoharnesses/providers/effort.py:L69-L92`
- **Summary:** The model was named even when it has no list of its own and the harness-wide one decided. Introduced by round 05's fix for its finding 1.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The model is passed only when its own list ruled the value out, for efforts and service tiers alike. talktoharnesses `ed4d91a6e9a49af8c7385d47c9abec6f39d5a52a`.

### 6. A directory that cannot be entered is reported as "not found"
- **Location:** talktoharnesses `tth-*/src/*/shared/directories.py:L29-L34`, `tth-types/src/tth_types/public_messages.py:L30-L31`
- **Summary:** The check round 03 added had no public wording, so the user was told that an existing directory was not found.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `DirectoryReason` (`cannot_enter`, `not_a_directory`) and a formatter for the two directory codes. talktoharnesses `ed4d91a6e9a49af8c7385d47c9abec6f39d5a52a`.
