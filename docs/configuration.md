# Configuration

Your rules go in the [policy file](policy.md). This page is about the rest: the Action's inputs and the environment variables.

## The Action's inputs

| Input | Default | What it does |
| --- | --- | --- |
| `github-token` | The job's token | Reads the PR and posts the review |
| `ollama-model` | None | Run this model with Ollama on the runner. It wins over an endpoint and `review.provider`, but not over `off` |
| `model-endpoint` | None | A server to use instead of the policy file's, or `off` *(after 0.3.0)* |
| `model-name` | None | The model to ask for there |
| `model-api-key` | None | The key for it, or for [the policy's hosted model](models.md#a-hosted-model). Pass it from a secret |
| `head-checkout` | None | A checkout of the PR, for the [checks that build it](build-checks.md) *(after 0.3.0)* |
| `triage-queue` | `true` | Whether this job rebuilds the queue issue on scheduled and manual runs *(after 0.3.0)* |
| `sarif` | None | Where to write the findings as [SARIF](code-scanning.md) *(after 0.3.0)* |

`stratum-org/stratum-open/queue` is a second, smaller action that only rebuilds the queue issue *(after 0.3.0)*. Its one input is `github-token`.

## The model

These work the same for the command line, the App and GitLab. The Action sets them from its inputs.

| Variable | What it does |
| --- | --- |
| `STRATUM_MODEL_ENDPOINT` | The model's server. Wins over the policy file, except that a policy's `off` always holds |
| `STRATUM_MODEL_NAME` | The model to ask for. Wins over the policy file |
| `STRATUM_MODEL_API_KEY` | The key, if the server needs one. A `review.provider` always does |

`STRATUM_CONTEXT_TOKENS` sets the context window in the Action and GitLab CI. The policy file's `review.context_tokens` wins over it.

## The command line

| Variable | What it does |
| --- | --- |
| `GITHUB_TOKEN` or `GH_TOKEN` | To read PRs. Without either, it asks the GitHub CLI |
| `STRATUM_GITHUB_API` | The API of a GitHub Enterprise server, such as `https://github.example.com/api/v3` |
| `STRATUM_BOT_LOGIN` | The account Stratum posts as, when it isn't the token's own |

## The GitHub App

| Variable | Default | What it does |
| --- | --- | --- |
| `STRATUM_APP_ID` | Required | The App's ID |
| `STRATUM_WEBHOOK_SECRET` | Required | The webhook secret you chose |
| `STRATUM_APP_PRIVATE_KEY_FILE` | This or the next | The path of the App's private key |
| `STRATUM_APP_PRIVATE_KEY` | | The key itself |
| `STRATUM_DB` | `stratum.db` | The database file. In the container, `/data/stratum.db` |
| `STRATUM_WORKDIR` | `repos` | Where it keeps clones. In the container, `/data/repos` |
| `STRATUM_WORKERS` | `2` | How many jobs to run at once |
| `STRATUM_GITHUB_API` | GitHub's | The API of a GitHub Enterprise server |
| `PORT` | `8080` | The port to listen on |

Never put a key or a token in the policy file.

## GitLab

`STRATUM_GITLAB_TOKEN`, `STRATUM_GITLAB_STATUS`, `STRATUM_GITLAB_API` and `STRATUM_CHECKOUT` are explained on the [GitLab page](gitlab.md#set-it-up).

## Set by the Action itself

You may see these in a log. The Action's steps use them to talk to each other, so there's no reason to set them: `STRATUM_GITHUB_TOKEN`, `STRATUM_JOB_NAME`, `STRATUM_HEAD_CHECKOUT`, `STRATUM_TRIAGE_QUEUE`, `STRATUM_SARIF`, `STRATUM_EARLY_CHECK_RUN`, `STRATUM_EARLY_CONCLUSION` and `STRATUM_QUEUE_WAIT`.
