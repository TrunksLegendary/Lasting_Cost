#!/usr/bin/env python3
"""What did each agent-written code change that *lasted* really cost?

Joins agent spend (Claude Code logs, or a CSV from any agent) to pull requests by
branch, then checks the git history to see whether each merged change survived, and
how much later work went into correcting it. Without spend it reports on work alone.
Standard library only. Reads local files; makes no network calls.
"""
import argparse, csv, fnmatch, json, re, subprocess, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
IGNORED = ["*.lock", "*package-lock.json", "*pnpm-lock.yaml", "*go.sum", "*.min.js", "*.snap"]
NOT_CODE = IGNORED + ["*.md", "*.mdx", "*/generated/*", "*_generated.*", "*.generated.*"]
LASTED, REVERTED, REWRITTEN = "lasted", "reverted", "mostly rewritten"
ABANDONED, EARLY, OPEN, UNKNOWN = "closed unmerged", "too early to tell", "open", "not in local history"
FIX = r"\b(fix|fixes|fixed|bug|bugfix|hotfix|regression|correct|corrects|repair)\b"
SETTLED = (LASTED, REVERTED, REWRITTEN, ABANDONED)


def when(text):
    t = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


# ---------- spend ----------

def price(model, usage, table):
    """Cost of one response at list price, or None if the model has no known price."""
    name = re.sub(r"-\d{8}$", "", re.sub(r"\[.*\]$", "", model or ""))
    rates = table["models"].get(name)
    if rates is None:
        return None
    fresh, read = usage.get("input_tokens") or 0, usage.get("cache_read_input_tokens") or 0
    written, out = usage.get("cache_creation_input_tokens") or 0, usage.get("output_tokens") or 0
    hour = (usage.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0
    if isinstance(rates, dict):
        rates = rates["small" if fresh + read + written <= rates["up_to_input_tokens"] else "large"]
    cost = (fresh * rates[0] + (written - hour) * rates[1] + hour * rates[2]
            + read * rates[3] + out * rates[4]) / 1e6
    if usage.get("speed") == "fast" and name in table["fast_mode_models"]:
        cost *= table["fast_mode_multiplier"]
    return cost


def read_claude_logs(folder, repo_dirs, table):
    """Yield spend events. A response is logged once per content block, so keep the last copy."""
    responses, bad = {}, 0
    for path in sorted(Path(folder).expanduser().rglob("*.jsonl")):
        for n, line in enumerate(path.read_text(encoding="utf-8", errors="replace").split("\n")):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                bad += 1
                continue
            if not isinstance(row, dict) or row.get("type") != "assistant":
                continue
            msg = row.get("message") or {}
            if not msg.get("usage") or msg.get("model") == "<synthetic>" or not row.get("timestamp"):
                continue
            if repo_dirs and not any(under(row.get("cwd"), d) for d in repo_dirs):
                continue
            responses[msg.get("id") or f"{path}:{n}"] = (row, msg)
    events = [{"time": when(r["timestamp"]), "branch": r.get("gitBranch") or "",
               "cost": price(m.get("model"), m["usage"], table), "agent": "Claude Code",
               "model": m.get("model")} for r, m in responses.values()]
    return events, bad


def under(cwd, folder):
    """Is cwd inside folder? Windows paths ignore case and may use either slash."""
    def tidy(p):
        return p.replace("\\", "/").rstrip("/").lower() if re.match(r"[A-Za-z]:|\\\\", p) else p.rstrip("/")
    return bool(cwd) and (tidy(cwd) + "/").startswith(tidy(folder) + "/")


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as f:
        return [{"time": when(r["timestamp"]), "branch": r["branch"], "cost": float(r["cost_usd"]),
                 "agent": r.get("agent") or "CSV", "model": None} for r in csv.DictReader(f)]


def read_pulls(path):
    """Accept one array, nested arrays (gh --slurp), or several arrays back to back."""
    text, pos, out, decoder = Path(path).read_text(encoding="utf-8"), 0, [], json.JSONDecoder()
    def add(x):
        for item in x if isinstance(x, list) else [x]:
            add(item) if isinstance(item, list) else out.append(item)
    while pos < len(text):
        if text[pos].isspace():
            pos += 1
            continue
        value, pos = decoder.raw_decode(text, pos)
        add(value)
    return {p["number"]: p for p in out}


def link(events, pulls):
    """Give each event to the pull request that was next to close on its branch."""
    far, by_branch = datetime.max.replace(tzinfo=timezone.utc), {}
    for p in pulls.values():
        end = when(p["closed_at"]) if p.get("closed_at") else far
        by_branch.setdefault(p["head"]["ref"], []).append((end, p["number"]))
    spend, unlinked = {}, 0.0
    for e in events:
        if e["cost"] is None:
            continue
        match = min((x for x in by_branch.get(e["branch"], []) if x[0] >= e["time"]), default=None)
        if match:
            spend[match[1]] = spend.get(match[1], 0) + e["cost"]
        else:
            unlinked += e["cost"]
    return spend, unlinked


# ---------- did it last? ----------

class Repo:
    def __init__(self, path, branch):
        self.path, self.branch = str(path), branch
        self.git("rev-parse", "--verify", branch + "^{commit}")

    def git(self, *args, ok=(0,)):
        r = subprocess.run(["git", "-C", self.path, "-c", "core.quotePath=false", *args],
                           capture_output=True, text=True, errors="replace")
        if r.returncode not in ok:
            raise RuntimeError(f"git {args[0]} failed: {r.stderr.strip()}")
        return r.stdout

    def on_branch(self, sha):
        r = subprocess.run(["git", "-C", self.path, "merge-base", "--is-ancestor", sha, self.branch],
                           capture_output=True)
        return r.returncode == 0

    def commits_of(self, sha):
        parents = self.git("rev-list", "--parents", "-n1", sha).split()[1:]
        if len(parents) < 2:
            return {sha}
        return {sha, *self.git("rev-list", f"{parents[0]}..{sha}").split()}

    def tip_at(self, moment):
        return self.git("rev-list", "-1", "--first-parent", f"--before={moment.isoformat()}", self.branch).strip()

    def owned_lines(self, at, path, commits):
        r = subprocess.run(["git", "-C", self.path, "blame", "-w", "--porcelain", at, "--", path],
                           capture_output=True, text=True, errors="replace")
        if r.returncode:
            return 0  # the file no longer exists at that point
        return sum(1 for l in r.stdout.splitlines()
                   if re.match(r"[0-9a-f]{40} \d+ \d+", l) and l[:40] in commits)

    def survival(self, sha, commits, end):
        """Share of the lines this change added that are still there, unmodified, at `end`."""
        first = self.git("rev-list", "--parents", "-n1", sha).split()[1:2]
        base = first[0] if first else self.git("hash-object", "-t", "tree", "/dev/null").strip()
        files = [f for f in self.git("diff", "--name-only", "-z", "--diff-filter=d", base, sha).split("\0")
                 if f and not any(fnmatch.fnmatch(f, g) for g in IGNORED)]
        parts = self.git("diff", "--name-status", "-z", "-M", "--diff-filter=R", sha, end).split("\0")
        moved = {parts[i + 1]: parts[i + 2] for i in range(0, len(parts) - 2, 3)}
        before = sum(self.owned_lines(sha, f, commits) for f in files)
        after = sum(self.owned_lines(end, moved.get(f, f), commits) for f in files)
        return (min(after / before, 1.0) if before else None)


    def replaced_lines(self, sha):
        """For each edit in a change: (lines added and removed, commits whose lines it replaced)."""
        base = self.git("rev-list", "--parents", "-n1", sha).split()[1:2]
        if not base:
            return []
        base, edits = base[0], []
        parts = self.git("diff", "--name-status", "-z", "-M", base, sha).split("\0")
        while len(parts) > 1:
            kind, old = parts.pop(0), parts.pop(0)
            new = parts.pop(0) if kind[0] in "RC" else old
            if any(fnmatch.fnmatch(new, g) for g in NOT_CODE):
                continue
            diff = self.git("diff", "-U0", "-w", "-M", base, sha, "--", *dict.fromkeys([old, new]))
            hunks = [(int(start), int(gone or 1), int(came or 1)) for start, gone, came in
                     re.findall(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,(\d+))? @@", diff, re.M)]
            ranges = [x for start, gone, _ in hunks if gone for x in ("-L", f"{start},+{gone}")]
            blame = self.git("blame", "-w", "--porcelain", *ranges, base, "--", old) if ranges else ""
            wrote = {int(n): c for c, n in re.findall(r"^([0-9a-f]{40}) \d+ (\d+)", blame, re.M)}
            edits += [(gone + came, [wrote[n] for n in range(start, start + gone)]) for start, gone, came in hunks]
        return edits


def merged_commits(repo, pulls):
    """Which commits on the branch belong to which merged pull request."""
    owners, commits = {}, {}
    for n, p in pulls.items():
        sha = p.get("merge_commit_sha")
        if p.get("merged_at") and sha and repo.on_branch(sha):
            commits[n] = repo.commits_of(sha)
            for c in commits[n]:
                owners[c] = n
    return owners, commits


def follow_ups(repo, pulls, window, pattern=FIX, min_share=0.05):
    """Find fixes that replaced lines from a pull request merged within the window before them.

    Returns ({fix: {corrected pull request: share of the fix's changed lines}}, slight overlaps).
    An edit counts in full towards the pull request that owned most of the lines it replaced.
    A share under min_share is usually a passing edit, not a correction, so it is only counted.
    """
    owners, commits = merged_commits(repo, pulls)
    found, slight = {}, 0
    for n in commits:
        p = pulls[n]
        words = " ".join([p["title"], p["head"]["ref"], *(l["name"] for l in p.get("labels") or [])])
        if not re.search(pattern, words, re.I):
            continue
        edits, sizes = repo.replaced_lines(p["merge_commit_sha"]), {}
        for size, replaced in edits:
            counts = {}
            for c in replaced:
                m = owners.get(c)
                if m not in (None, n) and timedelta(0) <= when(p["merged_at"]) - when(pulls[m]["merged_at"]) <= timedelta(days=window):
                    counts[m] = counts.get(m, 0) + 1
            if counts:
                m = max(counts, key=lambda k: (counts[k], k))
                sizes[m] = sizes.get(m, 0) + size
        total = sum(size for size, _ in edits)
        shares = {m: size / total for m, size in sorted(sizes.items())}
        slight += sum(share < min_share for share in shares.values())
        shares = {m: share for m, share in shares.items() if share >= min_share}
        if shares:
            found[n] = shares
    return found, slight


def reverted_pulls(repo, owners, pulls, end):
    """Follow reverts, and reverts of reverts, up to `end`.

    Returns the pull requests still reverted, and for restored ones the commits that brought
    them back, since git credits the returned lines to those commits.
    """
    undone, undo_commits, restored = {}, {}, {}
    log = repo.git("log", "--reverse", "--topo-order", "--format=%H%x1f%B%x1e", end)
    for entry in log.split("\x1e"):
        if "\x1f" not in entry:
            continue
        sha, body = entry.strip("\n").split("\x1f", 1)
        targets = re.findall(r"This reverts commit ([0-9a-f]{7,40})", body)
        targets += [pulls[int(n)].get("merge_commit_sha") or "" for n in
                    re.findall(r"^Reverts (?:[\w.-]+/[\w.-]+)?#(\d+)", body, re.M) if int(n) in pulls]
        for target in filter(None, targets):
            earlier = next((s for s in undo_commits if s.startswith(target)), None)
            if earlier:
                for n in undo_commits[earlier]:
                    undone.pop(n, None)
                    restored.setdefault(n, set()).add(sha)
                continue
            for n in {num for full, num in owners.items() if full.startswith(target)}:
                undone[n] = sha
                undo_commits.setdefault(sha, set()).add(n)
        # A revert merged through its own pull request: the merge undoes what its commits undo.
        pr = owners.get(sha)
        if pr is not None:
            inner = {n for s, ns in undo_commits.items() if owners.get(s) == pr for n in ns}
            if inner:
                undo_commits.setdefault(sha, set()).update(inner)
    return undone, restored


def judge(repo, pulls, window, keep, now):
    owners, commits = merged_commits(repo, pulls)
    results = {}
    for n, p in pulls.items():
        survival = None
        if not p.get("merged_at"):
            status = ABANDONED if p.get("closed_at") else OPEN
        elif n not in commits:
            status = UNKNOWN
        else:
            deadline = when(p["merged_at"]) + timedelta(days=window)
            end = repo.tip_at(min(deadline, now)) or p["merge_commit_sha"]
            undone, restored = reverted_pulls(repo, owners, pulls, end)
            if n in undone:
                status = REVERTED
            elif deadline > now:
                status = EARLY
            else:
                survival = repo.survival(p["merge_commit_sha"], commits[n] | restored.get(n, set()), end)
                status = REWRITTEN if survival is not None and survival < keep else LASTED
        results[n] = {"status": status, "survival": survival}
    return results


# ---------- report ----------

def summarise(pulls, spend, unlinked, verdicts):
    rows = [{"number": n, "title": pulls[n]["title"], "cost": spend[n], **verdicts[n]} for n in sorted(spend)]
    settled = [r for r in rows if r["status"] in SETTLED]
    lasted = [r for r in settled if r["status"] == LASTED]
    merged = [r for r in settled if r["status"] != ABANDONED]
    total = sum(r["cost"] for r in settled)
    return {"rows": rows, "settled_cost": total, "settled": len(settled), "merged": len(merged),
            "lasted": len(lasted), "unlinked_cost": unlinked,
            "pending_cost": sum(r["cost"] for r in rows if r["status"] not in SETTLED),
            "cost_per_merged": total / len(merged) if merged else None,
            "cost_per_lasting": total / len(lasted) if lasted else None}


def correction_summary(pulls, fixes, slight, spend):
    """Move each fix's correcting share onto the change it corrected. Totals stay the same."""
    merged = [n for n, p in pulls.items() if p.get("merged_at")]
    corrected = {m for shares in fixes.values() for m in shares}
    rows = []
    for m in sorted(corrected):
        by = {f: shares[m] for f, shares in fixes.items() if m in shares}
        extra = sum(spend.get(f, 0) * share for f, share in by.items())
        own = spend.get(m, 0) * (1 - sum(fixes.get(m, {}).values()))
        rows.append({"number": m, "title": pulls[m]["title"], "fixed_by": by, "own_cost": own,
                     "follow_up_cost": extra, "full_cost": own + extra})
    total = sum(spend.get(n, 0) for n in merged)
    return {"rows": rows, "merged": len(merged), "corrected": len(corrected), "slight": slight, "merged_cost": total,
            "low": sum(spend.get(f, 0) * sum(shares.values()) for f, shares in fixes.items()),
            "high": sum(spend.get(f, 0) for f in fixes)}


def money(x):
    return "none yet" if x is None else f"${x:,.2f}"


def markdown(s, window, keep, notes):
    cell = lambda t: re.sub(r"\s+", " ", str(t)).replace("|", "\\|")
    out = ["# Cost per code change that lasted", "",
           f"**{money(s['cost_per_lasting'])} per change that lasted**, against {money(s['cost_per_merged'])} per merged change.", "",
           f"{s['lasted']} of {s['settled']} finished pull requests lasted. Finished work cost {money(s['settled_cost'])} in total, "
           "including changes that were abandoned, reverted or rewritten.", "",
           f"*Lasted* means merged, not reverted within {window} days, and at least {keep:.0%} of the added lines still unchanged after {window} days.", "",
           "| Pull request | Agent cost | Result | Lines still there |", "| --- | ---: | --- | ---: |"]
    for r in sorted(s["rows"], key=lambda r: -r["cost"]):
        left = "" if r["survival"] is None else f"{r['survival']:.0%}"
        out.append(f"| #{r['number']} {cell(r['title'])} | {money(r['cost'])} | {r['status']} | {left} |")
    out += ["", "## Not in the headline", "",
            f"- {money(s['pending_cost'])} on pull requests that are open, too recent, or missing from local history.",
            f"- {money(s['unlinked_cost'])} that matched no pull request, such as work on the main branch."]
    out += [f"- {n}" for n in notes]
    return "\n".join(out) + "\n"


def correction_markdown(c, window, priced):
    cell = lambda t: re.sub(r"\s+", " ", str(t)).replace("|", "\\|")
    out = ["# Follow-up fixes", "",
           f"**{c['corrected']} of {c['merged']} merged pull requests needed a follow-up fix within {window} days.**", ""]
    if priced and c["merged_cost"]:
        low, high, total = c["low"], c["high"], c["merged_cost"]
        out += [f"Correcting recent changes took {money(low)} to {money(high)} of the {money(total)} spent on merged work "
                f"({low / total:.0%} to {high / total:.0%}). The low figure counts only the edits that replaced recent "
                "lines. The high figure counts each fix in full.", ""]
    if c["rows"]:
        head = "| Pull request | Corrected by (share of that fix) |"
        out += [head + (" Own cost | Follow-up | Full cost |" if priced else ""),
                "| --- | --- |" + (" ---: | ---: | ---: |" if priced else "")]
        for r in c["rows"]:
            by = ", ".join(f"#{f} ({share:.0%})" for f, share in r["fixed_by"].items())
            out.append(f"| #{r['number']} {cell(r['title'])} | {by} |" + (
                f" {money(r['own_cost'])} | {money(r['follow_up_cost'])} | {money(r['full_cost'])} |" if priced else ""))
        out.append("")
    if c["slight"]:
        out += [f"Slight overlaps left out: {c['slight']}. In these, a fix touched only a few recent lines.", ""]
    return "\n".join(out)


def main(argv=None):
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--repo", required=True, help="local clone with full history")
    a.add_argument("--branch", default="main", help="branch that pull requests merge into")
    a.add_argument("--pulls", required=True, help="pull requests as JSON from the GitHub REST API")
    a.add_argument("--claude-logs", help="folder of Claude Code logs, usually ~/.claude/projects")
    a.add_argument("--logs-cwd", action="append", default=[],
                   help="only count log entries made under this folder; repeat for worktrees")
    a.add_argument("--spend-csv", action="append", default=[], help="timestamp,branch,cost_usd,agent")
    a.add_argument("--window", type=int, default=14, help="days a change must survive (default 14)")
    a.add_argument("--keep", type=float, default=0.5, help="share of added lines that must remain (default 0.5)")
    a.add_argument("--fix-pattern", default=FIX, help="regex on title, branch and labels that marks a fix")
    a.add_argument("--min-share", type=float, default=0.05,
                   help="ignore links covering less than this share of a fix (default 0.05)")
    a.add_argument("--as-of", help="judge as of this date instead of now")
    a.add_argument("--json", action="store_true", help="print JSON instead of Markdown")
    o = a.parse_args(argv)
    priced = bool(o.claude_logs or o.spend_csv)
    table = json.loads((HERE / "prices.json").read_text())
    events, bad = read_claude_logs(o.claude_logs, o.logs_cwd, table) if o.claude_logs else ([], 0)
    for path in o.spend_csv:
        events += read_csv(path)
    now = when(o.as_of) if o.as_of else datetime.now(timezone.utc)
    target = o.branch.removeprefix("origin/")
    pulls = {n: p for n, p in read_pulls(o.pulls).items()
             if (p.get("base") or {}).get("ref", target) == target}
    if not pulls:
        a.error(f"no pull requests into {target} in {o.pulls}")
    spend, unlinked = link(events, pulls)
    repo = Repo(o.repo, o.branch)
    pulls = {n: p for n, p in pulls.items() if not p.get("merged_at") or when(p["merged_at"]) <= now}
    verdicts = judge(repo, pulls, o.window, o.keep, now)
    corrections = correction_summary(pulls, *follow_ups(repo, pulls, o.window, o.fix_pattern, o.min_share), spend)
    if not priced:
        if o.json:
            print(json.dumps({"corrections": corrections, "verdicts": verdicts}, indent=2))
        else:
            print(correction_markdown(corrections, o.window, False), end="")
        return
    s = summarise(pulls, spend, unlinked, verdicts)
    notes = []
    unpriced = sorted({str(e["model"]) for e in events if e["cost"] is None})
    if unpriced:
        notes.append(f"Unpriced usage was left out, so costs are too low. Models missing from prices.json: {', '.join(unpriced)}.")
    if bad:
        notes.append(f"{bad} unreadable log lines were skipped.")
    if o.claude_logs:
        notes.append("Claude Code costs are estimates at API list prices, not what a subscription plan bills.")
    if o.json:
        print(json.dumps({**s, "corrections": corrections, "notes": notes}, indent=2))
    else:
        print(correction_markdown(corrections, o.window, True))
        print(markdown(s, o.window, o.keep, notes), end="")


if __name__ == "__main__":
    main()
