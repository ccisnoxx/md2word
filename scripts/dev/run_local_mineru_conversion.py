#!/usr/bin/env python3
"""通过正式转换链路将一份本地 MinerU 结果包转换为 DOCX。"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Sequence


ROOT = Path(__file__).resolve().parents[2]
root_path = str(ROOT)
if root_path not in sys.path:
    sys.path.insert(0, root_path)

from loguru import logger

from app.clients.openai_sdk import DEFAULT_MODEL
from app.core.config import Settings
from app.core.conversion_config import APP_CONFIG
from app.services.document_ir.table_placeholder import PdfCropSource, checksum
from app.services.document_ir.table_value_column_review import TableValueColumnReviewError
from app.services.renderer.layout_plan import (
    LEGACY_LAYOUT_STRATEGY,
    SINGLE_COLUMN_LAYOUT_STRATEGY,
    STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
    is_single_column_strategy,
    normalize_layout_strategy,
)
from scripts.dev import formal_mineru_conversion


DEFAULT_INPUT_ENV = "MD2WORD_LOCAL_MINERU_INPUT"


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Convert a MinerU output directory or zip to DOCX through the official "
            "md2word conversion runtime."
        )
    )
    parser.add_argument(
        "input_path",
        nargs="?",
        default=None,
        help=f"MinerU output directory or zip. If omitted, {DEFAULT_INPUT_ENV} is used.",
    )
    parser.add_argument("--output", help="Output DOCX path. Defaults to the runtime output rule.")
    parser.add_argument("--source-pdf", type=Path, help="用于校核或裁图的原始 PDF。")
    parser.add_argument("--table-header-reviews", type=Path, help="绑定当前 PDF 和 MinerU 结果的表头校核 JSON。")
    parser.add_argument(
        "--table-value-column-reviews", type=Path,
        help="数值列核定 JSON，仅用于提供 --source-pdf 的原排版转换。",
    )
    parser.add_argument(
        "--auto-table-value-columns", action="store_true",
        help="用同源 PDF 的坐标证据自动核定数值列，仅用于提供 --source-pdf 的原排版转换。",
    )
    parser.add_argument("--template", help="Optional Word template path.")
    parser.add_argument("--layout-config", help="Optional template layout YAML path.")
    parser.add_argument("--subscript-config", help="Optional term/subscript YAML path.")
    parser.add_argument("--no-template", action="store_true", help="Generate without a Word template.")
    parser.add_argument(
        "--layout-strategy",
        choices=(
            STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
            SINGLE_COLUMN_LAYOUT_STRATEGY,
            LEGACY_LAYOUT_STRATEGY,
        ),
        default=Settings().default_render_layout_strategy,
        help="Word 输出排版策略，默认跟随服务端配置（strict_single_column/v1），可切回 single_column_flow/v1 或 legacy_source_layout/v1。",
    )
    parser.add_argument(
        "--allow-missing-asset-notices",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="无可用源图时是否允许对象级可见缺失提示（默认在单栏策略族下开启，legacy 策略下关闭）。",
    )
    parser.add_argument(
        "--use-mineru-header-footer",
        action="store_true",
        help="Use MinerU-detected headers and footers instead of template headers and footers.",
    )
    parser.add_argument(
        "--document-language",
        choices=("auto", "zh", "en", "ru"),
        default="auto",
        help="Document language override. Defaults to auto detection.",
    )
    parser.add_argument(
        "--translation-mode",
        choices=("direct", "en2zh", "ru2zh", "none", "llm_en_to_zh", "llm_ru_to_zh"),
        default="direct",
        help="direct/none generates the current language; en2zh/ru2zh translates first.",
    )
    parser.add_argument("--translation-request-output", help="Write the LLM translation request JSON.")
    parser.add_argument("--translation-response", help="Read an LLM translation response JSON.")
    parser.add_argument("--translation-trace-output", help="Write translation trace JSON evidence.")
    parser.add_argument(
        "--translation-model",
        default=APP_CONFIG.openai_model or DEFAULT_MODEL,
        help="Translation model for en2zh mode.",
    )
    parser.add_argument("--translation-api-key", help="Optional translation API key.")
    parser.add_argument("--translation-base-url", help="Optional OpenAI-compatible base URL.")
    parser.add_argument(
        "--translation-max-pages",
        type=int,
        default=APP_CONFIG.translation_max_pages,
        help=f"Translation batch page soft limit. Default: {APP_CONFIG.translation_max_pages}.",
    )
    parser.add_argument(
        "--translation-max-chars",
        type=int,
        default=APP_CONFIG.translation_max_chars,
        help=f"Translation batch char hard limit. Default: {APP_CONFIG.translation_max_chars}.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Loguru log level for local conversion diagnostics.",
    )
    return parser.parse_args(argv)


def normalize_translation_mode(mode: str | None) -> str:
    normalized = str(mode or "direct").strip().lower()
    if normalized in {"none", "direct", "zh2zh", "zh_to_zh"}:
        return "direct"
    if normalized in {"en2zh", "llm_en_to_zh", "en_to_zh"}:
        return "en2zh"
    if normalized in {"ru2zh", "llm_ru_to_zh", "ru_to_zh"}:
        return "ru2zh"
    raise ValueError(f"Unsupported translation_mode: {mode}")


def resolve_input_path(raw_input_path: str | None, *, environ: dict[str, str] | None = None) -> str:
    values = os.environ if environ is None else environ
    candidate = str(raw_input_path or values.get(DEFAULT_INPUT_ENV, "")).strip()
    if not candidate:
        raise ValueError(f"input_path is required; pass it as an argument or set {DEFAULT_INPUT_ENV}.")
    return candidate


def build_conversion_kwargs(args: argparse.Namespace, *, environ: dict[str, str] | None = None) -> dict[str, object]:
    layout_strategy = normalize_layout_strategy(getattr(args, "layout_strategy", None))
    allow_missing_asset_notices = getattr(args, "allow_missing_asset_notices", None)
    if allow_missing_asset_notices is None:
        allow_missing_asset_notices = is_single_column_strategy(layout_strategy)
    kwargs: dict[str, object] = {
        "input_path": resolve_input_path(args.input_path, environ=environ),
        "output_path": args.output,
        "template_path": args.template,
        "layout_config_path": args.layout_config,
        "subscript_config": args.subscript_config,
        "no_template": bool(args.no_template),
        "use_mineru_header_footer": bool(args.use_mineru_header_footer),
        "document_language": args.document_language,
        "layout_strategy": layout_strategy,
        "allow_missing_asset_notices": bool(allow_missing_asset_notices),
        "translation_mode": normalize_translation_mode(args.translation_mode),
        "translation_request_output": args.translation_request_output,
        "translation_response": args.translation_response,
        "translation_trace_output": args.translation_trace_output,
        "translation_model": args.translation_model,
        "translation_api_key": args.translation_api_key,
        "translation_base_url": args.translation_base_url,
        "translation_max_pages": args.translation_max_pages,
        "translation_max_chars": args.translation_max_chars,
    }
    if args.table_header_reviews is not None:
        if args.source_pdf is None:
            raise ValueError("使用表头校核记录时必须提供 --source-pdf。")
        kwargs["table_header_reviews"] = formal_mineru_conversion.parse_table_header_reviews(
            args.table_header_reviews.expanduser().read_bytes()
        )
    if args.table_value_column_reviews is not None:
        if args.source_pdf is None:
            raise TableValueColumnReviewError("pdf_source")
        kwargs["table_value_column_reviews"] = formal_mineru_conversion.parse_table_value_column_reviews(
            args.table_value_column_reviews.expanduser().read_bytes()
        )
    if args.auto_table_value_columns:
        kwargs["auto_table_value_columns"] = True
    if args.source_pdf is not None:
        content = args.source_pdf.expanduser().read_bytes()
        kwargs["placeholder_source"] = PdfCropSource(
            formal_mineru_conversion.LOCAL_SOURCE_FILE_ID, checksum(content), content
        )
    return kwargs


def configure_logging(level_name: str) -> None:
    logger.remove()
    logger.add(
        sink=sys.stderr,
        level=level_name,
        format=(
            "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | "
            "<level>{level: <8}</level> | <cyan>{name}</cyan>:<cyan>{function}</cyan>:"
            "<cyan>{line}</cyan> - <level>{message}</level>"
        ),
        colorize=True,
        backtrace=False,
        diagnose=False,
    )


def main(argv: Sequence[str] | None = None) -> None:
    args = parse_args(argv)
    configure_logging(args.log_level)
    try:
        result = formal_mineru_conversion.run_conversion(**build_conversion_kwargs(args))
    except (OSError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.auto_table_value_columns:
        evidence = result.renderer_metadata["table_evidence"]
        certified_count = sum(
            "pdf_binding_sha256" in correction
            for table in evidence["tables"]
            for correction in table.get("value_column_corrections", ())
        )
        blockers = evidence["counts"]["blocker_count"]
        logger.log("WARNING" if blockers else "INFO",
                   "Word 认证通过的 PDF 数值列修正 {} 处，需人工核定 {} 处。表格质量 {}，剩余阻断项 {}。",
                   certified_count, len(result.pdf_value_column_unresolved), evidence["status"], blockers)
        for issue in result.pdf_value_column_unresolved:
            logger.warning("需人工核定片段 {} 的源行 {}、源格 {}（零基），发现 {}，原因为 {}。",
                           issue.fragment_id, issue.source_row_index, issue.source_cell_index,
                           issue.finding_id, issue.reason)
    elif args.table_value_column_reviews is not None:
        evidence = result.renderer_metadata["table_evidence"]
        blockers = evidence["counts"]["blocker_count"]
        logger.log("WARNING" if blockers else "INFO",
                   "已应用数值列核定，表格质量为 {}，剩余阻断项 {}。", evidence["status"], blockers)


if __name__ == "__main__":
    main()
