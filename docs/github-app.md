# Run it as a GitHub App

With the Action, each repo needs a workflow. With the App, you run one server, and maintainers install it on as many repos as they like.

| | Action | App |
| --- | --- | --- |
| You keep running | Nothing | A container |
| The model runs | On the runner, or your server | On your server, or a hosted one |
| Stores | Nothing of its own | Findings, votes and a short log, in one SQLite file |
| Replies on PRs from forks | Don't work | Work |
| `/stratum mute` | No | Yes |
| Learns from 👍 and 👎 | If you turn it on | Always |
| `review.early_checks` | Yes | No |

## 1. Create the App

On GitHub, go to **Settings → Developer settings → GitHub Apps → New GitHub App**.

- **Webhook URL:** `https://your-host/webhook`
- **Webhook secret:** a long random string. Keep it for the next step.
- **Permissions:** contents, actions and commit statuses *read*; pull requests, issues and checks *read and write*.
- **Events:** pull request, issue comment, pull request review comment.
- **If you use GitHub's merge queue** *(after 0.3.0)*: also the merge queues permission, *read*, and the merge group event.

Then generate a private key and download it.

## 2. Run the server

```sh
git clone https://github.com/stratum-org/stratum-open && cd stratum-open
docker build -t stratum-open .
docker run -p 8080:8080 \
  -v stratum-data:/data \
  -v /path/to/app.pem:/run/secrets/app.pem:ro \
  -e STRATUM_APP_ID=12345 \
  -e STRATUM_WEBHOOK_SECRET=your-secret \
  -e STRATUM_APP_PRIVATE_KEY_FILE=/run/secrets/app.pem \
  -e STRATUM_MODEL_ENDPOINT=http://your-ollama:11434/v1 \
  stratum-open
```

The container runs as its own user, so that user must be able to read the key file. Put a proxy that handles HTTPS in front of it.

`GET /healthz` answers `{"ok": true}` when it's up. If a setting is missing or wrong, the server stops at the start with one line that says which. [Configuration](configuration.md#the-github-app) lists them all.

**For [a hosted model](models.md#a-hosted-model),** pass its key in `STRATUM_MODEL_API_KEY`. The key is for every repo the App is on, so set `STRATUM_MODEL_ENDPOINT` to the company's API and `STRATUM_MODEL_NAME` to its model: they win over what a repo's policy names. The summary then names the company if it's [in the list](models.md#a-hosted-model). If all the repos are yours, you can leave those two out and name the company in each repo's policy.

**On GitHub Enterprise Server,** also set `STRATUM_GITHUB_API=https://your-github/api/v3`.

## 3. Install it on a repo

Install the App from its page on GitHub. Each repo's own `.stratum/policy.yml` applies to it. A repo that sets `review.endpoint: off` gets no model, whatever the server's settings say.

## How it handles events

```mermaid
sequenceDiagram
    participant G as GitHub
    participant S as Server
    participant W as Worker
    G->>S: Webhook
    S->>S: Check the signature, drop repeats
    S-->>G: 202, queued
    S->>W: One job per PR at a time
    W->>G: Read the policy and the PR
    W->>W: Run the checks, ask the model
    W->>G: Post the review
```

If you push again while a review waits its turn, the new push takes its place. `STRATUM_WORKERS` (2 by default) sets how many jobs run at once.

*(after 0.3.0)* An edited title or description [updates the label](triage.md#when-someone-edits-the-description), without the model. If a review of the PR is running, that waits until it's done.

*(after 0.3.0)* With the merge group event, a PR in GitHub's merge queue [gets its own result there again](github-action.md#use-githubs-merge-queue), without the model. That takes its turn with the reviews, so set `STRATUM_WORKERS` higher if they keep the queue waiting.

**The queue is in memory.** Reviews that are waiting when you restart the server are lost. Comment `/stratum review` on those PRs. For the same reason, if you use another WSGI server with `stratum_open.app:application`, run it with one process.

*(after 0.3.0)* The server hangs up on a request that hasn't arrived in full after 30 seconds. GitHub waits no longer than that for an answer. It keeps 100 connections open at most, and hangs up on the oldest when one more comes. Another WSGI server needs limits of its own.

## See or delete what's stored

The App stores findings for 180 days and its job log for 14. It never stores code, diffs or prompts, unless you turn on `review.log_prompts`. [Data](data.md) lists every field.

In the container, the database is `/data/stratum.db`, which `STRATUM_DB` already points at:

```sh
stratum-open data export --repo owner/name
stratum-open data delete --repo owner/name --pr 12
stratum-open data delete --feedback --repo owner/name
stratum-open data delete --repo owner/name --all
stratum-open data purge --days 30
```

Uninstalling the App from a repo deletes that repo's data at once, if the server is up to hear about it. If it was down, or the repo had just been renamed, use `data delete --repo owner/name --all` and delete the repo's folder in `STRATUM_WORKDIR`.
