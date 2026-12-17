# Production readiness audit

Audit of the PipelineIQ monorepo (backend, frontend, deploy config), December 2026.
Each finding is marked **Fixed** or **Open**.

## Idea and design flaws

| # | Finding | Status |
|---|---------|--------|
| 1 | The pipeline ran diagnosis, risk and auto-fix on every completed workflow run, including successful and cancelled ones, spending LLM tokens and GitHub quota for nothing. | Fixed: only `failure` and `timed_out` runs are processed; the rest are marked `skipped`. |
| 2 | Auto-fix asked the model for whole new files while showing it only a diff, so its output would overwrite real files with invented content. | Fixed: the model gets the real content of the changed files, may only edit those, and every proposed file is validated (known path, real change, at most 3 files, safety policy). |
| 3 | The AI safety service (protected branches, workflows, migrations, infra files) existed but nothing called it. | Fixed: auto-fix output goes through it; matches force human approval. |
| 4 | Risk scoring used hard-coded zeros for change size and sensitivity and ignored the workspace's own thresholds. | Fixed: signals come from the real commit diff, the workspace `risk_profile`, and a count of prior failures with the same error signature. |
| 5 | "Approval required" was a dead end: nothing could approve a fix, and the PR-creation code was never called. | Fixed: approve/reject endpoints and buttons; approval opens a PR on a new branch. Nothing is ever merged automatically. |
| 6 | Kafka was advertised (`KAFKA_ENABLED`, `kafka_topic` in receipts) but nothing produced or consumed it; turning it on silently stopped all processing. | Fixed: processing is always in-process; the flag is ignored with a warning and readiness reports `not_implemented`. |
| 7 | Validation runs are created as `pending` and nothing ever executes them. | Open: the `ValidationService` that would dispatch GitHub Actions is not wired in. |
| 8 | Slack notifications and the token-based auto-fix report/feedback pages (`/autofix/report`, `/autofix/feedback`) have no backend. | Open. |
| 9 | Session tokens cannot be revoked server-side (logout only clears the cookie). | Open: add a token version or denylist on `User`. |

## Technical faults

| # | Finding | Status |
|---|---------|--------|
| 1 | The pipeline never ran: `PipelineRuntime.start()` was never called, so `process_event` aborted before the first stage. | Fixed: started and stopped in the app lifespan. |
| 2 | Webhooks ran the whole pipeline (log download + LLM calls) inside the request; GitHub times out after 10 s and redelivers. | Fixed: the webhook answers immediately and work runs as a bounded background task. |
| 3 | Workflow logs were never read: GitHub answers with a redirect to a ZIP, which was neither followed nor unzipped. | Fixed. |
| 4 | Diagnosis diffed a commit against itself (always empty). Auto-fix used an invalid fake SHA, so it always failed. | Fixed: both diff the failing commit against its parent. |
| 5 | LLM fallback reused the first provider's model name on the next provider, and the per-agent `*_MODEL` settings were ignored. GitHub Models needs namespaced ids. No request timeouts. | Fixed. |
| 6 | `monitor_error` and `autofix_report_json` were written but did not exist on the model, so a failing monitor stage crashed its own error handler. | Fixed. |
| 7 | A stage's precise outcome (for example `awaiting_approval`) was overwritten with `completed`. | Fixed. |
| 8 | Creating a collaborative workspace always crashed (`github_installation_id` does not exist on `PipelineRun`). | Fixed. |
| 9 | Opening a collaborative workspace fetched every file in the repository, one API call each. | Fixed: only the files the failing commit changed (max 50). |
| 10 | Audit incident timeline compared a workspace id with a user id, so it returned 403 to everyone. | Fixed. |
| 11 | Malformed ids returned 500. | Fixed: 404. |
| 12 | The fix branch was force-updated if it already existed. | Fixed: always a new, timestamped branch. |
| 13 | Frontend: no `<BrowserRouter>`, so the app crashed on load; every API call was sent to `/api/api/...`; the landing page was unreachable; any 401 (including the logged-out session check) cleared all local storage and redirected. | Fixed. |
| 14 | The dashboard called `/workspaces/{id}/pipeline-runs`, which did not exist. | Fixed. |
| 15 | CI was red: 12 failing tests, 54 lint errors, and `npm ci` failed on an out-of-date lockfile. | Fixed. |

## Security

| # | Finding | Status |
|---|---------|--------|
| 1 | The GitHub App install callback trusted the `installation_id` query parameter: anyone could link someone else's installation and receive their CI logs and push branches to their repos. | Fixed: the installation's account must be the user, or an org the user administers; one installation per workspace. |
| 2 | The WebSocket accepted session tokens in the URL and did not check `Origin` (cross-site WebSocket hijacking). | Fixed: cookie auth and an origin check. |
| 3 | A validation run could reference another workspace's version. | Fixed. |
| 4 | `ENCRYPTION_KEY` was documented as "32-char random key", which is not a valid Fernet key and crashes at first use. | Fixed: validated at startup with a generation command in the docs. |

## Deploy faults

| # | Finding | Status |
|---|---------|--------|
| 1 | The Dockerfile could not build: an editable install ran before the source was copied. | Fixed: wheel install into a venv, non-root, Python 3.12. |
| 2 | 4 uvicorn workers with in-process state (WebSocket rooms, circuit breakers, token cache, background tasks), and a hard-coded port that ignores Render's `$PORT`. | Fixed: 1 worker, `$PORT`, proxy headers. Scale with instances. |
| 3 | `/ready` returned 200 when the database was down. | Fixed: 503. |
| 4 | Vercel had no SPA fallback, so `/dashboard` and the OAuth return path 404'd on refresh. | Fixed, plus security and cache headers. |
| 5 | Production compose published MongoDB on the host, forced `COOKIE_SECURE=false`, never set `APP_ENV=production` or `ENCRYPTION_KEY`. | Fixed: uses `.env.production`, which is now git-ignored. |
| 6 | No deploy definition for the API host. | Fixed: `render.yaml` with `/ready` health check. |
| 7 | CI never built the container image. | Fixed: a job builds it and checks `/health`. |

## Still to do before real traffic

- Wire validation runs, or hide the button.
- Build the Slack and token-based report/feedback flow, or remove those pages.
- Move background processing to a durable queue if you run more than one API instance or
  need retries across restarts (in-flight runs are lost on deploy today).
- Add rate limiting on the public webhook and auth endpoints.
