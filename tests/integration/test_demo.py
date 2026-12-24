"""The demo in a headless session: every page, every control, two visitors, damaged data.

It imports nothing from ``agentsim``, because the public demo is installed without it. CI
runs this file in an environment that holds only ``demo/requirements.txt`` and pytest.
"""

from __future__ import annotations

import ast
import hashlib
import io
import itertools
import json
import re
import shutil
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("streamlit", reason="needs the demo dependency group")

import streamlit as st
from streamlit.testing.v1 import AppTest

DEMO = Path(__file__).resolve().parents[2] / "demo"
sys.path.insert(0, str(DEMO))
import view  # noqa: E402

INDEX = json.loads((DEMO / "data" / "index.json").read_text(encoding="utf-8"))
CASES = {e["id"]: e for e in INDEX["cases"]}
PAGES = ("Cutting in", "What went wrong", "A planted fault", "Which search finds more")


def open_app(root: Path = DEMO) -> AppTest:
    app = AppTest.from_file(str(root / "streamlit_app.py"), default_timeout=60).run()
    assert not app.exception
    return app


def go(app: AppTest, page: str) -> AppTest:
    app.get_by_key("page").set_value(page).run()
    assert not app.exception, [e.value for e in app.exception]
    return app


def words(app: AppTest) -> str:
    parts = [e.value for kind in (app.markdown, app.caption, app.warning, app.info, app.error) for e in kind]
    return "\n".join(parts)


# -- the data ---------------------------------------------------------------------------------------


def test_every_file_matches_its_checksum_and_nothing_else_is_shipped() -> None:
    expected = {"index.json", "study.json"}
    for entry in INDEX["cases"]:
        expected |= {f"cases/{entry['id']}.json", f"cases/{entry['id']}.zip"}
        case = view.load_case(entry)
        assert case["bridge_sha"] == INDEX["bridge"]["commit"]
        assert (case["lane"] == "upstream") == (entry["shown_in"] != "fault")
    view.load_study(INDEX)
    data = DEMO / "data"
    assert {p.relative_to(data).as_posix() for p in data.rglob("*") if p.is_file()} == expected
    assert len(INDEX["cases"]) <= 24 and sum(p.stat().st_size for p in data.rglob("*") if p.is_file()) <= 15_000_000


@pytest.mark.parametrize("entry", INDEX["cases"], ids=lambda e: e["id"])
def test_a_download_is_a_complete_bundle(entry: dict[str, Any]) -> None:
    data = view.load_download(entry)
    assert len(data) == entry["zip_bytes"] <= 2_000_000
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = archive.namelist()
        assert all(n.startswith(f"{entry['id']}/") and ".." not in n for n in names)
        sums = archive.read(f"{entry['id']}/SHA256SUMS").decode()
        for line in sums.splitlines():
            want, name = line.split("  ")
            assert hashlib.sha256(archive.read(f"{entry['id']}/{name}")).hexdigest() == want
        manifest = json.loads(archive.read(f"{entry['id']}/manifest.json"))
    assert manifest["run_id"] == view.load_case(entry)["run_id"]


def test_damaged_or_missing_data_is_refused(tmp_path: Path) -> None:
    shutil.copytree(DEMO / "data", tmp_path / "data")
    root, entry = tmp_path / "data", CASES["agent-first"]
    path = root / "cases" / "agent-first.json"
    path.write_bytes(path.read_bytes().replace(b"100.0", b"900.0", 1))
    with pytest.raises(view.DataError, match="checksum"):
        view.load_case(entry, root)
    path.unlink()
    with pytest.raises(view.DataError, match="missing"):
        view.load_case(entry, root)
    index = json.loads((root / "index.json").read_text())
    index["cases"][0]["id"] = "../../etc/passwd"
    (root / "index.json").write_text(json.dumps(index))
    with pytest.raises(view.DataError, match="unsafe"):
        view.load_index(root)


# -- the arithmetic behind the pictures -------------------------------------------------------------------


