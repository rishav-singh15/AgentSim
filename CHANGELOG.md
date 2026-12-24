# Changelog

Only changes that were made are listed here.

## 0.1.0 (24 December 2026, not published)

First version.

- Runs the MeetStream bridge at `f6a2f94`, unmodified, with the SDK it pins, on a virtual clock and without network.
- 32 scenarios, 18 rules, 8 labelled faults and 4 test repairs.
- Sealed cases that replay record by record, and a reducer for failing ones.
- Three search policies with a processor-time ledger, and the study that compares them.
- Seven reviewed failure families in the bridge, each with a reduced case.
- A read-only demo.
