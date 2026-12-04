from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from app.core.config import Settings
from app.domains.files.validation import read_pdf_page_count
from app.infrastructure.pdf_crop import _run_poppler
from app.infrastructure.poppler_runner import (
    PopplerOutputLimitError,
    build_poppler_env,
    resolve_poppler_linux_max_memory_bytes,
    run_poppler_capture,
    run_poppler_to_file,
    wrap_poppler_command_with_rlimits,
)
from app.services.document_ir.pdf_value_column_observer import _read_poppler


SENSITIVE_ENV = {
    "JOBS_MYSQL_PASSWORD": "synthetic-mysql-secret",
    "AUTH_JWT_SECRET_KEY": "synthetic-jwt-secret",
    "MINERU_API_TOKEN": "synthetic-mineru-secret",
    "OPENAI_API_KEY": "synthetic-openai-secret",
    "ADMIN_TOKEN": "synthetic-admin-secret",
    "JOBS_ARTIFACT_S3_SECRET_ACCESS_KEY": "synthetic-s3-secret",
}


class PopplerIsolationTests(unittest.TestCase):
    """验证全部三处 Poppler 子进程入口仅暴露最小白名单环境并终止孤儿进程组。"""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)

    def _write_env_dump_script(self, name: str, extra_stdout: str = "") -> Path:
        script = self.root / name
        env_dump_path = self.root / f"{name}.env.json"
        script.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            f"with open({str(env_dump_path)!r}, 'w', encoding='utf-8') as handle:\n"
            "    json.dump(dict(os.environ), handle)\n"
            f"sys.stdout.write({extra_stdout!r})\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        return script

    def _assert_no_secrets_in_env(self, dumped_env: dict[str, str]) -> None:
        for secret_key, secret_value in SENSITIVE_ENV.items():
            self.assertNotIn(secret_key, dumped_env)
            self.assertNotIn(secret_value, dumped_env.values())
        self.assertEqual(dumped_env.get("LC_ALL"), "C")
        self.assertEqual(dumped_env.get("LANG"), "C")
        self.assertTrue(dumped_env.get("PATH"))
        self.assertTrue(dumped_env.get("TMPDIR"))
        self.assertTrue(dumped_env.get("HOME"))

    def test_build_poppler_env_strips_all_business_secrets(self) -> None:
        with patch.dict(os.environ, SENSITIVE_ENV, clear=False):
            env = build_poppler_env(temp_dir=self.root)
        self.assertEqual(set(env.keys()), {"PATH", "LC_ALL", "LANG", "HOME", "TMPDIR"})
        self._assert_no_secrets_in_env(env)
        self.assertEqual(env["HOME"], str(self.root))
        self.assertEqual(env["TMPDIR"], str(self.root))

    def test_all_three_poppler_entrypoints_strip_sensitive_env(self) -> None:
        with patch.dict(os.environ, SENSITIVE_ENV, clear=False):
            # 1) app/domains/files/validation.py::read_pdf_page_count
            validation_script = self._write_env_dump_script("fake_pdfinfo_validation.py", "Pages:          2\n")
            pages = read_pdf_page_count(b"%PDF-1.4\n", pdfinfo=str(validation_script))
            self.assertEqual(pages, 2)
            self._assert_no_secrets_in_env(
                json.loads((self.root / "fake_pdfinfo_validation.py.env.json").read_text(encoding="utf-8"))
            )

            # 2) app/infrastructure/pdf_crop.py::_run_poppler
            crop_script = self._write_env_dump_script("fake_pdfinfo_crop.py", "Page 1 MediaBox: 0 0 100 100\n")
            crop_out = self.root / "crop_info.txt"
            _run_poppler([str(crop_script)], crop_out, timeout=5.0)
            self.assertIn("MediaBox", crop_out.read_text(encoding="utf-8"))
            self._assert_no_secrets_in_env(
                json.loads((self.root / "fake_pdfinfo_crop.py.env.json").read_text(encoding="utf-8"))
            )

            # 3) app/services/document_ir/pdf_value_column_observer.py::_read_poppler
            observer_script = self._write_env_dump_script("fake_observer.py", "<doc/>")
            output = _read_poppler([str(observer_script)], max_bytes=1024)
            self.assertEqual(output, b"<doc/>")
            observer_env = json.loads((self.root / "fake_observer.py.env.json").read_text(encoding="utf-8"))
            self._assert_no_secrets_in_env(observer_env)
            # 确认每次观测调用使用独立短生命周期环境目录并在结束后销毁，不污染共享 TMPDIR。
            self.assertIn("poppler_obs_env_", observer_env["HOME"])
            self.assertEqual(observer_env["HOME"], observer_env["TMPDIR"])
            self.assertFalse(Path(observer_env["HOME"]).exists())

    def test_timeout_terminates_entire_process_group_including_grandchild(self) -> None:
        pid_file = self.root / "grandchild.pid"
        spawner = self.root / "spawn_sleeper.py"
        spawner.write_text(
            f"#!{sys.executable}\n"
            "import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            f"with open({str(pid_file)!r}, 'w', encoding='utf-8') as handle:\n"
            "    handle.write(str(child.pid))\n"
            "    handle.flush()\n"
            "time.sleep(30)\n",
            encoding="utf-8",
        )
        spawner.chmod(0o755)

        with self.assertRaises(subprocess.TimeoutExpired):
            run_poppler_capture([str(spawner)], timeout=0.6, max_output_bytes=1024, temp_dir=self.root)

        self.assertTrue(pid_file.exists(), "测试脚本应已记录孙进程 PID")
        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 2.0
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(grandchild_pid, 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.05)
        self.assertFalse(alive, "超时后整个进程组（含孙进程）必须已被终止")

    def test_output_limit_aborts_and_raises_limit_error(self) -> None:
        noisy = self.root / "noisy.py"
        noisy.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "sys.stdout.buffer.write(b'x' * 4096)\n",
            encoding="utf-8",
        )
        noisy.chmod(0o755)
        with self.assertRaises(PopplerOutputLimitError):
            run_poppler_capture([str(noisy)], timeout=5.0, max_output_bytes=128, temp_dir=self.root)

    def test_linux_prlimit_wrapping_respects_memory_setting_and_avoids_preexec_fn(self) -> None:
        wrapped = wrap_poppler_command_with_rlimits(
            ["/usr/bin/pdfinfo", "/tmp/a.pdf"],
            timeout=10.0,
            max_file_bytes=2 * 1024 * 1024,
            max_memory_bytes=2 * 1024 * 1024 * 1024,
            platform="linux",
            prlimit_path="/usr/bin/prlimit",
        )
        self.assertEqual(wrapped[0], "/usr/bin/prlimit")
        self.assertIn("--cpu=15", wrapped)
        self.assertIn("--fsize=2097152", wrapped)
        self.assertIn("--as=2147483648", wrapped)
        self.assertEqual(wrapped[-3:], ["--", "/usr/bin/pdfinfo", "/tmp/a.pdf"])

        # 环境变量或显式 0 可关闭 --as 虚拟地址空间限制，避免合法大 PDF 虚内存超限无法应急放宽。
        with patch.dict(os.environ, {"POPPLER_LINUX_MAX_MEMORY_BYTES": "0"}, clear=False):
            wrapped_no_as = wrap_poppler_command_with_rlimits(
                ["/usr/bin/pdftoppm", "/tmp/a.pdf"],
                timeout=10.0,
                max_file_bytes=64 * 1024 * 1024,
                platform="linux",
                prlimit_path="/usr/bin/prlimit",
            )
        self.assertFalse(any(flag.startswith("--as=") for flag in wrapped_no_as))
        self.assertEqual(Settings(_env_file=None, poppler_linux_max_memory_bytes=0).poppler_linux_max_memory_bytes, 0)
        # 防止误填 KB/MB（正值但小于 64 MiB）导致静默关闭 --as。
        with self.assertRaises(ValidationError):
            Settings(_env_file=None, poppler_linux_max_memory_bytes=2048)
        with self.assertRaises(ValueError):
            resolve_poppler_linux_max_memory_bytes(1024)

        # 非 Linux 平台不注入 prlimit，且 Popen 绝不传 preexec_fn。
        darwin_cmd = wrap_poppler_command_with_rlimits(
            ["/usr/bin/pdfinfo", "/tmp/a.pdf"],
            timeout=10.0,
            max_file_bytes=2 * 1024 * 1024,
            platform="darwin",
            prlimit_path="/usr/bin/prlimit",
        )
        self.assertEqual(darwin_cmd, ["/usr/bin/pdfinfo", "/tmp/a.pdf"])

        real_popen = subprocess.Popen
        popen_kwargs: list[dict] = []

        def spy_popen(*popen_args, **kwargs):
            popen_kwargs.append(dict(kwargs))
            return real_popen(*popen_args, **kwargs)

        ok_script = self._write_env_dump_script("ok_script.py", "ok")
        with patch("app.infrastructure.poppler_runner.subprocess.Popen", side_effect=spy_popen):
            rc, out = run_poppler_capture([str(ok_script)], timeout=5.0, max_output_bytes=64, temp_dir=self.root)
            self.assertEqual((rc, out), (0, b"ok"))
            out_file = self.root / "to_file.txt"
            self.assertEqual(run_poppler_to_file([str(ok_script)], out_file, timeout=5.0, temp_dir=self.root), 0)
        self.assertTrue(all("preexec_fn" not in kwargs for kwargs in popen_kwargs))

    def test_normal_exit_never_calls_killpg_after_reap(self) -> None:
        ok_script = self._write_env_dump_script("clean_exit.py", "clean")
        out_file = self.root / "clean.txt"
        with patch("app.infrastructure.poppler_runner.os.killpg") as killpg_spy:
            rc, out = run_poppler_capture([str(ok_script)], timeout=5.0, max_output_bytes=64, temp_dir=self.root)
            self.assertEqual((rc, out), (0, b"clean"))
            self.assertEqual(run_poppler_to_file([str(ok_script)], out_file, timeout=5.0, temp_dir=self.root), 0)
        killpg_spy.assert_not_called()
