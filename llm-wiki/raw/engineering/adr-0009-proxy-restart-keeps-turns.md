# ADR 0009: A Proxy Restart Keeps the Turns in Flight

- **Status:** Accepted
- **Date:** 2026-11-12

## Context

ADR 0008 let a restarted proxy reattach to a split session that outlived it,
but only after a crash: a graceful shutdown still interrupted every runtime
and closed its split session. On 2026-11-12 a development stack was restarted
with five turns in flight, each waiting on an approval. All five were lost:

- The proxy's shutdown interrupted the turns and deleted their split sessions.
  It settled no turn, because the coordinator settles only conversations it
  took over in a recovery, and these had been claimed by the command worker.
- The restarted proxy recovered its conversations one after another. The
  first reattach found its session gone, and its fallback probed the sandbox:
  the probe prepared the sandbox, which built an image for two minutes and
  then replaced the container, whose image a rebuild had outdated. The other
  reattaches waited behind it.
- Two of the lost turns were settled as `recovery_fallback` and their bindings
  marked for a fresh native session: the sandbox was still being built when
  the probe gave up, which recovery read as "the harness cannot resume".

## Decision

- **Shutdown detaches.** A proxy shutting down lets go of every runtime whose
  turn recovery would reattach to (the classifier's `reattach` decision, with
  the committed cursor naming the split session the runtime holds): it drops
  its stream and client, sends no interrupt and no close, and commits
  nothing, so the turn, its command and the process row are left as a crash
  leaves them. The coordinator does not settle such a turn either. Every other
  runtime is interrupted and closed as before. This replaces ADR 0008's
  consequence that a graceful shutdown closes sessions and settles in-flight
  turns.
- **Recovery reattaches first.** Every conversation recovery claims is first
  recovered as far as that goes without preparing a sandbox, a whole batch at
  once: turns are reattached to, and decisions that need no runtime are
  applied. Conversations whose recovery may prepare a sandbox (a reattach
  that was given up, a native resume, a handoff, a decision that depends on
  resume support) wait until nothing is left to claim, count against capacity
  meanwhile, and are then recovered one by one. A reattach is bounded by the
  start/resume timeout. A conversation whose recovery cannot go on now (its
  sandbox is not ready, no runtime slot is free, its turn was left on its
  split) is parked: it stays owned, counts against capacity, and each later
  recovery tries it once.
- **A reattach is adopted, given up or left.** Only the split's own verdict
  gives a session up: the session, its sandbox or its frames are gone,
  another stream stays attached after the waits, the split cannot be
  reached, or it does not answer in time. Giving up clears the committed
  cursor and then closes the split session, so the store itself says that
  nothing is left to continue from and recovery decides again without it;
  should clearing the cursor fail, the session is not closed. A session the
  split could not be told to close ends with its detach grace, and a split
  closes a binding's previous session before it starts another. Everything
  else leaves the turn on its split with its cursor: a shutdown or a lost
  lease while the reattach waits, no runtime slot, a runtime a command just
  started, and a write of the proxy's own that does not go through. The
  process row of the incarnation that reattached is committed on the
  conversation's state as it is after the split answered, and again when
  its version moves under the commit: a client's approval answer during the
  up to 23.5 seconds of a reattach must not cost the turn its session. A
  conversation left this way is parked and reattached to by a later
  recovery, or by the conversation's next owner.
- **A reattach takes the sandbox as it is.** It reads where the sandbox was
  last reached whatever the state of its record (a preparation underway or
  failed keeps the recorded endpoint), requires only that the container and
  its gateway run, and lets the split answer for the session. A session that
  still counts the previous proxy's stream as attached, or a split that
  cannot be reached, is asked again for up to 23.5 seconds (after 0.5, 1, 2,
  4, 8 and 8 seconds): a split notices that a stream is gone when it next
  writes to it, a keepalive after 15 seconds at the latest. Reading the
  endpoint also serves the scope's MCP routes from the new process again, as
  it already did the policy's local services: no preparation may follow to
  start that relay while the turn runs.
- **A sandbox whose split holds sessions is not replaced.** A preparation that
  finds the split container outdated (image, environment, mounts, limits), or
  its running gateway outdated (configuration, image, network), asks the split
  for its session count, with the image's own health command inside the
  container. While the split holds sessions the preparation changes nothing
  and fails with the retryable `sandbox_preparing` (reason
  `replacement_deferred`): the sessions already there keep running, and no
  session starts in the outdated sandbox, so every guarantee tied to a
  session's start still holds (the image the policy asks for, the command
  guard hook, managed environment, binds). The preparation that finds the
  split without sessions replaces the sandbox. A container that is not
  running, that Docker reports unhealthy, or whose split does not answer is
  replaced as before. Every session start that is deferred (a command's, the
  candidate of a harness switch or a rotation, recovery's native resume)
  closes the proxy's idle runtimes in that sandbox (`session_closed`, reason
  `sandbox_outdated`; their conversations resume natively), so only turns in
  flight hold the replacement up. A preparation that defers serves the
  scope's MCP routes and local services before it ends: a reattach that found
  it holding the scope lock left those relays to it.