def test_the_state_at_an_instant_follows_the_recording() -> None:
    case = view.load_case(CASES["agent-first"])
    before, during, after = (view.state_at(case, t) for t in (-10.0, 50.0, 150.0))
    assert before["Heard in the call"] == "reply X" and before["Participant"] == "silent"
    assert during["Heard in the call"] == "old reply X" and "talking" in during["Participant"]
    assert after["Heard in the call"] == "nothing" and after["In the bridge"] == "nothing"
    assert view.state_at(case, -150.0)["In the bridge"] == "60 ms staged"
    assert view.state_at(case, -150.0)["On the way"] == "240 ms audio"
    paced = view.load_case(CASES["paced-blocks-40"])
    assert view.state_at(paced, 80.0)["In the bridge"] == "800 ms queued", "what the late clear has to wait for"
    assert "800 ms of the old reply are ahead" in CASES["paced-blocks-40"]["note"]
    marks = dict(view.moments(case))
    assert marks[80.0] == "bridge is told, clear sent"
    assert view.neighbour(case, 0.0, 1) == 80.0 and view.neighbour(case, 80.0, -1) == 0.0
    last = max(marks)
    assert view.neighbour(case, last, 1) == last, "the last mark has no next one"


def test_waiting_audio_is_cut_at_the_edges_of_the_window() -> None:
    case = view.load_case(CASES["paced-blocks-40"])
    rows = view.waiting(case, -100.0, 200.0)
    assert (rows[0]["at"], rows[-1]["at"]) == (-100.0, 200.0)
    assert rows[0]["queued"] == view.level(case["queued"], -100.0) > 0
    assert [r["at"] for r in rows] == sorted({r["at"] for r in rows})


def test_rescoring_only_changes_the_limit() -> None:
    case = view.load_case(CASES["paced-blocks-40"])
    strict, loose = view.rescore(case, 250, 100), view.rescore(case, 1500, 2000)
    measured = {v["rule"]: v["measured"] for v in strict}
    assert measured == {v["rule"]: v["measured"] for v in loose}
    assert {v["status"] for v in strict} == {"FAIL"} and {v["status"] for v in loose} == {"PASS"}
    recorded = {v["rule"]: v["status"] for v in case["verdicts"] if v["rule"] in measured}
    assert {v["rule"]: v["status"] for v in strict} == recorded, "the recorded limits give the recorded verdicts"


def test_the_headline_says_only_what_was_heard() -> None:
    said = {i: view.headline(view.load_case(e)) for i, e in CASES.items()}
    assert said["agent-first"] == "The old reply went on for 100 ms after the cut-in."
    assert said["paced-blocks-40"] == "The old reply was still heard 1115 ms after the cut-in."
    assert said["participant-first"] == "The agent answered 440 ms after the participant had finished."
    assert said["pump-outlives-session-minimal"] == "No old reply was heard."


@pytest.mark.parametrize("entry", INDEX["cases"], ids=lambda e: e["id"])
def test_people_read_sentences_and_not_event_names(entry: dict[str, Any]) -> None:
    case = view.load_case(entry)
    said = (
        [r["what"] for r in case["chain"]] + [r["what"] for r in case["table"]] + [m["name"] for m in case["markers"]]
    )
    said += [view.plain(v["reason"]) for v in case["verdicts"] if v["status"] == "FAIL"]
    for text in (t.replace("the command resume_audio", "") for t in said):
        assert text and not re.search(r"\b[a-z]+[._][a-z]+\b", text), f"a raw event name in {text!r}"


@pytest.mark.parametrize("entry", INDEX["cases"], ids=lambda e: e["id"])
def test_marks_keep_their_distance(entry: dict[str, Any]) -> None:
    case = view.load_case(entry)
    low, high = view.window(case)
    marks = view.numbered(case, low, high)
    assert [m["number"] for m in marks] == [str(k + 1) for k in range(len(marks))]
    for row in range(len(view.STRIP)):
        places = [m["at"] for m in marks if m["row"] == row]
        assert all(b - a >= view.ROOM * (high - low) for a, b in itertools.pairwise(places)), "two numbers overlap"


