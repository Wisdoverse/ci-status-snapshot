# ci-status-snapshot

An agent skill for reading CI/PR/MR state cheaply. Coding agents burn tokens re-asking "is CI green yet?" once per model turn; this skill replaces that loop with three stdlib-only Python scripts:

- a one-shot snapshot that classifies a GitHub PR or GitLab MR as `ACTION`, `WAIT`, or `DONE`,
- a silent local watcher that polls without model turns and prints exactly one JSON event when the state actually changes,
- a GitLab auto-merge delegation snapshot that confirms the merge is server-side delegated, or names the blocker — and, with `--enable`, turns auto-merge on under guards.

For a status question, the agent follows [SKILL.md](skills/ci-status-snapshot/SKILL.md) and reports one snapshot. It loads additional instructions only when it needs to [wait for a change](skills/ci-status-snapshot/references/watch.md), [triage GitLab jobs](skills/ci-status-snapshot/references/gitlab-triage.md), or [submit, merge, or inspect delegation](skills/ci-status-snapshot/references/merge-flow.md).

## The contract

| Conclusion | Means | Next move |
| --- | --- | --- |
| `ACTION` | A failed check, manual job, merge conflict, outdated branch, or requested change. | Report the blocker. Fix or retry only within the requested scope. |
| `WAIT` | Checks running, review/approval pending, merge gate still computing, or any state the classifier does not positively recognize. | Do other work; arm the watcher if the goal depends on the result. |
| `DONE` | The request is merged, closed, or open with a positive merge gate and no blocking checks. | Report CI and merge state separately. An open request still needs the authorized merge. |

`DONE` always requires positive evidence — an unknown or unrecognized provider state is `WAIT`, never `DONE`. A green pipeline alone is not `DONE` on GitLab: the merge gate decides — and a still-running pipeline stays `WAIT` even when that gate already says `mergeable`.

Missing CI is `WAIT` on both providers: right after a push GitLab can report `mergeable` before it creates the head pipeline, and GitHub can report `CLEAN` before any check run registers. The snapshot waits (`no pipeline observed` / `no checks reported yet`) and the watcher follows it until CI appears. Projects that run no CI pass `--allow-no-pipeline` to get `DONE` back; a pipeline that exists but reports an empty or unrecognized status stays `WAIT` either way.

## Install

Install the plugin from this repository in Claude Code, Codex, or Antigravity.

### Claude Code

```
/plugin marketplace add Wisdoverse/ci-status-snapshot
```
```
/plugin install ci-status-snapshot@ci-status-snapshot
```

(Send the two `/plugin` commands as separate prompts.)

### Codex

```bash
codex plugin marketplace add https://github.com/Wisdoverse/ci-status-snapshot.git
codex plugin add ci-status-snapshot@ci-status-snapshot
```

Start a new thread afterwards so the skill is picked up. There are no hooks to trust — the plugin ships instructions and three stdlib-only scripts, nothing that runs on its own.

If `marketplace add` reports that `ci-status-snapshot` is already added from a different source, the local Codex registration is stale or was created with another spelling of the same Git URL. Remove only that marketplace entry, then recreate it with the canonical URL:

```bash
codex plugin marketplace remove ci-status-snapshot
codex plugin marketplace add https://github.com/Wisdoverse/ci-status-snapshot.git
codex plugin add ci-status-snapshot@ci-status-snapshot
```

Do not remove the marketplace for other installation errors; inspect the reported error first.

### Antigravity

```bash
agy plugin install https://github.com/Wisdoverse/ci-status-snapshot
```

Without the `agy` CLI, clone or symlink this repository to `~/.gemini/config/plugins/ci-status-snapshot` for all workspaces, or `.agents/plugins/ci-status-snapshot` inside one project.

### Uninstall

| Host | Command |
| --- | --- |
| Claude Code | `/plugin uninstall ci-status-snapshot@ci-status-snapshot` |
| Codex | `codex plugin remove ci-status-snapshot@ci-status-snapshot` |
| Antigravity | `agy plugin uninstall ci-status-snapshot` |

### Manual copy (fallback)

Without the plugin system, copy or symlink the skill directory into the host's skills directory:

```bash
# Codex
ln -s "$PWD/skills/ci-status-snapshot" ~/.codex/skills/ci-status-snapshot
# Claude Code
ln -s "$PWD/skills/ci-status-snapshot" ~/.claude/skills/ci-status-snapshot
# Antigravity
ln -s "$PWD/skills/ci-status-snapshot" ~/.gemini/config/skills/ci-status-snapshot
```

Do not keep a manual copy and the plugin install side by side — the skill would register twice.

## Requirements

- Python 3.11 or newer, standard library only — no `pip install`, no virtualenv.
- `git`, plus the provider CLI you use: [`gh`](https://cli.github.com/) for GitHub, [`glab`](https://gitlab.com/gitlab-org/cli) for GitLab, authenticated.

## Usage

Run the helpers in the checkout you want to inspect. Set `SKILL_DIR` to the installed skill directory. To try the examples in this repository, use `SKILL_DIR="$PWD/skills/ci-status-snapshot"`.

### Read status once

Choose one command. JSON includes the full `head_sha` for the watcher. Numeric GitLab IIDs and MR URLs use one REST request. Branch selectors use `glab mr view`.

```bash
python3 "$SKILL_DIR/scripts/ci_status_snapshot.py" --selector 123 --json
python3 "$SKILL_DIR/scripts/ci_status_snapshot.py" --provider gitlab --selector 396 --json
```

### Wait for a decision

Set `head_sha` from the preceding snapshot. Use `--await-head` right after `git push` to tolerate post-push propagation lag instead of waking on the previous SHA. Omit both head flags when starting without a known head. A pinned selector prevents checkout changes from redirecting the watcher.

```bash
python3 "$SKILL_DIR/scripts/ci_state_watch.py" --provider github --selector 123 --expected-head "${head_sha:?}"
```

The watcher emits one JSON event. Exit 0 means the decision changed or the first read already needs attention. Exit 2 means three consecutive errors by default. Exit 3 means the timeout expired, by default after 7200 seconds. Errors and timeouts can include a stale `last_snapshot`. Existing watchers keep their original code until they exit.

The watcher wakes on a retarget, auto-merge cancellation, or a GitLab head pipeline appearing, starting, or being replaced. Per-job progress and enabling auto-merge stay silent. A green build can also stay silent while approval is pending.

### Inspect GitLab delegation

Read `result` even on exit 0. For example, `delegated_auto_merge` means the provider has enabled auto-merge and the MR is still open.

```bash
python3 "$SKILL_DIR/scripts/ci_merge_delegate.py" --selector 396 --json
```

### Enable GitLab auto-merge

Only run this command for an authorized write. It sends at most one PUT while the current head pipeline is running and postdates the latest target change.

```bash
python3 "$SKILL_DIR/scripts/ci_merge_delegate.py" --selector 396 --enable --json
```

The helper sends both `merge_when_pipeline_succeeds=true` and `auto_merge=true` with the source SHA it reads. A concurrent retarget can still race the write. See [the merge flow](skills/ci-status-snapshot/references/merge-flow.md) for guards, results, and exit codes.

## Tests

No test framework required; each file runs standalone and is also collectible by pytest.

```bash
python3 skills/ci-status-snapshot/scripts/test_ci_status_snapshot.py
python3 skills/ci-status-snapshot/scripts/test_ci_state_watch.py
python3 skills/ci-status-snapshot/scripts/test_ci_merge_delegate.py
python3 skills/ci-status-snapshot/scripts/test_plugin_manifests.py

python3 -m pytest skills/ci-status-snapshot/scripts -q
```

## Limitations

Provider auto-detection checks `/-/merge_requests/` and `/pull/` URLs, `github` or `gitlab` in the `origin` URL, and the `GITLAB_HOST`, `CI_SERVER_HOST`, or `GH_HOST` environment variables. Self-hosted setups that match none of those signals need an explicit `--provider`.

In `ci_status_snapshot.py` and `ci_merge_delegate.py`, MR URL selectors pass `--hostname` to `glab api`. Numeric IID selectors still run against the checkout's GitLab host, so run them from a checkout of that host's project.

GitLab servers older than 15.6 have no `detailed_merge_status`, and the deprecated `merge_status` only proves that the branches merge cleanly. Those MRs never reach `DONE` from a green pipeline. Snapshot again after the merge, or upgrade the server.

## License

Apache-2.0. See [LICENSE](LICENSE).