- **A sandbox that is not ready does not decide resume support.** When the
  probe that recovery uses to learn whether a harness resumes fails with
  `sandbox_preparing`, recovery reads the launch recorded on the binding
  instead of assuming it cannot.
- **A session start that was not attempted rejects nothing.** A native
  resume or a handoff that recovery starts fails as a command's start does
  when the harness was not asked: its sandbox is not ready
  (`sandbox_preparing`), no runtime slot is free or the conversation has a
  runtime already (`conversation_busy`), the conversation's version moved
  (`optimistic_conflict`). The binding keeps its native session, and the
  conversation is parked for the recovery a later heartbeat starts. The
  command worker and recovery read the same set of codes. A handoff settles
  the lost turn before it starts its session, so the turn does not wait for
  the sandbox; the handoff is then what is left of that recovery, and the
  later pass goes on with it instead of deciding again. A lost lease
  (`stale_owner`) anywhere in a recovery hands the conversation over.
- **Recovery starts no session beside one a command started.** Commands are
  claimed while a conversation is parked. When its recovery finds a runtime
  there, it settles what its decision settles and starts nothing: the
  session a command started replaced the split session of a turn in flight
  (and committed its own cursor), so that turn is settled as lost
  (`turn_lost_on_restart`, or `recovery_fallback` where the binding does not
  resume), and live work without a turn is the new session's.
- **A command's claim does not take a conversation over while a delivery is
  in flight.** A conversation whose owner is gone (its lease expired or was
  released) and which has a command in `delivery_started` or `delivered` is
  left to recovery, which claims it at its next scan and reattaches to the
  turn or settles it. Its commands are claimed once the conversation is this
  worker's. Before, a command claimed in that window took the conversation
  over without a recovery, started a session beside the turn, and left the
  conversation with a live lease that recovery never claimed.
- **Parked conversations do not keep the worker unready.** A recovery that
  ends for lack of room counts as complete when parked conversations hold
  the slots, not runtimes: what is left to claim waits for a slot as a new
  command does, and the worker takes prompts and interrupts meanwhile.
- **The cursor names a session from its start.** A session's start and its
  resume commit the cursor of the split session they opened, at frame 0, with
  `session_started` or `session_resumed`. Before, the cursor first appeared
  with the session's first event batch, and after a resume it still named the
  previous split session, so a proxy that stopped before that batch left a
  turn nothing could reattach to. Reattaching from frame 0 replays exactly
  the frames no batch committed.
- **A worker that loses a lease lets go as a shutdown does.** When the worker
  lease is lost (a host that slept), when a conversation's lease is, and when
  a write is refused as a stale owner's, the runtime of a turn that continues
  on its split is detached, not closed; any other runtime is closed as
  before. Nothing is written without the lease: fences are dropped first, a
  pending event batch is dropped (its frames are replayed from the committed
  cursor), and the turn is not settled. Taking the worker lease back expires
  the conversation leases still held under the worker's id, since nothing
  backs them any more, and the takeover recovery that follows reattaches.
- **A dropped event stream is reopened.** When the stream to a split ends
  without the split's end frame (a gateway restart, a connection reset), the
  adapter reopens it after the last frame it read: every frame read was
  handed on, so nothing is lost or repeated. An attempt that brings no frame,
  be it refused (the split still counts the old stream as attached, or cannot
  be reached) or a stream that drops again at once, takes the next of the
  waits 0.5, 1, 2, 4, 8 and 8 seconds; a stream that delivered a frame, or
  stayed open for 10 seconds, gives them all back. The stream ends, and the
  turn is settled as before, when the split sent its end frame, when it no
  longer has the session or the frames (`not_found`, `invalid_cursor`), or
  when the waits are spent.

## Consequences

- A proxy restart, graceful or not, keeps the turns in flight as long as the
  new process reattaches within the split's detach grace
  (`TTH_SPLIT_DETACH_GRACE_SECONDS`, default 120, unchanged). The grace
  starts when the old proxy's stream drops, so it has to cover the stop of
  the old process and the start of the new one, including its migrations.
- After a restart that outdated a sandbox, new sessions in that scope (new
  conversations, native resumes) wait for the turns in flight there to end,
  and for sessions a crashed proxy left detached to expire with the detach
  grace. Their commands stay claimed and are retried when their lease
  expires; every failed try commits a `session_failed` event with
  `sandbox_preparing`, as a start during a long image build does. A
  conversation recovery would resume natively or hand off there (live work
  without a turn in flight) stays unrecovered that long.
- A session installed by a harness switch, a retention rotation or a
  recovery handoff still has no cursor until its first event batch: its
  frames begin after a seeding turn, which a replay from frame 0 would
  repeat. A turn on it that a stop catches before that batch is closed as
  before and settled as lost: by the shutdown itself (`delivery_ambiguous`)
  when the conversation is one recovery took over, else by the next start
  (`turn_lost_on_restart`). Shutdown and the runtime manager ask one
  question about a turn, so neither leaves it to the other.
- A turn is still lost when its split loses the session: the sandbox
  container or the split process restarts, or the proxy stays away longer
  than the detach grace.
- A command accepted for a conversation whose owner is gone while a turn is
  delivered waits for the recovery scan (at most a lease and a renewal
  interval) before it is claimed.
- No HTTP API or event shape changed.
