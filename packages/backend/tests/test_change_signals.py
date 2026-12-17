"""Tests for change signals and their use in the risk stage."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from pipelineiq.services.change_signals import is_sensitive_path, signals_from_commit
from pipelineiq.services.diagnosis import fetch_parent_sha
from pipelineiq.services.pipeline_runtime import PipelineRuntime, fetch_change_signals

COMMIT = {
    "sha": "head",
    "parents": [{"sha": "parent-sha"}],
    "stats": {"total": 260, "additions": 200, "deletions": 60},
    "files": [
        {"filename": "src/app/service.py", "additions": 120, "deletions": 30},
        {"filename": ".github/workflows/ci.yml", "additions": 5, "deletions": 5},
        {"filename": "requirements.txt", "additions": 1, "deletions": 1},
        {"filename": "tests/test_service.py", "additions": 74, "deletions": 24},
    ],
}


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/ci.yml",
        "Dockerfile",
        "services/api/Dockerfile",
        "package-lock.json",
        "packages/backend/pyproject.toml",
        "infra/main.tf",
        "src/auth/tokens.py",
        "config/.env.production",
    ],
)
def test_sensitive_paths(path: str) -> None:
    assert is_sensitive_path(path)


@pytest.mark.parametrize("path", ["src/app/service.py", "README.md", "tests/test_x.py", "docs/guide.md"])
def test_ordinary_paths(path: str) -> None:
    assert not is_sensitive_path(path)


def test_signals_from_commit() -> None:
    signals = signals_from_commit(COMMIT)
    assert signals.files_changed == 4
    assert signals.lines_changed == 260
    assert signals.touches_sensitive_files is True
    assert signals.sensitive_files == [".github/workflows/ci.yml", "requirements.txt"]
    assert signals.parent_sha == "parent-sha"
    assert signals.source == "github_commit"


def test_signals_from_commit_without_stats_sums_files() -> None:
    commit = {"files": [{"filename": "a.py", "additions": 3, "deletions": 2}]}
    assert signals_from_commit(commit).lines_changed == 5


def test_signals_from_missing_commit() -> None:
    signals = signals_from_commit(None)
    assert signals.files_changed == 0
    assert signals.touches_sensitive_files is False
    assert signals.source == "unavailable"


class _Run:
    def __init__(self, commit_sha: str | None = "head") -> None:
        self.delivery_id = "d-1"
        self.workspace_id = MagicMock()
        self.installation_id = 1
        self.repository_full_name = "owner/repo"
        self.commit_sha = commit_sha
        self.branch = "main"
        self.health_status = "failed"
        self.monitor_report_json: dict[str, Any] = {"error_signature": "AssertionError"}
        self.risk_score = None
        self.risk_band = None
        self.risk_report_json: dict[str, Any] = {}
        self.risk_inputs_json: dict[str, Any] = {}
        self.autofix_mode = None


class _Client:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail

    async def get_commit_details(self, *_args: Any) -> dict[str, Any]:
        if self.fail:
            raise RuntimeError("GitHub down")
        return COMMIT

    async def get_commit(self, *_args: Any) -> dict[str, Any]:
        return {"parents": [{"sha": "parent-sha"}]}


@pytest.mark.asyncio
async def test_fetch_change_signals_falls_back_on_error() -> None:
    signals = await fetch_change_signals(_Client(fail=True), _Run())  # type: ignore[arg-type]
    assert signals.source == "unavailable"
    assert signals.files_changed == 0


@pytest.mark.asyncio
async def test_fetch_change_signals_needs_commit_sha() -> None:
    signals = await fetch_change_signals(_Client(), _Run(commit_sha=None))  # type: ignore[arg-type]
    assert signals.source == "unavailable"


@pytest.mark.asyncio
async def test_risk_stage_uses_real_change_signals() -> None:
    runtime = PipelineRuntime(MagicMock(KAFKA_ENABLED=False))
    run = _Run()
    with patch(
        "pipelineiq.services.pipeline_runtime.count_prior_similar_failures",
        AsyncMock(return_value=3),
    ):
        await runtime._run_risk(run, MagicMock(), _Client())  # type: ignore[arg-type]

    inputs = run.risk_inputs_json
    assert inputs["files_changed"] == 4
    assert inputs["lines_changed"] == 260
    assert inputs["touches_sensitive_files"] is True
    assert inputs["prior_similar_failures"] == 3
    assert inputs["change_source"] == "github_commit"
    # failed tests 20 + main 25 + size 5 + files 1 + sensitive 25 + no review 10 + repeats 6 = 92
    assert run.risk_score == 92
    assert run.autofix_mode == "block_only"


@pytest.mark.asyncio
async def test_fetch_parent_sha() -> None:
    assert await fetch_parent_sha(_Client(), 1, "o", "r", "head") == "parent-sha"  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_fetch_parent_sha_handles_errors() -> None:
    client = MagicMock()
    client.get_commit = AsyncMock(side_effect=RuntimeError("boom"))
    assert await fetch_parent_sha(client, 1, "o", "r", "head") is None