@pytest.mark.parametrize("entry", INDEX["cases"], ids=lambda e: e["id"])
def test_every_timeline_can_be_drawn(entry: dict[str, Any]) -> None:
    case = view.load_case(entry)
    low, high = view.window(case)
    assert case["range"][0] <= low < high <= case["range"][1]
    chart = view.timeline(case, [low, high], 250)
    assert len(chart["layer"]) >= 6 and case["title"] in view.describe_chart(case)
    moved = view.with_cursor(chart, (low + high) / 2)
    assert moved.pop("datasets") == {view.CURSOR: [{"at": (low + high) / 2}]}
    assert moved == chart and "datasets" not in chart, "nothing but the cursor changes while playing"
    assert view.table_rows(case, *case["range"])


# -- the pages ---------------------------------------------------------------------------------------------


def test_the_first_screen_answers_its_own_question() -> None:
    app = open_app()
    assert app.title[0].value == "When someone cuts in, what keeps playing?"
    text = words(app)
    assert "#### The old reply went on for 100 ms after the cut-in." in text and "yield" in text
    for label in ("Real bridge, unmodified", "Scripted provider", "Simulated playback", INDEX["bridge"]["commit"][:7]):
        assert label in text
    assert any("agentsim replay examples/race/agent-first --strict" in c.value for c in app.code)
    app.get_by_key("pair").set_value("participant-first").run()
    assert not app.exception and "held back" in words(app)
    assert "The agent answered 440 ms after the participant had finished." in words(app)


def test_settings_select_recordings_and_never_invent_one() -> None:
    app = open_app()

    def box(name: str) -> Any:
        return next(s for s in app.selectbox if s.key.startswith(f"grid:{name}:"))

    box("chunk_ms").set_value(40).run()
    assert not app.exception
    box("pace_ms").set_value(50).run()
    assert not app.exception and "The old reply was still heard 1115 ms after the cut-in." in words(app)
    assert box("platform").disabled, "Zoom was not recorded with these settings"
    assert "over the 250 ms limit" in words(app) and "as recorded" in words(app)
    assert CASES["paced-blocks-40"]["note"] in words(app)
    app.get_by_key("budget").set_value(1500).run()
    assert "within the 1500 ms limit" in words(app) and "nothing was run again" in words(app)


def test_the_zoom_recording_says_that_nothing_more_is_heard() -> None:
    app = open_app()
    next(s for s in app.selectbox if s.key.startswith("grid:platform:")).set_value("zoom").run()
    assert not app.exception and "After the clear nothing more is heard." in words(app)
    assert "Not checked on a real platform." in words(app)
    case = view.load_case(CASES["zoom"])
    assert max(s["end"] for s in case["heard"]) == 100.0, "and the recording agrees"
    assert view.window(case)[1] > min(s["end"] for s in case["model"] if s["start"] > 0), "the unheard answer is shown"


def test_the_transport_controls() -> None:
    app = open_app()
    state = app.session_state

    def press(name: str) -> None:
        app.get_by_key(f"{name}:agent-first").click().run()
        assert not app.exception

    press("next")
    assert state["at:agent-first"] == 80.0
    press("on")
    assert state["at:agent-first"] == 90.0
    press("back")
    press("prev")
    assert state["at:agent-first"] == 0.0
    app.get_by_key("at:agent-first").set_value(55.0).run()
    assert "old reply X" in words(app)
    press("reset")
    assert state["at:agent-first"] == 0.0
    press("play")
    assert state["playing"] == "agent-first"
    press("play")
    assert state["playing"] is False
    app.get_by_key("calm").set_value(True).run()
    assert app.get_by_key("play:agent-first").disabled
    app.get_by_key("whole:agent-first").set_value(True).run()
    case = view.load_case(CASES["agent-first"])
    assert [app.get_by_key("at:agent-first").min, app.get_by_key("at:agent-first").max] == case["range"]


