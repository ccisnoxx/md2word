from __future__ import annotations

# 回调预检、结果下载与源文件上传共用的 MinerU 出站地址安全策略。

import ipaddress
import re
import socket
from collections.abc import Callable, Sequence
from urllib.parse import urlparse

HostIpResolver = Callable[[str, int], Sequence[str]]

DEFAULT_MINERU_UPLOAD_PORTS: frozenset[int] = frozenset({443})
_VALID_HOSTNAME_PATTERN = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)


class MinerUDnsResolutionError(RuntimeError):
    """MinerU 目标主机 DNS 解析失败，归类为网络/解析故障而非安全策略违规。"""


def resolve_host_ips(host: str, port: int) -> tuple[str, ...]:
    """解析目标主机的全部 TCP IP 地址，解析失败时抛出脱敏 MinerUDnsResolutionError。"""

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        raise MinerUDnsResolutionError("MinerU 目标地址域名解析失败") from None
    resolved: list[str] = []
    for _family, _socktype, _proto, _canonname, sockaddr in infos:
        ip_text = str(sockaddr[0]).split("%", 1)[0]
        if ip_text and ip_text not in resolved:
            resolved.append(ip_text)
    if not resolved:
        raise MinerUDnsResolutionError("MinerU 目标地址未解析到有效 IP")
    return tuple(resolved)


def _is_ip_literal(host: str) -> bool:
    candidate = host.strip("[]")
    try:
        ipaddress.ip_address(candidate)
        return True
    except ValueError:
        return False


def _is_disallowed_ip(ip_text: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_text.split("%", 1)[0])
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        if _is_disallowed_ip(str(ip.ipv4_mapped)):
            return True
    return (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _normalize_allowed_hosts(allowed_hosts: Sequence[str]) -> tuple[str, ...]:
    normalized: list[str] = []
    for item in allowed_hosts:
        host = str(item).strip().lower()
        if (
            not host
            or len(host) > 253
            or _is_ip_literal(host)
            or not _VALID_HOSTNAME_PATTERN.fullmatch(host)
        ):
            continue
        if host not in normalized:
            normalized.append(host)
    return tuple(normalized)


def _validate_mineru_https_url(
    raw_url: str,
    allowed_hosts: Sequence[str],
    *,
    label: str,
    allowed_ports: frozenset[int] | None = None,
    ip_resolver: HostIpResolver | None = None,
) -> None:
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise ValueError(f"MinerU {label}地址格式无效")
    try:
        parsed = urlparse(raw_url)
        host = (parsed.hostname or "").lower()
        # urlparse 延迟验证端口，必须在发送前触发检查。
        explicit_port = parsed.port
    except ValueError:
        raise ValueError(f"MinerU {label}地址格式无效") from None
    if parsed.scheme.lower() != "https":
        raise ValueError(f"MinerU {label}地址必须使用 https")
    if not host:
        raise ValueError(f"MinerU {label}地址缺少 host")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"MinerU {label}地址不能包含用户名或密码")
    if _is_ip_literal(host):
        raise ValueError(f"MinerU {label}地址不允许直接使用 IP")
    if "\\" in (parsed.netloc or "") or len(host) > 253 or not _VALID_HOSTNAME_PATTERN.fullmatch(host):
        raise ValueError(f"MinerU {label}地址 host 格式无效")

    effective_port = explicit_port if explicit_port is not None else 443
    if allowed_ports is not None and effective_port not in allowed_ports:
        raise ValueError(f"MinerU {label}地址端口不在允许范围内")

    normalized_allowed_hosts = _normalize_allowed_hosts(allowed_hosts)
    if not normalized_allowed_hosts:
        raise ValueError(f"未配置允许的 MinerU {label}地址 host")
    if not any(host == allowed or host.endswith(f".{allowed}") for allowed in normalized_allowed_hosts):
        raise ValueError(f"MinerU {label}地址 host 不在允许名单中")

    if ip_resolver is not None:
        resolved_ips = ip_resolver(host, effective_port)
        if not resolved_ips or any(_is_disallowed_ip(ip_text) for ip_text in resolved_ips):
            raise ValueError(f"MinerU {label}地址解析到禁止访问的网络地址")


