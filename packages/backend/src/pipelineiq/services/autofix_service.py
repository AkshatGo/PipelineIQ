"""Auto-fix service: generates minimal patches and creates PRs."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from pipelineiq.config import Settings
from pipelineiq.github.github_app_client import GitHubAppClient, GitHubAppError
from pipelineiq.models import AutoFixExecution, AutoFixMemory, PipelineRun
from pipelineiq.services.ai_safety import AICapability, get_ai_safety_service
from pipelineiq.services.llm_gateway import AgentType, get_llm_gateway
from pipelineiq.services.repo_context import fetch_commit_diff, fetch_text_file, split_repository

AUTOFIX_SYSTEM_PROMPT = (
    "You are an expert software engineer. Generate a minimal, safe fix for the "
    "CI/CD failure described below.\n\n"
    "Constraints:\n"
    "- Modify at most 3 files, and only files whose current content is shown to you\n"
    "- Return the COMPLETE new content of each file you change, not a fragment\n"
    "- Make minimal changes - only fix the specific issue\n"
    "- Preserve existing code style and patterns\n"
    "- Add tests if the fix changes behavior\n"
    "- Do not refactor unrelated code\n\n"
    "Output must be valid JSON matching the schema below."
)


AUTOFIX_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "files": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "new_content": {"type": "string"},
                },
                "required": ["path", "new_content"],
            },
        },
    },
    "required": ["summary", "files"],
}


MAX_FIX_FILES = 3
MAX_CONTEXT_FILES = 5
MAX_CONTEXT_FILE_CHARS = 40_000


@dataclass
class AutoFixResult:
    """Result of auto-fix generation."""

    summary: str
    files: list[dict[str, str]]
    provider: str
    model: str
    raw_response: str
    requires_approval: bool = False
    rejected: list[dict[str, str]] = field(default_factory=list)


def build_autofix_prompt(
    error_type: str,
    possible_causes: list[str],
    diff_text: str,
    workflow_name: str,
    branch: str,
    suggested_fixes: list[str],
    file_contents: dict[str, str] | None = None,
    error_logs: str = "",
) -> list[dict[str, str]]:
    """Build the auto-fix prompt for the LLM."""
    files_block = "\n\n".join(
        f"--- {path} ---\n{content}" for path, content in (file_contents or {}).items()
    ) or "No file contents available."
    user_prompt = f"""Generate a minimal fix for this CI/CD failure:

**Workflow**: {workflow_name}
**Branch**: {branch}
**Error Type**: {error_type}

**Possible Causes**:
{chr(10).join(f"  - {c}" for c in possible_causes)}

**Suggested Fix Directions**:
{chr(10).join(f"  - {f}" for f in suggested_fixes)}

**Error Logs**:
```
{error_logs[:6000]}
```

**Git Diff (parent -> failing commit)**:
```
{diff_text[:12000]}
```

**Current content of the files you may change**:
{files_block[:60000]}

