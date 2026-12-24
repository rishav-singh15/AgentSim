# Release checklist

Version 0.1.0, checked on 23 and 24 December 2026 on the machine named in the [report](report.md#11-identifiers). "Passed" means that the named command or test was run and gave the expected result. Names in `code` are tests or commands in this repository.

| # | What | Status |
|---:|---|---|
| 1 | Pin, rights, versions, fingerprint | passed |
| 2 | Real code, really offline | passed |
| 3 | Orders, formats, delays, reconnects, shutdown | passed |
| 4 | Traces are sound | passed |
| 5 | Replay, diagnosis, reduction, controls | passed |
| 6 | No leak into the search; tables follow from rows | passed, with one reviewer |
| 7 | Limits, seeds, invalid runs, overhead, deviations | passed |
| 8 | Wheel, source package, archive | passed |
| 9 | Demo | passed locally |
| 10 | Publication | **blocked**: waits for the owner |
| 11 | Private material and outreach | passed; nothing was sent |
| 12 | Handoff | goes with the archive |

## Evidence

**1. Pin, rights, versions, fingerprint.** `upstream.lock.json` pins the commit, 29 files and the SDK. `agentsim doctor` compares them and prints the runtime. Every worker start does the same (`test_checkout_matches_every_pinned_digest`, `test_a_changed_upstream_file_is_refused`). `uv lock --check` passes. The bridge has no licence ([source audit](source-audit.md#rights)), and `test_no_upstream_source_is_included` finds no line of it here, archives included.

**2. Real code, really offline.** The bridge's own 14 tests pass unchanged in its own environment (`test_upstreams_own_tests_pass_unchanged`). Cases execute 78% to 100% of the four central files ([what is left out](source-audit.md#how-much-of-it-runs)). Sockets, name lookups, subprocesses and threads are refused, and the worker proves that before its first case (`test_isolation_is_proved_before_any_case_runs`). After setup everything was also run in a network namespace that has only the loopback device.

**3. Orders, formats, delays, reconnects, shutdown.** Both orders of the race, late chunks and pacing: `test_session.py`. Same-instant cancellation and wake-up: `test_clock.py`. Frames `0x01` and `0x04`, reconnects, admission, clear and resume per platform: `test_reconnect.py`, `test_queue.py`. Cancelled and stranded tasks, generations of sessions: `test_cancellation.py`. The same nine cases on the original app with a real server: `test_asgi.py`. Tasks that survive a session are recorded before the harness cleans up (`test_rescue_is_never_part_of_the_evidence`).

**4. Traces are sound.** A trace with an impossible order, a missing cause or a contradiction is refused, not judged (`test_impossible_traces_are_refused`, `test_contradictions_are_invalid_not_judged`). The study and its companions ran 222,325 valid cases and no invalid one; 1,174 reached the time bound and are marked. Rules that cannot decide say UNKNOWN.

**5. Replay, diagnosis, reduction, controls.** 100 cold processes repeated every record (`AGENTSIM_COLD_REPLAYS=100`, 24 December). A mismatch names the first different record. `agentsim regress` holds for 14 of 14 failure bundles and 11 of 11 examples. Rules are checked against hand-written traces (`test_oracle.py`). All 2,250 credited finds repeated and disappeared with their repair.

**6. No leak into the search.** Policies receive features and never a verdict (`test_monitors_cannot_see_labels`, `test_goals_name_situations_not_failures`). Real findings and planted faults cannot share an experiment. `scripts/verify_release.py` rebuilds every summary from its rows and compares the report's tables and the demo's numbers. *Limit:* findings were reviewed without seeing which policy produced them, but by the agent that wrote the code.

**7. Limits and deviations.** [Report](report.md), sections 4, 7, 9 and 10. No failure in the study was left unreviewed. The result is negative and reported as such: H1, H2 and H3 came out against the adaptive policy.

**8. Wheel, source package, archive.** The wheel was installed outside the repository, fetched the bridge and ran, replayed and drew cases. The first attempt failed because the command line needed NumPy; that is fixed and tested. The archive builds to the same bytes twice, and again from its own extracted files. In a new folder with a space in its name it was installed, set up and run through the README's commands, the short ones of the [guide](reproducibility.md), the whole test suite and the demo's tests. All of that except the installation ran without network. The long campaigns were not repeated there. Nothing private was found, archives included.

**9. Demo.** Installed from `demo/requirements.txt` alone. 112 headless tests and 9 in Chrome: every page, keyboard only, even playback, pausing, phone-sized window, two visitors, download, no request to any other host ([numbers](deployment.md)). Playing in a real browser showed two faults that the headless tests could not see, jerky playback and buttons that vanished after a pause. Both are fixed and have a test.

**10. Publication.** Not done: no repository, no push, no CI run, no tag, no release, no public demo. The workflows have never run on GitHub. Their commands were run here instead, each job in its own clean clone, and all pass. Two jobs failed at first, a type check that leaned on packages of the development environment and a test without its marker; both are fixed. The owner decides the licence, the repository's name and visibility, and the deployment.

**11. Private material and outreach.** `private/` is ignored by Git, and packaging refuses it. The whole Git history was scanned too: no private material and no line of the bridge in any version of any file. The draft of a message is delivered separately and was not sent. No meeting, account, key or paid service was used.

**12. Handoff.** The message that comes with the archive lists every deliverable, its hash and what is still open.
