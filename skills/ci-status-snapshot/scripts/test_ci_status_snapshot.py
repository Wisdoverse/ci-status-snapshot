#!/usr/bin/env python3
"""State-table regression tests for the two classifiers in ci_status_snapshot.py.

Canned `gh`/`glab` JSON is pushed through the REAL classifiers by monkeypatching
ci_status_snapshot.run, so the provider state tables (and their precedence) are
what is under test, not the subprocess plumbing.
"""

from __future__ import annotations

import json
from typing import Any

import ci_status_snapshot as css


def stub(payload: dict[str, Any]) -> None:
    css.run = lambda cmd, timeout=25: (0, json.dumps(payload), "")


def check(status: str = "COMPLETED", conclusion: str = "SUCCESS", name: str = "ci") -> dict[str, Any]:
    return {"name": name, "status": status, "conclusion": conclusion}


def gh(
    checks: Any = (),
    merge_state: str = "CLEAN",
    state: str = "OPEN",
    review: str = "",
    draft: bool = False,
    allow_no_pipeline: bool = False,
) -> dict[str, Any]:
    stub(
        {
            "number": 1,
            "state": state,
            "isDraft": draft,
            "reviewDecision": review,
            "mergeStateStatus": merge_state,
            "statusCheckRollup": list(checks),
        }
    )
    return css.github_snapshot("1", allow_no_pipeline=allow_no_pipeline)


_UNSET: Any = object()


def gl(
    pipeline: Any = "success",
    gate: str = "mergeable",
    state: str = "opened",
    merge_status: str = "",
    draft: bool = False,
    allow_no_pipeline: bool = False,
    head_pipeline: Any = _UNSET,
    sha: str | None = None,
    pipeline_sha: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "iid": 3,
        "state": state,
        "draft": draft,
        "detailed_merge_status": gate,
        "merge_status": merge_status,
    }
    if sha is not None:
        payload["sha"] = sha
    if head_pipeline is not _UNSET:
        payload["head_pipeline"] = head_pipeline
    elif pipeline is not None:
        hp: dict[str, Any] = {"id": 9, "status": pipeline}
        if pipeline_sha is not None:
            hp["sha"] = pipeline_sha
        payload["head_pipeline"] = hp
    stub(payload)
    return css.gitlab_snapshot("3", allow_no_pipeline=allow_no_pipeline)


def capture_gitlab(selector: str | None, response: tuple[int, str, str] = (0, "", "")) -> tuple[list[tuple[list[str], int]], dict[str, Any] | None, str | None]:
    calls: list[tuple[list[str], int]] = []
    original_run = css.run

    def fake_run(cmd: list[str], timeout: int = 25) -> tuple[int, str, str]:
        calls.append((cmd, timeout))
        return response

    css.run = fake_run
    try:
        try:
            snapshot = css.gitlab_snapshot(selector)
            return calls, snapshot, None
        except SystemExit as exc:
            return calls, None, str(exc)
    finally:
        css.run = original_run


def test_gitlab_numeric_iid_uses_single_api_call() -> None:
    payload = json.dumps(
        {
            "iid": 396,
            "state": "opened",
            "draft": False,
            "detailed_merge_status": "mergeable",
            "head_pipeline": {"id": 9, "status": "success"},
        }
    )
    calls, snapshot, error = capture_gitlab("396", (0, payload, ""))
    assert error is None and snapshot is not None, error
    assert calls == [(["glab", "api", "projects/:fullpath/merge_requests/396"], 25)], calls
    assert snapshot["conclusion"] == "DONE", snapshot


def test_gitlab_non_numeric_selectors_keep_mr_view() -> None:
    payload = json.dumps({"iid": 396, "state": "opened", "detailed_merge_status": "mergeable"})
    for selector in [None, "", "feature/foo", "٣٩٦"]:
        calls, _, error = capture_gitlab(selector, (0, payload, ""))
        assert error is None, (selector, error)
        expected = ["glab", "mr", "view"]
        if selector:
            expected.append(selector)
        expected.extend(["--output", "json"])
        assert calls == [(expected, 25)], (selector, calls)


def test_gitlab_url_selector_uses_glab_api_with_hostname() -> None:
    payload = json.dumps(
        {
            "iid": 396,
            "state": "opened",
            "draft": False,
            "auto_merge": True,
            "detailed_merge_status": "mergeable",
            "head_pipeline": {"id": 9, "status": "success"},
        }
    )
    for url, expected_cmd in [
        (
            "https://gitlab.example.test/group/project/-/merge_requests/396",
            ["glab", "api", "--hostname", "gitlab.example.test", "projects/group%2Fproject/merge_requests/396"],
        ),
        (
            "https://gitlab.example.test/group%2Fsub/project/-/merge_requests/396/diffs?view=inline#note_1",
            ["glab", "api", "--hostname", "gitlab.example.test", "projects/group%2Fsub%2Fproject/merge_requests/396"],
        ),
    ]:
        calls, snapshot, error = capture_gitlab(url, (0, payload, ""))
        assert error is None and snapshot is not None, (url, error)
        assert calls == [(expected_cmd, 25)], (url, calls)
        assert snapshot["conclusion"] == "DONE" and snapshot["auto_merge"] is True, snapshot

    # Malformed URLs fail closed before invoking glab
    for bad_url in [
        "ftp://gitlab.example.test/group/project/-/merge_requests/396",
        "https://-bad.example/group/project/-/merge_requests/396",
        "https://gitlab.example.test/single/-/merge_requests/396",
        "https://gitlab.example.test/group/../other/-/merge_requests/396",
        "https://gitlab.example.test/group/%2e%2e/other/-/merge_requests/396",
        "https://gitlab.example.test/group/project/-/merge_requests/٣٩٦",
        "https://gitlab.example.test/group/project/-/merge_requests/abc",
        "https://gitlab.example.test/group/project/issues/396",
    ]:
        calls, snapshot, error = capture_gitlab(bad_url, (0, payload, ""))
        assert snapshot is None and error is not None and calls == [], (bad_url, calls, error)


