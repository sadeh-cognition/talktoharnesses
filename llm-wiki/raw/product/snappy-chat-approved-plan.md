# Snappy Chat Approved Plan (TalkToHarnesses part)

Approved: 2026-11-17

The user asked, in a Claude Code session on Agentbahn, to make chat feel fast
by looking at every opportunity in Agentbahn's frontend and backend and in
TalkToHarnesses. They saw the measured delays and the plan and answered "Yes,
build it". The full plan is kept in Agentbahn's wiki
(`raw/product/snappy-chat-approved-implementation-plan.md`); this is the part
that concerns TalkToHarnesses, as approved.

## What was measured

- Claude Code's answers arrive a whole block at a time, not as they are
  generated; the other seven adapters stream.
- A cold session start launches the harness three times: the proxy's probe,
  the split's own probe on session create, then the session. One Codex probe
  took 1.7 s.
- A runtime is closed five minutes after it started, even between turns of a
  conversation in use.
- The readiness loop probes without pause once freshness has lapsed and every
  probe fails: about 264,000 probe lines in three hours of the live log.
- A reply's first delta waits the full 50 ms batching window.

## The plan

Stream Claude Code text as it is generated; count the idle timer from the
last turn; probe once per cold start; stop the readiness loop from spinning;
send the first token without the 50 ms wait.

Left out: starting a session ahead when a chat is opened, and trimming the
per-turn costs that grow with a conversation's length.

## The rule for adapters

"I want fixes to Claude adapter to apply to all adapters whenever possible."
The idle timer, the readiness loop and the first-token wait are shared code.
The single probe goes into shared code for all eight adapters. Token
streaming is Claude Code's own SDK option, so it gets a test every adapter
must pass: text and reasoning arrive in pieces.
