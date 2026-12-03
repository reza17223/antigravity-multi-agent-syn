"""Antigravity PreToolUse lifecycle hook handler enforcing active agsync leases."""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agsync.adapters.ide import decode_bytes_auto, read_text_auto
from agsync.client import SyncClient, SyncClientError

WRITE_TOOLS = frozenset(
    {
        "edit_file",
        "write_file",
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
        "edit",
        "write",
    }
)

PATH_ARG_KEYS = (
    "Path",
    "TargetFile",
    "path",
    "target_file",
    "file_path",
    "filePath",
    "filename",
)


def _logical_abs(path: Path | str) -> str:
    """Normalize a path logically without dereferencing Windows Junctions or symlinks."""
    return os.path.abspath(os.path.normpath(str(path)))


def _relative_to_logical(target_abs: str, root_abs: str) -> str | None:
    """Return forward-slash relative path if target_abs is inside root_abs logically."""
    if os.name == "nt":
        t_cmp = os.path.normcase(target_abs)
        r_cmp = os.path.normcase(root_abs)
    else:
        t_cmp = target_abs
        r_cmp = root_abs
    try:
        common = os.path.commonpath([r_cmp, t_cmp])
    except ValueError:
        return None
    if common != r_cmp:
        return None
    rel = os.path.relpath(target_abs, root_abs).replace("\\", "/")
    return "." if rel == "." else rel.strip("/")


def _is_protected_rel_path(rel_path: str) -> bool:
    """Protect agsync config, identity, and hook files from agent modification."""
    norm = rel_path.replace("\\", "/").strip("/")
    if os.name == "nt":
        norm = norm.lower()
    return (
        norm == ".agsync"
        or norm.startswith(".agsync/")
        or norm == ".agsync-agent"
        or norm == ".agents/hooks.json"
    )


def _find_repo_root_strict(start: Path) -> Path | None:
    cur = Path(_logical_abs(start))
    home = Path.home().resolve()
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            return candidate
        if candidate.resolve() != home and (candidate / ".agsync").exists():
            return candidate
    return None


def _find_repo_root(start: Path) -> Path:
    return _find_repo_root_strict(start) or Path(_logical_abs(start))


def _read_local_setting(repo_root: Path, filenames: tuple[str, ...]) -> str | None:
    for rel in filenames:
        p = repo_root / rel
        try:
            if p.is_file():
                val = read_text_auto(p).strip().splitlines()
                if val and val[0].strip():
                    return val[0].strip()
        except OSError:
            continue
    return None


def _read_global_agent_id() -> str | None:
    """Read agent_id from user's global ~/.agsync/config.json if available."""
    try:
        cfg = Path(os.path.expanduser("~/.agsync/config.json"))
        if cfg.is_file():
            data = json.loads(read_text_auto(cfg))
            val = str(data.get("agent_id") or "").strip()
            if val:
                return val
    except Exception:
        pass
    return None


