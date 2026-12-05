"""用隔离文件与内存资源仓储验证模板 seed、历史列表和运行时启动，不连接外部服务。"""

from __future__ import annotations

import hashlib
import json
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest import TestCase
from unittest.mock import Mock, patch

import yaml
from docx import Document
from pydantic_settings import SettingsConfigDict

from app.core.config import Settings
from app.domains.document_jobs.models import DocumentJobRecord
from app.domains.resources.models import ResourceType, ResourceVersionRecord, ResourceVersionStatus
from app.domains.resources.service import ResourceVersionService
from app.domains.templates.manifest import BUNDLED_TEMPLATE_MANIFEST
from app.domains.templates.models import TemplateCatalogItem
from app.domains.templates.package_validator import TemplatePackageValidationError
from app.domains.templates.read_service import TemplateReadService
from app.domains.templates.repository import TemplateCatalogCommitUnknown
from app.domains.templates.schemas import TemplateAssetResponse


def _snapshot_hash(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


class _IsolatedSettings(Settings):
    """让真实路径派生规则只访问临时根目录，并隔离项目环境配置。"""

    model_config = SettingsConfigDict(env_file=None, env_prefix="MD2WORD_TEMPLATE_SEED_HISTORY_TEST_")
    fixture_root: Path

    @property
    def root_dir(self) -> Path:
        return self.fixture_root


class _MemoryResourceVersionRepository:
    """只实现本模块使用的仓储端口；复制记录，保留 create-only 和独立默认指针。"""

    def __init__(self) -> None:
        self.records: dict[tuple[ResourceType, str, str], ResourceVersionRecord] = {}
        self.defaults: dict[tuple[ResourceType, str], str] = {}
        self.writes: list[tuple[str, ResourceType, str, str]] = []
        self.next_versions: dict[tuple[ResourceType, str], int] = {}

    def create_resource_version(self, record: ResourceVersionRecord) -> ResourceVersionRecord:
        key = (record.resource_type, record.resource_id, record.version)
        if key in self.records:
            raise ValueError(f"资源版本已存在: {record.resource_type}/{record.resource_id}@{record.version}")
        self.records[key] = record.model_copy(deep=True)
        self.writes.append(("create", *key))
        return record.model_copy(deep=True)

    def save_resource_version(self, record: ResourceVersionRecord) -> ResourceVersionRecord:
        key = (record.resource_type, record.resource_id, record.version)
        self.records[key] = record.model_copy(deep=True)
        self.writes.append(("save", *key))
        return record.model_copy(deep=True)

    def update_resource_version_if_current(
        self,
        record: ResourceVersionRecord,
        *,
        expected_snapshot_hash: str,
        expected_status: ResourceVersionStatus | None = None,
    ) -> ResourceVersionRecord | None:
        existing = self.get_resource_version(record.resource_type, record.resource_id, record.version)
        if (
            existing is None
            or existing.status != (expected_status if expected_status is not None else record.status)
            or existing.snapshot_hash != expected_snapshot_hash
        ):
            return None
        return self.save_resource_version(record)

    def allocate_next_version(self, resource_type: ResourceType, resource_id: str, minimum_next: int) -> int:
        key = (resource_type, resource_id)
        allocated = max(self.next_versions.get(key, minimum_next), minimum_next)
        self.next_versions[key] = allocated + 1
        self.writes.append(("allocate", resource_type, resource_id, str(allocated)))
        return allocated

    def get_resource_version(
        self,
        resource_type: ResourceType,
        resource_id: str,
        version: str,
    ) -> ResourceVersionRecord | None:
        record = self.records.get((resource_type, resource_id, version))
        return record.model_copy(deep=True) if record is not None else None

    def list_resource_versions(self, resource_type: ResourceType, resource_id: str) -> list[ResourceVersionRecord]:
        return [
            record.model_copy(deep=True)
            for (kind, identifier, _), record in self.records.items()
            if (kind, identifier) == (resource_type, resource_id)
        ]

    def set_default_resource_version(self, resource_type: ResourceType, resource_id: str, version: str) -> None:
        self.defaults[(resource_type, resource_id)] = version
        self.writes.append(("default", resource_type, resource_id, version))

    def get_default_resource_version(self, resource_type: ResourceType, resource_id: str) -> ResourceVersionRecord | None:
        version = self.defaults.get((resource_type, resource_id))
        return self.get_resource_version(resource_type, resource_id, version) if version is not None else None


class TemplateSeedHistoryTests(TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="md2word-template-seed-history-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.settings = _IsolatedSettings(
            _env_file=None,
            fixture_root=self.root,
            data_dir=str(self.root / "runtime"),
            templates_manifest_path=str(self.root / "manifest.yaml"),
            templates_storage_path=str(self.root / "managed"),
            template_state_path=str(self.root / "template-state.json"),
            default_template_id="default",
        )
        self.seed_path = self._docx("resources/templates/default/seed.docx", "当前内置模板")
        self.layout_path = self._yaml("resources/template_configs/seed.yaml", "宋体")
        self.manifest_item = {
            "id": "default",
            "name": "内置模板",
            "description": "原始说明",
            "enabled": True,
            "is_default_seed": True,
            "version": 2,
            "template_path": self._relative(self.seed_path),
            "layout_config_path": self._relative(self.layout_path),
            "render_policy": {"preserve_source_columns": True},
        }
        self._write_manifest()
        self._reset_services()

    def _reset_services(self) -> None:
        self.repository = _MemoryResourceVersionRepository()
        self.resources = ResourceVersionService(self.repository)
        self.reader = TemplateReadService(self.settings, self.resources)

    def _relative(self, path: Path) -> str:
        return str(path.relative_to(self.root))

    def _docx(self, relative_path: str, text: str) -> Path:
        path = self.root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        document = Document()
        document.add_paragraph(text)
        document.save(path)
        return path

    def _yaml(self, relative_path: str, font_name: str) -> Path:
        path = self.root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            yaml.safe_dump({"schema_version": "template-config/v1", "normal": {"font_name": font_name}}, allow_unicode=True),
            encoding="utf-8",
        )
        return path

    def _write_manifest(self) -> None:
        self.settings.templates_manifest_file.write_text(
            yaml.safe_dump({"templates": [self.manifest_item]}, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )

    def _payload(
        self,
        version: int | str,
        docx_path: Path,
        *,
        layout_path: Path | None = None,
        **updates: Any,
    ) -> dict[str, Any]:
        layout_path = layout_path if layout_path is not None else self.layout_path
        return {
            "template_id": "default",
            "version": version,
            "name": "内置模板",
            "description": "原始说明",
            "docx_path": self._relative(docx_path),
            "docx_sha256": "sha256:" + hashlib.sha256(docx_path.read_bytes()).hexdigest(),
            "layout_config_path": self._relative(layout_path),
            "layout_config_sha256": "sha256:" + hashlib.sha256(layout_path.read_bytes()).hexdigest(),
            "render_policy": {"preserve_source_columns": True},
            **updates,
        }

    def _register(
        self,
        version: int | str,
        payload: dict[str, Any],
        *,
        status: ResourceVersionStatus = ResourceVersionStatus.PUBLISHED,
        snapshot_hash: str | None = None,
    ) -> ResourceVersionRecord:
        return self.repository.create_resource_version(
            ResourceVersionRecord(
                resource_type="template",
                resource_id="default",
                version=str(version),
                status=status,
                snapshot_hash=snapshot_hash if snapshot_hash is not None else _snapshot_hash(payload),
                payload_ref=f"template:default@{version}",
                payload=payload,
            )
        )

    def _repository_snapshot(self) -> tuple[dict, dict, list]:
        return (
            {key: record.model_dump(mode="json") for key, record in self.repository.records.items()},
            self.repository.defaults.copy(),
            self.repository.writes.copy(),
        )

    def _assert_asset(self, asset: TemplateAssetResponse, path: Path) -> None:
        self.assertTrue(asset.exists)
        self.assertEqual(asset.file_name, path.name)
        self.assertEqual(asset.sha256, hashlib.sha256(path.read_bytes()).hexdigest())

    def test_empty_bootstrap_creates_seed_once_and_initializes_default(self) -> None:
        self.reader.bootstrap_manifest_versions()

        record = self.repository.get_resource_version("template", "default", "2")
        self.assertIsNotNone(record)
        self.assertEqual(record.status, ResourceVersionStatus.PUBLISHED)
        self.assertEqual(record.payload, self._payload(2, self.seed_path))
        self.assertEqual(record.snapshot_hash, _snapshot_hash(record.payload))
        self.assertEqual(self.repository.defaults, {("template", "default"): "2"})
        self.assertEqual(self.repository.writes, [("create", "template", "default", "2"), ("default", "template", "default", "2")])
        before = self._repository_snapshot()

        self.reader.bootstrap_manifest_versions()

        self.assertEqual(self._repository_snapshot(), before)

    def test_new_seed_preserves_existing_old_default(self) -> None:
        old_path = self._docx("history/original.docx", "旧默认模板")
        old_record = self._register(1, self._payload(1, old_path))
        self.resources.set_default("template", "default", "1")

        self.reader.bootstrap_manifest_versions()

        self.assertEqual(self.repository.get_resource_version("template", "default", "1"), old_record)
        self.assertEqual(self.repository.get_default_resource_version("template", "default").version, "1")
        self.assertEqual(self.repository.get_resource_version("template", "default", "2").status, ResourceVersionStatus.PUBLISHED)
        before = self._repository_snapshot()
        self.reader.bootstrap_manifest_versions()
        self.assertEqual(self._repository_snapshot(), before)

    def test_bootstrap_preflights_all_new_seeds_before_any_write(self) -> None:
        invalid_layout = self.root / "invalid-layout.yaml"
        invalid_layout.write_text("schema_version: template-config/v1\npage_setup: {left_margin: -1}\n")
        self.settings.templates_manifest_file.write_text(yaml.safe_dump({
            "templates": [
                self.manifest_item,
                {**self.manifest_item, "id": "other", "layout_config_path": self._relative(invalid_layout)},
            ],
        }))

        with self.assertRaises(TemplatePackageValidationError) as caught:
            self.reader.bootstrap_manifest_versions()

        self.assertEqual(caught.exception.code, "below_minimum")
        self.assertEqual(self._repository_snapshot(), ({}, {}, []))

    def test_bootstrap_rejects_changed_registered_layout_without_overwriting_identity(self) -> None:
        self.reader.bootstrap_manifest_versions()
        before = self._repository_snapshot()
        self._yaml(self._relative(self.layout_path), "另一种字体")

        with self.assertRaises(TemplatePackageValidationError) as caught:
            self.reader.bootstrap_manifest_versions()

        self.assertEqual(caught.exception.code, "template_layout_config_hash_mismatch")
        self.assertEqual(self._repository_snapshot(), before)

    def test_new_bundled_seed_rejects_even_inactive_external_logo_declarations(self) -> None:
        self.manifest_item["version"] = 3
        self._write_manifest()
        self.layout_path.write_text(
            "schema_version: template-config/v1\nheader: {enabled: false, logo_path: company.png}\n",
            encoding="utf-8",
        )

        with self.assertRaises(TemplatePackageValidationError) as caught:
            self.reader.bootstrap_manifest_versions()

        self.assertEqual(caught.exception.code, "template_external_logo_forbidden")
        self.assertEqual(self._repository_snapshot(), ({}, {}, []))

    def test_invalid_upload_or_layout_leaves_no_draft_files_or_repository_writes(self) -> None:
        self.reader.bootstrap_manifest_versions()
        before = self._repository_snapshot()
        manifest = self.settings.templates_manifest_file.read_bytes()
        invalid_docx = self.root / "bad.docx"
        invalid_docx.write_bytes(b"invalid")
        invalid_layout = self.root / "bad-layout.yaml"
        invalid_layout.write_text("schema_version: template-config/v1\nnormal: {word_style_name: Table Grid}\n")
        new_upload = self._docx("uploads/valid.docx", "有效上传")
        cases = (
            (
                lambda: self.reader.create_template(
                    template_id="custom", name="自定义", description="", source_path=new_upload,
                    source_filename=new_upload.name, layout_config_path=None,
                ),
                "template_layout_config_required",
            ),
            (
                lambda: self.reader.create_template_version(
                    "default", source_path=new_upload, source_filename=new_upload.name, layout_config_path=" ",
                ),
                "template_layout_config_required",
            ),
            (
                lambda: self.reader.create_template(
                    template_id="custom", name="自定义", description="", source_path=new_upload,
                    source_filename=new_upload.name, layout_config_path=self._relative(invalid_layout),
                ),
                "unknown_word_style",
            ),
            (
                lambda: self.reader.replace_template_file(
                    "default", source_path=invalid_docx, source_filename=invalid_docx.name,
                ),
                "docx_package_invalid",
            ),
            (
                lambda: self.reader.create_template_version(
                    "default", source_path=new_upload, source_filename=new_upload.name,
                    layout_config_path=self._relative(invalid_layout),
                ),
                "unknown_word_style",
            ),
        )
        for action, code in cases:
            with self.subTest(code=code):
                with self.assertRaises(TemplatePackageValidationError) as caught:
                    action()
                self.assertEqual(caught.exception.code, code)
                self.assertTrue(new_upload.is_file())
                self.assertFalse(self.settings.templates_storage_dir.exists())
                self.assertEqual(self.settings.templates_manifest_file.read_bytes(), manifest)
                self.assertEqual(self._repository_snapshot(), before)

    def test_publish_revalidates_draft_bytes_and_verification_binding_before_writing(self) -> None:
        self.reader.bootstrap_manifest_versions()
        draft_path = self._docx("history/draft.docx", "发布草稿")
        draft_content = draft_path.read_bytes()
        draft = self._register(3, self._payload(3, draft_path), status=ResourceVersionStatus.DRAFT)
        bound = self.resources.resolve_version("template", "default", "3", allow_draft=True).model_dump(mode="json")
        job = DocumentJobRecord(
            id="verification-job", tenant_id="tenant", company_id="company", created_by="admin",
            source_file_id="source", status="succeeded", stage="completed", template_version_id="default@3",
            request_snapshot={"resources": {"template": bound}},
        )
        self.reader.document_job_repository = Mock(get_document_job=Mock(return_value=job))

        def publish():
            return self.reader.publish_template_version(
                "default", 3, make_default=True, publish_reason="通过验收",
                verification_job_id=job.id, verification_note="验证成功",
            )

        before = self._repository_snapshot()
        self._docx(self._relative(draft_path), "验证后替换的合法 DOCX")
        with self.assertRaises(TemplatePackageValidationError) as caught:
            publish()
        self.assertEqual(caught.exception.code, "template_docx_hash_mismatch")
        self.assertEqual(self._repository_snapshot(), before)
        self.assertFalse(self.settings.template_state_file.exists())
        draft_path.write_bytes(draft_content)

        modified_payload = {**draft.payload, "layout_config_path": None, "layout_config_sha256": None}
        self.repository.save_resource_version(draft.model_copy(update={
            "payload": modified_payload, "snapshot_hash": _snapshot_hash(modified_payload),
        }))
        rebound = self._repository_snapshot()
        with self.assertRaises(TemplatePackageValidationError) as caught:
            publish()
        self.assertEqual(caught.exception.code, "legacy_internal_only")
        self.assertEqual(self._repository_snapshot(), rebound)
        self.assertFalse(self.settings.template_state_file.exists())

        self.repository.save_resource_version(draft)
        rebound_job = job.model_copy(update={"request_snapshot": {"resources": {
            "template": {**bound, "snapshot_hash": "sha256:" + "0" * 64},
        }}})
        self.reader.document_job_repository.get_document_job.return_value = rebound_job
        with self.assertRaises(TemplatePackageValidationError) as caught:
            publish()
        self.assertEqual(caught.exception.code, "template_verification_resource_mismatch")

        self.reader.document_job_repository.get_document_job.return_value = job
        self.assertEqual(publish().status, "published")
        self.assertEqual(self.repository.get_default_resource_version("template", "default").version, "3")

    def test_catalog_publish_requires_bound_draft_proof(self) -> None:
        draft_path = self._docx("history/catalog-draft.docx", "目录草稿")
        self._register(3, self._payload(3, draft_path), status=ResourceVersionStatus.DRAFT)
        job = DocumentJobRecord(
            id="verification-job", tenant_id="tenant", company_id="company", created_by="admin",
            source_file_id="source", status="succeeded", stage="completed", template_version_id="default@3",
        )
        catalog = Mock(get_template=Mock(return_value=TemplateCatalogItem(id="default", name="内置模板")))
        self.reader.catalog_repository = catalog
        self.reader.document_job_repository = Mock(get_document_job=Mock(return_value=job))

        with self.assertRaises(TemplatePackageValidationError) as caught:
            self.reader.publish_template_version(
                "default", 3, make_default=True, publish_reason="准备发布",
                verification_job_id=job.id, verification_note="仅完成任务",
            )
        self.assertEqual(caught.exception.code, "template_verification_resource_mismatch")
        catalog.publish_template_version.assert_not_called()

    def test_catalog_seed_reads_bundled_file_and_preserves_older_default(self) -> None:
        bundled_path = self.root / BUNDLED_TEMPLATE_MANIFEST
        bundled_path.write_bytes(self.settings.templates_manifest_file.read_bytes())
        self.settings.templates_manifest_path = str(bundled_path)
        old_path = self._docx("resources/templates/history/old-catalog-seed.docx", "旧默认")
        self._register(1, self._payload(1, old_path))
        self.repository.set_default_resource_version("template", "default", "1")
        self.reader.catalog_repository = catalog = Mock(
            get_default_template_id=Mock(return_value=None),
            get_template=Mock(return_value=None),
        )
        catalog.bootstrap_seed.side_effect = lambda _item, record: self.repository.create_resource_version(record)

        self.reader.bootstrap_manifest_versions()

        catalog.initialize_default_template.assert_called_once_with("default", "1")
        self.assertEqual(self.repository.get_default_resource_version("template", "default").version, "1")
        self.assertEqual(self.repository.get_resource_version("template", "default", "2").status, "published")
        self.assertFalse(self.settings.template_state_file.exists())

    def test_catalog_seed_does_not_reinstate_deleted_default(self) -> None:
        bundled_path = self.root / BUNDLED_TEMPLATE_MANIFEST
        bundled_path.write_bytes(self.settings.templates_manifest_file.read_bytes())
        self.settings.templates_manifest_path = str(bundled_path)
        self.seed_path.unlink()
        self.reader.catalog_repository = catalog = Mock(
            get_default_template_id=Mock(return_value="custom"),
            get_template=Mock(return_value=TemplateCatalogItem(id="default", name="内置模板", deleted=True)),
        )

        self.reader.bootstrap_manifest_versions()

        catalog.bootstrap_seed.assert_not_called()
        catalog.initialize_default_template.assert_not_called()
        self.assertIsNone(self.repository.get_resource_version("template", "default", "2"))
        self.assertEqual(self.reader.get_default_template_id(), "custom")

    def test_catalog_upload_distinguishes_rollback_and_unknown_commit(self) -> None:
        manifest = self.settings.templates_manifest_file.read_bytes()
        catalog = Mock(get_template=Mock(return_value=None))
        self.reader.catalog_repository = catalog

        def create(source: Path) -> None:
            self.reader.create_template(
                template_id="custom", name="自定义模板", description="", source_path=source,
                source_filename="upload.docx", layout_config_path=self._relative(self.layout_path),
            )

        catalog.create_template.side_effect = RuntimeError("事务回滚")
        with self.assertRaisesRegex(RuntimeError, "事务回滚"):
            create(self._docx("rollback.docx", "回滚"))
        version_dir = self.settings.templates_storage_dir / "custom" / "v1"
        self.assertEqual(list(version_dir.rglob("*.docx")), [])

        catalog.create_template.side_effect = TemplateCatalogCommitUnknown()
        with self.assertRaises(TemplateCatalogCommitUnknown):
            create(self._docx("unknown.docx", "提交待核对"))
        unresolved = next(version_dir.rglob("*.docx"))

        def commit_then_disconnect(item: TemplateCatalogItem, record: ResourceVersionRecord) -> None:
            self.repository.create_resource_version(record)
            catalog.get_template.return_value = item
            raise TemplateCatalogCommitUnknown()

        catalog.create_template.side_effect = commit_then_disconnect
        create(self._docx("committed.docx", "已提交"))
        committed = self.repository.get_resource_version("template", "custom", "1")
        self.assertNotEqual(self.root / committed.payload["docx_path"], unresolved)
        self.assertEqual(len(list(version_dir.rglob("*.docx"))), 2)
        detail = self.reader.get_template_detail("custom", url_for=None)
        self.assertTrue(detail.template.exists)
        self.assertFalse(detail.downloadable)
        self.assertEqual(self.settings.templates_manifest_file.read_bytes(), manifest)
        self.assertFalse(self.settings.template_state_file.exists())

    def test_catalog_create_rejects_path_segments_before_storage(self) -> None:
        self.reader.catalog_repository = catalog = Mock()
        source = self._docx("unsafe.docx", "无效模板 ID")
        for template_id in (".", ".."):
            with self.subTest(template_id=template_id), self.assertRaisesRegex(ValueError, "template_id"):
                self.reader.create_template(
                    template_id=template_id, name="无效模板", description="", source_path=source,
                    source_filename="unsafe.docx", layout_config_path=None,
                )
        catalog.create_template.assert_not_called()
        self.assertTrue(source.exists())
        self.assertFalse(self.settings.templates_storage_dir.exists())

    def test_unbound_layout_is_internal_only_for_legacy_resolution(self) -> None:
        self.reader.bootstrap_manifest_versions()
        draft_path = self._docx("history/unbound.docx", "只使用 Word 模板")
        draft = self._register(
            3, self._payload(3, draft_path, layout_config_path=None, layout_config_sha256=None),
            status=ResourceVersionStatus.DRAFT,
        )
        self.reader.update_template_metadata("default", layout_config_path="missing-manifest-layout.yaml")
        self.reader.document_job_repository = Mock()
        before = self._repository_snapshot()
        with self.assertRaises(TemplatePackageValidationError) as caught:
            self.reader.publish_template_version(
                "default", 3, make_default=True, publish_reason="通过验收",
                verification_job_id="old-verification", verification_note="历史验证成功",
            )
        self.assertEqual(caught.exception.code, "legacy_internal_only")
        self.reader.document_job_repository.get_document_job.assert_not_called()
        self.assertEqual(self._repository_snapshot(), before)

        with self.assertRaises(TemplatePackageValidationError) as caught:
            self.reader.resolve_template_version("default@3", allow_draft=True, for_new_binding=True)
        self.assertEqual(caught.exception.code, "legacy_internal_only")

        self.repository.save_resource_version(draft.model_copy(update={"status": ResourceVersionStatus.PUBLISHED}))
        self.repository.set_default_resource_version("template", "default", "3")
        historical = self.reader.resolve_template_version("default@3")
        self.assertIsNone(historical.layout_config_path)
        self.assertEqual(historical.template_path, draft_path)
        version = next(item for item in self.reader.list_template_versions("default") if item.version == 3)
        self.assertTrue(version.legacy_internal_only)
        self.assertFalse(version.layout_config.exists)
        self.assertTrue(self.reader.get_template_detail("default", url_for=None).legacy_internal_only)
        for version_id in (None, "default@3"):
            with self.subTest(version_id=version_id), self.assertRaises(TemplatePackageValidationError) as caught:
                self.reader.resolve_template_version(version_id, for_new_binding=True)
            self.assertEqual(caught.exception.code, "legacy_internal_only")

    def test_external_logo_policy_distinguishes_draft_declaration_and_legacy_use(self) -> None:
        self.reader.bootstrap_manifest_versions()
        docx_path = self._docx("history/logo.docx", "外部页眉图像")
        for target, overrides, expected_field in (
            ("基础配置", {}, "header.logo_path"),
            ("语言覆盖", {"en": {"header": {"logo_path": " ", "enabled": True}}},
             "language_overrides.header.logo_path"),
        ):
            with self.subTest(target=target):
                layout_path = self.root / "logo-layout.yaml"
                layout_path.write_text(yaml.safe_dump({
                    "schema_version": "template-config/v1",
                    "header": {"logo_path": "logo.png", "enabled": False} if not overrides else {"enabled": False},
                    "language_overrides": overrides,
                }))
                version = 3 if not overrides else 4
                draft = self._register(
                    version, self._payload(version, docx_path, layout_path=layout_path),
                    status=ResourceVersionStatus.DRAFT,
                )
                version_id = f"default@{version}"
                self.assertIsNotNone(
                    self.reader.resolve_template_version(version_id, allow_draft=True, for_new_binding=True).resource_binding,
                )
                before = self._repository_snapshot()
                with self.assertRaises(TemplatePackageValidationError) as caught:
                    self.reader.publish_template_version(
                        "default", version, make_default=True, publish_reason="试发",
                        verification_job_id="proof", verification_note="验证完成",
                    )
                self.assertEqual((caught.exception.code, caught.exception.path),
                                 ("template_external_logo_forbidden", expected_field))
                self.assertEqual(self._repository_snapshot(), before)

                self.repository.save_resource_version(draft.model_copy(update={"status": ResourceVersionStatus.PUBLISHED}))
                if not overrides:
                    self.assertIsNotNone(self.reader.resolve_template_version(version_id, for_new_binding=True).resource_binding)
                else:
                    for content in (None, b"mutable logo bytes"):
                        if content is not None:
                            (self.root / " ").write_bytes(content)
                        with self.assertRaises(TemplatePackageValidationError) as caught:
                            self.reader.resolve_template_version(version_id, for_new_binding=True)
                        self.assertEqual(caught.exception.code, "legacy_internal_only")
                    self.assertEqual(self.reader.resolve_template_version(version_id).layout_config_path, layout_path)

    def test_publish_cas_refuses_changes_after_preflight_without_switching_default(self) -> None:
        self.reader.bootstrap_manifest_versions()
        draft_path = self._docx("history/verified.docx", "已验证的模板")
        draft = self._register(3, self._payload(3, draft_path), status=ResourceVersionStatus.DRAFT)
        bound = self.resources.resolve_version("template", "default", "3", allow_draft=True).model_dump(mode="json")
        job = DocumentJobRecord(
            id="verification-job", tenant_id="tenant", company_id="company", created_by="admin",
            source_file_id="source", status="succeeded", stage="completed", template_version_id="default@3",
            request_snapshot={"resources": {"template": bound}},
        )
        self.reader.document_job_repository = Mock(get_document_job=Mock(return_value=job))
        self.reader.audit_service = Mock()
        check = self.reader.validate_registered_template_package
        changed_payload = self._payload(3, self._docx("history/replacement.docx", "未验证的同号模板"))
        changes = (
            draft.model_copy(update={"payload": changed_payload, "snapshot_hash": _snapshot_hash(changed_payload)}),
            draft.model_copy(update={"status": ResourceVersionStatus.DISABLED}),
        )
        for changed in changes:
            with self.subTest(status=changed.status):
                self.repository.save_resource_version(draft)
                before = self.repository.writes.copy()

                def preflight_and_change(record, **kwargs):
                    check(record, **kwargs)
                    self.repository.save_resource_version(changed)

                with patch.object(self.reader, "validate_registered_template_package", side_effect=preflight_and_change):
                    with self.assertRaises(TemplatePackageValidationError) as caught:
                        self.reader.publish_template_version(
                            "default", 3, make_default=True, publish_reason="通过验收",
                            verification_job_id=job.id, verification_note="验证成功",
                            actor=Mock(actor_id="publisher"),
                        )
                self.assertEqual(caught.exception.code, "template_draft_conflict")
                self.assertEqual(self.repository.get_resource_version("template", "default", "3"), changed)
                self.assertEqual(self.repository.get_default_resource_version("template", "default").version, "2")
                self.assertEqual(self.repository.writes, [*before, ("save", "template", "default", "3")])
                self.assertFalse(self.settings.template_state_file.exists())
                self.reader.audit_service.record.assert_not_called()

    def test_bundled_identity_and_payload_conflicts_fail_without_writes(self) -> None:
        cases = ("docx_path", "docx_sha256", "docx_bytes", "template_id", "version", "snapshot_hash", "draft")
        old_path = self._docx("history/old-default.docx", "保留默认")
        other_path = self._docx("history/different.docx", "不同文件")
        for case in cases:
            with self.subTest(case=case):
                self._reset_services()
                self._register(1, self._payload(1, old_path))
                self.resources.set_default("template", "default", "1")
                payload = self._payload(2, self.seed_path)
                if case == "docx_path":
                    payload["docx_path"] = self._relative(other_path)
                elif case == "docx_sha256":
                    payload["docx_sha256"] = "sha256:" + "0" * 64
                elif case == "template_id":
                    payload["template_id"] = "other"
                elif case == "version":
                    payload["version"] = 99
                self._register(
                    2,
                    payload,
                    status=ResourceVersionStatus.DRAFT if case == "draft" else ResourceVersionStatus.PUBLISHED,
                    snapshot_hash="sha256:" + "0" * 64 if case == "snapshot_hash" else None,
                )
                if case == "docx_bytes":
                    self._docx(self._relative(self.seed_path), "同路径文件内容已改变")
                before = self._repository_snapshot()

                with self.assertRaisesRegex(ValueError, "default@2"):
                    self.reader.bootstrap_manifest_versions()

                self.assertEqual(self._repository_snapshot(), before)

    def test_published_seed_accepts_managed_relative_path_without_writes(self) -> None:
        self.settings = self.settings.model_copy(update={"templates_storage_path": str(self.root / "var/config/templates")})
        self._reset_services()
        managed_path = self.settings.templates_storage_dir / "default/v2/published.docx"
        managed_path.parent.mkdir(parents=True)
        managed_path.write_bytes(self.seed_path.read_bytes())
        self._register(2, self._payload(2, managed_path, publish_reason="生产已发布副本"))
        self.resources.set_default("template", "default", "2")
        before = self._repository_snapshot()

        self.reader.bootstrap_manifest_versions()
        self.reader.bootstrap_manifest_versions()

        self.assertEqual(self._repository_snapshot(), before)

    def test_seed_identity_accepts_normalized_paths_and_preserves_status(self) -> None:
        managed_path = self.settings.templates_storage_dir / "default/v2/published.docx"
        managed_path.parent.mkdir(parents=True)
        managed_path.write_bytes(self.seed_path.read_bytes())
        paths = (
            str(managed_path),
            self._relative(managed_path.parent / "nested/../published.docx"),
            str(managed_path.parent / "nested/../published.docx"),
            str(self.seed_path.parent / "nested/../seed.docx"),
        )
        for docx_path in paths:
            for status in (ResourceVersionStatus.PUBLISHED, ResourceVersionStatus.DISABLED, ResourceVersionStatus.SUPERSEDED):
                with self.subTest(docx_path=docx_path, status=status):
                    self._reset_services()
                    self._register(1, self._payload(1, self.seed_path))
                    self.resources.set_default("template", "default", "1")
                    payload = self._payload(2, self.seed_path)
                    payload["docx_path"] = docx_path
                    self._register(2, payload, status=status)
                    before = self._repository_snapshot()

                    self.reader.bootstrap_manifest_versions()

                    self.assertEqual(self._repository_snapshot(), before)

    def test_managed_seed_rejects_identity_conflicts_and_path_escapes(self) -> None:
        managed_path = self.settings.templates_storage_dir / "default/v2/published.docx"
        managed_path.parent.mkdir(parents=True)
        managed_path.write_bytes(self.seed_path.read_bytes())
        outside = self._docx("outside.docx", "受管目录外的文件")
        linked_path = managed_path.parent / "outside-link.docx"
        linked_path.symlink_to(outside)
        invalid_paths = (
            "managed/default/v1/published.docx",
            "managed/other/v2/published.docx",
            "managed/default/v20/published.docx",
            "managed/default/v2/../published.docx",
            self._relative(linked_path),
            self._relative(outside),
            str(managed_path.parent),
            "",
            None,
            42,
        )
        cases = [("docx_path", value) for value in invalid_paths] + [
            ("docx_sha256", "sha256:" + "0" * 64),
            ("template_id", "other"),
            ("version", 3),
            ("snapshot_hash", "sha256:" + "0" * 64),
            ("status", ResourceVersionStatus.DRAFT),
        ]
        for field, value in cases:
            with self.subTest(field=field, value=value):
                self._reset_services()
                self._register(1, self._payload(1, self.seed_path))
                self.resources.set_default("template", "default", "1")
                payload = self._payload(2, managed_path)
                if field not in ("snapshot_hash", "status"):
                    payload[field] = value
                self._register(
                    2,
                    payload,
                    status=value if field == "status" else ResourceVersionStatus.PUBLISHED,
                    snapshot_hash=value if field == "snapshot_hash" else None,
                )
                before = self._repository_snapshot()

                with self.assertRaisesRegex(ValueError, "模板 seed 版本与已登记资源冲突: default@2"):
                    self.reader.bootstrap_manifest_versions()

                self.assertEqual(self._repository_snapshot(), before)

    def test_build_runtime_accepts_published_managed_seed(self) -> None:
        from app.domains.translation.modes import TRANSLATION_MODE_SPECS, translation_prompt_path
        from app.infrastructure.persistence.factory import build_file_persistence_adapters
        from app.main import build_runtime

        settings = self.settings.model_copy(update={
            "app_env": "test",
            "jobs_repository_backend": "file",
            "jobs_artifact_storage_backend": "local_file",
            "document_jobs_worker_backend": "disabled",
            "translation_provider_backend": "disabled",
            "word_preview_backend": "disabled",
            "openai_api_key": "",
            "mineru_api_token": "",
        })
        # 启动还会登记术语与翻译 seed；所有资源副本仍由临时 root_dir 隔离。
        repo_root = Path(__file__).resolve().parents[1]
        settings.term_rules_seed_file.parent.mkdir(parents=True)
        settings.term_rules_seed_file.write_bytes((repo_root / settings.term_rules_seed_path).read_bytes())
        for spec in TRANSLATION_MODE_SPECS.values():
            if spec.language_pair is not None:
                prompt_path = translation_prompt_path(settings.root_dir, spec.language_pair)
                prompt_path.parent.mkdir(parents=True, exist_ok=True)
                prompt_path.write_bytes(translation_prompt_path(repo_root, spec.language_pair).read_bytes())
        managed_path = settings.templates_storage_dir / "default/v2/published.docx"
        managed_path.parent.mkdir(parents=True)
        managed_path.write_bytes(self.seed_path.read_bytes())
        record = self._register(2, self._payload(2, managed_path))
        self.resources.set_default("template", "default", "2")
        before = self._repository_snapshot()
        adapters = replace(
            build_file_persistence_adapters(settings.data_path),
            resource_version_repository=self.repository,
        )

        with patch("app.main.build_persistence_adapters", return_value=adapters) as build_adapters:
            runtime = build_runtime(settings, initialize=True)

        build_adapters.assert_called_once_with(settings, initialize=True)
        self.assertIs(runtime.resource_version_service.repository, self.repository)
        self.assertEqual(self.repository.get_resource_version("template", "default", "2"), record)
        self.assertEqual(self.repository.get_default_resource_version("template", "default"), record)
        self.assertEqual([write for write in self.repository.writes if write[1] == "template"], before[2])
        self.assertEqual(runtime.template_read_service.get_default_template_id(), "default")
        self.assertIsNone(runtime.document_job_task_queue)

    def test_metadata_and_publication_fields_do_not_replace_old_snapshot(self) -> None:
        payload = self._payload(
            2,
            self.seed_path,
            verification_job_id="verified-job",
            verification_note="已核验",
            verified_by="reviewer",
            verified_at="2026-10-31T08:00:00+00:00",
            publish_reason="验证后发布",
            published_by="publisher",
            published_at="2026-10-31T09:00:00+00:00",
        )
        self._register(2, payload)
        self.resources.set_default("template", "default", "2")
        updated_layout = self._yaml("metadata/updated-layout.yaml", "黑体")
        before = self._repository_snapshot()
        self.reader.update_template_metadata(
            "default",
            name="新的显示名称",
            description="新的描述",
            layout_config_path=self._relative(updated_layout),
            render_policy={"preserve_source_columns": False},
        )

        TemplateReadService(self.settings, self.resources).bootstrap_manifest_versions()

        self.assertEqual(self._repository_snapshot(), before)

    def test_closed_bundled_seeds_stay_closed_without_taking_default(self) -> None:
        old_path = self._docx("history/closed-default.docx", "继续使用旧默认")
        for status in (ResourceVersionStatus.DISABLED, ResourceVersionStatus.SUPERSEDED):
            for has_default in (False, True):
                with self.subTest(status=status, has_default=has_default):
                    self._reset_services()
                    if has_default:
                        self._register(1, self._payload(1, old_path))
                        self.resources.set_default("template", "default", "1")
                    self._register(2, self._payload(2, self.seed_path))
                    if status == ResourceVersionStatus.DISABLED:
                        self.resources.disable("template", "default", "2")
                    else:
                        self.resources.mark_superseded("template", "default", "2")
                    before = self._repository_snapshot()

                    self.reader.bootstrap_manifest_versions()

                    self.assertEqual(self._repository_snapshot(), before)

    def test_custom_upload_draft_is_not_published_by_bootstrap(self) -> None:
        self.reader.bootstrap_manifest_versions()
        upload = self._docx("uploads/custom.docx", "自定义上传")
        self.reader.create_template(
            template_id="custom",
            name="上传模板",
            description="自定义",
            source_path=upload,
            source_filename="custom.docx",
            layout_config_path=self._relative(self.layout_path),
        )
        before = self._repository_snapshot()

        self.reader.bootstrap_manifest_versions()

        self.assertEqual(self._repository_snapshot(), before)
        self.assertEqual(self.repository.get_resource_version("template", "custom", "1").status, ResourceVersionStatus.DRAFT)
        self.assertIsNone(self.repository.get_default_resource_version("template", "custom"))

    def test_seed_flag_is_required_even_for_file_inside_bundled_root(self) -> None:
        self.manifest_item["is_default_seed"] = False
        self._write_manifest()
        self._reset_services()
        self._register(2, self._payload(2, self.seed_path), status=ResourceVersionStatus.DRAFT)
        before = self._repository_snapshot()

        self.reader.bootstrap_manifest_versions()

        self.assertEqual(self._repository_snapshot(), before)
        self.assertIsNone(self.repository.get_default_resource_version("template", "default"))

    def test_default_replacement_draft_is_excluded_from_bundled_seed_check(self) -> None:
        for storage_path in (self.root / "managed", self.root / "resources/templates/uploads"):
            with self.subTest(storage_path=storage_path):
                self.settings = self.settings.model_copy(update={"templates_storage_path": str(storage_path)})
                self._write_manifest()
                self._reset_services()
                self.reader.bootstrap_manifest_versions()
                replacement = self._docx("uploads/replacement.docx", "替换内置模板")
                self.reader.replace_template_file("default", source_path=replacement, source_filename="replacement.docx")
                before = self._repository_snapshot()

                TemplateReadService(self.settings, self.resources).bootstrap_manifest_versions()

                self.assertEqual(self._repository_snapshot(), before)
                self.assertEqual(self.repository.get_resource_version("template", "default", "3").status, ResourceVersionStatus.DRAFT)
                self.assertEqual(self.repository.get_default_resource_version("template", "default").version, "2")

    def test_bundled_classification_uses_resolved_path(self) -> None:
        outside = self._docx("uploads/external.docx", "bundled 根目录外文件")
        linked_path = self.root / "resources/templates/default/external-link.docx"
        linked_path.symlink_to(outside)
        self.manifest_item["template_path"] = self._relative(linked_path)
        self._write_manifest()
        self._reset_services()
        self._register(2, self._payload(2, outside), status=ResourceVersionStatus.DRAFT)
        before = self._repository_snapshot()

        self.reader.bootstrap_manifest_versions()

        self.assertEqual(self._repository_snapshot(), before)

    def test_payload_only_history_retains_assets_status_and_publication_fields(self) -> None:
        old_path = self._docx("history/old.docx", "历史模板")
        old_layout = self._yaml("history/old-layout.yaml", "仿宋")
        metadata = {
            "render_policy": {"preserve_source_columns": False},
            "verification_job_id": "history-job",
            "verification_note": "历史验证记录",
            "verified_by": "history-reviewer",
            "verified_at": "2026-10-30T08:00:00+00:00",
            "publish_reason": "历史发布原因",
            "published_by": "history-publisher",
            "published_at": "2026-10-30T09:00:00+00:00",
        }
        old_record = self._register(1, self._payload(1, old_path, layout_path=old_layout, **metadata))
        self.resources.set_default("template", "default", "1")
        for version, status in ((3, ResourceVersionStatus.DRAFT), (4, ResourceVersionStatus.DISABLED), (5, ResourceVersionStatus.SUPERSEDED)):
            self._register(version, self._payload(version, old_path, layout_path=old_layout), status=status)
        self.reader.bootstrap_manifest_versions()
        before = self._repository_snapshot()

        versions = self.reader.list_template_versions("default")

        self.assertEqual([item.version for item in versions], [5, 4, 3, 2, 1])
        self.assertEqual([item.status for item in versions], ["superseded", "disabled", "draft", "published", "published"])
        history = versions[-1]
        self.assertEqual(history.template_version_id, "default@1")
        self.assertTrue(history.is_default)
        self.assertTrue(history.is_current)
        self.assertTrue(all(not item.is_default and not item.is_current for item in versions[:-1]))
        self.assertEqual(history.snapshot_hash, old_record.snapshot_hash)
        self._assert_asset(history.template, old_path)
        self._assert_asset(history.layout_config, old_layout)
        for key, value in metadata.items():
            actual = getattr(history, key)
            self.assertEqual(actual.isoformat() if key.endswith("_at") else actual, value)
        self.assertEqual(self._repository_snapshot(), before)

    def test_registered_paths_win_over_candidates_and_missing_assets_stay_missing(self) -> None:
        for source in ("managed", "manifest", "payload_only"):
            with self.subTest(source=source):
                self.settings = self.settings.model_copy(update={"templates_storage_path": str(self.root / source / "managed")})
                self._reset_services()
                version = 2 if source == "manifest" else 1
                target = self._docx(f"history/{source}-target.docx", f"快照目标 {source}")
                candidate = self.seed_path
                if source == "managed":
                    candidate = self._docx(f"{source}/managed/default/v1/a-residual.docx", "目录残留")
                    target = self._docx(f"{source}/managed/default/v1/z-target.docx", "目录内快照目标")
                self._register(version, self._payload(version, target))
                before = self._repository_snapshot()

                listed = {item.version: item for item in self.reader.list_template_versions("default")}

                self._assert_asset(listed[version].template, target)
                target.unlink()
                listed_missing = {item.version: item for item in self.reader.list_template_versions("default")}
                self.assertFalse(listed_missing[version].template.exists)
                self.assertEqual(listed_missing[version].template.file_name, target.name)
                self.assertIsNone(listed_missing[version].template.sha256)
                self.assertTrue(candidate.exists())
                self.assertEqual(self._repository_snapshot(), before)

    def test_integer_alias_records_own_overlapping_paths_and_missing_assets(self) -> None:
        for source in ("managed", "manifest", "payload_only"):
            for has_later_alias in (False, True):
                with self.subTest(source=source, has_later_alias=has_later_alias):
                    case = f"{source}-{has_later_alias}"
                    self.settings = self.settings.model_copy(update={"templates_storage_path": str(self.root / case / "managed")})
                    self._reset_services()
                    version = 2 if source == "manifest" else 1
                    target = self._docx(f"history/{case}-old.docx", "别名记录拥有的历史文件")
                    old_layout = self._yaml(f"history/{case}-layout.yaml", "仿宋")
                    candidate = self.seed_path
                    if source == "managed":
                        candidate = self._docx(f"{case}/managed/default/v1/a-residual.docx", "不能顶替快照的目录残留")
                    metadata = {
                        "render_policy": {"preserve_source_columns": False},
                        "verification_job_id": "alias-history-job",
                        "verification_note": "别名版本验证记录",
                        "verified_by": "alias-reviewer",
                        "verified_at": "2026-10-30T08:00:00+00:00",
                        "publish_reason": "别名版本发布原因",
                        "published_by": "alias-publisher",
                        "published_at": "2026-10-30T09:00:00+00:00",
                    }
                    first_key = f"00{version}" if has_later_alias else f"0{version}"
                    record = self._register(
                        first_key,
                        self._payload(version, target, layout_path=old_layout, **metadata),
                        status=ResourceVersionStatus.DISABLED,
                    )
                    if has_later_alias:
                        later_path = self._docx(f"history/{case}-later.docx", "后来的等价别名")
                        self._register(f"0{version}", self._payload(version, later_path), status=ResourceVersionStatus.DRAFT)
                    before = self._repository_snapshot()

                    for missing in (False, True):
                        if missing:
                            target.unlink()
                        versions = self.reader.list_template_versions("default")
                        selected = [item for item in versions if item.version == version]

                        self.assertEqual(len(selected), 1)
                        item = selected[0]
                        self.assertEqual(item.status, "disabled")
                        self.assertEqual(item.snapshot_hash, record.snapshot_hash)
                        self._assert_asset(item.layout_config, old_layout)
                        for key, value in metadata.items():
                            actual = getattr(item, key)
                            self.assertEqual(actual.isoformat() if key.endswith("_at") else actual, value)
                        if missing:
                            self.assertFalse(item.template.exists)
                            self.assertEqual(item.template.file_name, target.name)
                            self.assertIsNone(item.template.sha256)
                        else:
                            self._assert_asset(item.template, target)
                        self.assertTrue(candidate.exists())
                        self.assertEqual(self._repository_snapshot(), before)

    def test_integer_versions_are_deduplicated_and_non_integer_keys_are_ignored(self) -> None:
        old_path = self._docx("history/deduplicated.docx", "规范版本拥有的文件")
        alias_path = self._docx("history/alias.docx", "别名版本拥有的不同文件")
        self._docx("managed/default/v1/a.docx", "目录版本一")
        self._docx("managed/default/v01/a.docx", "目录版本一别名")
        self._docx("managed/default/v2/a.docx", "目录当前版本")
        self._register(1, self._payload(1, old_path))
        self._register(2, self._payload(2, self.seed_path))
        self._register(
            "03",
            self._payload(3, alias_path, render_policy={"preserve_source_columns": False}, publish_reason="别名发布原因"),
            status=ResourceVersionStatus.DRAFT,
        )
        canonical = self._register(3, self._payload(3, old_path, publish_reason="规范版本发布原因"))
        for version in ("legacy-v4", "2.5"):
            self._register(version, self._payload(version, alias_path))
        self.resources.set_default("template", "default", "3")
        before = self._repository_snapshot()

        versions = self.reader.list_template_versions("default")

        self.assertEqual([item.version for item in versions], [3, 2, 1])
        self._assert_asset(versions[0].template, old_path)
        self.assertEqual(versions[0].status, "published")
        self.assertEqual(versions[0].snapshot_hash, canonical.snapshot_hash)
        self.assertEqual(versions[0].render_policy, {"preserve_source_columns": True})
        self.assertEqual(versions[0].publish_reason, "规范版本发布原因")
        self._assert_asset(versions[1].template, self.seed_path)
        self.assertTrue(versions[0].is_default)
        self.assertEqual(self._repository_snapshot(), before)

    def test_without_version_service_keeps_legacy_directory_and_default_view(self) -> None:
        old_path = self._docx("managed/default/v1/legacy.docx", "legacy 历史")
        current_path = self._docx("managed/default/v2/legacy-current.docx", "legacy 当前目录文件")
        self.manifest_item["disabled_versions"] = [1]
        self._write_manifest()
        legacy = TemplateReadService(self.settings)
        self.assertFalse(self.settings.template_state_file.exists())
        before = self._repository_snapshot()

        legacy.bootstrap_manifest_versions()
        versions = legacy.list_template_versions("default")

        self.assertEqual([item.version for item in versions], [2, 1])
        self.assertEqual([item.status for item in versions], ["published", "disabled"])
        self.assertTrue(versions[0].is_current)
        self.assertTrue(versions[0].is_default)
        self.assertFalse(versions[1].is_default)
        self._assert_asset(versions[0].template, current_path)
        self._assert_asset(versions[1].template, old_path)
        self.assertTrue(all(item.snapshot_hash is None for item in versions))
        self.assertEqual(json.loads(self.settings.template_state_file.read_text(encoding="utf-8")), {"default_template_id": "default"})
        self.assertEqual(self._repository_snapshot(), before)
