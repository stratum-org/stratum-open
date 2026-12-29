# Limits and API use

Numbers you may need when something is slow, cut short or rate limited.

## What Stratum reads and shows

| What | Limit |
| --- | --- |
| Chunks of a diff sent to the model | 3 (`review.max_chunks`) |
| Findings from one model call | 8, and 3 per file |
| Text from your instruction files | 4,000 characters, from up to 5 files |
| Comments on lines | 12 (`review.max_inline_comments`) |
| Workflows and dependency files read in full | 20 a PR: workflows first, then the dependency files with a finding on a dependency. Of the rest, the checks see only the diff |
| Python files read by Bandit | 20 a PR |
| Shell scripts read by ShellCheck | 20 a PR, up to 100,000 characters each |
| A linter's file, with `--read-sarif` | 50 MB |
| Commits read to spot a coding agent | The PR's first 100 |
| PRs in the triage queue | 100 |
| Source files scanned for imports | 20,000 |

What's left out is named in the summary, or counted there.

## How long it waits

| What | Limit |
| --- | --- |
| One model call | 15 minutes, with up to 2 retries when the server is busy or failing |
| Bandit | 15 seconds |
| ShellCheck | 60 seconds |
| `go vet` and staticcheck together | 5 minutes |
| Clippy | 10 minutes |
| The example workflow's job | 90 minutes |

## GitHub API requests

GitHub gives the Action's token 1,000 REST requests an hour in a repo, and a separate 1,000 points for GraphQL.

- **`replay`** makes about 6 requests a PR (5 on 0.3.0).
- **`review.learn_from_history`** makes at most 32 a review with the default look-back.
- **The queue** *(after 0.3.0)* uses about 7 GraphQL points for 100 open PRs and 3 more for every 50 drafts it skips, plus a few REST requests to find and edit the issue. On 0.3.0 it makes one REST request per open PR. It reads up to 100 checks of a PR, and one with more is never listed as [ready to merge](triage.md#ready-to-merge).
- **`triage.agent_prs`** adds one, and **`review.instruction_files`** adds one per file.

If GitHub refuses a request, the review carries on with what it has, and the summary says what's missing.

## On Windows

The pre-commit hook clones this repo, which has a few paths up to 165 characters long. That fits under pre-commit's usual cache folder. If `PRE_COMMIT_HOME` is a long path, turn on `core.longpaths` in git.
