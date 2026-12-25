# Wait for a PR or MR change

Use the attached watcher only while the task needs a later result. A request to confirm delegation can finish once the provider confirms it. A request to ensure a merge remains active.

## Attach or resume

1. Retain the checkout, provider, PR or MR number, head, target branch, delegation state, and tool handle across handoffs. Reuse a live watcher for the same repository, request, and head. Confirm it exited before replacing it.
2. Check how the runtime delivers results before launch. Use an attached invocation that can last for the intended wait. Never detach with `nohup`, `&`, or a separate terminal. If the runtime cannot deliver or retrieve the result, report the limitation and retain the unfinished target and head.
3. Set `provider` to `github` or `gitlab`. Pin `number` to the PR number or MR IID in this checkout. Pass the full snapshot `head_sha` or delegate `sha` as `head`. Omit `--expected-head` only without a prior snapshot. Carry over any justified `--allow-no-pipeline`.

```bash
python3 "$SKILL_DIR/scripts/ci_state_watch.py" \
    --provider "$provider" --selector "${number:?}" --expected-head "$head"
```

Keep the default 30-second interval and 7200-second timeout unless the task needs a different budget. Only `--timeout-seconds 0` disables the limit. Use it only with guaranteed cleanup.

Inspect the launch result immediately. A completed event needs handling, even on exit zero. Report an armed watcher only for a live handle with a working result path. Continue independent work while it runs.

- If the runtime guarantees completion notification, consume it once. Claude Code's background Bash can provide this when supported.
- If the runtime returns a session or cell, collect that same handle with its result tool, such as `write_stdin` or `wait`. Prefer blocking retrieval inside one attached invocation. Avoid rapid empty reads. Never collect a completed handle twice or promise a wake-up the runtime cannot deliver.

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
