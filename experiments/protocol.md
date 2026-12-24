# Study protocol

Frozen on 23 December 2026, before any block of `study`, `mutants`, `ablation` or `deep` was run. The commit that adds this file is the timestamp. This is a dated local protocol, not an independent registration. Later changes go under *Amendments* at the end; nothing above that line is edited.

## Questions

| | Question | Answered by |
|---|---|---|
| **H1**, primary | Within the same small processor-time budget, does feedback-guided search find more reviewed failure families of the unmodified bridge than constrained random search? | `study` |
| **H2**, secondary | With the full budget, does it cover more distinct state transitions and event orders? | `study` |
| **H3**, secondary | Does it notice more of eight planted faults within the same budget? | `mutants` |
| **H4**, diagnostic | For the same incident, do smaller blocks and more pacing lengthen the time from being told of an interruption to sending the clear? | `pacing` |

A claim that adaptive search is better needs a positive difference *and* a two-sided p-value below 0.05. If the interval lies below zero, the report says that adaptive search did worse. If it contains zero, the report says that no difference was shown.

## What is tested

The bridge at commit `f6a2f9426764c1ea5308818ac59e9b9148362044` with `openai-agents` 0.2.11, unmodified, driven by a scripted provider and a modelled meeting platform. Digests at the freeze:

| Part | SHA-256 |
|---|---|
| Engine | `b7d9df73f8ca9b12eddfa25b91f60bccdf72d0d1c9203d78af36c741f8401621` |
| Rules | `ad1ef32d96934d7abb9888dc8941314e8183a9e6bb84de20f6fd1d8c46029c68` |
| Search code and case compiler | `4b8e8d72d341285342eb46df55ff73d1abdcd701e7b811e260ae05473a7310dd` |
| Family registry, judgements only | `bfb75bc64d81ba545398d6b29be8823bd7e02d4bb823f969aafe6677e7c1f753` |
| `search/analysis.py` | `f7bb288f5857dddf4f1cba0d813a4eca42eb101f33de87692ba1a66ab86a3205` |

The runner stores the first three with every campaign and refuses to continue one after they change.

## Campaigns

| Campaign | Arms | Blocks | Budget per arm and block | Block seed | Analysis seed |
|---|---|---:|---|---:|---:|
| `study` | random, swarm, adaptive | 40 | 4 strata × 5 CPU s | 8101 | 8102 |
| `mutants` | random, swarm, adaptive | 40 | 8 faults × at most 5 CPU s | 8201 | 8202 |
| `ablation` | random, adaptive and four reduced versions of adaptive | 10 | 4 strata × 5 CPU s | 8301 | 8302 |
| `deep` | random, swarm, adaptive | 20 | stratum C × 30 CPU s | 8401 | 8402 |

`mutants` never mixes with the others. `ablation` and `deep` are exploratory: they are reported without corrected p-values and support no confirmatory claim. Two fixed sweeps, `pacing` and `repairs`, involve no search policy and no sampling of blocks. Most processor time this can use: 10,200 s.

`experiments/blocks.json` lists every block with its arm order, stratum order and a digest of its first cases.

### Blocks

A block gives every arm the same strata, the same templates and the same first case per template. After those first cases each arm draws from its own stream. Arm order within a block walks through all permutations of three arms, and rotates in `ablation`. Strata are run in one order per block, shared by its arms and moved on by one from block to block. Every arm starts each stratum with an empty history and runs in a fresh worker process. One worker is active at a time.

### Cases

All arms use one generator: a template drawn uniformly from the stratum, each optional episode switched on with probability one half and at most three per case, settings and ranges drawn uniformly, race offsets half uniform and half close to a named instant, and ties between simultaneous events drawn uniformly. Random search draws everything afresh. Swarm search switches off a random subset of the optional episodes for an equal share of the budget, eight subsets per stratum. Adaptive search keeps cases that behaved in a new way and mutates them, with 20% fresh draws. The policies, the features they use and all weights are in `search/policies.py`, `search/mutate.py` and `search/features.py`. No policy sees a verdict.

The scenarios are described in `docs/scenarios.md`. S00, S03, S17, S19, S20, S22 and S24 are left out because their stimulus is a challenge or a diagnostic. S23, a failed session start, was added to stratum C; it is not in the original design.

### Processor time

The budget is user plus system time of the controller and its worker. It includes proposing, rejected proposals, running, scoring and feedback. One identical warm-up case per arm is not charged. The first cases are charged. The case that crosses the limit is logged and not credited. A wall-clock limit of five times the budget plus 30 s guards against a stalled machine.

No policy knows its remaining budget. Stopping every stratum at *t* therefore gives exactly the campaign that a budget of *t* per stratum would have produced, and one long run answers for all shorter budgets. With four strata, a find *t* seconds into its stratum counts as campaign time 4*t*.

## What counts

