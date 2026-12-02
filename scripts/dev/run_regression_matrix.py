#!/usr/bin/env python3
"""按需本地固定回归矩阵运行器（非自动 CI / 非合并门禁）。

严格遵守仓库根目录 AGENTS.md 边界：
- 本工具仅供开发者或 Codex 在本地按需执行，不配置 GitHub Actions、分支保护或自动合并门禁；
- 绑定当前 Git 提交 SHA 与工作区脏状态，输出脱敏的 summary.json 与 report.md；
- 显式声明未覆盖的外部基础设施与人工客户端视觉检查项，绝不把离线通过冒充全量签收。
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any, Sequence
import zipfile

from PIL import Image


REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.dev import run_corpus_audit


MATRIX_SCHEMA_VERSION = "local-regression-matrix/v1"
DEFAULT_OUTPUT_ROOT = REPO_ROOT / "tests" / "tmp" / "regression_matrix"

HIGH_RISK_AND_MATRIX_UNITTEST_TARGETS: tuple[str, ...] = (
    "tests.test_docx_physical_audit",
    "tests.test_datasheet_semantics_and_corpus_audit",
    "tests.test_combination_regression_matrix",
    "tests.test_fault_injection_regression_matrix",
    "tests.test_render_preflight_and_allowlist",
    "tests.test_generation_budget_split",
    "tests.test_table_layout_policy_and_landscape",
    "tests.test_table_editable_transcript_fallback",
    "tests.test_image_caption_and_budget",
    "tests.test_translation_oversized_item_split",
    "tests.test_translation_table_context",
    "tests.test_large_doc_review_locate_and_limits",
    "tests.test_s3_physical_deletion",
    "tests.test_document_job_deletion_state_machine",
    "tests.test_orphan_artifact_reconciliation",
    "tests.test_document_job_cancellation_settlement",
    "tests.test_startup_recovery_readiness",
)

UNVERIFIED_EXTERNAL_SCOPE: tuple[str, ...] = (
    "真实外部基础设施：MySQL、S3 对象存储与 Celery 分布式 Worker 集群联调",
    "真实外部解析与模型：MinerU 在线解析 API 与真实 LLM Provider 翻译语义质量",
    "真实浏览器端到端：Playwright 浏览器交互与视觉回归",
    "人工客户端逐页验收：Microsoft Word / WPS / 受控预览渲染器（表格可编辑性、图片比例、长图注、分页与空白页、页眉页脚、译文技术 token）",
)


@dataclass(frozen=True, slots=True)
class MatrixStepResult:
    """单个回归步骤的脱敏执行结论。"""

    name: str
    ok: bool
    returncode: int
    elapsed_sec: float
    summary: str
    details: str = ""


def _sanitize_text(text: str, *, max_chars: int = 1200) -> str:
    """脱敏输出中的本机主目录与仓库绝对路径并限制长度。"""
    cleaned = text
    home_str = str(Path.home())
    repo_str = str(REPO_ROOT)
    if repo_str:
        cleaned = cleaned.replace(repo_str, "${REPO_ROOT}")
    if home_str:
        cleaned = cleaned.replace(home_str, "~")
    cleaned = cleaned.strip()
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars] + "...(truncated)"
    return cleaned


def collect_git_metadata() -> dict[str, Any]:
    """采集当前仓库 HEAD SHA、分支名与脏工作区标记（不暴露本机路径）。"""

    def _run_git(*args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=REPO_ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""

    head_sha = _run_git("rev-parse", "HEAD") or "unknown"
    branch = _run_git("rev-parse", "--abbrev-ref", "HEAD") or "unknown"
    dirty = bool(_run_git("status", "--porcelain"))
    return {
        "head_sha": head_sha,
        "branch": branch,
        "dirty": dirty,
    }


def _run_subprocess_step(
    name: str,
    cmd: Sequence[str],
    *,
    timeout_sec: int = 600,
) -> MatrixStepResult:
    started = time.perf_counter()
    try:
        proc = subprocess.run(
            list(cmd),
            cwd=REPO_ROOT,
            text=True,
            capture_output=True,
            timeout=timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired:
        elapsed = round(time.perf_counter() - started, 3)
        return MatrixStepResult(
            name=name,
            ok=False,
            returncode=124,
            elapsed_sec=elapsed,
            summary=f"步骤超时（>{timeout_sec}s）。",
        )
    except OSError as exc:
        elapsed = round(time.perf_counter() - started, 3)
        return MatrixStepResult(
            name=name,
            ok=False,
            returncode=127,
            elapsed_sec=elapsed,
            summary=f"命令不可执行：{type(exc).__name__}",
        )

    elapsed = round(time.perf_counter() - started, 3)
    combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part).strip()
    if proc.returncode == 0:
        stdout_lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
        stderr_lines = [line.strip() for line in (proc.stderr or "").splitlines() if line.strip()]
        last_line = stdout_lines[-1] if stdout_lines else (stderr_lines[-1] if stderr_lines else "PASS")
        return MatrixStepResult(
            name=name,
            ok=True,
            returncode=0,
            elapsed_sec=elapsed,
            summary=_sanitize_text(last_line, max_chars=240),
        )
    tail_lines = "\n".join(combined.splitlines()[-20:]) if combined else "命令返回非零退出码。"
    return MatrixStepResult(
        name=name,
        ok=False,
        returncode=proc.returncode,
        elapsed_sec=elapsed,
        summary=f"步骤失败（exit={proc.returncode}）。",
        details=_sanitize_text(tail_lines),
    )


def _make_png_bytes(width: int = 160, height: int = 100) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (width, height), color=(40, 110, 180)).save(buf, format="PNG")
    return buf.getvalue()


def _seed_synthetic_corpus(corpus_dir: Path) -> None:
    """在临时目录生成覆盖 legacy、v2（含宽表/图片/公式）与 v2_premerged 的纯脱敏合成语料。"""
    # 1. legacy 样本
    legacy_dir = corpus_dir / "synthetic_legacy"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    legacy_blocks = [
        {"type": "text", "text": "1. Legacy Overview", "text_level": 1, "page_idx": 0, "bbox": [40, 40, 400, 66]},
        {"type": "text", "text": "Legacy body text at 3.3 V supply.", "page_idx": 0, "bbox": [40, 80, 500, 110]},
        {
            "type": "table",
            "table_body": "<table><tr><th>Pin</th><th>Name</th></tr><tr><td>1</td><td>VDD</td></tr></table>",
            "table_caption": ["Table 1 Legacy Pinout"],
            "page_idx": 0,
            "bbox": [40, 130, 500, 240],
        },
    ]
    (legacy_dir / "sample_content_list.json").write_text(json.dumps(legacy_blocks), encoding="utf-8")

    # 2. v2 样本（含 12 列超宽表、图片与公式）
    v2_dir = corpus_dir / "synthetic_v2"
    (v2_dir / "images").mkdir(parents=True, exist_ok=True)
    (v2_dir / "images" / "fig1.png").write_bytes(_make_png_bytes())
    wide_headers = "".join(f"<th>Col{i}</th>" for i in range(12))
    wide_row = "".join(f"<td>{i + 1}.0 mV</td>" for i in range(12))
    v2_pages = [[
        {
            "type": "title",
            "bbox": [40, 30, 480, 60],
            "content": {"title_content": [{"type": "text", "content": "1. Synthetic Datasheet"}], "level": 1},
        },
        {
            "type": "paragraph",
            "bbox": [40, 75, 520, 110],
            "content": {
                "paragraph_content": [
                    {"type": "text", "content": r"Precision amplifier gain $G = \frac{R_f}{R_i} + 1$ at 5 V."}
                ]
            },
        },
        {
            "type": "image",
            "bbox": [40, 125, 320, 240],
            "content": {
                "image_source": {"path": "images/fig1.png"},
                "image_caption": [{"type": "text", "content": "Figure 1 Functional Diagram"}],
            },
        },
        {
            "type": "table",
            "bbox": [40, 260, 560, 380],
            "content": {
                "table_caption": [{"type": "text", "content": "Table 1 Wide Matrix"}],
                "html": f"<table><tr>{wide_headers}</tr><tr>{wide_row}</tr></table>",
            },
        },
        {
            "type": "paragraph",
            "bbox": [40, 400, 520, 435],
            "content": {"paragraph_content": [{"type": "text", "content": "本节说明宽表横向节之后恢复纵向正文。"}]},
        },
    ]]
    (v2_dir / "sample_content_list_v2.json").write_text(
        json.dumps(v2_pages, ensure_ascii=False), encoding="utf-8",
    )

    # 3. v2_premerged 样本（zip + layout.json）
    p0_pre = "<table><tr><th>Pin</th><th>Name</th></tr><tr><td>1</td><td>VDD</td></tr></table>"
    p1_pre = "<table><tr><th>Pin</th><th>Name</th></tr><tr><td>2</td><td>GND</td></tr></table>"
    merged = (
        "<table><tr><th>Pin</th><th>Name</th></tr>"
        "<tr><td>1</td><td>VDD</td></tr>"
        "<tr><td>2</td><td>GND</td></tr></table>"
    )
    premerged_pages = [
        [
            {"type": "paragraph", "bbox": [40, 20, 960, 70], "content": {"paragraph_content": [{"type": "text", "content": "Before premerged table."}]}},
            {"type": "table", "bbox": [80, 100, 920, 620], "content": {"table_caption": [{"type": "text", "content": "Table 1 Pin Map"}], "html": merged, "image_source": {"path": "images/"}}},
        ],
        [
            {"type": "table", "bbox": [80, 100, 920, 380], "content": {"html": "", "image_source": {"path": "images/"}}},
            {"type": "paragraph", "bbox": [40, 440, 960, 500], "content": {"paragraph_content": [{"type": "text", "content": "After premerged table."}]}},
        ],
    ]

    def _ltbl(idx: int, bbox: list[int], html_val: str | None, *, caption: str | None = None, deleted: bool = False):
        children = []
        if caption:
            children.append({"type": "table_caption", "lines": [{"spans": [{"type": "text", "content": caption}]}]})
        body: dict[str, Any] = {
            "type": "table_body",
            "index": idx,
            "bbox": bbox,
            "lines": [] if deleted else [{"spans": [{"type": "table", "html": html_val}]}],
        }
        if deleted:
            body["lines_deleted"] = True
        children.append(body)
        return {"type": "table", "index": idx, "bbox": bbox, "blocks": children}

    layout = {
        "_version_name": "3.4.4",
        "pdf_info": [
            {
                "page_idx": 0,
                "page_size": [500, 800],
                "preproc_blocks": [_ltbl(0, [40, 80, 460, 496], p0_pre, caption="Table 1 Pin Map")],
                "para_blocks": [_ltbl(0, [40, 80, 460, 496], merged, caption="Table 1 Pin Map")],
            },
            {
                "page_idx": 1,
                "page_size": [500, 800],
                "preproc_blocks": [_ltbl(0, [40, 80, 460, 304], p1_pre)],
                "para_blocks": [_ltbl(0, [40, 80, 460, 304], None, deleted=True)],
            },
        ],
    }
    with zipfile.ZipFile(corpus_dir / "synthetic_premerged.zip", "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("sample_content_list_v2.json", json.dumps(premerged_pages))
        archive.writestr("layout.json", json.dumps(layout))


def run_synthetic_corpus_audit_step() -> MatrixStepResult:
    """运行内置脱敏合成语料（legacy + v2 + v2_premerged × 五模式）严格巡检与 9 项实物检查。"""
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="matrix_synth_corpus_") as tmp:
        tmp_dir = Path(tmp)
        corpus_dir = tmp_dir / "corpus"
        out_dir = tmp_dir / "audit_out"
        _seed_synthetic_corpus(corpus_dir)
        summary, diff, _report = run_corpus_audit.run_corpus_audit(
            corpus_dir=corpus_dir,
            output_dir=out_dir,
            modes=run_corpus_audit.ALL_AUDIT_MODES,
            table_context_mode="best_effort",
            write_docx=False,
            strict=True,
        )
        failures = run_corpus_audit.evaluate_audit_gate(
            summary,
            diff,
            strict=True,
            fail_on_regression=False,
            filtered=False,
        )
    elapsed = round(time.perf_counter() - started, 3)
    totals = summary["totals"]
    fmt = totals.get("format_counts") or {}
    ok = (len(failures) == 0 and totals.get("sample_count") == 15)
    summary_text = (
        f"样本×模式={totals.get('sample_count')}（persisted={totals.get('persisted_passed')}, "
        f"physical={totals.get('physical_passed')}, v2={fmt.get('v2', 0)}/legacy={fmt.get('legacy', 0)}/"
        f"premerged={fmt.get('v2_premerged', 0)}）"
    )
    details = "" if ok else _sanitize_text(json.dumps(failures, ensure_ascii=False))
    return MatrixStepResult(
        name="synthetic-corpus-audit-strict",
        ok=ok,
        returncode=0 if ok else 2,
        elapsed_sec=elapsed,
        summary=summary_text,
        details=details,
    )


def run_regression_matrix(
    *,
    profile: str = "quick",
    output_dir: Path | None = None,
    skip_frontend: bool = False,
    corpus_dir: Path | None = None,
    corpus_baseline: Path | None = None,
    corpus_modes: tuple[str, ...] = ("direct",),
    table_context_mode: str = "best_effort",
    only_steps: tuple[str, ...] = (),
) -> tuple[dict[str, Any], str, Path]:
    """按选定 Profile 执行本地回归矩阵，并将脱敏 summary.json 与 report.md 落盘。"""
    selected_filter = set(only_steps)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target_dir = (
        output_dir.expanduser().resolve()
        if output_dir is not None
        else (DEFAULT_OUTPUT_ROOT / timestamp).resolve()
    )
    target_dir.mkdir(parents=True, exist_ok=True)

    git_meta = collect_git_metadata()
    steps: list[MatrixStepResult] = []

    def _should_run(step_name: str) -> bool:
        return not selected_filter or step_name in selected_filter

    if _should_run("python-compile"):
        steps.append(
            _run_subprocess_step(
                "python-compile",
                [sys.executable, "-m", "compileall", "-q", "app", "scripts/dev", "scripts/ops"],
            )
        )

    if _should_run("openapi-check"):
        steps.append(
            _run_subprocess_step(
                "openapi-check",
                [sys.executable, "scripts/ops/export_openapi.py", "--check"],
            )
        )

    if _should_run("high-risk-and-matrix-tests"):
        steps.append(
            _run_subprocess_step(
                "high-risk-and-matrix-tests",
                [sys.executable, "-m", "unittest", *HIGH_RISK_AND_MATRIX_UNITTEST_TARGETS],
                timeout_sec=600,
            )
        )

    if _should_run("synthetic-corpus-audit-strict"):
        steps.append(run_synthetic_corpus_audit_step())

    if profile == "full":
        if not skip_frontend and _should_run("frontend-unit-tests"):
            steps.append(
                _run_subprocess_step(
                    "frontend-unit-tests",
                    ["npm", "--prefix", "frontend", "run", "test:unit"],
                )
            )
        if not skip_frontend and _should_run("frontend-typecheck-and-build"):
            steps.append(
                _run_subprocess_step(
                    "frontend-typecheck-and-build",
                    ["npm", "--prefix", "frontend", "run", "build"],
                )
            )
        if corpus_dir is not None and _should_run("external-corpus-audit-strict"):
            ext_out = target_dir / "external_corpus_audit"
            cmd = [
                sys.executable,
                "scripts/dev/run_corpus_audit.py",
                "--corpus-dir",
                str(corpus_dir.expanduser().resolve()),
                "--output-dir",
                str(ext_out),
                "--table-context-mode",
                table_context_mode,
                "--strict",
                "--no-write-docx",
            ]
            for mode in corpus_modes:
                cmd.extend(["--mode", mode])
            if corpus_baseline is not None:
                cmd.extend(["--baseline", str(corpus_baseline.expanduser().resolve()), "--fail-on-regression"])
            steps.append(_run_subprocess_step("external-corpus-audit-strict", cmd, timeout_sec=900))

    overall_ok = bool(steps) and all(step.ok for step in steps)
    payload: dict[str, Any] = {
        "schema_version": MATRIX_SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "profile": profile,
        "git": git_meta,
        "ok": overall_ok,
        "step_count": len(steps),
        "passed_count": sum(1 for step in steps if step.ok),
        "failed_count": sum(1 for step in steps if not step.ok),
        "steps": [asdict(step) for step in steps],
        "unverified_external_scope": list(UNVERIFIED_EXTERNAL_SCOPE),
    }
    report_md = render_markdown_report(payload)
    (target_dir / "summary.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (target_dir / "report.md").write_text(report_md, encoding="utf-8")
    return payload, report_md, target_dir


def render_markdown_report(payload: dict[str, Any]) -> str:
    """生成人类可读的本地回归矩阵 Markdown 报告。"""
    git_meta = payload.get("git") or {}
    status_label = "PASS" if payload.get("ok") else "FAIL"
    lines: list[str] = [
        f"# 本地固定回归矩阵报告（{payload.get('profile')}）",
        "",
        f"- 总结论：**{status_label}**（通过 `{payload.get('passed_count')}/{payload.get('step_count')}`）",
        f"- Git 提交：`{git_meta.get('head_sha')}`（分支：`{git_meta.get('branch')}`，工作区脏：`{git_meta.get('dirty')}`）",
        f"- 生成时间：`{payload.get('generated_at')}`",
        "- 性质说明：按需本地执行工具（遵循 `AGENTS.md`，非 GitHub Actions / 非自动合并门禁）",
        "",
        "## 1. 分项执行结果",
        "",
        "| 步骤 | 状态 | 退出码 | 耗时(s) | 摘要 |",
        "|---|---|---|---|---|",
    ]
    for step in payload.get("steps") or []:
        mark = "PASS" if step.get("ok") else "FAIL"
        lines.append(
            f"| `{step['name']}` | {mark} | `{step['returncode']}` | `{step['elapsed_sec']}` | {step.get('summary', '')} |"
        )

    failed_steps = [step for step in (payload.get("steps") or []) if not step.get("ok") and step.get("details")]
    if failed_steps:
        lines.extend(["", "## 2. 失败步骤脱敏详情", ""])
        for step in failed_steps:
            lines.append(f"### `{step['name']}`")
            lines.append("```text")
            lines.append(str(step["details"]))
            lines.append("```")
            lines.append("")

    lines.extend(["", "## 3. 未覆盖的外部与人工验收范围", ""])
    for item in payload.get("unverified_external_scope") or []:
        lines.append(f"- {item}")
    lines.append("")
    return "\n".join(lines)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="按需本地运行固定组合回归矩阵并输出含 Git SHA 的脱敏报告（非 CI 门禁）。",
    )
    parser.add_argument(
        "--profile",
        default="quick",
        choices=("quick", "full"),
        help="执行档位：quick（默认，后端核心矩阵+合成多格式多模式语料巡检）或 full（追加前端与可选仓外语料）",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="报告输出目录（默认 tests/tmp/regression_matrix/<UTC时间戳>）",
    )
    parser.add_argument(
        "--skip-frontend",
        action="store_true",
        help="在 full 档位跳过前端 Vitest 与 vue-tsc/build",
    )
    parser.add_argument(
        "--corpus-dir",
        default=None,
        help="可选：在 full 档位追加仓外真实 MinerU 样本目录严格巡检",
    )
    parser.add_argument(
        "--corpus-baseline",
        default=None,
        help="可选：配合 --corpus-dir 使用的历史基线 JSON 路径",
    )
    parser.add_argument(
        "--corpus-mode",
        action="append",
        default=[],
        choices=(*run_corpus_audit.ALL_AUDIT_MODES, "all"),
        help="可选：配合 --corpus-dir 指定巡检模式（默认 direct）",
    )
    parser.add_argument(
        "--table-context-mode",
        default="best_effort",
        choices=run_corpus_audit.SUPPORTED_TABLE_CONTEXT_MODES,
        help="可选：配合仓外语料翻译模式的表格上下文策略（默认 best_effort）",
    )
    parser.add_argument(
        "--only-step",
        action="append",
        default=[],
        help="仅执行指定名称的步骤（可重复传入，用于定向复跑或测试）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="向 stdout 输出 JSON 汇总而非 Markdown 报告",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    corpus_modes = run_corpus_audit.normalize_audit_modes(args.corpus_mode) if args.corpus_mode else ("direct",)
    payload, report_md, _target_dir = run_regression_matrix(
        profile=args.profile,
        output_dir=Path(args.output_dir) if args.output_dir else None,
        skip_frontend=bool(args.skip_frontend),
        corpus_dir=Path(args.corpus_dir) if args.corpus_dir else None,
        corpus_baseline=Path(args.corpus_baseline) if args.corpus_baseline else None,
        corpus_modes=corpus_modes,
        table_context_mode=args.table_context_mode,
        only_steps=tuple(args.only_step or ()),
    )
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(report_md, end="")
    return 0 if payload["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