def test_gitlab_snapshot_errors_name_the_single_api_call() -> None:
    for response, expected in [
        ((7, "", "permission denied"), "permission denied"),
        ((124, "", "glab timed out"), "glab timed out"),
        ((0, "not-json", ""), "Could not parse JSON from glab api projects/:fullpath/merge_requests/396"),
    ]:
        calls, snapshot, error = capture_gitlab("396", response)
        assert snapshot is None and error is not None and expected in error, (response, snapshot, error)
        assert calls == [(["glab", "api", "projects/:fullpath/merge_requests/396"], 25)], calls


# --- GitHub -----------------------------------------------------------------


def test_github_merge_state_table() -> None:
    # MergeStateStatus (GraphQL): only CLEAN/HAS_HOOKS are positive evidence
    table = {
        "CLEAN": "DONE",
        "HAS_HOOKS": "DONE",
        "DIRTY": "ACTION",
        "BEHIND": "ACTION",
        "BLOCKED": "WAIT",
        "UNSTABLE": "WAIT",
        "UNKNOWN": "WAIT",
        "DRAFT": "WAIT",
    }
    for merge_state, expected in table.items():
        snap = gh(checks=[check()], merge_state=merge_state)
        assert snap["conclusion"] == expected, (merge_state, snap)


def test_github_unknown_merge_state_has_its_own_reason() -> None:
    snap = gh(checks=[check()], merge_state="UNKNOWN")
    assert snap["reason"] == "merge state still computing", snap


def test_github_unrecognized_merge_state_waits() -> None:
    # a value GitHub adds after this table was written must never reach DONE
    snap = gh(checks=[check()], merge_state="SOMETHING_NEW")
    assert snap["conclusion"] == "WAIT" and "something_new" in snap["reason"], snap


def test_github_failed_conclusions_are_action() -> None:
    # CheckConclusionState failures plus StatusContext (StatusState) failures
    for conclusion in ["FAILURE", "TIMED_OUT", "ACTION_REQUIRED", "CANCELLED", "STALE", "STARTUP_FAILURE"]:
        snap = gh(checks=[check(conclusion=conclusion)], merge_state="BLOCKED")
        assert snap["conclusion"] == "ACTION", (conclusion, snap)
    for state in ["FAILURE", "ERROR"]:
        stub(
            {
                "number": 1,
                "state": "OPEN",
                "isDraft": False,
                "reviewDecision": "",
                "mergeStateStatus": "CLEAN",
                "statusCheckRollup": [{"context": "legacy-status", "state": state}],
            }
        )
        assert css.github_snapshot("1")["conclusion"] == "ACTION", state


def test_github_pending_checks_wait() -> None:
    for status in ["QUEUED", "IN_PROGRESS", "PENDING", "REQUESTED", "WAITING"]:
        snap = gh(checks=[check(status=status, conclusion="")], merge_state="CLEAN")
        assert snap["conclusion"] == "WAIT", (status, snap)
        assert snap["ci"]["pending"] == 1, snap


def test_github_completed_without_conclusion_counts_pending() -> None:
    # COMPLETED + null conclusion is the conclusion write-back window, not green
    snap = gh(checks=[check(status="COMPLETED", conclusion=None)], merge_state="CLEAN")
    assert snap["conclusion"] == "WAIT", snap
    assert snap["ci"]["pending"] == 1 and snap["ci"]["success"] == 0, snap
    assert "without a conclusion" in snap["reason"], snap


def test_github_skipped_and_neutral_are_green() -> None:
    snap = gh(checks=[check(conclusion="SKIPPED"), check(conclusion="NEUTRAL"), check()], merge_state="HAS_HOOKS")
    assert snap["conclusion"] == "DONE" and snap["ci"]["success"] == 3, snap


def test_github_no_checks_wait_and_optout() -> None:
    # CLEAN can arrive before Actions registers a single check run: zero checks
    # waits by default, and only the explicit no-CI opt-out may call it DONE
    for merge_state in ["CLEAN", "HAS_HOOKS"]:
        waiting = gh(checks=[], merge_state=merge_state)
        assert waiting["conclusion"] == "WAIT", (merge_state, waiting)
        assert waiting["reason"] == "no checks reported yet", waiting
        assert waiting["blockers"] == ["no checks reported"], waiting
        opted_out = gh(checks=[], merge_state=merge_state, allow_no_pipeline=True)
        assert opted_out["conclusion"] == "DONE" and opted_out["blockers"] == [], (merge_state, opted_out)
    # registered checks, other merge states and terminal PRs ignore the flag
    for flag in (False, True):
        assert gh(checks=[check()], allow_no_pipeline=flag)["conclusion"] == "DONE", flag
        assert gh(checks=[check(status="IN_PROGRESS", conclusion="")], allow_no_pipeline=flag)["conclusion"] == "WAIT", flag
        assert gh(checks=[check(conclusion="FAILURE")], allow_no_pipeline=flag)["conclusion"] == "ACTION", flag
        assert gh(checks=[], merge_state="", allow_no_pipeline=flag)["conclusion"] == "WAIT", flag
        blocked = gh(checks=[], merge_state="BLOCKED", allow_no_pipeline=flag)
        assert blocked["conclusion"] == "WAIT" and blocked["reason"] == "merge state: blocked", (flag, blocked)
        assert gh(checks=[], merge_state="DIRTY", allow_no_pipeline=flag)["conclusion"] == "ACTION", flag
        assert gh(checks=[], review="REVIEW_REQUIRED", allow_no_pipeline=flag)["reason"] == "review required", flag
        assert gh(checks=[], draft=True, allow_no_pipeline=flag)["reason"] == "draft", flag
        for state in ["MERGED", "CLOSED"]:
            assert gh(checks=[], state=state, allow_no_pipeline=flag)["conclusion"] == "DONE", (flag, state)


def test_github_green_checks_need_a_positive_merge_state() -> None:
    # green checks with no/absent merge state are not positive merge evidence
    assert gh(checks=[check()], merge_state="")["conclusion"] == "WAIT"


def test_github_review_and_draft_gates() -> None:
    assert gh(checks=[check()], review="CHANGES_REQUESTED")["conclusion"] == "ACTION"
    assert gh(checks=[check()], review="REVIEW_REQUIRED")["conclusion"] == "WAIT"
    assert gh(checks=[check()], draft=True)["conclusion"] == "WAIT"
    assert gh(checks=[check()], review="APPROVED")["conclusion"] == "DONE"