def validate_mineru_result_url(
    full_zip_url: str,
    allowed_hosts: Sequence[str],
    *,
    ip_resolver: HostIpResolver | None = None,
) -> None:
    """校验 MinerU 结果下载 URL；保持合法端口（如 8443）兼容并拒绝 IP 字面量与私网解析。"""

    _validate_mineru_https_url(
        full_zip_url,
        allowed_hosts,
        label="结果",
        allowed_ports=None,
        ip_resolver=ip_resolver,
    )


def _is_obfuscated_ipv4_literal(host: str) -> bool:
    """识别十进制/十六进制/八进制或短格式 IPv4（如 2130706433、0x7f000001、127.1），防止保存期预检漏放。"""

    if _is_ip_literal(host):
        return False
    try:
        socket.inet_aton(host)
        return True
    except OSError:
        return False


def is_disallowed_ip(ip_text: str) -> bool:
    """判断给定 IP 文本是否属于私网、回环、链路本地、多播、保留或未指定等禁止访问地址。"""

    return _is_disallowed_ip(ip_text)


def validate_outbound_https_url(
    raw_url: str,
    *,
    label: str,
    allowed_private_hosts: Sequence[str] = (),
    ip_resolver: HostIpResolver | None = None,
    allow_http_for_allowed_private_hosts: bool = False,
) -> str:
    """通用出站 URL SSRF 校验：默认强制 HTTPS、禁 userinfo 与私网/保留 IP，支持显式运维私有主机白名单。"""

    if not isinstance(raw_url, str) or not raw_url.strip():
        raise ValueError(f"{label} 格式无效")
    cleaned = raw_url.strip()
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError(f"{label} 不能包含空白或控制字符")
    try:
        parsed = urlparse(cleaned)
        host = (parsed.hostname or "").lower().rstrip(".")
        explicit_port = parsed.port
    except ValueError:
        raise ValueError(f"{label} 格式无效") from None
    if not host:
        raise ValueError(f"{label} 缺少 host")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{label} 不能包含用户名或密码")
    if parsed.fragment:
        raise ValueError(f"{label} 不能包含 fragment")
    netloc = parsed.netloc or ""
    if "\\" in netloc or netloc.endswith(":"):
        raise ValueError(f"{label} host 或端口格式无效")

    normalized_private_allowlist = {
        str(item).strip().lower().strip("[]").rstrip(".")
        for item in allowed_private_hosts
        if str(item).strip()
    }
    is_allowlisted_private = host in normalized_private_allowlist
    scheme = (parsed.scheme or "").lower()
    if scheme == "https":
        effective_port = explicit_port if explicit_port is not None else 443
    elif scheme == "http" and allow_http_for_allowed_private_hosts and is_allowlisted_private:
        effective_port = explicit_port if explicit_port is not None else 80
    else:
        raise ValueError(f"{label} 必须使用 https 协议")

    if not is_allowlisted_private:
        if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
            raise ValueError(f"{label} 不允许指向本地或内网域名")
        if _is_obfuscated_ipv4_literal(host):
            raise ValueError(f"{label} 不允许使用非规范 IP 字面量")
        if _is_ip_literal(host):
            if _is_disallowed_ip(host):
                raise ValueError(f"{label} 不允许指向私网、回环或保留 IP 地址")
        else:
            if len(host) > 253 or not _VALID_HOSTNAME_PATTERN.fullmatch(host):
                raise ValueError(f"{label} host 格式无效")
        if ip_resolver is not None:
            resolved_ips = ip_resolver(host, effective_port)
            if not resolved_ips or any(_is_disallowed_ip(ip_text) for ip_text in resolved_ips):
                raise ValueError(f"{label} 解析到禁止访问的私网或保留地址")
    else:
        if not _is_ip_literal(host) and (len(host) > 253 or not _VALID_HOSTNAME_PATTERN.fullmatch(host)):
            raise ValueError(f"{label} host 格式无效")

    return cleaned


def validate_mineru_upload_url(
    upload_url: str,
    allowed_hosts: Sequence[str],
    *,
    allowed_ports: frozenset[int] = DEFAULT_MINERU_UPLOAD_PORTS,
    ip_resolver: HostIpResolver | None = None,
) -> None:
    """校验 MinerU 预签名上传 URL：强制 HTTPS、受控端口、独立白名单并拒绝私网目标。"""

    _validate_mineru_https_url(
        upload_url,
        allowed_hosts,
        label="上传",
        allowed_ports=allowed_ports,
        ip_resolver=ip_resolver,
    )
