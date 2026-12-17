"""Regression tests for faults found in the production-readiness audit."""

import io
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from pipelineiq.github.github_app_client import extract_log_text
from pipelineiq.services.autofix_service import validate_fix_files
from pipelineiq.services.llm_gateway import AgentType, LLMGateway, LLMResponse, Provider
from pipelineiq.services.pipeline_runtime import PipelineRuntime, PipelineStage
from pipelineiq.services.repo_context import diff_signals


def _zip(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buffer.getvalue()


def test_logs_zip_is_unpacked_per_step() -> None:
    payload = _zip(
        {
            "build.txt": "whole job log (duplicate)",
            "build/1_Set up job.txt": "setting up",
            "build/2_Run tests.txt": "FAILED tests/test_x.py::test_y - AssertionError",
        }
    )
    text = extract_log_text(payload)
    assert "AssertionError" in text
    assert "whole job log" not in text


def test_plain_text_logs_keep_the_tail() -> None:
    text = extract_log_text(b"a" * 50 + b"ERROR at the end", max_bytes=20)
    assert text.endswith("ERROR at the end")


def test_fix_validation_rejects_hallucinated_and_unchanged_files() -> None:
    current = {"src/app.py": "x = 1\n", "src/util.py": "y = 2\n"}
    accepted, rejected, needs_approval = validate_fix_files(
        [
            {"path": "src/app.py", "new_content": "x = 2\n"},
            {"path": "src/util.py", "new_content": "y = 2\n"},
            {"path": "src/invented.py", "new_content": "boom"},
            "not a dict",
        ],
        current,
        "feature/x",
    )
    assert [f["path"] for f in accepted] == ["src/app.py"]
    assert accepted[0]["original_content"] == "x = 1\n"
    assert {r["path"] for r in rejected} == {"src/util.py", "src/invented.py"}
    assert needs_approval is False


def test_fix_on_protected_branch_or_workflow_needs_approval() -> None:
    current = {".github/workflows/ci.yml": "on: push\n"}
    accepted, _rejected, needs_approval = validate_fix_files(
        [{"path": ".github/workflows/ci.yml", "new_content": "on: [push]\n"}],
        current,
        "main",
    )
    assert len(accepted) == 1
    assert needs_approval is True


def test_diff_signals_flag_sensitive_files() -> None:
    signals = diff_signals(
        {
            "files": [
                {"filename": "src/app.py", "additions": 10, "deletions": 2},
                {"filename": "package-lock.json", "additions": 100, "deletions": 50},
            ]
        }
    )
    assert signals == {
        "files_changed": 2,
        "lines_changed": 162,
        "touches_sensitive_files": True,
    }


async def test_successful_runs_skip_every_stage() -> None:
    runtime = PipelineRuntime(SimpleNamespace(PIPELINE_MAX_CONCURRENCY=1))  # type: ignore[arg-type]
    run = MagicMock(conclusion="success", workspace_id="w", installation_id=1)
    run.save = AsyncMock()
    with patch("pipelineiq.services.pipeline_runtime.PipelineRun") as model:
        model.find_one = AsyncMock(return_value=run)
        runtime._run_stage = AsyncMock()  # type: ignore[method-assign]
        await runtime.process_event("d", "workflow_run", {}, {})
    runtime._run_stage.assert_not_called()
    assert run.diagnosis_status == "skipped"


async def test_stage_keeps_status_set_by_handler() -> None:
    runtime = PipelineRuntime(SimpleNamespace(PIPELINE_MAX_CONCURRENCY=1))  # type: ignore[arg-type]
    run = MagicMock(autofix_status="pending", delivery_id="d")
    run.save = AsyncMock()

    async def handler(pipeline_run: MagicMock, *_: object) -> None:
        pipeline_run.autofix_status = "awaiting_approval"

    stage = PipelineStage("autofix", handler, "autofix_status", "autofix_error")
    assert await runtime._run_stage(run, stage, 1) is True
    assert run.autofix_status == "awaiting_approval"


async def test_submit_requires_started_runtime() -> None:
    runtime = PipelineRuntime(SimpleNamespace(PIPELINE_MAX_CONCURRENCY=1))  # type: ignore[arg-type]
    assert runtime.submit("d") is None
    await runtime.start()
    runtime.process_event = AsyncMock()  # type: ignore[method-assign]
    task = runtime.submit("d")
    assert task is not None
    await task
    runtime.process_event.assert_awaited_once()
    await runtime.stop()


async def test_fallback_provider_gets_its_own_model() -> None:
    settings = SimpleNamespace(
        DIAGNOSIS_AGENT_PRIMARY_PROVIDER="groq",
        DIAGNOSIS_AGENT_PRIMARY_MODEL="llama-3.3-70b-versatile",
        DIAGNOSIS_AGENT_FALLBACK_PROVIDER="github_models",
        DIAGNOSIS_AGENT_FALLBACK_MODEL="openai/gpt-4o-mini",
    )
    gateway = LLMGateway(settings)  # type: ignore[arg-type]
    seen: list[tuple[Provider, str]] = []

    def provider_for(provider: Provider) -> MagicMock:
        mock = MagicMock()
        mock.get_default_model.return_value = "default"

        async def complete(request: object) -> LLMResponse:
            seen.append((provider, request.model))  # type: ignore[attr-defined]
            if provider is Provider.GROQ:
                from pipelineiq.services.llm_gateway import LLMProviderError

                raise LLMProviderError(provider, "down")
            return LLMResponse(content="{}", provider=provider, model=request.model)  # type: ignore[attr-defined]

        mock.complete = complete
        return mock

    gateway._get_provider = provider_for  # type: ignore[method-assign]
    await gateway.complete(AgentType.DIAGNOSIS, [{"role": "user", "content": "x"}])
    assert seen == [
        (Provider.GROQ, "llama-3.3-70b-versatile"),
        (Provider.GITHUB_MODELS, "openai/gpt-4o-mini"),
    ]
