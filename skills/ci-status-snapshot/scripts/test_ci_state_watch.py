#!/usr/bin/env python3
"""Small deterministic checks for ci_state_watch.py.

Classifier behaviour lives in test_ci_status_snapshot.py; this file only covers
the watch loop (silence, debounce, fingerprint, timeout).
"""

from __future__ import annotations

from ci_state_watch import watch


def snapshot(conclusion: str, pending: int) -> dict[str, object]:
    return {
        "provider": "github",
        "number": 87,
        "conclusion": conclusion,
        "state": "OPEN",
        "head_sha": "abc123",
        "review": "REVIEW_REQUIRED",
        "merge_state": "BLOCKED",
        "draft": False,
        "auto_merge": False,
        "ci": {"pending": pending},
        "pending_checks": ["test"] if pending else [],
        "blockers": ["review required"] if conclusion == "WAIT" else [],
    }


def test_silent_until_change() -> None:
    states = iter([snapshot("WAIT", 1), snapshot("WAIT", 1), snapshot("DONE", 0)])
    event, exit_code = watch(lambda: next(states), 0, 3, 0, sleep_fn=lambda _: None)
    assert exit_code == 0
    assert event["event"] == "change"
    assert "initial" not in event
    assert event["current"]["conclusion"] == "DONE"


def test_errors_are_debounced() -> None:
    calls = 0

    def fail() -> dict[str, object]:
        nonlocal calls
        calls += 1
        raise RuntimeError("temporary API error")

    event, exit_code = watch(fail, 0, 3, 0, sleep_fn=lambda _: None)
    assert calls == 3
    assert exit_code == 2
    assert event["event"] == "error"


def test_terminal_baseline_fires_immediately() -> None:
    # snapshot->arm race: state left WAIT before the watcher started
    states = iter([snapshot("ACTION", 0)])
    event, exit_code = watch(lambda: next(states), 0, 3, 0, sleep_fn=lambda _: None)
    assert exit_code == 0
    assert event["event"] == "change"
    assert event.get("initial") is True
    assert event["current"]["conclusion"] == "ACTION"


def test_check_progress_does_not_wake() -> None:
    # per-check progress (pending 3 -> 1) is not decision-relevant
    states = iter([snapshot("WAIT", 3), snapshot("WAIT", 2), snapshot("WAIT", 1), snapshot("DONE", 0)])
    event, exit_code = watch(lambda: next(states), 0, 3, 0, sleep_fn=lambda _: None)
    assert exit_code == 0
    assert event["current"]["conclusion"] == "DONE"


def test_human_gate_change_wakes() -> None:
    # review approval ALONE (merge gate unchanged) keeps conclusion WAIT but
    # must wake — guards the review field's presence in the fingerprint
    approved = snapshot("WAIT", 0)
    approved["review"] = "APPROVED"
    states = iter([snapshot("WAIT", 0), approved])
    event, exit_code = watch(lambda: next(states), 0, 3, 0, sleep_fn=lambda _: None)
    assert exit_code == 0
    assert event["current"]["review"] == "APPROVED"

    # merge gate change alone must also wake
    unblocked = snapshot("WAIT", 0)
    unblocked["merge_state"] = "CLEAN"
    states = iter([snapshot("WAIT", 0), unblocked])
    event, exit_code = watch(lambda: next(states), 0, 3, 0, sleep_fn=lambda _: None)
    assert exit_code == 0
    assert event["current"]["merge_state"] == "CLEAN"


def test_new_push_wakes() -> None:
    # a force-push/new commit changes only head_sha; must wake
    pushed = snapshot("WAIT", 1)
    pushed["head_sha"] = "def456"
    states = iter([snapshot("WAIT", 1), pushed])
    event, exit_code = watch(lambda: next(states), 0, 3, 0, sleep_fn=lambda _: None)
    assert exit_code == 0
    assert event["current"]["head_sha"] == "def456"


def test_push_before_first_read_wakes() -> None:
    pushed = snapshot("WAIT", 1)
    pushed["head_sha"] = "def456"
    states = iter([pushed])
    event, exit_code = watch(lambda: next(states), 0, 3, 0, sleep_fn=lambda _: None, expected_head="abc123")
    assert exit_code == 0
    assert event["initial"] is True and event["reason"] == "head_changed"
    assert event["expected_head"] == "abc123"
    assert event["current"]["head_sha"] == "def456"
    assert event["current"]["snapshot_time_utc"]


def test_matching_handoff_stays_silent_until_change() -> None:
    states = iter([snapshot("WAIT", 2), snapshot("WAIT", 1), snapshot("DONE", 0)])
    event, exit_code = watch(lambda: next(states), 0, 3, 0, sleep_fn=lambda _: None, expected_head="abc123")
    assert exit_code == 0 and "initial" not in event
    assert event["current"]["conclusion"] == "DONE"


