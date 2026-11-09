---
type: requirement
title: Apply Approval Rules
status: implemented
audiences:
  - product
  - developer
tags:
  - type/requirement
  - capability/interactions
  - status/implemented
last_verified: 2026-08-20
verified_against_commit: bffc9566181f4309b7f22d446dc950451d78a0d1
---

# Apply Approval Rules

## Intent

An owner can create persistent allow or deny rules that automatically resolve matching approval requests for a user, harness instance, or conversation scope.

## Current behavior

CRUD endpoints manage `ApprovalRule` records. Matching uses canonical matcher fields. Matching rules auto-resolve without a second human action and emit the same event shape as manual resolve except for the automatic path. Interaction audits record outcomes. Yolo harnesses do not participate in package rules. Resolve creates a rule only as create-and-allow (an allow rule with an `allow_once` answer); a deny rule is created through the rules endpoint.

A rule can match only an approval whose adapter fills the normalized
`action`, taken from structured request fields and never from summaries or
shell parsing. Codex fills it from the command argv and file-change paths;
Grok and Cursor from ACP `rawInput` (Cursor's permission request carries
none, so Cursor takes the `rawInput` its earlier `tool_call` update reported
for the same `toolCallId`; before 2026-10-15 its command approvals carried no
action); Claude Code from the tool input (`Bash`
`command`, `Write` as create, `Edit`/`MultiEdit`/`NotebookEdit` as modify);
OpenCode from the permission's `metadata` (`bash` command, `edit` file path
as modify, a single-file `apply_patch` by its add/update/delete type); Muse
from the approval `subject` (`shell` command, `fileAccess` read or write, the
latter as modify). A shell command string becomes a one-element argv, so an
`exact_argv` rule matches the whole command line. Before, Claude Code, OpenCode
and Muse filled no action and rules never fired for them. Prime Agent raises no
approvals.

An `mcp_server` matcher needs no action: it matches every approval whose
tool name is `mcp__<server>__<tool>` for its `server`, the name harnesses give
an MCP server's tools. A client that attaches its own MCP server to a harness
uses it with a `harness_instance` scope to allow that server's tools on that
harness only (Agentbahn's chat actions ask their person themselves).

A `command_prefix` matcher matches a command whose words start with its
`prefix`, such as `git diff` for `git diff --stat`. It splits the one-string
command line (or a `sh -c` wrapper's script) with POSIX shell quoting, and
never matches a command line with shell control syntax (`;`, `&`, `|`, `<`,
`>`, backticks, `$(`, process substitution or a newline), since the commands
after it are not the prefix's. An `any` matcher matches every approval
request, with or without an action; a client uses it with a `conversation`
scope to approve everything in one conversation. A deny rule still wins over
either.

A `subject` scope applies to every conversation created with that
`approval_subject` (`POST /conversations`), a client's own name for whom the
rule speaks. One principal can so keep rules for each of its own users, which
a `user` scope cannot: that scope always matches the conversation's owner,
the principal itself. A conversation's subject is set once, at creation.

## Gap

Approvals a provider reports without structured fields stay manual. A write
that creates a file on OpenCode or Muse is reported as modify, and the path
check drops a modify action whose file does not exist, so such writes stay
manual too. Muse offers no `deny` choice on shell approvals, so a deny rule cannot resolve them (allow rules can). Deterministic closed-loop test evidence (adapter request through rule auto-resolve through `answer_interaction` under a running command worker) is proposed in [Orchestration Interaction Test Harness](../analyses/orchestration-interaction-test-harness.md) and is not present yet.

## Acceptance criteria

- Rules are owner-scoped and cannot match another owner's interactions.
- Allow and deny rules auto-resolve matching pending approvals.
- Manual and rule-driven event payloads match except for the automatic marker.
- Resolve may optionally create a rule in the same request.

## Implementation evidence

- `src/talktoharnesses/application/service.py` (approval rule methods)
- `src/talktoharnesses/domain/approval_matching.py` (`matcher_matches` takes the request's `tool_name` for `McpServerMatcher`)
- `src/talktoharnesses/domain/models.py` (`McpServerMatcher`, `CommandPrefixMatcher`, `AnyActionMatcher`, `SubjectRuleScope`, `Conversation.approval_subject`)
- `src/talktoharnesses/domain/approval_matching.py` (`command_words`, `InteractionMatchContext.approval_subject`)
- `src/talktoharnesses/django/api/schemas.py` (`CreateConversationBody.approval_subject`) and `src/talktoharnesses/client.py` (`create_conversation(approval_subject=)`)
- `src/talktoharnesses/django/persistence.py` and `src/talktoharnesses/application/interaction_broker.py` (pass the tool name)
- `src/talktoharnesses/django/api/routes.py`
- `tth-cursor/src/tth_cursor/acp/normalizer.py` (`_normalize_approval_action`, falling back to the tool call's recorded input)

## Test evidence

- `tests/e2e/test_phase6_approvals_gate.py`
- `tests/live/gate.py` (`exercise_rule`: an allow and a deny rule resolve a real provider's second request automatically, and the audit names the rule)
- `tests/unit/django/test_approval_api.py`
- `tests/unit/domain/test_approval_matching.py` (`test_mcp_server_matches_its_tools_by_name`)
- `tests/test_django_persistence.py` (`test_automatic_resolution_selects_live_rule_in_transaction`, cases `mcp-server-rule-allows-its-tools` and `subject-rule`)
- `tests/unit/domain/test_approval_matching.py` (`test_command_prefix_matches_one_command_by_its_leading_words`, `test_any_matcher_matches_every_request_and_deny_still_wins`, `test_subject_scope_applies_only_to_conversations_with_that_subject`)
- `tth-cursor/tests/acp/test_normalizer.py` (`test_permission_action_comes_from_the_tool_calls_own_input`)

`tests/orchestration/` is proposed by [Orchestration Interaction Test Harness](../analyses/orchestration-interaction-test-harness.md) and is not in the tree at the inspected commit.

## Related

- [Resolve approvals and structured questions](resolve-approvals-and-structured-questions.md)
- [Approvals and structured questions](../capabilities/approvals-and-questions.md)
- [Interaction](../domain/interaction.md)
- [Orchestration Interaction Test Harness](../analyses/orchestration-interaction-test-harness.md)
