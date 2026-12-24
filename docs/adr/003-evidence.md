# 3. Keep recording, judging and reviewing apart

**Decision.** The worker records, the controller judges, and a separate registry says which failures share a cause. None of the three can write into another.

**Why.** A monitor that also instruments the code can hide its own mistakes. Counting signatures as defects would favour whichever search produces more variety. A label such as "synthetic fault" must not reach the rules.

**Alternatives.** Assertions inside the bridge would be simpler and would change the code under test. Letting the search see verdicts would make it look better at finding known failures and worse at everything else.

**Consequences.** There are two computations of the buffer and two of playback, and disagreement makes a run invalid. The disagreements that came up during development were all errors in the harness. Review is a human judgement and is recorded as one, with its reasons.

**Going back.** Rules carry a revision number. Old traces can be scored again with new rules, and that is reported as rescoring, never as a new run.