def test_missing_head_cannot_establish_handoff() -> None:
    missing = snapshot("WAIT", 1)
    missing.pop("head_sha")
    event, exit_code = watch(lambda: missing, 0, 3, 0, sleep_fn=lambda _: None, expected_head="abc123")
    assert exit_code == 2 and event["consecutive_errors"] == 3
    assert event["last_snapshot"] is None


def test_error_preserves_last_observation_without_claiming_freshness() -> None:
    calls = 0

    def sequence() -> dict[str, object]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return snapshot("WAIT", 1)
        raise RuntimeError("connection unavailable")

    event, exit_code = watch(sequence, 0, 3, 0, sleep_fn=lambda _: None)
    assert exit_code == 2 and "current" not in event
    assert event["last_snapshot"]["head_sha"] == "abc123"
    assert event["last_snapshot"]["snapshot_time_utc"]


def test_cli_emits_one_targeted_event() -> None:
    import io
    import json
    from contextlib import redirect_stdout
    from unittest.mock import patch

    from ci_state_watch import main

    pushed = snapshot("WAIT", 1)
    pushed["head_sha"] = "b" * 40
    output = io.StringIO()
    with patch("sys.argv", ["ci_state_watch.py", "--provider", "gitlab", "--selector", "2400", "--expected-head", "a" * 40, "--timeout-seconds", "1"]), \
         patch("ci_state_watch.take_snapshot", return_value=pushed), redirect_stdout(output):
        assert main() == 0
    lines = output.getvalue().splitlines()
    assert len(lines) == 1
    event = json.loads(lines[0])
    assert event["watch"]["selector"] == "2400"
    assert event["watch"]["expected_head"] == "a" * 40
    assert event["watch"]["cwd"] and event["event_time_utc"]
    assert event["current"]["head_sha"] == "b" * 40


def test_sleep_capped_by_timeout() -> None:
    sleeps: list[float] = []
    clock = iter([0.0, 0.5, 0.5, 2.0, 2.0])
    event, exit_code = watch(
        lambda: snapshot("WAIT", 1),
        3600,
        3,
        1.0,
        sleep_fn=sleeps.append,
        monotonic_fn=lambda: next(clock),
    )
    assert exit_code == 3
    assert event["event"] == "timeout"
    assert all(s <= 1.0 for s in sleeps), sleeps
    assert "current" not in event
    assert event["last_snapshot"]["head_sha"] == "abc123"
    assert event["last_snapshot"]["snapshot_time_utc"]


def test_recovery_resets_debounce() -> None:
    # fail, fail, recover, then 3 consecutive fails: only the final run trips
    calls = 0

    def sequence() -> dict[str, object]:
        nonlocal calls
        calls += 1
        if calls == 3:
            return snapshot("WAIT", 1)
        raise RuntimeError(f"transient {calls}")

    event, exit_code = watch(sequence, 0, 3, 0, sleep_fn=lambda _: None)
    assert calls == 6, calls
    assert exit_code == 2
    assert event["consecutive_errors"] == 3
    assert event["total_errors"] == 5

def test_draft_and_auto_merge_flips_wake() -> None:
    ready = snapshot("WAIT", 1)
    ready["draft"] = True
    event, exit_code = watch(lambda states=iter([snapshot("WAIT", 1), ready]): next(states), 0, 3, 0, sleep_fn=lambda _: None)
    assert exit_code == 0 and event["current"]["draft"] is True

    disabled = snapshot("WAIT", 1)
    disabled["auto_merge"] = True
    event, exit_code = watch(lambda states=iter([disabled, snapshot("WAIT", 1)]): next(states), 0, 3, 0, sleep_fn=lambda _: None)
    assert exit_code == 0 and event["current"]["auto_merge"] is False

def test_timeout_reports_clean_last_error() -> None:
    calls = 0

    def flaky() -> dict[str, object]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("blip")
        return snapshot("WAIT", 1)

    clock = iter([0.0, 1.0, 11.0])
    event, exit_code = watch(flaky, 1, 3, 10, sleep_fn=lambda _: None, monotonic_fn=lambda: next(clock))
    assert exit_code == 3
    assert event["event"] == "timeout"
    assert event["last_error"] == ""
    assert event["total_errors"] == 1

def test_unexpected_exceptions_are_counted() -> None:
    # notify contract: odd CLI output must become an error event, not a crash
    boom = iter([SystemExit("gh died"), AttributeError("json was null"), OSError("no exec")])
    event, exit_code = watch(lambda: (_ for _ in ()).throw(next(boom)), 0, 3, 0, sleep_fn=lambda _: None)
    assert exit_code == 2
    assert event["event"] == "error"
    assert event["error"] == "no exec"

