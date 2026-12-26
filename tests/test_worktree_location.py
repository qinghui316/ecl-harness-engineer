"""Location policy independent of a host or a particular Git client."""
import argparse
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path, PurePosixPath, PureWindowsPath
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from harness_runtime import worktree_location as loc
from harness_runtime.core import HarnessError


class LocationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.repo = base / "应用 repo"
        self.root = base / "测试 worktrees"
        self.env = base / "elsewhere"
        self.skill = self.repo / ".agents/skills/project-harness"
        for item in (self.skill, self.root, self.env, self.repo / ".git"):
            item.mkdir(parents=True)
        self.ctx = {"project_id": "project", "git_common_dir": self.repo / ".git",
                    "mode": "multi_lane", "project_root": self.repo}
        old_root = os.environ.pop(loc.ENV_ROOT, None)
        if old_root is None:
            self.addCleanup(os.environ.pop, loc.ENV_ROOT, None)
        else:
            self.addCleanup(os.environ.__setitem__, loc.ENV_ROOT, old_root)
        self.config = self.enterContext(patch.object(loc, "git"))
        self.config.return_value = subprocess.CompletedProcess([], 1, "", "")

    def resolve(self, **kwargs):
        return loc.select_location(self.ctx, self.skill, argparse.Namespace(**kwargs), "demo")

    def test_order_and_host_constraints(self):
        self.assertEqual(self.resolve().path, self.skill / "state/integrations/demo")
        os.environ[loc.ENV_ROOT] = str(self.env)
        self.assertEqual(self.resolve().path, self.env / "demo" / self.repo.name)
        self.config.return_value = subprocess.CompletedProcess([], 0, str(self.root) + "\0", "")
        self.assertEqual(self.resolve().path, self.root / "demo" / self.repo.name)
        self.assertEqual(self.resolve(worktree_root=str(self.env)).source, "cli")
        self.config.assert_called_with(self.repo, "config", "--local", "--no-includes", "-z",
                                       "--get-all", loc.GIT_ROOT, check=False)
        with self.assertRaises(HarnessError):
            self.resolve(host_worktree_root=str(self.env))
        path = self.root / "custom"
        self.assertEqual(self.resolve(host_worktree_path=str(path), worktree_path=str(path)).path, path)
        with self.assertRaises(HarnessError):
            self.resolve(host_worktree_path=str(path), worktree_path=str(self.root / "other"))

    def test_bad_config_never_falls_back(self):
        for raw in ("", "relative", str(self.repo), self.root.anchor, str(self.root / ".."),
                    str(self.root / "missing"), str(self.env) + "\0" + str(self.root)):
            with self.subTest(raw=raw), self.assertRaises(HarnessError):
                self.config.return_value = subprocess.CompletedProcess([], 0, raw + "\0", "")
                self.resolve()
        self.config.return_value = subprocess.CompletedProcess([], 128, "", "read error")
        with self.assertRaises(HarnessError):
            self.resolve()

    def test_simulated_foreign_path_shapes(self):
        for cls, good, bad in (
            (PurePosixPath, "/Volumes/Data/工作 树", ["/", "../x", "/var/../x"]),
            (PureWindowsPath, "D:/Work/项目", ["C:relative", "//server/share/x",
                                            "D:/aux", "D:/x.", "D:/x:stream", "D:/../x"]),
        ):
            self.assertTrue(loc.valid_absolute(cls(good)))
            for item in bad:
                with self.subTest(item=item):
                    self.assertFalse(loc.valid_absolute(cls(item)))

    def test_host_exact_layout_and_link_escape(self):
        exact = self.root / "host" / "repo"
        self.assertEqual(self.resolve(host_worktree_path=str(exact)).path, exact)
        with self.assertRaises(HarnessError):
            self.resolve(host_worktree_root=str(self.env), host_worktree_path=str(exact))
        for target in (self.repo, self.skill / "new", self.repo / ".git/overlap",
                       self.repo.parent, self.root / "bad" / ".." / "escape"):
            with self.subTest(path=target), self.assertRaises(HarnessError):
                self.resolve(worktree_path=str(target))
        from harness_runtime.links import create_directory_link, remove_directory_link
        link = self.root / "demo"
        create_directory_link(link, self.env)
        try:
            with self.assertRaises(HarnessError):
                self.resolve(worktree_root=str(self.root))
        finally:
            remove_directory_link(link, self.env)

    def test_same_name_repositories_choose_same_slot_but_cannot_share_it(self):
        from harness_runtime.project import project_context
        repos = []
        for side in ("left", "right"):
            repo = self.root / side / "same"
            repo.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            repos.append({**project_context(repo), "project_id": side})
        args = argparse.Namespace(host_worktree_root=str(self.env))
        targets = [loc.select_location(c, c["project_root"] / ".agents/skills/example", args, "slot")
                   for c in repos]
        self.assertEqual(targets[0], targets[1])
        targets[0].path.mkdir(parents=True)
        with self.assertRaisesRegex(HarnessError, "occupied"):
            loc.check_vacant(repos[1], targets[1].path, "slot")

    def test_missing_registration_and_malformed_cleanup_intent_fail_closed(self):
        record = {"integration_id": "demo", "branch": "integration/demo",
                  "worktree": "state/integrations/demo", "location": loc.new_location(False),
                  "status": "ready_for_review", "candidate_commit": "a" * 40}
        file = loc.binding_file(self.ctx, "demo")
        data = {**loc.identity(self.ctx, record), "admin": "example", "path": str(self.root / "gone"),
                "stage": "bound", "source": "cli"}
        loc.durable_atomic_write_json(file, data)
        with self.assertRaises(HarnessError):
            loc.resolve(self.ctx, self.skill, record, argparse.Namespace())
        data.update(action="abort", stage="removed", cleanup_head="b" * 40)
        loc.durable_atomic_write_json(file, data)
        with self.assertRaises(HarnessError):
            loc.resolve(self.ctx, self.skill, record, argparse.Namespace())

    def test_foreign_git_common_dir_cannot_authorize_removal(self):
        record = {"integration_id": "demo", "branch": "integration/demo"}
        target = self.root / "foreign"
        target.mkdir()
        admin = self.repo / ".git/worktrees/demo"
        admin.mkdir(parents=True)
        (admin / "gitdir").write_text(str(target / ".git"), encoding="utf-8")
        (target / ".git").write_text(f"gitdir: {admin}", encoding="utf-8")
        self.config.side_effect = [subprocess.CompletedProcess([], 0, str(p), "")
                                   for p in (admin, self.env)]
        with patch.object(loc, "registration", return_value=target):
            with self.assertRaisesRegex(HarnessError, "common-dir"):
                loc.verify_checkout(self.ctx, self.skill, record, target, False)
