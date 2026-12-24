"""AgentSim demo: recorded runs of a real bridge, one instant at a time.

Read-only. It shows reviewed recordings that ship with the app, needs no account and no
key, and executes nothing but the arithmetic for this page.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent))
import view

SPEEDS = {"0.1×": 0.1, "0.5×": 0.5, "1×": 1.0, "2×": 2.0}
FRAME_S = 0.2
PAGES = ("Cutting in", "What went wrong", "A planted fault", "Which search finds more")

st.set_page_config(page_title="AgentSim: what keeps playing?", page_icon="◐", layout="wide")
st.html(
    "<style>.block-container{max-width:1200px;padding-top:4.5rem;font-variant-numeric:tabular-nums}"
    " .stApp h1{font-size:2.1rem;padding:.2rem 0} .stApp h4{padding:.2rem 0}</style>"
)


@st.cache_data(show_spinner=False)
def index() -> dict[str, Any]:
    return view.load_index()


@st.cache_data(show_spinner=False, max_entries=24)
def _case(case_id: str, sha256: str) -> dict[str, Any]:
    return view.load_case(entry_of(case_id))


def case_of(case_id: str) -> dict[str, Any]:
    return _case(case_id, entry_of(case_id)["sha256"])


@st.cache_data(show_spinner=False, max_entries=128)
def drawing(case_id: str, sha256: str, low: float, high: float, yield_ms: float | None) -> dict[str, Any]:
    """The timeline without its cursor. Building it takes longer than a frame of playing."""
    return view.timeline(case_of(case_id), [low, high], yield_ms)


@st.cache_data(show_spinner=False)
def study() -> dict[str, Any]:
    return view.load_study(index())


def entry_of(case_id: str) -> dict[str, Any]:
    return next(e for e in index()["cases"] if e["id"] == case_id)


def entries(place: str) -> list[dict[str, Any]]:
    return [e for e in index()["cases"] if e["shown_in"] == place]


# -- the timeline and its controls ------------------------------------------------------------------


def moved(case_id: str, to: float) -> None:
    """Put the cursor somewhere and stop playing. Runs before the page is drawn again."""
    st.session_state[f"at:{case_id}"] = to
    st.session_state["playing"] = False


def shifted(case_id: str, by: float, low: float, high: float) -> None:
    """Relative to where the cursor is now, which playing may have moved since the last draw."""
    at = float(st.session_state.get(f"at:{case_id}", 0.0))
    moved(case_id, min(max(at + by, low), high))


def jumped(case_id: str, step: int, low: float, high: float) -> None:
    at = float(st.session_state.get(f"at:{case_id}", 0.0))
    moved(case_id, min(max(view.neighbour(case_of(case_id), at, step), low), high))


def toggled(case_id: str, high: float) -> None:
    """Play or pause. Done before the page is drawn, so that it is drawn once and completely."""
    if st.session_state.get("playing") == case_id:
        st.session_state["playing"] = False
        return
    st.session_state["playing"] = case_id
    st.session_state["tick"] = time.monotonic()
    if float(st.session_state.get(f"at:{case_id}", 0.0)) >= high:
        st.session_state["restart"] = case_id


def player(case: dict[str, Any], yield_ms: float | None = None) -> None:
    """The timeline, its transport buttons and what each part holds at the cursor."""
    key = case["id"]
    whole = st.session_state.get(f"whole:{key}", False)
    span = case["range"] if whole else view.window(case)
    low, high = float(span[0]), float(span[1])
    if st.session_state.get("calm"):
        st.session_state["playing"] = False
    playing = st.session_state.get("playing") == key
    picture = drawing(key, entry_of(key)["sha256"], low, high, yield_ms)

    @st.fragment(run_every=FRAME_S if playing else None)
    def stage() -> None:
        at_key = f"at:{key}"
        at = min(max(float(st.session_state.get(at_key, 0.0)), low), high)
        if st.session_state.pop("restart", None) == key:
            at = low
        if st.session_state.get("playing") == key:
            now = time.monotonic()
            passed = min(now - st.session_state.get("tick", now), 1.0)
            st.session_state["tick"] = now
            at += passed * 1000 * SPEEDS[st.session_state.get("speed", "0.1×")]
            if at >= high:
                moved(key, high)
                st.rerun()
        st.session_state[at_key] = at
        st.vega_lite_chart(
            spec=view.with_cursor(picture, at),
            width="stretch",
            theme=None,
            key=f"chart:{key}",
            alt=view.describe_chart(case),
        )
        marks = view.numbered(case, low, high)
        st.caption(" · ".join(f"**{m['number']}** {m['name']}, {m['at']:.0f} ms" for m in marks))
        st.slider(
            f"Time, in milliseconds after {case['zero']}",
            min_value=low,
            max_value=high,
            step=0.5,
            key=at_key,
            format="%.1f",
        )
        cells = st.container(horizontal=True, gap="small")
        for name, text in view.state_at(case, at).items():
            cells.markdown(f"**{name}**  \n{text}", width=140)

    stage()
    row = st.columns([0.9, 1, 1, 1.25, 1, 1], vertical_alignment="bottom")
    calm = st.session_state.get("calm", False)
    row[0].button(
        "Pause" if playing else "Play",
        icon=":material/pause:" if playing else ":material/play_arrow:",
        disabled=calm,
        width="stretch",
        on_click=toggled,
        args=(key, high),
        key=f"play:{key}",
        help="Switched off while motion is reduced" if calm else None,
    )
    edges = (low, high)
    row[1].button("Back 10 ms", width="stretch", on_click=shifted, args=(key, -10, *edges), key=f"back:{key}")
    row[2].button("On 10 ms", width="stretch", on_click=shifted, args=(key, 10, *edges), key=f"on:{key}")
    row[3].button("Previous mark", width="stretch", on_click=jumped, args=(key, -1, *edges), key=f"prev:{key}")
    row[4].button("Next mark", width="stretch", on_click=jumped, args=(key, 1, *edges), key=f"next:{key}")
    row[5].selectbox("Speed", list(SPEEDS), key="speed", help="1× is real time")
    left, middle, right = st.columns([1, 1.2, 1.2])
    left.button("Reset", on_click=moved, args=(key, 0.0), key=f"reset:{key}")
    middle.toggle("Show the whole recording", key=f"whole:{key}")
    right.toggle("Reduce motion", key="calm")


def key_of_colours(case: dict[str, Any]) -> None:
    lost = "▬ speech that reached nobody &nbsp; " if case["unheard"] else ""
    st.markdown(
        f"<span style='color:{view.PARTICIPANT}'>■</span> participant &nbsp; "
        f"<span style='color:{view.REPLY}'>■</span> reply &nbsp; "
        f"<span style='color:{view.OLD}'>■</span> old reply after the cut-in, dashed edge &nbsp; "
        f"◆ clear &nbsp; {lost}<br>"
        "X is the reply that is interrupted, Y the answer that follows. In the bridge, audio first waits in a queue"
        " (pale) and is then staged for the next block (darker).",
        unsafe_allow_html=True,
    )


def provenance(case: dict[str, Any]) -> None:
    """What this recording is, always visible."""
    where = index()["bridge"]
    row = st.container(horizontal=True)
    if case["lane"] == "upstream":
        row.badge("Real bridge, unmodified", icon=":material/check:", color="green")
    else:
        row.badge(
            f"Planted fault {case['lane'].partition(':')[2]}, not the real bridge",
            icon=":material/warning:",
            color="orange",
        )
    row.badge("Scripted provider", color="gray")
    row.badge("Simulated playback", color="gray")
    row.markdown(
        f"Bridge [`{where['commit'][:7]}`]({where['repository']}/tree/{where['commit']}) · profile {case['profile']}"
        f" · run `{case['run_id'][:10]}`"
    )


def evidence(case: dict[str, Any]) -> None:
    """The recording as a table, its verdicts, the command that repeats it, and the files."""
    entry = entry_of(case["id"])
    low, high = case["range"] if st.session_state.get(f"whole:{case['id']}") else view.window(case)
    with st.expander("The same events as a table"):
        st.dataframe(view.table_rows(case, low, high), hide_index=True, width="stretch", key=f"table:{case['id']}")
    with st.expander("Every rule that was checked"):
        st.dataframe(
            [
                {
                    "Result": v["status"],
                    "Rule": v["rule"],
                    "Checks that": v["checks"],
                    "Measured (ms)": v["measured_ms"],
                    "Limit (ms)": v["limit_ms"],
                    "Note": v["reason"],
                }
                for v in case["verdicts"]
            ],
            hide_index=True,
            width="stretch",
            key=f"rules:{case['id']}",
        )
        st.caption("NA: the situation did not come up. UNKNOWN: this setup cannot see enough to decide.")
    st.markdown("**Run it again** from a checkout that has been set up:")
    st.code(case["command"], language=None)
    st.download_button(
        f"Download this recording ({entry['zip_bytes'] / 1000:.0f} kB)",
        view.load_download(entry),
        file_name=f"{case['id']}.zip",
        mime="application/zip",
        on_click="ignore",
        key=f"zip:{case['id']}",
        help="A complete replay bundle: stimulus, choices, trace, verdicts and checksums",
    )


# -- pages --------------------------------------------------------------------------------------------


def cutting_in() -> None:
    choices = entries("pair")
    names = {"agent-first": "Agent first", "participant-first": "Participant first"}
    switch, duty = st.columns([1, 2.4], vertical_alignment="center")
    first = switch.segmented_control(
        "Who speaks first?",
        [e["id"] for e in choices],
        format_func=lambda i: names.get(i, i),
        default=choices[0]["id"],
        required=True,
        key="pair",
        label_visibility="collapsed",
    )
    yields = first == "agent-first"
    duty.markdown(
        "The agent is talking. It should **yield**: stop, and keep nothing of the old reply for later."
        if yields
        else "The participant is already talking. The reply should be **held back** until they finish."
    )
    # The picture comes first in the page, so it is also first on a narrow screen.
    main, side = st.columns([3.4, 1], gap="large")
    with side:
        if yields:
            chosen = variation([entry_of("agent-first"), *entries("grid")])
            budget = st.slider("Allowed time to fall silent (ms)", 50, 1500, 250, 50, key="budget")
        else:
            chosen, budget = str(first), None
            st.caption("Recorded with 240 ms blocks, no pause and Meet rules, like the first recording.")
    case, entry = case_of(chosen), entry_of(chosen)
    with main:
        st.markdown(f"#### {view.headline(case)}")
        for v in view.rescore(case, budget, 100) if budget else []:
            if v["rule"] != "R3-yield":
                continue
            word = "within" if v["status"] == "PASS" else "over"
            icon = ":material/check_circle:" if v["status"] == "PASS" else ":material/cancel:"
            source = "rescored here, nothing was run again" if v["changed"] else "as recorded"
            silent = f"Silent after {v['measured']:.0f} ms, {word} the {v['limit']:.0f} ms limit."
            st.markdown(f"{icon} {silent} _{source}_")
        if entry["shown_in"] == "grid" and entry["note"]:
            st.markdown(entry["note"])
        provenance(case)
        player(case, float(budget) if budget else None)
        key_of_colours(case)
        st.caption(choices[0]["note"])
    evidence(case)


def picked(name: str, widget: str) -> None:
    """Take over a setting before the page is drawn, because it decides what the others offer."""
    st.session_state["grid"][name] = st.session_state[widget]


def variation(grid: list[dict[str, Any]]) -> str:
    """Four settings. Only values that were recorded together with the others can be chosen."""
    labels = {
        "chunk_ms": ("Block size in the bridge", lambda v: f"{v} ms"),
        "pace_ms": ("Pause after each block", lambda v: f"{v} ms" if v else "none"),
        "cut_ms": ("Participant cuts in after", lambda v: f"{v} ms of reply"),
        "platform": ("Platform rules", lambda v: str(v).capitalize()),
    }
    now = st.session_state.setdefault("grid", dict(grid[0]["params"]))
    for name, (title, show) in labels.items():
        others = {k: v for k, v in now.items() if k != name}
        legal = sorted(
            {g["params"][name] for g in grid if all(g["params"][k] == v for k, v in others.items())}, key=str
        )
        missing = sorted({g["params"][name] for g in grid} - set(legal), key=str)
        widget = f"grid:{name}:{sorted(others.items())}"
        st.selectbox(
            title,
            legal,
            index=legal.index(now[name]),
            format_func=show,
            key=widget,
            on_change=picked,
            args=(name, widget),
            disabled=len(legal) == 1,
            help="Not recorded with the other settings: " + ", ".join(show(m) for m in missing) if missing else None,
        )
    st.caption("Every combination offered here was recorded. The others are left out.")
    return next(g["id"] for g in grid if g["params"] == now)


def went_wrong() -> None:
    families = {f["id"]: f for f in study()["families"] if f["counted"]}
    shown = [e for e in entries("findings") if e["size"] == "minimal"]
    left, right = st.columns([3, 1], vertical_alignment="bottom")
    family_id = left.selectbox(
        "Reviewed failure of the unmodified bridge",
        [e["family"] for e in shown],
        format_func=lambda f: families[f]["title"],
        key="family",
    )
    family = families[family_id]
    size = right.segmented_control(
        "Recording",
        ["original", "minimal"],
        format_func={"original": "As found", "minimal": "Reduced"}.get,
        default="original",
        required=True,
        key="size",
    )
    case = case_of(f"{family_id}-{size}")
    pair = {s: case_of(f"{family_id}-{s}")["scripted_events"] for s in ("original", "minimal")}
    st.markdown(f"#### {family['effect']}")
    st.markdown(
        f"{pair['original']} scripted events as found, **{pair['minimal']} after reduction**."
        f" Showing {case['scripted_events']}."
    )
    proof = next((v for v in case["verdicts"] if v["family"] == family_id), None)
    if proof is not None:
        words, button = st.columns([4, 1], vertical_alignment="center")
        reason = view.plain(proof["reason"])
        words.markdown(f":material/cancel: **Broken rule {proof['rule']}:** {proof['checks']}. Here, {reason}.")
        button.button(
            "Jump to the proof", on_click=moved, args=(case["id"], proof["proof_at"]), key=f"proof:{case['id']}"
        )
    provenance(case)
    player(case)
    key_of_colours(case)
    st.markdown(f"**What happens in the code.** {family['mechanism']}")
    st.markdown("In the bridge's source: " + ", ".join(f"`{w}`" for w in family["where"]))
    st.markdown(f"**How the cause was checked.** {family['control']}")
    st.markdown(f"**Limits.** {family['limits']}")
    with st.expander("Step by step", expanded=True):
        st.dataframe(
            [{"Time (ms)": e["at"], "Event": e["what"]} for e in case["chain"]],
            hide_index=True,
            width="stretch",
            key=f"chain:{case['id']}",
        )
    evidence(case)


def planted() -> None:
    st.warning(
        "This recording is **not** the real bridge. One fault was added on purpose to check that the tests notice it.",
        icon=":material/warning:",
    )
    entry = entries("fault")[0]
    case = case_of(entry["id"])
    st.markdown(f"#### {entry['title']}")
    st.markdown(entry["note"])
    for v in case["verdicts"]:
        if v["status"] == "FAIL" and v["rule"].startswith("R3"):
            reason = view.plain(v["reason"])
            st.markdown(f":material/cancel: **Noticed by rule {v['rule']}:** {v['checks']}. Here, {reason}.")
    provenance(case)
    player(case)
    key_of_colours(case)
    evidence(case)


def compared() -> None:
    data = study()["experiments"]
    if "study" not in data:
        st.info("The comparison has not been run for this release.")
        return
    cohort = st.segmented_control(
        "Searching",
        [c for c in ("study", "mutants") if c in data],
        format_func={"study": "the unmodified bridge", "mutants": "planted faults"}.get,
        default="study",
        required=True,
        key="cohort",
    )
    t = data[cohort]["tables"]
    if cohort == "study":
        real_bridge(t)
    else:
        planted_faults(t)
    st.markdown(
        "Methods, protocol and every number: `docs/report.md`, `experiments/protocol.md` and `experiments/results/`."
    )


def signed(value: float) -> str:
    return f"{value:+.2f}".replace("-", "−")


def verdict_line(c: dict[str, Any], what: str) -> str:
    low, high = c["interval_95"]
    if low > 0 or high < 0:
        lead = f"{'Adaptive' if c['mean_difference'] > 0 else 'Random'} search did better"
    else:
        lead = "No clear difference between adaptive and random search"
    return (
        f"#### {lead}\n{what}: adaptive {c['mean_left']:.2f}, random {c['mean_right']:.2f} per block."
        f" Difference {signed(c['mean_difference'])}, 95% interval {signed(low)} to {signed(high)},"
        f" {c['blocks']} paired blocks."
    )


def by_budget(entry: dict[str, Any]) -> str:
    return f"{entry['by_primary']} → {entry['by_end']}"


def real_bridge(t: dict[str, Any]) -> None:
    arms = view.arms_of(t)
    early, end = t["primary_cpu_s"], t["horizon_cpu_s"]
    primary = t["comparisons"]["primary"]["families, adaptive minus random"]
    st.markdown(
        verdict_line(primary, f"Known failures found within {early:g} processor seconds, of {len(t['families'])}")
    )
    st.altair_chart(
        view.discovery({"tables": t}),
        width="stretch",
        theme=None,
        key="curves",
        alt="Mean number of known failures found against processor time, one line per search: "
        + ", ".join(f"{arm} {t['curves'][arm]['mean'][-1]:.1f} at the end" for arm in arms),
    )
    st.caption(
        f"Mean over {t['blocks']} blocks with 95% bands. Every search had {end:g} processor seconds per block"
        f" and the same first cases. The comparison at {early:g} seconds was fixed before the study ran."
    )
    st.markdown(f"**In how many of the {t['blocks']} blocks each failure was found**, by {early:g} → {end:g} seconds")
    titles = {f["id"]: f["title"] for f in study()["families"]}
    st.dataframe(
        [
            {"Failure": titles[name], **{arm.capitalize(): by_budget(by[arm]) for arm in arms}}
            for name, by in sorted(t["families"].items(), key=lambda kv: kv[1]["random"]["mean_cpu_s"])
        ],
        hide_index=True,
        width="stretch",
        key="found",
    )
    spent = ", ".join(f"{arm} {t['arms'][arm]['valid']:,}" for arm in arms)
    st.caption(f"Valid cases run: {spent}. Invalid: {sum(sum(a['invalid'].values()) for a in t['arms'].values())}.")


def planted_faults(t: dict[str, Any]) -> None:
    arms = view.arms_of(t)
    early, end = t["primary_cpu_s_per_fault"], t["budget_cpu_s_per_fault"]
    c = t["comparisons"]["secondary"]["labelled faults, adaptive minus random"]
    st.markdown(verdict_line(c, f"Of {len(t['faults'])} planted faults, noticed within {early:g} s each"))
    st.markdown(
        f"**In how many of the {t['blocks']} blocks each fault was noticed**, by {early:g} → {end:g} seconds,"
        " and the mean time until then"
    )
    st.dataframe(
        [
            {
                "Planted fault": name,
                **{arm.capitalize(): by_budget(by[arm]) for arm in arms},
                **{f"{arm.capitalize()}, s": f"{by[arm]['mean_cpu_s']:.2f}" for arm in arms},
            }
            for name, by in t["faults"].items()
        ],
        hide_index=True,
        width="stretch",
        key="faults",
    )
    st.caption(
        f"A miss would count with the full {end:g} s. These faults were written for this test and say nothing about"
        " the real bridge."
    )


def main() -> None:
    st.title("When someone cuts in, what keeps playing?")
    st.markdown(
        "A voice agent produces speech faster than it is spoken, so part of every answer is waiting somewhere: in the"
        " bridge, on the way, or at the meeting platform. When a participant starts to talk, all of it has to go."
    )
    page = st.segmented_control(
        "Show", PAGES, default=PAGES[0], required=True, key="page", label_visibility="collapsed"
    )
    if st.session_state.get("last") != page:
        st.session_state["last"] = page
        st.session_state["playing"] = False
    {PAGES[0]: cutting_in, PAGES[1]: went_wrong, PAGES[2]: planted, PAGES[3]: compared}[page]()
    st.divider()
    st.caption(
        "Independent project, not affiliated with MeetStream or OpenAI. All recordings are synthetic: no calls,"
        " no people, no voices. How often these situations occur in real meetings is not known."
    )


try:
    main()
except view.DataError as problem:
    st.error(f"This view is switched off because its data could not be verified: {problem}.")