def test_transient_gate_churn_stays_silent() -> None:
    # A busy target branch flaps the GitLab gate mergeable -> checking ->
    # ci_still_running -> mergeable on every sibling merge, all while the
    # conclusion stays WAIT. None of that is a decision; waking on it degrades
    # into one model turn per sibling merge (observed: nine wake-ups across six
    # merges in one session).
    def gated(state: str, conclusion: str = "WAIT") -> dict[str, object]:
        s = snapshot(conclusion, 1 if conclusion == "WAIT" else 0)
        s["merge_state"] = state
        return s

    states = iter([
        gated("ci_still_running"),
        gated("checking"),
        gated("approvals_syncing"),
        gated("mergeable"),           # first solid while CI still runs: wakes (approval evidence)
    ])
    event, exit_code = watch(lambda: next(states), 0, 3, 0, sleep_fn=lambda _: None)
    assert exit_code == 0
    assert event["current"]["merge_state"] == "mergeable"

    # Once a solid value is known, flapping back through transients and
    # returning to the SAME solid value must not wake; only the terminal
    # conclusion does.
    states = iter([
        gated("mergeable"),
        gated("checking"),
        gated("ci_still_running"),
        gated("mergeable"),
        gated("checking"),
        gated("mergeable", "DONE"),
    ])
    event, exit_code = watch(lambda: next(states), 0, 3, 0, sleep_fn=lambda _: None)
    assert exit_code == 0
    assert event["current"]["conclusion"] == "DONE"

    # A SOLID gate move through a transient window still wakes: an approval
    # landing (not_approved -> mergeable) is a decision even mid-churn.
    states = iter([
        gated("not_approved"),
        gated("checking"),
        gated("mergeable"),
    ])
    event, exit_code = watch(lambda: next(states), 0, 3, 0, sleep_fn=lambda _: None)
    assert exit_code == 0
    assert event["current"]["merge_state"] == "mergeable"


def run_reads(sequence: list[dict[str, object]]) -> tuple[dict[str, object], int, int]:
    """(event, exit code, number of reads taken). Running out of reads is an error event."""
    reads = 0
    states = iter(sequence)

    def next_state() -> dict[str, object]:
        nonlocal reads
        reads += 1
        return next(states)

    event, exit_code = watch(next_state, 0, 1, 0, sleep_fn=lambda _: None)
    return event, exit_code, reads


def with_(base: dict[str, object], **changes: object) -> dict[str, object]:
    updated = dict(base)
    updated.update(changes)
    return updated


def test_auto_merge_enable_is_silent_until_disabled() -> None:
    off = snapshot("WAIT", 1)
    on = with_(off, auto_merge=True)
    # enabling is silent, and the new value is remembered so the later
    # cancellation still wakes — including when the watcher started enabled
    for sequence in [[off, on, off], [off, on, on, on, off], [on, on, off]]:
        event, exit_code, reads = run_reads(sequence)
        assert event["event"] == "change" and exit_code == 0, (sequence, event)
        assert reads == len(sequence) and event["current"]["auto_merge"] is False, (reads, event)
    # a missing field is no observation: silent, and not a cancellation
    absent = dict(on)
    absent.pop("auto_merge")
    event, exit_code, reads = run_reads([on, absent, absent, with_(absent, conclusion="DONE")])
    assert event["event"] == "change" and reads == 4 and event["current"]["conclusion"] == "DONE", (reads, event)
    event, exit_code, reads = run_reads([on, absent, off])
    assert event["event"] == "change" and reads == 3, (reads, event)


def test_other_fingerprint_changes_and_transient_gates() -> None:
    base = with_(snapshot("WAIT", 1), provider="gitlab", review=None, merge_state="not_approved")
    # every other decision field still wakes on the same read auto-merge turns on
    for change in [
        {"head_sha": "def456"},
        {"review": "APPROVED"},
        {"draft": True},
        {"state": "closed"},
        {"merge_state": "mergeable"},
        {"conclusion": "ACTION"},
    ]:
        event, exit_code, reads = run_reads([base, with_(base, auto_merge=True, **change)])
        assert event["event"] == "change" and reads == 2, (change, event)
    # transient gate churn stays folded while auto-merge turns on
    solid = with_(base, merge_state="mergeable")
    event, exit_code, reads = run_reads([
        solid,
        with_(solid, merge_state="checking", auto_merge=True),
        with_(solid, merge_state="ci_still_running", auto_merge=True),
        with_(solid, auto_merge=True),
        with_(solid, merge_state="checking", auto_merge=True, conclusion="DONE"),
    ])
    assert event["event"] == "change" and reads == 5 and event["current"]["conclusion"] == "DONE", (reads, event)


def gl_pipeline(pipeline_id: object = None, status: str = "unknown", **changes: object) -> dict[str, object]:
    # the GitLab snapshot shape: ci carries the head pipeline id and status
    base = with_(snapshot("WAIT", 1), provider="gitlab", review=None, merge_state="mergeable", target="main")
    return with_(base, ci={"pipeline_id": pipeline_id, "status": status, "url": None}, **changes)