def test_github_terminal_states_are_done() -> None:
    for state in ["MERGED", "CLOSED"]:
        snap = gh(checks=[check(conclusion="FAILURE")], merge_state="DIRTY", state=state)
        assert snap["conclusion"] == "DONE", (state, snap)


def test_github_failure_outranks_pending() -> None:
    snap = gh(checks=[check(conclusion="FAILURE"), check(status="IN_PROGRESS", conclusion="")], merge_state="BLOCKED")
    assert snap["conclusion"] == "ACTION" and snap["reason"].startswith("1 failed"), snap


# --- GitLab -----------------------------------------------------------------


def test_gitlab_mergeable_is_done_once_ci_is_not_running() -> None:
    for pipeline in ["success", "skipped"]:
        snap = gl(pipeline=pipeline, gate="mergeable")
        assert snap["conclusion"] == "DONE", (pipeline, snap)


def test_gitlab_absent_pipeline_mergeable_waits() -> None:
    # GitLab can report mergeable before it has created the pipeline: null,
    # omitted and id-less head pipelines are all "no CI yet", never DONE
    for head_pipeline in [None, {}, {"status": "success"}, {"web_url": "https://gitlab.example.test/p/1"}]:
        snap = gl(gate="mergeable", head_pipeline=head_pipeline)
        assert snap["conclusion"] == "WAIT", (head_pipeline, snap)
        assert snap["reason"] == "no pipeline observed", (head_pipeline, snap)
        assert snap["blockers"] == ["no pipeline observed"], (head_pipeline, snap)
    omitted = gl(pipeline=None, gate="mergeable")
    assert omitted["conclusion"] == "WAIT" and omitted["reason"] == "no pipeline observed", omitted
    assert css.classify_gitlab("opened", "", "mergeable", "", False, pipeline_observed=False) == (
        "WAIT",
        "no_pipeline_observed",
        "no pipeline observed",
    )
    # negative control: an identified green pipeline is still DONE
    green = gl(pipeline="success", gate="mergeable")
    assert green["conclusion"] == "DONE" and green["blockers"] == [], green


def test_gitlab_no_pipeline_precedence_and_optout() -> None:
    # the opt-out changes exactly one outcome: an open, mergeable MR with no
    # pipeline becomes DONE
    opted_out = gl(pipeline=None, gate="mergeable", allow_no_pipeline=True)
    assert opted_out["conclusion"] == "DONE" and opted_out["blockers"] == [], opted_out
    # every blocker ranked above a missing pipeline keeps its result either way
    cases = [
        ({"state": "merged", "gate": "not_open"}, "DONE", "MR is merged"),
        ({"state": "closed", "gate": "not_open"}, "DONE", "MR is closed"),
        ({"gate": "conflict"}, "ACTION", "merge state: conflict"),
        ({"gate": "", "merge_status": "cannot_be_merged"}, "ACTION", "merge state: cannot_be_merged"),
        ({"gate": "mergeable", "draft": True}, "WAIT", "draft"),
        ({"gate": "not_approved"}, "WAIT", "merge gate: not_approved"),
    ]
    for flag in (False, True):
        for kwargs, conclusion, reason in cases:
            snap = gl(pipeline=None, allow_no_pipeline=flag, **kwargs)
            assert (snap["conclusion"], snap["reason"]) == (conclusion, reason), (flag, kwargs, snap)
        # an observed pipeline is never affected by the flag
        failed = gl(pipeline="failed", gate="mergeable", allow_no_pipeline=flag)
        assert failed["conclusion"] == "ACTION" and failed["reason"] == "pipeline failed", (flag, failed)
        running = gl(pipeline="running", gate="mergeable", allow_no_pipeline=flag)
        assert running["conclusion"] == "WAIT" and "running" in running["reason"], (flag, running)
    # a settling gate with no pipeline waits either way; only the reason differs
    assert gl(pipeline=None, gate="checking")["reason"] == "no pipeline observed"
    assert gl(pipeline=None, gate="checking", allow_no_pipeline=True)["reason"] == "merge gate: checking"


def test_gitlab_observed_pipeline_without_status_waits() -> None:
    # an identified pipeline whose status is empty or unreadable is CI that
    # exists and cannot be judged: it waits even under the no-pipeline opt-out
    for status in ["", "unknown", "brand_new_status"]:
        for flag in (False, True):
            snap = gl(pipeline=status, gate="mergeable", allow_no_pipeline=flag)
            assert snap["conclusion"] == "WAIT", (status, flag, snap)
            assert snap["reason"].startswith("unrecognized pipeline status"), (status, flag, snap)
    # the genuinely absent pipeline follows the opt-out
    assert gl(pipeline=None, gate="mergeable")["reason"] == "no pipeline observed"
    assert gl(pipeline=None, gate="mergeable", allow_no_pipeline=True)["conclusion"] == "DONE"


def test_gitlab_unrecognized_pipeline_status_waits() -> None:
    # fail closed: a status outside every table is not evidence CI passed, and
    # no gate — mergeable or still settling — may outrank it
    for gate in ["mergeable", "checking", "ci_still_running", ""]:
        snap = gl(pipeline="weird_new_state", gate=gate)
        assert snap["conclusion"] == "WAIT" and "weird_new_state" in snap["reason"], (gate, snap)
    named = gl(pipeline="totally_new_state", gate="mergeable")
    assert "totally_new_state" in named["reason"], named


def test_gitlab_human_gate_survives_an_unknown_pipeline_status() -> None:
    # unknown blocks optimistic outcomes only: a known approval/discussion gate
    # is pipeline-independent and must still be reported as the blocker
    for gate in ["not_approved", "discussions_not_resolved", "merge_request_blocked", "blocked_status"]:
        snap = gl(pipeline="weird_new_state", gate=gate)
        assert snap["conclusion"] == "WAIT" and snap["reason"] == f"merge gate: {gate}", (gate, snap)


