import { api } from "./client";
import type { WorkspaceResponse, WorkspaceCreate, WorkspaceUpdate, RepositoryResponse, WebhookEventResponse } from "@pipelineiq/shared";

export async function workspaceList(): Promise<WorkspaceResponse[]> {
  const response = await api.get<WorkspaceResponse[]>("/workspaces");
  return response.data;
}

export async function workspaceCreate(payload: WorkspaceCreate): Promise<WorkspaceResponse> {
  const response = await api.post<WorkspaceResponse>("/workspaces", payload);
  return response.data;
}

export async function workspaceGet(workspaceId: string): Promise<WorkspaceResponse> {
  const response = await api.get<WorkspaceResponse>(`/workspaces/${workspaceId}`);
  return response.data;
}

export async function workspaceUpdate(workspaceId: string, payload: WorkspaceUpdate): Promise<WorkspaceResponse> {
  const response = await api.patch<WorkspaceResponse>(`/workspaces/${workspaceId}`, payload);
  return response.data;
}

export async function workspaceDelete(workspaceId: string): Promise<{ detail: string }> {
  const response = await api.delete(`/workspaces/${workspaceId}`);
  return response.data;
}

export async function repositoryList(workspaceId: string): Promise<RepositoryResponse[]> {
  const response = await api.get<RepositoryResponse[]>(`/workspaces/${workspaceId}/repositories`);
  return response.data;
}

export async function repositoryCreate(workspaceId: string, payload: { github_repo_id: number; full_name: string; name: string; private: boolean; html_url: string; default_branch: string }): Promise<RepositoryResponse> {
  const response = await api.post<RepositoryResponse>(`/workspaces/${workspaceId}/repositories`, payload);
  return response.data;
}

export async function repositoryDelete(workspaceId: string, repoId: string): Promise<{ detail: string }> {
  const response = await api.delete(`/workspaces/${workspaceId}/repositories/${repoId}`);
  return response.data;
}

// The install endpoint answers with a redirect to github.com, so it must be a full-page
// navigation, never an XHR (a cross-origin redirect would fail CORS).
export function githubAppInstallUrl(workspaceId: string): string {
  return `${api.defaults.baseURL ?? "/api"}/workspaces/${workspaceId}/github/install`;
}

export async function githubAppDisconnect(workspaceId: string): Promise<{ detail: string }> {
  const response = await api.delete(`/workspaces/${workspaceId}/github/installation`);
  return response.data;
}

export async function webhookEvents(workspaceId: string, limit: number = 10): Promise<WebhookEventResponse[]> {
  const response = await api.get<WebhookEventResponse[]>(`/workspaces/${workspaceId}/github/events`, { params: { limit } });
  return response.data;
}