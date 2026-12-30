# Submit, merge, or inspect delegation

Separate the requested outcome from the provider's state. Submission ends when the remote PR or MR exists. Inspection is read-only. A request to enable auto-merge ends at confirmed delegation. A request to ensure a merge needs provider evidence of the merge.

## Choose the next action

1. Confirm the repository, request, head, target, and authorization. Process dependent requests in order. Refresh siblings only if a base change affects them.
2. Reuse fresh evidence. Otherwise take one [GitHub snapshot](../SKILL.md#take-a-snapshot) or use the GitLab delegate below. After a push, verify the new head before continuing.
3. For a failed gate, diagnose the relevant check. For GitLab use [gitlab-triage.md](gitlab-triage.md). When a fix is in scope, reproduce and pass the failed gate locally before pushing. Amend only when requested by the workflow. Use `git push --force-with-lease` only for an authorized rewrite of that branch.
4. Prefer provider auto-merge when policy and permissions allow. On GitLab use [guarded enablement](#enable-gitlab-auto-merge). If the user requires CI to pass first, delegate only when the server enforces those checks. Otherwise wait for positive CI evidence before merging. Never override a cancellation without authorization.
5. For a pending outcome, follow [watch.md](watch.md). Reassess the authorized head and target on change. Never restart against unchanged `ACTION` or `DONE`. If auto-merge is already enabled on an open, mergeable request, check for a queue or provider blocker before another write. Report unresolved delegation separately from a confirmed merge.
6. For an authorized merge of a ready request, use the project's merge strategy and match the verified source SHA. Set `number` to the PR number or MR IID and `head` to the full SHA. GitHub supports `gh pr merge "${number:?}" --match-head-commit "${head:?}"` with `--auto` for delegation. For immediate GitLab merge use `glab mr merge "${number:?}" --sha "${head:?}" --auto-merge=false --yes`. Respect review gates and queues. Confirm the result from the response or one fresh read.

Report merged or closed state separately from CI, including pending or failed validation after a merge. For authorized cleanup, verify the exact merged source head, integration ancestry or reviewed squash equivalence, clean owned worktree, and absence of open dependents. Fast-forward the actual integration checkout only when safe. Preserve unrelated changes and closed-unmerged work.

## Inspect GitLab delegation

Set `selector` to an MR IID or URL. An MR URL selector passes `--hostname <host>` to `glab api`. A numeric IID selector uses the checkout's remote host. Use `--project` or `CI_PROJECT_ID` to select the project on that host. Check `CI_PROJECT_ID` if you omit `--project`, because `CI_PROJECT_ID` overrides the remote path for a numeric IID.

```bash
python3 "$SKILL_DIR/scripts/ci_merge_delegate.py" --selector "$selector" --json
```

Read `result`, `state`, `sha`, `merge_status`, `auto_merge`, and `pipeline_status`. The delegate exits without waiting. Do not follow it with a second status helper on unchanged state. For Merged Results (`refs/merge-requests/<iid>/merge`) and Merge Train (`refs/merge-requests/<iid>/train`) pipelines whose `head_pipeline.sha` is a synthetic merge commit, both the snapshot and delegate accept the pipeline when `source_sha` matches `mr.sha` or when that commit's `parent_ids[1:]` contains `mr.sha`, and fail closed otherwise. On an unmatched SHA, read-only mode reports `no_pipeline_observed`, and `--enable` returns `enable_refused` with reason `pipeline_head_mismatch`.

| Result | Exit | Next decision |
| --- | --- | --- |
| `merged` | 0 | Report the merge and the observed pipeline status. |
| `delegated_auto_merge` | 0 | Delegation is active. Only watch if a later outcome is required and the request is still waiting. |
| `waiting`, `no_pipeline_observed` | 0 | Check draft, gate, and pipeline evidence. Missing CI can still appear after a push. |
| `pipeline_<status>` | 2 | Triage failed, canceled, manual, or blocking skipped CI. Reuse `failed_jobs` (which traverses parent-child bridges when direct `/jobs` is empty). A `failed_jobs_error` means the list is unavailable. |
| `closed_unmerged` | 3 | Report that no merge occurred. |
| `merge_blocked` | 3 | Inspect `merge_status` and `auto_merge` separately. A conflict or requested change needs action. A pending approval such as `not_approved` can still arrive while watching. |
| `pipeline_success_unmerged`, `pipeline_skipped_mergeable`, `mergeable_unmerged` | 3 | The MR remains open. Check the user's CI condition before an authorized merge. The last result requires the explicit no-CI exception. |
| `api_error` | 4 | Diagnose `last_error`. Do not infer the remote outcome from an API failure. |

If the helper is unavailable, take one read with the numeric MR IID. Legacy `merge_status` without `detailed_merge_status` cannot establish readiness.

```bash
set -o pipefail
glab api "projects/:fullpath/merge_requests/$number" \
    | jq '{state,sha,target_branch,draft,detailed_merge_status,merge_status,
           merge_when_pipeline_succeeds,auto_merge,auto_merge_enabled,
           head_pipeline:(.head_pipeline | {id,sha,status}),web_url}'
```

## Enable GitLab auto-merge

Use this write only for an authorized merge or delegation. Never send a hand-written merge PUT. The helper protects the head it reads when invoked. It cannot pin a previously approved SHA or prevent a concurrent retarget. If authorization is limited to a specific revision, use a merge operation that enforces that constraint.

```bash
python3 "$SKILL_DIR/scripts/ci_merge_delegate.py" --selector "$selector" --enable --json
```

The helper checks the following before writing.

- The MR is open and ready for review. Its identified pipeline is `running`, has a creation time, and matches the source SHA (directly, via `source_sha`, or via a verified `/merge` or `/train` merge commit parent). The detailed gate must be mergeable or self-clearing. `--allow-no-pipeline` cannot bypass this check.
- The pipeline must postdate the latest manual or automatic target change. The helper reads the newest 100 notes once. A full page without a retarget, incomplete history, or unreadable comparison prevents the write.
- If auto-merge is already enabled, the helper returns `delegated_auto_merge`. Otherwise it sends at most one PUT with the SHA and both `merge_when_pipeline_succeeds=true` and `auto_merge=true`. A bare PUT can merge immediately. Only when GitLab rejects that PUT because Merge Trains are required does the helper issue one guarded fallback `POST projects/<project>/merge_trains/merge_requests/<mr>` with `when_pipeline_succeeds=true` and `sha=<head>` (`train_post_attempted=true`).

After a write, one MR read determines the outcome. Inspect `put_attempted`, `train_post_attempted`, `put_error`, and `reason` when present. Never blindly retry a write, including after `api_error`.

| Result | Exit | What happened |
| --- | --- | --- |
| `merged` | 0 | The same head and target merged and the same pipeline succeeded. |
| `delegated_auto_merge` | 0 | Auto-merge is on for the checked head and target. Apply the requested stopping condition above. |
| `pipeline_<status>` | 2 | CI requires triage. Check `put_attempted` for whether a PUT ran before CI reached that state. |
| `enable_refused` | 3 | No PUT occurred. For `no_pipeline_observed` or a queued `pipeline_not_running`, watch if needed. For a finished pipeline, check readiness. Resolve other preconditions before trying again. |
| `merged_before_ci` | 3 | The MR merged without proof of the same successful pipeline, head, and target. Check for `head_changed` or `target_changed`. |
| `enable_not_confirmed` | 3 | The request changed or auto-merge was off on re-read. Reassess the reported state before acting. |
| `api_error` | 4 | A read failed or the PUT failed without confirmed delegation. A failed confirmation read can leave the write outcome unknown. |
