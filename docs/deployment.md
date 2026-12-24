# Running, publishing and deploying

**Status: tested locally, not deployed.** Publishing needs a public repository and a Streamlit Community Cloud account, and both decisions belong to the project's owner. There is no public address yet.

## Locally

```
uv venv demo-env --python 3.12
uv pip install --python demo-env/bin/python -r demo/requirements.txt
demo-env/bin/streamlit run demo/streamlit_app.py
```

The demo needs neither the bridge nor the rest of this project. It reads `demo/data/`, checks every file against its checksum, and runs nothing else. There are no keys, no sign-in and no uploads.

Measured on 24 December 2026, on the two-core Linux machine used for everything else here:

| | |
|---|---|
| Server ready after the start command | 0.5 to 0.8 s, the very first time 1.2 s |
| First timeline after opening the page | about 3 s for the first visitor, then 1 to 2 s |
| Memory, one visitor | 175 MB |
| Memory, five visitors who all play a recording | 180 MB |
| Data and installed packages | 0.8 MB and 570 MB |

A timeline takes about 0.3 s to build, so it is built once and kept; while a recording plays, only the position of the cursor is sent. The page works with every other network name blocked, on a phone-sized window, and by keyboard. Text has a contrast of at least 4.5 to 1 on all four pages. To check the demo on its own, the last part in an installed Chrome or Chromium:

```
uv pip install --python demo-env/bin/python pytest==9.2.0 playwright==1.63.0
demo-env/bin/python -m pytest -q --noconftest tests/integration/test_demo.py tests/integration/test_demo_browser.py
```

## The repository

Not created. The proposed name is `rishav-singh15/AgentSim`. Before anything is published, its owner decides on a licence: without a `LICENSE` file others may read the code but not reuse it.

The release comes as a ZIP and as a Git bundle. The bundle holds the history, and with it the commit that froze the study's protocol before the study ran:

```
git clone -b main AgentSim-v0.1.0.bundle AgentSim
cd AgentSim
git remote remove origin
gh auth status
gh repo create rishav-singh15/AgentSim --public --source=. --remote=origin --push
git push origin protocol-freeze
```

Then wait for the `ci` workflow. It fetches the bridge from its own repository inside the job and keeps none of it. When it is green, tag that commit `v0.1.0` and attach the ZIP and its checksum to a release. The commands of all jobs pass locally in clean clones, but the workflows themselves have never run on GitHub, so expect to fix something small.

## On Streamlit Community Cloud

Checked against the [deployment](https://docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/deploy) and [dependency](https://docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/app-dependencies) pages on 23 December 2026.

1. Sign in at share.streamlit.io with the account that owns the repository. Give access to this repository only.
2. *Create app*, then choose an existing app from GitHub: repository `AgentSim`, branch `main`, file `demo/streamlit_app.py`. Pick a subdomain.
3. In *Advanced settings* choose Python 3.12. Leave *Secrets* empty.
4. Deploy and read the build log. It must install `demo/requirements.txt`. The service looks beside the entry file first, so the project's own `uv.lock` in the root is not used. If the log shows otherwise, stop.
5. Open the address in a private window, signed out, and go through the list below.
6. Only then add the address to the README, with the date and the commit it was checked at.

No system packages are needed, so there is no `packages.txt`.

### What to check on the public address

- [ ] The first page shows a timeline without anyone signing in.
- [ ] *Agent first*: the old reply goes on for 100 ms. *Participant first*: the agent answers 440 ms after the participant has finished.
- [ ] Block size 40 ms, then pause 50 ms: the old reply is still heard after 1115 ms.
- [ ] Play, pause, step, next mark and reset work, by mouse and by keyboard.
- [ ] *What went wrong*: a recording as found and reduced, and the jump to the proof.
- [ ] *A planted fault* says that it is not the real bridge.
- [ ] *Which search finds more* shows the same numbers as `docs/report.md`.
- [ ] A downloaded recording unpacks, and `agentsim replay` accepts it on a machine that is set up.
- [ ] A phone-sized window is readable.
- [ ] After a reload from sleep the first page appears again.

Apps on this service go to sleep when nobody visits. Do not keep one awake artificially.

### If something breaks

- *A view says its data could not be verified*: the files in `demo/data` do not belong together. Run `agentsim export-demo --index cases/index.json --out demo/data` and commit the result.
- *The build fails*: compare the log with `demo/requirements.txt`, which is exported from `uv.lock`.
- *A new version is worse*: revert the commit. Never rewrite history to fix a deployment.
