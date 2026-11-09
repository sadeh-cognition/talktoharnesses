# Conversation sandbox policy refresh amendment

Approved: 2026-11-07

Amends the project sandbox policy and harness switch requirements: an owner
can move an idle conversation onto the latest revision of its sandbox policy.

Motivation: a conversation keeps the policy revision it was created under. In
Agentbahn run 70 (2026-11-07) a step's workspace setup failed because the
Project's policy lacked an egress rule. The rule was added, but resuming the
run continued the step's conversation under the old revision, and setup failed
the same way. The user chose to have a resumed step adopt the Project's latest
revision.

## Decisions

- TalkToHarnesses offers an explicit request that moves an idle conversation
  onto its sandbox policy's latest revision. It is a harness switch that keeps
  the rest of the binding's configuration, so the new session is seeded with
  the retained transcript like any switch.
- Nothing else changes a binding's revision: a conversation that is not
  refreshed keeps resuming under the revision it was created with.
