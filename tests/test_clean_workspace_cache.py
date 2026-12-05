"""验证本地安全清理脚本的白名单清理能力与 stash/依赖/源码保护边界。"""

from __future__ import annotations

import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from scripts.dev import clean_workspace_cache as cleaner


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _init_temp_repo(base: Path) -> Path:
    repo = base / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")

    (repo / "app").mkdir()
    (repo / "app" / "main.py").write_text("print('ok')\n", encoding="utf-8")
    (repo / "tests" / "tmp").mkdir(parents=True)
    (repo / "tests" / "tmp" / ".gitkeep").write_text("", encoding="utf-8")

    _git(repo, "add", "app/main.py", "tests/tmp/.gitkeep")
    _git(repo, "commit", "-m", "init")
    return repo


class CleanWorkspaceCacheTests(unittest.TestCase):
    def test_dry_run_and_execute_clean_targets_while_preserving_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            base = Path(tmp_dir)
            repo = _init_temp_repo(base)

            # 创建一条真实的 stash，确认清理全过程完全不触碰 stash。
            (repo / "app" / "main.py").write_text("print('stashed')\n", encoding="utf-8")
            _git(repo, "stash", "push", "-m", "keep-my-stash")
            stash_before = _git(repo, "stash", "list")
            self.assertIn("keep-my-stash", stash_before)

            # 准备应清理的测试临时文件与缓存。
            (repo / "tests" / "tmp" / "run.log").write_text("x" * 128, encoding="utf-8")
            (repo / "tests" / "tmp" / "nested").mkdir()
            (repo / "tests" / "tmp" / "nested" / "artifact.txt").write_text("tmp", encoding="utf-8")
            (repo / "frontend" / "test-results").mkdir(parents=True)
            (repo / "frontend" / "test-results" / "trace.zip").write_bytes(b"zip")
            (repo / "frontend" / "playwright-report").mkdir(parents=True)
            (repo / "frontend" / "playwright-report" / "index.html").write_text("ok", encoding="utf-8")
            (repo / ".pytest_cache").mkdir()
            (repo / ".pytest_cache" / "README.md").write_text("cache", encoding="utf-8")
            (repo / "app" / "__pycache__").mkdir()
            (repo / "app" / "__pycache__" / "main.cpython-311.pyc").write_bytes(b"pyc")

            # 准备应保留的依赖目录、样本目录与前端构建产物。
            venv_cache = repo / ".venv" / "lib" / "pkg" / "__pycache__"
            venv_cache.mkdir(parents=True)
            (venv_cache / "dep.pyc").write_bytes(b"dep")
            node_cache = repo / "frontend" / "node_modules" / "pkg" / "__pycache__"
            node_cache.mkdir(parents=True)
            (node_cache / "node.pyc").write_bytes(b"node")
            mineru_file = repo / "mineru_result" / "sample.json"
            mineru_file.parent.mkdir(parents=True)
            mineru_file.write_text("{}", encoding="utf-8")
            dist_file = repo / "frontend" / "dist" / "index.html"
            dist_file.parent.mkdir(parents=True)
            dist_file.write_text("dist", encoding="utf-8")
            dist_cache = repo / "frontend" / "dist" / "__pycache__" / "keep.pyc"
            dist_cache.parent.mkdir(parents=True)
            dist_cache.write_bytes(b"dist-pyc")

            # 准备安全边界样本：被 Git 跟踪的文件 & 指向仓库外的符号链接（含嵌套符号链接）。
            tracked_in_tmp = repo / "tests" / "tmp" / "tracked_dir" / "keep.txt"
            tracked_in_tmp.parent.mkdir(parents=True)
            tracked_in_tmp.write_text("tracked", encoding="utf-8")
            _git(repo, "add", "-f", "tests/tmp/tracked_dir/keep.txt")

            outside_dir = base / "outside"
            outside_dir.mkdir()
            outside_file = outside_dir / "secret.txt"
            outside_file.write_text("do-not-delete", encoding="utf-8")
            symlink_in_tmp = repo / "tests" / "tmp" / "outside_link"
            symlink_in_tmp.symlink_to(outside_dir)
            nested_symlink = repo / "tests" / "tmp" / "nested" / "link_to_secret"
            nested_symlink.symlink_to(outside_file)

            # 1. --dry-run 只预览，不删除任何文件。
            dry_report = cleaner.clean_workspace(repo, dry_run=True)
            self.assertEqual(len(dry_report.deleted), 0)
            self.assertGreater(len(dry_report.matched), 0)
            self.assertTrue((repo / "tests" / "tmp" / "run.log").exists())
            self.assertTrue((repo / "app" / "__pycache__").exists())

            # 2. 执行清理，验证白名单清理完成且受保护项全部完好。
            exec_report = cleaner.clean_workspace(repo, dry_run=False)
            self.assertEqual(exec_report.failed, [])
            self.assertEqual(len(exec_report.deleted), len(exec_report.matched))

            # 应删除项均已清理，tests/tmp 目录与 .gitkeep 保留。
            self.assertTrue((repo / "tests" / "tmp").is_dir())
            self.assertTrue((repo / "tests" / "tmp" / ".gitkeep").exists())
            self.assertFalse((repo / "tests" / "tmp" / "run.log").exists())
            self.assertFalse((repo / "tests" / "tmp" / "nested").exists())
            self.assertFalse((repo / "frontend" / "test-results").exists())
            self.assertFalse((repo / "frontend" / "playwright-report").exists())
            self.assertFalse((repo / ".pytest_cache").exists())
            self.assertFalse((repo / "app" / "__pycache__").exists())

            # 受保护项全部保留。
            self.assertTrue((repo / "app" / "main.py").exists())
            self.assertTrue((venv_cache / "dep.pyc").exists())
            self.assertTrue((node_cache / "node.pyc").exists())
            self.assertTrue(mineru_file.exists())
            self.assertTrue(dist_file.exists())
            self.assertTrue(dist_cache.exists())
            self.assertTrue(tracked_in_tmp.exists())
            self.assertTrue(symlink_in_tmp.is_symlink())
            self.assertTrue(outside_file.exists())
            self.assertEqual(_git(repo, "stash", "list"), stash_before)

            skipped_paths = {item.rel_path for item in exec_report.skipped}
            self.assertIn("tests/tmp/tracked_dir", skipped_paths)
            self.assertIn("tests/tmp/outside_link", skipped_paths)

    def test_protects_tracked_files_in_remove_dir_targets_and_pycache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            repo = _init_temp_repo(Path(tmp_dir))

            tracked_result = repo / "frontend" / "test-results" / "keep.txt"
            tracked_result.parent.mkdir(parents=True)
            tracked_result.write_text("tracked-result", encoding="utf-8")

            tracked_pycache = repo / "app" / "__pycache__" / "keep.pyc"
            tracked_pycache.parent.mkdir(parents=True)
            tracked_pycache.write_bytes(b"tracked-pyc")

            _git(repo, "add", "-f", "frontend/test-results/keep.txt", "app/__pycache__/keep.pyc")

            report = cleaner.clean_workspace(repo, dry_run=False)
            self.assertEqual(report.deleted, [])
            self.assertTrue(tracked_result.exists())
            self.assertTrue(tracked_pycache.exists())

            skipped_paths = {item.rel_path for item in report.skipped}
            self.assertIn("frontend/test-results", skipped_paths)
            self.assertIn("app/__pycache__", skipped_paths)

    def test_skips_symlink_targets_and_internal_ancestor_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            base = Path(tmp_dir)
            repo = _init_temp_repo(base)

            # 仓内祖先目录符号链接：frontend -> app，且 app/test-results 内含受跟踪文件。
            app_results = repo / "app" / "test-results" / "important.py"
            app_results.parent.mkdir(parents=True)
            app_results.write_text("important = True\n", encoding="utf-8")
            _git(repo, "add", "app/test-results/important.py")
            (repo / "frontend").symlink_to(repo / "app")

            # tests/tmp 自身与 app/__pycache__ 自身为符号链接。
            outside_target = base / "outside_target"
            outside_target.mkdir()
            (outside_target / "keep.txt").write_text("keep", encoding="utf-8")
            (repo / "tests" / "tmp" / ".gitkeep").unlink()
            (repo / "tests" / "tmp").rmdir()
            (repo / "tests" / "tmp").symlink_to(outside_target)
            (repo / "app" / "__pycache__").symlink_to(outside_target)

            report = cleaner.clean_workspace(repo, dry_run=False)
            self.assertEqual(report.deleted, [])
            self.assertTrue(app_results.exists())
            self.assertTrue((outside_target / "keep.txt").exists())

            skipped_paths = {item.rel_path for item in report.skipped}
            self.assertIn("tests/tmp", skipped_paths)
            self.assertIn("frontend/test-results", skipped_paths)
            self.assertIn("app/__pycache__", skipped_paths)

    def test_ignores_overridden_git_env_vars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            base = Path(tmp_dir)
            repo = _init_temp_repo(base)
            other_repo = base / "other_repo"
            other_repo.mkdir()
            _git(other_repo, "init")

            tracked_in_tmp = repo / "tests" / "tmp" / "tracked_dir" / "keep.txt"
            tracked_in_tmp.parent.mkdir(parents=True)
            tracked_in_tmp.write_text("tracked", encoding="utf-8")
            _git(repo, "add", "-f", "tests/tmp/tracked_dir/keep.txt")

            fake_index = base / "empty.index"
            with mock.patch.dict(
                os.environ,
                {
                    "GIT_DIR": str(other_repo / ".git"),
                    "GIT_WORK_TREE": str(other_repo),
                    "GIT_INDEX_FILE": str(fake_index),
                },
            ):
                report = cleaner.clean_workspace(repo, dry_run=False)

            self.assertTrue(tracked_in_tmp.exists())
            skipped_paths = {item.rel_path for item in report.skipped}
            self.assertIn("tests/tmp/tracked_dir", skipped_paths)

    def test_cli_exit_codes_for_dry_run_execute_and_delete_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            repo = _init_temp_repo(Path(tmp_dir))
            cache_dir = repo / ".pytest_cache"
            cache_dir.mkdir()
            (cache_dir / "state").write_text("x", encoding="utf-8")

            stdout_dry = io.StringIO()
            with mock.patch("sys.stdout", stdout_dry):
                self.assertEqual(cleaner.main(["--dry-run", "--root", str(repo)]), 0)
            self.assertIn("[DRY-RUN 预览]", stdout_dry.getvalue())
            self.assertTrue(cache_dir.exists())

            stdout_fail = io.StringIO()
            stderr_fail = io.StringIO()
            with (
                mock.patch("scripts.dev.clean_workspace_cache.shutil.rmtree", side_effect=PermissionError("denied")),
                mock.patch("sys.stdout", stdout_fail),
                mock.patch("sys.stderr", stderr_fail),
            ):
                self.assertEqual(cleaner.main(["--root", str(repo)]), 1)
            self.assertNotIn("[已清理]", stdout_fail.getvalue())
            self.assertIn("清理失败 1 项", stderr_fail.getvalue())

            stdout_ok = io.StringIO()
            with mock.patch("sys.stdout", stdout_ok):
                self.assertEqual(cleaner.main(["--root", str(repo)]), 0)
            self.assertIn("[已清理] 删除 1 项", stdout_ok.getvalue())
            self.assertFalse(cache_dir.exists())

    def test_rejects_non_git_directory_and_subdirectory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            base = Path(tmp_dir)
            plain_dir = base / "not_a_repo"
            plain_dir.mkdir()
            self.assertEqual(cleaner.main(["--root", str(plain_dir)]), 2)

            repo = _init_temp_repo(base)
            self.assertEqual(cleaner.main(["--root", str(repo / "app")]), 2)


if __name__ == "__main__":
    unittest.main()
