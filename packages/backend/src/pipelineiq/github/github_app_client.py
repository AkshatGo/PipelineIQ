"""GitHub App integration: installation tokens, API client, webhook handling."""

import io
import json
import time
import zipfile
from datetime import datetime, timedelta
from typing import Any

import httpx
import jwt as pyjwt
from cryptography.hazmat.primitives import serialization

from pipelineiq.auth.tokens import TokenKind, create_token, decode_token
from pipelineiq.config import Settings


class GitHubAppError(RuntimeError):
    pass


class InstallationTokenCache:
    """In-memory cache for GitHub App installation tokens with TTL."""

    def __init__(self) -> None:
        self._cache: dict[int, tuple[str, float]] = {}

    def get(self, installation_id: int) -> str | None:
        if installation_id in self._cache:
            token, expires_at = self._cache[installation_id]
            if time.time() < expires_at - 60:  # 60s buffer
                return token
            del self._cache[installation_id]
        return None

    def set(self, installation_id: int, token: str, expires_at: float) -> None:
        self._cache[installation_id] = (token, expires_at)


installation_token_cache = InstallationTokenCache()


def generate_jwt(app_id: str, private_key_pem: str) -> str:
    """Generate a GitHub App JWT for authentication."""
    now = int(time.time())
    payload = {
        "iat": now - 60,
        "exp": now + 600,
        "iss": app_id,
    }
    private_key = serialization.load_pem_private_key(private_key_pem.encode(), password=None)
    return pyjwt.encode(payload, private_key, algorithm="RS256")  # type: ignore[arg-type]


