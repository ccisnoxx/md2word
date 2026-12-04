"""第三批 C：零缓冲流式文件度量与剩余 4 处大文件热点流式校验回归测试。"""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4
import zipfile

from botocore.exceptions import ClientError

from app.core.config import Settings
from app.core.errors import ApplicationError
from app.domains.document_jobs.models import DocumentJobRecord
from app.domains.document_jobs.new_generation import NewGenerationConflict
from app.domains.document_jobs.render_placeholders import RenderPlaceholderSource
from app.domains.document_jobs.review import observed_review_source
from app.domains.document_jobs.table_evidence import verify_report
from app.domains.document_jobs.use_cases.table_value_generation import (
    VerifiedPdfSource,
    prepare_table_value_column_replay,
)
from app.domains.files.service import FileContentMeasurement, _MAX_MEASURE_PREFIX_BYTES
from app.main import build_runtime
from app.services.document_ir import MinerUToDocumentIRService
from app.services.document_ir.mineru_package import MinerUPackageError
from app.services.document_ir.models import TableReferenceProvenance
from app.services.document_ir.pdf_value_column_review_flow import (
    verify_table_value_package_origin,
    verify_table_value_package_origin_path,
)
from app.services.document_ir.table_placeholder import (
    PdfCropResult,
    PdfCropSource,
    TablePlaceholderError,
    checksum,
)
from app.services.document_ir.table_value_column_review import (
    PdfValueColumnPageEquivalence,
    PdfValueColumnPageLineage,
    TableValueColumnCorrection,
    TableValueColumnReview,
)
from app.services.tables.models import VALUE_COLUMN_SPAN_AMBIGUOUS
from tests import test_document_ir_mineru_converter_layout as layout_fixtures
from tests import test_fastapi_jobs_backend as fixtures
from tests.document_job_list_query_v2_publication_fixtures import (
    V2PublicationFixture,
    pdf_bytes,
    png_bytes,
)
from tests.test_table_value_column_span import _GS008_ROWS
from tests.test_table_value_column_span_delivery import _gs008_package
from tests.test_worker_streaming_and_temp_cleanup import (
    _FakeS3IterChunksBody,
    _FakeS3ReadOnlyBody,
)


