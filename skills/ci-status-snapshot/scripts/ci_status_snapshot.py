#!/usr/bin/env python3
"""Compact one-shot GitHub/GitLab CI and PR/MR status snapshot."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, unquote, urlparse


# Provider enums verified 2026-08 against docs.github.com/en/graphql/reference/enums
# (CheckStatusState, CheckConclusionState, StatusState, MergeStateStatus) and
# docs.gitlab.com/api/pipelines + /api/merge_requests/#merge-status. Values that
# older self-hosted GitLab versions still return are kept next to their
# replacements: the wire format is whatever the server runs, not what the docs say.
FAIL_STATES = {
    "action_required",
    "canceled",
    "cancelled",
    "error",
    "failed",
    "failure",
    "stale",
    "startup_failure",
    "timed_out",
}
PENDING_STATES = {
    "canceling",
    "created",
    "expected",
    "in_progress",
    # "manual" stays here for GitHub check statuses; GitLab pipeline-level
    # manual is classified ACTION explicitly before this set is consulted
    "manual",
    "pending",
    "preparing",
    "queued",
    "requested",
    "running",
    "scheduled",
    "waiting",
    "waiting_for_callback",
    "waiting_for_resource",
}
# "completed" is deliberately NOT here: a GitHub check run reports status
# COMPLETED with a null conclusion during the conclusion write-back window, and
# an absent conclusion is not evidence of success.
SUCCESS_STATES = {"mergeable", "passed", "success", "succeeded"}

# GitHub mergeStateStatus. CLEAN ("mergeable and passing commit status") and
# HAS_HOOKS ("mergeable with passing commit status and pre-receive hooks") are
# the only two positive states; everything else is either fixable now or still
# moving, and an unrecognized value must never read as success.
GH_MERGE_ACTION = {"behind", "dirty"}
GH_MERGE_OK = {"clean", "has_hooks"}
# UNSTABLE is "mergeable with non-passing commit status" — a real check failure
# already returns ACTION from the failed-check branch above it, so what is left
# here is a flaky/required-but-unfinished context: wait, do not merge.
GH_MERGE_WAIT = {"blocked", "draft", "unknown", "unstable"}

# GitLab detailed_merge_status. Concrete blockers: these never clear by waiting,
# someone has to change the branch, the title, the locks, or the policy result.
GL_GATE_ACTION = {
    "broken_status",  # old name of "conflict", still emitted up to GitLab 16.6
    "commits_status",
    "conflict",
    "jira_association_missing",
    "locked_lfs_files",
    "locked_paths",
    "need_rebase",
    "policies_denied",  # old name of "security_policy_violations", up to 16.6
    "requested_changes",
    "security_policy_violations",
    "title_regex",
}
# Needs a person, but nothing about it is fixable by the agent. The snapshot
# waits (an approval can arrive without a push, so this is a review-pending
# state, not a failure); the one-shot merge delegate treats the same set as
# terminal because it has no one to wait for.
GL_GATE_HUMAN = {
    "blocked_status",  # old name of "merge_request_blocked", emitted up to 17.0
    "discussions_not_resolved",
    "merge_request_blocked",
    "not_approved",
}
# Remote is still computing, or the gate clears itself without local work.
GL_GATE_WAIT = {
    "approvals_syncing",
    "checking",
    "ci_must_pass",
    "ci_still_running",
    "external_status_checks",  # old name of "status_checks_must_pass", up to 17.0
    "merge_time",
    "preparing",
    "security_policy_pipeline_check",  # the policy pipeline is still evaluating
    "status_checks_must_pass",
    "unchecked",
}
GL_LEGACY_MERGE_ACTION = {"cannot_be_merged", "cannot be merged"}


def run(cmd: list[str], timeout: int = 25) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError:
        return 127, "", f"{cmd[0]} is not installed"
    except subprocess.TimeoutExpired:
        return 124, "", f"{cmd[0]} timed out"
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def git_value(args: list[str]) -> str:
    code, out, _ = run(["git", *args], timeout=10)
    return out if code == 0 else ""


def _normalize_host(value: str | None) -> str:
    raw = (value or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw if "://" in raw else f"//{raw}")
    except ValueError:
        return ""
    return (parsed.hostname or "").strip().lower()


def _remote_hostname(remote: str) -> str:
    raw = remote.strip()
    if not raw:
        return ""
    if "://" in raw:
        try:
            return (urlparse(raw).hostname or "").strip().lower()
        except ValueError:
            return ""
    if ":" in raw and not raw.startswith(("/", ".")):
        prefix = raw.split(":", 1)[0]
        if "/" not in prefix and len(prefix) > 1:
            return prefix.rsplit("@", 1)[-1].strip("[]").strip().lower()
    return ""


def parse_gitlab_mr_url(value: str) -> tuple[str, str, str] | None:
    """Parse a GitLab MR URL into (hostname, project_path, mr_iid).

    Returns None when value does not look like a URL or MR path. Raises
    SystemExit when value looks like a URL or MR path but is malformed.
    """
    raw = value.strip()
    if "://" not in raw and "/-/merge_requests/" not in raw:
        return None
    try:
        parsed = urlparse(raw)
    except ValueError as exc:
        raise SystemExit(f"Invalid GitLab MR URL: {exc}") from exc
    if parsed.scheme.lower() not in {"http", "https"}:
        raise SystemExit("GitLab MR URL must use http or https scheme")
    hostname = (parsed.hostname or "").strip().lower()
    if not hostname or hostname.startswith("-") or any(ch.isspace() for ch in hostname):
        raise SystemExit("GitLab MR URL must include a valid hostname")
    match = re.search(r"/-/merge_requests/([0-9]+)(?:/|$)", parsed.path)
    if not match:
        raise SystemExit("GitLab MR URL must contain /-/merge_requests/<numeric-iid>")
    raw_project = parsed.path[: match.start()].strip("/")
    project_path = unquote(raw_project).strip("/")
    segments = project_path.split("/")
    if len(segments) < 2 or any(not seg or seg in {".", ".."} or any(ch.isspace() for ch in seg) for seg in segments):
        raise SystemExit("GitLab MR URL must include a valid namespace/project path")
    return hostname, project_path, match.group(1)


def detect_provider(selector: str | None = None) -> str:
    gitlab_hosts = {
        h
        for h in (
            _normalize_host(os.environ.get("GITLAB_HOST")),
            _normalize_host(os.environ.get("CI_SERVER_HOST")),
        )
        if h
    }
    gh_host = _normalize_host(os.environ.get("GH_HOST"))

    if selector:
        raw_selector = selector.strip()
        if raw_selector.lower().startswith(("http://", "https://")):
            try:
                parsed = urlparse(raw_selector)
            except ValueError:
                parsed = None
            if parsed is not None:
                if re.search(r"(?:/-)?/merge_requests/[0-9]+(?:/|$)", parsed.path):
                    return "gitlab"
                if re.match(r"^/[^/]+/[^/]+/pull/[0-9]+(?:/|$)", parsed.path):
                    return "github"
                url_host = (parsed.hostname or "").strip().lower()
                if url_host:
                    if url_host in gitlab_hosts and url_host != gh_host:
                        return "gitlab"
                    if gh_host and url_host == gh_host and url_host not in gitlab_hosts:
                        return "github"
                    if "github" in url_host and "gitlab" not in url_host:
                        return "github"
                    if "gitlab" in url_host and "github" not in url_host:
                        return "gitlab"

    remote_host = _remote_hostname(git_value(["config", "--get", "remote.origin.url"]))
    if remote_host:
        if remote_host in gitlab_hosts and remote_host != gh_host:
            return "gitlab"
        if gh_host and remote_host == gh_host and remote_host not in gitlab_hosts:
            return "github"
        if "github" in remote_host and "gitlab" not in remote_host:
            return "github"
        if "gitlab" in remote_host and "github" not in remote_host:
            return "gitlab"

    if gitlab_hosts:
        return "gitlab"
    if gh_host:
        return "github"
    return "unknown"


def norm(value: Any) -> str:
    return str(value or "").strip().lower()


def first(data: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in data and data[key] not in (None, ""):
            return data[key]
    return None


# GitLab reports delegated merge under different names by version (merge_when_pipeline_succeeds,
# auto_merge; camelCase from GraphQL-shaped output). Enabled if any of them is true.
GITLAB_AUTO_MERGE_KEYS = ("merge_when_pipeline_succeeds", "mergeWhenPipelineSucceeds", "auto_merge", "auto_merge_enabled", "autoMergeEnabled")


def gitlab_auto_merge_enabled(data: dict[str, Any]) -> bool:
    return any(data.get(key) is True for key in GITLAB_AUTO_MERGE_KEYS)


def gitlab_project_api_id(project: str | int) -> str:
    raw = str(project).strip()
    if re.fullmatch(r"[0-9]+", raw):
        return raw
    return quote(raw, safe="")


def _gitlab_project_identifier(
    data: dict[str, Any],
    pipeline: dict[str, Any],
    project: str | int | None = None,
) -> str:
    for candidate in (project, data.get("project_id"), pipeline.get("project_id")):
        if candidate is None or isinstance(candidate, bool):
            continue
        raw = str(candidate).strip()
        if raw and not raw.startswith("-"):
            return raw
    url_candidate = first(data, "web_url", "webUrl", "url")
    if isinstance(url_candidate, str) and url_candidate.strip():
        try:
            parsed = parse_gitlab_mr_url(url_candidate)
        except SystemExit:
            parsed = None
        if parsed is not None:
            return parsed[1]
    return ""


def gitlab_pipeline_head_mismatch(
    data: dict[str, Any],
    pipeline: dict[str, Any],
    *,
    project: str | int | None = None,
    hostname: str | None = None,
    run_fn: Any = None,
) -> bool:
    """Return True when an observed GitLab head_pipeline does not match mr.sha.

    Normal branch and detached-head MR pipelines match mr.sha directly with zero
    extra API calls. Merged Results (refs/merge-requests/<iid>/merge) and Merge
    Train (refs/merge-requests/<iid>/train) pipelines run on a synthetic merge
    commit whose sha differs from mr.sha; when source_sha is absent, verify
    that the commit's parent_ids[1:] contains mr.sha and fail closed otherwise.
    """
    if first(pipeline, "id", "iid") is None:
        return False
    head_sha = norm(data.get("sha"))
    raw_pipeline_sha = str(first(pipeline, "sha") or "").strip()
    pipeline_sha = raw_pipeline_sha.lower()
    if not head_sha or not pipeline_sha or pipeline_sha == head_sha:
        return False

    source_sha = norm(first(pipeline, "source_sha", "sourceSha"))
    if source_sha:
        return source_sha != head_sha

    mr_iid = data.get("iid")
    if mr_iid is None or isinstance(mr_iid, bool):
        return True
    mr_iid_str = str(mr_iid).strip()
    if not (mr_iid_str.isascii() and mr_iid_str.isdecimal()):
        return True

    ref = str(pipeline.get("ref") or "").strip()
    if not re.fullmatch(rf"refs/merge-requests/{mr_iid_str}/(?:merge|train)", ref):
        return True

    if raw_pipeline_sha in {".", ".."}:
        return True

    project_id = _gitlab_project_identifier(data, pipeline, project)
    if not project_id:
        return True

    api_path = f"projects/{gitlab_project_api_id(project_id)}/repository/commits/{quote(raw_pipeline_sha, safe='')}"
    cmd = ["glab", "api"]
    if hostname:
        cmd.extend(["--hostname", hostname])
    cmd.append(api_path)
    caller = run if run_fn is None else run_fn
    code, out, _err = caller(cmd)
    if code != 0:
        return True
    try:
        commit = json.loads(out)
    except json.JSONDecodeError:
        return True
    if not isinstance(commit, dict):
        return True
    parent_ids = commit.get("parent_ids")
    if not isinstance(parent_ids, list) or len(parent_ids) < 2 or not all(isinstance(p, str) for p in parent_ids):
        return True
    return not any(p.strip().lower() == head_sha for p in parent_ids[1:])


def load_json_or_die(raw: str, source: str) -> Any:
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Could not parse JSON from {source}: {exc}") from exc


def _parse_github_time(value: Any) -> datetime | None:
    raw = value.strip() if isinstance(value, str) else ""
    if not raw:
        return None
    if raw[-1:] in {"Z", "z"}:
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.utcoffset() is None or parsed.year <= 1:
        return None
    return parsed


def _github_check_timestamp(item: dict[str, Any]) -> tuple[datetime, datetime] | None:
    started = _parse_github_time(item.get("startedAt"))
    completed = _parse_github_time(item.get("completedAt"))
    if started is None and completed is None:
        return None
    primary = started or completed
    assert primary is not None
    secondary = completed or datetime.min.replace(tzinfo=timezone.utc)
    return primary, secondary


def _dedupe_github_checks(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse superseded CheckRun reruns when both entries carry timestamps.

    Entries without timestamps are never collapsed so synthetic/minimal payloads
    keep every reported check.
    """
    latest_by_key: dict[tuple[str, str], tuple[tuple[datetime, datetime], int]] = {}
    item_keys: list[tuple[str, str] | None] = []
    for idx, item in enumerate(items):
        if norm(item.get("__typename")) == "statuscontext":
            item_keys.append(None)
            continue
        check_name = norm(first(item, "name", "context"))
        ts = _github_check_timestamp(item)
        if not check_name or ts is None:
            item_keys.append(None)
            continue
        key = (norm(item.get("workflowName")), check_name)
        item_keys.append(key)
        prev = latest_by_key.get(key)
        if prev is None or ts >= prev[0]:
            latest_by_key[key] = (ts, idx)
    return [
        item
        for idx, item in enumerate(items)
        if item_keys[idx] is None or latest_by_key[item_keys[idx]][1] == idx
    ]