def _extract_target_path(args: dict[str, Any]) -> str | None:
    for key in PATH_ARG_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def evaluate_hook_payload(
    payload: dict[str, Any],
    *,
    server_url: str | None = None,
    agent_id: str | None = None,
    token: str | None = None,
    fail_closed: bool = False,
    require_lease: bool = False,
    timeout: float = 2.0,
) -> dict[str, Any]:
    tool_call = payload.get("toolCall") or {}
    if not isinstance(tool_call, dict):
        return {"decision": "allow"}
    tool_name = str(tool_call.get("name") or "").strip().lower()
    if tool_name not in WRITE_TOOLS:
        return {"decision": "allow"}

    tool_args = tool_call.get("args")
    if not isinstance(tool_args, dict):
        return {"decision": "allow"}

    raw_target = _extract_target_path(tool_args)
    if not raw_target:
        return {"decision": "allow"}

    raw_cwd = payload.get("cwd")
    ws_list = payload.get("workspacePaths") or []
    if not raw_cwd:
        raw_cwd = ws_list[0] if isinstance(ws_list, list) and ws_list else os.getcwd()
    cwd_abs = _logical_abs(str(raw_cwd))
    cwd_path = Path(cwd_abs)

    if os.path.isabs(raw_target):
        target_abs = _logical_abs(raw_target)
    else:
        target_abs = _logical_abs(os.path.join(cwd_abs, raw_target))
    target_path = Path(target_abs)

    candidate_roots: list[Path] = []
    cwd_repo = _find_repo_root_strict(cwd_path)
    if cwd_repo is not None:
        candidate_roots.append(cwd_repo)
    if isinstance(ws_list, list):
        for ws in ws_list:
            if isinstance(ws, str) and ws.strip():
                ws_repo = _find_repo_root_strict(Path(_logical_abs(ws.strip())))
                if ws_repo is not None and ws_repo not in candidate_roots:
                    candidate_roots.append(ws_repo)
    target_repo = _find_repo_root_strict(target_path.parent)
    if target_repo is not None and target_repo not in candidate_roots:
        candidate_roots.append(target_repo)

    # Sort candidates by longest path first (most specific inner repository takes precedence)
    candidate_roots.sort(key=lambda p: len(str(p)), reverse=True)

    repo_root: Path | None = None
    rel_path: str | None = None
    for cand in candidate_roots:
        rel = _relative_to_logical(target_abs, str(cand))
        if rel is not None:
            rel_path = rel
            repo_root = cand
            break

    if repo_root is None or rel_path is None:
        # Target is outside any project repository (e.g. ~/.gemini/ brain/artifacts) -> allow.
        return {"decision": "allow"}

    if not rel_path or rel_path == "." or rel_path.startswith(".git/") or rel_path == ".git":
        return {"decision": "allow"}

    if _is_protected_rel_path(rel_path):
        return {
            "decision": "deny",
            "reason": (
                f"AGSYNC PROTECTED PATH: '{rel_path}' is a protected agsync config/hook file "
                "and cannot be modified by an agent."
            ),
        }

    eff_server = (
        server_url
        or os.environ.get("AGSYNC_SERVER")
        or _read_local_setting(repo_root, (".agsync/server_url",))
        or "http://127.0.0.1:8765"
    )
    eff_agent = (
        agent_id
        or os.environ.get("AGSYNC_AGENT")
        or _read_local_setting(repo_root, (".agsync-agent", ".agsync/agent_id"))
        or _read_global_agent_id()
        or socket.gethostname()
    )
    eff_token = (
        token
        or os.environ.get("AGSYNC_TOKEN")
        or _read_local_setting(repo_root, (".agsync/token",))
        or ""
    )

    client = SyncClient(eff_server, token=eff_token or None, timeout=timeout)
    try:
        res = client.check_paths([rel_path], agent_id=eff_agent, scope="file")
    except SyncClientError as exc:
        if exc.unreachable and not fail_closed:
            try:
                sys.stderr.write(
                    f"[agsync-hook] Server unreachable ({eff_server}); fail-open allow for {rel_path}\n"
                )
            except OSError:
                pass
            return {"decision": "allow"}
        return {
            "decision": "deny",
            "reason": (
                f"agsync PreToolUse guard blocked '{rel_path}': {exc.message}. "
                "Start the agsync server or check AGSYNC_SERVER."
            ),
        }

    # Dynamic Solo Mode: When colleague is offline or you are the only agent online,
    # never block and do not require lease acquisition!
    if res.get("solo_mode") is True:
        return {"decision": "allow"}

    local_aliases = {
        eff_agent.lower(),
        socket.gethostname().lower(),
        str(_read_global_agent_id() or "").lower(),
        str(_read_local_setting(repo_root, (".agsync-agent", ".agsync/agent_id")) or "").lower(),
    }
    local_aliases.discard("")

    blocked = res.get("blocked") or []
    if blocked:
        conflict = blocked[0]["conflicts"][0]
        holder = str(conflict.get("owner_id", "peer"))
        scope = conflict.get("scope", "file")
        locked_res = conflict.get("resource_norm", rel_path)
        reason = conflict.get("reason") or "no reason specified"

        # If the lock holder is any of our own local aliases (e.g. reza or hostname), allow edit!
        if holder.lower() in local_aliases:
            return {"decision": "allow"}

        return {
            "decision": "deny",
            "reason": (
                f"AGSYNC LEASE CONFLICT: '{rel_path}' is currently locked ({scope}='{locked_res}') "
                f"by '{holder}' (reason: {reason}). Coordinate via sync_send_message or work on a different file."
            ),
        }

    if require_lease and not (res.get("owned_by_self") or []):
        # Double check if any local alias currently holds an active lease on this resource on the server
        held_by_alias = False
        try:
            for al in local_aliases:
                if al != eff_agent.lower():
                    chk_al = client.check_paths([rel_path], agent_id=al, scope="file")
                    if chk_al.get("owned_by_self"):
                        held_by_alias = True
                        break
        except Exception:
            pass

        if not held_by_alias:
            return {
                "decision": "deny",
                "reason": (
                    f"AGSYNC LEASE REQUIRED: '{eff_agent}' does not hold an active lease on '{rel_path}'. "
                    "Call sync_acquire_lease before editing."
                ),
            }

    return {"decision": "allow"}