def test_gitlab_mergeable_with_running_pipeline_waits() -> None:
    # CI is not a required merge check here: the gate is open, CI is not done
    for pipeline in ["running", "pending", "created"]:
        snap = gl(pipeline=pipeline, gate="mergeable")
        assert snap["conclusion"] == "WAIT", (pipeline, snap)
        assert "mergeable" in snap["reason"] and pipeline in snap["reason"], snap


def test_gitlab_green_pipeline_alone_is_never_done() -> None:
    assert gl(pipeline="success", gate="")["conclusion"] == "WAIT"
    # legacy server: can_be_merged only proves basic mergeability
    assert gl(pipeline="success", gate="", merge_status="can_be_merged")["conclusion"] == "WAIT"


def test_gitlab_skipped_pipeline_rule() -> None:
    # skipped is actionable only where the merge gate actually needs a pipeline
    assert gl(pipeline="skipped", gate="")["conclusion"] == "ACTION"
    assert gl(pipeline="skipped", gate="not_approved")["conclusion"] == "WAIT"

    required = gl(pipeline="skipped", gate="ci_must_pass")
    assert required["conclusion"] == "ACTION" and "pipeline skipped" in required["blockers"], required
    # blockers must agree with the conclusion: a non-blocking skip is no blocker
    done = gl(pipeline="skipped", gate="mergeable")
    assert done["conclusion"] == "DONE" and done["blockers"] == [], done


def test_gitlab_actionable_pipelines() -> None:
    for status in ["failed", "canceled", "manual"]:
        snap = gl(pipeline=status, gate="")
        assert snap["conclusion"] == "ACTION" and snap["reason"] == f"pipeline {status}", snap


def test_gitlab_pending_pipelines_wait() -> None:
    for status in [
        "created",
        "waiting_for_resource",
        "waiting_for_callback",
        "preparing",
        "pending",
        "running",
        "scheduled",
        "canceling",
    ]:
        snap = gl(pipeline=status, gate="")
        assert snap["conclusion"] == "WAIT", (status, snap)


def test_gitlab_actionable_gates() -> None:
    # gates that never clear by waiting: a person must change something
    for gate in [
        "broken_status",
        "commits_status",
        "conflict",
        "jira_association_missing",
        "locked_lfs_files",
        "locked_paths",
        "need_rebase",
        "policies_denied",
        "requested_changes",
        "security_policy_violations",
        "title_regex",
    ]:
        snap = gl(pipeline="success", gate=gate)
        assert snap["conclusion"] == "ACTION", (gate, snap)


def test_gitlab_waiting_gates() -> None:
    for gate in [
        "approvals_syncing",
        "checking",
        "ci_must_pass",
        "ci_still_running",
        "discussions_not_resolved",
        "draft_status",
        "external_status_checks",
        "status_checks_must_pass",
        "merge_request_blocked",
        "blocked_status",
        "merge_time",
        "not_approved",
        "security_policy_pipeline_check",
        "preparing",
        "unchecked",
    ]:
        snap = gl(pipeline="success", gate=gate)
        assert snap["conclusion"] == "WAIT", (gate, snap)


def test_gitlab_legacy_merge_status() -> None:
    assert gl(pipeline="success", gate="", merge_status="cannot_be_merged")["conclusion"] == "ACTION"
    assert gl(pipeline="success", gate="", merge_status="unchecked")["conclusion"] == "WAIT"
    assert gl(pipeline="success", gate="", merge_status="cannot_be_merged_recheck")["conclusion"] == "WAIT"


def test_gitlab_terminal_states_are_done() -> None:
    # merged/closed MRs still report gate "not_open": DONE must carry no blockers
    for state in ["merged", "closed"]:
        snap = gl(pipeline="failed", gate="not_open", state=state)
        assert snap["conclusion"] == "DONE" and snap["blockers"] == [], (state, snap)
    stale = gl(pipeline="success", gate="not_open", state="merged", draft=True)
    assert stale["conclusion"] == "DONE" and stale["blockers"] == [], stale


def test_gitlab_unrecognized_gate_waits() -> None:
    snap = gl(pipeline="success", gate="brand_new_gate")
    assert snap["conclusion"] == "WAIT" and "brand_new_gate" in snap["reason"], snap


def test_gitlab_draft_waits() -> None:
    assert gl(pipeline="success", gate="", draft=True)["conclusion"] == "WAIT"
    # a stale mergeability recompute can report mergeable on a draft; draft wins
    assert gl(pipeline="success", gate="mergeable", draft=True)["conclusion"] == "WAIT"
    # but a red pipeline on a draft is still actionable
    assert gl(pipeline="failed", gate="mergeable", draft=True)["conclusion"] == "ACTION"


def test_allow_no_pipeline_cli_routing() -> None:
    import io
    from contextlib import redirect_stdout
    from unittest.mock import patch

    for provider in ["github", "gitlab"]:
        for flags, expected in [([], False), (["--allow-no-pipeline"], True)]:
            calls: list[tuple[str, str | None, bool]] = []

            def recorder(name: str) -> Any:
                def fake(selector: str | None, allow_no_pipeline: bool = False) -> dict[str, Any]:
                    calls.append((name, selector, allow_no_pipeline))
                    return {"conclusion": "WAIT"}

                return fake

            argv = ["ci_status_snapshot.py", "--provider", provider, "--selector", "12", "--json", *flags]
            with patch.object(css, "github_snapshot", recorder("github")), \
                 patch.object(css, "gitlab_snapshot", recorder("gitlab")), \
                 patch("sys.argv", argv), redirect_stdout(io.StringIO()):
                assert css.main() == 0
            assert calls == [(provider, "12", expected)], (provider, flags, calls)


