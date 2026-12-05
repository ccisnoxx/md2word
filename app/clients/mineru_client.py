from __future__ import annotations

# app/clients/mineru_client.py: 封装 MinerU 外部集成协议，包括上传和结果 zip 下载。

import logging
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from pathlib import Path
import time
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from app.clients.mineru_result_url import (
    HostIpResolver,
    MinerUDnsResolutionError,
    resolve_host_ips,
    validate_mineru_result_url,
    validate_mineru_upload_url,
)


class MinerUError(RuntimeError):
    pass


class MinerUDownloadCanceledError(MinerUError):
    """任务在流式下载 MinerU 结果包期间被取消，已协作中止并清理临时文件。"""


DEFAULT_MAX_RESULT_BYTES = 256 * 1024 * 1024
DEFAULT_DOWNLOAD_TOTAL_TIMEOUT_SECONDS = 600.0
_MAX_ERROR_BODY_SNIPPET_CHARS = 512


def _parse_content_length(raw_value: str | None) -> int | None:
    if raw_value is None:
        return None
    text = raw_value.strip()
    if not text or not text.isdigit():
        return None
    return int(text)


def _uses_proxy_for_url(url: str | None, proxies: Any) -> bool:
    """判断当前请求是否经正向代理发出；代理模式下跳过本地 DNS 私网解析检查。"""

    if not url or not isinstance(proxies, dict) or not proxies:
        return False
    return bool(requests.utils.select_proxy(url, proxies))


class _MinerUResultSession(requests.Session):
    """在真实发送边界约束首跳和 Requests 自动生成的每次跳转，同时保持标准代理/CA 行为。"""

    def __init__(
        self,
        allowed_hosts: tuple[str, ...],
        *,
        host_ip_resolver: HostIpResolver = resolve_host_ips,
    ) -> None:
        super().__init__()
        self.allowed_hosts = allowed_hosts
        self.host_ip_resolver = host_ip_resolver

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        resolver = None if _uses_proxy_for_url(request.url, kwargs.get("proxies")) else self.host_ip_resolver
        validate_mineru_result_url(request.url or "", self.allowed_hosts, ip_resolver=resolver)
        return super().send(request, **kwargs)


class _MinerUUploadSession(requests.Session):
    """隔离预签名上传请求：不继承 API 凭据、默认不读取环境代理，并在发送前强校验目标地址。"""

    def __init__(
        self,
        allowed_hosts: tuple[str, ...],
        *,
        trust_env: bool = False,
        host_ip_resolver: HostIpResolver = resolve_host_ips,
    ) -> None:
        super().__init__()
        self.trust_env = trust_env
        self.allowed_hosts = allowed_hosts
        self.host_ip_resolver = host_ip_resolver

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        resolver = None if _uses_proxy_for_url(request.url, kwargs.get("proxies")) else self.host_ip_resolver
        validate_mineru_upload_url(request.url or "", self.allowed_hosts, ip_resolver=resolver)
        return super().send(request, **kwargs)


