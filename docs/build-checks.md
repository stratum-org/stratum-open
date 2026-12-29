# Checks that build the PR

*(after 0.3.0)*

`checks.go_vet` and `checks.clippy` find real mistakes in Go and Rust, but they have to compile the code first. **Compiling a PR runs its code**: Rust's build scripts and macros, and the C compiler for Go packages that use it.

That breaks the rule the rest of Stratum relies on, so both are off, and turning on the setting isn't enough to make them run.

## On your own machine

```yaml
checks:
  go_vet: true
  clippy: true
```

```sh
stratum-open review --local main
```

This builds your checkout as `go build` or `cargo build` would. Don't run it on a branch you checked out from someone you don't trust. Commit your changes first: with uncommitted ones, these two don't run.

## In the Action

The Action also needs a separate checkout of the PR:

```yaml
      # Next to the example's checkout of the default branch, which stays as it is.
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        if: github.event.pull_request.head.repo.full_name == github.repository && github.event.pull_request.user.type != 'Bot'
        with:
          ref: ${{ github.event.pull_request.head.sha }}
          path: pr-head
          persist-credentials: false
      - uses: stratum-org/stratum-open@main  # head-checkout comes after 0.3.0
        with:
          head-checkout: ${{ github.event.pull_request.head.repo.full_name == github.repository && github.event.pull_request.user.type != 'Bot' && 'pr-head' || '' }}
```

Whatever the workflow says, Stratum refuses to build:

| PR | Built? | Why |
| --- | --- | --- |
| From a branch in your repo, by a person | Yes | They can already run code in your workflows |
| From a fork | Never | A stranger's code would run next to your token |
| Opened by a bot, such as Dependabot | Only with `checks.build_bot_prs: true` | It would run the new release's build scripts |

The workflow above leaves out bots too. To have a bot's PR built, set `checks.build_bot_prs: true` and also take `&& github.event.pull_request.user.type != 'Bot'` out of both lines.

A build doesn't get Stratum's token or your model's key in its environment. That's a second layer, not a wall: code running as the same user can still look for them elsewhere on the machine.

The GitHub App never builds anything.

## What they report

- **`go-vet/<name>`**: what `go vet` finds on the lines the PR adds, such as a `Printf` whose arguments don't fit.
- **`staticcheck/<code>`**: [staticcheck](https://staticcheck.dev)'s SA checks, if you install it (`go install honnef.co/go/tools/cmd/staticcheck@latest`).
- **`clippy/<lint>`**: only Clippy's `correctness` lints, for code that's plainly wrong. No style.

A build that fails or runs out of time (5 minutes for Go, 10 for Rust) isn't a finding. The summary says it didn't run. If only part of the code fails to build, the rest is still checked, and the summary names the changed files that weren't. On the projects measured, a first build added 22 to 62 seconds for Go and 2 to 119 for Rust.

Both check only the files that get built on that machine. The summary names a changed file that's left out, such as `x_windows.go` on Linux, or a Rust module behind a feature that's off.

If your `rust-toolchain.toml` names a version, list `clippy` under its `components`, or Clippy won't be found.

On 60 merged Go PRs and 59 merged Rust ones, they raised no false alarm. How many real bugs they catch hasn't been measured.