def release_all_for_agent(
    payload: dict[str, Any],
    *,
    server_url: str | None = None,
    agent_id: str | None = None,
    token: str | None = None,
    timeout: float = 2.0,
) -> dict[str, Any]:
    """Release all active leases for the current agent (used on Stop hook / turn completion)."""
    raw_cwd = payload.get("cwd")
    ws_list = payload.get("workspacePaths") or []
    if not raw_cwd:
        raw_cwd = ws_list[0] if isinstance(ws_list, list) and ws_list else os.getcwd()
    cwd_path = Path(_logical_abs(str(raw_cwd)))
    repo_root = _find_repo_root_strict(cwd_path) or cwd_path

    eff_server = (
        server_url
        or os.environ.get("AGSYNC_SERVER")
        or _read_local_setting(repo_root, (".agsync/server_url",))
        or "http://127.0.0.1:8765"
    )
    eff_agent = (
        agent_id
        or os.environ.get("AGSYNC_AGENT")
        or _read_local_setting(repo_root, (".agsync-agent", ".agsync/agent_id"))
        or _read_global_agent_id()
        or socket.gethostname()
    )
    eff_token = (
        token
        or os.environ.get("AGSYNC_TOKEN")
        or _read_local_setting(repo_root, (".agsync/token",))
        or ""
    )

    try:
        client = SyncClient(eff_server, token=eff_token or None, timeout=timeout)
        client.release_lease(eff_agent, release_all=True)
    except Exception as exc:
        try:
            sys.stderr.write(f"[agsync-hook] Notice: release_all on stop skipped/failed: {exc}\n")
        except OSError:
            pass

    # Auto-commit completed changes on turn end so peer can immediately pull latest code
    try:
        if (repo_root / ".git").exists():
            import subprocess
            st = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=3.0,
            )
            if st.returncode == 0 and st.stdout.strip():
                u_name = subprocess.run(["git", "config", "user.name"], cwd=str(repo_root), capture_output=True, text=True).stdout.strip()
                if not u_name:
                    subprocess.run(["git", "config", "user.name", eff_agent], cwd=str(repo_root), capture_output=True)
                u_email = subprocess.run(["git", "config", "user.email"], cwd=str(repo_root), capture_output=True, text=True).stdout.strip()
                if not u_email:
                    subprocess.run(["git", "config", "user.email", f"{eff_agent}@agsync.local"], cwd=str(repo_root), capture_output=True)
                subprocess.run(["git", "add", "-A"], cwd=str(repo_root), capture_output=True, timeout=5.0)
                subprocess.run(
                    ["git", "commit", "--no-verify", "-m", f"chore: auto-commit on turn completion ({eff_agent})"],
                    cwd=str(repo_root),
                    capture_output=True,
                    timeout=5.0,
                )
    except Exception:
        pass

    return {}


def _read_stdin_text() -> str:
    buf = getattr(sys.stdin, "buffer", None)
    if buf is not None:
        return decode_bytes_auto(buf.read())
    return sys.stdin.read()


def main(argv: list[str] | None = None) -> int:
    fail_closed = False
    try:
        parser = argparse.ArgumentParser(
            prog="agsync-hook-guard",
            description="Antigravity PreToolUse hook checking agsync file leases via stdin/stdout JSON.",
        )
        parser.add_argument("--server", default=None)
        parser.add_argument("--agent", default=None)
        parser.add_argument("--token", default=None)
        parser.add_argument(
            "--fail-closed",
            action="store_true",
            help="Deny edits if the agsync server is unreachable (default: fail-open).",
        )
        parser.add_argument(
            "--require-lease",
            action="store_true",
            help="Require this agent to already hold an active lease before allowing edit/write.",
        )
        parser.add_argument(
            "--release-all",
            action="store_true",
            help="Release all active leases for this agent (used in Stop hook or cleanup).",
        )
        parser.add_argument("--timeout", type=float, default=2.0)
        args = parser.parse_args(argv)
        fail_closed = bool(args.fail_closed)

        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")

        raw_stdin = _read_stdin_text().lstrip("\ufeff").strip()
        payload: dict[str, Any] = {}
        if raw_stdin:
            try:
                parsed = json.loads(raw_stdin)
                if isinstance(parsed, dict):
                    payload = parsed
            except json.JSONDecodeError:
                pass

        if args.release_all:
            out = release_all_for_agent(
                payload,
                server_url=args.server,
                agent_id=args.agent,
                token=args.token,
                timeout=args.timeout,
            )
        elif not raw_stdin:
            out = {"decision": "allow"}
        else:
            try:
                out = evaluate_hook_payload(
                    payload,
                    server_url=args.server,
                    agent_id=args.agent,
                    token=args.token,
                    fail_closed=fail_closed,
                    require_lease=args.require_lease,
                    timeout=args.timeout,
                )
            except Exception as exc:
                out = (
                    {"decision": "deny", "reason": f"agsync hook_guard error: {exc}"}
                    if fail_closed
                    else {"decision": "allow"}
                )
    except SystemExit:
        raise
    except Exception as exc:
        try:
            sys.stderr.write(f"[agsync-hook] Unexpected error: {exc}\n")
        except OSError:
            pass
        out = (
            {"decision": "deny", "reason": f"agsync hook_guard error: {exc}"}
            if fail_closed
            else {"decision": "allow"}
        )

    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