def summarize_github_check(item: dict[str, Any]) -> dict[str, str]:
    name = first(item, "name", "context", "workflowName") or "unnamed-check"
    status = norm(first(item, "status", "state"))
    conclusion = norm(first(item, "conclusion"))
    effective = status if status in PENDING_STATES else (conclusion or status)
    return {"name": str(name), "status": status, "conclusion": conclusion, "effective": effective}


def github_snapshot(selector: str | None, allow_no_pipeline: bool = False) -> dict[str, Any]:
    if selector is not None:
        selector = selector.strip()
        if selector.startswith("-"):
            raise SystemExit("selector must not start with '-'")
    fields = ",".join(
        [
            "number",
            "title",
            "state",
            "url",
            "headRefName",
            "headRefOid",
            "baseRefName",
            "isDraft",
            "reviewDecision",
            "mergeStateStatus",
            "autoMergeRequest",
            "statusCheckRollup",
        ]
    )
    cmd = ["gh", "pr", "view"]
    if selector:
        cmd.append(selector)
    cmd.extend(["--json", fields])
    code, out, err = run(cmd)
    if code != 0:
        raise SystemExit(err or "gh pr view failed")

    data = load_json_or_die(out, "gh pr view")
    if not isinstance(data, dict):
        raise SystemExit("Unexpected JSON payload from gh pr view: expected a JSON object")
    raw_rollup = data.get("statusCheckRollup")
    rollup_invalid = raw_rollup is not None and (
        not isinstance(raw_rollup, list) or any(not isinstance(item, dict) for item in raw_rollup)
    )
    raw_checks = _dedupe_github_checks(raw_rollup) if isinstance(raw_rollup, list) and not rollup_invalid else []
    checks = [summarize_github_check(item) for item in raw_checks]
    failed = [c for c in checks if c["effective"] in FAIL_STATES]
    # COMPLETED with no conclusion yet: GitHub is still writing the conclusion
    # back, so the run counts as pending and gets its own reason instead of
    # silently landing in the "not success, not pending" hole
    settling = [c for c in checks if c["status"] == "completed" and not c["conclusion"]]
    non_settling_pending = [c for c in checks if c["effective"] in PENDING_STATES or c["status"] in PENDING_STATES]
    pending = non_settling_pending + settling
    # skipped/neutral GitHub check conclusions are non-blocking, count as done
    success = [c for c in checks if c["effective"] in SUCCESS_STATES or c["effective"] in {"skipped", "neutral"}]

    blockers: list[str] = []
    state = norm(data.get("state"))
    review = norm(data.get("reviewDecision"))
    merge_state = norm(data.get("mergeStateStatus"))
    # most actionable first: reason/report use blockers[0]
    if failed:
        blockers.append(f"{len(failed)} failed check(s)")
    if merge_state in GH_MERGE_ACTION:
        blockers.append(f"merge state: {merge_state}")
    if review == "changes_requested":
        blockers.append("changes requested")
    elif review == "review_required":
        blockers.append("review required")
    if settling:
        blockers.append(f"{len(settling)} check(s) completed without a conclusion")
    if non_settling_pending:
        blockers.append(f"{len(non_settling_pending)} pending check(s)")
    if merge_state == "unknown":
        blockers.append("merge state still computing")
    elif merge_state in GH_MERGE_WAIT:
        blockers.append(f"merge state: {merge_state}")
    if data.get("isDraft"):
        blockers.append("draft")

    if state == "merged":
        conclusion, reason = "DONE", "PR is merged"
    elif state == "closed":
        conclusion, reason = "DONE", "PR is closed"
    elif state != "open":
        conclusion = "WAIT"
        reason = f"unrecognized PR state: {state}" if state else "PR state is unknown"
        blockers.insert(0, reason)
    elif failed or review == "changes_requested" or merge_state in GH_MERGE_ACTION:
        conclusion, reason = "ACTION", blockers[0]
    elif rollup_invalid:
        conclusion, reason = "WAIT", "unrecognized statusCheckRollup payload"
        blockers.insert(0, reason)
    elif pending or data.get("isDraft") or review == "review_required" or merge_state in GH_MERGE_WAIT:
        conclusion, reason = "WAIT", blockers[0] if blockers else "remote gate is still pending"
    elif merge_state not in GH_MERGE_OK:
        # DONE needs positive merge evidence from GitHub itself: green checks
        # with an absent/unrecognized mergeStateStatus prove nothing about
        # branch protection, required reviews, or rulesets
        conclusion, reason = "WAIT", f"unrecognized merge state: {merge_state}" if merge_state else "no actionable failure in one-shot snapshot"
    elif checks and len(success) == len(checks):
        conclusion, reason = "DONE", "checks are green"
    elif not checks and allow_no_pipeline:
        # the caller asserted this repository runs no CI at all
        conclusion, reason = "DONE", f"no checks reported; merge state is {merge_state}"
    elif not checks:
        # right after a push GitHub can report CLEAN before Actions has
        # registered a single check run: zero checks is not evidence that CI
        # passed, so wait for them to appear (the watcher follows this state)
        conclusion, reason = "WAIT", "no checks reported yet"
        blockers.append("no checks reported")
    else:
        conclusion, reason = "WAIT", "no actionable failure in one-shot snapshot"

    if conclusion == "DONE":
        blockers = []

    return {
        "provider": "github",
        "conclusion": conclusion,
        "reason": reason,
        "number": data.get("number"),
        "title": data.get("title"),
        "state": data.get("state"),
        "url": data.get("url"),
        "source": data.get("headRefName"),
        "head_sha": data.get("headRefOid"),
        "target": data.get("baseRefName"),
        "review": data.get("reviewDecision"),
        "merge_state": data.get("mergeStateStatus"),
        "draft": bool(data.get("isDraft")),
        "auto_merge": bool(data.get("autoMergeRequest")),
        "ci": {"total": len(checks), "failed": len(failed), "pending": len(pending), "success": len(success)},
        "failed_checks": [c["name"] for c in failed[:5]],
        "pending_checks": [c["name"] for c in pending[:5]],
        "blockers": blockers,
    }