def test_gitlab_head_pipeline_sha_mismatch() -> None:
    new_sha = "a" * 40
    old_sha = "b" * 40

    # Old green pipeline never produces DONE, even with mergeable and allow_no_pipeline=True
    for flag in (False, True):
        snap = gl(pipeline="success", gate="mergeable", sha=new_sha, pipeline_sha=old_sha, allow_no_pipeline=flag)
        assert snap["conclusion"] == "WAIT", (flag, snap)
        assert snap["reason"] == "head pipeline does not match MR head", (flag, snap)
        assert snap["blockers"] == ["head pipeline does not match MR head"], (flag, snap)
        assert snap["ci"] == {"pipeline_id": None, "status": "head_mismatch", "url": None}, (flag, snap)

    # Old failed/canceled/manual/skipped pipeline must not trigger ACTION on the new head
    for status, gate in [
        ("failed", "mergeable"),
        ("canceled", "mergeable"),
        ("manual", "mergeable"),
        ("skipped", "ci_must_pass"),
        ("skipped", ""),
    ]:
        snap = gl(pipeline=status, gate=gate, sha=new_sha, pipeline_sha=old_sha)
        assert snap["conclusion"] == "WAIT", (status, gate, snap)
        assert snap["reason"] == "head pipeline does not match MR head", (status, gate, snap)
        assert "head pipeline does not match MR head" in snap["blockers"], (status, gate, snap)
        assert snap["ci"] == {"pipeline_id": None, "status": "head_mismatch", "url": None}, (status, gate, snap)

    # MR-level terminal, action, draft, and human gates keep their precedence over mismatch
    precedence_cases = [
        ({"state": "merged", "gate": "not_open", "pipeline": "failed"}, "DONE", "MR is merged"),
        ({"state": "closed", "gate": "not_open", "pipeline": "failed"}, "DONE", "MR is closed"),
        ({"gate": "conflict", "pipeline": "failed"}, "ACTION", "merge state: conflict"),
        ({"gate": "", "merge_status": "cannot_be_merged", "pipeline": "failed"}, "ACTION", "merge state: cannot_be_merged"),
        ({"gate": "mergeable", "draft": True, "pipeline": "failed"}, "WAIT", "draft"),
        ({"gate": "not_approved", "pipeline": "failed"}, "WAIT", "merge gate: not_approved"),
        ({"gate": "discussions_not_resolved", "pipeline": "success"}, "WAIT", "merge gate: discussions_not_resolved"),
    ]
    for kwargs, expected_conclusion, expected_reason in precedence_cases:
        snap = gl(sha=new_sha, pipeline_sha=old_sha, **kwargs)
        assert (snap["conclusion"], snap["reason"]) == (expected_conclusion, expected_reason), (kwargs, snap)
        assert snap["ci"] == {"pipeline_id": None, "status": "head_mismatch", "url": None}, (kwargs, snap)

    # Matching sha (case-insensitive) still returns DONE with real ci metadata
    matched = gl(pipeline="success", gate="mergeable", sha=new_sha, pipeline_sha=new_sha.upper())
    assert matched["conclusion"] == "DONE" and matched["blockers"] == [], matched
    assert matched["ci"]["pipeline_id"] == 9 and matched["ci"]["status"] == "success", matched

    # Omitting sha on MR or pipeline keeps working without false mismatch
    for sha_val, pipe_sha_val in [(new_sha, None), (None, old_sha), (None, None)]:
        snap = gl(pipeline="success", gate="mergeable", sha=sha_val, pipeline_sha=pipe_sha_val)
        assert snap["conclusion"] == "DONE" and snap["ci"]["pipeline_id"] == 9, (sha_val, pipe_sha_val, snap)

    assert css.classify_gitlab(
        "opened", "failed", "mergeable", "", False, pipeline_observed=True, pipeline_head_mismatch=True
    ) == ("WAIT", "pipeline_head_mismatch", "head pipeline does not match MR head")


def test_detect_provider_urls_and_env() -> None:
    import io
    import os
    from contextlib import redirect_stdout
    from unittest.mock import patch

    with patch.dict(os.environ, {}, clear=True), patch.object(css, "git_value", return_value="git@code.internal:team/repo.git"):
        assert css.detect_provider("https://code.internal/team/repo/-/merge_requests/42") == "gitlab"
        assert css.detect_provider("http://code.internal/team/repo/-/merge_requests/42") == "gitlab"
        assert css.detect_provider("https://code.internal/team/repo/pull/19") == "github"
        assert css.detect_provider("http://code.internal/team/repo/pull/19") == "github"
        assert css.detect_provider("42") == "unknown"
        assert css.detect_provider() == "unknown"

    with patch.dict(os.environ, {"GITLAB_HOST": "git.internal"}, clear=True), patch.object(css, "git_value", return_value="git@code.internal:team/repo.git"):
        assert css.detect_provider() == "gitlab"
        assert css.detect_provider("42") == "gitlab"
        assert css.detect_provider("https://ghe.internal/org/repo/pull/7") == "github"

    with patch.dict(os.environ, {"CI_SERVER_HOST": "git.internal"}, clear=True), patch.object(css, "git_value", return_value=""):
        assert css.detect_provider() == "gitlab"

    with patch.dict(os.environ, {"GH_HOST": "ghe.internal"}, clear=True), patch.object(css, "git_value", return_value="git@code.internal:team/repo.git"):
        assert css.detect_provider() == "github"
        assert css.detect_provider("https://git.internal/group/proj/-/merge_requests/5") == "gitlab"

    # Remote origin beats env fallback when selector is not a URL
    with patch.dict(os.environ, {"GITLAB_HOST": "git.internal"}, clear=True), patch.object(css, "git_value", return_value="git@github.com:org/repo.git"):
        assert css.detect_provider("12") == "github"

    # main() forwards --selector to detect_provider when --provider is auto
    seen: list[str | None] = []
    selector_url = "https://code.internal/team/repo/-/merge_requests/42"

    def fake_gitlab(selector: str | None, allow_no_pipeline: bool = False) -> dict[str, Any]:
        seen.append(selector)
        return {"conclusion": "WAIT"}

    with patch.dict(os.environ, {}, clear=True), \
         patch.object(css, "git_value", return_value="git@code.internal:team/repo.git"), \
         patch.object(css, "gitlab_snapshot", fake_gitlab), \
         patch("sys.argv", ["ci_status_snapshot.py", "--selector", selector_url, "--json"]), \
         redirect_stdout(io.StringIO()):
        assert css.main() == 0
    assert seen == [selector_url], seen


