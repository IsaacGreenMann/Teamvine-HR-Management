# Teamvine - Human Resources Management System

CS411 Project 2 — a microservices HRM platform with API gateway, Redis event bus,
role-based access, encrypted sensitive fields, pseudonymized analytics, and an
AI HR Copilot (Ollama with rule-based fallback).

## Project Structure

| Path         | Role                                                                                            |
| ------------ | ----------------------------------------------------------------------------------------------- |
| `shared/`    | JWT/auth helpers, Redis Streams event bus, HTTP client, rate limiter, circuit breaker           |
| `gateway/`   | Public entry (port 8080): login, JWT, RBAC, rate limiting, audit log, web UI, API proxy         |
| `core_hr/`   | Module 1 — employees, org structure, attendance, leave, payroll, benefits (port 5001)           |
| `talent/`    | Module 2 — recruitment, CV screening, onboarding, performance, training, succession (port 5002) |
| `analytics/` | Module 3 — KPIs, forecasting, attrition ML, skills, scenarios (port 5003)                       |
| `ai/`        | Module 4 — Copilot, workflows, surveys, recommendations (port 5004)                             |

Each service owns its own SQLite database. Only the gateway is exposed publicly.

## Prerequisites

- Docker & Docker Compose
- (Optional) [Ollama](https://ollama.com/) on the host for the AI Copilot LLM path  
  (`ollama pull tinyllama`). Without Ollama the Copilot still answers via rule-based fallback.

## Quick Start

```bash
cd teamvine
docker-compose up --build
```

Open **http://localhost:8080** and sign in.

Demo data (employees, requisitions, analytics facts, surveys, users) loads
automatically the first time each service starts with an empty database.

## Demo Accounts

| Username  | Password | Role      |
| --------- | -------- | --------- |
| admin     | admin123 | admin     |
| hr_user   | hr123    | hr        |
| manager1  | mgr123   | manager   |
| employee1 | emp123   | employee  |
| exec1     | exec123  | executive |

## Architecture (summary)

- **API-first**: every feature is a REST endpoint; the portal is one client.
- **Gateway-only entry**: port 8080 is published; internal services are not.
- **Internal service token**: `X-Internal-Token` required on inter-service calls.
- **Redis Streams**: async events (`employee.created`, `leave.requested`, …) with consumer groups.
- **Security**: bcrypt passwords, 8h JWT, 5-failure / 15-min lockout, sliding-window rate limit, hash-chained audit log.
- **Privacy**: Fernet encryption for national ID / salary / IBAN; analytics uses HMAC pseudonyms; groups &lt; 5 suppressed; AI recommendations require human approval.

## Running Tests

```bash
# From repo root (teamvine/), with PYTHONPATH set
set PYTHONPATH=%CD%   # Windows PowerShell: $env:PYTHONPATH = (Get-Location)

docker-compose exec gateway pytest -q
docker-compose exec core_hr pytest -q
docker-compose exec talent pytest -q
docker-compose exec analytics pytest -q
docker-compose exec ai pytest -q
```

Or locally (without Docker), from each service directory / with `PYTHONPATH` pointing at `teamvine/`:

```bash
pytest gateway/tests core_hr/tests talent/tests analytics/tests ai/tests -q
```

## Manual seed (local only)

```bash
python seed.py
```

## Key API routes (via gateway)

- Auth: `POST /api/auth/login`, `GET /api/auth/me`
- Core HR: `/api/employees`, `/api/departments`, `/api/leave/*`, `/api/payroll/*`, …
- Talent: `/api/requisitions`, `/api/candidates/:id/screen`, `/api/performance`, …
- Analytics: `/api/analytics/dashboard`, `/forecast`, `/attrition`, `/skills`, `/scenario`
- AI: `/api/copilot/ask`, `/api/workflows`, `/api/surveys`, `/api/recommendations`

## Team

- Amir Mousa Hasan Othman (22301544)
- Rasul Ibrahimzade (22201022)
- Ansar Myrzagerey (22201366)
