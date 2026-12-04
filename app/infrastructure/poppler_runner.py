from __future__ import annotations

# app/infrastructure/poppler_runner.py: 统一收口 Poppler 原生子进程的最小环境、prlimit 资源上限与无竞态进程组清理。

import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from threading import Event, Lock, Timer
import time
from typing import Any

try:  # pragma: no cover - Windows 等非 POSIX 环境降级跳过硬限读取。
    import resource
except ImportError:  # pragma: no cover
    resource = None  # type: ignore[assignment]


DEFAULT_POPPLER_MAX_OPEN_FILES = 128
MIN_POPPLER_LINUX_MAX_MEMORY_BYTES = 64 * 1024 * 1024  # 64 MiB 下限，防误填 KB/MB 静默失效
DEFAULT_POPPLER_LINUX_MAX_MEMORY_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB VSZ（可通过环境变量覆盖或设 0 关闭）


class PopplerOutputLimitError(RuntimeError):
    """Poppler 子进程输出超过允许字节上限，已中止进程组。"""


def build_poppler_env(*, temp_dir: Path | None = None) -> dict[str, str]:
    """构造最小白名单环境变量，彻底剥离数据库、JWT、MinerU、LLM 与对象存储密钥。"""

    resolved_temp = str(temp_dir) if temp_dir is not None else tempfile.gettempdir()
    return {
        "PATH": os.environ.get("PATH") or "/usr/bin:/bin",
        "LC_ALL": "C",
        "LANG": "C",
        "HOME": resolved_temp,
        "TMPDIR": resolved_temp,
    }


def resolve_poppler_linux_max_memory_bytes(override: int | None = None) -> int:
    """解析 Linux 下 Poppler 虚拟地址空间上限（字节）；0 表示禁用 --as，正值不得低于 64 MiB。"""

    if override is not None:
        resolved = int(override)
    else:
        raw = os.environ.get("POPPLER_LINUX_MAX_MEMORY_BYTES", "").strip()
        if not raw:
            return DEFAULT_POPPLER_LINUX_MAX_MEMORY_BYTES
        try:
            resolved = int(raw)
        except ValueError as exc:
            raise ValueError("POPPLER_LINUX_MAX_MEMORY_BYTES 必须为整数。") from exc
    if resolved == 0:
        return 0
    if resolved < MIN_POPPLER_LINUX_MAX_MEMORY_BYTES:
        raise ValueError(
            f"POPPLER_LINUX_MAX_MEMORY_BYTES 必须为 0（关闭）或至少 {MIN_POPPLER_LINUX_MAX_MEMORY_BYTES} bytes（64 MiB）。"
        )
    return resolved


def _clamp_rlimit(limit_name: str, target: int, floor: int) -> int | None:
    if resource is None or not hasattr(resource, limit_name):
        return target if target >= floor else None
    key = getattr(resource, limit_name)
    try:
        _soft, hard = resource.getrlimit(key)
    except (OSError, ValueError):
        return target if target >= floor else None
    bound = target if hard == resource.RLIM_INFINITY else min(target, hard)
    return bound if bound >= floor else None


def wrap_poppler_command_with_rlimits(
    args: Sequence[str],
    *,
    timeout: float,
    max_file_bytes: int,
    max_open_files: int = DEFAULT_POPPLER_MAX_OPEN_FILES,
    max_memory_bytes: int | None = None,
    platform: str | None = None,
    prlimit_path: str | None = None,
) -> list[str]:
    """在 Linux 下使用外部 prlimit 施加资源上限，完全避免多线程进程中 Popen(preexec_fn=...) 的 fork 死锁。"""

    command = list(args)
    resolved_platform = platform if platform is not None else sys.platform
    if not resolved_platform.startswith("linux"):
        return command
    prlimit_bin = prlimit_path if prlimit_path is not None else shutil.which("prlimit")
    if not prlimit_bin:
        return command

    cpu_seconds = _clamp_rlimit("RLIMIT_CPU", max(5, math.ceil(max(0.1, timeout)) + 5), 1)
    file_bytes = _clamp_rlimit("RLIMIT_FSIZE", max(1024 * 1024, max_file_bytes), 1024 * 1024)
    open_files = _clamp_rlimit("RLIMIT_NOFILE", max_open_files, 32) if max_open_files >= 32 else None
    resolved_memory = resolve_poppler_linux_max_memory_bytes(max_memory_bytes)
    as_bytes = (
        _clamp_rlimit("RLIMIT_AS", resolved_memory, 64 * 1024 * 1024)
        if resolved_memory > 0
        else None
    )

    prlimit_flags: list[str] = []
    if cpu_seconds is not None:
        prlimit_flags.append(f"--cpu={cpu_seconds}")
    if file_bytes is not None:
        prlimit_flags.append(f"--fsize={file_bytes}")
    if open_files is not None:
        prlimit_flags.append(f"--nofile={open_files}")
    if as_bytes is not None:
        prlimit_flags.append(f"--as={as_bytes}")
    if not prlimit_flags:
        return command
    return [prlimit_bin, *prlimit_flags, "--", *command]