Provide the fix as JSON with "summary" and a "files" array of objects with
"path" and "new_content" (the complete new file)."""

    return [
        {"role": "system", "content": AUTOFIX_SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]


def format_diff_for_llm(diff_data: dict[str, Any] | None) -> str:
    """Format GitHub compare API response for LLM consumption."""
    if not diff_data:
        return "No diff data available."

    files = diff_data.get("files", [])
    if not files:
        return "No file changes in diff."

    parts = []
    for file in files[:10]:
        filename = file.get("filename", "unknown")
        status = file.get("status", "modified")
        patch = file.get("patch", "")
        parts.append(f"=== {filename} ({status}) ===")
        if patch:
            parts.append(patch[:3000])
        else:
            additions = file.get("additions", 0)
            deletions = file.get("deletions", 0)
            parts.append(f"  +{additions} -{deletions} (binary or large file)")

    return "\n".join(parts)


async def generate_autofix(
    pipeline_run: PipelineRun,
    settings: Settings,
    client: GitHubAppClient,
) -> AutoFixResult:
    """Generate an auto-fix patch using the LLM, then validate it before it is stored.

    The model only ever sees, and may only change, files that the failing commit touched,
    with their real current content. Its output is checked against that content and
    against the AI safety constraints, so a hallucinated or dangerous file never reaches
    a pull request.
    """
    gateway = get_llm_gateway(settings)

    diagnosis = pipeline_run.diagnosis_report_json or {}
    error_type = diagnosis.get("error_type", "Unknown")
    possible_causes = diagnosis.get("possible_causes", [])
    suggested_fixes = diagnosis.get("suggested_fixes", [])
    error_logs = "\n".join(pipeline_run.monitor_logs_excerpt or [])

    diff_text = "No diff available."
    file_contents: dict[str, str] = {}
    parts = split_repository(pipeline_run.repository_full_name)
    if parts and pipeline_run.commit_sha and pipeline_run.installation_id:
        owner, repo = parts
        diff_data = await fetch_commit_diff(
            client, pipeline_run.installation_id, owner, repo, pipeline_run.commit_sha
        )
        diff_text = format_diff_for_llm(diff_data)
        for changed in (diff_data or {}).get("files", []):
            if len(file_contents) >= MAX_CONTEXT_FILES:
                break
            path = changed.get("filename")
            if not path or changed.get("status") == "removed":
                continue
            content = await fetch_text_file(
                client, pipeline_run.installation_id, owner, repo, path, pipeline_run.commit_sha
            )
            if content is not None and len(content) <= MAX_CONTEXT_FILE_CHARS:
                file_contents[path] = content

    if not file_contents:
        return AutoFixResult(
            summary="No changed source files could be loaded, so no fix was proposed",
            files=[],
            provider="none",
            model="none",
            raw_response="",
        )

    messages = build_autofix_prompt(
        error_type=error_type,
        possible_causes=possible_causes,
        diff_text=diff_text,
        workflow_name=pipeline_run.workflow_name or "unknown",
        branch=pipeline_run.branch or "unknown",
        suggested_fixes=suggested_fixes,
        file_contents=file_contents,
        error_logs=error_logs,
    )

    response = await gateway.complete(
        agent=AgentType.AUTOFIX,
        messages=messages,
        temperature=0.1,
        response_format={"type": "json_object"},
    )

    try:
        data = json.loads(response.content)
    except json.JSONDecodeError:
        return AutoFixResult(
            summary="Failed to parse LLM response",
            files=[],
            provider=response.provider.value,
            model=response.model,
            raw_response=response.content,
        )
    if not isinstance(data, dict):
        data = {}

    files, rejected, requires_approval = validate_fix_files(
        data.get("files"), file_contents, pipeline_run.branch
    )
    return AutoFixResult(
        summary=str(data.get("summary") or "No summary provided"),
        files=files,
        provider=response.provider.value,
        model=response.model,
        raw_response=response.content,
        requires_approval=requires_approval,
        rejected=rejected,
    )


def validate_fix_files(
    proposed: Any,
    file_contents: dict[str, str],
    branch: str | None,
) -> tuple[list[dict[str, str]], list[dict[str, str]], bool]:
    """Keep only proposed changes that are safe to turn into a commit."""
    safety = get_ai_safety_service()
    accepted: list[dict[str, str]] = []
    rejected: list[dict[str, str]] = []
    requires_approval = False
    for item in proposed if isinstance(proposed, list) else []:
        if not isinstance(item, dict):
            continue
        path = item.get("path")
        new_content = item.get("new_content")
        if not isinstance(path, str) or not isinstance(new_content, str):
            rejected.append({"path": str(path), "reason": "malformed entry"})
            continue
        if path not in file_contents:
            rejected.append({"path": path, "reason": "file was not part of the failing change"})
            continue
        if not new_content.strip() or new_content == file_contents[path]:
            rejected.append({"path": path, "reason": "no effective change"})
            continue
        check = safety.check_safety("autofix", AICapability.WRITE_FILE, path, branch)
        if not check.allowed:
            rejected.append({"path": path, "reason": check.reason or "blocked by safety policy"})
            continue
        requires_approval = requires_approval or check.requires_approval
        if len(accepted) >= MAX_FIX_FILES:
            rejected.append({"path": path, "reason": "too many files in one fix"})
            continue
        accepted.append(
            {"path": path, "original_content": file_contents[path], "new_content": new_content}
        )
    return accepted, rejected, requires_approval


async def create_fix_branch(
    client: GitHubAppClient,
    installation_id: int,
    owner: str,
    repo: str,
    branch_name: str,
    base_sha: str,
) -> bool:
    """Create a new branch for the fix."""
    try:
        await client.create_ref(installation_id, owner, repo, branch_name, base_sha)
        return True
    except Exception:
        return False


async def apply_fix_files(
    client: GitHubAppClient,
    installation_id: int,
    owner: str,
    repo: str,
    files: list[dict[str, str]],
    branch: str,
    base_sha: str,
) -> str | None:
    """Apply fix files by creating blobs, trees, and commits."""
    try:
        # Get the base tree SHA from the base commit
        base_commit = await client.get_commit(installation_id, owner, repo, base_sha)
        base_tree_sha = base_commit.get("tree", {}).get("sha")
        if not base_tree_sha:
            raise GitHubAppError("Failed to get base tree SHA from commit")

        # Create blobs for each file
        file_entries = []
        for file in files:
            blob_result = await client.create_blob(
                installation_id, owner, repo, file["new_content"]
            )
            file_entries.append(
                {
                    "path": file["path"],
                    "mode": "100644",
                    "type": "blob",
                    "sha": blob_result["sha"],
                }
            )

        # Create new tree based on base tree (preserves all other files)
        tree_result = await client.create_tree(
            installation_id, owner, repo, file_entries, base_tree=base_tree_sha
        )
        tree_sha = tree_result["sha"]

        # Create commit
        commit_result = await client.create_commit(
            installation_id,
            owner,
            repo,
            f"PipelineIQ auto-fix: {files[0]['path'] if files else 'fix'}",
            tree_sha,
            [base_sha],
        )
        commit_sha = commit_result["sha"]

        # Always a brand-new branch: never force-move a ref that may hold someone's work.
        await client.create_ref(installation_id, owner, repo, branch, commit_sha)

        return commit_sha  # type: ignore[no-any-return]
    except Exception:
        return None


async def create_pull_request(
    client: GitHubAppClient,
    installation_id: int,
    owner: str,
    repo: str,
    title: str,
    body: str,
    head_branch: str,
    base_branch: str,
) -> dict[str, Any] | None:
    """Create a pull request for the fix."""
    try:
        return await client.create_pull_request(
            installation_id, owner, repo, title, body, head_branch, base_branch
        )
    except Exception:
        return None


def build_pr_body(
    pipeline_run: PipelineRun,
    result: AutoFixResult,
    execution_id: str,
) -> str:
    """Build the PR description body."""
    diagnosis = pipeline_run.diagnosis_report_json or {}
    _ = pipeline_run.risk_report_json or {}

    return f"""## PipelineIQ Auto-Fix