A run is admitted when it is valid: no unexplained wait, no contradiction between the byte ledger and the audio, no illegal order. Invalid runs are charged, counted by reason and never replaced. Runs stopped at the time bound stay in; rules that need a complete run answer UNKNOWN for them.

A *family* is a reviewed mechanism in `cases/index.json`. Seven count: they are local to the bridge and its SDK, located in the source, reduced, and removed by one repair. They were found and reviewed during development, with other seeds. So this study measures how fast each policy rediscovers known failures. It does not measure how many unknown ones exist.

A family counts once per arm and block, at its first witness, however many signatures it shows. If a signature appears that no family covers, one witness is chosen by the smallest trace digest over all arms and reviewed without its arm, block or time. If it meets the same criteria it becomes a counted family for all arms alike and the tables are rebuilt from the same rows. Otherwise it is listed with its standing.

A planted fault counts as detected when it was active, the rule named in advance in `search/campaign.py` fails, and the unmodified bridge does not show the same failure on the same case.

## Measures

**Primary.** Number of counted families found within 4 CPU s per arm and block, which is 1 s per stratum; mean over blocks of adaptive minus random.

**Secondary**, corrected together with Holm's method at 0.05:

1. families within 4 CPU s, swarm minus random;
2. families within 4 CPU s, adaptive minus swarm;
3. distinct state transitions at the full budget, adaptive minus random;
4. distinct event orders at the full budget, adaptive minus random;
5. planted faults detected within 1 CPU s each, adaptive minus random.

**Reported with them.** For each family and fault: blocks that found it by either budget with exact binomial intervals, and mean time to find it, where a miss counts as the full budget. Curves of families against budget with a 95% band. The number of families at 10, 20, 25, 50 and 100% of the budget. Area under the curve. Cases, invalid runs, overrun, throughput and the share of time spent in the policy.

**Sensitivity of the primary result.** The same count after 24 valid cases per stratum, and after 1.0 s of elapsed time per stratum. (24 is the smallest number of cases that any pilot cell completed in 1 s, 29, rounded down to a multiple of eight.)

## Analysis

The block is the unit. Intervals are 95% percentile intervals from 10,000 resamples of whole blocks. Tests are two-sided sign-flip tests on the mean paired difference: all sign patterns up to 20 untied pairs, 100,000 random ones above that, with (extreme + 1)/(draws + 1). This assumes that under the null the two labels of a pair could be swapped, which is stronger than equal means. An exact sign test, wins, ties, losses and the probability of superiority are given beside it. Cases inside a block are never treated as independent.

A block is excluded only if a cell ends at the wall-clock limit or the machine fails. Exclusions are listed and the result is repeated with the missing arm set to its best and worst possible count. All blocks run whatever the numbers look like on the way.

`pacing` and `repairs` are deterministic replays of listed cases. They get counts, sorted-rank percentiles and no intervals. The shares within other limits (20, 50 and 200 ms for the clear; 100, 150, 200, 300 and 500 ms for silence) are rescored from the same runs.

## Pilots

Pilots use their own seeds and enter no estimate.

| Pilot | Blocks | CPU s per stratum or fault | Families within 1 s: random, swarm, adaptive | At the end |
|---|---:|---:|---|---|
| `pilot` | 5 | 15 | 5.8, 4.8, 3.8 | the same 6 of 7 for every arm in every block |
| `pilot-2` | 5 | 5 | 4.8, 4.6, 3.6 | 6.0, 5.4, 5.6 |
| `pilot-faults` | 5 | 5 | 8.0, 7.8, 7.6 of 8 faults | all 8 in every block |

**Budget.** The design planned 60 CPU s per arm and block. In the first pilot every arm had found the same six families long before that, so a count at 60 s could not have told the arms apart. The primary budget is the smallest whole number of seconds that gives every cell its first cases and at least 20 more (24 was the smallest number seen at 1 s). This rule does not look at which arm is ahead. Five times that budget is run and reported.

**Precision.** The paired differences of both pilots have a standard deviation of 1.17. With 40 blocks a mean difference of 0.52 families would then be detected with about 80% power, with 60 blocks 0.42. In 10,000 simulated studies with 40 blocks and no real difference, 6% were significant.

**What to expect.** In both pilots adaptive search was behind random search. It was not tuned further.

## Changes after the first pilot

- Mutation of a setting whose values are names could only step to the next name in the list. It can now pick any other name.
- The time of a find is read as a budget that every stratum gets, instead of the time on the clock, so it no longer depends on the order of strata.
- The primary horizon was introduced, as described above.

## Known limits

- Eight faults and seven families are fixed panels. Intervals over seeds do not extend to other defects.
- One AI agent wrote the harness, the faults, the scenarios and the reviews.
- Several faults are caught by the shared first cases, so the panel says little about search.
- The seven families do not depend on a time limit, but their rates depend on the scenarios, which were written after reading the source.
- Processor time was measured on a shared virtual machine.

## Amendments

None.
