# Open-weight security review

This GitHub Action reviews changes in a pull request, posts findings in one PR comment, and sets
the **Open-weight security review** commit status on the reviewed head SHA. It sends the diff and
requested source excerpts to your configured model provider. The action runs from its published
files and reads the PR through GitHub's API. It does not check out or execute the PR's code.

See it at work in the [demo repository](https://github.com/leonmxrtin/llm-security-review-demo),
where open pull requests show what it blocks, passes, and refuses to review.

## Use the action

1. Copy the [example workflow](examples/security-review.yml) into
   `.github/workflows/security-review.yml`. The example references the action's `v1` tag.
2. Add the provider key as the Actions secret `OPENROUTER_API_KEY`, or update the example to use
   your provider's secret.
3. Require the **Open-weight security review** status in your branch protection rule or ruleset
   if a failed review must block a merge.
   [GitHub branch protection documentation](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches#require-status-checks-before-merging)

The example reviews same-repository PRs targeting `main` on GitHub.com. Forks and superseded
events are skipped. Use a Linux runner with Bash, Python 3.10 or later, and the GitHub CLI. The
action uses only Python's standard library, so it installs nothing. The workflow needs
`contents: read`, `pull-requests: write`, and `statuses: write`. Its concurrency group cancels an
older run when another starts for the same PR.

## Inputs and outputs

| Input | Default | Purpose |
| --- | --- | --- |
| `api-key` | Required | Authenticate with the model provider. |
| `model` | `mistralai/mistral-5-flash` | Model ID as the provider names it. The model must support function calling. |
| `api-base-url` | `https://openrouter.ai/api/v1` | HTTPS base URL of a Chat Completions API. |
| `risk-threshold` | `0.6` | Block scores strictly above this finite number from 0 to 1. |

The provider must implement the Chat Completions API and accept `tool_choice: required` and
`max_completion_tokens`. The action does not follow redirects from the provider.

| Output | When available | Value |
| --- | --- | --- |
| `results-file` | Once the review starts | Absolute runner path to a JSON report with status `completed`, `skipped`, or `error`. |
| `risk-score` | Completed and published review | Highest finding score. |
| `blocked` | Completed and published review | `true` or `false`. |

The comment, job summary, JSON report, commit status, and exit code share one verdict. A failed
review replaces the comment with a diagnostic and writes an error report. The JSON file remains on the runner unless the
consuming workflow uploads it.

## Risk calculation

Each finding scores `severity weight × confidence`, rounded to 12 decimal places. The PR score is
the highest finding score, or zero for an empty review. The model rates severity by what an
attacker gains:

| Severity | Weight | Meaning |
| --- | --- | --- |
| Critical | 1.00 | Run code or commands, or take control of the system. |
| High | 0.80 | Bypass access control, read or change data without permission, reach internal systems, or run script in another user's browser. |
| Medium | 0.50 | Limited impact, such as denial of service or exposure of non-sensitive details. |
| Low | 0.25 | A weakened extra layer of defense with no direct exploit. |

A score equal to the threshold passes. At the default threshold, a high-severity finding
blocks when its confidence is above 0.75, and medium findings never block. A threshold of 1
makes completed reviews advisory. An incomplete or failed review still fails.

## How the action works

The code is split into flat Python modules under `src/`:

| Module | Responsibility |
| --- | --- |
| [main.py](src/main.py) | `ReviewAction` runs the steps, publishes the verdict, and handles failures. |
| [agent.py](src/agent.py) | `Reviewer` runs the model within its limits and checks citations. |
| [chat.py](src/chat.py) | `ChatClient` sends requests to the model provider; `Tool` describes a function to the model and validates its arguments. |
| [github.py](src/github.py) | `GitHubClient` sends API requests; `PullRequest` holds PR state and publishes to it. |
| [source.py](src/source.py) | `Source` gives the model read-only file tools at the reviewed commit. |
| [report.py](src/report.py) | `Review` and `Finding` define the model's output; `Report` scores and renders it. |
| [runner.py](src/runner.py) | `Settings` validates the action inputs; `Runner` reads the event and writes outputs, the summary, the JSON report, and logs. |
| [errors.py](src/errors.py) | `ReviewError` carries messages that are safe to show in a workflow. |

The action checks whether the event still matches an open PR, then fetches the diff and changed
paths. The model can list regular files, read numbered lines, and search literal text at the
reviewed commit. Citation checks require findings to reference changed files and valid lines.
Removed-file findings use the old file's line count.

The model receives up to 10 requests with a 10-minute deadline, and must finish on the last one.
Each reply is limited to 16,384 tokens, diffs to 100,000 characters, source files to 256 KiB, and
tool responses to 20,000 characters. The log lists the tools the model called. Before publishing,
the action rechecks that the PR is current. Model findings are a triage aid and can miss
vulnerabilities.

Inspired by [Anthropic's security review action](https://github.com/anthropics/claude-code-security-review).
