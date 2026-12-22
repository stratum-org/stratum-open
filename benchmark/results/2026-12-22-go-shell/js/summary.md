# Checks that need no model

4 planted risks, each a small PR with one problem in it, and 60 real merged PRs as they are.

| Planted risk | Caught by its rule |
| --- | --- |
| Shell commands built in Go (off by default) | 3 of 4 |
| **All** | **3 of 4** |

Missed: `go-shell-call-over-lines` (found: nothing).

Controls, files a rule must leave alone: 1 of 1 left alone.

On the merged PRs: 0 finding(s) on 0 of 60 PRs. Marked: 0 right, 0 wrong (false alarms), 0 unsure.