def test_gitlab_auto_merge_read_from_every_field_name() -> None:
    # Servers report delegated merge as merge_when_pipeline_succeeds, auto_merge, or both; the
    # watcher's cancellation wake depends on reading it the same way the delegate does.
    for fields, expected in [
        ({"auto_merge": True}, True),
        ({"merge_when_pipeline_succeeds": True}, True),
        ({"merge_when_pipeline_succeeds": False, "auto_merge": True}, True),
        ({"merge_when_pipeline_succeeds": False}, False),
        ({"auto_merge": "true"}, False),
        ({}, False),
    ]:
        assert css.gitlab_auto_merge_enabled(fields) is expected, fields
        stub({"iid": 3, "state": "opened", "detailed_merge_status": "ci_still_running",
              "head_pipeline": {"id": 9, "status": "running"}, **fields})
        assert css.gitlab_snapshot("3")["auto_merge"] is expected, fields


def test_selector_flag_injection_and_non_object_payloads_rejected() -> None:
    original_run = css.run
    try:
        css.run = lambda cmd, timeout=25: (_ for _ in ()).throw(AssertionError(f"should not invoke {cmd}"))
        for fn in (css.github_snapshot, css.gitlab_snapshot):
            for bad in ("--web", "-R", " --flag"):
                try:
                    fn(bad)
                    raise AssertionError(f"expected SystemExit for {bad!r}")
                except SystemExit as exc:
                    assert "must not start with '-'" in str(exc), (bad, exc)

        for raw in ("null", "[]", '"str"', "123"):
            css.run = lambda cmd, timeout=25, body=raw: (0, body, "")
            for fn in (css.github_snapshot, css.gitlab_snapshot):
                try:
                    fn("1")
                    raise AssertionError(f"expected SystemExit for payload {raw}")
                except SystemExit as exc:
                    assert "expected a JSON object" in str(exc), (raw, exc)
    finally:
        css.run = original_run


def test_detect_provider_hostname_and_path_boundaries() -> None:
    import os
    from unittest.mock import patch

    # Repo path containing "github" or "gitlab" on an internal host must not misdetect
    for remote in [
        "git@code.internal:gitlab-tools/service.git",
        "git@code.internal:github-mirror/service.git",
        "https://code.internal/gitlab-tools/service.git",
        "https://code.internal/github-mirror/service.git",
    ]:
        with patch.dict(os.environ, {}, clear=True), patch.object(css, "git_value", return_value=remote):
            assert css.detect_provider("42") == "unknown", remote

    # Query/fragment substrings must not fool URL path matching
    with patch.dict(os.environ, {}, clear=True), patch.object(css, "git_value", return_value="git@code.internal:team/repo.git"):
        assert css.detect_provider("https://code.internal/team/repo/issues/1?next=/pull/9") == "unknown"
        assert css.detect_provider("https://code.internal/team/repo/issues/1#/-/merge_requests/9") == "unknown"
        assert css.detect_provider("https://code.internal/team/repo/merge_requests/42") == "gitlab"
        assert css.detect_provider("https://github.com/org/repo/issues/1") == "github"
        assert css.detect_provider("https://gitlab.example.test/org/repo/issues/1") == "gitlab"

    # Configured env host matches remote host cleanly even when both env vars exist
    with patch.dict(os.environ, {"GITLAB_HOST": "https://git.internal:8443", "GH_HOST": "ghe.internal"}, clear=True):
        with patch.object(css, "git_value", return_value="git@ghe.internal:org/repo.git"):
            assert css.detect_provider("12") == "github"
        with patch.object(css, "git_value", return_value="ssh://git@git.internal:2222/team/repo.git"):
            assert css.detect_provider("12") == "gitlab"


def test_gitlab_non_open_states_and_draft_status_causes() -> None:
    # Non-open states (locked, unknown, empty) fail closed to WAIT / not_open
    for state in ("locked", "reopened", ""):
        snap = gl(pipeline="success", gate="mergeable", state=state)
        assert snap["conclusion"] == "WAIT", (state, snap)
        assert css.classify_gitlab(state, "success", "mergeable", "", False, pipeline_observed=True)[1] == "not_open"

    # draft_status and not_open carry their own causes rather than merge_gate_pending
    assert css.classify_gitlab("opened", "success", "draft_status", "", False, pipeline_observed=True) == (
        "WAIT",
        "draft",
        "merge gate: draft_status",
    )
    assert css.classify_gitlab("opened", "success", "not_open", "", False, pipeline_observed=True) == (
        "WAIT",
        "not_open",
        "merge gate: not_open",
    )


