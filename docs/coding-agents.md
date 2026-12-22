# Use it from a coding agent

*(after 0.3.0)*

A coding agent can have its own work reviewed before it opens a PR, and fix what's found first. Stratum does this over [MCP](https://modelcontextprotocol.io), which most agents support.

```sh
pip install "stratum-open[mcp]"
```

It runs on your machine. **None of its tools can write to GitHub**, or comment, label or push.

## Connect it

**VS Code**, in `.vscode/mcp.json`:

```json
{
  "servers": {
    "stratum-open": {
      "type": "stdio",
      "command": "stratum-open",
      "args": ["mcp"],
      "cwd": "${workspaceFolder}"
    }
  }
}
```

**Cursor**, in `.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "stratum-open": {
      "type": "stdio",
      "command": "stratum-open",
      "args": ["mcp", "--repo", "${workspaceFolder}"]
    }
  }
}
```

**Any other client:** the command is `stratum-open mcp --repo /path/to/your/checkout`, over stdio.

If you installed it in a virtual environment, give the full path to `stratum-open` as the command.

Clients often start a server without your environment variables. Put the ones it needs under `env`, such as `STRATUM_MODEL_ENDPOINT`. For a token, write `"GITHUB_TOKEN": "${env:GITHUB_TOKEN}"`, never the token itself.

If you commit this file, everyone who opens the repo gets the server. Stratum flags such a change for a maintainer, on purpose.

## What the agent can do

| Tool | What it does | Uses the model |
| --- | --- | --- |
| `check_local(base)` | Run the checks on the commits since `base`, in seconds | No |
| `review_local(base, timeout=600)` | The checks and the model's review | Yes |
| `explain_finding(fingerprint)` | One finding from an earlier call, with its code | No |
| `check_policy(path)` | Check a policy file | No |
| `triage_pr(repo, number)` | The label an open PR would get from the checks | No |

**It reads commits, not unsaved work.** If the agent hasn't committed an edit, the edit isn't reviewed. The answer lists such files under `uncommitted`, so the agent can tell.

An answer holds at most 50 findings, the most serious first.

## Tell your agent to use it

A server the agent never calls does nothing. Add a line to the file your agent reads, such as `AGENTS.md`:

```markdown
Before you open a PR, commit your work and call Stratum's `check_local`. Fix every finding that's high or critical, or say in the PR why it's fine.
```