def test_pipeline_appearing_starting_or_replaced_wakes() -> None:
    absent = gl_pipeline()
    for before, after in [
        (absent, gl_pipeline(5, "running")),
        (absent, gl_pipeline(5, "created")),
        (gl_pipeline(5, "pending"), gl_pipeline(5, "running")),
        (gl_pipeline(5, "running"), gl_pipeline(6, "running")),
        (gl_pipeline(5, "pending"), gl_pipeline(6, "pending")),
    ]:
        event, exit_code, reads = run_reads([before, after])
        assert event["event"] == "change" and exit_code == 0 and reads == 2, (before["ci"], after["ci"], event)


def test_pipeline_churn_within_a_phase_stays_silent() -> None:
    done = with_(gl_pipeline(5, "success"), conclusion="DONE")
    for sequence in [
        # not started yet: created -> pending -> ... is not a decision
        [gl_pipeline(5, "created"), gl_pipeline(5, "waiting_for_resource"), gl_pipeline(5, "preparing"),
         gl_pipeline(5, "pending"), gl_pipeline(5, ""), done],
        # started: running, then green while an approval is still missing
        [gl_pipeline(5, "running", merge_state="not_approved"), gl_pipeline(5, "running", merge_state="not_approved"),
         gl_pipeline(5, "success", merge_state="not_approved"), with_(done, merge_state="not_approved")],
        # no pipeline, read after read
        [gl_pipeline(), gl_pipeline(), gl_pipeline(), with_(gl_pipeline(), conclusion="DONE")],
    ]:
        event, exit_code, reads = run_reads(sequence)
        assert event["event"] == "change" and reads == len(sequence), (reads, event)
        assert event["current"]["conclusion"] == "DONE", event
    # GitHub reports check counts, not a head pipeline: per-check progress is silent
    event, exit_code, reads = run_reads([snapshot("WAIT", 3), snapshot("WAIT", 0), snapshot("DONE", 0)])
    assert reads == 3 and event["current"]["conclusion"] == "DONE", (reads, event)


def test_target_change_wakes() -> None:
    for base in [with_(snapshot("WAIT", 1), target="main"), gl_pipeline(5, "running")]:
        event, exit_code, reads = run_reads([base, with_(base, target="release")])
        assert event["event"] == "change" and exit_code == 0 and reads == 2, (base["provider"], event)
        assert event["current"]["target"] == "release", event


def test_allow_no_pipeline_cli_routing() -> None:
    # the opt-out reaches the provider on EVERY poll, not only the first read
    import io
    import json
    from contextlib import redirect_stdout
    from unittest.mock import patch

    import ci_state_watch

    for flags, expected, sequence in [
        (["--allow-no-pipeline"], True, [snapshot("WAIT", 1), snapshot("DONE", 0)]),
        ([], False, [snapshot("DONE", 0)]),
    ]:
        calls: list[tuple[str, bool]] = []
        states = iter(sequence)

        def fake_gitlab(selector: str, allow_no_pipeline: bool = False) -> dict[str, object]:
            calls.append((selector, allow_no_pipeline))
            return next(states)

        def wrong_provider(selector: str, allow_no_pipeline: bool = False) -> dict[str, object]:
            raise AssertionError("github_snapshot called for a gitlab watch")

        output = io.StringIO()
        argv = ["ci_state_watch.py", "--provider", "gitlab", "--selector", "7",
                "--interval-seconds", "1", "--timeout-seconds", "60", *flags]
        with patch("sys.argv", argv), patch.object(ci_state_watch, "gitlab_snapshot", fake_gitlab), \
             patch.object(ci_state_watch, "github_snapshot", wrong_provider), redirect_stdout(output):
            assert ci_state_watch.main() == 0
        assert calls == [("7", expected)] * len(sequence), (flags, calls)
        event = json.loads(output.getvalue())
        assert event["event"] == "change" and event["current"]["conclusion"] == "DONE", event
        assert event["watch"]["allow_no_pipeline"] is expected, event


