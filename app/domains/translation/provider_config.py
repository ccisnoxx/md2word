from __future__ import annotations

# File: app/domains/translation/provider_config.py
# Purpose: Manage admin-owned runtime AI provider configuration without exposing secrets.

import json
import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field, ValidationError

from app.clients.mineru_result_url import validate_outbound_https_url
from app.core.config import Settings
from app.domains.resources.models import utc_now


class AiProviderConfigValidationError(ValueError):
    """AI Provider 运行时配置校验失败（SSRF 或端点变更凭据保护），由路由映射为 4xx。"""


def _endpoint_identity(raw_url: str | None) -> tuple[str, str, int] | None:
    """提取规范化的 (scheme, host, port)，用于识别 base_url 端点切换以防旧密钥被重定向窃取。"""

    if not raw_url or not raw_url.strip():
        return None
    parsed = urlparse(raw_url.strip())
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower().rstrip(".")
    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    return (scheme, host, port)


AiProviderBackend = Literal["disabled", "openai_compatible"]
AiProviderConfigSource = Literal["settings", "runtime_config"]


class AiProviderConfigRecord(BaseModel):
    """Persisted runtime AI provider overrides; API keys are never returned by routers."""

    backend: AiProviderBackend | None = None
    base_url: str | None = None
    api_key: str | None = None
    # 显式区分“已通过 UI 主动清空密钥（禁止回退环境变量 OPENAI_API_KEY）”与“未覆盖”。
    api_key_cleared: bool = False
    model: str | None = None
    timeout_seconds: float | None = Field(default=None, gt=0)
    max_output_tokens: int | None = Field(default=None, gt=0)
    updated_at: str | None = None
    updated_by: str | None = None


@dataclass(frozen=True, slots=True)
class EffectiveAiProviderConfig:
    """Effective provider configuration after merging runtime overrides over Settings."""

    backend: AiProviderBackend
    base_url: str | None
    api_key: str | None
    model: str
    timeout_seconds: float
    max_output_tokens: int
    source: AiProviderConfigSource
    updated_at: str | None = None
    updated_by: str | None = None

    @property
    def api_key_configured(self) -> bool:
        return bool(self.api_key)