def classify_gitlab(
    state: str,
    pipeline_status: str,
    detailed_merge: str,
    merge_status: str,
    draft: bool,
    *,
    pipeline_observed: bool,
    allow_no_pipeline: bool = False,
    pipeline_head_mismatch: bool = False,
) -> tuple[str, str, str]:
    """The one GitLab MR decision, shared with ci_merge_delegate.py.

    Returns (conclusion, cause, reason). `cause` is a stable machine token so the
    merge delegate can name its result from this decision instead of keeping a
    second copy of the state tables that drifts away from this one. All inputs
    are already normalized (lowercase, "" when absent).

    `pipeline_observed` means the MR carries a head pipeline with an id.
    Absence is a property of the pipeline object, never of its status string:
    an identified pipeline with an empty or unrecognized status is observed CI
    that cannot be read, not absent CI. `allow_no_pipeline` is the caller's
    explicit statement that this project runs no pipeline for the MR.
    `pipeline_head_mismatch` means the observed head pipeline belongs to an
    older commit (`head_pipeline.sha != mr.sha`), so its status cannot judge the
    current MR head.
    """
    if not pipeline_observed:
        # a status without a pipeline id is not an observed pipeline
        pipeline_status = ""
    # manual pipelines are terminal without a human. skipped ([ci skip], rules
    # filtering) only blocks when the merge gate actually requires a pipeline
    # ("ci_must_pass") or on legacy servers with no detailed_merge_status at all
    # ("", fail-safe); a skipped pipeline on an otherwise mergeable MR is normal.
    actionable_pipeline = not pipeline_head_mismatch and (
        pipeline_status in FAIL_STATES
        or pipeline_status == "manual"
        or (pipeline_status == "skipped" and detailed_merge in {"", "ci_must_pass"})
    )
    if state == "merged":
        return "DONE", "merged", "MR is merged"
    if state == "closed":
        return "DONE", "closed", "MR is closed"
    if state not in {"opened", "open"}:
        return "WAIT", "not_open", f"MR state is {state or 'unknown'}"
    if actionable_pipeline:
        return "ACTION", "pipeline", f"pipeline {pipeline_status}"
    if detailed_merge in GL_GATE_ACTION or merge_status in GL_LEGACY_MERGE_ACTION:
        return "ACTION", "merge_gate", f"merge state: {detailed_merge or merge_status}"
    if draft or detailed_merge == "draft_status":
        # a draft never merges, whatever the gate says: GitLab can still report
        # mergeable from a stale mergeability recompute (right after a title
        # change, say), so draft outranks every DONE path — but not a red
        # pipeline, which stays actionable on a draft like anywhere else
        return "WAIT", "draft", "draft" if draft else "merge gate: draft_status"
    if detailed_merge == "not_open":
        return "WAIT", "not_open", "merge gate: not_open"
    if detailed_merge in GL_GATE_HUMAN:
        # above the unknown-status fallback: an approval/discussion gate is
        # pipeline-independent evidence, and hiding it behind "we cannot read the
        # pipeline" would lose a real blocker
        return "WAIT", "human_gate", f"merge gate: {detailed_merge}"
    if pipeline_head_mismatch:
        return "WAIT", "pipeline_head_mismatch", "head pipeline does not match MR head"
    if not pipeline_observed and not allow_no_pipeline:
        # right after a push or retarget GitLab can report mergeable before it
        # has created the pipeline, and DONE there would report (or merge) ahead
        # of CI. Below every blocker above, above every optimistic outcome below.
        return "WAIT", "no_pipeline_observed", "no pipeline observed"
    if detailed_merge == "mergeable" and pipeline_status in PENDING_STATES:
        # where CI is not a required merge check, GitLab reports mergeable while
        # the pipeline is still running: the merge gate is open but validation is
        # not finished, and "CI running" is never DONE
        return "WAIT", "pipeline_pending", f"pipeline {pipeline_status} (merge gate already mergeable)"
    if pipeline_observed and pipeline_status not in SUCCESS_STATES and pipeline_status not in PENDING_STATES and pipeline_status != "skipped":
        # fail closed: a status in none of the tables (a value GitLab adds later,
        # a literal "unknown", or an identified pipeline with no status at all)
        # is not evidence that CI passed. Unknown blocks OPTIMISTIC outcomes,
        # never negative ones — a mergeable gate may not promote it to DONE and
        # a settling gate may not let the delegate call it delegated, but a
        # known human gate above still reports its own blocker.
        return "WAIT", "unknown", f"unrecognized pipeline status: {pipeline_status or '(empty)'}"
    if detailed_merge == "mergeable":
        # authoritative once CI is neither running nor unrecognized: GitLab
        # itself says this MR can merge right now, whether the pipeline was
        # green, skipped, or — only with the explicit no-pipeline opt-out —
        # never created. A green pipeline on its own never reaches this line.
        return "DONE", "mergeable", "GitLab reports the MR mergeable"
    if detailed_merge in GL_GATE_WAIT:
        return "WAIT", "merge_gate_pending", f"merge gate: {detailed_merge}"
    if pipeline_status in PENDING_STATES:
        return "WAIT", "pipeline_pending", f"pipeline {pipeline_status}"
    if detailed_merge:
        return "WAIT", "unknown", f"unrecognized merge gate: {detailed_merge}"
    # Legacy servers (<15.6) have no detailed_merge_status: can_be_merged only
    # says the branches merge cleanly, not that approvals/CI/policies passed, so
    # a green pipeline plus can_be_merged is still not the positive evidence
    # DONE requires.
    return "WAIT", "unknown", "no actionable failure in one-shot snapshot"


