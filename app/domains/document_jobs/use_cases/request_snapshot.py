from __future__ import annotations

# app/domains/document_jobs/use_cases/request_snapshot.py: 创建、克隆、重试共用的请求快照、资源快照与模式/模板/术语版本解析。

from typing import Any


from app.core.config import Settings
from app.core.errors import ApplicationError
from app.domains.document_jobs.models import DocumentJobMode, DocumentJobRecord
from app.domains.document_jobs.use_cases.access import DocumentJobAccess
from app.domains.files.models import DocumentFileRecord
from app.domains.jobs.models import ConversionOptions
from app.domains.jobs.resource_snapshots import JobResourceSnapshotError
from app.domains.resources.models import ResolvedResourceVersion
from app.domains.templates.package_validator import TemplatePackageValidationError
from app.domains.templates.read_service import TemplateVersionSelection
from app.domains.translation.modes import (
    TranslationMode,
    document_job_mode_for_translation_mode,
    is_translation_document_job_mode,
    normalize_mineru_language,
    normalize_translation_mode,
    spec_for_document_job_mode,
    translation_mode_for_document_job_mode,
)
from app.services.auth.models import AuthenticatedUser


def resolve_bound_mineru_language(
    mode: DocumentJobMode,
    document_language: str,
    configured_default: str,
    *,
    preserved_source: DocumentJobRecord | None = None,
) -> str:
    spec = spec_for_document_job_mode(mode)
    if preserved_source is not None:
        inherited = preserved_source.bound_mineru_language
        if inherited is not None:
            return normalize_mineru_language(inherited)
        # 旧快照缺少绑定时，按原有执行回退规则冻结当前语言。
        return spec.resolve_mineru_language(configured_default)
    return spec.resolve_mineru_language(configured_default if document_language == "auto" else document_language)


