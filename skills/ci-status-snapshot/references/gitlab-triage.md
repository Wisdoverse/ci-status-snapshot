# Triage a GitLab job

Use the target project's checkout. A diagnostic request is read-only. Cancel or retry a job only when authorized. Never retry a whole pipeline or push an empty commit to restart a job.

## Identify the blocker

Reuse the delegate's job list if available. Otherwise set `pipeline_id` to the affected pipeline and fetch relevant metadata. Server-side `scope[]` filtering keeps failing, canceled, and manual jobs on page 1.

```bash
set -o pipefail
glab api "projects/:fullpath/pipelines/$pipeline_id/jobs?per_page=100&scope[]=failed&scope[]=canceled&scope[]=manual" \
    | jq -r '.[] | select(.status=="failed" or .status=="canceled" or .status=="manual")
             | [.id,.name,.stage,.status,.failure_reason,.web_url] | @tsv'
```

For manual jobs, identify the required action and who can take it. For blocking skipped CI, inspect pipeline rules and the merge gate. Neither needs a trace. For a failure or cancellation, set `job` to its ID and read only the useful tail.

```bash
set -o pipefail
glab api "projects/:fullpath/jobs/$job/trace" | tail -n 160
```

- **Quality gate.** Never auto-retry a lint, test, formatting, or type-check finding. Report the failing lines. For an authorized fix, reproduce with the same pinned tool and command, fix locally, and pass that gate before pushing.
- **Infrastructure.** If the runner failed before project scripts ran, identify the executor, checkout, or service startup failure. A clear tool or dependency download timeout can also qualify. Retry only the affected job, at most once. A compiler or linter finding does not qualify.

## Diagnose a suspected stuck job

Only when a running job exceeds its usual duration, check its runner, trace tail, and recent successful durations once. Use the trace command above and set `name` to the job name.

```bash
set -eo pipefail
glab api "projects/:fullpath/jobs/$job" \
    | jq '{status,duration,runner:.runner.description,runner_status:.runner.status,web_url}'
glab api "projects/:fullpath/jobs?per_page=100&scope[]=success" \
    | jq --arg name "$name" '[.[] | select(.name==$name) | {id,duration,created_at,web_url}][:10]'
```

A failed trace read does not prove the trace is empty. Only consider cancellation if the job is still running, recent runs were much shorter, and a successful trace read shows no script output.

## Recover one job

For an authorized stuck-job recovery only, cancel the confirmed stuck job. Check that cancellation succeeded before retrying. Skip cancellation for an already failed infrastructure job.

```bash
glab api -X POST "projects/:fullpath/jobs/${job:?}/cancel"
```

Retry the eligible job once. Preserve the original and replacement IDs and the retry already used across watcher events and context handoffs.

```bash
set -o pipefail
glab api -X POST "projects/:fullpath/jobs/${job:?}/retry" | jq '{id,status,web_url}'
```

Reuse the response or take one [snapshot](../SKILL.md#take-a-snapshot) if needed to establish head, CI, and delegation. A standalone retry can finish with the pending result. For unfinished work, handle lost delegation under [merge-flow.md](merge-flow.md) and resume [the watcher](watch.md) on a pending decision.

If the replacement fails, triage only its failure. Report a repeated infrastructure problem as a blocker. Do not retry again or watch an unchanged failure.
