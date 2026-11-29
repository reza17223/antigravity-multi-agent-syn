"""LAN Coordination HTTP Server (REST JSON API + Streamable HTTP /mcp)."""

from __future__ import annotations

import argparse
import hmac
import json
import logging
import logging.handlers
import math
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agsync import __version__
from agsync.adapters.ide import decode_bytes_auto, read_text_auto
from agsync.core.git_ops import auto_snapshot_repo, merge_git_bundle
from agsync.adapters.network import (
    PidLockFile,
    is_ip_literal,
    is_loopback_host,
)
from agsync.core.invites import InviteService
from agsync.dashboard import DASHBOARD_HTML
from agsync.db import default_data_dir, default_db_path
from agsync.discovery import DEFAULT_DISCOVERY_PORT, DiscoveryBeacon
from agsync.protocol import (
    DEFAULT_AGENT_TTL_SEC,
    DEFAULT_HOST,
    DEFAULT_LEASE_TTL_SEC,
    DEFAULT_PORT,
    DEFAULT_SYNC_WAIT_SEC,
    MAX_SYNC_WAIT_SEC,
    MCP_PROTOCOL_VERSION,
    MCP_TOOLS,
)
from agsync.store import NotFoundError, SyncError, SyncStore, ValidationError


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _tool_result(payload: Any, *, is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, separators=(",", ":"), ensure_ascii=False),
            }
        ],
        "structuredContent": payload if isinstance(payload, dict) else {"result": payload},
        "isError": is_error,
    }


