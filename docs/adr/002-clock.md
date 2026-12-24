# 2. A virtual clock with explicit choices

**Decision.** The worker's event loop advances only when every task is parked on a wait with a known cause. Simultaneous external events are choices, drawn from the case and recorded.

**Why.** The interesting failures sit in windows of a few milliseconds. Real time cannot place an event in such a window reliably, and cannot show the same run twice.

**Alternatives.** Patching `sleep` misses queued callbacks and cancellation. A discrete-event library would add a second event loop next to the one under test. Real time with many repetitions finds races but cannot explain or replay them.

**Consequences.** Processor speed has no effect on a trace, so nothing here measures how fast the bridge is. Execution between two waits is atomic, as it is in asyncio, so preemption inside a step is out of scope. Identical input gives an identical trace on the same interpreter, NumPy and platform; other combinations are reported as untested.

**Going back.** Recorded cases hold their stimulus in full, so they could be re-run under another scheduler. Their traces could not be compared.