async def get_installation_token(
    installation_id: int,
    settings: Settings,
) -> str:
    """Get a valid installation access token, using cache or fetching new."""
    cached = installation_token_cache.get(installation_id)
    if cached:
        return cached

    app_jwt = generate_jwt(settings.GITHUB_APP_ID or "", settings.github_app_private_key_pem)
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(
            f"{settings.GITHUB_API_URL}/app/installations/{installation_id}/access_tokens",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {app_jwt}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
    if response.is_error:
        raise GitHubAppError(f"Failed to get installation token: {response.text}")

    data = response.json()
    token = data["token"]
    expires_at = time.time() + 3600
    raw_expiry = data.get("expires_at")
    if isinstance(raw_expiry, str):
        try:
            expires_at = datetime.fromisoformat(raw_expiry.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    installation_token_cache.set(installation_id, token, expires_at)
    return token  # type: ignore[no-any-return]


class GitHubAppClient:
    """Client for making authenticated GitHub API calls as a GitHub App installation."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def _get_headers(self, installation_id: int) -> dict[str, str]:
        token = await get_installation_token(installation_id, self.settings)
        return {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    async def get_repositories(
        self, installation_id: int, per_page: int = 100
    ) -> list[dict[str, Any]]:
        """List repositories accessible to the installation."""
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(
                f"{self.settings.GITHUB_API_URL}/installation/repositories",
                headers=await self._get_headers(installation_id),
                params={"per_page": per_page},
            )
        if response.is_error:
            raise GitHubAppError(f"Failed to list repositories: {response.text}")
        return response.json().get("repositories", [])  # type: ignore[no-any-return]

    async def get_workflow_run_logs(
        self, installation_id: int, owner: str, repo: str, run_id: int
    ) -> str:
        """Fetch workflow run logs as text.

        GitHub answers with a 302 redirect to a short-lived ZIP archive holding one text
        file per job step, so the redirect is followed and the archive is unpacked.
        """
        async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
            response = await client.get(
                f"{self.settings.GITHUB_API_URL}/repos/{owner}/{repo}/actions/runs/{run_id}/logs",
                headers=await self._get_headers(installation_id),
            )
        if response.is_error:
            raise GitHubAppError(f"Failed to fetch workflow logs: {response.status_code}")
        return extract_log_text(response.content)

    async def get_workflow_run(
        self, installation_id: int, owner: str, repo: str, run_id: int
    ) -> dict[str, Any]:
        """Get workflow run details."""
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(
                f"{self.settings.GITHUB_API_URL}/repos/{owner}/{repo}/actions/runs/{run_id}",
                headers=await self._get_headers(installation_id),
            )
        if response.is_error:
            raise GitHubAppError(f"Failed to get workflow run: {response.text}")
        return response.json()  # type: ignore[no-any-return]

    async def get_commit(
        self, installation_id: int, owner: str, repo: str, sha: str
    ) -> dict[str, Any]:
        """Get a commit by SHA."""
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(
                f"{self.settings.GITHUB_API_URL}/repos/{owner}/{repo}/git/commits/{sha}",
                headers=await self._get_headers(installation_id),
            )
        if response.is_error:
            raise GitHubAppError(f"Failed to get commit: {response.text}")
        return response.json()  # type: ignore[no-any-return]

    async def get_parent_sha(
        self, installation_id: int, owner: str, repo: str, sha: str
    ) -> str | None:
        """Return the first parent of a commit, or None for a root commit."""
        commit = await self.get_commit(installation_id, owner, repo, sha)
        parents = commit.get("parents") or []
        if not parents:
            return None
        parent_sha = parents[0].get("sha")
        return parent_sha if isinstance(parent_sha, str) else None

    async def get_compare(
        self, installation_id: int, owner: str, repo: str, base: str, head: str
    ) -> dict[str, Any]:
        """Get compare/diff between two commits."""
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(
                f"{self.settings.GITHUB_API_URL}/repos/{owner}/{repo}/compare/{base}...{head}",
                headers=await self._get_headers(installation_id),
            )
        if response.is_error:
            raise GitHubAppError(f"Failed to get compare: {response.text}")
        return response.json()  # type: ignore[no-any-return]

    async def get_tree(
        self, installation_id: int, owner: str, repo: str, tree_sha: str, recursive: bool = True
    ) -> dict[str, Any]:
        """Get a tree from the repository."""
        async with httpx.AsyncClient(timeout=15) as client:
            params = {"recursive": "1"} if recursive else {}
            response = await client.get(
                f"{self.settings.GITHUB_API_URL}/repos/{owner}/{repo}/git/trees/{tree_sha}",
                headers=await self._get_headers(installation_id),
                params=params,
            )
        if response.is_error:
            raise GitHubAppError(f"Failed to get tree: {response.text}")
        return response.json()  # type: ignore[no-any-return]

    async def create_pull_request(
        self,
        installation_id: int,
        owner: str,
        repo: str,
        title: str,
        body: str,
        head: str,
        base: str,
    ) -> dict[str, Any]:
        """Create a pull request."""
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                f"{self.settings.GITHUB_API_URL}/repos/{owner}/{repo}/pulls",
                headers=await self._get_headers(installation_id),
                json={
                    "title": title,
                    "body": body,
                    "head": head,
                    "base": base,
                },
            )
        if response.is_error:
            raise GitHubAppError(f"Failed to create PR: {response.text}")
        return response.json()  # type: ignore[no-any-return]

    async def create_ref(
        self, installation_id: int, owner: str, repo: str, ref: str, sha: str
    ) -> dict[str, Any]:
        """Create a git reference (branch)."""
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                f"{self.settings.GITHUB_API_URL}/repos/{owner}/{repo}/git/refs",
                headers=await self._get_headers(installation_id),
                json={"ref": f"refs/heads/{ref}", "sha": sha},
            )
        if response.is_error:
            raise GitHubAppError(f"Failed to create ref: {response.text}")
        return response.json()  # type: ignore[no-any-return]

    async def update_ref(
        self, installation_id: int, owner: str, repo: str, ref: str, sha: str, force: bool = True
    ) -> dict[str, Any]:
        """Update an existing git reference (branch)."""
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.patch(
                f"{self.settings.GITHUB_API_URL}/repos/{owner}/{repo}/git/refs/heads/{ref}",
                headers=await self._get_headers(installation_id),
                json={"sha": sha, "force": force},
            )
        if response.is_error:
            raise GitHubAppError(f"Failed to update ref: {response.text}")
        return response.json()  # type: ignore[no-any-return]

    async def create_commit(
        self,
        installation_id: int,
        owner: str,
        repo: str,
        message: str,
        tree_sha: str,
        parent_shas: list[str],
    ) -> dict[str, Any]:
        """Create a commit."""
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                f"{self.settings.GITHUB_API_URL}/repos/{owner}/{repo}/git/commits",
                headers=await self._get_headers(installation_id),
                json={
                    "message": message,
                    "tree": tree_sha,
                    "parents": parent_shas,
                },
            )
        if response.is_error:
            raise GitHubAppError(f"Failed to create commit: {response.text}")
        return response.json()  # type: ignore[no-any-return]

    async def create_tree(
        self,
        installation_id: int,
        owner: str,
        repo: str,
        tree: list[dict[str, Any]],
        base_tree: str | None = None,
    ) -> dict[str, Any]:
        """Create a tree."""
        async with httpx.AsyncClient(timeout=15) as client:
            payload: dict[str, Any] = {"tree": tree}
            if base_tree:
                payload["base_tree"] = base_tree
            response = await client.post(
                f"{self.settings.GITHUB_API_URL}/repos/{owner}/{repo}/git/trees",
                headers=await self._get_headers(installation_id),
                json=payload,
            )
        if response.is_error:
            raise GitHubAppError(f"Failed to create tree: {response.text}")
        return response.json()  # type: ignore[no-any-return]

    async def create_blob(
        self, installation_id: int, owner: str, repo: str, content: str, encoding: str = "utf-8"
    ) -> dict[str, Any]:
        """Create a blob."""
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                f"{self.settings.GITHUB_API_URL}/repos/{owner}/{repo}/git/blobs",
                headers=await self._get_headers(installation_id),
                json={"content": content, "encoding": encoding},
            )
        if response.is_error:
            raise GitHubAppError(f"Failed to create blob: {response.text}")
        return response.json()  # type: ignore[no-any-return]

    async def get_file_content(
        self, installation_id: int, owner: str, repo: str, path: str, ref: str
    ) -> dict[str, Any] | None:
        """Get file content."""
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(
                f"{self.settings.GITHUB_API_URL}/repos/{owner}/{repo}/contents/{path}",
                headers=await self._get_headers(installation_id),
                params={"ref": ref},
            )
        if response.status_code == 404:
            return None
        if response.is_error:
            raise GitHubAppError(f"Failed to get file content: {response.text}")
        return response.json()  # type: ignore[no-any-return]

    async def request_reviewers(
        self,
        installation_id: int,
        owner: str,
        repo: str,
        pr_number: int,
        reviewers: list[str],
    ) -> dict[str, Any]:
        """Request reviewers on a PR."""
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                f"{self.settings.GITHUB_API_URL}/repos/{owner}/{repo}/pulls/{pr_number}/requested_reviewers",
                headers=await self._get_headers(installation_id),
                json={"reviewers": reviewers},
            )
        if response.is_error:
            raise GitHubAppError(f"Failed to request reviewers: {response.text}")
        return response.json()  # type: ignore[no-any-return]

    async def merge_pull_request(
        self,
        installation_id: int,
        owner: str,
        repo: str,
        pr_number: int,
        merge_method: str = "squash",
    ) -> dict[str, Any]:
        """Merge a pull request."""
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.put(
                f"{self.settings.GITHUB_API_URL}/repos/{owner}/{repo}/pulls/{pr_number}/merge",
                headers=await self._get_headers(installation_id),
                json={"merge_method": merge_method},
            )
        if response.is_error:
            raise GitHubAppError(f"Failed to merge PR: {response.text}")
        return response.json()  # type: ignore[no-any-return]


MAX_LOG_BYTES = 2_000_000


def extract_log_text(content: bytes, max_bytes: int = MAX_LOG_BYTES) -> str:
    """Turn the GitHub logs payload (a ZIP archive, or plain text) into bounded text.

    Only the tail of the logs is kept when they exceed max_bytes, because the failing
    step is almost always at the end of a job.
    """
    if not content:
        return ""
    if not zipfile.is_zipfile(io.BytesIO(content)):
        text = content.decode("utf-8", errors="replace")
        return text[-max_bytes:]
    parts: list[str] = []
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        # Top-level files are whole-job logs that duplicate the per-step files.
        names = sorted(n for n in archive.namelist() if not n.endswith("/"))
        step_files = [n for n in names if "/" in n] or names
        for name in step_files:
            info = archive.getinfo(name)
            if info.file_size > max_bytes * 5:
                continue
            with archive.open(info) as handle:
                data = handle.read(max_bytes)
            parts.append(f"===== {name} =====\n" + data.decode("utf-8", errors="replace"))
    text = "\n".join(parts)
    return text[-max_bytes:]


async def get_installation_account(installation_id: int, settings: Settings) -> dict[str, Any]:
    """Look up which GitHub account an installation belongs to, authenticated as the app."""
    app_jwt = generate_jwt(settings.GITHUB_APP_ID or "", settings.github_app_private_key_pem)
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.get(
            f"{settings.GITHUB_API_URL}/app/installations/{installation_id}",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {app_jwt}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
    if response.is_error:
        raise GitHubAppError(f"Failed to look up installation: {response.status_code}")
    account = response.json().get("account") or {}
    return account if isinstance(account, dict) else {}


async def user_can_manage_installation(
    *,
    installation_id: int,
    user_github_id: int,
    user_access_token: str,
    settings: Settings,
) -> bool:
    """Decide whether the signed-in user owns, or administers, the installation's account.

    GitHub's install callback carries installation_id as a plain query parameter, so it
    must never be trusted on its own: anyone could paste another account's id and start
    receiving that account's CI logs.
    """
    account = await get_installation_account(installation_id, settings)
    account_type = account.get("type")
    if account_type == "User":
        return bool(account.get("id") == user_github_id)
    if account_type != "Organization" or not account.get("login"):
        return False
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.get(
            f"{settings.GITHUB_API_URL}/user/memberships/orgs/{account['login']}",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {user_access_token}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
    if response.status_code in (403, 404):
        return False
    if response.is_error:
        raise GitHubAppError(f"Failed to check org membership: {response.status_code}")
    membership = response.json()
    return bool(membership.get("state") == "active" and membership.get("role") == "admin")


def create_installation_state(workspace_id: str, user_id: str, settings: Settings) -> str:
    """Create a signed state token for GitHub App installation flow."""
    payload = {"workspace_id": workspace_id, "user_id": user_id}
    return create_token(
        subject=json.dumps(payload),
        kind=TokenKind.OAUTH_STATE,
        lifetime=timedelta(minutes=10),
        settings=settings,
    )


def parse_installation_state(state: str, settings: Settings) -> tuple[str, str]:
    """Parse and validate installation state token."""
    claims = decode_token(state, expected_kind=TokenKind.OAUTH_STATE, settings=settings)
    data = json.loads(claims.sub)
    return data["workspace_id"], data["user_id"]


