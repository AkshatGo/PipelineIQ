"""Pipeline runtime: stage orchestration for processing GitHub webhook events."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import structlog

from pipelineiq.config import Settings
from pipelineiq.contracts import RiskProfile, RiskSignals
from pipelineiq.github.github_app_client import GitHubAppClient
from pipelineiq.models import PipelineRun, Workspace
from pipelineiq.services.autofix_service import (
    AutoFixPullRequestError,
    generate_autofix,
    open_fix_pull_request,
)
from pipelineiq.services.diagnosis import apply_diagnosis_to_pipeline_run, run_diagnosis
from pipelineiq.services.error_detection import detect_failure, extract_error_signature
from pipelineiq.services.repo_context import diff_signals, fetch_commit_diff, split_repository
from pipelineiq.services.risk import assess_risk

logger = structlog.get_logger()

# Only these conclusions are worth diagnosing; anything else (success, cancelled,
# skipped, neutral) would spend LLM tokens and GitHub API quota for nothing.
ACTIONABLE_CONCLUSIONS = {"failure", "timed_out"}
STAGE_STATUS_FIELDS = ("monitor_status", "diagnosis_status", "risk_status", "autofix_status")


@dataclass
class PipelineStage:
    """Represents a pipeline stage with its handler."""

    name: str
    handler: Callable[[PipelineRun, Settings, GitHubAppClient], Awaitable[None]]
    status_field: str
    error_field: str


class PipelineRuntime:
    """Orchestrates the pipeline stages for processing workflow runs."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.client = GitHubAppClient(settings)
        self._running = False
        self._shutdown_event = asyncio.Event()
        self._current_tasks: set[asyncio.Task[Any]] = set()
        self._semaphore = asyncio.Semaphore(settings_int(settings, "PIPELINE_MAX_CONCURRENCY", 4))

    async def start(self) -> None:
        """Start the pipeline runtime."""
        self._running = True
        self._shutdown_event.clear()
        logger.info("pipeline_runtime_started")

    async def stop(self) -> None:
        """Stop the pipeline runtime gracefully."""
        logger.info("pipeline_runtime_stopping")
        self._running = False
        self._shutdown_event.set()

        if self._current_tasks:
            logger.info("waiting_for_inflight_tasks", count=len(self._current_tasks))
            _done, pending = await asyncio.wait(
                self._current_tasks, timeout=30, return_when=asyncio.ALL_COMPLETED
            )
            if pending:
                logger.warning("tasks_did_not_complete_in_time", count=len(pending))
                for task in pending:
                    task.cancel()

    @asynccontextmanager
    async def lifespan(self) -> AsyncIterator[None]:
        """Context manager for lifespan management."""
        await self.start()
        try:
            yield
        finally:
            await self.stop()

    def submit(self, delivery_id: str) -> asyncio.Task[None] | None:
        """Process a stored delivery in the background so the webhook can answer at once.

        GitHub gives a webhook 10 seconds before it marks the delivery failed; log download
        and LLM calls take far longer, so they must never run inside the request.
        """
        if not self._running:
            logger.warning("pipeline_runtime_not_running", delivery_id=delivery_id)
            return None

        async def _run() -> None:
            async with self._semaphore:
                try:
                    await self.process_event(delivery_id, "workflow_run", {}, {})
                except Exception:
                    logger.exception("pipeline_processing_crashed", delivery_id=delivery_id)

        task = asyncio.create_task(_run())
        self._current_tasks.add(task)
        task.add_done_callback(self._current_tasks.discard)
        return task

    async def process_event(
        self,
        delivery_id: str,
        _event_type: str,
        _payload: dict[str, Any],
        _raw_payload: dict[str, Any],
    ) -> None:
        """Process a webhook event through the pipeline stages."""
        pipeline_run = await PipelineRun.find_one(PipelineRun.delivery_id == delivery_id)
        if not pipeline_run:
            logger.warning("pipeline_run_not_found", delivery_id=delivery_id)
            return

        if pipeline_run.workspace_id is None:
            logger.warning("pipeline_run_missing_workspace", delivery_id=delivery_id)
            return

        installation_id = pipeline_run.installation_id
        if not installation_id:
            logger.warning("pipeline_run_missing_installation", delivery_id=delivery_id)
            return

        if pipeline_run.conclusion not in ACTIONABLE_CONCLUSIONS:
            for status_field in STAGE_STATUS_FIELDS:
                setattr(pipeline_run, status_field, "skipped")
            pipeline_run.updated_at = datetime.now(UTC)
            await pipeline_run.save()
            logger.info(
                "pipeline_run_not_actionable",
                delivery_id=delivery_id,
                conclusion=pipeline_run.conclusion,
            )
            return

        for stage in self._get_stages():
            if self._shutdown_event.is_set():
                logger.info("pipeline_stopped_aborting", delivery_id=delivery_id)
                break
            ok = await self._run_stage(pipeline_run, stage, installation_id)
            if not ok and stage.name == "monitor":
                # Without logs every later stage would reason about nothing.
                break

    def _get_stages(self) -> list[PipelineStage]:
        """Get the ordered list of pipeline stages."""
        return [
            PipelineStage(
                name="monitor",
                handler=self._run_monitor,
                status_field="monitor_status",
                error_field="monitor_error",
            ),
            PipelineStage(
                name="diagnosis",
                handler=self._run_diagnosis,
                status_field="diagnosis_status",
                error_field="diagnosis_error",
            ),
            PipelineStage(
                name="risk",
                handler=self._run_risk,
                status_field="risk_status",
                error_field="risk_error",
            ),
            PipelineStage(
                name="autofix",
                handler=self._run_autofix,
                status_field="autofix_status",
                error_field="autofix_error",
            ),
        ]

    async def _run_stage(
        self,
        pipeline_run: PipelineRun,
        stage: PipelineStage,
        _installation_id: int,
    ) -> bool:
        """Run a single pipeline stage with error handling. Returns True on success."""
        setattr(pipeline_run, stage.status_field, "running")
        pipeline_run.updated_at = datetime.now(UTC)
        await pipeline_run.save()

        logger.info("stage_started", stage=stage.name, delivery_id=pipeline_run.delivery_id)

        try:
            await stage.handler(pipeline_run, self.settings, self.client)
        except Exception as exc:
            logger.exception("stage_failed", stage=stage.name, delivery_id=pipeline_run.delivery_id)
            setattr(pipeline_run, stage.status_field, "failed")
            setattr(pipeline_run, stage.error_field, str(exc)[:2000])
            pipeline_run.updated_at = datetime.now(UTC)
            await pipeline_run.save()
            return False

        # A handler may set a more precise outcome (for example awaiting_approval).
        if getattr(pipeline_run, stage.status_field) == "running":
            setattr(pipeline_run, stage.status_field, "completed")
        pipeline_run.updated_at = datetime.now(UTC)
        await pipeline_run.save()
        logger.info("stage_completed", stage=stage.name, delivery_id=pipeline_run.delivery_id)
        return True

    async def _run_monitor(
        self,
        pipeline_run: PipelineRun,
        _settings: Settings,
        client: GitHubAppClient,
    ) -> None:
        """Monitor stage: fetch logs and detect failures."""
        if not pipeline_run.run_id:
            pipeline_run.monitor_summary = "No workflow run ID"
            pipeline_run.health_status = "unknown"
            return

        parts = split_repository(pipeline_run.repository_full_name)
        if parts is None:
            raise ValueError("Missing repository_full_name")
        owner, repo = parts

        logs = await client.get_workflow_run_logs(
            installation_id=pipeline_run.installation_id or 0,
            owner=owner,
            repo=repo,
            run_id=pipeline_run.run_id,
        )

        health_status, summary, excerpts = detect_failure(logs)
        if health_status != "failed" and pipeline_run.conclusion in ACTIONABLE_CONCLUSIONS:
            # GitHub says it failed even if no pattern matched: trust GitHub.
            health_status = "failed"
            summary = f"Workflow concluded {pipeline_run.conclusion}; no known error pattern found"
            excerpts = excerpts or ([logs[-3000:]] if logs else [])

        pipeline_run.health_status = health_status
        pipeline_run.monitor_summary = summary
        pipeline_run.monitor_logs_excerpt = excerpts
        pipeline_run.error_summary = extract_error_signature("\n".join(excerpts))
        pipeline_run.monitor_report_json = {
            "health_status": health_status,
            "summary": summary,
            "excerpt_count": len(excerpts),
        }
        pipeline_run.monitor_model = "deterministic"
        pipeline_run.monitor_provider = "pipelineiq"

    async def _run_diagnosis(
        self,
        pipeline_run: PipelineRun,
        settings: Settings,
        client: GitHubAppClient,
    ) -> None:
        """Diagnosis stage: analyze failure with LLM."""
        result = await run_diagnosis(pipeline_run, settings, client)
        apply_diagnosis_to_pipeline_run(pipeline_run, result)

    async def _run_risk(
        self,
        pipeline_run: PipelineRun,
        _settings: Settings,
        client: GitHubAppClient,
    ) -> None:
        """Risk stage: score the failure from real change signals and the workspace policy."""
        profile = RiskProfile()
        workspace = await _load_workspace(pipeline_run)
        if workspace is not None:
            profile = workspace.risk_profile

        change = {"files_changed": 0, "lines_changed": 0, "touches_sensitive_files": False}
        parts = split_repository(pipeline_run.repository_full_name)
        if parts and pipeline_run.commit_sha and pipeline_run.installation_id:
            diff = await fetch_commit_diff(
                client, pipeline_run.installation_id, *parts, pipeline_run.commit_sha
            )
            change = diff_signals(diff)

        signals = {
            "branch": pipeline_run.branch or "unknown",
            **change,
            "tests_failed": pipeline_run.health_status == "failed",
            "has_required_review": False,
            "prior_similar_failures": await _count_similar_failures(pipeline_run),
        }

        assessment = assess_risk(RiskSignals(**signals), profile)

        pipeline_run.risk_score = assessment.score
        pipeline_run.risk_band = assessment.band.value
        pipeline_run.risk_report_json = {
            "score": assessment.score,
            "band": assessment.band.value,
            "action": assessment.action.value,
            "factors": [
                {"name": f.name, "points": f.points, "reason": f.reason} for f in assessment.factors
            ],
        }
        pipeline_run.risk_inputs_json = signals
        pipeline_run.risk_provider = "deterministic"
        pipeline_run.risk_model = "pipelineiq"
        pipeline_run.autofix_mode = assessment.action.value

    async def _run_autofix(
        self,
        pipeline_run: PipelineRun,
        settings: Settings,
        client: GitHubAppClient,
    ) -> None:
        """Auto-fix stage: propose a fix, then follow the risk policy for what happens next."""
        if pipeline_run.autofix_mode == "block_only":
            pipeline_run.autofix_status = "blocked"
            pipeline_run.autofix_report_json = {
                "summary": "Risk is above the workspace threshold; no automated fix attempted",
                "files": [],
            }
            return

        result = await generate_autofix(pipeline_run, settings, client)
        pipeline_run.autofix_report_json = {
            "summary": result.summary,
            "files": result.files,
            "rejected": result.rejected,
            "provider": result.provider,
            "model": result.model,
        }
        if not result.files:
            pipeline_run.autofix_status = "no_fix"
            return
        pipeline_run.autofix_execution_id = str(uuid.uuid4())

        if pipeline_run.autofix_mode == "auto_fix" and not result.requires_approval:
            try:
                pipeline_run.autofix_pr_url = await open_fix_pull_request(
                    pipeline_run, settings, client
                )
            except AutoFixPullRequestError as exc:
                pipeline_run.autofix_status = "failed"
                pipeline_run.autofix_error = str(exc)
                return
            pipeline_run.autofix_status = "pr_opened"
        else:
            pipeline_run.autofix_status = "awaiting_approval"