def gitlab_snapshot(selector: str | None, allow_no_pipeline: bool = False) -> dict[str, Any]:
    if selector is not None:
        selector = selector.strip()
        if selector.startswith("-"):
            raise SystemExit("selector must not start with '-'")
    mr_url = parse_gitlab_mr_url(selector) if selector else None
    numeric_iid = bool(selector) and selector.isascii() and selector.isdecimal()
    hostname: str | None = None
    project_hint: str | None = None
    if mr_url is not None:
        hostname, project_path, mr_iid = mr_url
        project_hint = project_path
        api_path = f"projects/{quote(project_path, safe='')}/merge_requests/{mr_iid}"
        cmd = ["glab", "api", "--hostname", hostname, api_path]
        source = f"glab api --hostname {hostname} {api_path}"
    elif numeric_iid:
        cmd = ["glab", "api", f"projects/:fullpath/merge_requests/{selector}"]
        source = f"glab api projects/:fullpath/merge_requests/{selector}"
    else:
        cmd = ["glab", "mr", "view"]
        if selector:
            cmd.append(selector)
        cmd.extend(["--output", "json"])
        source = "glab mr view"
    code, out, err = run(cmd)
    if code != 0:
        raise SystemExit(err or f"{source} failed")

    data = load_json_or_die(out, source)
    if not isinstance(data, dict):
        raise SystemExit(f"Unexpected JSON payload from {source}: expected a JSON object")
    pipeline = first(data, "head_pipeline", "headPipeline", "pipeline") or {}
    if not isinstance(pipeline, dict):
        pipeline = {}

    state = norm(data.get("state"))
    pipeline_status = norm(first(pipeline, "status", "detailedStatus", "detailed_status"))
    detailed_merge = norm(first(data, "detailed_merge_status", "detailedMergeStatus"))
    merge_status = norm(first(data, "merge_status", "mergeStatus"))
    draft = bool(first(data, "draft", "work_in_progress", "workInProgress"))
    pipeline_id = first(pipeline, "id", "iid")
    pipeline_observed = pipeline_id is not None
    mismatch = gitlab_pipeline_head_mismatch(
        data,
        pipeline,
        project=project_hint,
        hostname=hostname,
    )

    conclusion, cause, reason = classify_gitlab(
        state,
        pipeline_status,
        detailed_merge,
        merge_status,
        draft,
        pipeline_observed=pipeline_observed,
        allow_no_pipeline=allow_no_pipeline,
        pipeline_head_mismatch=mismatch,
    )

    # evidence list for the human-readable report; the decision above owns the
    # conclusion, so the pipeline is only listed when the decision actually
    # blamed it — a skipped pipeline on a mergeable MR is a DONE with no blocker,
    # not "pipeline skipped". The raw status stays visible under "ci".
    blockers: list[str] = []
    if cause in {"pipeline", "pipeline_pending"}:
        blockers.append(f"pipeline {pipeline_status}")
    elif cause == "pipeline_head_mismatch":
        blockers.append("head pipeline does not match MR head")
    elif cause == "no_pipeline_observed":
        blockers.append("no pipeline observed")
    if conclusion != "DONE":
        # a DONE MR has no blockers by definition: merged/closed MRs still report
        # detailed_merge_status "not_open" and can carry a stale draft flag, and
        # listing either would contradict the conclusion
        if detailed_merge in GL_GATE_ACTION or merge_status in GL_LEGACY_MERGE_ACTION:
            blockers.append(f"merge state: {detailed_merge or merge_status}")
        elif detailed_merge and detailed_merge != "mergeable":
            blockers.append(f"merge gate: {detailed_merge}")
        if draft:
            blockers.append("draft")

    ci = (
        {"pipeline_id": None, "status": "head_mismatch", "url": None}
        if mismatch
        else {
            "pipeline_id": pipeline_id,
            "status": pipeline_status or "unknown",
            "url": first(pipeline, "web_url", "webUrl"),
        }
    )

    return {
        "provider": "gitlab",
        "conclusion": conclusion,
        "reason": reason,
        "number": first(data, "iid", "id"),
        "title": data.get("title"),
        "state": data.get("state"),
        "url": first(data, "web_url", "webUrl", "url"),
        "source": first(data, "source_branch", "sourceBranch"),
        "head_sha": data.get("sha"),
        "target": first(data, "target_branch", "targetBranch"),
        "merge_state": detailed_merge or merge_status,
        "draft": draft,
        "auto_merge": gitlab_auto_merge_enabled(data),
        "ci": ci,
        "blockers": blockers,
    }


