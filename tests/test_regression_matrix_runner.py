"""第五批 Phase D 按需本地回归矩阵运行器单测：验证合成语料步骤、脱敏报告、失败码与零 CI 红线。"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.dev import run_regression_matrix


class RegressionMatrixRunnerTests(unittest.TestCase):
    """验证 scripts/dev/run_regression_matrix.py 契约与仓库零 CI 约束。"""

    def test_repository_has_no_github_actions_workflows(self) -> None:
        """按 AGENTS.md 强约束，本仓库不新增 .github/workflows 自动 CI 配置。"""
        workflows_dir = run_regression_matrix.REPO_ROOT / ".github" / "workflows"
        if workflows_dir.exists():
            self.assertEqual(list(workflows_dir.iterdir()), [])
        else:
            self.assertFalse(workflows_dir.exists())

    def test_synthetic_corpus_audit_step_covers_all_formats_and_five_modes(self) -> None:
        """验证内置合成语料严格巡检步骤可零外网跑通 3 格式 × 5 模式共 15 项组合。"""
        result = run_regression_matrix.run_synthetic_corpus_audit_step()
        self.assertTrue(result.ok, result.details)
        self.assertEqual(result.returncode, 0)
        self.assertIn("样本×模式=15", result.summary)
        self.assertIn("v2=5/legacy=5/premerged=5", result.summary)

    def test_runner_outputs_sanitized_report_with_git_sha_and_unverified_scope(self) -> None:
        """验证运行器写出脱敏 JSON/Markdown 报告，含 Git SHA 与显式未覆盖外部/人工声明。"""
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "matrix_out"
            exit_code = run_regression_matrix.main([
                "--profile", "quick",
                "--output-dir", str(out_dir),
                "--only-step", "python-compile",
                "--only-step", "synthetic-corpus-audit-strict",
            ])
            self.assertEqual(exit_code, 0)
            summary_path = out_dir / "summary.json"
            report_path = out_dir / "report.md"
            self.assertTrue(summary_path.is_file())
            self.assertTrue(report_path.is_file())

            summary_raw = summary_path.read_text(encoding="utf-8")
            report_raw = report_path.read_text(encoding="utf-8")
            # 严禁泄露用户主目录绝对路径
            self.assertNotIn(str(Path.home()), summary_raw)
            self.assertNotIn(str(Path.home()), report_raw)

            payload = json.loads(summary_raw)
            self.assertEqual(payload["schema_version"], run_regression_matrix.MATRIX_SCHEMA_VERSION)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["step_count"], 2)
            self.assertTrue(payload["git"]["head_sha"] and payload["git"]["head_sha"] != "unknown")
            self.assertGreaterEqual(len(payload["unverified_external_scope"]), 4)
            self.assertIn("未覆盖的外部与人工验收范围", report_raw)
            self.assertIn("Microsoft Word / WPS", report_raw)

    def test_runner_returns_exit_code_2_when_any_step_fails(self) -> None:
        """验证任一步骤失败时整体 ok=False 且返回退出码 2。"""
        fake_fail = run_regression_matrix.MatrixStepResult(
            name="python-compile",
            ok=False,
            returncode=1,
            elapsed_sec=0.01,
            summary="步骤失败（exit=1）。",
            details="SyntaxError: synthetic test failure",
        )
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "matrix_fail"
            with patch.object(run_regression_matrix, "_run_subprocess_step", return_value=fake_fail):
                exit_code = run_regression_matrix.main([
                    "--profile", "quick",
                    "--output-dir", str(out_dir),
                    "--only-step", "python-compile",
                ])
            self.assertEqual(exit_code, 2)
            payload = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["failed_count"], 1)


if __name__ == "__main__":
    unittest.main()