def test_github_hardening_reruns_rollup_buckets_state_and_blockers() -> None:
    # Non-list statusCheckRollup fails closed even with CLEAN and --allow-no-pipeline
    for bad_rollup in ({"broken": True}, "not-a-list", 42, ["not-a-dict"]):
        for flag in (False, True):
            stub(
                {
                    "number": 1,
                    "state": "OPEN",
                    "isDraft": False,
                    "reviewDecision": "",
                    "mergeStateStatus": "CLEAN",
                    "statusCheckRollup": bad_rollup,
                }
            )
            snap = css.github_snapshot("1", allow_no_pipeline=flag)
            assert snap["conclusion"] == "WAIT" and "statusCheckRollup" in snap["reason"], (bad_rollup, flag, snap)

    # CheckRun rerun deduplication keeps latest by timestamp per (workflowName, name)
    rerun_green = gh(
        checks=[
            {
                "__typename": "CheckRun",
                "workflowName": "CI",
                "name": "test (3.11)",
                "status": "COMPLETED",
                "conclusion": "FAILURE",
                "startedAt": "2026-09-24T10:00:00Z",
                "completedAt": "2026-09-24T10:01:00Z",
            },
            {
                "__typename": "CheckRun",
                "workflowName": "CI",
                "name": "test (3.11)",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "startedAt": "2026-09-24T10:04:00Z",
                "completedAt": "2026-09-24T10:05:00Z",
            },
        ],
        merge_state="CLEAN",
    )
    assert rerun_green["conclusion"] == "DONE" and rerun_green["ci"] == {"total": 1, "failed": 0, "pending": 0, "success": 1}, rerun_green

    # Active rerun with empty/zero completedAt supersedes older failed run
    rerun_active = gh(
        checks=[
            {
                "__typename": "CheckRun",
                "workflowName": "CI",
                "name": "test (3.11)",
                "status": "COMPLETED",
                "conclusion": "FAILURE",
                "startedAt": "2026-09-24T10:00:00Z",
                "completedAt": "2026-09-24T10:01:00Z",
            },
            {
                "__typename": "CheckRun",
                "workflowName": "CI",
                "name": "test (3.11)",
                "status": "IN_PROGRESS",
                "conclusion": "",
                "startedAt": "2026-09-24T10:04:00Z",
                "completedAt": "0001-01-01T00:00:00Z",
            },
        ],
        merge_state="CLEAN",
    )
    assert rerun_active["conclusion"] == "WAIT" and rerun_active["ci"] == {"total": 1, "failed": 0, "pending": 1, "success": 0}, rerun_active

    # Different workflowName with same check name is not collapsed
    distinct_workflows = gh(
        checks=[
            {
                "__typename": "CheckRun",
                "workflowName": "CI",
                "name": "lint",
                "status": "COMPLETED",
                "conclusion": "FAILURE",
                "startedAt": "2026-09-24T10:00:00Z",
                "completedAt": "2026-09-24T10:01:00Z",
            },
            {
                "__typename": "CheckRun",
                "workflowName": "Docs",
                "name": "lint",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "startedAt": "2026-09-24T10:04:00Z",
                "completedAt": "2026-09-24T10:05:00Z",
            },
        ],
        merge_state="CLEAN",
    )
    assert distinct_workflows["conclusion"] == "ACTION" and distinct_workflows["ci"]["total"] == 2, distinct_workflows

    # Pending status with stale conclusion stays in a single bucket (pending only)
    for stale_conclusion in ("FAILURE", "SUCCESS"):
        snap = gh(checks=[check(status="IN_PROGRESS", conclusion=stale_conclusion)], merge_state="CLEAN")
        assert snap["conclusion"] == "WAIT", (stale_conclusion, snap)
        assert snap["ci"] == {"total": 1, "failed": 0, "pending": 1, "success": 0}, (stale_conclusion, snap)

    # Settling check does not emit a duplicate pending blocker
    settling_only = gh(checks=[check(status="COMPLETED", conclusion=None)], merge_state="CLEAN")
    assert settling_only["blockers"] == ["1 check(s) completed without a conclusion"], settling_only
    mixed_pending = gh(
        checks=[check(status="COMPLETED", conclusion=None, name="a"), check(status="IN_PROGRESS", conclusion="", name="b")],
        merge_state="CLEAN",
    )
    assert mixed_pending["blockers"] == [
        "1 check(s) completed without a conclusion",
        "1 pending check(s)",
    ], mixed_pending

    # Non-open PR state fails closed; terminal DONE clears blockers
    for bad_state in ("", "LOCKED"):
        snap = gh(checks=[check()], merge_state="CLEAN", state=bad_state)
        assert snap["conclusion"] == "WAIT", (bad_state, snap)
    for terminal in ("MERGED", "CLOSED"):
        snap = gh(checks=[check(conclusion="FAILURE")], merge_state="DIRTY", state=terminal, draft=True)
        assert snap["conclusion"] == "DONE" and snap["blockers"] == [], (terminal, snap)