def render_text(snapshot: dict[str, Any]) -> str:
    lines = [
        f"Conclusion: {snapshot['conclusion']}",
        f"Reason: {snapshot['reason']}",
        f"Provider: {snapshot['provider']}",
    ]
    number = snapshot.get("number")
    title = snapshot.get("title")
    if number or title:
        lines.append(f"Target: {('#' + str(number)) if number else ''} {title or ''}".strip())
    if snapshot.get("url"):
        lines.append(f"URL: {snapshot['url']}")
    lines.append(f"State: {snapshot.get('state') or 'unknown'}")
    if snapshot.get("source") or snapshot.get("target"):
        lines.append(f"Branch: {snapshot.get('source') or '?'} -> {snapshot.get('target') or '?'}")
    lines.append(f"Merge gate: {snapshot.get('merge_state') or 'unknown'}")
    ci = snapshot.get("ci") or {}
    lines.append(f"CI: {json.dumps(ci, ensure_ascii=True, sort_keys=True)}")
    blockers = snapshot.get("blockers") or []
    lines.append(f"Blockers: {', '.join(blockers) if blockers else 'none detected'}")
    if snapshot["conclusion"] == "WAIT":
        lines.append("Next: use the attached local watcher if an active goal depends on this WAIT state.")
    lines.append(f"Snapshot: {datetime.now(timezone.utc).isoformat()}")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Take one compact CI/PR/MR status snapshot.")
    parser.add_argument("--provider", choices=["auto", "github", "gitlab"], default="auto")
    parser.add_argument("--selector", help="PR/MR number, URL, or branch selector")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    parser.add_argument(
        "--allow-no-pipeline",
        action="store_true",
        help=(
            "This project runs no CI for the PR/MR: a missing GitLab head pipeline or zero registered "
            "GitHub checks is nothing to wait for. Without it, a mergeable PR/MR with no CI yet is WAIT."
        ),
    )
    args = parser.parse_args()

    provider = args.provider if args.provider != "auto" else detect_provider(args.selector)
    if provider == "unknown":
        raise SystemExit("Could not detect provider from git remote; pass --provider github or --provider gitlab")

    snapshot_fn = github_snapshot if provider == "github" else gitlab_snapshot
    snapshot = snapshot_fn(args.selector, allow_no_pipeline=args.allow_no_pipeline)
    snapshot["snapshot_time_utc"] = datetime.now(timezone.utc).isoformat()
    if args.json:
        print(json.dumps(snapshot, ensure_ascii=True, indent=2, sort_keys=True))
    else:
        print(render_text(snapshot))
    return 0


if __name__ == "__main__":
    sys.exit(main())