def settings_int(settings: Settings, name: str, default: int) -> int:
    value = getattr(settings, name, default)
    return value if isinstance(value, int) and value > 0 else default


async def _load_workspace(pipeline_run: PipelineRun) -> Workspace | None:
    try:
        return await Workspace.get(pipeline_run.workspace_id)
    except Exception:
        return None


async def _count_similar_failures(pipeline_run: PipelineRun) -> int:
    signature = getattr(pipeline_run, "error_summary", None)
    if not signature or signature == "unknown" or not pipeline_run.repository_full_name:
        return 0
    try:
        return int(
            await PipelineRun.find(
                PipelineRun.repository_full_name == pipeline_run.repository_full_name,
                PipelineRun.error_summary == signature,
                PipelineRun.id != pipeline_run.id,
            ).count()
        )
    except Exception:
        return 0


# Global runtime instance (one per process)
_pipeline_runtime: PipelineRuntime | None = None


def get_pipeline_runtime(settings: Settings) -> PipelineRuntime:
    """Get or create the global pipeline runtime instance."""
    global _pipeline_runtime
    if _pipeline_runtime is None:
        _pipeline_runtime = PipelineRuntime(settings)
    return _pipeline_runtime


async def process_pipeline_run_inline(
    delivery_id: str,
    settings: Settings,
) -> None:
    """Process a pipeline run to completion in the current task (used by tests and scripts)."""
    runtime = get_pipeline_runtime(settings)
    await runtime.process_event(delivery_id, "workflow_run", {}, {})