def test_gitlab_merged_results_and_merge_train_sha_verification() -> None:
    mr_sha = "b1c07d7a4cab3a6888dc25ce02d11d86a14205d9"
    target_sha = "0cb9d0313f220d448b8092c1933a700d782e749c"
    merge_sha = "c30c4f6ab9dc5e539c81d9db33f6be57be52ee2c"
    train_sha = "5f08960e8e2d204973ab6b861a4bf54e23058a67"
    other_sha = "260fed962c1efe304970ceca5af2c67ba6c169eb"

    def run_seq(
        selector: str,
        mr_payload: dict[str, Any],
        commit_response: tuple[int, str, str] | None = None,
    ) -> tuple[list[list[str]], dict[str, Any]]:
        calls: list[list[str]] = []
        original_run = css.run

        def fake_run(cmd: list[str], timeout: int = 25) -> tuple[int, str, str]:
            calls.append(cmd)
            if len(calls) == 1:
                return 0, json.dumps(mr_payload), ""
            if commit_response is None:
                raise AssertionError(f"unexpected extra command: {cmd}")
            return commit_response

        css.run = fake_run
        try:
            snap = css.gitlab_snapshot(selector)
        finally:
            css.run = original_run
        return calls, snap

    # source_sha matching or mismatching resolves with zero extra API calls
    calls, snap = run_seq(
        "820",
        {
            "iid": 820,
            "project_id": 1,
            "state": "opened",
            "sha": mr_sha,
            "detailed_merge_status": "mergeable",
            "head_pipeline": {
                "id": 6661,
                "sha": merge_sha,
                "source_sha": mr_sha.upper(),
                "ref": "refs/merge-requests/820/merge",
                "status": "success",
            },
        },
    )
    assert len(calls) == 1 and snap["conclusion"] == "DONE" and snap["ci"]["pipeline_id"] == 6661, (calls, snap)

    calls, snap = run_seq(
        "820",
        {
            "iid": 820,
            "project_id": 1,
            "state": "opened",
            "sha": mr_sha,
            "detailed_merge_status": "mergeable",
            "head_pipeline": {
                "id": 6661,
                "sha": merge_sha,
                "source_sha": other_sha,
                "ref": "refs/merge-requests/820/merge",
                "status": "success",
            },
        },
    )
    assert len(calls) == 1 and snap["conclusion"] == "WAIT" and snap["ci"]["status"] == "head_mismatch", (calls, snap)

    # /merge and /train synthetic merge commits verify via parent_ids[1:]
    for ref, pipe_sha, state, gate, pipe_status, expected_conclusion in [
        ("refs/merge-requests/820/merge", merge_sha, "opened", "ci_must_pass", "failed", "ACTION"),
        ("refs/merge-requests/820/merge", merge_sha, "opened", "mergeable", "success", "DONE"),
        ("refs/merge-requests/820/train", train_sha, "opened", "ci_still_running", "running", "WAIT"),
        ("refs/merge-requests/820/train", train_sha, "merged", "not_open", "success", "DONE"),
    ]:
        calls, snap = run_seq(
            "820",
            {
                "iid": 820,
                "project_id": 1,
                "state": state,
                "sha": mr_sha,
                "detailed_merge_status": gate,
                "head_pipeline": {
                    "id": 6669,
                    "project_id": 1,
                    "sha": pipe_sha,
                    "ref": ref,
                    "status": pipe_status,
                    "web_url": "https://gitlab.example.test/g/p/-/pipelines/6669",
                },
            },
            commit_response=(0, json.dumps({"id": pipe_sha, "parent_ids": [target_sha, mr_sha.upper()]}), ""),
        )
        assert calls == [
            ["glab", "api", "projects/:fullpath/merge_requests/820"],
            ["glab", "api", f"projects/1/repository/commits/{pipe_sha}"],
        ], (ref, calls)
        assert snap["conclusion"] == expected_conclusion, (ref, snap)
        assert snap["ci"]["pipeline_id"] == 6669 and snap["ci"]["status"] == pipe_status, (ref, snap)

    # URL selector routes --hostname and project path to the commit lookup
    url = "https://gitlab.example.test/group/sub/proj/-/merge_requests/820"
    calls, snap = run_seq(
        url,
        {
            "iid": 820,
            "state": "opened",
            "sha": mr_sha,
            "detailed_merge_status": "mergeable",
            "head_pipeline": {"id": 6669, "sha": train_sha, "ref": "refs/merge-requests/820/train", "status": "success"},
        },
        commit_response=(0, json.dumps({"parent_ids": [target_sha, other_sha, mr_sha]}), ""),
    )
    assert calls[1] == [
        "glab",
        "api",
        "--hostname",
        "gitlab.example.test",
        f"projects/group%2Fsub%2Fproj/repository/commits/{train_sha}",
    ], calls
    assert snap["conclusion"] == "DONE" and snap["ci"]["pipeline_id"] == 6669, snap

    # Project fallback order: pipeline.project_id, then parsed web_url path
    for mr_extra, pipe_extra, expected_proj in [
        ({}, {"project_id": 77}, "77"),
        ({"web_url": "https://gitlab.example.test/org/repo/-/merge_requests/820"}, {}, "org%2Frepo"),
    ]:
        calls, snap = run_seq(
            "820",
            {
                "iid": 820,
                "state": "opened",
                "sha": mr_sha,
                "detailed_merge_status": "mergeable",
                "head_pipeline": {
                    "id": 6661,
                    "sha": merge_sha,
                    "ref": "refs/merge-requests/820/merge",
                    "status": "success",
                    **pipe_extra,
                },
                **mr_extra,
            },
            commit_response=(0, json.dumps({"parent_ids": [target_sha, mr_sha]}), ""),
        )
        assert calls[1] == ["glab", "api", f"projects/{expected_proj}/repository/commits/{merge_sha}"], calls
        assert snap["conclusion"] == "DONE", snap

    # Fail closed on stale commit, first-parent-only match, short/invalid parent_ids, or API/JSON errors
    for commit_resp in [
        (0, json.dumps({"parent_ids": [target_sha, other_sha]}), ""),
        (0, json.dumps({"parent_ids": [mr_sha, other_sha]}), ""),
        (0, json.dumps({"parent_ids": [mr_sha]}), ""),
        (0, json.dumps({"parent_ids": []}), ""),
        (0, json.dumps({"parent_ids": [target_sha, 123]}), ""),
        (0, json.dumps({"parent_ids": [None, mr_sha]}), ""),
        (0, json.dumps({}), ""),
        (0, json.dumps(["not-a-dict"]), ""),
        (0, "not-json", ""),
        (1, "", "HTTP 404 Not Found"),
    ]:
        calls, snap = run_seq(
            "820",
            {
                "iid": 820,
                "project_id": 1,
                "state": "opened",
                "sha": mr_sha,
                "detailed_merge_status": "ci_must_pass",
                "head_pipeline": {
                    "id": 6654,
                    "sha": merge_sha,
                    "ref": "refs/merge-requests/820/merge",
                    "status": "failed",
                },
            },
            commit_response=commit_resp,
        )
        assert len(calls) == 2, (commit_resp, calls)
        assert snap["conclusion"] == "WAIT" and snap["reason"] == "head pipeline does not match MR head", (commit_resp, snap)
        assert snap["ci"] == {"pipeline_id": None, "status": "head_mismatch", "url": None}, (commit_resp, snap)

    # Fail closed with ZERO commit lookups for wrong ref, wrong MR IID, missing IID, or missing project
    for bad_mr in [
        {
            "iid": 820,
            "project_id": 1,
            "state": "opened",
            "sha": mr_sha,
            "detailed_merge_status": "mergeable",
            "head_pipeline": {"id": 6654, "sha": merge_sha, "ref": "refs/merge-requests/818/merge", "status": "success"},
        },
        {
            "iid": 820,
            "project_id": 1,
            "state": "opened",
            "sha": mr_sha,
            "detailed_merge_status": "mergeable",
            "head_pipeline": {"id": 6654, "sha": merge_sha, "ref": "refs/merge-requests/820/head", "status": "success"},
        },
        {
            "iid": 820,
            "project_id": 1,
            "state": "opened",
            "sha": mr_sha,
            "detailed_merge_status": "mergeable",
            "head_pipeline": {"id": 6654, "sha": merge_sha, "ref": "refs/heads/main", "status": "success"},
        },
        {
            "project_id": 1,
            "state": "opened",
            "sha": mr_sha,
            "detailed_merge_status": "mergeable",
            "head_pipeline": {"id": 6654, "sha": merge_sha, "ref": "refs/merge-requests/820/merge", "status": "success"},
        },
        {
            "iid": 820,
            "state": "opened",
            "sha": mr_sha,
            "detailed_merge_status": "mergeable",
            "head_pipeline": {"id": 6654, "sha": merge_sha, "ref": "refs/merge-requests/820/merge", "status": "success"},
        },
    ]:
        calls, snap = run_seq("820", bad_mr)
        assert len(calls) == 1, (bad_mr, calls)
        assert snap["conclusion"] == "WAIT" and snap["ci"] == {"pipeline_id": None, "status": "head_mismatch", "url": None}, (bad_mr, snap)


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
    print("ci_status_snapshot.py classifier tests passed")