def _setup_file_logger(log_file: Path | None) -> logging.Logger | None:
    if log_file is None:
        return None
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(f"agsync.server.{log_file}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        handler = logging.handlers.RotatingFileHandler(
            str(log_file),
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        logger.addHandler(handler)
    return logger


def _parse_host_header(raw_host: str) -> tuple[str, int | None]:
    """Parse HTTP Host header into (hostname, optional_port)."""
    text = raw_host.strip()
    if text.startswith("["):
        end = text.find("]")
        if end == -1:
            raise ValueError("Invalid IPv6 Host header")
        host = text[1:end]
        rest = text[end + 1 :]
        if rest.startswith(":"):
            port = int(rest[1:])
            return host, port
        if rest:
            raise ValueError("Invalid Host header suffix")
        return host, None
    if ":" in text:
        host, port_str = text.rsplit(":", 1)
        return host, int(port_str)
    return text, None


def execute_mcp_tool(
    store: SyncStore,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    default_agent: str | None = None,
) -> dict[str, Any]:
    """Execute one of the sync_* MCP tools directly against SyncStore."""
    args = arguments or {}

    def need_agent(field: str = "agent_id") -> str:
        val = args.get(field) or args.get("agent_id") or default_agent
        if not val or not str(val).strip():
            raise ValidationError(
                "missing_agent_id",
                f"Provide '{field}' in tool arguments or set X-Agent-Id / ?agent= on /mcp",
            )
        return str(val).strip()

    try:
        if tool_name == "sync_status":
            aid = args.get("agent_id") or default_agent
            snap = store.snapshot(agent_id=aid)
            if aid:
                snap["caller_agent_id"] = aid
                snap["you"] = aid
            return _tool_result(snap)

        if tool_name == "sync_register":
            aid = need_agent("agent_id")
            res = store.register_agent(
                aid,
                machine_name=str(args.get("machine_name", "")),
                role=str(args.get("role", "agent")),
                branch=str(args.get("branch", "")),
                status=str(args.get("status", "online")),
                ttl_sec=int(args.get("ttl_sec", DEFAULT_AGENT_TTL_SEC)),
            )
            return _tool_result(res)

        if tool_name == "sync_send_message":
            sid = need_agent("sender_id")
            rid = str(args.get("recipient_id", ""))
            body = str(args.get("body", ""))
            metadata = args.get("metadata")
            if metadata is not None and not isinstance(metadata, dict):
                raise ValidationError("validation_error", "'metadata' must be an object")
            res = store.send_message(
                sid,
                rid,
                body,
                msg_type=str(args.get("msg_type", "info")),
                metadata=metadata,
            )
            return _tool_result(res)

        if tool_name == "sync_poll_messages":
            aid = need_agent("agent_id")
            since_raw = args.get("since_id")
            since_id = int(since_raw) if since_raw is not None else None
            res = store.poll_messages(
                aid,
                since_id=since_id,
                unread_only=bool(args.get("unread_only", False)),
                auto_ack=bool(args.get("auto_ack", False)),
                limit=int(args.get("limit", 100)),
            )
            return _tool_result(res)

        if tool_name == "sync_create_task":
            creator = need_agent("created_by")
            scope_paths = args.get("scope_paths")
            if scope_paths is not None and not isinstance(scope_paths, list):
                raise ValidationError("validation_error", "'scope_paths' must be an array")
            res = store.create_task(
                str(args.get("title", "")),
                creator,
                description=str(args.get("description", "")),
                scope_paths=scope_paths,
                task_id=args.get("task_id"),
            )
            return _tool_result(res)

        if tool_name == "sync_claim_task":
            aid = need_agent("agent_id")
            res = store.claim_task(str(args.get("task_id", "")), aid)
            return _tool_result(res)

        if tool_name == "sync_update_task":
            aid = need_agent("agent_id")
            res = store.update_task(
                str(args.get("task_id", "")),
                aid,
                status=args.get("status"),
                result_summary=args.get("result_summary"),
            )
            return _tool_result(res)

        if tool_name == "sync_acquire_lease":
            oid = need_agent("owner_id")
            res = store.acquire_lease(
                str(args.get("resource", "")),
                oid,
                scope=str(args.get("scope", "file")),
                ttl_sec=int(args.get("ttl_sec", DEFAULT_LEASE_TTL_SEC)),
                reason=str(args.get("reason", "")),
            )
            return _tool_result(res)

        if tool_name == "sync_renew_lease":
            oid = need_agent("owner_id")
            res = store.renew_lease(
                oid,
                lease_id=args.get("lease_id"),
                resource=args.get("resource"),
                scope=str(args.get("scope", "file")),
                ttl_sec=int(args.get("ttl_sec", DEFAULT_LEASE_TTL_SEC)),
            )
            return _tool_result(res)

        if tool_name == "sync_release_lease":
            oid = need_agent("owner_id")
            res = store.release_lease(
                oid,
                lease_id=args.get("lease_id"),
                resource=args.get("resource"),
                scope=str(args.get("scope", "file")),
                release_all=bool(args.get("release_all", False)),
            )
            return _tool_result(res)

        if tool_name == "sync_check_paths":
            aid = args.get("agent_id") or default_agent
            raw_paths = args.get("paths")
            if not isinstance(raw_paths, list):
                raise ValidationError("validation_error", "'paths' must be an array of paths")
            res = store.check_paths(
                raw_paths,
                agent_id=aid,
                scope=str(args.get("scope", "file")),
            )
            return _tool_result(res)

        if tool_name == "sync_publish_context":
            actor = need_agent("updated_by")
            if "value" not in args:
                raise ValidationError("validation_error", "'value' is required")
            exp_raw = args.get("expected_version")
            exp_ver = int(exp_raw) if exp_raw is not None else None
            res = store.put_context(
                str(args.get("key", "")),
                args["value"],
                actor,
                expected_version=exp_ver,
            )
            return _tool_result(res)

        if tool_name == "sync_get_context":
            key = args.get("key")
            if key:
                return _tool_result(store.get_context(str(key)))
            return _tool_result({"entries": store.list_context(prefix=args.get("prefix"))})

        if tool_name == "sync_wait":
            since_raw = args.get("since_id", 0)
            if since_raw is None:
                since_id = 0
            elif isinstance(since_raw, bool) or (
                isinstance(since_raw, float) and not since_raw.is_integer()
            ):
                raise ValidationError("validation_error", "'since_id' must be a non-negative integer")
            else:
                since_id = int(since_raw)
            if since_id < 0:
                raise ValidationError("validation_error", "'since_id' must be >= 0")

            timeout_raw = args.get("timeout_sec", DEFAULT_SYNC_WAIT_SEC)
            if timeout_raw is None:
                timeout_sec = DEFAULT_SYNC_WAIT_SEC
            elif isinstance(timeout_raw, bool):
                raise ValidationError("validation_error", "'timeout_sec' must be a number")
            else:
                timeout_sec = float(timeout_raw)
            if not math.isfinite(timeout_sec) or timeout_sec < 0:
                raise ValidationError("validation_error", "'timeout_sec' must be finite and >= 0")
            timeout_sec = min(timeout_sec, MAX_SYNC_WAIT_SEC)

            boot_id = args.get("boot_id")
            if boot_id is not None and not isinstance(boot_id, str):
                raise ValidationError("validation_error", "'boot_id' must be a string")

            event_types = args.get("event_types")
            if event_types is not None:
                if not isinstance(event_types, list) or not all(
                    isinstance(t, str) and t.strip() for t in event_types
                ):
                    raise ValidationError(
                        "validation_error", "'event_types' must be an array of non-empty strings"
                    )

            agent_id = args.get("agent_id")
            if agent_id is not None and not isinstance(agent_id, str):
                raise ValidationError("validation_error", "'agent_id' must be a string")
            if isinstance(agent_id, str) and not agent_id.strip():
                agent_id = None

            res = store.wait_for_events(
                since_id=since_id,
                boot_id=boot_id,
                timeout_sec=timeout_sec,
                event_types=event_types,
                agent_id=agent_id,
            )
            return _tool_result(res)

        return _tool_result(
            {"error": "unknown_tool", "message": f"Unknown tool: {tool_name}"},
            is_error=True,
        )
    except SyncError as exc:
        return _tool_result(exc.to_dict(), is_error=True)
    except (ValueError, TypeError) as exc:
        return _tool_result(
            {"error": "validation_error", "message": str(exc)},
            is_error=True,
        )


def handle_mcp_jsonrpc(
    store: SyncStore,
    req: dict[str, Any],
    *,
    default_agent: str | None = None,
) -> dict[str, Any] | None:
    """Process a single JSON-RPC 2.0 MCP message; returns None for notifications."""
    req_id = req.get("id")
    method = req.get("method")

    if not isinstance(method, str):
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32600, "message": "Invalid Request: missing method"},
        }

    if req_id is None or method.startswith("notifications/"):
        return None

    raw_params = req.get("params")
    if raw_params is None:
        params: dict[str, Any] = {}
    elif isinstance(raw_params, dict):
        params = raw_params
    else:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32602, "message": "Invalid params: expected object"},
        }

    if method == "initialize":
        client_ver = params.get("protocolVersion") or MCP_PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": (
                    client_ver if isinstance(client_ver, str) else MCP_PROTOCOL_VERSION
                ),
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "agsync", "version": __version__},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}

    if method == "tools/call":
        name = params.get("name")
        if "arguments" in params and params["arguments"] is not None:
            arguments = params["arguments"]
            if not isinstance(arguments, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32602,
                        "message": "Invalid params for tools/call: arguments must be an object",
                    },
                }
        else:
            arguments = {}
        if not isinstance(name, str):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Invalid params for tools/call"},
            }
        result = execute_mcp_tool(store, name, arguments, default_agent=default_agent)
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


class CoordinationHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        store: SyncStore,
        *,
        token: str | None = None,
        admin_token: str | None = None,
        allow_insecure_lan: bool = False,
        allowed_hosts: list[str] | None = None,
        pid_lock: bool = True,
        log_file: Path | None = None,
        purge_interval_sec: float = 60.0,
        repo_dir: Path | str | None = None,
    ) -> None:
        self.store = store
        self.repo_dir = Path(repo_dir).resolve() if repo_dir else None
        self.invites = InviteService(store.db)
        self.invite_secret = (token.strip() if (token and token.strip()) else None) or secrets.token_urlsafe(24)
        self.token = token.strip() if (token and token.strip()) else None
        self.admin_token = admin_token.strip() if (admin_token and admin_token.strip()) else None
        self.allow_insecure_lan = bool(allow_insecure_lan)
        self.started_at = time.time()
        self.allowed_hosts = {
            h.strip().lower() for h in (allowed_hosts or []) if h and h.strip()
        }
        self.file_logger = _setup_file_logger(log_file)

        bind_host = str(server_address[0] or DEFAULT_HOST)
        if not is_loopback_host(bind_host) and not self.token and not self.allow_insecure_lan:
            raise ValueError(
                f"Refusing to bind non-loopback address '{bind_host}' without a Bearer token. "
                "Provide token, --auto-token, or explicit allow_insecure_lan=True."
            )

        self._pid_lock: PidLockFile | None = (
            PidLockFile(store.db_path) if (pid_lock and store.db_path != ":memory:") else None
        )
        if self._pid_lock is not None:
            self._pid_lock.acquire(host=bind_host, port=int(server_address[1]))

        self._purge_stop = threading.Event()
        self._purge_thread: threading.Thread | None = None
        self._purge_interval_sec = float(purge_interval_sec)

        try:
            super().__init__(server_address, CoordinationHandler)
        except Exception:
            if self._pid_lock is not None:
                self._pid_lock.release()
            raise

        if self._pid_lock is not None:
            actual_host, actual_port = self.server_address[:2]
            self._pid_lock.update_port(host=str(actual_host), port=int(actual_port))

        if self._purge_interval_sec > 0:
            self._purge_thread = threading.Thread(
                target=self._periodic_purge_loop,
                name="agsync-lease-purge",
                daemon=True,
            )
            self._purge_thread.start()

    def server_bind(self) -> None:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.allow_reuse_address = False
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def _periodic_purge_loop(self) -> None:
        while not self._purge_stop.wait(self._purge_interval_sec):
            try:
                self.store.purge_expired_leases()
            except Exception:
                pass
            try:
                self.store.purge_events()
            except Exception:
                pass

    def server_close(self) -> None:
        self._purge_stop.set()
        if self._purge_thread is not None:
            self._purge_thread.join(timeout=1.0)
            self._purge_thread = None
        try:
            self.store.wake_waiters(closing=True)
        except Exception:
            pass
        try:
            super().server_close()
        finally:
            if self._pid_lock is not None:
                self._pid_lock.release()