def _sha256_prefixed(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


class MeasureFileContentStreamingTests(unittest.TestCase):
    """验证 FileUploadService.measure_file_content 本地与 S3 零落盘分块流式度量。"""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        settings = Settings(
            _env_file=None,
            app_env="test",
            data_dir=str(self.root / "data"),
            jobs_artifact_storage_backend="local_object",
            auth_jwt_secret_key="synthetic-batch3c-measure-secret",
            auth_internal_users_json=fixtures.build_auth_users_json(),
        )
        self.runtime = build_runtime(settings, initialize=True)

    def test_measure_file_content_local_and_s3_cross_chunk_prefix_and_guards(self) -> None:
        payload = b"%PDF-1.7\n" + (b"STREAM-BODY-" * 300)
        expected_sha = _sha256_prefixed(payload)
        record = self.runtime.file_upload_service.register_generated_content(
            tenant_id="tenant-a",
            company_id="company-a",
            job_id="job-measure-1",
            created_by="user-a",
            file_type="source_pdf",
            filename="sample.pdf",
            mime_type="application/pdf",
            content=payload,
        )

        # 1. 本地存储按极小分块跨块拼接 5 字节前缀，且工作区临时目录不新增任何文件
        tmp_root = self.runtime.settings.data_path / "tmp"
        before_tmp = sorted(tmp_root.rglob("*")) if tmp_root.exists() else []
        with patch("app.domains.files.service._STREAM_CHUNK_BYTES", 3):
            measured_prefix = self.runtime.file_upload_service.measure_file_content(record, prefix_length=5)
            measured_default = self.runtime.file_upload_service.measure_file_content(record)
        after_tmp = sorted(tmp_root.rglob("*")) if tmp_root.exists() else []
        self.assertEqual(before_tmp, after_tmp)
        self.assertEqual(
            measured_prefix,
            FileContentMeasurement(size_bytes=len(payload), checksum_sha256=expected_sha, prefix=b"%PDF-"),
        )
        self.assertEqual(
            measured_default,
            FileContentMeasurement(size_bytes=len(payload), checksum_sha256=expected_sha, prefix=b""),
        )

        # 1b. 空文件与短于 prefix_length 的文件均返回精确体积、摘要与实际前缀
        empty_record = self.runtime.file_upload_service.register_generated_content(
            tenant_id="tenant-a",
            company_id="company-a",
            job_id="job-measure-1",
            created_by="user-a",
            file_type="source_pdf",
            filename="empty.pdf",
            mime_type="application/pdf",
            content=b"",
        )
        self.assertEqual(
            self.runtime.file_upload_service.measure_file_content(empty_record, prefix_length=5),
            FileContentMeasurement(size_bytes=0, checksum_sha256=_sha256_prefixed(b""), prefix=b""),
        )
        short_record = self.runtime.file_upload_service.register_generated_content(
            tenant_id="tenant-a",
            company_id="company-a",
            job_id="job-measure-1",
            created_by="user-a",
            file_type="source_pdf",
            filename="short.pdf",
            mime_type="application/pdf",
            content=b"%PD",
        )
        self.assertEqual(
            self.runtime.file_upload_service.measure_file_content(short_record, prefix_length=5),
            FileContentMeasurement(size_bytes=3, checksum_sha256=_sha256_prefixed(b"%PD"), prefix=b"%PD"),
        )

        # 2. prefix_length 边界与类型校验
        for invalid in (-1, True, False, _MAX_MEASURE_PREFIX_BYTES + 1):
            with self.subTest(prefix_length=invalid), self.assertRaises(ValueError):
                self.runtime.file_upload_service.measure_file_content(record, prefix_length=invalid)

        # 3. 已预留删除的文件必须拒绝
        claimed = record.model_copy(update={"deletion_claim": "claim-del-1"})
        with self.assertRaises(ApplicationError) as caught:
            self.runtime.file_upload_service.measure_file_content(claimed)
        self.assertEqual(caught.exception.code, "conflict")

        # 4. S3 iter_chunks 跨块前缀 + 跳过空块 + 必关流
        s3_record = record.model_copy(update={"storage_provider": "s3", "bucket": "demo-bucket"})
        iter_body = _FakeS3IterChunksBody([b"%P", b"", b"DF-1.7\n", payload[9:]])
        fake_s3 = Mock()
        fake_s3.get_object.return_value = {"Body": iter_body}
        with patch.object(self.runtime.file_upload_service, "_s3_client", return_value=fake_s3):
            s3_measured = self.runtime.file_upload_service.measure_file_content(s3_record, prefix_length=5)
        self.assertEqual(
            s3_measured,
            FileContentMeasurement(size_bytes=len(payload), checksum_sha256=expected_sha, prefix=b"%PDF-"),
        )
        self.assertTrue(iter_body.closed)

        # 5. S3 仅支持分块 read(size) 的兼容路径
        read_body = _FakeS3ReadOnlyBody(payload)
        fake_s3.get_object.return_value = {"Body": read_body}
        with patch("app.domains.files.service._STREAM_CHUNK_BYTES", 512), patch.object(
            self.runtime.file_upload_service, "_s3_client", return_value=fake_s3,
        ):
            s3_read_measured = self.runtime.file_upload_service.measure_file_content(s3_record, prefix_length=5)
        self.assertEqual(s3_read_measured.size_bytes, len(payload))
        self.assertEqual(s3_read_measured.checksum_sha256, expected_sha)
        self.assertEqual(s3_read_measured.prefix, b"%PDF-")
        self.assertGreater(read_body.read_calls, 2)
        self.assertTrue(read_body.closed)

        # 6. S3 中途读取中断时传播异常且仍关闭流
        broken_body = _FakeS3IterChunksBody([b"%PDF-", payload[5:]], fail_after=1)
        fake_s3.get_object.return_value = {"Body": broken_body}
        with patch.object(self.runtime.file_upload_service, "_s3_client", return_value=fake_s3):
            with self.assertRaisesRegex(RuntimeError, "模拟 S3 流式读取中断"):
                self.runtime.file_upload_service.measure_file_content(s3_record, prefix_length=5)
        self.assertTrue(broken_body.closed)


class PackageOriginPathVerificationTests(unittest.TestCase):
    """验证 verify_table_value_package_origin_path 与旧字节接口行为等价。"""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.source_pdf = pdf_bytes()
        self.source_sha = _sha256_prefixed(self.source_pdf)
        self.source = PdfCropSource("file_pdf", self.source_sha, self.source_pdf)

    def _write_package(self, name: str, *, origin_pdf: bytes, include_layout: bool = False) -> tuple[Path, str, str]:
        content_list_bytes = json.dumps(
            [{"type": "text", "text": "sample", "page_idx": 0}],
            ensure_ascii=False,
        ).encode("utf-8")
        layout_bytes = json.dumps(
            {"_version_name": "3.1.0", "pdf_info": [{"page_idx": 0, "page_size": [600, 800]}]},
        ).encode("utf-8")
        zip_path = self.root / name
        with zipfile.ZipFile(zip_path, "w") as archive:
            archive.writestr("doc_content_list_v2.json", content_list_bytes)
            archive.writestr("doc_origin.pdf", origin_pdf)
            if include_layout:
                archive.writestr("doc_middle.json", layout_bytes)
        return zip_path, hashlib.sha256(content_list_bytes).hexdigest(), hashlib.sha256(layout_bytes).hexdigest()

    def test_verify_package_origin_path_exact_and_frozen_equivalence(self) -> None:
        zip_path, expected_content_hash, _ = self._write_package("exact.zip", origin_pdf=self.source_pdf)
        self.assertEqual(verify_table_value_package_origin_path(zip_path, self.source_sha), expected_content_hash)
        self.assertEqual(verify_table_value_package_origin_path(zip_path, self.source), expected_content_hash)
        self.assertEqual(verify_table_value_package_origin(zip_path.read_bytes(), self.source), expected_content_hash)

        other_sha = _sha256_prefixed(self.source_pdf + b"\n")
        self.assertIsNone(verify_table_value_package_origin_path(zip_path, other_sha))

        # 冻结页等价场景：归档原件字节不同，但页等价绑定与原包摘要一致
        repacked_pdf = self.source_pdf + b"%repacked\n"
        frozen_zip, frozen_content_hash, frozen_layout_hash = self._write_package(
            "frozen.zip", origin_pdf=repacked_pdf, include_layout=True,
        )
        raw_sha = _sha256_prefixed(frozen_zip.read_bytes())
        lineage = PdfValueColumnPageLineage(
            batch_id="batch-1",
            data_id="job-1",
            parse_generation=0,
            raw_file_id="raw-1",
            raw_sha256=raw_sha,
            source_pdf_sha256=self.source_sha,
        )
        equivalence = PdfValueColumnPageEquivalence(
            lineage=lineage,
            returned_pdf_sha256=_sha256_prefixed(repacked_pdf),
            content_list_sha256="sha256:" + frozen_content_hash,
            layout_sha256="sha256:" + frozen_layout_hash,
            page_count=1,
            poppler_version="24.02.0",
            observation_sha256="sha256:" + "a" * 64,
        )

        # 未显式传 raw_sha256 时自动流式计算 package_sha256(zip_path)
        self.assertEqual(
            verify_table_value_package_origin_path(
                frozen_zip, self.source_sha, page_lineage=lineage, frozen_page_equivalence=equivalence,
            ),
            frozen_content_hash,
        )
        # 显式传已核验 raw_sha256 同样通过
        self.assertEqual(
            verify_table_value_package_origin_path(
                frozen_zip, self.source_sha, raw_sha256=raw_sha,
                page_lineage=lineage, frozen_page_equivalence=equivalence,
            ),
            frozen_content_hash,
        )
        # 旧字节接口在冻结页等价路径下同样保持兼容
        self.assertEqual(
            verify_table_value_package_origin(
                frozen_zip.read_bytes(), self.source,
                page_lineage=lineage, frozen_page_equivalence=equivalence,
            ),
            frozen_content_hash,
        )
        # 未显式传 raw_sha256 且 zip_path 缺失时，与 extract_zip 一致收敛为不泄露路径的 MinerUPackageError
        missing_zip = self.root / "missing-archive.zip"
        with self.assertRaises(MinerUPackageError) as missing_err:
            verify_table_value_package_origin_path(
                missing_zip, self.source_sha,
                page_lineage=lineage, frozen_page_equivalence=equivalence,
            )
        self.assertEqual(missing_err.exception.code, "mineru_package_invalid")
        self.assertNotIn(str(self.root), str(missing_err.exception))
        # raw_sha256 不匹配或缺失 page_lineage 时必须拒绝
        self.assertIsNone(
            verify_table_value_package_origin_path(
                frozen_zip, self.source_sha, raw_sha256="sha256:" + "0" * 64,
                page_lineage=lineage, frozen_page_equivalence=equivalence,
            )
        )
        self.assertIsNone(
            verify_table_value_package_origin_path(
                frozen_zip, self.source_sha, page_lineage=None, frozen_page_equivalence=equivalence,
            )
        )


class RenderPlaceholderStreamingVerifyTests(unittest.TestCase):
    """验证 RenderPlaceholderSource.verify_dependencies 零整包读内存与完整性防护。"""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        settings = Settings(
            _env_file=None,
            app_env="test",
            data_dir=str(self.root / "data"),
            jobs_artifact_storage_backend="local_object",
            auth_jwt_secret_key="synthetic-batch3c-placeholder-secret",
            auth_internal_users_json=fixtures.build_auth_users_json(),
        )
        self.runtime = build_runtime(settings, initialize=True)

    def _build_placeholder_fixture(self):
        pdf_content = pdf_bytes()
        crop_png = png_bytes(width=12, height=8)
        job_id = "job_placeholder_stream"
        source_file = self.runtime.file_upload_service.register_generated_content(
            tenant_id="tenant-a",
            company_id="company-a",
            job_id=job_id,
            created_by="user-a",
            file_type="source_pdf",
            filename="source.pdf",
            mime_type="application/pdf",
            content=pdf_content,
        )
        raw_zip_path = self.root / "mineru.zip"
        layout_fixtures.MinerUToDocumentIRLayoutTests._write_zip(
            self,
            raw_zip_path,
            blocks=[{"type": "table", "html": "", "page_idx": 0, "bbox": [72, 80, 500, 250]}],
            layout={"pdf_info": [{"page_idx": 0, "page_size": [612, 792]}]},
        )
        raw_file = self.runtime.file_upload_service.register_generated_content(
            tenant_id="tenant-a",
            company_id="company-a",
            job_id=job_id,
            created_by="user-a",
            file_type="mineru_raw_result",
            filename="mineru.zip",
            mime_type="application/zip",
            content=raw_zip_path.read_bytes(),
        )

        crop_provider = Mock()
        crop_provider.crop.return_value = PdfCropResult(content=crop_png, frame=(612.0, 792.0))
        conversion = MinerUToDocumentIRService(pdf_crop_provider=crop_provider).convert_zip(
            raw_zip_path,
            job_id=job_id,
            source_file_id=source_file.id,
            document_language="en",
            placeholder_source_loader=lambda: PdfCropSource(source_file.id, source_file.checksum_sha256, pdf_content),
        )
        document = conversion.document
        binding_payload = document.metadata.table_placeholders[0]
        asset = next(item for item in document.assets if item.id == binding_payload.asset_ref)
        asset_file = self.runtime.file_upload_service.register_generated_content(
            tenant_id="tenant-a",
            company_id="company-a",
            job_id=job_id,
            created_by="user-a",
            file_type="image_asset",
            filename="placeholder.png",
            mime_type=asset.mime_type,
            content=crop_png,
            metadata={
                "asset_id": asset.id,
                "asset_role": "table_placeholder",
                "source_file_id": source_file.id,
                "fragment_id": binding_payload.fragment_id,
                "retry_count": 0,
                "source_pdf_sha256": source_file.checksum_sha256,
            },
        )
        asset.file_id = asset_file.id
        asset.object_key = asset_file.object_key
        document.metadata.mineru_validation_input = TableReferenceProvenance(
            mineru_raw_result_file_id=raw_file.id,
            mineru_raw_result_sha256=raw_file.checksum_sha256,
            retry_count=0,
        ).model_dump(mode="json")

        job = self.runtime.document_job_repository.create_document_job(
            DocumentJobRecord(
                id=job_id,
                tenant_id="tenant-a",
                company_id="company-a",
                created_by="user-a",
                source_file_id=source_file.id,
                mineru_raw_result_file_id=raw_file.id,
                mode="direct_pdf_to_word",
                template_version_id="tmpl_default_v1",
                document_language="en",
                status="running",
                stage="uploading",
                retry_count=0,
            )
        )
        placeholders = RenderPlaceholderSource(
            job_repository=self.runtime.document_job_repository,
            file_repository=self.runtime.document_file_repository,
            file_service=self.runtime.file_upload_service,
        )
        return job, document, source_file, asset_file, crop_png, placeholders

    def test_verify_dependencies_streams_without_read_file_content_and_detects_tampering(self) -> None:
        job, document, source_file, asset_file, crop_png, placeholders = self._build_placeholder_fixture()

        # 1. 正常依赖复核不得调用整包 read_file_content
        with patch.object(
            self.runtime.file_upload_service,
            "read_file_content",
            side_effect=AssertionError("verify_dependencies 不得调用 read_file_content"),
        ):
            placeholders.verify_dependencies(job, document)

        # build_image_loader 仍按需读取占位 PNG 供 DOCX 嵌入
        loader = placeholders.build_image_loader(job, document)
        self.assertEqual(loader(document.assets[0]), crop_png)

        # 2. TOCTOU：流式度量期间任务 retry_count 推进时必须失败关闭
        original_measure = self.runtime.file_upload_service.measure_file_content

        def measure_with_drift(record, **kwargs):
            result = original_measure(record, **kwargs)
            if record.id == asset_file.id:
                self.runtime.document_job_repository.update_document_job(job.id, retry_count=1)
            return result

        with patch.object(self.runtime.file_upload_service, "measure_file_content", side_effect=measure_with_drift):
            with self.assertRaises(TablePlaceholderError) as drift_err:
                placeholders.verify_dependencies(job, document)
        self.assertEqual(drift_err.exception.code, "table_placeholder_integrity_failed")
        self.runtime.document_job_repository.update_document_job(job.id, retry_count=0)

        # 3. 占位图实物字节篡改（同长度改字节）必须被拦截
        asset_path = self.runtime.file_upload_service.resolve_file_object_path(asset_file)
        original_asset_bytes = asset_path.read_bytes()
        asset_path.write_bytes(original_asset_bytes[:-1] + bytes([original_asset_bytes[-1] ^ 0xFF]))
        with self.assertRaises(TablePlaceholderError) as asset_err:
            placeholders.verify_dependencies(job, document)
        self.assertEqual(asset_err.exception.code, "table_placeholder_integrity_failed")
        asset_path.write_bytes(original_asset_bytes)

        # 4. 源 PDF 实物字节篡改（同长度改字节）必须被拦截
        source_path = self.runtime.file_upload_service.resolve_file_object_path(source_file)
        original_source_bytes = source_path.read_bytes()
        source_path.write_bytes(original_source_bytes[:-1] + bytes([original_source_bytes[-1] ^ 0xFF]))
        with self.assertRaises(TablePlaceholderError) as source_err:
            placeholders.verify_dependencies(job, document)
        self.assertEqual(source_err.exception.code, "table_placeholder_integrity_failed")
        source_path.write_bytes(original_source_bytes)

        # 5. 源 PDF 实物缺失必须被拦截
        source_path.unlink()
        with self.assertRaises(TablePlaceholderError) as missing_err:
            placeholders.verify_dependencies(job, document)
        self.assertEqual(missing_err.exception.code, "table_placeholder_integrity_failed")


class ReplayAndPublicationStreamingTests(V2PublicationFixture, unittest.TestCase):
    """验证 table_value_generation 重放与 publication 新代/下载鉴权零整包读内存。"""

    def _build_review_for_job(self, runtime, job):
        files = runtime.document_file_repository
        jobs = runtime.document_job_repository
        result_file = files.get_document_file(job.result_file_id)
        source_file = files.get_document_file(job.source_file_id)
        verified = verify_report(
            job, result_file, file_repository=files, job_repository=jobs, file_service=runtime.file_upload_service,
        )
        self.assertIsNotNone(verified)
        original, = (table.validation for table in verified.envelope.report.tables)
        fragment, = original.fragments
        finding = next(item for item in original.findings if item.flag.code == VALUE_COLUMN_SPAN_AMBIGUOUS)
        cell = next(item for item in original.cells if item.id == finding.evidence.cell_id)
        correction = TableValueColumnCorrection(
            source_row_index=cell.source_row_index,
            source_cell_index=cell.source_cell_index,
            content_sha256=cell.content_sha256,
            original_column_range=(cell.column, cell.column + cell.colspan),
            target_column=5,
            target_header="TYP",
        )
        review = TableValueColumnReview(
            schema_version="table-value-column-review/v1",
            source_pdf_sha256=source_file.checksum_sha256.removeprefix("sha256:"),
            content_list_sha256=original.source_content_sha256,
            json_pointer=fragment.json_pointer,
            page_index=fragment.page_index,
            raw_html_sha256=fragment.raw_html_sha256,
            normalizer_version=original.normalizer_version,
            corrections=(correction,),
        )
        return result_file, source_file, review

    def _gs008_package_with_origin(self, origin_pdf: bytes) -> bytes:
        base = _gs008_package(_GS008_ROWS)
        out = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(base), "r") as src, zipfile.ZipFile(out, "w") as dst:
            for info in src.infolist():
                dst.writestr(info, src.read(info.filename))
            dst.writestr(zipfile.ZipInfo("origin.pdf"), origin_pdf)
        return out.getvalue()

    def test_prepare_replay_and_new_generation_never_read_large_source_or_zip_into_memory(self) -> None:
        origin_pdf = fixtures.make_pdf_bytes(page_count=1)
        with (
            patch.dict("os.environ", {
                "DOCUMENT_TABLE_VALUE_PDF_BINDING_ENABLED": "true",
                "DOCUMENT_TABLE_VALUE_PDF_BINDING_COMPANY_ALLOWLIST": '[["tenant_default","company_default"]]',
            }),
            self.publication_runtime(
                kind="file", approved=False, source_package=self._gs008_package_with_origin(origin_pdf),
            ) as (runtime, job, admin, _user, _client, _headers, _provider),
        ):
            result_file, source_file, review = self._build_review_for_job(runtime, job)
            raw_file = runtime.document_file_repository.get_document_file(job.mineru_raw_result_file_id)

            original_read = runtime.file_upload_service.read_file_content

            def guard_no_large_reads(record):
                if record.file_type in {"source_pdf", "mineru_raw_result"}:
                    raise AssertionError(f"不得整包读取 {record.file_type}: {record.id}")
                return original_read(record)

            # 1. 直接调用 prepare_table_value_column_replay（VerifiedPdfSource + 兼容 PdfCropSource）
            with patch.object(runtime.file_upload_service, "read_file_content", side_effect=guard_no_large_reads):
                replay, replay_files = prepare_table_value_column_replay(
                    job,
                    result_file,
                    VerifiedPdfSource(source_file.id, source_file.checksum_sha256, True),
                    (review,),
                    job_repository=runtime.document_job_repository,
                    file_repository=runtime.document_file_repository,
                    file_service=runtime.file_upload_service,
                )
                self.assertEqual(replay.raw_file_id, raw_file.id)
                self.assertEqual(replay.source_file_id, source_file.id)
                self.assertIn(raw_file.id, {item.id for item in replay_files})

                # 非 PDF 魔数头必须拒绝
                with self.assertRaises(NewGenerationConflict) as bad_head:
                    prepare_table_value_column_replay(
                        job,
                        result_file,
                        VerifiedPdfSource(source_file.id, source_file.checksum_sha256, False),
                        (review,),
                        job_repository=runtime.document_job_repository,
                        file_repository=runtime.document_file_repository,
                        file_service=runtime.file_upload_service,
                    )
                self.assertEqual(bad_head.exception.reason_code, "table_value_column_source_unverified")

                # 兼容旧 PdfCropSource 调用，同样不得整包读 mineru_raw_result
                source_path = runtime.file_upload_service.resolve_file_object_path(source_file)
                compat_replay, _ = prepare_table_value_column_replay(
                    job,
                    result_file,
                    PdfCropSource(source_file.id, source_file.checksum_sha256, source_path.read_bytes()),
                    (review,),
                    job_repository=runtime.document_job_repository,
                    file_repository=runtime.document_file_repository,
                    file_service=runtime.file_upload_service,
                )
                self.assertEqual(compat_replay, replay)

            # 2. 篡改原 ZIP 实物触发 table_value_column_source_unverified（放在 request_new_generation 推进代次之前）
            raw_path = runtime.file_upload_service.resolve_file_object_path(raw_file)
            original_raw_bytes = raw_path.read_bytes()
            raw_path.write_bytes(original_raw_bytes[:-1] + bytes([original_raw_bytes[-1] ^ 0xFF]))
            try:
                with self.assertRaises(NewGenerationConflict) as tampered_raw:
                    prepare_table_value_column_replay(
                        job,
                        result_file,
                        VerifiedPdfSource(source_file.id, source_file.checksum_sha256, True),
                        (review,),
                        job_repository=runtime.document_job_repository,
                        file_repository=runtime.document_file_repository,
                        file_service=runtime.file_upload_service,
                    )
                self.assertEqual(tampered_raw.exception.reason_code, "table_value_column_source_unverified")
            finally:
                raw_path.write_bytes(original_raw_bytes)

            # 3. 经 DocumentJobPublication.request_new_generation 携带值列修正（源 PDF + MinerU ZIP 均零整包读内存）
            expected_source = observed_review_source(job, result_file)
            with patch.object(runtime.file_upload_service, "read_file_content", side_effect=guard_no_large_reads):
                response, created = runtime.document_job_use_cases.publication.request_new_generation(
                    job.id,
                    user=admin,
                    request_id=str(uuid4()),
                    note="流式重放值列修正",
                    expected_source=expected_source,
                    trace_id="trace-batch3c-replay",
                    table_value_column_reviews=(review,),
                )
            self.assertTrue(created)
            self.assertTrue(response["accepted"])

    def test_publication_new_generation_and_download_verify_without_read_file_content(self) -> None:
        with self.publication_runtime(kind="file") as (runtime, job, admin, user, _client, _headers, _provider):
            publication_uc = runtime.document_job_use_cases.publication
            source_file = runtime.document_file_repository.get_document_file(job.source_file_id)
            source_path = runtime.file_upload_service.resolve_file_object_path(source_file)
            original_source_bytes = source_path.read_bytes()

            # 1. _verify_new_generation_source：正常流式校验不触发 read_file_content
            with patch.object(
                runtime.file_upload_service,
                "read_file_content",
                side_effect=AssertionError("新代源校验不得调用 read_file_content"),
            ):
                verified_source, has_pdf_header = publication_uc._verify_new_generation_source(job)
            self.assertEqual(verified_source.id, source_file.id)
            self.assertTrue(has_pdf_header)

            # 2. _verify_new_generation_source：源 PDF 篡改 / 缺失 / S3 错误映射保持一致
            source_path.write_bytes(original_source_bytes[:-1] + bytes([original_source_bytes[-1] ^ 0xFF]))
            try:
                with self.assertRaises(NewGenerationConflict) as changed:
                    publication_uc._verify_new_generation_source(job)
                self.assertEqual(changed.exception.reason_code, "new_generation_source_changed")
            finally:
                source_path.write_bytes(original_source_bytes)

            with patch.object(
                runtime.file_upload_service,
                "measure_file_content",
                side_effect=ClientError({"Error": {"Code": "NoSuchKey", "Message": "missing"}}, "GetObject"),
            ):
                with self.assertRaises(ApplicationError) as s3_missing:
                    publication_uc._verify_new_generation_source(job)
                self.assertEqual((s3_missing.exception.code, s3_missing.exception.reason_code),
                                 ("not_found", "new_generation_source_unavailable"))

            with patch.object(
                runtime.file_upload_service,
                "measure_file_content",
                side_effect=ClientError({"Error": {"Code": "InternalError", "Message": "boom"}}, "GetObject"),
            ):
                with self.assertRaises(ApplicationError) as s3_down:
                    publication_uc._verify_new_generation_source(job)
                self.assertEqual((s3_down.exception.code, s3_down.exception.reason_code),
                                 ("service_unavailable", "new_generation_storage_unavailable"))

            # 3. 非 %PDF- 头的源 PDF（即使数据库与快照摘要均匹配）返回 has_pdf_header=False
            fake_non_pdf = b"NOTPDF-BODY-12345"
            fake_sha = _sha256_prefixed(fake_non_pdf)
            source_path.write_bytes(fake_non_pdf)
            runtime.document_file_repository.update_document_file(
                source_file.id,
                size_bytes=len(fake_non_pdf),
                checksum_sha256=fake_sha,
            )
            non_pdf_job = job.model_copy(
                update={
                    "request_snapshot": {
                        **job.request_snapshot,
                        "source_file": {
                            **job.request_snapshot["source_file"],
                            "size_bytes": len(fake_non_pdf),
                            "checksum_sha256": fake_sha,
                        },
                    }
                }
            )
            try:
                _, non_pdf_header = publication_uc._verify_new_generation_source(non_pdf_job)
                self.assertFalse(non_pdf_header)
            finally:
                source_path.write_bytes(original_source_bytes)
                runtime.document_file_repository.update_document_file(
                    source_file.id,
                    size_bytes=len(original_source_bytes),
                    checksum_sha256=_sha256_prefixed(original_source_bytes),
                )

            # 4. 发布后下载鉴权：不得整包读取 generated_word DOCX，且能拦截实物篡改
            self.publish(runtime, job, admin)
            publication_record = runtime.document_job_repository.list_document_job_publications(job.id)[0]
            with patch.object(
                runtime.file_upload_service,
                "read_file_content",
                side_effect=AssertionError("发布件下载鉴权不得调用 read_file_content"),
            ):
                _, dl_record, dl_file = publication_uc.get_publication_file_for_download(
                    job.id, publication_record.id, user=user, trace_id="trace-batch3c-dl",
                )
            self.assertEqual(dl_record.id, publication_record.id)
            self.assertEqual(dl_file.id, publication_record.result_file_id)

            result_path = runtime.file_upload_service.resolve_file_object_path(dl_file)
            original_docx = result_path.read_bytes()
            result_path.write_bytes(original_docx[:-1] + bytes([original_docx[-1] ^ 0xFF]))
            try:
                with self.assertRaises(ApplicationError) as dl_tampered:
                    publication_uc.get_publication_file_for_download(
                        job.id, publication_record.id, user=user, trace_id="trace-batch3c-dl-bad",
                    )
                self.assertEqual(
                    (dl_tampered.exception.code, dl_tampered.exception.reason_code),
                    ("conflict", "publication_result_integrity_failed"),
                )
            finally:
                result_path.write_bytes(original_docx)


if __name__ == "__main__":
    unittest.main()
