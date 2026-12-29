# Wait for a PR or MR change

Use the attached watcher only while the task needs a later result. A request to confirm delegation can finish once the provider confirms it. A request to ensure a merge remains active.

## Attach or resume

1. Retain the checkout, provider, PR or MR number, head, target branch, delegation state, and tool handle across handoffs. Reuse a live watcher for the same repository, request, and head. Confirm it exited before replacing it.
2. Check how the runtime delivers results before launch. Use an attached invocation that can last for the intended wait. Never detach with `nohup`, `&`, or a separate terminal. If the runtime cannot deliver or retrieve the result, report the limitation and retain the unfinished target and head.
3. Set `provider` to `github` or `gitlab`. Pin `number` to the PR number or MR IID in this checkout. Pass the full snapshot `head_sha`, delegate `sha`, or pushed commit SHA as `head`. Use `--expected-head "$head"` for a handoff from a prior snapshot of that head. The watcher wakes immediately if the remote head already moved. Use `--await-head "$head"` right after `git push` of `$head`. The watcher waits up to `--await-head-seconds` for the remote PR or MR to show the new SHA instead of waking early on the previous head. The default grace window is 30 seconds. If the head never arrives before the grace window ends, the watcher emits `reason: "head_not_observed"`. The `--expected-head` and `--await-head` flags are mutually exclusive. Omit both flags only without a prior snapshot or pushed head. Carry over any justified `--allow-no-pipeline`.

```bash
# Handoff from a prior snapshot
python3 "$SKILL_DIR/scripts/ci_state_watch.py" \
    --provider "$provider" --selector "${number:?}" --expected-head "$head"

# Watch right after git push
python3 "$SKILL_DIR/scripts/ci_state_watch.py" \
    --provider "$provider" --selector "${number:?}" --await-head "$head"
```

Keep the default 30-second interval and 7200-second timeout unless the task needs a different budget. Only `--timeout-seconds 0` disables the limit. Use it only with guaranteed cleanup.

Inspect the launch result immediately. A completed event needs handling, even on exit zero. Report an armed watcher only for a live handle with a working result path. Continue independent work while it runs, and never collect a completed handle twice or promise a wake-up the runtime cannot deliver.

Each runtime uses its own native tool to reach the same result. An immediate `initial` event returns in the launch turn, a pending `WAIT` runs at zero model-turn cost, and the single exit JSON wakes or returns once.

| Runtime | Launch | Collect single exit event | Stop before replacing |
| --- | --- | --- | --- |
| Antigravity | `run_command` with `IsDaemon: false`, `WaitMsBeforeAsync: 5000`, and `NotificationTimeoutSeconds` omitted so only process exit notifies. An `initial` event returns in the same turn; a `WAIT` baseline backgrounds as a task. | End the turn once independent work finishes. Antigravity wakes the session automatically with the exit code and JSON stdout when the task exits. Never poll `manage_task` or `schedule`. | `manage_task` with `Action: "kill"` on the retained `TaskId`, then confirm exit. |
| Claude Code | `Bash` with `run_in_background: true`. Check immediate output in case the watcher exited during startup. | Continue independent work or end the turn and consume the background task completion notification once. Never loop `sleep` or `/loop`. | `TaskStop` on the retained background task handle before starting a new watcher. |
| Codex | Interactive `exec_command` with a short `yield_time_ms` so an `initial` event returns at once while a `WAIT` baseline returns a `session_id`. | Collect that same `session_id` with blocking `write_stdin` using empty `chars` and a large `yield_time_ms` inside the active turn or active `create_goal` run. One-shot `codex exec` cannot wake after turn end, so wait only within the turn budget or report the limit. | Send Ctrl-C via `write_stdin` or close the session handle and confirm exit. |
| Other runtimes | Attached tool call with a documented completion notification or blocking handle retrieval covering the wait budget. | Consume the single completion notification or blocking wait tool once, avoiding rapid empty reads. If neither exists, report the limitation instead of arming. | Use the runtime's documented stop tool and confirm exit. |

## Handle the single exit event

Retire the completed handle. For `change`, use `current` as the fresh snapshot. Compare head, target, and delegation with the handoff before acting, including on an `initial` event. A matching SHA alone cannot establish that the target or delegation stayed the same.

| Event | Decision |
| --- | --- |
| `change` (exit 0) | Apply [the snapshot decision](../SKILL.md#act-on-the-result) to `current`. Handle `ACTION` now. On `DONE`, verify the requested outcome. On `WAIT`, handle the changed state before arming one replacement for the resulting head if still needed. |
| `error` (exit 2 by default after three consecutive errors), missing or invalid JSON | Use `watch` or the retained target. Diagnose the monitoring failure once. Resume only after resolving it, otherwise report the blocker. |
| `timeout` (exit 3) | Take one bounded diagnostic read. Extend with a finite watch only if expected duration or progress and remaining task budget justify it. Another `WAIT` alone never justifies a restart loop. |

On error or timeout, `last_snapshot` is stale context. Neither event establishes CI failure. Never re-enable explicitly canceled auto-merge without authorization. Reassess merge intent after any head or target change under [merge-flow.md](merge-flow.md).

The first read emits immediately on a different expected head or a non-`WAIT` conclusion. Otherwise it establishes the baseline. Later changes to the conclusion, head, target, request state, review, draft, or stable merge gate wake the watcher. So do observed auto-merge cancellation and a GitLab head pipeline appearing, starting, or being replaced.

Enabling auto-merge, per-job progress, and transient gate changes stay silent. A green build can stay silent behind a pending approval. This watcher tracks PR or MR decisions and cannot guarantee notification of CI completion alone.
