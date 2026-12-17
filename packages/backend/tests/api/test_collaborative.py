"""API tests for collaborative workspaces, pipeline runs and the audit trail.

These run the real routes against an in-memory MongoDB, so ownership checks and queries
are exercised for real instead of being patched away.
"""

from unittest.mock import AsyncMock, patch

from beanie import PydanticObjectId

from pipelineiq.models import (
    CollaborativeWorkspace,
    DocumentVersion,
    PipelineRun,
    Workspace,
    WorkspaceDocument,
)

from .conftest import client_for, make_user


async def _workspace(owner_id: PydanticObjectId) -> Workspace:
    return await Workspace(name="ci", owner_id=owner_id).insert()


async def _run(workspace: Workspace, **fields: object) -> PipelineRun:
    data: dict[str, object] = {
        "workspace_id": workspace.id,
        "installation_id": None,
        "repository_full_name": "acme/app",
        "delivery_id": str(PydanticObjectId()),
        "event_type": "workflow_run",
        "branch": "feature/x",
        "commit_sha": "a" * 40,
        "conclusion": "failure",
    }
    data.update(fields)
    return await PipelineRun(**data).insert()  # type: ignore[arg-type]


async def _collab(owner_id: PydanticObjectId, run: PipelineRun) -> CollaborativeWorkspace:
    return await CollaborativeWorkspace(
        incident_id=run.id,
        workspace_id="ws-123",
        repository_full_name="acme/app",
        base_branch="main",
        head_branch="feature/x",
        head_sha="a" * 40,
        owner_id=owner_id,
        status="active",
    ).insert()


async def _document(collab: CollaborativeWorkspace, owner_id: PydanticObjectId) -> WorkspaceDocument:
    return await WorkspaceDocument(
        workspace_id=collab.id,
        path="src/main.py",
        language="python",
        content="print('hi')",
        original_content="print('hi')",
        last_modified_by=owner_id,
    ).insert()


async def test_requires_session(db: None) -> None:
    async with client_for(None) as client:
        response = await client.get("/api/collaborative/ws-123")
    assert response.status_code == 401


async def test_create_collaborative_workspace_for_own_run(db: None) -> None:
    user = await make_user()
    run = await _run(await _workspace(user.id))  # type: ignore[arg-type]
    async with client_for(user.id) as client:
        response = await client.post("/api/collaborative", json={"incident_id": str(run.id)})
        again = await client.post("/api/collaborative", json={"incident_id": str(run.id)})
    assert response.status_code == 201
    assert response.json()["status"] == "active"
    # Creating twice returns the same workspace instead of a duplicate.
    assert again.json()["workspace_id"] == response.json()["workspace_id"]


async def test_cannot_create_workspace_for_someone_elses_run(db: None) -> None:
    owner = await make_user("owner", 1)
    intruder = await make_user("intruder", 2)
    run = await _run(await _workspace(owner.id))  # type: ignore[arg-type]
    async with client_for(intruder.id) as client:
        response = await client.post("/api/collaborative", json={"incident_id": str(run.id)})
    assert response.status_code == 403


async def test_unknown_or_malformed_run_is_404(db: None) -> None:
    user = await make_user()
    async with client_for(user.id) as client:
        missing = await client.post(
            "/api/collaborative", json={"incident_id": str(PydanticObjectId())}
        )
        malformed = await client.post("/api/collaborative", json={"incident_id": "nope"})
    assert missing.status_code == 404
    assert malformed.status_code == 404


async def test_documents_versions_and_restore(db: None) -> None:
    user = await make_user()
    run = await _run(await _workspace(user.id))  # type: ignore[arg-type]
    collab = await _collab(user.id, run)  # type: ignore[arg-type]
    await _document(collab, user.id)  # type: ignore[arg-type]

    async with client_for(user.id) as client:
        listed = await client.get("/api/collaborative/ws-123/documents")
        checkpoint = await client.post(
            "/api/collaborative/ws-123/documents/src/main.py/checkpoint",
            json={"message": "first", "tags": ["initial"]},
        )
        updated = await client.patch(
            "/api/collaborative/ws-123/documents/src/main.py",
            json={"content": "print('bye')"},
        )
        versions = await client.get("/api/collaborative/ws-123/documents/src/main.py/versions")
        restored = await client.post(
            "/api/collaborative/ws-123/documents/src/main.py/restore",
            json={"version_id": checkpoint.json()["id"]},
        )

    assert [d["path"] for d in listed.json()] == ["src/main.py"]
    assert checkpoint.json()["version_number"] == 1
    assert updated.json()["content"] == "print('bye')"
    assert len(versions.json()) == 1
    assert restored.json()["content"] == "print('hi')"


