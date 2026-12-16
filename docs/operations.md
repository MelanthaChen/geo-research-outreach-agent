# Outreach V2 operations

See [local startup](../README.md), the [operator workflow](handoff/user-manual.md) and the [cross-service runbook](handoff/technical-maintenance-manual.md). This file identifies the application entry points and the local invariants a maintainer should check before changing them.

## Establish the version first

| Ref | What to check |
| --- | --- |
| [Rebuild c28826d](https://github.com/MelanthaChen/geo-research-outreach-agent/tree/c28826d6f63f338ce9579de951c62b87cf815883) | Source baseline for this handoff. FastAPI serves the dashboard and static files from one origin. |
| [Default main at 262f069](https://github.com/MelanthaChen/geo-research-outreach-agent/tree/262f0692ed25cd33dc04fea5fd3211a5aeb18594/.github/workflows) | Scheduled GitHub Actions are separate from the service source. Check the workflow revision and target independently. |
| [Recorded staging baseline e81eb42](https://github.com/MelanthaChen/geo-research-outreach-agent/tree/e81eb42c57cf609c808273ebf58c3d9c7aa9d73e) | Older dashboard entry point, not proof of V2. Confirm the running SHA and start command in Render before applying V2 procedures. |

The [blueprint](../render.yaml) builds with `pip install '.[gmail,cloud]'` and starts `python scripts/run_outreach_v2.py serve --host 0.0.0.0 --port $PORT`. Automatic deployment is disabled in this file. Dashboard overrides, service branch, secret bindings and database target require separate verification. An already-running V2 instance returns service `outreach-v2` and its configured commit at `GET /health`; this checks database connectivity, not Forms, Engine, email or scheduler progress. A cold start can initialize the database.

## Local configuration and access

[.env.example](../.env.example) lists settings consumed by the V2 application. Do not load the local example into Render. Use managed secrets; the blueprint alone does not configure the workers. Legacy AI personalization switches in the blueprint are not evidence that those retired stages still run.

- **Sign-in:** [auth.py](../src/outreach_v2/auth.py) checks active accounts or the configured bootstrap identity and Argon2id hash. [app.py](../src/outreach_v2/app.py) sets twelve-hour, strict same-site cookies. Mutation requests need the session CSRF value in `X-CSRF-Token` and a matching origin when supplied. For repeated 403s, refresh the session and confirm the exact HTTPS origin and role, not a looser security policy.
- **Additional users:** an ADMIN issues an invitation in Administration. Deliver the one-time token privately; it expires after 48 hours. The recipient redeems it by an approved secure client using `POST /api/admin/invites/accept` with `token` and a unique `password` of 12–1024 characters. This is not automatic email registration. Never log the request.
- **Data:** [db.py](../src/outreach_v2/db.py) reads `OUTREACH_V2_DATABASE_URL` before `OUTREACH_DATABASE_URL`. The hosted PostgreSQL schema is `outreach_v2`; SQLite maps that schema away. [migrate.py](../src/outreach_v2/migrate.py) is serialization support, not a migration CLI.

## Before a database-backed release

1. Identify the correct Neon project, branch and schema, capture a restorable backup and verify its recovery in isolation. Keep the previous service SHA and configuration. Never substitute the repository backup for a data backup.
2. Compare `schema_migrations` against `MIGRATIONS` in [db.py](../src/outreach_v2/db.py). Both `init` and `serve` apply pending migrations and may rebuild indexes and contact eligibility. Version 29 removes legacy structures, package-download events and completed generation detail. If legacy material is detected, stop until an independent archive is verified by the data owner. Do not set `OUTREACH_LEGACY_ARCHIVE_VERIFIED` just to get past startup.
3. For an approved release, follow the technical manual's deployment and restore procedures. Keep workers disabled until the running revision, backup and data checks agree. A code rollback cannot restore dropped rows. [Maintenance scripts](../scripts/) include targeted repair and destructive SQL tools, not routine setup steps.

## Workflow boundaries

| Operation | Authoritative implementation | Important constraint |
| --- | --- | --- |
| Candidate and contact review | [service.py](../src/outreach_v2/service.py), [contact discovery](../src/outreach_v2/contact_discovery.py) | Discovery and invitation eligibility are separate. A site or email on file does not establish authorization. Browser discovery is optional. |
| Invitations | [generation](../src/outreach_v2/invitation_generation.py), [runner](../src/outreach_v2/invitation_generation_runner.py), [package](../src/outreach_v2/package.py) | Preview before creation. Preserve the request key and sender. Review the exact package hash. Delayed generation is not permission to create a second batch. |
| Forms | [reader](../src/outreach_v2/integrations.py), [parser](../src/outreach_agent/google_forms_integration.py), [consent](../src/outreach_v2/consent.py) | Compare the current or legacy header set with the actual linked sheet. The current contract includes timestamp, invitation reference, research authorization, name, title and business email. The read identifiers in code are separate from prefill settings. |
| Research and reports | [worker.py](../src/outreach_v2/worker.py), [reporting.py](../src/outreach_agent/reporting.py) | Match the invitation, authorization and website before handing off. Keep the original job key for reconciliation. Approval binds to the active DOCX hash. Microsoft Graph acceptance is not a receipt. |

Use a service account with least-privilege read access to the response sheet and the required Forms resources. The reader requests Sheets read-only, Forms body read-only and Forms responses read-only. Do not grant broad Drive access. Changing the questionnaire mapping in Outreach does not edit or publish the form. An exact reference import or an ADMIN resolution **can immediately attempt research**.

## Worker triage

- **Invitation backlog:** verify the PostgreSQL target, `OUTREACH_INVITATION_GENERATION_ENABLED`, runner status, heartbeat and lease. The in-process poll defaults to 15 seconds (5–60 allowed). The internal generation endpoint accepts an empty JSON object; its bounded defaults are four chunks of 250. The separate main schedule requests work every five minutes. Neither path is proof of progress.
- **Consent or research stalled:** verified new Forms authorizations queue `business-v3-routine-v1`. The authenticated scheduler calls `POST /api/internal/worker-tick` with `{"mode":"business_queue","max_jobs":1}`; `OUTREACH_BUSINESS_WORKER_ENABLED=true` and PostgreSQL are required. GitHub cron must exist on the default branch to wake an idle Render service. The in-process poll and scheduler share the same database lock. Settings reports aggregate routine stages without exposing participant data. Response-only and exact-job endpoints are for exceptional diagnostics, not routine continuations.
- **Worker 401, 409 or 503:** compare the configured GitHub Actions target and worker-secret binding privately (the server requires a token of at least 32 characters). A held worker lock returns 409; wait and reconcile before retrying. Check PostgreSQL availability for 503. Distinguish the worker credential from the Engine handoff credential.
- **Old recovery paths:** historical screening automation, including the retained [Neon function](../neon/functions/outreachrecover/index.ts), targets a route not implemented by V2. Confirm ownership and external schedules before retiring anything. Never replay old recovery payloads against current data.
- **Report stalled:** distinguish the Research, Review and Delivery columns. Check the active document, its reviewer and hash, the current consent and the provider ledger. A controlled worker request cannot select DELIVERY. Resolve ambiguous provider results against the existing record before authorizing any further send.


## Routine research and review

A fresh, independently authorized invitation receives one stable consent-bound Engine key. Its existing checkpoints and cumulative provider budget govern the initial and optional research stages. Eligible extra intents, editorial candidates and matched tests are selected from the saved evidence, not a business allowlist. Unavailable sources, insufficient budget, uncertain provider outcomes and evidence rejection are recorded; they are never treated as positive or negative zeroes.

The Outreach queue saves the exact result, validates it, then persists the source and both immutable DOCX editions. A rendering interruption retries from the saved result without starting or re-running research. Incomplete evidence remains an internal draft. A completed case remains at administrator review; only the separate current business edition can be approved, and authorizing delivery is a separate action. Neither the routine worker nor scheduler dispatches mail.

Roll out Engine before Outreach, then verify the default-branch scheduler's invocation and aggregate Settings. For live acceptance, use only a fresh independently authorized invitation, verify one stable Engine job and both exact report editions, and stop at pending administrator review. Do not replay historical invitations or use a fixture in production.
