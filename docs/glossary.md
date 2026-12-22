# Glossary

Short explanations of words these pages use. Skip it if you know them.

**Action, runner.** GitHub Actions runs *workflows*, which are files in `.github/workflows/`. The machine that runs one is a *runner*. GitHub's own are free for public repos. A *self-hosted* runner is your own machine.

**Check run.** The pass, fail or neutral line that GitHub shows at the bottom of a PR. Branch protection can require one before a merge.

**Context window.** How much text a model can read at once, counted in *tokens*. A token is about three characters of code.

**Default branch.** Usually `main`. What's on it was accepted by a maintainer, which is why Stratum trusts it and not the PR.

**Diff, hunk.** A diff is the list of lines a PR adds and removes. A hunk is one stretch of it.

**False alarm.** A finding that isn't true.

**Finding.** One problem in one place, reported by a check or by the model.

**Fingerprint.** A finding's ID, such as `8153d3ae726f`. It comes from the code, not the line number, so it stays the same when lines move.

**Fork.** Someone's own copy of your repo. People without write access open PRs from one.

**MCP.** A standard way for coding agents to use outside tools.

**Ollama.** A program that downloads and runs open models on your machine.

**Pinned.** Fixed to one exact version. An action pinned to a commit can't change under you; one pinned to a tag can.

**Prompt injection.** Text written to make a model do something its user didn't ask for.

**`pull_request_target`.** The GitHub event Stratum's workflow runs on. [Security](security.md#why-pull_request_target-and-when-its-dangerous) explains it.

**7B, 20B.** A model's size: 7 or 20 billion parameters. Bigger models usually find more, and need more memory and time.

**Typosquatting, slopsquatting.** Registering a package under a name people type by mistake, or one that AI tools tend to make up, to get malware installed.
