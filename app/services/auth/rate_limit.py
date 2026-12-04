from __future__ import annotations

# app/services/auth/rate_limit.py: 进程内、按 AppRuntime 隔离的登录失败滑动窗口限流器。

from collections import OrderedDict, deque
from collections.abc import Callable, Sequence
import hashlib
import ipaddress
import math
from threading import Lock
import time

from app.domains.users.models import normalize_username

IpNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


def parse_trusted_proxy_networks(raw_value: str) -> tuple[IpNetwork, ...]:
    """解析受信任反向代理 IP/CIDR 白名单；明确拒绝通配符 '*' 与非法地址。"""

    networks: list[IpNetwork] = []
    for item in raw_value.split(","):
        token = item.strip()
        if not token:
            continue
        if token == "*":
            raise ValueError("AUTH_LOGIN_TRUSTED_PROXIES 不允许使用通配符 '*'，请指定精确代理 IP 或 CIDR。")
        try:
            network = ipaddress.ip_network(token, strict=False)
        except ValueError as exc:
            raise ValueError(f"AUTH_LOGIN_TRUSTED_PROXIES 包含非法 IP/CIDR: {token}") from exc
        if network not in networks:
            networks.append(network)
    return tuple(networks)


def _parse_ip(raw_ip: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not raw_ip:
        return None
    text = raw_ip.strip()
    if not text:
        return None
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    try:
        return ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return None


def _is_in_networks(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    networks: Sequence[IpNetwork],
) -> bool:
    return any(ip.version == network.version and ip in network for network in networks)


def is_trusted_proxy_peer(
    peer_ip: str | None,
    trusted_proxies: Sequence[IpNetwork],
) -> bool:
    """判断直连 peer IP 是否命中已配置的受信任反向代理网段。"""

    if not trusted_proxies:
        return False
    parsed_peer = _parse_ip(peer_ip)
    if parsed_peer is None:
        return False
    return _is_in_networks(parsed_peer, trusted_proxies)


def resolve_login_client_ip(
    peer_ip: str | None,
    x_forwarded_for: str | None,
    trusted_proxies: Sequence[IpNetwork] = (),
) -> tuple[str, bool]:
    """解析登录请求真实源 IP；仅当直连 peer 属于受信任代理时从 X-Forwarded-For 自右向左取最右非代理 IP。

    返回值第二项标记是否检测到“私网 peer 携带 X-Forwarded-For 但未配置受信任代理”的配置风险提示。
    """

    normalized_peer = (peer_ip or "").strip() or "unknown"
    parsed_peer = _parse_ip(normalized_peer)
    has_xff = bool(x_forwarded_for and x_forwarded_for.strip())

    if parsed_peer is None:
        return normalized_peer[:64], False

    if not trusted_proxies or not _is_in_networks(parsed_peer, trusted_proxies):
        warn_untrusted_private_proxy = bool(has_xff and (parsed_peer.is_private or parsed_peer.is_loopback))
        return str(parsed_peer), warn_untrusted_private_proxy

    if not has_xff:
        return str(parsed_peer), False

    # 自右向左剥离已知受信任代理，首个非受信任节点即为客户端真实来源（客户端左端伪造无效）。
    hops = [part.strip() for part in (x_forwarded_for or "").split(",") if part.strip()]
    for hop in reversed(hops):
        parsed_hop = _parse_ip(hop)
        if parsed_hop is None:
            return str(parsed_peer), False
        if not _is_in_networks(parsed_hop, trusted_proxies):
            return str(parsed_hop), False
    return str(parsed_peer), False


def sanitize_log_identifier(value: str | None, *, max_length: int = 64) -> str:
    """清洗写入安全日志的标识字段，剔除控制字符并截断长度，防止日志膨胀与换行注入。"""

    if not value:
        return ""
    cleaned = "".join(ch for ch in value if ord(ch) >= 32 and ord(ch) != 127).strip()
    return cleaned[:max_length]


class LoginRateLimiter:
    """按客户端 IP 与 (IP, 用户名) 双维度限制连续登录失败次数，防范暴力破解。"""

    def __init__(
        self,
        *,
        enabled: bool = True,
        window_seconds: int = 300,
        max_attempts_per_ip: int = 30,
        max_attempts_per_account: int = 10,
        max_keys: int = 10_000,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.window_seconds = max(1, int(window_seconds))
        self.max_attempts_per_ip = max(1, int(max_attempts_per_ip))
        self.max_attempts_per_account = max(1, int(max_attempts_per_account))
        self.max_keys = max(16, int(max_keys))
        self._clock = clock or time.monotonic
        self._lock = Lock()
        self._ip_failures: OrderedDict[str, deque[float]] = OrderedDict()
        self._account_failures: OrderedDict[str, deque[float]] = OrderedDict()

    def check_allowed(self, client_ip: str, username: str) -> int | None:
        """检查是否允许继续尝试登录；超限时返回需等待的秒数（至少 1 秒），否则返回 None。"""

        if not self.enabled:
            return None
        ip_key, account_key = self._keys(client_ip, username)
        now = self._clock()
        cutoff = now - self.window_seconds
        with self._lock:
            ip_wait = self._bucket_retry_after(self._ip_failures, ip_key, self.max_attempts_per_ip, now, cutoff)
            account_wait = self._bucket_retry_after(
                self._account_failures, account_key, self.max_attempts_per_account, now, cutoff
            )
        if ip_wait is None and account_wait is None:
            return None
        return max(ip_wait or 0, account_wait or 0, 1)

    def record_failure(self, client_ip: str, username: str) -> None:
        """记录一次失败的凭据校验尝试。"""

        if not self.enabled:
            return
        ip_key, account_key = self._keys(client_ip, username)
        now = self._clock()
        cutoff = now - self.window_seconds
        with self._lock:
            self._append_failure(self._ip_failures, ip_key, now, cutoff)
            self._append_failure(self._account_failures, account_key, now, cutoff)

    def clear_account_failures(self, client_ip: str, username: str) -> None:
        """登录成功时清空该 (IP, 账号) 失败计数，保留 IP 级计数防止混合正确账号绕过爆破限流。"""

        if not self.enabled:
            return
        _ip_key, account_key = self._keys(client_ip, username)
        with self._lock:
            self._account_failures.pop(account_key, None)

    def _keys(self, client_ip: str, username: str) -> tuple[str, str]:
        normalized_ip = ((client_ip or "").strip() or "unknown")[:64]
        normalized_user = normalize_username(username)
        # 使用定长 SHA-256 摘要作为账号维度键，避免超长用户名在内存中放大。
        user_digest = hashlib.sha256(normalized_user.encode("utf-8")).hexdigest()[:32]
        return normalized_ip, f"{normalized_ip}|{user_digest}"

    def _bucket_retry_after(
        self,
        store: OrderedDict[str, deque[float]],
        key: str,
        limit: int,
        now: float,
        cutoff: float,
    ) -> int | None:
        bucket = store.get(key)
        if bucket is None:
            return None
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if not bucket:
            store.pop(key, None)
            return None
        store.move_to_end(key)
        if len(bucket) < limit:
            return None
        remaining = bucket[0] + self.window_seconds - now
        return max(1, math.ceil(remaining))

    def _append_failure(
        self,
        store: OrderedDict[str, deque[float]],
        key: str,
        now: float,
        cutoff: float,
    ) -> None:
        bucket = store.get(key)
        if bucket is None:
            self._evict_if_needed(store, cutoff)
            bucket = deque()
            store[key] = bucket
        else:
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            store.move_to_end(key)
        bucket.append(now)

    def _evict_if_needed(self, store: OrderedDict[str, deque[float]], cutoff: float) -> None:
        if len(store) < self.max_keys:
            return
        stale_keys: list[str] = []
        for candidate_key, bucket in store.items():
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if not bucket:
                stale_keys.append(candidate_key)
        for stale_key in stale_keys:
            store.pop(stale_key, None)
        while len(store) >= self.max_keys:
            store.popitem(last=False)