class CoordinationHandler(BaseHTTPRequestHandler):
    server: CoordinationHTTPServer  # type: ignore[assignment]
    protocol_version = "HTTP/1.1"
    timeout = 30.0

    _QUIET_200_PREFIXES = (
        '"GET /events',
        '"GET /health',
        '"GET /snapshot',
        '"POST /agents/register',
        '"GET /messages?',
    )

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        msg = format % args
        line = f"[agsync-server] {self.address_string()} - {msg}"
        is_noisy_poll = '" 200 -' in msg and any(p in msg for p in self._QUIET_200_PREFIXES)
        if not is_noisy_poll:
            try:
                if sys.stderr is not None:
                    sys.stderr.write(line + "\n")
                    sys.stderr.flush()
            except OSError:
                pass
        if getattr(self.server, "file_logger", None) is not None:
            try:
                self.server.file_logger.info(line)
            except Exception:
                pass

    def _send_json(
        self,
        status_code: int,
        payload: Any,
        *,
        extra_headers: dict[str, str] | None = None,
        close_conn: bool = False,
    ) -> None:
        body = _json_bytes(payload)
        if close_conn or status_code in (400, 401, 403, 408, 413, 415, 500):
            self.close_connection = True
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if self.close_connection:
            self.send_header("Connection", "close")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_empty(
        self,
        status_code: int,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status_code)
        self.send_header("Content-Length", "0")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()

    def _drain_body(self, max_drain: int = 65536) -> None:
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            return
        try:
            length = int(raw_len)
        except ValueError:
            self.close_connection = True
            return
        if 0 < length <= max_drain:
            try:
                self.rfile.read(length)
            except OSError:
                self.close_connection = True
        elif length > max_drain:
            self.close_connection = True

    def _read_json_body(self) -> Any:
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            return {}
        try:
            length = int(raw_len)
        except ValueError as exc:
            self.close_connection = True
            raise ValidationError("bad_content_length", "Invalid Content-Length") from exc
        if length < 0 or length > 8 * 1024 * 1024:
            self.close_connection = True
            raise ValidationError("payload_too_large", "Payload size out of bounds")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            text = decode_bytes_auto(raw).lstrip("\ufeff")
            return json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValidationError("invalid_json", f"Invalid JSON body: {exc}") from exc

    def _check_host_and_origin(self) -> bool:
        raw_host = self.headers.get("Host")
        if not raw_host:
            if self.request_version == "HTTP/1.1":
                self._drain_body()
                self._send_json(
                    400,
                    {"error": "missing_host", "message": "Host header is required"},
                    close_conn=True,
                )
                return False
            req_host = "127.0.0.1"
            req_port: int | None = None
        else:
            try:
                req_host, req_port = _parse_host_header(raw_host)
            except ValueError:
                self._drain_body()
                self._send_json(
                    400,
                    {"error": "invalid_host", "message": "Malformed Host header"},
                    close_conn=True,
                )
                return False

        host_lower = req_host.strip().lower()
        host_allowed = (
            is_loopback_host(host_lower)
            or is_ip_literal(host_lower)
            or host_lower in self.server.allowed_hosts
        )
        if not host_allowed:
            self._drain_body()
            self._send_json(
                403,
                {"error": "forbidden_host", "message": f"Disallowed Host header: {raw_host}"},
                close_conn=True,
            )
            return False

        origin = self.headers.get("Origin")
        if origin is not None:
            origin_clean = origin.strip()
            if not origin_clean or origin_clean.lower() == "null":
                self._drain_body()
                self._send_json(
                    403,
                    {"error": "forbidden_origin", "message": "Null Origin is not allowed"},
                    close_conn=True,
                )
                return False
            parsed_origin = urlparse(origin_clean)
            if parsed_origin.scheme not in ("http", "https") or not parsed_origin.hostname:
                self._drain_body()
                self._send_json(
                    403,
                    {"error": "forbidden_origin", "message": "Invalid Origin header"},
                    close_conn=True,
                )
                return False
            orig_host = parsed_origin.hostname.strip().lower()
            orig_port = parsed_origin.port
            if orig_port is None:
                orig_port = 443 if parsed_origin.scheme == "https" else 80
            eff_req_port = req_port if req_port is not None else int(self.server.server_address[1])
            if orig_host != host_lower or orig_port != eff_req_port:
                self._drain_body()
                self._send_json(
                    403,
                    {"error": "forbidden_origin", "message": f"Cross-origin request blocked: {origin_clean}"},
                    close_conn=True,
                )
                return False

        return True

    def _require_json_content_type(self) -> bool:
        raw_ct = self.headers.get("Content-Type") or ""
        media_type = raw_ct.split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            self._drain_body()
            self._send_json(
                415,
                {
                    "error": "unsupported_media_type",
                    "message": "Content-Type must be application/json",
                },
                close_conn=True,
            )
            return False
        return True

    def _check_auth(self, *, admin_required: bool = False) -> bool:
        expected = (
            self.server.admin_token
            if (admin_required and self.server.admin_token)
            else self.server.token
        )
        if not expected:
            if admin_required and not is_loopback_host(str(self.client_address[0])):
                self._drain_body()
                self._send_json(
                    403,
                    {
                        "error": "forbidden",
                        "message": "Remote /state/* access requires Bearer token authentication",
                    },
                    close_conn=True,
                )
                return False
            return True
        auth = self.headers.get("Authorization", "")
        provided = ""
        if auth.startswith("Bearer "):
            provided = auth[len("Bearer ") :].strip()
        if not provided and "?" in self.path:
            try:
                from urllib.parse import parse_qs, urlparse
                qs = parse_qs(urlparse(self.path).query)
                provided = qs.get("token", [""])[0].strip()
            except Exception:
                pass

        if provided:
            if hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
                return True
            if not admin_required and self.server.invites.verify_agent_token(provided) is not None:
                return True
        self._drain_body()
        self._send_json(
            401,
            {"error": "unauthorized", "message": "Missing or invalid Bearer token"},
            extra_headers={"WWW-Authenticate": "Bearer"},
            close_conn=True,
        )
        return False

    def _handle_sync_error(self, exc: SyncError) -> None:
        self._send_json(exc.status_code, exc.to_dict())

    def _dispatch_guarded(self, fn: Any) -> None:
        try:
            if not self._check_host_and_origin():
                return
            fn()
        except SyncError as exc:
            self._handle_sync_error(exc)
        except (ValueError, TypeError) as exc:
            self._send_json(
                400,
                {"error": "validation_error", "message": str(exc)},
                close_conn=True,
            )
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
        except Exception as exc:
            self.log_message("Unhandled exception: %s", exc)
            try:
                self._send_json(
                    500,
                    {"error": "internal_error", "message": "Internal server error"},
                    close_conn=True,
                )
            except OSError:
                self.close_connection = True

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch_guarded(self._do_GET_impl)

    def _do_GET_impl(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path in ("/", "/dashboard"):
            body = DASHBOARD_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/health":
            snap = self.server.store.snapshot()
            self._send_json(
                200,
                {
                    "status": "ok",
                    "version": __version__,
                    "boot_id": snap["boot_id"],
                    "latest_event_id": snap["latest_event_id"],
                    "uptime_sec": round(time.time() - self.server.started_at, 3),
                    "auth_required": self.server.token is not None,
                    "case_insensitive": snap["case_insensitive"],
                    "online_agents": len(snap["online_agents"]),
                    "active_leases": len(snap["active_leases"]),
                    "tasks_count": len(snap["tasks"]),
                },
            )
            return

        if path == "/agsync/version":
            self._send_json(200, {"version": __version__})
            return

        if path == "/agsync/bundle":
            agsync_root = Path(__file__).resolve().parent.parent
            temp_dir = Path(tempfile.mkdtemp(prefix="agsync_pkg_"))
            zip_file = temp_dir / "agsync-update.zip"
            try:
                with zipfile.ZipFile(zip_file, "w", zipfile.ZIP_DEFLATED) as zf:
                    for root, dirs, files in os.walk(agsync_root):
                        dirs[:] = [
                            d for d in dirs
                            if d not in (".git", ".agsync", ".venv", "__pycache__", "build", "dist", ".pytest_cache")
                            and not d.endswith(".egg-info")
                        ]
                        for f in files:
                            if f in ("config.json", "state.db") or f.endswith((".pyc", ".log", ".db", ".sqlite")):
                                continue
                            fp = Path(root) / f
                            zf.write(fp, f"antigravity-multi-agent-syn-main/{os.path.relpath(fp, agsync_root)}")
                file_size = zip_file.stat().st_size
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(file_size))
                self.send_header("X-Agsync-Version", __version__)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                with open(zip_file, "rb") as rf:
                    while chunk := rf.read(65536):
                        self.wfile.write(chunk)
            finally:
                shutil.rmtree(temp_dir, ignore_errors=True)
            return

        is_state_route = path.startswith("/state/")
        if not self._check_auth(admin_required=is_state_route):
            return

        if path == "/repo/status":
            repo = getattr(self.server, "repo_dir", None)
            self._send_json(
                200,
                {
                    "attached": repo is not None,
                    "repo_path": str(repo) if repo else None,
                    "repo_name": repo.name if repo else None,
                    "has_git": (repo / ".git").exists() if repo else False,
                },
            )
            return

        if path == "/repo/bundle":
            repo = getattr(self.server, "repo_dir", None)
            if not repo or not repo.is_dir():
                raise ValidationError("no_repo_attached", "Host has not attached a repository yet.")
            temp_dir = Path(tempfile.mkdtemp(prefix="agsync_bundle_"))
            bundle_file = temp_dir / "repo.bundle"
            is_bundle = False
            try:
                if (repo / ".git").exists():
                    # Auto-snapshot uncommitted host changes so peer always receives latest working tree
                    auto_snapshot_repo(repo, message="chore: auto-snapshot host work for peer sync", author_name="agsync Host", author_email="host@agsync.local")

                    proc = subprocess.run(
                        ["git", "bundle", "create", str(bundle_file), "--all"],
                        cwd=str(repo),
                        capture_output=True,
                        text=True,
                    )
                    if proc.returncode == 0 and bundle_file.is_file() and bundle_file.stat().st_size > 0:
                        is_bundle = True
                if not is_bundle:
                    zip_file = temp_dir / "repo.zip"
                    with zipfile.ZipFile(zip_file, "w", zipfile.ZIP_DEFLATED) as zf:
                        for root, dirs, files in os.walk(repo):
                            rel_root = os.path.relpath(root, repo)
                            if rel_root != "." and (rel_root.startswith(".git") or rel_root.startswith(".agsync")):
                                continue
                            dirs[:] = [d for d in dirs if d not in (".git", ".agsync", ".venv", "node_modules", "__pycache__")]
                            for f in files:
                                fp = Path(root) / f
                                zf.write(fp, os.path.relpath(fp, repo))
                    stream_path = zip_file
                    mime_type = "application/zip"
                    fmt = "zip"
                    filename = "repo.zip"
                else:
                    stream_path = bundle_file
                    mime_type = "application/x-git-bundle"
                    fmt = "git-bundle"
                    filename = "repo.bundle"

                file_size = stream_path.stat().st_size
                self.send_response(200)
                self.send_header("Content-Type", mime_type)
                self.send_header("Content-Length", str(file_size))
                self.send_header("X-Repo-Format", fmt)
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                with open(stream_path, "rb") as rf:
                    while chunk := rf.read(65536):
                        self.wfile.write(chunk)
            finally:
                shutil.rmtree(temp_dir, ignore_errors=True)
            return

        if path == "/events":
            since_raw = qs.get("since_id", ["0"])[0]
            since_id = int(since_raw)
            if since_id < 0:
                raise ValidationError("validation_error", "since_id must be >= 0")

            boot_raw = qs.get("boot_id", [None])[0]
            boot_id = boot_raw.strip() if (boot_raw and boot_raw.strip()) else None

            wait_raw = qs.get("wait", ["0"])[0]
            wait_val = float(wait_raw)
            if not math.isfinite(wait_val) or wait_val < 0:
                raise ValidationError("validation_error", "wait must be a finite number >= 0")
            wait_sec = min(wait_val, MAX_SYNC_WAIT_SEC)

            limit_raw = qs.get("limit", ["100"])[0]
            limit = int(limit_raw)
            if limit < 1 or limit > 1000:
                raise ValidationError("validation_error", "limit must be between 1 and 1000")

            parsed_types = [
                t.strip()
                for chunk in qs.get("types", [])
                for t in chunk.split(",")
                if t.strip()
            ]
            event_types = parsed_types or None

            agent_raw = qs.get("agent_id", [None])[0]
            agent_id = agent_raw.strip() if (agent_raw and agent_raw.strip()) else None

            if wait_sec > 0:
                res = self.server.store.wait_for_events(
                    since_id=since_id,
                    boot_id=boot_id,
                    timeout_sec=wait_sec,
                    limit=limit,
                    event_types=event_types,
                    agent_id=agent_id,
                )
                payload = {
                    "boot_id": res["boot_id"],
                    "latest_id": res["latest_id"],
                    "reset": res["reset"],
                    "events": res["events"],
                }
            else:
                payload = self.server.store.list_events(
                    since_id=since_id,
                    boot_id=boot_id,
                    limit=limit,
                    event_types=event_types,
                    agent_id=agent_id,
                )
            self._send_json(200, payload)
            return

        if path == "/mcp":
            self._send_json(
                405,
                {
                    "error": "method_not_allowed",
                    "message": "Use POST /mcp for Streamable HTTP MCP",
                },
                extra_headers={"Allow": "POST, DELETE"},
            )
            return

        if path == "/agents":
            inc = qs.get("include_offline", ["1"])[0] not in ("0", "false", "False")
            self._send_json(
                200,
                {"agents": self.server.store.list_agents(include_offline=inc)},
            )
            return

        if path == "/messages":
            aid = qs.get("agent_id", [""])[0]
            if not aid:
                raise ValidationError("validation_error", "agent_id query param is required")
            if qs.get("auto_ack", ["0"])[0] in ("1", "true", "True"):
                raise ValidationError(
                    "validation_error",
                    "GET /messages is read-only; use POST /messages/ack to acknowledge messages",
                )
            since_raw = qs.get("since_id", [None])[0]
            since_id = int(since_raw) if since_raw is not None else None
            unread = qs.get("unread", ["0"])[0] in ("1", "true", "True")
            limit = int(qs.get("limit", ["100"])[0])
            self._send_json(
                200,
                self.server.store.poll_messages(
                    aid,
                    since_id=since_id,
                    unread_only=unread,
                    auto_ack=False,
                    limit=limit,
                ),
            )
            return

        if path == "/tasks":
            status = qs.get("status", [None])[0]
            owner = qs.get("owner_id", [None])[0]
            self._send_json(
                200,
                {"tasks": self.server.store.list_tasks(status=status, owner_id=owner)},
            )
            return

        if path == "/leases":
            owner = qs.get("owner_id", [None])[0]
            self._send_json(
                200, {"leases": self.server.store.list_leases(owner_id=owner)}
            )
            return

        if path == "/context":
            prefix = qs.get("prefix", [None])[0]
            self._send_json(
                200, {"entries": self.server.store.list_context(prefix=prefix)}
            )
            return

        if path.startswith("/context/"):
            key = unquote(path[len("/context/") :])
            self._send_json(200, self.server.store.get_context(key))
            return

        if path == "/snapshot":
            aid = qs.get("agent_id", [None])[0]
            self._send_json(200, self.server.store.snapshot(agent_id=aid))
            return

        if path == "/state/export":
            self._send_json(200, self.server.store.export_state())
            return

        raise NotFoundError("not_found", f"Unknown endpoint: GET {path}")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch_guarded(self._do_POST_impl)

    def _do_POST_impl(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        is_state_route = path.startswith("/state/")
        is_public_join = path in ("/join", "/invites/consume")

        if not is_public_join and not self._check_auth(admin_required=is_state_route):
            return

        if path == "/repo/push":
            repo = getattr(self.server, "repo_dir", None)
            if not repo or not repo.is_dir():
                raise ValidationError("no_repo_attached", "Host has not attached a repository yet.")
            if not (repo / ".git").exists():
                raise ValidationError("not_git_repo", "Host repository is not initialized with Git.")
            raw_len = int(self.headers.get("Content-Length") or "0")
            if raw_len <= 0 or raw_len > 100 * 1024 * 1024:
                raise ValidationError("validation_error", "Bundle payload must be between 1 byte and 100 MB.")
            raw_bytes = self.rfile.read(raw_len)
            peer_agent = str(self.headers.get("X-Agent-Id") or "peer").strip() or "peer"
            temp_dir = Path(tempfile.mkdtemp(prefix="agsync_push_"))
            bundle_path = temp_dir / "peer.bundle"
            try:
                bundle_path.write_bytes(raw_bytes)
                auto_snapshot_repo(repo, message="chore: auto-snapshot host before peer push", author_name="agsync Host", author_email="host@agsync.local")
                ok, msg = merge_git_bundle(
                    repo,
                    bundle_path,
                    target_branch_alias="peer-push",
                    commit_message=f"chore: merge pushed work from '{peer_agent}'",
                )
                if not ok:
                    self._send_json(409, {"status": "conflict", "message": msg})
                    return
                try:
                    self.server.store.publish_context(f"repo:last_push:{peer_agent}", str(time.time()))
                except Exception:
                    pass
                self._send_json(200, {"status": "ok", "output": msg, "bytes": len(raw_bytes), "agent_id": peer_agent})
            finally:
                shutil.rmtree(temp_dir, ignore_errors=True)
            return

        if not self._require_json_content_type():
            return

        body = self._read_json_body()

        if is_public_join:
            if not isinstance(body, dict):
                raise ValidationError("validation_error", "JSON object body expected")
            res = self.server.invites.consume_invite(
                str(body.get("nonce", "")),
                str(body.get("signature", "")),
                secret=self.server.invite_secret,
            )
            self._send_json(200, res)
            return

        if path == "/repo/attach":
            if not isinstance(body, dict):
                raise ValidationError("validation_error", "JSON object body expected")
            repo_path_raw = body.get("repo_path")
            if not repo_path_raw or not isinstance(repo_path_raw, str):
                raise ValidationError("validation_error", "Field 'repo_path' required")
            rp = Path(repo_path_raw).resolve()
            if not rp.is_dir():
                raise ValidationError("invalid_path", f"Path '{rp}' does not exist or is not a directory")
            self.server.repo_dir = rp
            self._send_json(200, {"status": "ok", "repo_path": str(rp), "has_git": (rp / ".git").exists()})
            return

        if path == "/invites":
            if not isinstance(body, dict):
                raise ValidationError("validation_error", "JSON object body expected")
            res = self.server.invites.create_invite(
                str(body.get("agent_id", "")),
                secret=self.server.invite_secret,
                ttl_sec=int(body.get("ttl_sec", 900)),
                created_by=str(body.get("created_by", "host")),
            )
            self._send_json(201, res)
            return

        if path == "/mcp":
            default_agent = (
                self.headers.get("X-Agent-Id")
                or qs.get("agent", [None])[0]
                or qs.get("agent_id", [None])[0]
            )
            session_id = self.headers.get("Mcp-Session-Id")
            extra_headers = {"Mcp-Session-Id": session_id} if session_id else None

            if isinstance(body, list):
                responses = []
                for item in body:
                    if isinstance(item, dict):
                        resp = handle_mcp_jsonrpc(
                            self.server.store, item, default_agent=default_agent
                        )
                        if resp is not None:
                            responses.append(resp)
                if not responses:
                    self._send_empty(202, extra_headers=extra_headers)
                else:
                    self._send_json(200, responses, extra_headers=extra_headers)
                return

            if not isinstance(body, dict):
                self._send_json(
                    400,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "Invalid JSON-RPC payload"},
                    },
                    close_conn=True,
                )
                return

            resp = handle_mcp_jsonrpc(
                self.server.store, body, default_agent=default_agent
            )
            if resp is None:
                self._send_empty(202, extra_headers=extra_headers)
            else:
                self._send_json(200, resp, extra_headers=extra_headers)
            return

        if not isinstance(body, dict):
            raise ValidationError("validation_error", "JSON object body expected")

        if path == "/agents/register":
            res = self.server.store.register_agent(
                body.get("agent_id", ""),
                machine_name=body.get("machine_name", ""),
                role=body.get("role", "agent"),
                branch=body.get("branch", ""),
                status=body.get("status", "online"),
                capabilities=body.get("capabilities"),
                ttl_sec=int(body.get("ttl_sec", DEFAULT_AGENT_TTL_SEC)),
            )
            self._send_json(200, res)
            return

        if path.startswith("/agents/") and path.endswith("/heartbeat"):
            aid = unquote(path[len("/agents/") : -len("/heartbeat")])
            res = self.server.store.heartbeat_agent(
                aid,
                status=body.get("status"),
                branch=body.get("branch"),
                ttl_sec=body.get("ttl_sec"),
            )
            self._send_json(200, res)
            return

        if path == "/messages":
            res = self.server.store.send_message(
                body.get("sender_id", ""),
                body.get("recipient_id", ""),
                body.get("body", ""),
                msg_type=body.get("msg_type", "info"),
                metadata=body.get("metadata"),
            )
            self._send_json(201, res)
            return

        if path == "/messages/ack":
            res = self.server.store.ack_messages(
                body.get("agent_id", ""),
                int(body.get("up_to_id", 0)),
            )
            self._send_json(200, res)
            return

        if path == "/tasks":
            res = self.server.store.create_task(
                body.get("title", ""),
                body.get("created_by", ""),
                description=body.get("description", ""),
                scope_paths=body.get("scope_paths"),
                task_id=body.get("task_id"),
            )
            self._send_json(201, res)
            return

        if path.startswith("/tasks/") and path.endswith("/claim"):
            tid = unquote(path[len("/tasks/") : -len("/claim")])
            res = self.server.store.claim_task(tid, body.get("agent_id", ""))
            self._send_json(200, res)
            return

        if path == "/leases/acquire":
            res = self.server.store.acquire_lease(
                body.get("resource", ""),
                body.get("owner_id", ""),
                scope=body.get("scope", "file"),
                ttl_sec=int(body.get("ttl_sec", DEFAULT_LEASE_TTL_SEC)),
                reason=body.get("reason", ""),
            )
            self._send_json(200, res)
            return

        if path == "/leases/renew":
            res = self.server.store.renew_lease(
                body.get("owner_id", ""),
                lease_id=body.get("lease_id"),
                resource=body.get("resource"),
                scope=body.get("scope", "file"),
                ttl_sec=int(body.get("ttl_sec", DEFAULT_LEASE_TTL_SEC)),
            )
            self._send_json(200, res)
            return

        if path == "/leases/release":
            res = self.server.store.release_lease(
                body.get("owner_id", ""),
                lease_id=body.get("lease_id"),
                resource=body.get("resource"),
                scope=body.get("scope", "file"),
                release_all=bool(body.get("release_all", False)),
            )
            self._send_json(200, res)
            return

        if path == "/leases/check":
            res = self.server.store.check_paths(
                list(body.get("paths") or []),
                agent_id=body.get("agent_id"),
                scope=body.get("scope", "file"),
            )
            self._send_json(200, res)
            return

        if path == "/state/import":
            res = self.server.store.import_state(
                body,
                replace=bool(body.get("replace", True)),
            )
            self._send_json(200, res)
            return

        raise NotFoundError("not_found", f"Unknown endpoint: POST {path}")

    def do_PATCH(self) -> None:  # noqa: N802
        self._dispatch_guarded(self._do_PATCH_impl)

    def _do_PATCH_impl(self) -> None:
        if not self._check_auth():
            return
        if not self._require_json_content_type():
            return
        path = urlparse(self.path).path
        body = self._read_json_body()
        if not isinstance(body, dict):
            raise ValidationError("validation_error", "JSON object body expected")
        if path.startswith("/tasks/"):
            tid = unquote(path[len("/tasks/") :])
            res = self.server.store.update_task(
                tid,
                body.get("agent_id", ""),
                status=body.get("status"),
                result_summary=body.get("result_summary"),
                force=bool(body.get("force", False)),
            )
            self._send_json(200, res)
            return
        raise NotFoundError("not_found", f"Unknown endpoint: PATCH {path}")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch_guarded(self._do_PUT_impl)

    def _do_PUT_impl(self) -> None:
        if not self._check_auth():
            return
        if not self._require_json_content_type():
            return
        path = urlparse(self.path).path
        body = self._read_json_body()
        if not isinstance(body, dict):
            raise ValidationError("validation_error", "JSON object body expected")
        if path.startswith("/context/"):
            key = unquote(path[len("/context/") :])
            if "value" not in body:
                raise ValidationError("validation_error", "'value' field is required")
            res = self.server.store.put_context(
                key,
                body["value"],
                body.get("updated_by", ""),
                expected_version=body.get("expected_version"),
            )
            self._send_json(200, res)
            return
        raise NotFoundError("not_found", f"Unknown endpoint: PUT {path}")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch_guarded(self._do_DELETE_impl)

    def _do_DELETE_impl(self) -> None:
        if not self._check_auth():
            return
        path = urlparse(self.path).path
        if path == "/mcp":
            self._send_json(200, {"closed": True})
            return
        raise NotFoundError("not_found", f"Unknown endpoint: DELETE {path}")


