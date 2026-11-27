"""
The local git source, against real repositories built with controlled commit dates.

Known answer repo "active": on main, 3 commits in the last 7 days and 2 in the week before; two
branches not merged into main (one 30 days idle with 2 commits, one 2 days idle with 1); one
uncommitted change to a tracked file plus an untracked file that must NOT count.
Known answer repo "quiet": last commit on main 40 days ago.

Run:  python -m unittest tests.test_brief_git -v   (needs `git` on PATH)
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from app.services import brief_git

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)


def _rmtree(path):
    def fix(func, p, _):
        os.chmod(p, stat.S_IWRITE)
        func(p)
    shutil.rmtree(path, onerror=fix)


def git(repo, *args, when=None):
    env = {**os.environ, "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.test",
           "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@example.test"}
    if when:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = when.isoformat()
    subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, env=env)


def make_repo(root, name, default="main"):
    path = os.path.join(root, name)
    os.makedirs(path)
    subprocess.run(["git", "init", "-q", "-b", default, path], check=True, capture_output=True)
    return path


def commit(repo, msg, days_ago):
    with open(os.path.join(repo, "f.txt"), "a") as f:
        f.write(msg + "\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg, when=NOW - timedelta(days=days_ago))


class GitCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="foundry_brief_git_")
        a = cls.active = make_repo(cls.root, "active")
        commit(a, "base", 20)
        for d in (12, 9):
            commit(a, f"prior {d}", d)
        for d in (5, 3, 1):
            commit(a, f"week {d}", d)
        git(a, "checkout", "-q", "-b", "feature-old", "main")
        commit(a, "old 1", 31)
        commit(a, "old 2", 30)
        git(a, "checkout", "-q", "-b", "feature-new", "main")
        commit(a, "new 1", 2)
        git(a, "checkout", "-q", "main")
        with open(os.path.join(a, "f.txt"), "a") as f:
            f.write("uncommitted\n")                      # tracked file, modified
        with open(os.path.join(a, "scratch.txt"), "w") as f:
            f.write("untracked\n")                         # untracked: must not count

        q = cls.quiet = make_repo(cls.root, "quiet")
        commit(q, "only", 40)

        cls.empty = make_repo(cls.root, "empty")
        cls.plain = os.path.join(cls.root, "plain-folder")
        os.makedirs(cls.plain)

    @classmethod
    def tearDownClass(cls):
        _rmtree(cls.root)


class TestRepoSignals(GitCase):
    def sigs(self, repo):
        return {s.kind: s for s in brief_git.repo_signals(repo, NOW)}

    def test_active_repo_momentum_is_counted_exactly(self):
        s = self.sigs(self.active)
        self.assertEqual(s["repo_momentum"].title, "active: 3 commits to main this week (2 the week before)")
        self.assertEqual(s["repo_momentum"].severity, "info")
        self.assertNotIn("repo_silent", s)

    def test_unmerged_branches_with_the_oldest_idle_named(self):
        s = self.sigs(self.active)["repo_unmerged"]
        self.assertIn("2 branches not merged into main", s.title)
        self.assertIn("oldest idle 30 days: feature-old", s.title)
        self.assertEqual(s.action["type"], "create_task")
        self.assertEqual([e["ref"] for e in s.evidence][0], "feature-old")

    def test_uncommitted_counts_tracked_changes_only(self):
        d = self.sigs(self.active)["repo_dirty"]
        self.assertEqual(d.title, "active: 1 uncommitted change to tracked files")

    def test_quiet_repo_is_flagged_high(self):
        s = self.sigs(self.quiet)
        self.assertIn("quiet: no commits to main in 40 days", s["repo_silent"].title)
        self.assertEqual(s["repo_silent"].severity, "high")
        self.assertNotIn("repo_momentum", s)

    def test_recent_but_not_silent_is_not_flagged(self):
        self.assertNotIn("repo_silent", self.sigs(self.active))

    def test_empty_repo_and_plain_folder_produce_nothing(self):
        self.assertEqual(brief_git.repo_signals(self.empty, NOW), [])
        self.assertEqual(brief_git.repo_signals(self.plain, NOW), [])
        self.assertEqual(brief_git.repo_signals(os.path.join(self.root, "does-not-exist"), NOW), [])

    def test_default_branch_detection(self):
        self.assertEqual(brief_git.default_branch(self.active), "main")
        other = make_repo(self.root, "legacy", default="master")
        commit(other, "x", 1)
        self.assertEqual(brief_git.default_branch(other), "master")

    def test_is_git_repo(self):
        self.assertTrue(brief_git.is_git_repo(self.active))
        self.assertFalse(brief_git.is_git_repo(self.plain))
        self.assertFalse(brief_git.is_git_repo(os.path.join(self.root, "nope")))


class TestCollect(GitCase):
    def test_a_bad_path_never_fails_the_brief_and_is_reported(self):
        import asyncio
        sigs, unreadable = asyncio.run(brief_git.collect_repo_signals([self.active, self.plain, self.quiet], NOW))
        kinds = {s.kind for s in sigs}
        self.assertIn("repo_unmerged", kinds)
        self.assertIn("repo_silent", kinds)
        self.assertEqual(unreadable, ["plain-folder"])


class TestConfiguration(unittest.TestCase):
    def test_off_unless_explicitly_enabled(self):
        with mock.patch.dict(os.environ, {"BRIEF_GIT_REPOS": "/x", "ENABLE_LOCAL_REPOS": ""}):
            self.assertEqual(brief_git.configured_repos({"brief": {"repos": ["/y"]}}), [])
        for off in ("0", "false", "no", "off"):
            with mock.patch.dict(os.environ, {"ENABLE_LOCAL_REPOS": off}):
                self.assertFalse(brief_git.local_repos_enabled())

    def test_merges_env_and_user_dedupes_and_caps(self):
        many = [f"/r{i}" for i in range(30)]
        with mock.patch.dict(os.environ, {"ENABLE_LOCAL_REPOS": "1", "BRIEF_GIT_REPOS": "/a;/b,/a"}):
            got = brief_git.configured_repos({"brief": {"repos": ["/b", "/c"]}})
            self.assertEqual(got, ["/a", "/b", "/c"])
            self.assertEqual(len(brief_git.configured_repos({"brief": {"repos": many}})), brief_git.MAX_REPOS)

    def test_ignores_junk_in_user_prefs(self):
        with mock.patch.dict(os.environ, {"ENABLE_LOCAL_REPOS": "1", "BRIEF_GIT_REPOS": ""}):
            self.assertEqual(brief_git.configured_repos({"brief": {"repos": [None, 3, "", "  ", "/ok"]}}), ["/ok"])
            self.assertEqual(brief_git.configured_repos(None), [])


if __name__ == "__main__":
    unittest.main()