**Execution ID**: {execution_id}
**Workflow**: {pipeline_run.workflow_name}
**Branch**: {pipeline_run.branch}
**Commit**: {pipeline_run.commit_sha}

### Diagnosis
- **Error Type**: {diagnosis.get("error_type", "Unknown")}
- **Possible Causes**: {", ".join(diagnosis.get("possible_causes", [])) or "None identified"}

### Fix Summary
{result.summary}

### Files Changed
{chr(10).join(f"- `{f['path']}`" for f in result.files)}

### Risk Assessment
- **Score**: {pipeline_run.risk_score or "N/A"} ({pipeline_run.risk_band or "unknown"})
- **Action**: {pipeline_run.autofix_mode or "N/A"}

---
*This PR was generated automatically by PipelineIQ. Please review carefully before merging.*"""


class AutoFixPullRequestError(RuntimeError):
    pass


async def open_fix_pull_request(
    pipeline_run: PipelineRun,
    settings: Settings,
    client: GitHubAppClient,
) -> str:
    """Commit the stored, validated fix to a new branch and open a PR against the run's branch.

    The PR is never merged here: a human merges it after review.
    """
    report = pipeline_run.autofix_report_json or {}
    files = [
        f
        for f in report.get("files", [])
        if isinstance(f, dict) and f.get("path") and isinstance(f.get("new_content"), str)
    ]
    parts = split_repository(pipeline_run.repository_full_name)
    if not files or not parts or not pipeline_run.commit_sha or not pipeline_run.branch:
        raise AutoFixPullRequestError("This run has no applicable fix to open as a pull request")
    if not pipeline_run.installation_id:
        raise AutoFixPullRequestError("This run is not linked to a GitHub App installation")
    owner, repo = parts
    suffix = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    fix_branch = f"pipelineiq/fix-{pipeline_run.run_id or pipeline_run.commit_sha[:7]}-{suffix}"
    commit_sha = await apply_fix_files(
        client,
        pipeline_run.installation_id,
        owner,
        repo,
        files,
        fix_branch,
        pipeline_run.commit_sha,
    )
    if commit_sha is None:
        raise AutoFixPullRequestError("Could not commit the fix to a new branch")
    result = AutoFixResult(
        summary=str(report.get("summary", "")),
        files=files,
        provider=str(report.get("provider", "")),
        model=str(report.get("model", "")),
        raw_response="",
    )
    pr = await create_pull_request(
        client,
        pipeline_run.installation_id,
        owner,
        repo,
        f"PipelineIQ fix: {pipeline_run.workflow_name or 'CI failure'} on {pipeline_run.branch}",
        build_pr_body(pipeline_run, result, pipeline_run.autofix_execution_id or ""),
        fix_branch,
        pipeline_run.branch,
    )
    if not pr or not pr.get("html_url"):
        raise AutoFixPullRequestError("GitHub did not accept the pull request")
    return str(pr["html_url"])


async def check_memory_for_auto_merge(
    settings: Settings,
    pipeline_run: PipelineRun,
) -> bool:
    """Check if similar failures have been approved for auto-merge."""
    if not pipeline_run.repository_full_name:
        return False

    error_signature = pipeline_run.error_summary or ""
    if not error_signature and pipeline_run.monitor_logs_excerpt:
        error_signature = "\n".join(pipeline_run.monitor_logs_excerpt[:3])

    memory = await AutoFixMemory.find_one(
        AutoFixMemory.repository_full_name == pipeline_run.repository_full_name,
        AutoFixMemory.error_signature == error_signature,
        AutoFixMemory.approved_for_auto_merge,
    )
    return memory is not None


async def record_autofix_memory(
    pipeline_run: PipelineRun,
    execution: AutoFixExecution,
    approved: bool,
) -> None:
    """Record auto-fix outcome in memory."""
    if not pipeline_run.repository_full_name:
        return

    error_signature = pipeline_run.error_summary or ""
    if not error_signature and pipeline_run.monitor_logs_excerpt:
        error_signature = "\n".join(pipeline_run.monitor_logs_excerpt[:3])

    existing = await AutoFixMemory.find_one(
        AutoFixMemory.repository_full_name == pipeline_run.repository_full_name,
        AutoFixMemory.error_signature == error_signature,
    )

    if existing:
        existing.approved_for_auto_merge = approved
        note = f"Auto-merge {'approved' if approved else 'rejected'} "
        note += f"from execution {execution.id}"
        existing.note = note
        existing.updated_at = datetime.now(UTC)
        await existing.save()
    else:
        note = f"Auto-merge {'approved' if approved else 'rejected'} "
        note += f"from execution {execution.id}"
        await AutoFixMemory(
            workspace_id=pipeline_run.workspace_id,
            repository_full_name=pipeline_run.repository_full_name,
            error_signature=error_signature,
            memory_type="autofix_outcome",
            approved_for_auto_merge=approved,
            note=note,
        ).insert()
