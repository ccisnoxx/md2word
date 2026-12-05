from __future__ import annotations

# app/api/mineru_callback_guards.py: 负责 MinerU callback 的边界安全校验与 payload 归一化。

import hashlib
import json
import secrets

from fastapi import HTTPException, Request

from app.clients.mineru_result_url import validate_mineru_result_url
from app.core.runtime import AppRuntime


def verify_mineru_callback_identity(request: Request, runtime: AppRuntime) -> None:
    # MinerU 官方 callback 合同只约定 checksum/content，不支持额外 callback token。
    return None


def verify_mineru_callback_request(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="回调 payload 必须是 JSON 对象")
    normalized = normalize_mineru_callback_payload(payload)
    if not normalized.get("batch_id") and not normalized.get("data_id"):
        raise HTTPException(status_code=400, detail="回调 payload 缺少 batch_id/data_id")
    return normalized


def verify_mineru_callback_result_url(payload: dict, runtime: AppRuntime) -> None:
    full_zip_url = payload.get("full_zip_url")
    if full_zip_url is None:
        return
    try:
        validate_mineru_result_url(str(full_zip_url), runtime.settings.allowed_mineru_result_hosts)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def normalize_mineru_callback_payload(payload: dict) -> dict:
    """归一化回调载荷；存在签名 content 时，业务字段仅来自 content 且拒绝外层冲突。"""

    content_raw = payload.get("content")
    has_signed_content = content_raw is not None
    content_dict = _parse_mineru_callback_content(content_raw)
    if not has_signed_content and isinstance(payload.get("data"), dict):
        content_dict = payload.get("data")

    normalized = dict(payload)
    if not isinstance(content_dict, dict):
        return normalized

    extract_results = content_dict.get("extract_result")
    matched_item: dict | None = None
    if isinstance(extract_results, list) and extract_results:
        first = extract_results[0]
        if isinstance(first, dict):
            matched_item = first

    signed_batch_id = content_dict.get("batch_id")
    signed_data_id = content_dict.get("data_id")
    signed_state = content_dict.get("state")
    signed_full_zip_url = content_dict.get("full_zip_url")

    if matched_item is not None:
        signed_data_id = signed_data_id or matched_item.get("data_id")
        signed_state = signed_state or matched_item.get("state")
        signed_full_zip_url = (
            signed_full_zip_url
            or matched_item.get("full_zip_url")
            or matched_item.get("full_zip_oss_url")
            or matched_item.get("result_zip_url")
        )

    if has_signed_content:
        if "data" in payload and payload["data"] is not None and payload["data"] != content_dict:
            raise HTTPException(status_code=400, detail="回调外层字段 data 与签名 content 不一致")
        # 签名只覆盖 content；外层携带的业务字段不得覆盖或补造签名内容。
        for field, signed_value, case_insensitive in (
            ("batch_id", signed_batch_id, False),
            ("data_id", signed_data_id, False),
            ("state", signed_state, True),
            ("full_zip_url", signed_full_zip_url, False),
        ):
            _assert_outer_field_matches_signed(
                payload,
                field=field,
                signed_value=signed_value,
                case_insensitive=case_insensitive,
            )
        if (
            "uid" in payload
            and payload["uid"] is not None
            and content_dict.get("uid") is not None
            and str(payload["uid"]).strip() != str(content_dict["uid"]).strip()
        ):
            raise HTTPException(status_code=400, detail="回调外层字段 uid 与签名 content 不一致")

        batch_id = signed_batch_id
        data_id = signed_data_id
        state = signed_state
        full_zip_url = signed_full_zip_url
        for field in ("batch_id", "data_id", "state", "full_zip_url"):
            normalized.pop(field, None)
    else:
        batch_id = payload.get("batch_id") or signed_batch_id
        data_id = payload.get("data_id") or signed_data_id
        state = payload.get("state") or signed_state
        full_zip_url = payload.get("full_zip_url") or signed_full_zip_url

    normalized["data"] = content_dict
    if batch_id is not None:
        normalized["batch_id"] = batch_id
    if data_id is not None:
        normalized["data_id"] = data_id
    if state is not None:
        normalized["state"] = state
    if full_zip_url is not None:
        normalized["full_zip_url"] = full_zip_url
    return normalized


