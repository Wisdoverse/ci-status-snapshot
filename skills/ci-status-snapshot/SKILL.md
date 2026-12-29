---
name: ci-status-snapshot
description: Inspect GitHub Checks and GitLab CI, wait silently for PR or MR review, and handle merge or auto-merge requests. Use for status questions, failed or stuck jobs, and complaints about polling. Also use before waiting on CI, review, or merge after a push, even without an explicit request.
---

# CI status snapshot

Run each command from the target checkout and set `SKILL_DIR` to the directory containing this file in that same shell call, or inline the path, since shell state may not persist across tool calls. In two-phase plan and execute runtimes such as Antigravity, run read-only snapshots directly during planning and hand writes or active watcher workflows to execution.

## Choose the task

- **Status now.** Take one snapshot and report it, even on `WAIT`. A status question authorizes no retry, push, merge, or ongoing watch.
- **Submit, merge, or inspect delegation.** Read [merge-flow.md](references/merge-flow.md) first. For GitLab merge decisions, use the delegate instead of the status snapshot.
- **Continue an active task.** Reuse a sufficient snapshot or mutation response. Read [watch.md](references/watch.md) before launching or resuming the watcher and when handling its exit. Use `event.current` immediately. Treat `last_snapshot` as stale. Keep the task active while it depends on the result.

When `pstack` is active in `poteto-mode`, let its `watch-pr`, `babysit`, and `shipping` workflows handle GitHub PRs and stacks, and use `ci-status-snapshot` for GitLab MRs or standalone one-shot snapshots.

Only the attached `ci_state_watch.py` may poll. Never loop through model turns, sleeps, streaming CLI watches, reminders, scheduled turns, or polling subagents. Use one helper per decision. Read again only after a push, retry, cancellation, auto-merge change, watcher event, explicit refresh request, or when a write needs fresh head verification.

## Take a snapshot

For a standalone GitLab pipeline, use `glab api "projects/:fullpath/pipelines/$pipeline_id"` or `glab ci list --ref "$branch" --per-page 5` for a branch. A pipeline by itself cannot establish MR status.

For a PR or MR, set `selector` to the number, URL, or branch. Omit `--selector` only for the current branch. Prefer a numeric GitLab IID for one REST read.

```bash
python3 "$SKILL_DIR/scripts/ci_status_snapshot.py" --selector "${selector:?}" --json
```

JSON includes `head_sha` and `auto_merge` for handoff. Set `--provider github` or `--provider gitlab` if matching those names in the origin URL is unreliable.

If the helper cannot run, use one targeted read. Check the installed CLI's `--help` once if flags differ.

- For a GitHub PR, use `gh pr view "$selector" --json number,state,url,headRefOid,baseRefName,isDraft,reviewDecision,mergeStateStatus,autoMergeRequest,statusCheckRollup`. For checks alone, use `gh pr checks "$selector"`.
- For a GitLab MR, use `glab mr view "$selector" --output json`.

## Act on the result

Read `conclusion`, `reason`, `state`, and `ci` separately. The snapshot exits zero for all three conclusions.

| Conclusion | What to do |
| --- | --- |
| `ACTION` | Identify the failed check, cancellation, manual job, conflict, requested changes, or required branch update. Resolve only within scope. Do not watch an unchanged blocker. |
| `WAIT` | CI, review, approval, draft status, or a merge gate is pending or unknown. If later state matters, use the attached watcher. Prefer authorized provider auto-merge for a merge request. |
| `DONE` | Check whether the provider reports merged, closed, or still open and mergeable. Closed without merge does not fulfill a merge request. An open request still needs the authorized merge. |

For an open request, green CI alone is insufficient. Require GitHub `CLEAN` or `HAS_HOOKS`, or GitLab `detailed_merge_status=mergeable`. Pending, missing, or unknown CI keeps an otherwise ready request at `WAIT`. Use `--allow-no-pipeline` consistently across helpers only when this project runs no CI for this change. It cannot turn an unknown pipeline status into success.

GitHub skipped and neutral checks do not block. A skipped GitLab pipeline needs triage only when the gate is `ci_must_pass` or the detailed gate is absent. Never describe a skip, an empty check list, or a merge as proof that tests passed.

Before investigating failed, canceled, manual, blocking skipped, or suspected stuck GitLab jobs, read [gitlab-triage.md](references/gitlab-triage.md). Fetch only relevant metadata and short failure traces. Skip traces for successful, skipped, pending, or normally running jobs.

Report the conclusion, current CI and merge evidence, action taken, and next step in the user's language. For Chinese use 结论、当前状态、处理、下一步.
