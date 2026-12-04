#!/usr/bin/env python3
from __future__ import annotations

# scripts/dev/run_document_worker.py: PyCharm 友好的 document_jobs Celery Worker 入口。

import logging
import os
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
root_path = str(ROOT)
if root_path not in sys.path:
    sys.path.insert(0, root_path)

VENDOR_DIR = ROOT / ".python_packages"
if VENDOR_DIR.exists():
    vendor_path = str(VENDOR_DIR)
    if vendor_path not in sys.path:
        sys.path.insert(0, vendor_path)

from app.core.config import Settings
from app.infrastructure.pdf_crop import poppler_tools_available
from app.infrastructure.pdf_sandbox_client import build_pdf_sandbox_client
from app.workers.celery_app import create_celery_app


def _required_queue(name: str, value: str) -> str:
    queue = value.strip()
    if not queue:
        raise RuntimeError(f"{name} must be configured before starting document worker.")
    return queue


def build_worker_main_args(settings: Settings) -> list[str]:
    """Build Celery worker args for every queue used by document job execution."""

    queues = list(
        dict.fromkeys(
            [
                _required_queue("DOCUMENT_JOBS_CELERY_QUEUE", settings.document_jobs_celery_queue),
                _required_queue(
                    "DOCUMENT_JOBS_TRANSLATION_BATCH_CELERY_QUEUE",
                    settings.document_jobs_translation_batch_celery_queue,
                ),
            ]
        )
    )
    return [
        "worker",
        "--loglevel=INFO",
        "-Q",
        ",".join(queues),
    ]


def check_poppler_tools(
    settings: Settings,
    *,
    retry_attempts: int = 3,
    retry_interval_seconds: float = 1.0,
) -> None:
    """检查 Poppler 或远端 pdf-sandbox 可用性，避免任务拖到页面失败阶段才暴露问题。

    必须在启动入口检查：Celery 的 worker_ready 信号会捕获接收方异常，Worker 仍会继续运行。
    """

    if settings.pdf_sandbox_backend == "remote":
        client = build_pdf_sandbox_client(settings)
        attempts = max(1, retry_attempts)
        last_reason: str | None = "pdf_sandbox_unconfigured"
        for attempt in range(attempts):
            if client is None:
                break
            ready, last_reason = client.check_ready(timeout=2.0)
            if ready:
                return
            if last_reason == "pdf_sandbox_auth_failed" or attempt + 1 >= attempts:
                break
            if retry_interval_seconds > 0:
                time.sleep(retry_interval_seconds)
        message = f"远端 PDF 沙箱（PDF_SANDBOX_BACKEND=remote）不可用（{last_reason or 'unknown'}），PDF 校验、裁切与整页降级不可用。"
        if settings.production_like:
            raise RuntimeError(message)
        logging.getLogger(__name__).warning(message)
        return

    if poppler_tools_available():
        return
    message = "缺少 Poppler（pdfinfo、pdftoppm），图片回退和整页降级不可用。"
    if settings.production_like:
        raise RuntimeError(message)
    logging.getLogger(__name__).warning(message)


def ensure_worker_temp_dir() -> None:
    """当 Worker 显式配置了 TMPDIR（如持久化卷 /app/var/tmp）时确保目录存在。"""

    raw_tmpdir = os.environ.get("TMPDIR", "").strip()
    if raw_tmpdir:
        Path(raw_tmpdir).mkdir(parents=True, exist_ok=True)


def main() -> None:
    settings = Settings()
    ensure_worker_temp_dir()
    check_poppler_tools(settings)
    celery_app = create_celery_app(settings)
    celery_app.worker_main(build_worker_main_args(settings))


if __name__ == "__main__":
    main()