def create_server(
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    db_path: str | Path | None = None,
    token: str | None = None,
    admin_token: str | None = None,
    allow_insecure_lan: bool = False,
    allowed_hosts: list[str] | None = None,
    case_insensitive: bool | None = None,
    pid_lock: bool = True,
    log_file: Path | None = None,
    repo_dir: Path | str | None = None,
) -> CoordinationHTTPServer:
    store = SyncStore(db_path, case_insensitive=case_insensitive)
    try:
        return CoordinationHTTPServer(
            (host, port),
            store,
            token=token,
            admin_token=admin_token,
            allow_insecure_lan=allow_insecure_lan,
            allowed_hosts=allowed_hosts,
            pid_lock=pid_lock,
            log_file=log_file,
            repo_dir=repo_dir,
        )
    except Exception:
        store.close()
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="agsync-server",
        description="Run the agsync LAN Coordination HTTP Server (REST + Streamable HTTP /mcp).",
    )
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--db", default=str(default_db_path()))
    parser.add_argument("--token", default=os.environ.get("AGSYNC_TOKEN", ""))
    parser.add_argument("--token-file", default=os.environ.get("AGSYNC_TOKEN_FILE", ""))
    parser.add_argument("--admin-token", default=os.environ.get("AGSYNC_ADMIN_TOKEN", ""))
    parser.add_argument(
        "--auto-token",
        action="store_true",
        help="Auto-generate a Bearer token if none is configured.",
    )
    parser.add_argument(
        "--allow-insecure-lan",
        action="store_true",
        help="Explicitly allow binding non-loopback address without a Bearer token.",
    )
    parser.add_argument(
        "--log-file",
        default=str(default_data_dir() / "logs" / "agsync-server.log"),
        help="Rotating log file path.",
    )
    parser.add_argument(
        "--case-insensitive",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Force case-insensitive path matching (defaults to enabled on Windows).",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="Attach project repository to host for bundle sharing.",
    )
    parser.add_argument(
        "--discover",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Broadcast a UDP LAN discovery beacon while serving.",
    )
    parser.add_argument(
        "--discovery-port",
        type=int,
        default=DEFAULT_DISCOVERY_PORT,
        help="UDP port for LAN discovery beacons.",
    )
    args = parser.parse_args(argv)

    eff_token = (args.token or "").strip()
    if not eff_token and args.token_file:
        tf = Path(args.token_file).expanduser()
        if tf.is_file():
            eff_token = read_text_auto(tf).strip().splitlines()[0].strip()
    if not eff_token and args.auto_token:
        eff_token = secrets.token_urlsafe(18)

    try:
        srv = create_server(
            host=args.host,
            port=args.port,
            db_path=args.db,
            token=eff_token or None,
            admin_token=(args.admin_token or "").strip() or None,
            allow_insecure_lan=args.allow_insecure_lan,
            case_insensitive=args.case_insensitive,
            pid_lock=True,
            log_file=Path(args.log_file) if args.log_file else None,
            repo_dir=Path(args.repo) if args.repo else None,
        )
    except (ValueError, RuntimeError, OSError) as exc:
        try:
            sys.stderr.write(f"[agsync-server] ERROR: {exc}\n")
        except OSError:
            pass
        return 2

    actual_host, actual_port = srv.server_address[:2]
    beacon: DiscoveryBeacon | None = None
    if args.discover:
        beacon = DiscoveryBeacon(
            http_port=actual_port,
            discovery_port=args.discovery_port,
        )
        beacon.start()
    try:
        sys.stderr.write(
            f"[agsync-server] Listening on http://{actual_host}:{actual_port} "
            f"(db={args.db}, auth={'on' if srv.token else 'off'}, "
            f"discover={'on' if args.discover else 'off'}, "
            f"case_insensitive={srv.store.case_insensitive})\n"
        )
        sys.stderr.flush()
    except OSError:
        pass

    def _stop_handler(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _stop_handler)

    try:
        srv.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        try:
            sys.stderr.write("[agsync-server] Shutting down...\n")
        except OSError:
            pass
    finally:
        if beacon is not None:
            beacon.stop()
        srv.server_close()
        srv.store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
