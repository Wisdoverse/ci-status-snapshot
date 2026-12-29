#!/usr/bin/env python3
"""Silently watch PR/MR state and emit one JSON event when it changes."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from ci_status_snapshot import FAIL_STATES, SUCCESS_STATES, detect_provider, github_snapshot, gitlab_snapshot


def take_snapshot(provider: str, selector: str, allow_no_pipeline: bool = False) -> dict[str, Any]:
    # called on every poll with the CLI's setting: the opt-out is never
    # inferred from, or frozen at, the first snapshot
    if provider == "auto":
        try:
            resolved = detect_provider(selector)
        except TypeError:
            resolved = detect_provider()
    else:
        resolved = provider
    if resolved == "unknown":
        raise RuntimeError("Could not detect provider; pass --provider github or --provider gitlab")
    snapshot_fn = github_snapshot if resolved == "github" else gitlab_snapshot
    return snapshot_fn(selector, allow_no_pipeline=allow_no_pipeline)


# Merge-gate values that describe the MACHINE still working, not a decision
# anyone made: GitLab's detailed_merge_status while pipelines/approval sync
# churn, and GitHub's transient UNKNOWN. A busy repository flaps between these
# every time its target branch moves — six merges produced nine such wake-ups
# in one observed session, each burning the model turn this watcher exists to
# save. They are folded into the last SOLID gate value for fingerprinting, so
# flapping among them is silence while a real gate move (approval landing,
# BLOCKED -> CLEAN, conflicts) still wakes.
TRANSIENT_MERGE_STATES = frozenset({
    "checking",
    "ci_must_pass",
    "ci_still_running",
    "approvals_syncing",
    "unchecked",
    "preparing",
    "unknown",
    "",
})


def is_transient_merge_state(value: Any) -> bool:
    return value is None or (isinstance(value, str) and value.lower() in TRANSIENT_MERGE_STATES)


# GitLab head-pipeline statuses that count as `started`: running, or already
# finished. How a pipeline finished is the conclusion's job: failure wakes as
# ACTION, success with a mergeable gate as DONE, and a merge by auto-merge as
# merged. The one transition left silent, success while a human gate
# (approval) still blocks, leaves the agent nothing to do (--enable needs a
# running pipeline); the approval itself wakes through the merge gate.
STARTED_PIPELINE_STATES = frozenset({"running", "canceling", "manual", "skipped"}) | FAIL_STATES | SUCCESS_STATES


def pipeline_phase(snapshot: dict[str, Any]) -> list[Any] | None:
    """Coarse GitLab head-pipeline phase plus its id; None for GitHub snapshots.

    absent (no pipeline id) -> present (id, not started yet) -> started
    (running or finished). A pipeline appearing, starting or being replaced by a new id is
    decision-relevant (it is when --enable becomes possible); per-job progress
    and created -> pending churn inside `present` are not.
    """
    ci = snapshot.get("ci")
    if not isinstance(ci, dict) or "pipeline_id" not in ci:
        return None
    pipeline_id = ci.get("pipeline_id")
    if pipeline_id in (None, ""):
        return ["absent", None]
    status = str(ci.get("status") or "").strip().lower()
    return ["started" if status in STARTED_PIPELINE_STATES else "present", pipeline_id]


def fingerprint(snapshot: dict[str, Any], solid_merge_state: Any) -> str:
    # Only decision-relevant fields: conclusion flips (WAIT->ACTION/DONE), a new
    # push, a retarget, the GitLab head pipeline appearing/starting/being
    # replaced, human gates moving (review decision on GitHub — GitLab surfaces
    # approvals via merge_state — draft toggle, merge gate). Per-check progress
    # (ci counts, pending_checks) is deliberately excluded — waking the agent on
    # every completed check degrades into slow polling — and so are transient
    # merge-gate states, which carry the last solid value instead (see
    # TRANSIENT_MERGE_STATES). auto_merge is not here either: watch() tracks it
    # separately so that only its cancellation wakes.
    raw_head = snapshot.get("head_sha")
    normalized_head = raw_head.strip().lower() if isinstance(raw_head, str) else raw_head
    stable = {
        "provider": snapshot.get("provider"),
        "number": snapshot.get("number"),
        "conclusion": snapshot.get("conclusion"),
        "state": snapshot.get("state"),
        "head_sha": normalized_head,
        "target": snapshot.get("target"),
        "pipeline": pipeline_phase(snapshot),
        "review": snapshot.get("review"),
        "merge_state": solid_merge_state,
        "draft": snapshot.get("draft"),
    }
    return json.dumps(stable, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def watch(
    snapshot_fn: Callable[[], dict[str, Any]],
    interval_seconds: float,
    error_threshold: int,
    timeout_seconds: float,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
    expected_head: str | None = None,
    await_head: str | None = None,
    await_head_seconds: float = 30.0,
) -> tuple[dict[str, Any], int]:
    if expected_head is not None and await_head is not None:
        raise ValueError("expected_head and await_head are mutually exclusive")
    started = monotonic_fn()
    baseline: str | None = None
    solid_merge_state: Any = None
    # last observed auto-merge value. Turning it on is the delegation the agent
    # itself asked for, so it is silent; turning it off (someone cancelled it,
    # or GitLab dropped it after a push) is a decision the agent must see
    auto_merge_on: bool | None = None
    errors = 0
    total_errors = 0
    last_error = ""
    last_snapshot: dict[str, Any] | None = None

    while True:
        try:
            current = dict(snapshot_fn())
            current["snapshot_time_utc"] = datetime.now(timezone.utc).isoformat()
            if (expected_head is not None or await_head is not None) and not str(current.get("head_sha") or "").strip():
                raise RuntimeError("snapshot has no head SHA to verify the watcher handoff")
            last_snapshot = current
            errors = 0
            last_error = ""
            if (
                baseline is None
                and await_head is not None
                and str(current["head_sha"]).strip().lower() != await_head.strip().lower()
            ):
                pass
            else:
                if not is_transient_merge_state(current.get("merge_state")):
                    solid_merge_state = current.get("merge_state")
                current_fingerprint = fingerprint(current, solid_merge_state)
                observed_auto_merge = current.get("auto_merge")
                auto_merge_cancelled = auto_merge_on is True and observed_auto_merge is not None and not observed_auto_merge
                if observed_auto_merge is not None:
                    auto_merge_on = bool(observed_auto_merge)
                if baseline is None:
                    # WAIT can remain WAIT while a push replaces the reviewed head
                    # between the caller's snapshot and our first read. Do not
                    # silently adopt that new head as the baseline.
                    if (
                        expected_head is not None
                        and str(current["head_sha"]).strip().lower() != expected_head.strip().lower()
                    ):
                        return {"event": "change", "initial": True, "reason": "head_changed",
                                "expected_head": expected_head, "current": current}, 0
                    # Guard against the snapshot->arm race: if state already left
                    # WAIT before the watcher started, report it now instead of
                    # silently baselining a terminal state and burning the full
                    # timeout (or hanging forever with --timeout-seconds 0).
                    if current.get("conclusion") != "WAIT":
                        return {"event": "change", "initial": True, "current": current}, 0
                    baseline = current_fingerprint
                elif current_fingerprint != baseline or auto_merge_cancelled:
                    return {"event": "change", "current": current}, 0
        # broad on purpose: the notify contract is exactly one JSON event, so
        # any per-poll failure (OSError from subprocess, TypeError on odd CLI
        # JSON, SystemExit from the snapshot helpers) must be counted and
        # emitted, never allowed to crash the process with an empty stdout
        except (Exception, SystemExit) as exc:
            errors += 1
            total_errors += 1
            last_error = str(exc)
            if errors >= error_threshold:
                return {"event": "error", "consecutive_errors": errors, "total_errors": total_errors,
                        "error": last_error, "last_snapshot": last_snapshot}, 2

        elapsed = monotonic_fn() - started
        if baseline is None and await_head is not None:
            grace = min(await_head_seconds, timeout_seconds) if timeout_seconds > 0 else await_head_seconds
            if elapsed >= grace:
                if timeout_seconds > 0 and elapsed >= timeout_seconds:
                    return {"event": "timeout", "elapsed_seconds": round(elapsed, 3), "total_errors": total_errors,
                            "last_error": last_error, "last_snapshot": last_snapshot}, 3
                if last_snapshot is not None:
                    return {"event": "change", "initial": True, "reason": "head_not_observed",
                            "await_head": await_head, "current": last_snapshot}, 0
                return {"event": "error", "consecutive_errors": errors, "total_errors": total_errors,
                        "error": last_error or "await-head grace window expired without a snapshot",
                        "last_snapshot": None}, 2
            sleep_fn(min(interval_seconds, grace - elapsed))
            continue
        if timeout_seconds > 0:
            if elapsed >= timeout_seconds:
                return {"event": "timeout", "elapsed_seconds": round(elapsed, 3), "total_errors": total_errors,
                        "last_error": last_error, "last_snapshot": last_snapshot}, 3
            sleep_fn(min(interval_seconds, timeout_seconds - elapsed))
        else:
            sleep_fn(interval_seconds)


def _validate_sha(value: str, label: str, parser: argparse.ArgumentParser) -> str:
    normalized = value.lower()
    if len(normalized) not in {40, 64} or any(c not in "0123456789abcdef" for c in normalized):
        parser.error(f"{label} must be a full 40- or 64-character hexadecimal SHA")
    return normalized


def main() -> int:
    parser = argparse.ArgumentParser(description="Watch CI outside model turns and emit one state event.")
    parser.add_argument("--provider", choices=["auto", "github", "gitlab"], default="auto")
    # required on purpose: without it gh/glab resolve "the PR of the current
    # branch" on every poll, so any checkout during the watcher's (up to 2h)
    # life silently retargets the watch at a different PR/MR
    parser.add_argument("--selector", required=True, help="PR/MR number, URL, or branch selector")
    head_group = parser.add_mutually_exclusive_group()
    head_group.add_argument("--expected-head", help="Full head SHA from the caller's snapshot; detects a push before the first read")
    head_group.add_argument(
        "--await-head",
        help="Full head SHA just pushed; wait up to --await-head-seconds for it to appear before baselining",
    )
    parser.add_argument(
        "--await-head-seconds",
        type=float,
        default=30.0,
        help="Grace window in seconds for --await-head to propagate",
    )
    parser.add_argument("--interval-seconds", type=float, default=30.0)
    parser.add_argument("--error-threshold", type=int, default=3)
    parser.add_argument("--timeout-seconds", type=float, default=7200.0, help="backstop against orphan processes; 0 waits indefinitely")
    parser.add_argument(
        "--allow-no-pipeline",
        action="store_true",
        help=(
            "This project runs no CI for the PR/MR: a missing GitLab head pipeline or zero registered "
            "GitHub checks is nothing to wait for. Without it, a mergeable PR/MR with no CI yet is WAIT."
        ),
    )
    args = parser.parse_args()
    args.selector = args.selector.strip()
    if not args.selector or args.selector.startswith("-"):
        parser.error("selector must be non-empty and must not start with '-'")
    if args.expected_head is not None:
        args.expected_head = _validate_sha(args.expected_head, "expected head", parser)
    if args.await_head is not None:
        args.await_head = _validate_sha(args.await_head, "await head", parser)
    if not (math.isfinite(args.interval_seconds) and math.isfinite(args.timeout_seconds)):
        parser.error("interval and timeout must be finite numbers")
    if not math.isfinite(args.await_head_seconds) or args.await_head_seconds <= 0 or args.await_head_seconds > 86400:
        parser.error("await-head-seconds must be a finite number in (0, 86400]")
    # upper bounds keep time.sleep from raising OverflowError (~9.2e9s limit)
    if args.interval_seconds < 1 or args.interval_seconds > 86400 or args.error_threshold <= 0:
        parser.error("interval must be 1-86400 seconds; error threshold must be positive")
    if args.timeout_seconds < 0 or args.timeout_seconds > 31_536_000:
        parser.error("timeout must be 0-31536000 seconds (0 waits indefinitely)")

    event, exit_code = watch(
        lambda: take_snapshot(args.provider, args.selector, args.allow_no_pipeline),
        args.interval_seconds,
        args.error_threshold,
        args.timeout_seconds,
        expected_head=args.expected_head,
        await_head=args.await_head,
        await_head_seconds=args.await_head_seconds,
    )
    # Errors before the first successful read still need an unambiguous target.
    # last_snapshot on error/timeout is context, never a fresh status claim.
    watch_meta: dict[str, Any] = {
        "provider": args.provider,
        "selector": args.selector,
        "expected_head": args.expected_head,
        "allow_no_pipeline": args.allow_no_pipeline,
        "cwd": os.getcwd(),
    }
    if args.await_head is not None:
        watch_meta["await_head"] = args.await_head
    event["watch"] = watch_meta
    event["event_time_utc"] = datetime.now(timezone.utc).isoformat()
    print(json.dumps(event, ensure_ascii=True, sort_keys=True))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
