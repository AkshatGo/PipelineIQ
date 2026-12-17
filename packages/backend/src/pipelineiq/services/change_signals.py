"""Change signals: turn a GitHub commit into the inputs the risk scorer needs."""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from typing import Any

# Paths whose changes carry deployment, security or supply-chain risk.
SENSITIVE_PATTERNS: tuple[str, ...] = (
    ".github/workflows/*",
    "Dockerfile",
    "*/Dockerfile",
    "docker-compose*.yml",
    "*/docker-compose*.yml",
    "*.tf",
    "*.tfvars",
    "k8s/*",
    "*/k8s/*",
    "helm/*",
    "*/helm/*",
    "*.env*",
    "*secret*",
    "*credential*",
    "*/auth/*",
    "*/security/*",
    "package.json",
    "*/package.json",
    "package-lock.json",
    "*/package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "requirements*.txt",
    "*/requirements*.txt",
    "pyproject.toml",
    "*/pyproject.toml",
    "poetry.lock",
    "go.mod",
    "go.sum",
    "Cargo.toml",
    "Cargo.lock",
    "pom.xml",
    "build.gradle*",
)


def is_sensitive_path(path: str) -> bool:
    """Return True if a changed file touches security, deployment or dependency config."""
    normalized = path.removeprefix("./").lower()
    return any(fnmatch.fnmatch(normalized, pattern.lower()) for pattern in SENSITIVE_PATTERNS)


@dataclass
class ChangeSignals:
    """Size and sensitivity of a change, derived from GitHub commit data."""

    files_changed: int = 0
    lines_changed: int = 0
    touches_sensitive_files: bool = False
    sensitive_files: list[str] = field(default_factory=list)
    parent_sha: str | None = None
    source: str = "unavailable"


def signals_from_commit(commit: dict[str, Any] | None) -> ChangeSignals:
    """Build change signals from a `GET /repos/{owner}/{repo}/commits/{sha}` response."""
    if not commit:
        return ChangeSignals()

    files = commit.get("files") or []
    stats = commit.get("stats") or {}
    lines = stats.get("total")
    if lines is None:
        lines = sum(int(f.get("additions", 0)) + int(f.get("deletions", 0)) for f in files)

    sensitive = [
        f["filename"] for f in files if f.get("filename") and is_sensitive_path(f["filename"])
    ]
    parents = commit.get("parents") or []
    parent_sha = parents[0].get("sha") if parents else None

    return ChangeSignals(
        files_changed=len(files),
        lines_changed=int(lines),
        touches_sensitive_files=bool(sensitive),
        sensitive_files=sensitive,
        parent_sha=parent_sha,
        source="github_commit",
    )