class _ProcessGroupGuard:
    """串行化进程组清理与 waitpid 回收，确保绝不对已回收的 PID 发送 killpg。"""

    def __init__(self, process: subprocess.Popen[Any]) -> None:
        self._process = process
        self._lock = Lock()
        self._reaped = False

    def mark_reaped(self) -> None:
        with self._lock:
            self._reaped = True

    def terminate_and_reap(self, *, grace_seconds: float = 0.2) -> None:
        with self._lock:
            if self._reaped:
                return
            self._send_group_signal(signal.SIGTERM)
            if grace_seconds > 0:
                time.sleep(min(grace_seconds, 0.2))
            # 在调用 waitpid 回收主子进程 PID 前发送 SIGKILL，确保整组终止且 PID 尚未归还内核。
            self._send_group_signal(signal.SIGKILL)
            try:
                self._process.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
            self._reaped = True

    def _send_group_signal(self, sig: int) -> None:
        if hasattr(os, "killpg"):
            try:
                os.killpg(self._process.pid, sig)
            except OSError:
                pass
        elif self._process.poll() is None:
            try:
                if sig == signal.SIGTERM:
                    self._process.terminate()
                else:
                    self._process.kill()
            except OSError:
                pass


def run_poppler_capture(
    args: Sequence[str],
    *,
    timeout: float,
    max_output_bytes: int,
    temp_dir: Path | None = None,
    capture_stderr: bool = False,
    max_file_bytes: int = 2 * 1024 * 1024,
    max_memory_bytes: int | None = None,
) -> tuple[int, bytes]:
    """在最小环境、外部 prlimit 与无竞态进程组守卫下执行 Poppler 子进程并有界读取输出。"""

    command = wrap_poppler_command_with_rlimits(
        args,
        timeout=timeout,
        max_file_bytes=max_file_bytes,
        max_memory_bytes=max_memory_bytes,
    )
    timed_out = Event()
    deadline = time.monotonic() + timeout
    with subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL if capture_stderr else subprocess.PIPE,
        stderr=subprocess.PIPE if capture_stderr else subprocess.DEVNULL,
        env=build_poppler_env(temp_dir=temp_dir),
        shell=False,
        start_new_session=True,
    ) as process:
        guard = _ProcessGroupGuard(process)
        stream = process.stderr if capture_stderr else process.stdout
        assert stream is not None

        def _on_timeout() -> None:
            timed_out.set()
            guard.terminate_and_reap(grace_seconds=0.1)

        timer = Timer(timeout, _on_timeout)
        timer.start()
        try:
            output = stream.read(max_output_bytes + 1)
            timer.cancel()
            timer.join()
            if timed_out.is_set():
                raise subprocess.TimeoutExpired(list(args), timeout)
            if len(output) > max_output_bytes:
                guard.terminate_and_reap(grace_seconds=0.1)
                raise PopplerOutputLimitError("Poppler 子进程输出超过允许字节上限。")
            remaining = max(0.05, deadline - time.monotonic())
            try:
                return_code = process.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                guard.terminate_and_reap(grace_seconds=0.1)
                raise subprocess.TimeoutExpired(list(args), timeout) from None
            guard.mark_reaped()
            return return_code, output
        finally:
            timer.cancel()
            timer.join()
            guard.terminate_and_reap(grace_seconds=0.1)


def run_poppler_to_file(
    args: Sequence[str],
    output_path: Path,
    *,
    timeout: float,
    temp_dir: Path | None = None,
    max_file_bytes: int = 64 * 1024 * 1024,
    max_memory_bytes: int | None = None,
) -> int:
    """在最小环境与外部 prlimit 下执行 Poppler 子进程并将 stdout 写入目标文件。"""

    command = wrap_poppler_command_with_rlimits(
        args,
        timeout=timeout,
        max_file_bytes=max_file_bytes,
        max_memory_bytes=max_memory_bytes,
    )
    with output_path.open("wb") as stream:
        with subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=stream,
            stderr=subprocess.DEVNULL,
            env=build_poppler_env(temp_dir=temp_dir or output_path.parent),
            shell=False,
            start_new_session=True,
        ) as process:
            guard = _ProcessGroupGuard(process)
            try:
                return_code = process.wait(timeout=timeout)
                guard.mark_reaped()
                return return_code
            except subprocess.TimeoutExpired:
                guard.terminate_and_reap(grace_seconds=0.1)
                raise
            finally:
                guard.terminate_and_reap(grace_seconds=0.1)
