# 1. Test the real bridge, script the provider

**Decision.** Run the unmodified bridge and the real SDK session. Replace only what lies beyond them: the provider connection, the tools and the meeting platform.

**Why.** The questions are about ordering inside the bridge: one task that both sends audio and handles interruptions, a buffer that outlives a connection, a session that is replaced while its pump still runs. A reimplementation would answer them for itself, not for the bridge.

**Alternatives.** A small reference agent is simpler and is used, but only to test the harness. A mock of the SDK session (profile B-lite) avoids SDK internals; it is kept as a cross-check. Live calls would be the best evidence and need accounts, money and consent, so they are described in [live-validation.md](../live-validation.md) and were not run.

**Consequences.** The harness depends on private details of one commit and one SDK version, so both are pinned by digest and any drift stops the worker. The provider's behaviour is only as good as the script. Two properties that matter were measured on the real library instead of assumed: what a send raises after each kind of close, and when a close completes.

**Going back.** If the SDK ever adds waits the harness cannot name, B-lite still runs the bridge itself with a narrower claim.