class AiProviderConfigService:
    """Read and update runtime AI provider settings from a local config file."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.config_path = settings.ai_provider_config_file

    def get_record(self) -> AiProviderConfigRecord | None:
        """Return persisted overrides, or None when the admin has not configured AI in UI."""

        if not self.config_path.exists():
            return None
        try:
            payload = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"AI provider config is not readable JSON: {self.config_path}") from exc
        if not isinstance(payload, dict):
            raise RuntimeError(f"AI provider config must be a JSON object: {self.config_path}")
        try:
            return AiProviderConfigRecord.model_validate(payload)
        except ValidationError as exc:
            raise RuntimeError(f"AI provider config is invalid: {self.config_path}") from exc

    def get_effective_config(self) -> EffectiveAiProviderConfig:
        """Merge runtime overrides with environment Settings for provider calls and health checks."""

        record = self.get_record()
        return self._effective_from_record(record)

    def update_config(
        self,
        *,
        backend: AiProviderBackend,
        base_url: str | None,
        model: str | None,
        timeout_seconds: float | None,
        max_output_tokens: int | None,
        api_key: str | None,
        clear_api_key: bool,
        api_key_supplied: bool,
        updated_by: str,
    ) -> EffectiveAiProviderConfig:
        """Persist sanitized runtime overrides; omitted api_key keeps the previous runtime secret."""

        existing = self.get_record()
        normalized_base_url = self._normalize_optional(base_url)
        if normalized_base_url is not None:
            try:
                normalized_base_url = validate_outbound_https_url(
                    normalized_base_url,
                    label="AI Provider base_url",
                    allowed_private_hosts=self.settings.parsed_translation_provider_allowed_private_hosts,
                    ip_resolver=None,
                    allow_http_for_allowed_private_hosts=True,
                )
            except ValueError as exc:
                raise AiProviderConfigValidationError(str(exc)) from None

        previous_effective = self._effective_from_record(existing)
        normalized_api_key = self._normalize_optional(api_key) if api_key_supplied else None
        if clear_api_key:
            next_api_key = None
            next_api_key_cleared = True
        elif api_key_supplied:
            if normalized_api_key is not None:
                next_api_key = normalized_api_key
                next_api_key_cleared = False
            else:
                # 显式传 api_key="" 或 api_key=None 视为未提供有效新密钥，保留既有状态以便端点变更拦截生效。
                next_api_key = existing.api_key if existing is not None else None
                next_api_key_cleared = existing.api_key_cleared if existing is not None else False
        elif existing is not None:
            next_api_key = existing.api_key
            next_api_key_cleared = existing.api_key_cleared
        else:
            next_api_key = None
            next_api_key_cleared = False

        record = AiProviderConfigRecord(
            backend=backend,
            base_url=normalized_base_url,
            api_key=next_api_key,
            api_key_cleared=next_api_key_cleared,
            model=self._normalize_optional(model),
            timeout_seconds=timeout_seconds,
            max_output_tokens=max_output_tokens,
            updated_at=utc_now().isoformat(),
            updated_by=updated_by,
        )
        candidate_effective = self._effective_from_record(record)
        # 变更目标端点时，除非显式提供了新的非空 api_key 或有效密钥已彻底清空，否则禁止将旧密钥（含环境变量回退）带往新端点。
        endpoint_changed = (
            _endpoint_identity(previous_effective.base_url)
            != _endpoint_identity(candidate_effective.base_url)
        )
        supplied_new_secret = (not clear_api_key) and api_key_supplied and (normalized_api_key is not None)
        if endpoint_changed and not supplied_new_secret and candidate_effective.api_key:
            raise AiProviderConfigValidationError(
                "变更 AI Provider 的 base_url 端点时，必须重新填写 api_key 或显式清除密钥，禁止沿用旧密钥。"
            )
        self._write_record(record)
        return candidate_effective

    def _effective_from_record(self, record: AiProviderConfigRecord | None) -> EffectiveAiProviderConfig:
        source: AiProviderConfigSource = "runtime_config" if record is not None else "settings"
        backend = record.backend if record is not None and record.backend is not None else self.settings.translation_provider_backend
        base_url = (
            self._normalize_optional(record.base_url)
            if record is not None and record.base_url is not None
            else self._normalize_optional(self.settings.openai_base_url)
        )
        if record is not None and record.api_key_cleared:
            api_key = None
        elif record is not None and record.api_key is not None:
            api_key = self._normalize_optional(record.api_key)
        else:
            api_key = self._normalize_optional(self.settings.openai_api_key)
        model = (
            self._normalize_optional(record.model)
            if record is not None and record.model is not None
            else self._normalize_optional(self.settings.openai_model)
        ) or "deepseek-v4-flash"
        timeout_seconds = (
            record.timeout_seconds
            if record is not None and record.timeout_seconds is not None
            else self.settings.translation_provider_timeout_seconds
        )
        max_output_tokens = (
            record.max_output_tokens
            if record is not None and record.max_output_tokens is not None
            else self.settings.translation_provider_max_output_tokens
        )
        return EffectiveAiProviderConfig(
            backend=backend,
            base_url=base_url,
            api_key=api_key,
            model=model,
            timeout_seconds=timeout_seconds,
            max_output_tokens=max_output_tokens,
            source=source,
            updated_at=record.updated_at if record is not None else None,
            updated_by=record.updated_by if record is not None else None,
        )

    def _write_record(self, record: AiProviderConfigRecord) -> None:
        payload = json.dumps(record.model_dump(mode="json"), ensure_ascii=False, indent=2)
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            # 唯一名称的排他创建避开历史残留，也不跟随残留符号链接。
            descriptor, temp_name = tempfile.mkstemp(
                dir=self.config_path.parent, prefix=f"{self.config_path.name}.", suffix=".tmp"
            )
        except OSError as exc:
            raise OSError("无法创建 AI Provider 配置临时文件。") from exc

        temp_path = Path(temp_name)
        try:
            try:
                self._restrict_permissions(descriptor)
                with os.fdopen(descriptor, "w", encoding="utf-8", closefd=False) as stream:
                    stream.write(payload + "\n")
            finally:
                os.close(descriptor)
            # 替换保留已确认的 inode 权限，不在覆盖旧配置后执行可能失败的权限操作。
            temp_path.replace(self.config_path)
        except BaseException:
            temp_path.unlink(missing_ok=True)
            raise

    @staticmethod
    def _restrict_permissions(descriptor: int) -> None:
        try:
            os.fchmod(descriptor, 0o600)
            mode = stat.S_IMODE(os.fstat(descriptor).st_mode)
        except OSError as exc:
            raise OSError("无法设置或确认 AI Provider 配置文件权限为 0600。") from exc
        if mode != 0o600:
            raise OSError("AI Provider 配置文件权限必须为 0600，已停止写入。")

    @staticmethod
    def _normalize_optional(value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        return normalized or None