def test_await_head_ignores_stale_head_until_new_head_changes() -> None:
    old_sha = "1" * 40
    new_sha = "2" * 40
    # Stale head even with DONE/ACTION, solid merge_state, and auto_merge=True
    # must not wake or poison solid_merge_state / auto_merge_on before new_sha appears.
    stale_done = with_(snapshot("DONE", 0), head_sha=old_sha, merge_state="CLEAN", auto_merge=True)
    stale_action = with_(snapshot("ACTION", 0), head_sha=old_sha, merge_state="DIRTY", auto_merge=True)
    new_wait_1 = with_(snapshot("WAIT", 2), head_sha=new_sha, merge_state="checking", auto_merge=False)
    new_wait_2 = with_(snapshot("WAIT", 1), head_sha=new_sha, merge_state="ci_still_running", auto_merge=False)
    new_done = with_(snapshot("DONE", 0), head_sha=new_sha, merge_state="checking", auto_merge=False)

    reads = 0
    states = iter([stale_done, stale_action, new_wait_1, new_wait_2, new_done])

    def next_state() -> dict[str, object]:
        nonlocal reads
        reads += 1
        return next(states)

    clock = iter([0.0, 5.0, 10.0, 15.0, 20.0])
    sleeps: list[float] = []
    event, exit_code = watch(
        next_state,
        10.0,
        3,
        120.0,
        sleep_fn=sleeps.append,
        monotonic_fn=lambda: next(clock),
        await_head=new_sha,
        await_head_seconds=30.0,
    )
    assert exit_code == 0
    assert reads == 5
    assert event["event"] == "change"
    assert "initial" not in event
    assert event["current"]["head_sha"] == new_sha
    assert event["current"]["conclusion"] == "DONE"
    assert sleeps == [10.0, 10.0, 10.0, 10.0], sleeps

    # After new_sha is baselined in WAIT, a subsequent push away from new_sha wakes.
    pushed_again = with_(snapshot("WAIT", 1), head_sha="3" * 40)
    states2 = iter([stale_action, with_(snapshot("WAIT", 1), head_sha=new_sha), pushed_again])
    clock2 = iter([0.0, 2.0, 4.0])
    event2, exit_code2 = watch(
        lambda: next(states2),
        10.0,
        3,
        120.0,
        sleep_fn=lambda _: None,
        monotonic_fn=lambda: next(clock2),
        await_head=new_sha,
        await_head_seconds=30.0,
    )
    assert exit_code2 == 0 and "initial" not in event2
    assert event2["current"]["head_sha"] == "3" * 40


def test_await_head_emits_initial_when_new_head_already_terminal() -> None:
    old_sha = "a" * 40
    new_sha = "b" * 40
    for conclusion in ("DONE", "ACTION"):
        reads = 0
        states = iter([
            with_(snapshot("WAIT", 1), head_sha=old_sha),
            with_(snapshot(conclusion, 0), head_sha=new_sha.upper()),
        ])

        def next_state() -> dict[str, object]:
            nonlocal reads
            reads += 1
            return next(states)

        clock = iter([0.0, 5.0])
        event, exit_code = watch(
            next_state,
            10.0,
            3,
            120.0,
            sleep_fn=lambda _: None,
            monotonic_fn=lambda: next(clock),
            await_head=new_sha,
            await_head_seconds=30.0,
        )
        assert exit_code == 0 and reads == 2
        assert event["event"] == "change"
        assert event["initial"] is True
        assert "reason" not in event
        assert event["current"]["conclusion"] == conclusion
        assert event["current"]["head_sha"] == new_sha.upper()


def test_await_head_expires_with_head_not_observed() -> None:
    old_sha = "a" * 40
    new_sha = "b" * 40
    stale = with_(snapshot("DONE", 0), head_sha=old_sha)
    for timeout_seconds in (120.0, 0.0):
        sleeps: list[float] = []
        clock = iter([0.0, 25.0, 30.0])
        event, exit_code = watch(
            lambda: stale,
            20.0,
            3,
            timeout_seconds,
            sleep_fn=sleeps.append,
            monotonic_fn=lambda: next(clock),
            await_head=new_sha,
            await_head_seconds=30.0,
        )
        assert exit_code == 0
        assert sleeps == [5.0], (timeout_seconds, sleeps)
        assert event["event"] == "change"
        assert event["initial"] is True
        assert event["reason"] == "head_not_observed"
        assert event["await_head"] == new_sha
        assert event["current"]["head_sha"] == old_sha


def test_await_head_timeout_before_grace_returns_timeout() -> None:
    old_sha = "a" * 40
    new_sha = "b" * 40
    stale = with_(snapshot("WAIT", 1), head_sha=old_sha)
    for timeout_seconds, await_seconds in [(10.0, 30.0), (30.0, 30.0)]:
        sleeps: list[float] = []
        clock = iter([0.0, timeout_seconds - 2.0, timeout_seconds])
        event, exit_code = watch(
            lambda: stale,
            20.0,
            3,
            timeout_seconds,
            sleep_fn=sleeps.append,
            monotonic_fn=lambda: next(clock),
            await_head=new_sha,
            await_head_seconds=await_seconds,
        )
        assert exit_code == 3
        assert sleeps == [2.0], (timeout_seconds, sleeps)
        assert event["event"] == "timeout"
        assert "current" not in event
        assert event["last_snapshot"]["head_sha"] == old_sha


def test_await_head_mutual_exclusion_and_missing_head() -> None:
    try:
        watch(lambda: snapshot("WAIT", 1), 0, 3, 0, expected_head="a" * 40, await_head="b" * 40)
        raise AssertionError("expected ValueError when both expected_head and await_head are set")
    except ValueError as exc:
        assert "mutually exclusive" in str(exc)

    missing = snapshot("WAIT", 1)
    missing.pop("head_sha")
    event, exit_code = watch(lambda: missing, 0, 3, 0, sleep_fn=lambda _: None, await_head="b" * 40)
    assert exit_code == 2 and event["consecutive_errors"] == 3
    assert event["last_snapshot"] is None