class DocumentJobRequestSnapshots:
    """创建、克隆、重试共用的请求快照、资源快照与模式/模板/术语版本解析。"""

    def __init__(
        self,
        *,
        settings: Settings,
        template_read_service: Any | None,
        term_version_service: Any | None,
        job_resource_snapshot_service: Any | None,
        access: DocumentJobAccess,
    ) -> None:
        self.settings = settings
        self.template_read_service = template_read_service
        self.term_version_service = term_version_service
        self.job_resource_snapshot_service = job_resource_snapshot_service
        self.access = access

    def build_request_snapshot(
        self,
        source_file: DocumentFileRecord,
        *,
        mode: DocumentJobMode,
        document_language: str,
        template_version_id: str,
        term_version_id: str | None,
        debug_full_text_enabled: bool,
        term_rule_set_id: str | None = None,
        term_rule_set_version: str | None = None,
        translation_term_set_id: str | None = None,
        translation_term_version: str | None = None,
        translation_profile_id: str | None = None,
        translation_profile_version: str | None = None,
        resource_snapshot: dict | None = None,
        template_layout_config_sha256: str | None = None,
        preserved_source: DocumentJobRecord | None = None,
    ) -> dict:
        snapshot = {
            "source_file": {
                "id": source_file.id,
                "object_key": source_file.object_key,
                "original_filename": source_file.original_filename,
                "mime_type": source_file.mime_type,
                "size_bytes": source_file.size_bytes,
                "checksum_sha256": source_file.checksum_sha256,
            },
            "mode": mode,
            "translation_mode": translation_mode_for_document_job_mode(mode),
            "document_language": document_language,
            "template_version_id": template_version_id,
            "term_version_id": term_version_id,
            "term_assets": {
                "term_rule_set_id": self.access.normalize_optional_text(term_rule_set_id),
                "term_rule_set_version": self.access.normalize_optional_text(term_rule_set_version),
                "translation_term_set_id": self.access.normalize_optional_text(translation_term_set_id),
                "translation_term_version": self.access.normalize_optional_text(translation_term_version),
            },
            "translation_profile": {
                "translation_profile_id": self.access.normalize_optional_text(translation_profile_id),
                "translation_profile_version": self.access.normalize_optional_text(translation_profile_version),
            },
            "resources": resource_snapshot,
            "debug_full_text_enabled": debug_full_text_enabled,
            "word_preview": self.settings.word_preview_policy().model_dump(mode="json"),
            "page_quality": self.settings.page_quality_policy().model_dump(mode="json"),
            "layout_strategy": self.settings.default_render_layout_strategy,
            "wide_table_landscape_enabled": self.settings.render_wide_table_landscape_enabled,
        }
        mineru_language = resolve_bound_mineru_language(
            mode, document_language, self.settings.mineru_language, preserved_source=preserved_source,
        )
        if resource_snapshot is None:
            snapshot["mineru_language"] = mineru_language
            if template_layout_config_sha256 is not None:
                # 本地模板只有清单路径，Worker 仍需认证提交时通过准入的同一份 YAML。
                snapshot["template_layout_config_sha256"] = template_layout_config_sha256
        else:
            snapshot["resources"] = self._with_mineru_language(resource_snapshot, mineru_language)
        return snapshot

    def resolve_clone_config(
        self,
        source_job: DocumentJobRecord,
        source_file: DocumentFileRecord,
        *,
        user: AuthenticatedUser,
        new_job_id: str,
        config_strategy: str,
        document_language: str,
        template_version_id: str | None,
        term_version_id: str | None,
        term_rule_set_id: str | None,
        term_rule_set_version: str | None,
        translation_term_set_id: str | None,
        translation_term_version: str | None,
        translation_profile_id: str | None,
        translation_profile_version: str | None,
        debug_full_text: bool | None,
        reason: str | None,
    ) -> dict[str, Any]:
        if config_strategy == "keep_source_snapshot":
            template = self.resolve_new_template(source_job.template_version_id, allow_draft=user.role == "admin")
            source_resources = self._authorize_cloned_template(source_job, template)
            source_assets = self.read_snapshot_record(source_job.request_snapshot, "term_assets")
            source_profile = self.read_snapshot_record(source_job.request_snapshot, "translation_profile")
            resolved_debug = self.resolve_debug_full_text_enabled(
                source_job.mode,
                source_job.debug_full_text_enabled if debug_full_text is None else debug_full_text,
            )
            request_snapshot = self.build_request_snapshot(
                source_file,
                mode=source_job.mode,
                document_language=document_language,
                template_version_id=template.template_version_id,
                term_version_id=source_job.term_version_id,
                debug_full_text_enabled=resolved_debug,
                term_rule_set_id=self.read_snapshot_string(source_assets, "term_rule_set_id"),
                term_rule_set_version=self.read_snapshot_string(source_assets, "term_rule_set_version"),
                translation_term_set_id=self.read_snapshot_string(source_assets, "translation_term_set_id"),
                translation_term_version=self.read_snapshot_string(source_assets, "translation_term_version"),
                translation_profile_id=self.read_snapshot_string(source_profile, "translation_profile_id"),
                translation_profile_version=self.read_snapshot_string(source_profile, "translation_profile_version"),
                resource_snapshot=source_resources,
                template_layout_config_sha256=template.layout_config_sha256,
                preserved_source=source_job,
            )
            if "word_preview" in source_job.request_snapshot:
                request_snapshot["word_preview"] = source_job.request_snapshot["word_preview"]
            else:
                request_snapshot.pop("word_preview", None)
            if "page_quality" in source_job.request_snapshot:
                request_snapshot["page_quality"] = source_job.request_snapshot["page_quality"]
            else:
                request_snapshot.pop("page_quality", None)
            if "layout_strategy" in source_job.request_snapshot:
                request_snapshot["layout_strategy"] = source_job.request_snapshot["layout_strategy"]
            else:
                request_snapshot.pop("layout_strategy", None)
            if "wide_table_landscape_enabled" in source_job.request_snapshot:
                request_snapshot["wide_table_landscape_enabled"] = source_job.request_snapshot["wide_table_landscape_enabled"]
            else:
                request_snapshot.pop("wide_table_landscape_enabled", None)
            request_snapshot["clone"] = self.build_clone_snapshot(source_job, config_strategy, reason)
            return {
                "template_version_id": template.template_version_id,
                "term_version_id": source_job.term_version_id,
                "debug_full_text_enabled": resolved_debug,
                "request_snapshot": request_snapshot,
            }

        selected_template_version_id = template_version_id if config_strategy == "select_published_versions" else None
        selected_term_version_id = term_version_id if config_strategy == "select_published_versions" else None
        selected_term_rule_set_id = term_rule_set_id if config_strategy == "select_published_versions" else None
        selected_term_rule_set_version = term_rule_set_version if config_strategy == "select_published_versions" else None
        selected_translation_term_set_id = translation_term_set_id if config_strategy == "select_published_versions" else None
        selected_translation_term_version = translation_term_version if config_strategy == "select_published_versions" else None
        selected_translation_profile_id = translation_profile_id if config_strategy == "select_published_versions" else None
        selected_translation_profile_version = translation_profile_version if config_strategy == "select_published_versions" else None
        template = self.resolve_new_template(selected_template_version_id)
        resolved_template_version_id = template.template_version_id
        resolved_term_version_id = self.resolve_term_version_id(
            source_job.mode,
            self.legacy_translation_term_version_id(
                source_job.mode,
                selected_term_version_id,
                selected_translation_term_version,
            ),
        )
        resolved_debug = self.resolve_debug_full_text_enabled(source_job.mode, bool(debug_full_text))
        request_snapshot = self.build_request_snapshot(
            source_file,
            mode=source_job.mode,
            document_language=document_language,
            template_version_id=resolved_template_version_id,
            term_version_id=resolved_term_version_id,
            debug_full_text_enabled=resolved_debug,
            term_rule_set_id=selected_term_rule_set_id,
            term_rule_set_version=selected_term_rule_set_version,
            translation_term_set_id=selected_translation_term_set_id,
            translation_term_version=selected_translation_term_version,
            translation_profile_id=selected_translation_profile_id,
            translation_profile_version=selected_translation_profile_version,
            template_layout_config_sha256=template.layout_config_sha256,
            resource_snapshot=self.build_resource_snapshot(
                job_id=new_job_id,
                mode=source_job.mode,
                document_language=document_language,
                template_version_id=resolved_template_version_id,
                template_selection_explicit=bool(self.access.normalize_optional_text(selected_template_version_id)),
                new_template_binding=template.resource_binding,
                term_rule_set_id=selected_term_rule_set_id,
                term_rule_set_version=selected_term_rule_set_version,
                translation_term_set_id=selected_translation_term_set_id,
                translation_term_version=selected_translation_term_version,
                translation_profile_id=selected_translation_profile_id,
                translation_profile_version=selected_translation_profile_version,
            ),
        )
        request_snapshot["clone"] = self.build_clone_snapshot(source_job, config_strategy, reason)
        return {
            "template_version_id": resolved_template_version_id,
            "term_version_id": resolved_term_version_id,
            "debug_full_text_enabled": resolved_debug,
            "request_snapshot": request_snapshot,
        }

    def _authorize_cloned_template(
        self, source_job: DocumentJobRecord, template: TemplateVersionSelection,
    ) -> dict[str, Any] | None:
        """克隆创建新任务，复用来源绑定前检查当前准入和原快照身份。"""

        resources = source_job.request_snapshot.get("resources")
        if resources is None:
            if template.resource_binding is None:
                source_hash = source_job.request_snapshot.get("template_layout_config_sha256")
                if source_hash is not None and source_hash != template.layout_config_sha256:
                    raise ApplicationError(
                        "conflict", "源任务绑定的模板版式已变化，请选择可用模板版本重新发起任务。",
                        reason_code="template_layout_config_hash_mismatch",
                    )
                return None
            raise ApplicationError(
                "conflict", "源任务没有可继承的模板快照，请选择可用模板版本重新发起任务。",
                reason_code="legacy_internal_only",
            )
        try:
            if not isinstance(resources, dict):
                raise ValueError("资源快照必须是对象。")
            binding = ResolvedResourceVersion.model_validate(resources.get("template"))
        except ValueError:
            raise ApplicationError("resource_snapshot_error", "任务模板资源快照格式非法。", category="conflict") from None
        if (
            source_job.template_version_id != template.template_version_id
            or template.template_version_id != f"{binding.resource_id}@{binding.version}"
        ):
            raise ApplicationError(
                "resource_snapshot_template_version_mismatch", "任务模板版本与绑定资源不一致。", category="conflict",
            )
        self._authenticate_new_template_binding(binding, expected=template.resource_binding)
        return resources

    def _authenticate_new_template_binding(
        self, binding: ResolvedResourceVersion, *, expected: ResolvedResourceVersion | None,
    ) -> None:
        """持久化前重核所绑定的记录仍与通过 YAML 准入的记录一致。"""

        service = self.job_resource_snapshot_service
        if service is None or expected is None:
            raise ApplicationError(
                "resource_snapshot_unavailable", "当前无法认证任务模板资源快照。", category="service_unavailable",
            )
        try:
            record = service.authenticate_render_binding(binding, "template")
        except JobResourceSnapshotError as exc:
            raise ApplicationError(exc.code, exc.message, category=exc.category) from exc
        if record.snapshot_hash != expected.snapshot_hash or record.status.value != expected.status:
            raise ApplicationError(
                "conflict", "模板版本在任务准入期间发生变化，请重新选择模板。",
                reason_code="resource_snapshot_template_changed",
            )

    def build_clone_snapshot(self, source_job: DocumentJobRecord, config_strategy: str, reason: str | None) -> dict[str, Any]:
        return {
            "source_job_id": source_job.id,
            "config_strategy": config_strategy,
            "reason": self.access.normalize_optional_text(reason),
            "source_status": source_job.status,
            "source_stage": source_job.stage,
            "source_template_version_id": source_job.template_version_id,
            "source_term_version_id": source_job.term_version_id,
        }

    def read_snapshot_record(self, snapshot: dict, key: str) -> dict[str, Any] | None:
        value = snapshot.get(key)
        return value if isinstance(value, dict) else None

    def read_snapshot_string(self, snapshot: dict[str, Any] | None, key: str) -> str | None:
        if snapshot is None:
            return None
        value = snapshot.get(key)
        return value if isinstance(value, str) else None

    def _with_mineru_language(self, resources: dict, language: str | None) -> dict:
        mineru = self.read_snapshot_record(resources, "mineru") or {}
        return {**resources, "mineru": {**mineru, "language": language}}

    def build_retry_request_snapshot(
        self,
        job: DocumentJobRecord,
        *,
        use_latest_term_assets: bool,
        term_rule_set_id: str | None,
        term_rule_set_version: str | None,
        translation_term_set_id: str | None,
        translation_term_version: str | None,
    ) -> dict | None:
        has_selection = any(
            self.access.normalize_optional_text(value)
            for value in (term_rule_set_id, term_rule_set_version, translation_term_set_id, translation_term_version)
        )
        if not use_latest_term_assets and not has_selection:
            return None
        snapshot = dict(job.request_snapshot)
        previous_resources = self.read_snapshot_record(snapshot, "resources")
        previous_template = previous_resources.get("template") if previous_resources is not None else None
        try:
            bound_template = ResolvedResourceVersion.model_validate(previous_template) if previous_template is not None else None
        except ValueError:
            raise ApplicationError("resource_snapshot_error", "任务模板资源快照格式非法。", category="conflict") from None
        resource_snapshot = self.build_resource_snapshot(
            job_id=job.id,
            mode=job.mode,
            document_language=job.document_language,
            template_version_id=job.template_version_id,
            bound_template=bound_template,
            term_rule_set_id=term_rule_set_id,
            term_rule_set_version=None if use_latest_term_assets else term_rule_set_version,
            term_rule_department_id=self.read_snapshot_string(previous_resources, "term_rule_department_id"),
            translation_term_set_id=translation_term_set_id,
            translation_term_version=None if use_latest_term_assets else translation_term_version,
            translation_profile_id=None,
            translation_profile_version=None,
        )
        if bound_template is not None and resource_snapshot is None:
            raise ApplicationError(
                "resource_snapshot_unavailable", "无法在保留模板绑定的情况下重绑术语资产。", category="service_unavailable",
            )
        resource_snapshot = self.preserve_retry_template_and_profile(job.request_snapshot, resource_snapshot)
        language = job.bound_mineru_language
        if resource_snapshot is not None:
            # 重绑术语时可能复用旧解析结果，保留旧请求语言或其缺失状态。
            resource_snapshot = self._with_mineru_language(resource_snapshot, language)
            snapshot.pop("mineru_language", None)
        elif language is not None:
            snapshot["mineru_language"] = language
        snapshot["term_assets"] = {
            "use_latest_term_assets": use_latest_term_assets,
            "term_rule_set_id": self.access.normalize_optional_text(term_rule_set_id),
            "term_rule_set_version": self.access.normalize_optional_text(term_rule_set_version),
            "translation_term_set_id": self.access.normalize_optional_text(translation_term_set_id),
            "translation_term_version": self.access.normalize_optional_text(translation_term_version),
        }
        snapshot["resources"] = resource_snapshot
        snapshot["template_version_id"] = job.template_version_id
        if resource_snapshot is not None and bound_template is None:
            # 无绑定的历史任务首次升级快照时，按当前目录校验解析出的具体版本。
            template = resource_snapshot["template"]
            snapshot["template_version_id"] = self.resolve_template_version_id(
                f"{template['resource_id']}@{template['version']}",
            )
        return snapshot

    def build_resource_snapshot(
        self,
        *,
        job_id: str,
        mode: DocumentJobMode,
        document_language: str,
        template_version_id: str | None,
        term_rule_set_id: str | None,
        term_rule_set_version: str | None,
        translation_term_set_id: str | None,
        translation_term_version: str | None,
        translation_profile_id: str | None,
        translation_profile_version: str | None,
        term_rule_department_id: str | None = None,
        allow_draft_template: bool = False,
        template_selection_explicit: bool = False,
        bound_template: ResolvedResourceVersion | None = None,
        new_template_binding: ResolvedResourceVersion | None = None,
    ) -> dict | None:
        if self.job_resource_snapshot_service is None:
            if new_template_binding is not None:
                raise ApplicationError(
                    "resource_snapshot_unavailable", "当前无法为任务绑定模板资源快照。", category="service_unavailable",
                )
            return None
        selected_binding = new_template_binding or bound_template
        has_explicit_selection = selected_binding is not None or template_selection_explicit or any(
            self.access.normalize_optional_text(value)
            for value in (
                term_rule_set_id,
                term_rule_set_version,
                translation_term_set_id,
                translation_term_version,
                translation_profile_id,
                translation_profile_version,
            )
        )
        template_id, template_version = self.split_template_version_id(template_version_id)
        options = ConversionOptions(
            template_id=template_id,
            template_version=template_version,
            term_rule_set_id=self.access.normalize_optional_text(term_rule_set_id),
            term_rule_set_version=self.access.normalize_optional_text(term_rule_set_version),
            term_rule_department_id=self.access.normalize_optional_text(term_rule_department_id),
            translation_term_set_id=self.access.normalize_optional_text(translation_term_set_id),
            translation_term_version=self.access.normalize_optional_text(translation_term_version),
            translation_profile_id=self.access.normalize_optional_text(translation_profile_id),
            translation_profile_version=self.access.normalize_optional_text(translation_profile_version),
            translation_mode=translation_mode_for_document_job_mode(mode),
            document_language=document_language,
        )
        try:
            snapshot = self.job_resource_snapshot_service.build_snapshot(
                options=options,
                source_kind="source_pdf",
                job_id=job_id,
                allow_draft_template=allow_draft_template,
                bound_template=selected_binding,
            )
        except JobResourceSnapshotError as exc:
            if not has_explicit_selection:
                return None
            # 保留 jobs 域的具体错误码；HTTP 状态由其语义类别经中央映射决定。
            raise ApplicationError(exc.code, exc.message, category=exc.category) from exc
        if snapshot is None:
            if new_template_binding is not None:
                raise ApplicationError(
                    "resource_snapshot_unavailable", "当前无法为任务绑定模板资源快照。", category="service_unavailable",
                )
            return None
        if new_template_binding is not None:
            self._authenticate_new_template_binding(new_template_binding, expected=new_template_binding)
        return snapshot.model_dump(mode="json")

    def ensure_resource_selection_allowed(
        self,
        *,
        user: AuthenticatedUser,
        use_latest_term_assets: bool = False,
        template_version_id: str | None = None,
        term_version_id: str | None = None,
        term_rule_set_id: str | None = None,
        term_rule_set_version: str | None = None,
        translation_term_set_id: str | None = None,
        translation_term_version: str | None = None,
        translation_profile_id: str | None = None,
        translation_profile_version: str | None = None,
    ) -> None:
        if user.role == "admin":
            return
        selected: list[str] = []
        for name, value in {
            "use_latest_term_assets": use_latest_term_assets,
            "template_version_id": template_version_id,
            "term_version_id": term_version_id,
            "term_rule_set_id": term_rule_set_id,
            "term_rule_set_version": term_rule_set_version,
            "translation_term_set_id": translation_term_set_id,
            "translation_term_version": translation_term_version,
            "translation_profile_id": translation_profile_id,
            "translation_profile_version": translation_profile_version,
        }.items():
            if isinstance(value, bool):
                if value:
                    selected.append(name)
                continue
            if self.access.normalize_optional_text(value):
                selected.append(name)
        if selected:
            raise ApplicationError(
                "forbidden",
                f"operator 不能选择任务资源版本: {', '.join(selected)}。",
            )

    def split_template_version_id(self, template_version_id: str | None) -> tuple[str | None, str | None]:
        normalized = self.access.normalize_optional_text(template_version_id)
        if normalized is None:
            return None, None
        template_id, separator, version = normalized.partition("@")
        if not separator:
            return normalized, None
        return template_id or None, version or None

    def preserve_retry_template_and_profile(self, request_snapshot: dict, resource_snapshot: dict | None) -> dict | None:
        if resource_snapshot is None:
            return None
        previous_resources = request_snapshot.get("resources")
        if not isinstance(previous_resources, dict):
            return resource_snapshot
        preserved = dict(resource_snapshot)
        if isinstance(previous_resources.get("template"), dict):
            preserved["template"] = previous_resources["template"]
        if isinstance(previous_resources.get("translation_profile"), dict):
            preserved["translation_profile"] = previous_resources["translation_profile"]
            for key in (
                "translation_prompt_id",
                "translation_prompt_content_hash",
            ):
                if key in previous_resources:
                    preserved[key] = previous_resources[key]
                else:
                    preserved.pop(key, None)
        return preserved

    def resolve_document_job_mode(
        self,
        *,
        mode: DocumentJobMode | None,
        translation_mode: TranslationMode | None,
    ) -> DocumentJobMode:
        if translation_mode is not None:
            try:
                translation_mode = normalize_translation_mode(translation_mode)
            except ValueError as exc:
                raise ApplicationError("invalid_request", str(exc)) from exc
        if mode is None and translation_mode is None:
            return "direct_pdf_to_word"
        if mode is None:
            try:
                return document_job_mode_for_translation_mode(translation_mode)
            except ValueError as exc:
                raise ApplicationError("invalid_request", str(exc)) from exc
        try:
            resolved_translation_mode = translation_mode_for_document_job_mode(mode)
        except ValueError as exc:
            raise ApplicationError("invalid_request", str(exc)) from exc
        if translation_mode is not None and translation_mode != resolved_translation_mode:
            raise ApplicationError(
                "invalid_request",
                f"translation_mode 与 mode 不一致: translation_mode={translation_mode} mode={mode}。",
            )
        return mode

    def ensure_direct_translation_selection_absent(
        self,
        mode: DocumentJobMode,
        *,
        term_version_id: str | None = None,
        translation_term_set_id: str | None = None,
        translation_term_version: str | None = None,
        translation_profile_id: str | None = None,
        translation_profile_version: str | None = None,
        debug_full_text: bool = False,
    ) -> None:
        """只校验新写入意图；历史 direct 快照的惰性字段不参与资源选择。"""

        if is_translation_document_job_mode(mode):
            return
        has_translation_selection = any(
            self.access.normalize_optional_text(value)
            for value in (
                term_version_id,
                translation_term_set_id,
                translation_term_version,
                translation_profile_id,
                translation_profile_version,
            )
        )
        if has_translation_selection or debug_full_text:
            raise ApplicationError(
                "invalid_request",
                "原文转换（direct）不能绑定翻译资源或开启翻译全文调试。",
            )

    def ensure_document_language_allowed(self, mode: DocumentJobMode, document_language: str) -> None:
        spec = spec_for_document_job_mode(mode)
        if not spec.is_translation:
            return
        allowed = {"auto", spec.default_document_language}
        if document_language not in allowed:
            raise ApplicationError(
                "invalid_request",
                (
                    f"{spec.translation_mode} 只支持 "
                    f"document_language=auto 或 {spec.default_document_language}。"
                ),
            )

    def legacy_translation_term_version_id(
        self,
        mode: DocumentJobMode,
        term_version_id: str | None,
        translation_term_version: str | None,
    ) -> str | None:
        if not is_translation_document_job_mode(mode):
            return term_version_id
        normalized_translation_term_version = self.access.normalize_optional_text(translation_term_version)
        if normalized_translation_term_version is None:
            return term_version_id
        if "@" in normalized_translation_term_version:
            return normalized_translation_term_version
        spec = spec_for_document_job_mode(mode)
        return f"{spec.language_pair}@{normalized_translation_term_version}"

    def resolve_new_template(
        self, template_version_id: str | None, *, allow_draft: bool = False,
    ) -> TemplateVersionSelection:
        if self.template_read_service is None:
            raise ApplicationError("service_unavailable", "当前无法解析任务模板版本。")
        return self._resolve_template_version(template_version_id, allow_draft=allow_draft, for_new_binding=True)

    def resolve_template_version_id(self, template_version_id: str | None) -> str:
        if self.template_read_service is None:
            return template_version_id or self.settings.default_template_id
        return self._resolve_template_version(template_version_id).template_version_id

    def _resolve_template_version(
        self, template_version_id: str | None, *, allow_draft: bool = False, for_new_binding: bool = False,
    ) -> TemplateVersionSelection:
        try:
            return self.template_read_service.resolve_template_version(
                template_version_id,
                allow_draft=allow_draft,
                for_new_binding=for_new_binding,
            )
        except FileNotFoundError as exc:
            raise ApplicationError("not_found", str(exc)) from exc
        except TemplatePackageValidationError as exc:
            raise ApplicationError("invalid_request", str(exc), reason_code=exc.code) from exc
        except ValueError as exc:
            raise ApplicationError("invalid_request", str(exc)) from exc

    def resolve_term_version_id(self, mode: DocumentJobMode, term_version_id: str | None) -> str | None:
        """direct 在调用术语服务前返回，历史字段不能触发翻译资源加载。"""

        language_pair = spec_for_document_job_mode(mode).language_pair
        if language_pair is None:
            return None
        if self.term_version_service is None:
            return term_version_id
        try:
            snapshot = self.term_version_service.resolve_for_job(term_version_id, language_pair=language_pair)
        except FileNotFoundError as exc:
            raise ApplicationError("not_found", str(exc)) from exc
        except ValueError as exc:
            raise ApplicationError("invalid_request", str(exc)) from exc
        return snapshot.term_version_id if snapshot is not None else None

    def resolve_debug_full_text_enabled(self, mode: DocumentJobMode, debug_full_text: bool) -> bool:
        if not debug_full_text:
            return False
        if not is_translation_document_job_mode(mode):
            raise ApplicationError("invalid_request", "debug_full_text 仅支持翻译任务。")
        if not self.settings.translation_debug_archive_enabled:
            raise ApplicationError(
                "invalid_request",
                "TRANSLATION_DEBUG_ARCHIVE_ENABLED 未开启，不能保存翻译全文调试归档。",
            )
        return True

    def ensure_debug_full_text_allowed(self, user: AuthenticatedUser, debug_full_text: bool) -> None:
        if debug_full_text and user.role != "admin":
            raise ApplicationError("role_forbidden", "只有 admin 可以开启翻译全文调试归档。")
