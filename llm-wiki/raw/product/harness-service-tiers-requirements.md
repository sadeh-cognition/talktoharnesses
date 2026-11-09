# Harness service tiers

Approved: 2026-11-03

An integrating application must be able to run a harness on a provider's
faster service tier. The Codex CLI offers one ("Fast", the app-server's
`priority` service tier, at a higher usage cost) per model, chosen with
`service_tier` in its configuration or `serviceTier` on a thread or turn.
TalkToHarnesses should let a harness configuration choose that tier, so that
Agentbahn's agent configurations can show it as an option in the Agentbahn UI.

The tiers a model offers come from the provider and are advertised with the
harness's models, the way efforts are. A harness that names no tier runs on
the provider's default tier.
