# Fork Conversations Requirements

Approved: 2026-12-04, as part of Agentbahn's "Fork chats" feature. The owner approved the build plan, whose first step was "TalkToHarnesses: a new fork command that creates a conversation, copies the completed turns, and gives it a fresh agent session seeded from that history", with the words "Yes, build it".

## Request

The owner's words, for Agentbahn's chats:

> what forking means is I push a button and I get a separate chat that has the history of the chat up to the point where I pushed the fork button. What's important here is that these two chats are totally separate. So they should not affect each other after the point where they are forked.

## Approved behaviour

- A fork is a new conversation that begins with the history of an existing one up to the fork.
- The two do not change each other afterwards: the fork has its own agent session, told the copied history as text.
- Forking while a turn runs copies the completed turns only.

## Resolutions taken while building

These were decided by the agent during the build and reported to the owner with the result. They are not owner answers.

- The fork is built on the transcript import path: the copied history is the retained messages and tool results, a fresh session is seeded with the rendered handoff, and the rows are written as completed turns under new ids. It is not a provider-native thread fork, which stays out of scope as `docs/phase7.md` and `docs/phase11.md` record.
- A turn that has ended in any way (completed, failed, interrupted, cancelled, outcome unknown) is copied; one still queued, running or waiting is left out.
- The fork has no manual title. It is titled by its first copied prompt until it receives a prompt of its own.
- The caller names the harness the fork runs on and may name its approval subject, as for a new conversation.
- A retry with the same `Idempotency-Key` returns the fork the first attempt made.
- `transcript_imported` names the copied turns (`turn_ids`), and message and tool projections carry `order_index`, so a client can show a fork's copied turns in order.
- TalkToHarnesses keeps no link between a fork and its source; a client that shows one keeps it itself.

## Related

- [Fork conversations](../../wiki/requirements/fork-conversations.md)
