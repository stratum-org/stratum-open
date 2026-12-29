# Stratum Open on GitLab

Stratum reviews merge requests from a GitLab CI job, on gitlab.com or a
self-hosted GitLab. It's the same review as on GitHub (the same checks, model
passes, summary and triage), posted the GitLab way.

## Set it up

1. Create a **project access token** (Settings > Access tokens) with the
   **Developer** role and the **api** scope, and an expiry date. Stratum posts as
   the token's bot user. A group access token works too.
2. Add it as a CI/CD variable named `STRATUM_GITLAB_TOKEN` (Settings > CI/CD >
   Variables), with **Masked and hidden** set. Read [the safety section](#what-a-token-in-ci-means-on-gitlab)
   before you decide whether to protect it.
3. Add the job in [examples/gitlab-ci.yml](../examples/gitlab-ci.yml) to your
   `.gitlab-ci.yml`. It runs Ollama in the job with `qwen2.5-coder:7b`, as the
   GitHub Action does. To use your own model server, drop the Ollama lines and
   set `review.endpoint` in `.stratum/policy.yml`. For [a hosted model](models.md#a-hosted-model),
   drop them too, and add its key as a masked CI/CD variable named `STRATUM_MODEL_API_KEY`.
4. Optional: turn on **Auto-cancel redundant pipelines** (Settings > CI/CD >
   General pipelines), so a new push cancels the review of the old one.

The job needs `CI_JOB_TOKEN` only to clone your default branch for history. It
can't post the review: GitLab doesn't let a job token write MR notes. With
`CI_JOB_TOKEN` in `STRATUM_GITLAB_TOKEN`, or a token that can only read
(`read_api`), the job fails and says what's needed *(after 0.3.0)*.

Variables Stratum reads:

| Variable | Set by | What it's for |
| --- | --- | --- |
| `CI_MERGE_REQUEST_IID`, `CI_MERGE_REQUEST_PROJECT_ID`, `CI_API_V4_URL` | GitLab | Which MR, in which project, on which GitLab. A self-hosted instance's API URL comes from here. |
| `CI_PIPELINE_ID`, `CI_JOB_URL`, `CI_JOB_NAME` | GitLab | The commit status goes in this pipeline and links to this job; this job doesn't count as CI for triage. |
| `STRATUM_GITLAB_TOKEN` | you | The token Stratum posts with. |
| `STRATUM_CHECKOUT` | the example | A clone of the default branch with history. |
| `STRATUM_GITLAB_STATUS` | you, optional | `off` posts no commit status. |
| `STRATUM_GITLAB_API` | you, optional | Another API URL than the job's. |
| `STRATUM_BOT_LOGIN` | you, optional | The token user's username, which saves one call. |
| `STRATUM_MODEL_ENDPOINT`, `STRATUM_MODEL_NAME`, `STRATUM_MODEL_API_KEY`, `STRATUM_CONTEXT_TOKENS` | the example, or you | The model, as for the Action. `STRATUM_MODEL_ENDPOINT: "off"` runs the checks only; quote it, since GitLab reads an unquoted `off` as a boolean. |

`stratum-open gitlab --dry-run` prints the review instead of posting it.

## What it posts

- **A summary note** on the MR, edited in place on later pipelines. As on
  GitHub, it carries the hidden state of the last review, read back only from
  a note the token's user wrote, so the next push reviews only what changed.
- **Diff threads** on the lines, with a suggestion you can apply from GitLab
  (` ```suggestion:-N+0 `, N being the lines above the commented one that it
  replaces). A finding on several lines sits on its last line, and its
  suggestion covers them all.
- **Threads closed when the code changes.** The comment is struck through with
  the reason, and the thread is resolved.
- **A commit status** named like the check run (`Stratum`, or your
  `review.check_name`), in the MR's pipeline: `failed` where GitHub's check
  fails (a critical finding, by default), `success` otherwise, since GitLab has
  no neutral.
- **One triage label**, when your policy turns labels on, as on GitHub.

## What a token in CI means on GitLab

**What's the same.** Stratum never runs the MR's code. The job checks out
nothing of the MR (`GIT_STRATEGY: none`) and reads it only through the API.
The rules come from `.stratum/policy.yml` on the default branch, never from the
MR, and the history from a clone of the default branch.

**What's different.** On GitHub, `pull_request_target` runs the workflow as it
is on the default branch, so a PR can't change the job that holds the token.
On GitLab, an MR's pipeline runs the `.gitlab-ci.yml` of the MR's source
branch. So **anyone who can push a branch to the project can change this job
in their branch and read `STRATUM_GITLAB_TOKEN`**. Masking hides it from the
job log, nothing more; GitLab itself says masking "is not a guaranteed way to
prevent malicious users from accessing variable values".

What follows from that:

- **Keep the token's role no higher than that of the people who can push
  branches.** They are Developers already, so a Developer token lets them post
  as Stratum's bot, not do anything they couldn't. Never give it Maintainer or
  Owner, and set an expiry. Developer is what everything needs. With Reporter,
  GitLab refuses the commit status and the triage label. The summary and the
  threads are still posted, Stratum can still resolve its own threads, and
  the job log says what was refused.
- **Protecting the variable** limits it to pipelines on protected branches.
  An MR pipeline gets protected variables only on GitLab 18.1 or later, with
  "Allow merge request pipelines to access protected variables and runners"
  turned on, and only when both the source and target branches are protected,
  in the same project, and the person who started the pipeline can push or
  merge to the target. On most projects MR branches aren't protected, so the
  job wouldn't get the token. If yours are, protect it.
- **If that isn't enough**, the job's definition has to come from somewhere an
  MR can't edit: GitLab's pipeline execution policies (Ultimate) can enforce
  it, or a webhook service could run the review outside CI, as the GitHub App
  does. Stratum doesn't ship that service for GitLab.

**MRs from forks.** An outside contributor's MR pipeline runs in their fork, and
by default it can't see the parent project's variables, so it has no token: the
job says so and posts nothing. To review one, a maintainer can run the MR's
pipeline in the parent project (the MR's Pipelines tab, Run pipeline), which
then has the project's variables. GitLab warns before it runs, and that
pipeline runs the fork's `.gitlab-ci.yml`, so read the MR's changes first, the
CI file above all. When someone who can push to the parent project opens an MR
from their fork, its pipeline runs in the parent project by itself, with the
token, as for a branch.
GitLab's docs say it plainly: "Fork merge requests can contain malicious code
that tries to steal secrets in the parent project when the pipeline runs."

## What works differently from GitHub

- **No `/stratum` commands.** A note doesn't start a pipeline, so the job
  never sees one. The hints that name commands are left out of what's posted
  on GitLab. If a finding is wrong, resolve its thread: Stratum doesn't post it
  on the line again. Unlike with `/stratum ignore`, the finding stays in the
  summary and still counts for the label and the commit status.
  `/stratum review` becomes "run the pipeline again", with one difference: a
  re-run reviews the same commit, so a file Stratum stopped sending to the
  model on that commit (after two reviews got no usable answer for it) stays
  stopped. Push a commit to send it again.
  See [Commands on GitLab](#commands-on-gitlab).
- **A finding on a file whose diff GitLab leaves out** (`too_large` or
  `collapsed`, or a file git calls binary, for which one NUL byte is enough)
  stays until the diff is sent again or the file leaves the MR,
  even if it was fixed meanwhile, and so does what it does to the label and
  the commit status. Resolving its thread changes neither. If you've checked
  that it's fixed, delete Stratum's summary note, if your role lets you, and run
  the pipeline again: the review starts over, without what earlier ones found.
- **Very large MRs.** GitLab lists at most 1,000 files or 50,000 changed lines
  of an MR, unless its administrator set other limits. *(after 0.3.0)* Stratum
  reads the whole diff of a larger one with a call that GitLab has since 17.9.
  On an older GitLab, or when the diff comes cut short, the job fails and says so.
- **The commit status can block merging by itself.** On GitHub, a check blocks
  only when branch protection requires it. On GitLab, the status is part of the
  MR's pipeline, so with "Pipelines must succeed" on, a `failed` status blocks
  the merge. Set `STRATUM_GITLAB_STATUS: "off"` to post none, or
  `review.conclusion` in your policy to choose when it fails.
- **Drafts.** Marking a draft ready doesn't start a pipeline, so with
  `review.skip_drafts` the review waits for the next push or a pipeline you
  run. `review.events` doesn't apply on GitLab.
- **Slash lines are escaped.** GitLab runs quick actions (`/approve`,
  `/merge`, ...) found at the start of a line in a note, with the rights of the
  note's author. Any such line in what Stratum posts, which can quote the
  model or the MR, is written `\/approve` (shown as `/approve`, never run). In
  a code block the backslash shows. A suggestion holding such a line is left
  out, since its code can't be changed.
- **Track records** match a username to commits through the user's name and
  public email. GitLab's noreply addresses aren't matched yet.
- **Not on GitLab:** the triage queue issue, `replay`, the App, 👍/👎 feedback,
  `review.learn_from_history`, `review.early_checks` and
  `triage.overlapping_prs` (each is turned off, and the summary says so), and
  annotations (GitLab has none; the findings are in the threads and the
  summary). The summary still says "PR" in places.

## Commands on GitLab

GitLab CI starts pipelines on pushes, schedules, triggers and the API, not on
notes, so commands need something that hears notes:

- A **project webhook** for "Comments" events, pointed at a small service that
  checks the `X-Gitlab-Token` header, reads `/stratum ...` from the note
  (`object_attributes.note`; `merge_request.iid` says which MR), and looks up
  the commenter's access (`GET /projects/:id/members/all/:user_id`, Developer
  is access level 30) before `review`, `ignore` or `explain`.
- Then either the service runs the command itself (the GitHub App's model,
  with the model reachable from that server), or it starts a pipeline with the
  [pipeline trigger API](https://docs.gitlab.com/ci/triggers/) and a variable
  such as `STRATUM_COMMAND=ignore:<note id>`, so the model keeps running in CI.
- `ignore`, `triage` and `record` need no model and would map onto the code
  that exists: `ignore` records the finding in the summary's state and redraws
  it, as on GitHub.

That service isn't built: it's a server to run and secure, which the CI job
avoids. Resolving a thread does a part of `ignore`, the commonest command:
the comment doesn't come back, but the finding still counts.

## Verified how

**On a live GitLab.** Stratum ran on **GitLab CE 19.7.0** with **GitLab Runner
19.7.0** (Docker executor), both in containers, on 29 December 2026:
[the run](https://github.com/stratum-org/stratum-open/actions/runs/52547129224). The job from `examples/gitlab-ci.yml` reviewed merge
requests with made-up content, in private projects inside two groups. A fake
model server took Ollama's place, so the answers were known. The run checked:

- the summary, posted once, then edited, also when the job runs again
- threads on a file's first and last line, in a renamed file and in one with a
  space in its name, and two of their suggestions, applied through the API
- a push that fixes one finding and leaves others, and a thread a person resolved
- quick actions in the model's text, which GitLab didn't run
- the commit status, `review.conclusion`, and the triage label with its color
- branch names with a slash, and another MR for the same issue
- MRs of 122 files, of 1,102 files and of 80,002 lines, a push to the second, and
  a file too large for GitLab to send its diff
- MRs from forks, by someone who can and someone who can't push to the project
- no token, `CI_JOB_TOKEN`, and tokens with `read_api` or the Reporter role

**Not run live:** gitlab.com, other GitLab versions, Ollama in the job, draft
MRs, protected variables, merged results pipelines (Premium and Ultimate), and
GitLab under a path of its own such as `example.com/gitlab`. Please report what
differs there.

To run it again, start the workflow `.github/workflows/gitlab-live.yml` by hand.
On every push, the tests use a fake GitLab API (`tests/e2e/fake_gitlab.py`),
written from GitLab's REST docs and from what the live one answered.
