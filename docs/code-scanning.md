# Code scanning (SARIF)

*(after 0.3.0)*

Stratum can write its findings as SARIF, a file format that GitHub's code scanning and many editors read. In code scanning, the findings show up in the repo's Security tab.

**You'll see each finding twice on the PR.** Code scanning adds its own comments beside Stratum's, and GitHub doesn't let anyone delete them. Turn this on only if you use the Security tab.

Code scanning is free on public repos. A private one needs GitHub Code Security.

## Turn it on

The [example workflow](../examples/stratum.yml) has the lines, commented out. Uncomment these three together:

1. `security-events: write` under `permissions`. This also lets the job change and dismiss your code scanning alerts.
2. `sarif: stratum.sarif` on Stratum's step.
3. The step "Upload the findings to code scanning".

The last two look like this:

```yaml
      - uses: stratum-org/stratum-open@<the release after 0.3.0>
        with:
          ollama-model: gpt-oss:20b
          sarif: stratum.sarif
      - name: Upload the findings to code scanning
        if: github.event_name == 'pull_request_target' && hashFiles('stratum.sarif') != ''
        env:
          GH_TOKEN: ${{ github.token }}
          PR: ${{ github.event.pull_request.number }}
          SHA: ${{ github.event.pull_request.head.sha }}
        run: |
          gzip -c stratum.sarif | base64 -w0 > "$RUNNER_TEMP/stratum.sarif.b64"
          id=$(gh api "repos/$GITHUB_REPOSITORY/code-scanning/sarifs" -f commit_sha="$SHA" -f ref="refs/pull/$PR/head" \
            -f tool_name="Stratum Open" -F sarif=@"$RUNNER_TEMP/stratum.sarif.b64" --jq .id)
          for _ in $(seq 60); do
            status=$(gh api "repos/$GITHUB_REPOSITORY/code-scanning/sarifs/$id" --jq .processing_status)
            [ "$status" = pending ] || break
            sleep 5
          done
          echo "Code scanning: $status"
          [ "$status" = complete ] || { gh api "repos/$GITHUB_REPOSITORY/code-scanning/sarifs/$id"; exit 1; }
```

The step waits until code scanning has read the file, and fails the job if it couldn't.

**Don't swap that step for `github/codeql-action/upload-sarif`.** It takes the commit from the checkout, which here is your default branch, so it would file the PR's findings in the wrong place.

## What's in the file

| Stratum | SARIF |
| --- | --- |
| Critical, high | `error` |
| Medium | `warning` |
| Low | `note` |
| A check's rule, `code/sql` | The same rule ID |
| A finding from the model | `model/<category>`, since its wording changes from run to run |
| A finding of [another linter](cli.md#add-what-other-linters-found) | `sarif/<tool>/<its rule>` |

`properties.source` is `check` or `model`, so you can filter one out.

Code scanning only shows findings on a line. Those about a whole file are in the run's `properties.findingsWithoutLine`. The file holds at most 5,000 findings and 10 MB, the most serious first, because that's what GitHub accepts.

## From the command line

```sh
stratum-open review --local main --sarif findings.sarif
```

This writes the file and uploads nothing.
