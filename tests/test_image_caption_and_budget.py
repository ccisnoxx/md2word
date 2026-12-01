"""第二批 Phase B & C（P2-04/P2-05）专项回归测试：组图长图注分页解耦与图片双层资源预算。"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import struct
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from docx.oxml.ns import qn
from PIL import Image

from app.conversion.docx_rules.formula import canonical_sha256
from app.services.document_ir.artifact_validator import MinerUArtifactValidationError
from app.services.document_ir.integrity import DocumentIntegrityError
from app.services.document_ir.mineru_converter import MinerUToDocumentIRService
from app.services.document_ir.mineru_package import ImageResourceBudget
from app.services.document_ir.models import (
    DocumentIR,
    DocumentIRAsset,
    DocumentIRBlock,
    DocumentIRBlockLayout,
    DocumentIRMetadata,
    DocumentIRPage,
)
from app.services.renderer.errors import ImageRenderError
from app.services.renderer.image_evidence import (
    SINGLE_COLUMN_SIZING_POLICY_V1,
    SINGLE_COLUMN_SIZING_POLICY_V2,
    _keep_next,
    verify_image_report,
)
from app.services.renderer.layout_plan import (
    SINGLE_COLUMN_LAYOUT_STRATEGY,
    STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
)
from app.services.renderer.render_evidence import (
    build_renderer_evidence,
    validate_persisted_renderer_content,
)
from app.services.renderer.render_evidence_validation import ensure_renderer_integrity
from app.services.renderer.render_preparation import preflight_single_column_render_objects
from app.services.renderer.word_renderer import DocumentIRRenderOptions, DocumentIRWordRenderer

_W_NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}


def _make_png(width: int, height: int, *, color: tuple[int, int, int] = (40, 90, 140), dpi: tuple[int, int] = (144, 144)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG", dpi=dpi)
    return buf.getvalue()


def _make_jpeg(width: int, height: int, *, color: tuple[int, int, int] = (120, 80, 60)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def _make_fake_huge_png_header(width: int, height: int) -> bytes:
    """构造极小体积但 IHDR 声明超大像素的伪造 PNG，用于验证硬解压炸弹在 decode 前被拒收。"""
    def _chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack("!I", len(data)) + kind + data + struct.pack("!I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    ihdr = struct.pack("!2I5B", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(b"\x00")) + _chunk(b"IEND", b"")


def _two_image_ir(
    img_a: bytes,
    img_b: bytes,
    *,
    captions_a: list[str] | None = None,
    captions_b: list[str] | None = None,
    footnotes_a: list[str] | None = None,
) -> tuple[DocumentIR, dict[str, bytes]]:
    assets_map = {"asset_a": img_a, "asset_b": img_b}
    ir = DocumentIR(
        schema_version="document-ir/v2",
        metadata=DocumentIRMetadata(job_id="job_img_b2", source_file_id="file_src", document_language="zh"),
        pages=[DocumentIRPage(index=0, width=1000.0, height=1000.0)],
        blocks=[
            DocumentIRBlock(
                id="img_a",
                type="image",
                order=0,
                page_index=0,
                asset_ref="asset_a",
                captions=list(captions_a or []),
                footnotes=list(footnotes_a or []),
                layout=DocumentIRBlockLayout(page_index=0, bbox=(60, 100, 460, 340), column_hint="left"),
            ),
            DocumentIRBlock(
                id="img_b",
                type="image",
                order=1,
                page_index=0,
                asset_ref="asset_b",
                captions=list(captions_b or []),
                layout=DocumentIRBlockLayout(page_index=0, bbox=(520, 100, 920, 340), column_hint="right"),
            ),
        ],
        assets=[
            DocumentIRAsset(
                id=aid,
                kind="image",
                source_path=f"images/{aid}.png",
                mime_type="image/png",
                checksum_sha256="sha256:" + hashlib.sha256(data).hexdigest(),
            )
            for aid, data in assets_map.items()
        ],
    )
    return ir, assets_map


def _write_mineru_image_zip(zip_path: Path, *, image_name: str, image_bytes: bytes) -> None:
    payload = [
        [
            {
                "type": "image",
                "img_path": f"images/{image_name}",
                "image_caption": ["图 1. 高清原理图"],
                "bbox": [50, 80, 950, 560],
                "page_idx": 0,
            }
        ]
    ]
    middle = {"pdf_info": [{"page_idx": 0, "page_size": [1000, 1000]}]}
    with zipfile.ZipFile(zip_path, "w") as pkg:
        pkg.writestr("sample_content_list_v2.json", json.dumps(payload, ensure_ascii=False))
        pkg.writestr("sample_middle.json", json.dumps(middle, ensure_ascii=False))
        pkg.writestr(f"images/{image_name}", image_bytes)


class ImageCaptionAndBudgetTests(unittest.TestCase):
    """覆盖 P2-04 组图长图注分页解耦与 P2-05 图片双层资源预算。"""

    def test_p2_04_group_with_long_caption_decouples_while_short_caption_stays_grouped(self):
        img_a = _make_png(480, 320, color=(40, 100, 160))
        img_b = _make_png(480, 320, color=(60, 140, 110))
        long_caption = (
            "图 1. 高频开关节点与输出级瞬态响应波形实测结果说明："
            "该图展示了在额定输入电压 24V、满载阶跃 0A 至 5A、环境温度 25°C 与 85°C 条件下，"
            "电感电流纹波、输出电压跌落与恢复时间以及补偿网络相位裕度的综合实测对比，"
            "测试探头采用低电感接地弹簧并开启 20MHz 带宽限制以抑制高频共模噪声。"
        )
        renderer = DocumentIRWordRenderer()

        # 1) 超长图注组图：在 strict_single_column/v1 下确定性降级为 single_sequence，原因 caption_height_unfit。
        ir_long, assets_long = _two_image_ir(img_a, img_b, captions_a=[long_caption], captions_b=["图 2. 效率曲线"])
        res_long = renderer.render_to_result(
            ir_long, template_path=None, config_path=None,
            image_loader=lambda asset: assets_long.get(asset.id),
            options=DocumentIRRenderOptions(layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY),
        )
        ev_long = build_renderer_evidence(ir_long, res_long.content, render_result=res_long)
        ensure_renderer_integrity(ev_long)
        validate_persisted_renderer_content(ir_long, res_long.content, ev_long)

        span_long = ev_long["image_layout_report"]["spans"][0]
        self.assertEqual(ev_long["image_layout_report"]["render_inputs"]["sizing_policy"], SINGLE_COLUMN_SIZING_POLICY_V2)
        self.assertEqual(span_long["planned_mode"], "group")
        self.assertEqual(span_long["mode"], "single_sequence")
        self.assertEqual(span_long["reasons"], ["caption_height_unfit"])
        self.assertIsNone(span_long["marker"])
        self.assertEqual(ev_long["layout_table_count"], 0)

        # 2) 短图注组图：继续保持并排 group（1 张布局表）。
        ir_short, assets_short = _two_image_ir(img_a, img_b, captions_a=["图 1. 输入波形"], captions_b=["图 2. 输出波形"])
        res_short = renderer.render_to_result(
            ir_short, template_path=None, config_path=None,
            image_loader=lambda asset: assets_short.get(asset.id),
            options=DocumentIRRenderOptions(layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY),
        )
        ev_short = build_renderer_evidence(ir_short, res_short.content, render_result=res_short)
        ensure_renderer_integrity(ev_short)
        validate_persisted_renderer_content(ir_short, res_short.content, ev_short)
        self.assertEqual(ev_short["image_layout_report"]["spans"][0]["mode"], "group")
        self.assertEqual(ev_short["layout_table_count"], 1)

        # 3) 反例：短图注强行伪造 caption_height_unfit 降级必须被三方验真拒绝。
        forged_report = copy.deepcopy(ev_short["image_layout_report"])
        forged_report["spans"][0]["mode"] = "single_sequence"
        forged_report["spans"][0]["reasons"] = ["caption_height_unfit"]
        forged_report["spans"][0]["marker"] = None
        with self.assertRaises(ValueError):
            verify_image_report(
                ir_short, res_short.content, forged_report, _layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
            )

    def test_p2_04_single_image_long_multi_paragraph_caption_releases_keep_next_and_keeps_v1_compatible(self):
        img = _make_png(600, 360, color=(30, 80, 120))
        long_note_1 = "注 1：本测试在标准四层 FR4 评估板上完成，所有去耦电容均紧邻器件电源引脚布局。" * 4
        long_note_2 = "注 2：若采用更高开关频率，请相应重新核算电感饱和电流与输出陶瓷电容直流偏置降额。" * 4
        ir = DocumentIR(
            schema_version="document-ir/v2",
            metadata=DocumentIRMetadata(job_id="job_single_cap", source_file_id="file_src", document_language="zh"),
            pages=[DocumentIRPage(index=0, width=1000.0, height=1000.0)],
            blocks=[
                DocumentIRBlock(
                    id="img_single",
                    type="image",
                    order=0,
                    page_index=0,
                    asset_ref="asset_0",
                    captions=["图 3. 典型应用原理图", long_note_1],
                    footnotes=[long_note_2],
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(80, 100, 920, 480), column_hint="wide"),
                ),
            ],
            assets=[
                DocumentIRAsset(
                    id="asset_0",
                    kind="image",
                    source_path="images/fig3.png",
                    mime_type="image/png",
                    checksum_sha256="sha256:" + hashlib.sha256(img).hexdigest(),
                )
            ],
        )
        renderer = DocumentIRWordRenderer()
        result = renderer.render_to_result(
            ir, template_path=None, config_path=None,
            image_loader=lambda _a: img,
            options=DocumentIRRenderOptions(layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY),
        )
        ev = build_renderer_evidence(ir, result.content, render_result=result)
        ensure_renderer_integrity(ev)
        validate_persisted_renderer_content(ir, result.content, ev)

        # 验证 DOCX：图片段 keepNext=True，多条长图注之间已释放 keepNext=False。
        with zipfile.ZipFile(io.BytesIO(result.content)) as pkg:
            root = ET.fromstring(pkg.read("word/document.xml"))
        paras = root.findall("./w:body/w:p", _W_NS)
        self.assertEqual(len(paras), 4)
        self.assertTrue(_keep_next(paras[0]))
        for caption_p in paras[1:]:
            self.assertFalse(_keep_next(caption_p))

        # 反例：若把首条长图注强行改回 keepNext=True，v2 三方验真必须拒绝。
        tampered = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(result.content), "r") as src, zipfile.ZipFile(tampered, "w") as dst:
            for info in src.infolist():
                data = src.read(info.filename)
                if info.filename == "word/document.xml":
                    doc_root = ET.fromstring(data)
                    first_cap = doc_root.findall("./w:body/w:p", _W_NS)[1]
                    ppr = first_cap.find("./w:pPr", _W_NS)
                    if ppr is None:
                        ppr = ET.Element(qn("w:pPr"))
                        first_cap.insert(0, ppr)
                    for old in list(ppr.findall("./w:keepNext", _W_NS)):
                        ppr.remove(old)
                    ET.SubElement(ppr, qn("w:keepNext"))
                    data = ET.tostring(doc_root, encoding="utf-8", xml_declaration=True)
                dst.writestr(info, data)
        with self.assertRaises(ValueError):
            verify_image_report(
                ir, tampered.getvalue(), ev["image_layout_report"],
                _layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
            )

        # 历史兼容：无图注单图使用 v1 报告结构（sizing_policy=v1 且无 image_budget）重验仍 100% 通过。
        ir_plain = DocumentIR(
            schema_version="document-ir/v2",
            metadata=DocumentIRMetadata(job_id="job_v1_compat", source_file_id="file_src", document_language="zh"),
            pages=[DocumentIRPage(index=0, width=1000.0, height=1000.0)],
            blocks=[
                DocumentIRBlock(
                    id="img_plain", type="image", order=0, page_index=0, asset_ref="asset_0",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(80, 100, 920, 480), column_hint="wide"),
                ),
            ],
            assets=ir.assets,
        )
        res_plain = renderer.render_to_result(
            ir_plain, template_path=None, config_path=None,
            image_loader=lambda _a: img,
            options=DocumentIRRenderOptions(layout_strategy=SINGLE_COLUMN_LAYOUT_STRATEGY),
        )
        v1_report = copy.deepcopy(res_plain.image_layout_report)
        v1_report["render_inputs"]["sizing_policy"] = SINGLE_COLUMN_SIZING_POLICY_V1
        v1_report["render_inputs"].pop("image_budget", None)
        v1_report["render_inputs_sha256"] = canonical_sha256(v1_report["render_inputs"])
        summary_v1 = verify_image_report(
            ir_plain, res_plain.content, v1_report, _layout_strategy=SINGLE_COLUMN_LAYOUT_STRATEGY,
        )
        self.assertEqual(summary_v1["single_image_count"], 1)

    def test_p2_05_layer1_downscales_oversized_image_deterministically_and_preserves_checksum_integrity(self):
        # 构造 400x200 合法大图（80,000 像素），在较小单图预算下验证确定性缩放、溯源元数据与 IMAGE-001 闭环。
        big_png = _make_png(400, 200, color=(20, 130, 90), dpi=(200, 200))
        big_jpg = _make_jpeg(400, 200, color=(150, 90, 40))
        budget = ImageResourceBudget(
            max_image_pixels=20_000,
            max_image_width=180,
            max_image_height=180,
            max_image_decoded_bytes=80_000,
            max_image_group_bytes=10 * 1024 * 1024,
            max_docx_media_bytes=20 * 1024 * 1024,
        )
        service = MinerUToDocumentIRService(image_budget=budget)
        with tempfile.TemporaryDirectory() as directory:
            png_zip = Path(directory) / "big_png.zip"
            _write_mineru_image_zip(png_zip, image_name="hero.png", image_bytes=big_png)
            res_1 = service.convert_zip(png_zip, job_id="j1", source_file_id="f1", document_language="zh")
            res_2 = service.convert_zip(png_zip, job_id="j1", source_file_id="f1", document_language="zh")

            self.assertTrue(res_1.validation_report.can_convert)
            self.assertEqual(res_1.validation_report.fatal_count, 0)
            self.assertEqual(res_1.validation_report.issue_counts["warning"].get("image_asset_downscaled"), 1)
            asset_1 = res_1.image_assets[0]
            asset_2 = res_2.image_assets[0]
            # 确定性缩放：同输入二次输出逐字节完全一致。
            self.assertEqual(asset_1.content, asset_2.content)
            self.assertIsNotNone(asset_1.downscaled_from)
            self.assertEqual(asset_1.downscaled_from["width"], 400)
            self.assertEqual(asset_1.downscaled_from["height"], 200)
            self.assertEqual(asset_1.downscaled_from["sha256"], hashlib.sha256(big_png).hexdigest())
            with Image.open(io.BytesIO(asset_1.content)) as scaled:
                w, h = scaled.size
                self.assertLessEqual(w, budget.max_image_width)
                self.assertLessEqual(h, budget.max_image_height)
                self.assertLessEqual(w * h, budget.max_image_pixels)
                self.assertLessEqual(w * h * 3, budget.max_image_decoded_bytes)

            # 绑定规范化后字节的 checksum，验证全链路渲染与持久化三方认证通过（IMAGE-001 闭环）。
            doc_ir = res_1.document.model_copy(deep=True)
            doc_ir.assets[0].checksum_sha256 = "sha256:" + hashlib.sha256(asset_1.content).hexdigest()
            renderer = DocumentIRWordRenderer()
            rendered = renderer.render_to_result(
                doc_ir, template_path=None, config_path=None,
                image_loader=lambda _a: asset_1.content,
                options=DocumentIRRenderOptions(
                    layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
                    image_budget=budget,
                ),
            )
            ev = build_renderer_evidence(doc_ir, rendered.content, render_result=rendered)
            ensure_renderer_integrity(ev)
            validate_persisted_renderer_content(doc_ir, rendered.content, ev)

            # JPEG 同样确定性缩放并保持 JPEG 格式。
            jpg_zip = Path(directory) / "big_jpg.zip"
            _write_mineru_image_zip(jpg_zip, image_name="photo.jpg", image_bytes=big_jpg)
            res_jpg = service.convert_zip(jpg_zip, job_id="j2", source_file_id="f2", document_language="zh")
            self.assertEqual(res_jpg.image_assets[0].mime_type, "image/jpeg")
            self.assertEqual(res_jpg.validation_report.issue_counts["warning"].get("image_asset_downscaled"), 1)

    def test_p2_05_layer1_rejects_decompression_bomb_before_decoding_pixels(self):
        fake_bomb = _make_fake_huge_png_header(20_000, 20_000)
        service = MinerUToDocumentIRService()
        with tempfile.TemporaryDirectory() as directory:
            bomb_zip = Path(directory) / "bomb.zip"
            _write_mineru_image_zip(bomb_zip, image_name="bomb.png", image_bytes=fake_bomb)
            with patch.object(Image.Image, "load", side_effect=AssertionError("不得对硬解压炸弹调用 load()")):
                with self.assertRaises(MinerUArtifactValidationError) as ctx:
                    service.convert_zip(bomb_zip, job_id="jbomb", source_file_id="fbomb", document_language="zh")
            self.assertFalse(ctx.exception.report.can_convert)
            self.assertEqual(ctx.exception.report.first_fatal.code, "invalid_image_asset")
            self.assertEqual(ctx.exception.report.first_fatal.facts.get("reason"), "image_decompression_bomb")

    def test_p2_05_layer2_group_budget_downgrade_streaming_single_and_media_cap(self):
        img_a = _make_png(200, 150, color=(40, 80, 120))  # 200*150*3 = 90,000 decoded bytes
        img_b = _make_png(200, 150, color=(80, 120, 40))  # 合计 180,000 decoded bytes
        ir, assets = _two_image_ir(img_a, img_b, captions_a=["图 1"], captions_b=["图 2"])
        renderer = DocumentIRWordRenderer()

        # 1) 组解码预算超限（单图 90KB <= 120KB，但双图组 180KB > 120KB）：自动降级 single_sequence + image_group_budget_exceeded。
        group_tight_budget = ImageResourceBudget(
            max_image_pixels=100_000,
            max_image_width=1000,
            max_image_height=1000,
            max_image_decoded_bytes=120_000,
            max_image_group_bytes=10 * 1024 * 1024,
            max_docx_media_bytes=10 * 1024 * 1024,
        )
        res_group_deg = renderer.render_to_result(
            ir, template_path=None, config_path=None,
            image_loader=lambda a: assets.get(a.id),
            options=DocumentIRRenderOptions(
                layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
                image_budget=group_tight_budget,
            ),
        )
        ev_deg = build_renderer_evidence(ir, res_group_deg.content, render_result=res_group_deg)
        ensure_renderer_integrity(ev_deg)
        validate_persisted_renderer_content(ir, res_group_deg.content, ev_deg)
        span = ev_deg["image_layout_report"]["spans"][0]
        self.assertEqual(span["planned_mode"], "group")
        self.assertEqual(span["mode"], "single_sequence")
        self.assertEqual(span["reasons"], ["image_group_budget_exceeded"])

        # 2) 验证单图顺序流式按需加载（第 1 张写完后才加载第 2 张，不预先全量装入列表）。
        events: list[str] = []
        ir_seq = DocumentIR(
            schema_version="document-ir/v2",
            metadata=DocumentIRMetadata(job_id="job_stream", source_file_id="f", document_language="zh"),
            pages=[DocumentIRPage(index=0, width=1000.0, height=1000.0)],
            blocks=[
                DocumentIRBlock(
                    id="s1", type="image", order=0, page_index=0, asset_ref="asset_a",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(80, 50, 920, 300), column_hint="wide"),
                ),
                DocumentIRBlock(
                    id="s2", type="image", order=1, page_index=0, asset_ref="asset_b",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(80, 400, 920, 650), column_hint="wide"),
                ),
            ],
            assets=ir.assets,
        )
        orig_write = renderer._write_image

        def _traced_loader(asset):
            events.append(f"load:{asset.id}")
            return assets.get(asset.id)

        def _traced_write(*args, **kwargs):
            block = args[2]
            events.append(f"write:{block.id}")
            return orig_write(*args, **kwargs)

        with patch.object(renderer, "_write_image", side_effect=_traced_write):
            renderer.render_to_result(
                ir_seq, template_path=None, config_path=None,
                image_loader=_traced_loader,
                options=DocumentIRRenderOptions(layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY),
            )
        self.assertEqual(events, ["load:asset_a", "write:s1", "load:asset_b", "write:s2"])

        # 3) 绕过入库缩放直接传入超单图预算 IR：写期抛受控 ImageRenderError("image_budget_exceeded")，预检能准确捕获。
        tiny_single_budget = ImageResourceBudget(
            max_image_pixels=5_000,
            max_image_width=100,
            max_image_height=100,
            max_image_decoded_bytes=20_000,
            max_image_group_bytes=10 * 1024 * 1024,
            max_docx_media_bytes=10 * 1024 * 1024,
        )
        with self.assertRaises(ImageRenderError) as img_err:
            renderer.render_to_result(
                ir_seq, template_path=None, config_path=None,
                image_loader=lambda a: assets.get(a.id),
                options=DocumentIRRenderOptions(
                    layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
                    image_budget=tiny_single_budget,
                ),
            )
        self.assertEqual(img_err.exception.code, "image_budget_exceeded")

        preflight = preflight_single_column_render_objects(
            ir_seq,
            layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
            image_loader=lambda a: assets.get(a.id),
            image_budget=tiny_single_budget,
        )
        self.assertEqual(set(preflight.image_block_ids), {"s1", "s2"})

        # 4) 整份 DOCX 累计嵌入媒体字节超限：必须以 DocumentIntegrityError 失败关闭。
        total_raw = len(img_a) + len(img_b)
        tiny_docx_cap = ImageResourceBudget(
            max_image_pixels=100_000,
            max_image_width=1000,
            max_image_height=1000,
            max_image_decoded_bytes=10 * 1024 * 1024,
            max_image_group_bytes=10 * 1024 * 1024,
            max_docx_media_bytes=max(1, total_raw - 10),
        )
        with self.assertRaises(DocumentIntegrityError) as cap_err:
            renderer.render_to_result(
                ir_seq, template_path=None, config_path=None,
                image_loader=lambda a: assets.get(a.id),
                options=DocumentIRRenderOptions(
                    layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
                    image_budget=tiny_docx_cap,
                ),
            )
        self.assertIn("ir_docx_integrity:docx_media_budget_exceeded", cap_err.exception.evidence["blocking_quality_flags"])


if __name__ == "__main__":
    unittest.main()