def test_cli_await_head_flags_and_mutual_exclusion() -> None:
    import io
    import json
    from contextlib import redirect_stderr, redirect_stdout
    from unittest.mock import patch

    import ci_state_watch

    # Passing both --expected-head and --await-head is rejected by argparse
    for bad_argv in [
        ["ci_state_watch.py", "--selector", "7", "--expected-head", "a" * 40, "--await-head", "b" * 40],
        ["ci_state_watch.py", "--selector", "7", "--await-head", "short"],
        ["ci_state_watch.py", "--selector", "7", "--await-head", "b" * 40, "--await-head-seconds", "0"],
        ["ci_state_watch.py", "--selector", "7", "--await-head", "b" * 40, "--await-head-seconds", "-5"],
        ["ci_state_watch.py", "--selector", "7", "--await-head", "b" * 40, "--await-head-seconds", "86401"],
        ["ci_state_watch.py", "--selector", "7", "--await-head", "b" * 40, "--await-head-seconds", "nan"],
        ["ci_state_watch.py", "--selector", "7", "--await-head", "b" * 40, "--await-head-seconds", "inf"],
    ]:
        err = io.StringIO()
        try:
            with patch("sys.argv", bad_argv), redirect_stderr(err):
                ci_state_watch.main()
            raise AssertionError(f"expected SystemExit for {bad_argv}")
        except SystemExit as exc:
            assert exc.code != 0, (bad_argv, exc.code)

    # Valid --await-head + --await-head-seconds reaches watch() and sets watch.await_head
    new_sha = "c" * 40
    ready = with_(snapshot("DONE", 0), head_sha=new_sha)
    seen_watch_kwargs: dict[str, object] = {}
    real_watch = ci_state_watch.watch

    def spy_watch(*args: object, **kwargs: object) -> tuple[dict[str, object], int]:
        seen_watch_kwargs.update(kwargs)
        return real_watch(*args, **kwargs)  # type: ignore[arg-type]

    output = io.StringIO()
    argv = [
        "ci_state_watch.py",
        "--provider", "github",
        "--selector", "87",
        "--await-head", new_sha.upper(),
        "--await-head-seconds", "45.5",
        "--timeout-seconds", "60",
    ]
    with patch("sys.argv", argv), patch.object(ci_state_watch, "take_snapshot", return_value=ready), \
         patch.object(ci_state_watch, "watch", spy_watch), redirect_stdout(output):
        assert ci_state_watch.main() == 0
    assert seen_watch_kwargs["await_head"] == new_sha
    assert seen_watch_kwargs["await_head_seconds"] == 45.5
    event = json.loads(output.getvalue())
    assert event["event"] == "change" and event["initial"] is True
    assert event["watch"]["await_head"] == new_sha
    assert event["watch"]["expected_head"] is None

    # Without --await-head, watch metadata omits await_head
    output2 = io.StringIO()
    argv2 = ["ci_state_watch.py", "--provider", "github", "--selector", "87", "--expected-head", "a" * 40]
    with patch("sys.argv", argv2), patch.object(ci_state_watch, "take_snapshot", return_value=ready), \
         redirect_stdout(output2):
        assert ci_state_watch.main() == 0
    event2 = json.loads(output2.getvalue())
    assert "await_head" not in event2["watch"]


def test_take_snapshot_auto_provider_passes_selector_with_fallback() -> None:
    from unittest.mock import patch

    import ci_state_watch

    seen_selectors: list[str] = []

    def detect_with_selector(selector: str) -> str:
        seen_selectors.append(selector)
        return "github"

    def detect_no_args() -> str:
        seen_selectors.append("<no-arg>")
        return "gitlab"

    with patch.object(ci_state_watch, "detect_provider", detect_with_selector), \
         patch.object(ci_state_watch, "github_snapshot", return_value={"provider": "github"}):
        assert ci_state_watch.take_snapshot("auto", "https://github.com/o/r/pull/1")["provider"] == "github"
    assert seen_selectors == ["https://github.com/o/r/pull/1"]

    with patch.object(ci_state_watch, "detect_provider", detect_no_args), \
         patch.object(ci_state_watch, "gitlab_snapshot", return_value={"provider": "gitlab"}):
        assert ci_state_watch.take_snapshot("auto", "7")["provider"] == "gitlab"
    assert seen_selectors == ["https://github.com/o/r/pull/1", "<no-arg>"]


