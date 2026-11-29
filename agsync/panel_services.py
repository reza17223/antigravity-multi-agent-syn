"""Non-UI network, Git probing, and hub discovery helpers for the agsync Control Panel."""

from __future__ import annotations

import socket
import subprocess
import urllib.error
import urllib.parse
import urllib.request

from agsync.adapters.network import build_opener_for_url
from agsync.client import SyncClient


def check_health(url: str, timeout: float = 2.5) -> tuple[bool, str]:
    """Check /health endpoint bypassing system proxies for local/LAN URLs."""
    target = f"{url.rstrip('/')}/health"
    try:
        opener = build_opener_for_url(target)
        req = urllib.request.Request(target, method="GET")
        with opener.open(req, timeout=timeout) as resp:
            return True, resp.read().decode("utf-8", errors="replace")
    except urllib.error.URLError as exc:
        return False, str(exc.reason)
    except Exception as exc:
        return False, str(exc)


def probe_tcp_port(host: str, port: int, timeout: float = 1.2) -> bool:
    """Return True if a TCP connection to (host, port) succeeds within timeout."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            return s.connect_ex((host, port)) == 0
    except OSError:
        return False


def probe_git_remote_heads(git_url: str, timeout: float = 2.0) -> bool:
    """Return True if a remote Git URL exposes at least one branch head."""
    try:
        res = subprocess.run(
            ["git", "ls-remote", "--heads", git_url],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return res.returncode == 0 and bool(res.stdout.strip())
    except Exception:
        return False


def resolve_hub_url(mode: str, port: str, server_url: str) -> str:
    """Return the active Hub base URL for host or peer mode."""
    clean_port = (port or "").strip() or "8765"
    if mode == "host":
        return f"http://127.0.0.1:{clean_port}"
    return server_url


def discover_peer_ip(hub_url: str, token: str | None, my_lan_ip: str, fallback_ip: str = "") -> str:
    """Discover a peer's LAN IP from hub context (lan_git:url) without hardcoding."""
    try:
        ctx = SyncClient(hub_url, token=token, timeout=2.0).get_context("lan_git:url")
        if ctx.get("found"):
            val = str(ctx.get("value") or "").strip()
            if val:
                host = urllib.parse.urlparse(val).hostname or ""
                if host and host not in (my_lan_ip, "127.0.0.1", "localhost"):
                    return host
    except Exception:
        pass
    return fallback_ip
