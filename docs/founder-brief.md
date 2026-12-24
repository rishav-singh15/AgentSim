# One failure, nine events

When the model provider closes its connection with code 1001, the public MeetStream bridge (`f6a2f94`) keeps the dead session. Whatever is said in the meeting afterwards is sent into it, and no new session starts until both sockets disconnect.

The bridge searches the error text for three phrases. The text for 1001 has none of them. With code 1000 the same case recovers.

AgentSim runs the bridge's real code offline, with a scripted provider and simulated time. A random case of 139 events was reduced to nine and repeats record by record. Six more failures are documented the same way.

Which search finds such cases soonest? Plain random testing found 4.9 of these 7 in four processor seconds, a feedback-guided search 3.8 (difference −1.15, 95% interval −1.43 to −0.88, 40 paired rounds).

Not shown: how often this happens in real calls.

**Use:** `agentsim compare` runs the same nine events against a changed bridge.

**Question:** which close code do you see when a provider session reaches its time limit?

[The case](../cases/closed-session-not-recognised/9e77ae6125e7/minimal/explain.md) · [Report](report.md)

---

Numbers: `experiments/results/study/summary.json` and the case's `review.json`. Independent project, not affiliated with MeetStream or OpenAI.
