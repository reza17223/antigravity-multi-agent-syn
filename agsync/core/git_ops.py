"""Git repository, worktree common-dir, hooks path, and version helpers."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

_GIT_VERSION_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        check=False,
    )


def find_repo_root(start: Path) -> Path:
    """Walk upward logically (preserving junctions) to find .git or .agsync root."""
    cur = Path(os.path.abspath(os.path.normpath(str(start))))
    home = Path.home().resolve()
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            return candidate
        if candidate.resolve() != home and (candidate / ".agsync").exists():
            return candidate
    return cur


def git_toplevel(repo: Path) -> Path | None:
    proc = _run_git(["rev-parse", "--show-toplevel"], repo)
    if proc.returncode != 0:
        return None
    raw = proc.stdout.decode("utf-8", errors="replace").strip()
    if not raw:
        return None
    return Path(os.path.abspath(os.path.normpath(raw)))


def git_common_dir(repo: Path) -> Path:
    """Resolve git common-dir (shared across worktrees) using git rev-parse --git-common-dir."""
    proc = _run_git(["rev-parse", "--git-common-dir"], repo)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"'{repo}' is not a Git repository: {err or 'git rev-parse failed'}")
    raw = proc.stdout.decode("utf-8", errors="replace").strip()
    if not raw:
        raise RuntimeError(f"Unable to resolve --git-common-dir for '{repo}'")
    p = Path(raw)
    if not p.is_absolute():
        p = repo / p
    return Path(os.path.abspath(os.path.normpath(str(p))))


def git_hooks_dir(repo: Path) -> Path:
    """Resolve active git hooks directory (supports worktrees and core.hooksPath)."""
    proc = _run_git(["rev-parse", "--git-path", "hooks"], repo)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Unable to resolve git hooks path for '{repo}': {err}")
    raw = proc.stdout.decode("utf-8", errors="replace").strip()
    if not raw:
        return git_common_dir(repo) / "hooks"
    p = Path(raw)
    if not p.is_absolute():
        p = repo / p
    return Path(os.path.abspath(os.path.normpath(str(p))))


def git_exclude_file(repo: Path) -> Path:
    """Return <git-common-dir>/info/exclude path (correct for both main repos and worktrees)."""
    return git_common_dir(repo) / "info" / "exclude"


def git_staged_files(repo: Path) -> list[str]:
    proc = _run_git(
        [
            "diff",
            "--cached",
            "--name-only",
            "--no-renames",
            "--diff-filter=ACMRDT",
            "-z",
        ],
        repo,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git diff --cached failed: {err}")
    raw = proc.stdout.decode("utf-8", errors="replace")
    return [item for item in raw.split("\0") if item.strip()]


def is_path_tracked(repo: Path, rel_path: str) -> bool:
    proc = _run_git(["ls-files", "--error-unmatch", rel_path], repo)
    return proc.returncode == 0


def parse_git_version(version_output: str) -> tuple[int, int, int] | None:
    m = _GIT_VERSION_RE.search(version_output)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def detect_git_version() -> tuple[tuple[int, int, int] | None, str]:
    try:
        proc = subprocess.run(["git", "--version"], capture_output=True, text=True, check=False)
    except OSError as exc:
        return None, str(exc)
    out = (proc.stdout or proc.stderr or "").strip()
    if proc.returncode != 0:
        return None, out or f"exit {proc.returncode}"
    return parse_git_version(out), out


def ensure_git_identity(repo: Path, *, name: str = "agsync", email: str = "agent@agsync.local") -> None:
    """Ensure local git user.name and user.email are configured so commits never fail."""
    u_name = subprocess.run(["git", "config", "user.name"], cwd=str(repo), capture_output=True, text=True).stdout.strip()
    if not u_name:
        subprocess.run(["git", "config", "user.name", name], cwd=str(repo), capture_output=True)
    u_email = subprocess.run(["git", "config", "user.email"], cwd=str(repo), capture_output=True, text=True).stdout.strip()
    if not u_email:
        subprocess.run(["git", "config", "user.email", email], cwd=str(repo), capture_output=True)


def find_conflict_markers(repo: Path, rel_paths: list[str] | None = None) -> list[str]:
    """Return relative paths of changed text files containing unresolved Git conflict markers."""
    if rel_paths is None:
        st = subprocess.run(["git", "status", "--porcelain"], cwd=str(repo), capture_output=True, text=True)
        if st.returncode != 0:
            return []
        rel_paths = []
        for ln in st.stdout.splitlines():
            if len(ln) > 3:
                p = ln[3:].strip().strip('"')
                if " -> " in p:
                    p = p.split(" -> ", 1)[1].strip().strip('"')
                rel_paths.append(p)

    bad: list[str] = []
    markers = ("<<<<<<< ", ">>>>>>> ", "=======")
    for rel in rel_paths:
        fp = repo / rel
        if not fp.is_file():
            continue
        try:
            if fp.stat().st_size > 2 * 1024 * 1024:
                continue
            text = fp.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for line in text.splitlines():
            s = line.lstrip()
            if s.startswith("<<<<<<< ") or s.startswith(">>>>>>> ") or s.strip() == "=======":
                bad.append(rel)
                break
    return bad


def auto_snapshot_repo(
    repo: Path,
    *,
    message: str = "chore: auto-snapshot",
    author_name: str = "agsync",
    author_email: str = "agent@agsync.local",
) -> int:
    """Stage and commit uncommitted changes with --no-verify; returns number of changed entries committed."""
    if not (repo / ".git").exists():
        return 0
    st = subprocess.run(["git", "status", "--porcelain"], cwd=str(repo), capture_output=True, text=True)
    if st.returncode != 0:
        return 0
    changed = [ln for ln in st.stdout.splitlines() if ln.strip()]
    if not changed:
        return 0
    bad_files = find_conflict_markers(repo)
    if bad_files:
        raise RuntimeError(
            "Refusing auto-snapshot: unresolved Git conflict markers found in: "
            + ", ".join(bad_files[:10])
        )
    ensure_git_identity(repo, name=author_name, email=author_email)
    subprocess.run(["git", "add", "-A"], cwd=str(repo), capture_output=True)
    c_res = subprocess.run(
        ["git", "commit", "--no-verify", "-m", message],
        cwd=str(repo),
        capture_output=True,
        text=True,
    )
    return len(changed) if c_res.returncode == 0 else 0


def merge_git_ref(
    repo: Path,
    ref: str,
    *,
    commit_message: str = "chore: sync from peer",
) -> tuple[bool, str]:
    """Merge a fetched Git ref cleanly, handling unrelated histories and config conflicts without leaving MERGING state."""
    has_base = (
        subprocess.run(
            ["git", "merge-base", "HEAD", ref],
            cwd=str(repo),
            capture_output=True,
        ).returncode
        == 0
    )
    cmd = ["git", "merge", ref, "--allow-unrelated-histories"]
    if not has_base:
        cmd.extend(["-X", "theirs"])
    cmd.extend(["-m", commit_message])

    m_res = subprocess.run(cmd, cwd=str(repo), capture_output=True, text=True)
    if m_res.returncode == 0:
        return True, m_res.stdout.strip() or "Already up to date."

    st_chk = subprocess.run(["git", "status", "--porcelain"], cwd=str(repo), capture_output=True, text=True)
    c_lines = [ln.strip() for ln in st_chk.stdout.splitlines() if ln.strip()]
    if c_lines and all(
        ".gitignore" in ln or "AGENTS.md" in ln or ".gitkeep" in ln
        for ln in c_lines
        if ln.startswith(("UU", "AA", "DU", "UD"))
    ):
        for cfg_f in (".gitignore", "AGENTS.md", ".gitkeep"):
            subprocess.run(["git", "checkout", "--ours", cfg_f], cwd=str(repo), capture_output=True)
        subprocess.run(["git", "add", "-A"], cwd=str(repo), capture_output=True)
        subprocess.run(
            ["git", "commit", "--no-verify", "-m", f"{commit_message} (resolved config)"],
            cwd=str(repo),
            capture_output=True,
        )
        return True, "Merged cleanly (auto-resolved config conflict)."

    subprocess.run(["git", "merge", "--abort"], cwd=str(repo), capture_output=True)
    return False, m_res.stdout.strip() or m_res.stderr.strip() or "Merge conflict"


def merge_git_bundle(
    repo: Path,
    bundle_path: Path,
    *,
    target_branch_alias: str = "bundle-incoming",
    commit_message: str = "chore: sync from peer bundle",
) -> tuple[bool, str]:
    """Fetch the primary head from a git bundle and merge cleanly (auto-resolving config conflicts)."""
    heads_res = subprocess.run(
        ["git", "bundle", "list-heads", str(bundle_path)],
        cwd=str(repo),
        capture_output=True,
        text=True,
    )
    target_ref = "HEAD"
    if heads_res.returncode == 0 and heads_res.stdout.strip():
        refs = [ln.split()[-1].strip() for ln in heads_res.stdout.splitlines() if ln.strip()]
        for preferred in ("refs/heads/main", "refs/heads/master", "HEAD"):
            if preferred in refs:
                target_ref = preferred
                break
        else:
            target_ref = refs[0]

    f_res = subprocess.run(
        ["git", "fetch", str(bundle_path), f"{target_ref}:{target_branch_alias}", "--force"],
        cwd=str(repo),
        capture_output=True,
        text=True,
    )
    if f_res.returncode != 0:
        return False, f_res.stderr.strip() or f_res.stdout.strip() or "git fetch from bundle failed"

    return merge_git_ref(repo, target_branch_alias, commit_message=commit_message)