def test_every_reviewed_failure_in_both_sizes() -> None:
    app = go(open_app(), "What went wrong")
    families = [e["family"] for e in INDEX["cases"] if e["size"] == "minimal"]
    assert len(families) == 7
    for family in families:
        app.get_by_key("family").set_value(family).run()
        for size in ("original", "minimal"):
            app.get_by_key("size").set_value(size).run()
            assert not app.exception, (family, size, [e.value for e in app.exception])
            text = words(app)
            assert "Real bridge, unmodified" in text and "How the cause was checked" in text and "Limits" in text
            key = f"{family}-{size}"
            case = view.load_case(CASES[key])
            proof = next(v for v in case["verdicts"] if v["family"] == family)
            app.get_by_key(f"proof:{key}").click().run()
            assert app.session_state[f"at:{key}"] == pytest.approx(proof["proof_at"], abs=0.5)


def test_the_planted_fault_is_always_labelled() -> None:
    app = go(open_app(), "A planted fault")
    assert "**not** the real bridge" in app.warning[0].value
    assert "Planted fault M04, not the real bridge" in words(app) and "Real bridge, unmodified" not in words(app)


def test_the_comparison_shows_what_the_results_say() -> None:
    app = go(open_app(), "Which search finds more")
    experiments = view.load_study(INDEX)["experiments"]
    if "study" not in experiments:
        assert "has not been run" in app.info[0].value
        return
    c = experiments["study"]["tables"]["comparisons"]["primary"]["families, adaptive minus random"]
    difference = f"Difference {c['mean_difference']:+.2f}".replace("-", "−")
    better = "Adaptive" if c["mean_difference"] > 0 else "Random"
    assert difference in words(app) and f"{c['blocks']} paired blocks" in words(app)
    assert f"#### {better} search did better" in words(app)
    app.get_by_key("cohort").set_value("mutants").run()
    assert not app.exception and "say nothing about the real bridge" in words(app)


def test_two_visitors_do_not_share_anything() -> None:
    first, second = open_app(), open_app()
    first.get_by_key("next:agent-first").click().run()
    go(second, "A planted fault")
    assert first.session_state["at:agent-first"] == 80.0
    assert second.session_state["page"] == "A planted fault" and first.session_state["page"] == "Cutting in"
    assert "at:planted-fault" not in first.session_state


def test_damaged_data_switches_a_view_off_with_a_sentence(tmp_path: Path) -> None:
    root = tmp_path / "demo"
    shutil.copytree(DEMO, root, ignore=shutil.ignore_patterns("__pycache__"))
    path = root / "data" / "cases" / "agent-first.json"
    path.write_bytes(path.read_bytes() + b" ")
    source = (root / "streamlit_app.py").read_text(encoding="utf-8")
    assert "import view" in source
    saved = sys.modules.pop("view")
    st.cache_data.clear()  # an earlier test may have read the good file
    try:
        app = AppTest.from_file(str(root / "streamlit_app.py"), default_timeout=60).run()
        assert not app.exception
        assert "does not match its checksum" in app.error[0].value
    finally:
        sys.modules["view"] = saved


def test_the_demo_asks_for_nothing_and_runs_nothing() -> None:
    app = open_app()
    for page in PAGES:
        go(app, page)
        assert not app.text_input and not app.text_area and not app.get("file_uploader") and not app.chat_input
    allowed = {"__future__", "altair", "bisect", "hashlib", "json", "math", "pathlib", "re", "streamlit", "sys"}
    allowed |= {"time", "typing", "view"}
    for name in ("streamlit_app.py", "view.py"):
        tree = ast.parse((DEMO / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert {a.name.split(".")[0] for a in node.names} <= allowed
            elif isinstance(node, ast.ImportFrom):
                assert node.module and node.module.split(".")[0] in allowed
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in {"eval", "exec", "compile", "__import__", "open"}
