"""Repository context shared by the diagnosis, risk and auto-fix stages."""

from __future__ import annotations

import base64
import re
from typing import Any

import structlog

from pipelineiq.github.github_app_client import GitHubAppClient

logger = structlog.get_logger()

SENSITIVE_PATH_PATTERNS = [
    r"(^|/)\.github/workflows/",
    r"(^|/)Dockerfile",
    r"docker-compose.*\.ya?ml$",
    r"\.tf$",
    r"(^|/)migrations?/",
    r"\.sql$",
    r"(^|/)(package(-lock)?\.json|yarn\.lock|pnpm-lock\.yaml)$",
    r"(^|/)(requirements.*\.txt|pyproject\.toml|poetry\.lock|Pipfile(\.lock)?)$",
    r"(^|/)(go\.(mod|sum)|Cargo\.(toml|lock)|Gemfile(\.lock)?)$",
    r"(^|/)(\.env|secrets?|credentials?)",
    r"(^|/)(auth|security)/",
]


def split_repository(full_name: str | None) -> tuple[str, str] | None:
    if not full_name or "/" not in full_name:
        return None
    owner, repo = full_name.split("/", 1)
    return owner, repo


async def fetch_commit_diff(
    client: GitHubAppClient,
    installation_id: int,
    owner: str,
    repo: str,
    head_sha: str,
) -> dict[str, Any] | None:
    """Diff the failing commit against its first parent.

    Returns None when the diff cannot be fetched; the caller degrades to a log-only view.
    """
    try:
        base_sha = await client.get_parent_sha(installation_id, owner, repo, head_sha)
        if not base_sha:
            return None
        return await client.get_compare(installation_id, owner, repo, base_sha, head_sha)
    except Exception as exc:
        logger.warning("commit_diff_unavailable", repo=f"{owner}/{repo}", error=str(exc))
        return None


def is_sensitive_path(path: str) -> bool:
    return any(re.search(pattern, path) for pattern in SENSITIVE_PATH_PATTERNS)


def diff_signals(diff_data: dict[str, Any] | None) -> dict[str, Any]:
    """Size and sensitivity signals for the risk stage."""
    files = (diff_data or {}).get("files") or []
    lines = sum(int(f.get("additions", 0)) + int(f.get("deletions", 0)) for f in files)
    return {
        "files_changed": len(files),
        "lines_changed": lines,
        "touches_sensitive_files": any(is_sensitive_path(f.get("filename", "")) for f in files),
    }


async def fetch_text_file(
    client: GitHubAppClient,
    installation_id: int,
    owner: str,
    repo: str,
    path: str,
    ref: str,
) -> str | None:
    try:
        result = await client.get_file_content(installation_id, owner, repo, path, ref)
    except Exception:
        return None
    if not result or result.get("encoding", "base64") != "base64" or "content" not in result:
        return None
    try:
        return base64.b64decode(result["content"]).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
