# Lasting cost

Shows what each agent-written code change that **lasted** really cost, counting the spend on changes that were abandoned, reverted or rewritten. See [sample-report.md](sample-report.md).

A change lasted if it merged, was not reverted within 14 days, and at least half of its added lines are still unchanged after 14 days. Both numbers can be changed with `--window` and `--keep`.

It also reports **follow-up fixes**: pull requests marked as fixes that replaced lines merged within the previous 14 days. Their cost is added to the change they corrected. Links covering under 5% of a fix are left out (`--min-share`).

## Use it

Needs Python 3.11+ and git. It reads local files and makes no network calls.

```sh
gh api --paginate 'repos/OWNER/REPO/pulls?state=all&per_page=100' > pulls.json
python3 lasting_cost.py --repo ~/code/REPO --pulls pulls.json \
  --claude-logs ~/.claude/projects --logs-cwd ~/code/REPO
```

Leave out `--claude-logs` to see follow-up fixes without costs. Repeat `--logs-cwd` for worktrees. For other agents, pass `--spend-csv` with the columns `timestamp,branch,cost_usd,agent`.

## Limits

- Spend is matched to pull requests by branch name. Work done on the main branch is listed separately.
- Claude Code costs are estimates at the API list prices in `prices.json`, checked 2026-12-29.
- Reverts are found from git's standard revert messages. A change undone by hand is caught only as rewritten lines.
- A pull request merged with GitHub's "rebase" option is judged on its last commit only.
- Follow-up fixes are found by shared lines, leaving out documentation, lock files and generated code. In a hand check of 20 matches on a public project, before the last two exclusions were added, 15 were right, 3 wrong and 2 unclear. A fix made in a different file is missed, and what counts as a fix depends on the title, branch or label.
- Lines that survive are not proof that the code works.

## Test it

```sh
python3 -m unittest discover -s tests
```