async def test_other_users_cannot_read_documents(db: None) -> None:
    owner = await make_user("owner", 1)
    intruder = await make_user("intruder", 2)
    run = await _run(await _workspace(owner.id))  # type: ignore[arg-type]
    await _collab(owner.id, run)  # type: ignore[arg-type]
    async with client_for(intruder.id) as client:
        response = await client.get("/api/collaborative/ws-123/documents")
    assert response.status_code == 404


async def test_update_rejects_missing_content(db: None) -> None:
    user = await make_user()
    run = await _run(await _workspace(user.id))  # type: ignore[arg-type]
    collab = await _collab(user.id, run)  # type: ignore[arg-type]
    await _document(collab, user.id)  # type: ignore[arg-type]
    async with client_for(user.id) as client:
        response = await client.patch(
            "/api/collaborative/ws-123/documents/src/main.py", json={"content": None}
        )
    assert response.status_code == 400


async def test_validation_uses_latest_checkpoint_and_rejects_foreign_versions(db: None) -> None:
    user = await make_user()
    run = await _run(await _workspace(user.id))  # type: ignore[arg-type]
    collab = await _collab(user.id, run)  # type: ignore[arg-type]
    doc = await _document(collab, user.id)  # type: ignore[arg-type]
    version = await DocumentVersion(
        workspace_id=collab.id,
        document_id=doc.id,
        version_number=1,
        content_snapshot="x",
        author_id=user.id,
        author_type="human",
        message="v1",
    ).insert()

    async with client_for(user.id) as client:
        latest = await client.post("/api/collaborative/ws-123/validate", json={})
        foreign = await client.post(
            "/api/collaborative/ws-123/validate", json={"version_id": str(PydanticObjectId())}
        )
    assert latest.status_code == 201
    assert latest.json()["version_id"] == str(version.id)
    assert foreign.status_code == 404


async def test_pipeline_runs_are_listed_for_the_owner_only(db: None) -> None:
    owner = await make_user("owner", 1)
    intruder = await make_user("intruder", 2)
    workspace = await _workspace(owner.id)  # type: ignore[arg-type]
    run = await _run(workspace, raw_event={"huge": "payload"})

    async with client_for(owner.id) as client:
        listed = await client.get(f"/api/workspaces/{workspace.id}/pipeline-runs")
        one = await client.get(f"/api/workspaces/{workspace.id}/pipeline-runs/{run.id}")
    async with client_for(intruder.id) as client:
        denied = await client.get(f"/api/workspaces/{workspace.id}/pipeline-runs")

    assert listed.status_code == 200
    assert [r["id"] for r in listed.json()] == [str(run.id)]
    assert one.json()["raw_event"] == {}
    assert denied.status_code == 404


async def test_autofix_approval_opens_one_pr(db: None) -> None:
    user = await make_user()
    workspace = await _workspace(user.id)  # type: ignore[arg-type]
    run = await _run(workspace, autofix_status="awaiting_approval")
    url = f"/api/workspaces/{workspace.id}/pipeline-runs/{run.id}/autofix/approve"

    with patch(
        "pipelineiq.api.workspaces.open_fix_pull_request",
        new_callable=AsyncMock,
        return_value="https://github.com/acme/app/pull/7",
    ) as open_pr:
        async with client_for(user.id) as client:
            first = await client.post(url)
            second = await client.post(url)

    assert first.status_code == 200
    assert first.json()["autofix_status"] == "pr_opened"
    assert first.json()["autofix_pr_url"].endswith("/pull/7")
    assert second.status_code == 409
    open_pr.assert_awaited_once()


async def test_autofix_reject(db: None) -> None:
    user = await make_user()
    workspace = await _workspace(user.id)  # type: ignore[arg-type]
    run = await _run(workspace, autofix_status="awaiting_approval")
    async with client_for(user.id) as client:
        response = await client.post(
            f"/api/workspaces/{workspace.id}/pipeline-runs/{run.id}/autofix/reject"
        )
    assert response.json()["autofix_status"] == "rejected"


async def test_incident_timeline_checks_workspace_ownership(db: None) -> None:
    owner = await make_user("owner", 1)
    intruder = await make_user("intruder", 2)
    run = await _run(await _workspace(owner.id))  # type: ignore[arg-type]
    async with client_for(owner.id) as client:
        allowed = await client.get(f"/api/audit/incident/{run.id}")
    async with client_for(intruder.id) as client:
        denied = await client.get(f"/api/audit/incident/{run.id}")
    assert allowed.status_code == 200
    assert denied.status_code == 403