class MinerUClient:
    API_BASE = "https://mineru.net/api/v4"
    PATH_BATCH_UPLOAD = "/file-urls/batch"
    PATH_BATCH_RESULT = "/extract-results/batch/{batch_id}"

    def __init__(
        self,
        *,
        api_token: str,
        result_host_allowlist: Sequence[str],
        upload_host_allowlist: Sequence[str] | None = None,
        upload_trust_env: bool = False,
        host_ip_resolver: HostIpResolver | None = None,
        model_version: str = "vlm",
        user_token: str = "",
        max_result_bytes: int = DEFAULT_MAX_RESULT_BYTES,
        download_total_timeout_seconds: float = DEFAULT_DOWNLOAD_TOTAL_TIMEOUT_SECONDS,
    ) -> None:
        if not api_token:
            raise ValueError("api_token 不能为空")
        if type(max_result_bytes) is not int or max_result_bytes <= 0:
            raise ValueError("max_result_bytes 必须为正整数")
        if download_total_timeout_seconds <= 0:
            raise ValueError("download_total_timeout_seconds 必须大于 0")
        self.api_token = api_token
        self.result_host_allowlist = tuple(result_host_allowlist)
        # 未显式传上传白名单时退回结果白名单，兼容旧单测构造；正式工厂始终独立注入。
        self.upload_host_allowlist = (
            tuple(result_host_allowlist) if upload_host_allowlist is None else tuple(upload_host_allowlist)
        )
        self.upload_trust_env = bool(upload_trust_env)
        self.host_ip_resolver = host_ip_resolver
        self.model_version = model_version
        self.max_result_bytes = max_result_bytes
        self.download_total_timeout_seconds = float(download_total_timeout_seconds)
        self.logger = logging.getLogger("system")
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_token}",
            }
        )
        if user_token:
            self.session.headers["token"] = user_token
        retry = Retry(
            total=3,
            backoff_factor=1,
            status_forcelist=(500, 502, 503, 504),
            # 仅对幂等查询 GET 自动重试，防止 POST /file-urls/batch 在 5xx 时重复创建远端批次。
            allowed_methods=frozenset({"GET"}),
        )
        adapter = HTTPAdapter(max_retries=retry)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)

    def upload_files_batch(
        self,
        file_paths: list[Path],
        *,
        task_uuids: list[str] | None = None,
        enable_formula: bool = True,
        enable_table: bool = True,
        language: str = "en",
        callback: str | None = None,
        seed: str | None = None,
    ) -> tuple[str, list[str]]:
        if not file_paths:
            raise ValueError("文件列表不能为空")
        if len(file_paths) > 200:
            raise ValueError("单次申请链接不能超过 200 个")

        request_files: list[dict[str, Any]] = []
        for index, file_path in enumerate(file_paths):
            if not file_path.exists() or not file_path.is_file():
                raise FileNotFoundError(f"文件不存在: {file_path}")
            entry: dict[str, Any] = {"name": file_path.name, "is_ocr": True}
            if task_uuids and index < len(task_uuids):
                entry["data_id"] = task_uuids[index]
            request_files.append(entry)

        payload: dict[str, Any] = {
            "files": request_files,
            "model_version": self.model_version,
            "enable_formula": enable_formula,
            "enable_table": enable_table,
            "language": language,
        }
        if callback:
            payload["callback"] = callback
        if seed:
            payload["seed"] = seed

        response = self.session.post(self._url(self.PATH_BATCH_UPLOAD), json=payload, timeout=30)
        result = self._check_response(response, "申请上传URL")
        data = result.get("data") or {}
        batch_id = data.get("batch_id")
        file_urls = data.get("file_urls") or []
        if not batch_id:
            raise MinerUError("申请上传URL失败: 响应缺少 batch_id")
        if len(file_urls) != len(file_paths):
            raise MinerUError(f"URL数量({len(file_urls)})与文件数量({len(file_paths)})不匹配")

        try:
            for upload_url in file_urls:
                validate_mineru_upload_url(upload_url, self.upload_host_allowlist)
        except ValueError:
            raise MinerUError("上传 MinerU 源文件失败：上传地址不符合安全策略") from None

        with _MinerUUploadSession(
            self.upload_host_allowlist,
            trust_env=self.upload_trust_env,
            host_ip_resolver=self.host_ip_resolver or resolve_host_ips,
        ) as upload_session:
            for file_path, upload_url in zip(file_paths, file_urls):
                try:
                    with file_path.open("rb") as handle, upload_session.put(
                        upload_url,
                        data=handle,
                        timeout=300,
                        allow_redirects=False,
                    ) as put_response:
                        status_code = put_response.status_code
                except requests.RequestException as exc:
                    if exc.response is not None:
                        exc.response.close()
                    raise MinerUError("上传 MinerU 源文件失败：网络请求失败") from None
                except MinerUDnsResolutionError:
                    raise MinerUError("上传 MinerU 源文件失败：目标域名解析失败") from None
                except ValueError:
                    raise MinerUError("上传 MinerU 源文件失败：上传地址不符合安全策略") from None
                if status_code != 200:
                    raise MinerUError(f"上传失败: {file_path.name}, HTTP {status_code}")

        self.logger.info("MinerU upload_files_batch submitted batch_id=%s files=%s", batch_id, len(file_urls))
        return str(batch_id), [str(url) for url in file_urls]

    def download_result_zip(
        self,
        result_url: str,
        output_path: Path,
        *,
        should_cancel: Callable[[], bool] | None = None,
    ) -> Path:
        """下载 MinerU 结果 zip 到本地路径；支持分块间协作取消并即时清理临时文件。

        这里把远端 HTTP 获取职责放在 provider 层；stage 只负责决定何时下载、下载到哪里以及何时登记 artifact。
        """

        if should_cancel is not None and should_cancel():
            output_path.unlink(missing_ok=True)
            raise MinerUDownloadCanceledError("文档任务已取消，未启动 MinerU 结果包下载。")

        try:
            validate_mineru_result_url(result_url, self.result_host_allowlist)
            with _MinerUResultSession(
                self.result_host_allowlist,
                host_ip_resolver=self.host_ip_resolver or resolve_host_ips,
            ) as session, ExitStack() as responses:
                def retain_response(response: requests.Response, **kwargs: Any) -> requests.Response:
                    # 跳转解析/读取失败时 get 尚未返回，仍须释放已取得的响应。
                    return responses.enter_context(response)

                session.hooks["response"].append(retain_response)
                deadline = time.monotonic() + self.download_total_timeout_seconds
                connect_timeout = min(10.0, self.download_total_timeout_seconds)
                read_timeout = min(30.0, self.download_total_timeout_seconds)
                response = session.get(result_url, stream=True, timeout=(connect_timeout, read_timeout))
                if response.status_code != 200:
                    raise MinerUError(f"下载结果 zip 失败: HTTP {response.status_code}")
                declared_length = _parse_content_length(response.headers.get("Content-Length"))
                if declared_length is not None and declared_length > self.max_result_bytes:
                    raise MinerUError(f"下载 MinerU 结果失败：结果包大小超过上限 {self.max_result_bytes} bytes")
                output_path.parent.mkdir(parents=True, exist_ok=True)
                downloaded_bytes = 0
                exceeded = False
                canceled = False
                timed_out = False
                chunk_size = min(1024 * 1024, self.max_result_bytes + 1)
                with output_path.open("wb") as handle:
                    for chunk in response.iter_content(chunk_size=chunk_size):
                        if should_cancel is not None and should_cancel():
                            canceled = True
                            break
                        if time.monotonic() > deadline:
                            timed_out = True
                            break
                        if not chunk:
                            continue
                        if downloaded_bytes + len(chunk) > self.max_result_bytes:
                            exceeded = True
                            break
                        handle.write(chunk)
                        downloaded_bytes += len(chunk)
                if canceled:
                    output_path.unlink(missing_ok=True)
                    raise MinerUDownloadCanceledError("文档任务已取消，已中止 MinerU 结果包流式下载并清理临时文件。")
                if timed_out:
                    output_path.unlink(missing_ok=True)
                    raise MinerUError("下载 MinerU 结果失败：总下载时长超过上限")
                if exceeded:
                    output_path.unlink(missing_ok=True)
                    raise MinerUError(f"下载 MinerU 结果失败：结果包大小超过上限 {self.max_result_bytes} bytes")
        except MinerUDownloadCanceledError:
            output_path.unlink(missing_ok=True)
            raise
        except requests.RequestException as exc:
            if exc.response is not None:
                exc.response.close()
            raise MinerUError("下载 MinerU 结果失败：网络请求或响应读取失败") from None
        except MinerUDnsResolutionError:
            raise MinerUError("下载 MinerU 结果失败：目标域名解析失败") from None
        except ValueError:
            raise MinerUError("下载 MinerU 结果失败：结果地址不符合安全策略") from None
        self.logger.info("MinerU 结果 zip 下载完成 path=%s", output_path)
        return output_path

    def query_batch_extract_results(self, batch_id: str) -> dict[str, Any]:
        """主动查询批量解析结果，用于 callback 丢失后的恢复链路。"""

        if not batch_id:
            raise ValueError("batch_id 不能为空")
        response = self.session.get(self._url(self.PATH_BATCH_RESULT.format(batch_id=batch_id)), timeout=30)
        result = self._check_response(response, "查询批量解析结果")
        data = result.get("data") or {}
        if not isinstance(data, dict):
            raise MinerUError("查询批量解析结果失败: 响应 data 不是对象")
        extract_result = data.get("extract_result") or []
        if not isinstance(extract_result, list):
            raise MinerUError("查询批量解析结果失败: extract_result 不是数组")
        return data

    def _url(self, path: str) -> str:
        return f"{self.API_BASE}{path}"

    @staticmethod
    def _check_response(response: requests.Response, action: str) -> dict[str, Any]:
        if response.status_code != 200:
            raw_text = response.text or ""
            snippet = (
                raw_text[:_MAX_ERROR_BODY_SNIPPET_CHARS] + "..."
                if len(raw_text) > _MAX_ERROR_BODY_SNIPPET_CHARS
                else raw_text
            )
            raise MinerUError(f"{action}失败: HTTP {response.status_code}, body={snippet}")
        try:
            result = response.json()
        except ValueError as exc:
            raise MinerUError(f"{action}失败: 响应不是合法 JSON") from exc
        if result.get("code") != 0:
            raise MinerUError(
                f"{action}失败: code={result.get('code')}, msg={result.get('msg')}, trace_id={result.get('trace_id')}"
            )
        return result
