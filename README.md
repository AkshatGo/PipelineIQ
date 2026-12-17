# PipelineIQ

**When a CI build fails, PipelineIQ reads the logs, finds the root cause, scores how risky a fix
would be, and opens a pull request with the fix — or stops and asks a human, depending on the risk.**

[Live demo](https://pipeline-iq-frontend-two.vercel.app) · [API docs (local)](http://localhost:8000/docs) · [Architecture decisions](./ARCHITECTURE_DECISIONS.md)

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![React](https://img.shields.io/badge/React_19-20232A?logo=react&logoColor=61DAFB)
![TypeScript](https://img.shields.io/badge/TypeScript-3178C6?logo=typescript&logoColor=white)
![MongoDB](https://img.shields.io/badge/MongoDB-47A248?logo=mongodb&logoColor=white)
![Tests](https://img.shields.io/badge/tests-147-brightgreen)

---

## The problem

A red CI build costs a developer 15–30 minutes: open the run, scroll thousands of log lines, find
the real error, match it against the diff, write the fix, push, wait. Most of those failures are
boring — a missing import, a broken test assertion, a dependency bump. PipelineIQ automates the
boring ones and refuses to touch the dangerous ones.

## How it works

```mermaid
flowchart LR
    GH[GitHub Actions<br/>workflow fails] -->|signed webhook| WH[Webhook receiver<br/>HMAC verify + dedupe]
    WH --> M[1 · Monitor<br/>fetch logs, classify error]
    M --> D[2 · Diagnose<br/>LLM: logs + git diff → root cause]
    D --> R[3 · Risk score<br/>deterministic 0–100]
    R -->|score < 30| AF[Auto-fix PR]
    R -->|30–59| AP[Fix proposed,<br/>needs approval]
    R -->|≥ 60| BL[Blocked:<br/>human only]
    AF --> PR[Pull request on GitHub]
    AP --> PR
```

Each failed run moves through four stages, and every stage's status, inputs and output are stored
so the dashboard can show exactly *why* PipelineIQ did what it did.

| Stage | What happens |
|---|---|
| **Monitor** | Pulls the run logs and classifies the failure (test, import, timeout, OOM, dependency, lint, container… 16 classes) and extracts an error signature for spotting repeats. |
| **Diagnose** | Sends the trimmed logs plus the commit diff to an LLM and gets back structured JSON: root cause, affected files, confidence. |
| **Risk** | A **deterministic, explainable** score — no LLM. Points for failed tests (+20), targeting `main` (+25), touching security/deploy/dependency files (+25), change size, file count, missing review, repeat failures. Every point comes with a human-readable reason. |
| **Auto-fix** | Generates a minimal patch, creates a branch, commits through the Git Data API and opens a PR describing the diagnosis — but only if the risk policy allows it. |

### Design choices I'm proud of

- **The LLM never decides whether to act.** Diagnosis and patch writing use an LLM; the decision to
  apply a fix comes from a deterministic risk score with fixed, auditable rules. You can always
  answer "why did it open this PR?"
- **Permission gates for AI agents.** Every agent has a permission level (`suggestion_only`,
  `apply_with_approval`, `auto_apply_safe`) and constraints enforced by an AI-safety service before
  any write happens.
- **Multi-provider LLM gateway with circuit breakers.** Each agent has its own primary and fallback
  provider (GitHub Models, Groq, OpenAI). A provider that keeps failing is tripped open and skipped
  instead of stalling the pipeline.
- **Webhooks done properly.** HMAC signature verification, idempotency on `X-GitHub-Delivery`, and
  event normalization, so a GitHub retry never runs the pipeline twice.
- **Security basics taken seriously.** GitHub OAuth with signed state, provider tokens encrypted at
  rest, HttpOnly cookie sessions, and an audit trail of every incident event.

## Tech stack

| Layer | Tools |
|---|---|
| Backend | Python 3.12, FastAPI, Pydantic, Beanie/MongoDB, optional Kafka (aiokafka) |
| AI | GitHub Models, Groq, OpenAI behind one gateway with fallback chains |
| Frontend | React 19, TypeScript, Vite, TanStack Query, Tailwind |
| Monorepo & CI | Turborepo, shared Python/TS contracts, GitHub Actions (ruff, mypy, pytest, eslint, build) |
| Infra | Docker Compose (MongoDB, Kafka), Vercel (frontend) |

## Try it

```bash
cp .env.example .env.local
make install
make infra-up      # MongoDB (+ optional Kafka) in Docker
make dev           # API on :8000, dashboard on :5173
```

Score a change without any setup beyond the API:

```bash
curl -X POST http://localhost:8000/api/risk/assess \
  -H 'Content-Type: application/json' \
  -d '{"signals":{"branch":"main","files_changed":3,"lines_changed":100,
       "touches_sensitive_files":false,"tests_failed":true,
       "has_required_review":false,"prior_similar_failures":0}}'
```

```json
{ "score": 58, "band": "medium", "action": "approval_required",
  "factors": [
    {"name": "failed_tests", "points": 20, "reason": "The pipeline contains failed tests."},
    {"name": "production_branch", "points": 25, "reason": "The change targets the protected 'main' branch."},
    {"name": "change_size", "points": 2, "reason": "The change modifies 100 lines."},
    {"name": "file_count", "points": 1, "reason": "The change spans 3 files."},
    {"name": "missing_review", "points": 10, "reason": "The change has no required review approval."}
  ] }
```

To process real failures, create a GitHub App, set `GITHUB_APP_WEBHOOK_SECRET`, and point its
webhook at `POST /api/github/webhooks`. Full steps: [DEVELOPER_SETUP_GUIDE.md](./DEVELOPER_SETUP_GUIDE.md).

## Project structure

```
packages/
├── backend/    FastAPI app — services/ holds each pipeline stage, the LLM gateway and AI safety
├── frontend/   React dashboard and landing page
└── shared/     Python + TypeScript contracts shared by both sides
```

## Status and roadmap

Working today: OAuth, GitHub App webhooks, the four-stage pipeline, risk scoring and policy,
LLM diagnosis and auto-fix PR creation, collaborative incident workspaces, audit log, 147 backend tests in CI.

Next:
- [ ] Feed real diff stats (files/lines changed, sensitive paths, review status) into the risk stage — it currently uses only branch and test-failure signals from the run
- [ ] Per-workspace risk profiles instead of the default thresholds
- [ ] Slack notifications and a feedback loop that learns from accepted/rejected fixes
- [ ] Prometheus metrics and OpenTelemetry traces

## What I learned building it

- Why you keep an LLM *out* of the decision path: deterministic scoring made every action
  explainable and testable, which the LLM version never was.
- Circuit breakers and fallback chains turn flaky third-party APIs into a reliable pipeline.
- Idempotent webhook handling matters more than it looks — GitHub retries deliveries.
- Writing ADRs before code ([15 of them](./ARCHITECTURE_DECISIONS.md)) made the rebuild much faster.

## Design docs

[Project plan](./PROJECT_RECREATION_PLAN.md) · [Architecture decisions](./ARCHITECTURE_DECISIONS.md) ·
[Implementation phases](./IMPLEMENTATION_PHASES.md) · [API spec](./API_SPEC.md) ·
[Data models](./DATA_MODELS.md) · [Testing strategy](./TESTING_STRATEGY.md) ·
[Security](./SECURITY_CONSIDERATIONS.md) · [Deployment](./DEPLOYMENT_GUIDE.md) ·
[Migration](./MIGRATION_GUIDE.md)

PipelineIQ began as a hackathon build (HackToFuture 4) and was rebuilt as a production-grade
monorepo.

---

Built by **Akshat Godika** — B.Tech CSE, NIIT University · [GitHub](https://github.com/AkshatGo)
