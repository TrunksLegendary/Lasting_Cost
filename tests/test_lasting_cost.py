import csv, json, os, subprocess, sys, tempfile, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import lasting_cost as lc

START = datetime(2026, 10, 1, 12, tzinfo=timezone.utc)
iso = lambda d: (START + timedelta(days=d)).isoformat()


class Sample:
    """A real git repository whose pull requests have known outcomes."""
    def __init__(self, root):
        self.root, self.repo = Path(root), Path(root) / "repo"
        self.repo.mkdir(parents=True)
        self.pulls, self.spend = [], []
        self.git(0, "init", "-q", "-b", "main")
        self.write("README.md", "sample\n")
        self.commit(0, "start")

    def git(self, day, *args):
        env = {**os.environ, "GIT_AUTHOR_DATE": iso(day), "GIT_COMMITTER_DATE": iso(day),
               "GIT_AUTHOR_NAME": "Sample", "GIT_AUTHOR_EMAIL": "sample@example.com",
               "GIT_COMMITTER_NAME": "Sample", "GIT_COMMITTER_EMAIL": "sample@example.com",
               "GIT_CONFIG_GLOBAL": "/dev/null"}
        return subprocess.run(["git", "-C", str(self.repo), *args], env=env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def write(self, name, text):
        (self.repo / name).write_text(text)

    def commit(self, day, msg):
        self.git(day, "add", "-A")
        self.git(day, "commit", "-q", "-m", msg)
        return self.git(day, "rev-parse", "HEAD")

    def pull(self, number, title, branch, cost, day, merged=None, closed=False):
        self.pulls.append({"number": number, "title": title, "head": {"ref": branch}, "base": {"ref": "main"},
                           "merged_at": iso(day) if merged else None, "merge_commit_sha": merged,
                           "closed_at": iso(day) if merged or closed else None})
        self.spend.append([iso(day - 1), branch, cost, "Claude Code"])

    def save(self):
        (self.root / "pulls.json").write_text(json.dumps(self.pulls))
        with open(self.root / "spend.csv", "w", newline="") as f:
            csv.writer(f).writerows([["timestamp", "branch", "cost_usd", "agent"], *self.spend])


def lines(tag, n=20):
    return "".join(f"{tag} line {i}\n" for i in range(n))


def build(root):
    s = Sample(root)
    s.write("search.py", lines("search"))
    s.pull(1, "Add search", "search", 4.0, 1, s.commit(1, "Add search (#1)"))
    s.write("export.py", lines("export"))
    sha = s.commit(2, "Add export (#2)")
    s.pull(2, "Add export", "export", 6.0, 2, sha)
    s.git(4, "revert", "--no-edit", sha)
    s.write("billing.py", lines("billing"))
    s.pull(3, "Add billing page", "billing", 9.0, 5, s.commit(5, "Add billing page (#3)"))
    s.write("billing.py", lines("rewritten", 18) + "billing line 18\nbilling line 19\n")
    s.commit(9, "Rework billing")
    s.pull(4, "Try new cache", "cache", 3.0, 6, closed=True)
    s.git(7, "checkout", "-q", "-b", "alerts")
    s.write("alerts.py", lines("alerts"))
    s.commit(7, "Alerts")
    s.git(7, "checkout", "-q", "main")
    s.git(8, "merge", "-q", "--no-ff", "-m", "Merge pull request #5", "alerts")
    s.pull(5, "Add alerts", "alerts", 5.0, 8, s.git(8, "rev-parse", "HEAD"))
    s.git(10, "mv", "alerts.py", "notifications.py")
    s.commit(10, "Rename alerts")
    s.write("login.py", lines("login"))
    sha = s.commit(11, "Fix login (#6)")
    s.pull(6, "Fix login", "login", 2.0, 11, sha)
    s.git(12, "revert", "--no-edit", sha)
    s.git(13, "revert", "--no-edit", "HEAD")
    s.write("theme.py", lines("theme"))
    s.pull(7, "Add dark theme", "theme", 2.5, 38, s.commit(38, "Add dark theme (#7)"))
    s.pull(8, "Speed up reports", "reports", 1.5, 39)
    s.spend.append([iso(3), "main", 1.25, "Claude Code"])
    s.save()
    return s


class Outcomes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.sample = build(Path(cls.tmp.name))
        cls.out = cls.run_tool()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    @classmethod
    def run_tool(cls, *extra):
        r = cls.sample.root
        done = subprocess.run([sys.executable, str(ROOT / "lasting_cost.py"), "--repo", str(cls.sample.repo),
                               "--pulls", str(r / "pulls.json"), "--spend-csv", str(r / "spend.csv"),
                               "--as-of", iso(40), "--json", *extra], capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    def row(self, n):
        return next(r for r in self.out["rows"] if r["number"] == n)

    def test_each_pull_request_gets_the_known_answer(self):
        want = {1: lc.LASTED, 2: lc.REVERTED, 3: lc.REWRITTEN, 4: lc.ABANDONED,
                5: lc.LASTED, 6: lc.LASTED, 7: lc.EARLY, 8: lc.OPEN}
        self.assertEqual({r["number"]: r["status"] for r in self.out["rows"]}, want)

    def test_survival(self):
        self.assertEqual(self.row(3)["survival"], 0.1)
        self.assertEqual(self.row(5)["survival"], 1.0)  # renamed file still counts

    def test_headline_counts_failures_and_excludes_unsettled(self):
        self.assertAlmostEqual(self.out["settled_cost"], 29.0)
        self.assertAlmostEqual(self.out["cost_per_lasting"], 29 / 3)
        self.assertAlmostEqual(self.out["cost_per_merged"], 29 / 5)
        self.assertAlmostEqual(self.out["pending_cost"], 4.0)
        self.assertAlmostEqual(self.out["unlinked_cost"], 1.25)

    def test_window_is_respected(self):
        short = {r["number"]: r["status"] for r in self.run_tool("--window", "1")["rows"]}
        self.assertEqual(short[2], lc.LASTED)   # reverted on day 2, outside a 1-day window
        self.assertEqual(short[3], lc.LASTED)


def build_fixes(root):
    """Four changes: #2 partly fixes #1; #3 edits #1 but is a feature; #4 fixes #2 too late to count."""
    s = Sample(root)
    s.write("cart.py", lines("cart"))
    s.pull(1, "Add cart", "cart", 10.0, 1, s.commit(1, "Add cart (#1)"))
    text = lines("cart").replace("cart line 5\n", "cart fixed 5\n")  # 1 line out, 1 in
    s.write("cart.py", text)
    s.write("tax.py", lines("tax", 6))                                 # 6 unrelated lines in
    s.pull(2, "Fix cart total", "cart-total", 8.0, 3, s.commit(3, "Fix cart total (#2)"))
    s.write("cart.py", text.replace("cart line 9\n", "cart green 9\n"))
    s.pull(3, "Recolour cart", "colour", 4.0, 4, s.commit(4, "Recolour cart (#3)"))
    s.write("tax.py", lines("tax", 6).replace("tax line 2\n", "tax fixed 2\n"))
    s.pull(4, "Fix tax", "tax", 2.0, 30, s.commit(30, "Fix tax (#4)"))
    s.save()
    return s


class FollowUps(unittest.TestCase):
    def test_known_corrections(self):
        with tempfile.TemporaryDirectory() as d:
            s = build_fixes(Path(d))
            pulls = lc.read_pulls(s.root / "pulls.json")
            repo = lc.Repo(s.repo, "main")
            fixes, slight = lc.follow_ups(repo, pulls, 14)
            self.assertEqual(lc.follow_ups(repo, pulls, 14, min_share=0.3), ({}, 1))
            self.assertEqual(fixes, {2: {1: 2 / 8}})
            c = lc.correction_summary(pulls, fixes, slight, {1: 10.0, 2: 8.0, 3: 4.0, 4: 2.0})
        self.assertEqual((c["corrected"], c["merged"], c["low"], c["high"], c["merged_cost"]), (1, 4, 2.0, 8.0, 24.0))
        self.assertEqual(c["rows"][0]["full_cost"], 12.0)

    def test_windows_paths(self):
        self.assertTrue(lc.under(r"z:\githubcode\App\src", "Z:/GitHubCode/app"))
        self.assertFalse(lc.under(r"Z:\code\app-wt\x", r"Z:\code\app"))


class Spend(unittest.TestCase):
    table = json.loads((ROOT / "prices.json").read_text())

    def test_price(self):
        u = {"input_tokens": 1_000_000, "cache_creation_input_tokens": 2_000_000, "cache_read_input_tokens": 1_000_000,
             "output_tokens": 1_000_000, "cache_creation": {"ephemeral_1h_input_tokens": 1_000_000}}
        self.assertAlmostEqual(lc.price("claude-opus-5-6", u, self.table), 4 + 5 + 8 + 0.2 + 20)
        self.assertAlmostEqual(lc.price("claude-opus-5-6[1m]", {**u, "speed": "fast"}, self.table), 74.4)
        self.assertAlmostEqual(lc.price("claude-haiku-4-5-20251001", {"output_tokens": 1_000_000}, self.table), 5)
        self.assertAlmostEqual(lc.price("claude-haiku-5-5", {"input_tokens": 100_001}, self.table), 0.0500005)
        self.assertIsNone(lc.price("some-other-model", u, self.table))

    def test_logs_count_each_response_once(self):
        row = lambda out, cwd="/work/app": json.dumps({"type": "assistant", "timestamp": iso(1), "gitBranch": "x", "cwd": cwd,
            "message": {"id": "m1" if cwd == "/work/app" else "m2", "model": "claude-opus-5-6", "usage": {"output_tokens": out}}})
        with tempfile.TemporaryDirectory() as d:
            Path(d, "a.jsonl").write_text("\n".join([row(10), row(500_000), row(9, "/work/app2"), "{broken", '{"type":"user"}']))
            events, bad = lc.read_claude_logs(d, ["/work/app"], self.table)
        self.assertEqual((len(events), bad), (1, 1))
        self.assertAlmostEqual(events[0]["cost"], 10.0)

    def test_reused_branch_goes_to_the_right_pull_request(self):
        pulls = {n: {"number": n, "head": {"ref": "fix"}, "closed_at": iso(d)} for n, d in ((1, 5), (2, 9))}
        ev = lambda d: {"time": START + timedelta(days=d), "branch": "fix", "cost": 1.0}
        self.assertEqual(lc.link([ev(4), ev(6), ev(7), ev(10)], pulls), ({1: 1.0, 2: 2.0}, 1.0))

    def test_pull_request_file_shapes(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d, "p.json")
            for text in ('[{"number":1},{"number":2}]', '[[{"number":1}],[{"number":2}]]', '[{"number":1}]\n[{"number":2}]'):
                f.write_text(text)
                self.assertEqual(set(lc.read_pulls(f)), {1, 2})


if __name__ == "__main__":
    unittest.main()