def test_ci_must_pass_is_transient_and_sha_case_is_normalized() -> None:
    def gated(state: str, conclusion: str = "WAIT", head: str = "a" * 40) -> dict[str, object]:
        return with_(snapshot(conclusion, 1 if conclusion == "WAIT" else 0), merge_state=state, head_sha=head)

    # ci_must_pass churn and uppercase/lowercase SHA casing stay silent
    states = iter([
        gated("mergeable", head="a" * 40),
        gated("ci_must_pass", head="A" * 40),
        gated("ci_still_running", head="a" * 40),
        gated("mergeable", "DONE", head="A" * 40),
    ])
    event, exit_code = watch(
        lambda: next(states),
        0,
        3,
        0,
        sleep_fn=lambda _: None,
        expected_head="a" * 40,
    )
    assert exit_code == 0 and "initial" not in event
    assert event["current"]["conclusion"] == "DONE"

    # Uppercase head on first read matches lowercase expected_head without false head_changed
    states2 = iter([gated("mergeable", head="A" * 40), gated("mergeable", "DONE", head="a" * 40)])
    event2, exit_code2 = watch(
        lambda: next(states2),
        0,
        3,
        0,
        sleep_fn=lambda _: None,
        expected_head="a" * 40,
    )
    assert exit_code2 == 0 and "initial" not in event2
    assert event2["current"]["conclusion"] == "DONE"


def test_await_head_grace_obeyed_across_transient_errors() -> None:
    old_sha = "1" * 40
    new_sha = "2" * 40
    calls = 0

    def stale_then_errors() -> dict[str, object]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return with_(snapshot("WAIT", 1), head_sha=old_sha)
        raise RuntimeError("transient API blip")

    sleeps: list[float] = []
    clock = iter([0.0, 20.0, 30.0])
    event, exit_code = watch(
        stale_then_errors,
        25.0,
        5,
        120.0,
        sleep_fn=sleeps.append,
        monotonic_fn=lambda: next(clock),
        await_head=new_sha,
        await_head_seconds=30.0,
    )
    assert exit_code == 0, event
    assert sleeps == [10.0], sleeps
    assert event["event"] == "change" and event["reason"] == "head_not_observed", event
    assert event["current"]["head_sha"] == old_sha

    # Grace expiry with zero successful snapshots emits error (exit 2)
    sleeps2: list[float] = []
    clock2 = iter([0.0, 20.0, 30.0])
    event2, exit_code2 = watch(
        lambda: (_ for _ in ()).throw(RuntimeError("api down")),
        25.0,
        5,
        120.0,
        sleep_fn=sleeps2.append,
        monotonic_fn=lambda: next(clock2),
        await_head=new_sha,
        await_head_seconds=30.0,
    )
    assert exit_code2 == 2 and sleeps2 == [10.0], (exit_code2, sleeps2, event2)
    assert event2["event"] == "error" and event2["last_snapshot"] is None, event2


def test_cli_rejects_empty_or_dash_selector() -> None:
    import io
    from contextlib import redirect_stderr
    from unittest.mock import patch

    import ci_state_watch

    for bad in ("", "   ", "--web", "-R", " --flag"):
        err = io.StringIO()
        try:
            with patch("sys.argv", ["ci_state_watch.py", f"--selector={bad}"]), redirect_stderr(err):
                ci_state_watch.main()
            raise AssertionError(f"expected SystemExit for selector {bad!r}")
        except SystemExit as exc:
            assert exc.code != 0, (bad, exc.code)