def _assert_outer_field_matches_signed(
    payload: dict,
    *,
    field: str,
    signed_value: object,
    case_insensitive: bool,
) -> None:
    if field not in payload or payload[field] is None:
        return
    if signed_value is None:
        raise HTTPException(status_code=400, detail=f"回调外层字段 {field} 未出现在签名 content 中")
    outer_text = str(payload[field]).strip()
    signed_text = str(signed_value).strip()
    if case_insensitive:
        outer_text = outer_text.lower()
        signed_text = signed_text.lower()
    if outer_text != signed_text:
        raise HTTPException(status_code=400, detail=f"回调外层字段 {field} 与签名 content 不一致")


def verify_mineru_callback_checksum_for_job(payload: dict, job, runtime: AppRuntime) -> None:
    """先确认运行时绑定可读，再用 payload UID 或配置 UID 校验 checksum。"""

    configured_uid = runtime.mineru_config_service.get_effective_config().uid
    checksum = payload.get("checksum")
    content = payload.get("content")
    if not isinstance(content, str) or not content.strip():
        raise HTTPException(status_code=400, detail="回调 payload content 缺失，无法校验 checksum")
    if checksum is None:
        raise HTTPException(status_code=400, detail="回调 payload checksum 缺失")
    payload_uid = payload.get("uid")
    if payload_uid is None and isinstance(payload.get("data"), dict):
        payload_uid = payload["data"].get("uid")
    if payload_uid is not None:
        if not isinstance(payload_uid, str) or not payload_uid.strip():
            raise HTTPException(status_code=403, detail="MinerU callback UID 无效")
        normalized_payload_uid = payload_uid.strip()
        try:
            payload_uid_bytes = normalized_payload_uid.encode("utf-8")
        except UnicodeEncodeError:
            raise HTTPException(status_code=400, detail="回调 payload UID 包含非法字符") from None
        if configured_uid and configured_uid.strip():
            if not secrets.compare_digest(
                payload_uid_bytes,
                configured_uid.strip().encode("utf-8"),
            ):
                raise HTTPException(status_code=403, detail="MinerU callback UID 与配置不匹配")
        uid = normalized_payload_uid
    else:
        uid = configured_uid.strip() if isinstance(configured_uid, str) else configured_uid
    if not isinstance(uid, str) or not uid.strip():
        raise HTTPException(status_code=503, detail="MINERU_UID 未配置，无法校验 MinerU callback checksum")
    seed = job.read_mineru_callback_seed() if hasattr(job, "read_mineru_callback_seed") else getattr(job, "mineru_callback_seed", None)
    _verify_mineru_callback_checksum(checksum, str(uid or ""), content, seed)


def _verify_mineru_callback_checksum(checksum: str, uid: str, content: str, seed: str | None) -> None:
    if not isinstance(checksum, str) or not checksum.strip():
        raise HTTPException(status_code=400, detail="回调 payload checksum 无效")
    if not isinstance(seed, str) or not seed.strip():
        raise HTTPException(status_code=409, detail="当前任务缺少 callback seed，无法校验 MinerU callback checksum")
    # 合法 SHA-256 十六进制摘要必为纯 ASCII；前置拦截非 ASCII 及 JSON 孤立代理码位（如 \ud800），杜绝 500。
    normalized_checksum = checksum.strip().lower()
    if not normalized_checksum.isascii():
        raise HTTPException(status_code=403, detail="MinerU callback checksum 校验失败")
    try:
        signing_bytes = f"{uid}{seed}{content}".encode("utf-8")
    except UnicodeEncodeError as exc:
        raise HTTPException(status_code=400, detail="回调 payload 包含非法字符，无法校验 checksum") from exc
    expected = hashlib.sha256(signing_bytes).hexdigest()
    if not secrets.compare_digest(normalized_checksum.encode("ascii"), expected.lower().encode("ascii")):
        raise HTTPException(status_code=403, detail="MinerU callback checksum 校验失败")


def _parse_mineru_callback_content(content: object) -> dict | None:
    if isinstance(content, dict):
        return content
    if not isinstance(content, str) or not content.strip():
        return None
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"回调 payload content 不是合法 JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=400, detail="回调 payload content 必须是 JSON 对象")
    return parsed