def test_gitlab_merged_results_and_merge_train_lifecycle_scenarios() -> None:
    import json

    import ci_status_snapshot as css

    mr_sha = "b1c07d7a4cab3a6888dc25ce02d11d86a14205d9"
    pushed_sha = "9999999999999999999999999999999999999999"
    target_sha = "0cb9d0313f220d448b8092c1933a700d782e749c"
    merge_sha = "c30c4f6ab9dc5e539c81d9db33f6be57be52ee2c"
    train_sha = "5f08960e8e2d204973ab6b861a4bf54e23058a67"

    commits = {
        merge_sha: {"id": merge_sha, "parent_ids": [target_sha, mr_sha]},
        train_sha: {"id": train_sha, "parent_ids": [target_sha, mr_sha]},
    }

    def mr_820(
        *,
        state: str = "opened",
        sha: str = mr_sha,
        gate: str = "ci_still_running",
        auto_merge: bool = False,
        pipeline_id: int = 6661,
        pipeline_sha: str = merge_sha,
        pipeline_ref: str = "refs/merge-requests/820/merge",
        pipeline_status: str = "running",
    ) -> dict[str, object]:
        return {
            "iid": 820,
            "project_id": 1,
            "state": state,
            "sha": sha,
            "target_branch": "main",
            "draft": False,
            "detailed_merge_status": gate,
            "merge_when_pipeline_succeeds": auto_merge,
            "web_url": "https://gitlab.example.test/org/repo/-/merge_requests/820",
            "head_pipeline": {
                "id": pipeline_id,
                "project_id": 1,
                "sha": pipeline_sha,
                "ref": pipeline_ref,
                "status": pipeline_status,
                "web_url": f"https://gitlab.example.test/org/repo/-/pipelines/{pipeline_id}",
            },
        }

    def run_gitlab_watch(mr_payloads: list[dict[str, object]]) -> tuple[dict[str, object], int, int]:
        polls = 0
        payload_iter = iter(mr_payloads)
        original_run = css.run

        def fake_run(cmd: list[str], timeout: int = 25) -> tuple[int, str, str]:
            nonlocal polls
            path = cmd[-1]
            if "/repository/commits/" in path:
                sha = path.rsplit("/", 1)[-1]
                return 0, json.dumps(commits[sha]), ""
            polls += 1
            return 0, json.dumps(next(payload_iter)), ""

        css.run = fake_run
        try:
            event, exit_code = watch(
                lambda: css.gitlab_snapshot("820"),
                0,
                1,
                0,
                sleep_fn=lambda _: None,
            )
        finally:
            css.run = original_run
        return event, exit_code, polls

    # Scenario A: /merge running -> /merge failed wakes immediately with ACTION
    event, code, polls = run_gitlab_watch([
        mr_820(gate="ci_still_running", pipeline_status="running"),
        mr_820(gate="ci_must_pass", pipeline_status="failed"),
    ])
    assert code == 0 and polls == 2 and event["event"] == "change", (code, polls, event)
    assert event["current"]["conclusion"] == "ACTION" and event["current"]["ci"]["pipeline_id"] == 6661, event

    # Scenario B: /merge running -> /merge success + mergeable wakes immediately with DONE
    event, code, polls = run_gitlab_watch([
        mr_820(gate="ci_still_running", pipeline_status="running"),
        mr_820(gate="mergeable", pipeline_status="success"),
    ])
    assert code == 0 and polls == 2 and event["event"] == "change", (code, polls, event)
    assert event["current"]["conclusion"] == "DONE" and event["current"]["ci"]["pipeline_id"] == 6661, event

    # Scenario C: /merge running -> /train replacement wakes via pipeline_phase id change
    event, code, polls = run_gitlab_watch([
        mr_820(gate="ci_still_running", pipeline_id=6661, pipeline_sha=merge_sha, pipeline_ref="refs/merge-requests/820/merge", pipeline_status="running"),
        mr_820(gate="ci_still_running", auto_merge=True, pipeline_id=6669, pipeline_sha=train_sha, pipeline_ref="refs/merge-requests/820/train", pipeline_status="created"),
    ])
    assert code == 0 and polls == 2 and event["event"] == "change", (code, polls, event)
    assert event["current"]["conclusion"] == "WAIT" and event["current"]["ci"]["pipeline_id"] == 6669, event

    # Scenario D1: /train running -> /train failed wakes immediately with ACTION
    event, code, polls = run_gitlab_watch([
        mr_820(gate="ci_still_running", auto_merge=True, pipeline_id=6669, pipeline_sha=train_sha, pipeline_ref="refs/merge-requests/820/train", pipeline_status="running"),
        mr_820(gate="ci_must_pass", auto_merge=True, pipeline_id=6669, pipeline_sha=train_sha, pipeline_ref="refs/merge-requests/820/train", pipeline_status="failed"),
    ])
    assert code == 0 and polls == 2 and event["event"] == "change", (code, polls, event)
    assert event["current"]["conclusion"] == "ACTION" and event["current"]["ci"]["pipeline_id"] == 6669, event

    # Scenario D2: /train running -> merged wakes with DONE and real ci.pipeline_id
    event, code, polls = run_gitlab_watch([
        mr_820(gate="ci_still_running", auto_merge=True, pipeline_id=6669, pipeline_sha=train_sha, pipeline_ref="refs/merge-requests/820/train", pipeline_status="running"),
        mr_820(state="merged", gate="not_open", auto_merge=True, pipeline_id=6669, pipeline_sha=train_sha, pipeline_ref="refs/merge-requests/820/train", pipeline_status="success"),
    ])
    assert code == 0 and polls == 2 and event["event"] == "change", (code, polls, event)
    assert event["current"]["conclusion"] == "DONE" and event["current"]["state"] == "merged", event
    assert event["current"]["ci"]["pipeline_id"] == 6669 and event["current"]["ci"]["status"] == "success", event

    # Scenario E: new push leaves stale /merge pipeline -> fails closed as head_mismatch (WAIT), wakes on head_sha move
    event, code, polls = run_gitlab_watch([
        mr_820(gate="ci_still_running", pipeline_id=6661, pipeline_sha=merge_sha, pipeline_ref="refs/merge-requests/820/merge", pipeline_status="running"),
        mr_820(sha=pushed_sha, gate="ci_must_pass", pipeline_id=6661, pipeline_sha=merge_sha, pipeline_ref="refs/merge-requests/820/merge", pipeline_status="failed"),
    ])
    assert code == 0 and polls == 2 and event["event"] == "change", (code, polls, event)
    assert event["current"]["conclusion"] == "WAIT" and event["current"]["head_sha"] == pushed_sha, event
    assert event["current"]["ci"] == {"pipeline_id": None, "status": "head_mismatch", "url": None}, event


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
    print("ci_state_watch.py checks passed")
