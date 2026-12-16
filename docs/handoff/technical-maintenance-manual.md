# GEO Research Platform - Technical and Maintenance Manual

## 1. Architecture and trust boundaries

Use this manual to maintain the integrated research workflow. The [User Manual](user-manual.md) covers the operator screens. The [Final Handoff Summary](final-handoff-summary.md) identifies decisions that remain with the project owner.

```mermaid
flowchart TD
  A[Research staff] --> B[Outreach V2 · Render]
  B --> C[(Outreach PostgreSQL)]
  B --> D[Word + Excel · Outlook]
  D --> E[Participant · Google Forms]
  E --> F[Forms API + response Sheet]
  F -->|Read only| B
  G[GitHub Actions] -.->|Controlled requests| B
  B -->|Authorized job| H[GEO Engine API · Render]
  I[Engine UI · Vercel] --> H
  H --> J[(Engine PostgreSQL)]
  H --> K[Website · Exa · OpenAI]
  H -->|Persisted result| B
  B --> L[DOCX review]
  L -.->|Approved version only| M[Microsoft Graph]
```

**How to read the diagram.** Outreach owns contact eligibility, invitations, consent evidence, the work queue and report versions. Staff send invitations in Outlook. The participant responds in Google Forms. A successful import can queue work, but it does not authorize an unrestricted provider run. Engine owns property records, audits, retrieval, comparisons and result evidence. Outreach retrieves those results for a separate report and approval process. Worker and delivery paths need a compatible caller and explicit configuration.

| Component | Where to investigate |
| --- | --- |
| Outreach | FastAPI serves the static browser app and API. Start in `src/outreach_v2/app.py`, then `service.py`, `consent.py` and `worker.py`. |
| Engine | Vite, React and TypeScript frontend; FastAPI, SQLAlchemy and Alembic backend. Follow `backend/main.py` into `app/api/v1/integration_routes.py` and `app/integration/`. |
| Interface | Authenticated HTTPS, not cross-database joins. Follow the same invitation key from Outreach to Engine, then the result ID to the approved report hash. |

**Research boundary.** This workflow evaluates website evidence. It does not change a participant’s site, publish content, or measure actual rankings on third-party search products. Engine’s separate publishing, retrieval-agent and training tools are not prerequisites for Outreach.

## 2. Identify the running version first

The handoff is based on two integration branches, not either repository’s default branch. These are source snapshots as of 16 December 2026. They are not attestations of the code running on Render.

| Service | Reviewed source | Deployment evidence |
| --- | --- | --- |
| [Outreach](https://github.com/MelanthaChen/geo-research-outreach-agent) | `codex/outreach-platform-rebuild` at [c28826d](https://github.com/MelanthaChen/geo-research-outreach-agent/commit/c28826d6f63f338ce9579de951c62b87cf815883) | [GitHub deployments](https://github.com/MelanthaChen/geo-research-outreach-agent/deployments) show a staging success on 10 December at [e81eb42](https://github.com/MelanthaChen/geo-research-outreach-agent/commit/e81eb42c57cf609c808273ebf58c3d9c7aa9d73e). No production record established. |
| [Engine](https://github.com/MelanthaChen/geo-engine) | `codex/outreach-durable-research` at [a979383](https://github.com/MelanthaChen/geo-engine/commit/a9793831dbe90952f3b9a3643ec4e00acb2c5bc6) | [GitHub deployments](https://github.com/MelanthaChen/geo-engine/deployments) show a Vercel preview on 9 December at this revision. The latest recorded Vercel Production success was [e503f4d](https://github.com/MelanthaChen/geo-engine/commit/e503f4d4de7e3c4fc61d5e4bf0e65d8a3abad6c5) on 22 October. Neither proves the API revision. |

**Why the distinction matters.** The recorded Outreach staging revision on `codex/neon-render-outreach-deployment` starts `scripts/phase5b_dashboard.py` and lacks the V2 package. Do not apply V2 maintenance steps to that legacy process. An owner may have deployed a different commit directly in Render.

1. In [Render](https://dashboard.render.com/), inspect each web service’s linked repository, branch, last successful deploy SHA, start command and active domain. Compare the complete SHA, not just the branch label.
2. In [Vercel](https://vercel.com/dashboard), verify the production alias, git revision and API base of the assigned frontend deployment. Do not distribute a preview link as a stable address.
3. Match both database destinations and the Actions target to the intended environment before enabling any worker. A staging label does not guarantee synthetic records.
4. After an approved startup, inspect `GET /health`. Outreach V2 reports `service: outreach-v2`, checks database connectivity and returns `RENDER_GIT_COMMIT` or `local`. Engine reports health, not its release SHA or provider readiness.

The [recorded Outreach staging site](https://geo-research-outreach-staging.onrender.com) and [documented Engine API](https://geo-engine.onrender.com) are references, not verified production sign-in links. Engine’s API root serves a demo, not the research frontend.

## 3. Recreate an isolated development environment

For the repository-specific launchers and configuration templates see the README in each handoff checkout. The reviewed source baselines are linked in Section 2. Use separate checkouts of the reviewed sources or the corresponding `geo-handoff-2026-12` branches. Start each block from the named repository root in a new shell. Use a clean environment with no cloud credentials, live connection strings, background runners or production configuration files.

### Outreach V2

Use Python 3.12 or newer and uv. This example creates an empty disposable SQLite store for UI inspection. It cannot validate the PostgreSQL worker locks. Choose a fresh directory and never reuse an operational file.

```bash
uv sync --frozen --extra dev --extra gmail --extra cloud
mkdir -p data
export OUTREACH_V2_DATABASE_URL=sqlite:///data/outreach_v2.db
export OUTREACH_COOKIE_SECURE=false
export OUTREACH_ADMIN_EMAIL=admin@example.invalid
keydir="$(mktemp -d)"
.venv/bin/python scripts/init_admin_password.py --output "$keydir/admin-password-hash"
export OUTREACH_ADMIN_PASSWORD_HASH="$(cat "$keydir/admin-password-hash")"
.venv/bin/python scripts/run_outreach_v2.py serve --host 127.0.0.1 --port 8020
```

Choose a private local password of at least 14 characters. Securely remove the temporary hash file after use. Open `http://127.0.0.1:8020` and sign in with the local administrator. Keep the database out of Git. Never disable secure cookies on a shared host. The `serve` command initializes the schema before accepting connections. Do not use `tick` as a smoke test.

### Engine API and separate frontend

From Engine, create a virtual environment, install the pinned backend requirements and set `DATABASE_URL` to a **new, empty, local PostgreSQL database** in your private shell. Verify its destination before running the migration below. Use the psycopg2-compatible SQLAlchemy dialect. A nonfunctional placeholder satisfies the required model setting for UI-only work.

```bash
cd backend
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
export APP_ENV=development OPENAI_API_KEY=disabled-for-local-ui
: "${DATABASE_URL:?Set a disposable local PostgreSQL connection first}"
alembic upgrade head
uvicorn main:app --host 127.0.0.1 --port 8000
```

In a separate terminal, use Node.js 22.12 or newer with the committed lockfile:

```bash
cd frontend
npm ci
VITE_API_BASE_URL=http://127.0.0.1:8000 npm run dev
```

Open the Vite address, normally `http://127.0.0.1:5173`. The API initializes model tables and seeds a default property at import. No local provider, website crawl, mail or research run is necessary to inspect navigation.

## 4. Configuration and access controls

Set server secrets in the service’s private environment, never in Git or frontend builds. Use separate credentials for each environment. Engine reads `backend/.env` outside production; the Outreach runner reads its process environment. A variable listed in a blueprint is not proof that the deployed app consumes it.

### Engine and Vercel

| Variable or group | Purpose and constraint |
| --- | --- |
| `APP_ENV`, `DATABASE_URL`, `OPENAI_API_KEY` | Select runtime, Engine database and model client. Production rejects a loopback database. |
| `DEMO_TARGET_URL`, `FRONTEND_ORIGINS`, `BACKEND_URL` | Required production settings beyond the supplied Render blueprint: a public HTTPS demo target, comma-separated approved UI origins, and the deployed API base. CORS is not authentication. |
| `VITE_API_BASE_URL` | Public API origin in the Vercel build for `frontend/`. Never put tokens here. Rebuild the frontend after an approved origin change. |
| `SEARCH_PROVIDER`, `EXA_API_KEY` | The durable Outreach path uses Exa. General Engine settings also support `BRAVE_SEARCH_API_KEY` or `GOOGLE_SEARCH_API_KEY` plus `GOOGLE_SEARCH_ENGINE_ID`; these are not substitutes on the budgeted path. |
| `GEO_ENGINE_INTEGRATION_STORE` | Legacy adapter files; blueprint points to `/var/data/integration`. This disk does not replace the durable PostgreSQL tables. |
| `GEO_OUTREACH_RESEARCH_JOB_ALLOWLIST` | Engine advancement permission. Prefer one approved key. Multiple ordinary keys fail this gate; the wildcard broadly authorizes eligible submissions and is not a safe default. |
| `GEO_OUTREACH_RECOVERY_SEARCH_ALLOWLIST` | Separate, exact-job exception for reconciled retrieval recovery. Keep empty outside an approved recovery. |

### Shared trust

Set the same confidential `GEO_ENGINE_HANDOFF_TOKEN` on both backends. Outreach calls the HTTPS origin in `GEO_ENGINE_API_URL`. The two services independently read `GEO_OUTREACH_RESEARCH_ENABLED`; a local queue entry is not sufficient authorization.

The reviewed Engine API checks the service credential on durable endpoints. It does **not** establish a general staff login for every Engine screen. Confirm the institution’s access controls for both UI and API before sharing access. Do not reuse an Outreach password or give operators a service token.

## 5. Outreach environment and identities

The V2 app serves its own UI and API from the same origin. Use the following settings in Render, or private process variables in an isolated development shell.

| Area | Names and purpose |
| --- | --- |
| Database | `OUTREACH_V2_DATABASE_URL` takes precedence over `OUTREACH_DATABASE_URL`. Confirm the destination before startup. `OUTREACH_LEGACY_ARCHIVE_VERIFIED` attests to an independently verified backup, not a routine startup option. |
| Administrator | `OUTREACH_ADMIN_EMAIL` and `OUTREACH_ADMIN_PASSWORD_HASH` supply the fallback account and Argon2 hash. Set both explicitly. Prefer named accounts from `admin_users`. |
| Sessions | `OUTREACH_PUBLIC_ORIGIN` identifies the approved browser origin; keep `OUTREACH_COOKIE_SECURE` on for HTTPS. Sessions last 12 hours; authenticated changes require the current CSRF token and an allowed origin. |
| Invitation sender | `OUTREACH_INVITATION_SENDER`, `OUTREACH_INVITATION_SENDER_NAME` and `OUTREACH_VERIFIED_INVITATION_SENDERS` control listed identities and verification labels, not Outlook send-as rights. |
| Message identity | `OUTREACH_RESEARCHER_NAME`, `OUTREACH_UNIVERSITY_AFFILIATION` and `OUTREACH_REPLY_TO` supply template context. Confirm the active saved template and sender before each campaign. |
| Questionnaire | `GEO_RESEARCH_FORM_URL` and `GEO_RESEARCH_FORM_ENTRY_ID` support the questionnaire configuration. Verify the saved version and invitation-reference field separately from the response reader. |
| Google reader | `GEO_RESEARCH_SERVICE_ACCOUNT_JSON_B64` or a private file at `GOOGLE_APPLICATION_CREDENTIALS`. The encoded value takes precedence. `GEO_RESEARCH_SHEETS_RANGE` defaults to `Form Responses 1!A:Z`. |
| Report | `OUTREACH_REPORT_TEMPLATE` overrides the Word template. Delivery requires `OUTREACH_REPORT_DELIVERY_ENABLED`, `OUTREACH_REPORT_SENDER` and the Graph application described below. |

**Roles.** An ADMIN manages users and sensitive settings. ADMIN or OPERATOR creates batches and records manual sends. ADMIN or APPROVER approves batches and reviews reports. The signed-in role does not confer Google, Graph, provider, database or hosting privileges.

**Microsoft Graph.** `OUTREACH_GRAPH_TENANT_ID`, `OUTREACH_GRAPH_CLIENT_ID` and `OUTREACH_GRAPH_CLIENT_SECRET` identify an app-only client. Require institution-approved, mailbox-scoped Mail.ReadWrite and Mail.Send access to reconcile, draft and send reports. The Graph client does not send invitation merges.

## 6. Data, consent and migration boundaries

### Follow one authorized invitation

1. In the Outreach PostgreSQL schema `outreach_v2`, trace the candidate, contact, suppression state, batch and invitation. The eligibility projection is a working index, not evidence of consent. Keep request keys, selection snapshots and sending groups intact.
2. Confirm the active questionnaire and linked response Sheet. The reader in `integrations.py` uses Forms metadata, Forms responses and the Sheet with read-only scopes. The actual Form and spreadsheet IDs come from `src/outreach_agent/google_forms_integration.py`. Changing only a visible questionnaire URL does not redirect ingestion.
3. Preserve the invitation reference and timestamps. The code checks explicit research authorization, role or authority, business email, named respondent, website match and prior responses. An accepted invitation or valid contact alone does not qualify.
4. Automatic identity evidence may match the invited address or the business domain. It is not proof of mailbox ownership or a verified Google login. Missing identity, mismatched scope, conflicting responses, decline or withdrawal must not be overridden to clear the queue.
5. An authorized submission can create a `jobs` row with stage `RESEARCH`, status `QUEUED` and a stable invitation key. Check `submissions`, `events` and `worker_runs` before scheduling any retry. Administrative resolution inside Outreach alone does not satisfy every Engine identity gate.

### Migrations are release operations

**Outreach.** `scripts/run_outreach_v2.py init` and `serve` invoke `Database.initialize()` in `src/outreach_v2/db.py`. The reviewed migration list ends at 29. Inspect `outreach_v2.schema_migrations` and the online index steps. Do not infer success solely from the largest version number. Migration 29 removes legacy data. Obtain and verify the external archive before setting the verification flag. If uncertain, stop before starting the app.

**Engine.** From `backend/`, compare `alembic current` with `alembic heads` against the intended database. Revision `20261027_0029` adds `outreach_research_jobs` and `outreach_research_records` alongside property, audit and experiment tables. It refuses automatic downgrade. Follow the backup procedure before any approved `alembic upgrade head`. Neither platform’s migration number describes the other database.

Do not edit consent, status, ledger or migration rows to force a retry. Treat both stores, integration files, report blobs, downloads and provider logs as restricted research data.

## 7. Job contract and execution

Outreach’s `integrations.Engine` client calls Engine at `/api/v1/integration` with bearer authorization. The durable API exposes `outreach-durable/v1`. The profile uses `geo-company-profile/v1`; integration records follow `geo-research-integration/v1`. Keep Engine’s repository-level `schemas/geo-research-integration/v1/` accessible to its backend.

| Method and path below the prefix | Contract |
| --- | --- |
| `GET /outreach-capabilities` | Check durable support and configuration flags. Credential presence is not a connectivity test. |
| `GET /outreach-jobs/{key}` | Reconcile existing state first. On 404, confirm durable capability before treating the job as absent. |
| `POST /outreach-jobs` | Submit the authorized profile with an `Idempotency-Key`. A different payload under an existing key is rejected, not merged. |
| `POST /outreach-advance/{key}` | Attempts a bounded step. Can crawl a website, call paid providers and write results. Never use for a health check. |
| `GET /research-results/{profile_id}` | Supply `source_profile_version` to obtain the corresponding saved export, not another version of that business. |

**Stable identity.** The candidate ID becomes `profile_id`; the original invitation ID becomes `profile_version`. The key is `outreach-v2:` followed by the invitation ID. The profile includes the invited business, recipient and consent evidence. Never paste that payload into tickets or public logs.

**Engine path.** A job and website lock protect against overlapping PostgreSQL work. Engine maps the property and may reuse a completed audit for the same host within 30 days. Otherwise this path attempts a bounded audit of up to ten pages without browser fallback. It picks the first evidence-backed opportunity by ID. Missing evidence can block work.

**Experiment.** For the reviewed budgeted route, Engine uses Exa retrieval and the configured OpenAI path for `gpt-6-luna`. It compares one frozen query under the original and one proposed strategy. Completion requires persisted responses and real model-run evidence. Review the sources, query, experiment and limitations; the resulting scores do not establish broader ranking gains.

## 8. Automation and recovery

Inspect [Outreach Actions](https://github.com/MelanthaChen/geo-research-outreach-agent/actions) and the [default-branch workflows](https://github.com/MelanthaChen/geo-research-outreach-agent/tree/262f0692ed25cd33dc04fea5fd3211a5aeb18594/.github/workflows) separately from the web application. The reviewed Engine branch has no GitHub Actions scheduler for this pipeline. A running API does not mean a worker will advance the queue.

| Trigger in Outreach main | Target and limitation |
| --- | --- |
| Invitation generation, every five minutes | `/api/internal/invitation-generation-tick` handles bounded work only when enabled. A disabled response is not generation progress. |
| Consent and research, minutes 07, 22, 37 and 52 UTC | Sends only `max_jobs: 1` to `/api/internal/worker-tick`. The reviewed V2 endpoint requires a selector; the generic body is incompatible. |
| Personalization recovery, minutes 02, 07, 12 and every five minutes thereafter | Targets `/api/internal/personalization-batch-tick`, absent from this V2 app. Confirm the intended service rather than restoring obsolete code. |
| Manual workflows | Verify the selected revision and payload. The exact-run workflow separates response ingestion from a single job stage. Manual dispatch can cause writes and charges. |

### Controlled execution

The Actions secrets `OUTREACH_STAGING_URL` and `OUTREACH_WORKER_TOKEN` must point to the intended HTTPS service and match the server credential. V2 requires a bearer token of at least 32 characters and PostgreSQL locking. Keep participant references and job identifiers out of public Actions inputs and logs.

- **Ingest:** one response ID or invitation reference with `max_jobs: 0`. This can record consent and queue research. It does not run the experiment.
- **Run:** matching job ID and idempotency key, `max_jobs: 1` and one stage, `RESEARCH` or `REPORT`. Report regeneration is a separate exact-report operation. This endpoint does not select delivery.
- **Do not substitute CLI tick.** The local `tick` entry point may read many responses and process multiple eligible stages. Do not use it to work around a failed scheduler.

### In-process workers

`OUTREACH_INVITATION_GENERATION_ENABLED` enables the invitation poller. Its `_POLL_SECONDS`, `_CHUNKS_PER_TICK` and `_CHUNK_SIZE` controls share the `OUTREACH_INVITATION_GENERATION` prefix. Contact campaigns use `OUTREACH_CONTACT_DISCOVERY_ENABLED`, `OUTREACH_CONTACT_DISCOVERY_POLL_SECONDS` and optional `OUTREACH_CONTACT_DISCOVERY_BROWSER_ENABLED`. Check runner state and last durable progress before enabling a second trigger.

## 9. Reports, delivery and failure signals

Read the job’s **stage and status together**. A completed experiment can still be awaiting a report or delivery. A successful worker invocation does not establish that any particular business received anything.

| Stage | Expected evidence and next decision |
| --- | --- |
| `RESEARCH` | Reconcile by stable key. `QUEUED` or `RUNNING` needs a compatible next step. On completion validate the profile, version, consent scope, result ID and source evidence. |
| `REPORT` | `src/outreach_agent/reporting.py` renders the result through `templates/company_geo_analysis_report_template.docx` unless overridden. The worker rejects simulation markers and saves DOCX bytes, result ID, renderer version and SHA-256 in `reports`. |
| `DELIVERY` | Review the active DOCX. The latest decision for that exact hash must be `APPROVED` by a still-authorized reviewer. `CHANGES_REQUESTED` is a stop. Regeneration can supersede an artifact; never transfer its approval. |
| `DONE` | Check `deliveries` and the mailbox. Graph `ACCEPTED` is provider acceptance, not proof of receipt. A separate authorized delivery runner and configuration are necessary. |

### Diagnose before retrying

| Symptom | Safe next step |
| --- | --- |
| HTTP 400, 401 or 403 | Compare request mode with the deployed handler. For auth errors, distinguish worker, Engine and browser credentials. Check secret bindings, role, origin and session without printing values. |
| HTTP 409 or expired request | Check the persisted worker run, active lease and Engine job. Engine GET and advance calls can wait 120 and 600 seconds respectively, longer than some caller timeouts. Never change keys to force a retry. |
| `BLOCKED_CONSENT` or `FAILED` | Stop. The normal claimant excludes both. Check the audit trail and escalate to a study administrator or developer. Never replace a decline with assumed consent. |
| `BLOCKED_CONFIGURATION` or `RETRY_PENDING` | Inspect evidence, provider reservations, grants and the next-attempt time. The worker backs off after exceptions; a future eligible claim still needs a functioning caller. |
| Invitation batch blocked | Reopen the original batch. Use its resume action for blocked generation or finalization recovery for saved, complete items. Do not recreate the recipient list or repeat a merge. |
| Graph outcome unclear | Reconcile the delivery key, immutable draft ID and Sent Items. Multiple matches, an unclear send or an earlier delivery record require review. Do not create a second message. |

## 10. Deploy, back up and restore

These procedures are for a separately approved maintenance window. A repository snapshot protects source files only. It is not a database backup, a mailbox history or a copy of the Google Form.

### Before release

1. Record the active frontend alias, both service SHAs, branch bindings, migration levels and secret references privately. Confirm the release owner, rollback owner and expected downtime. Do not deploy a handoff branch merely to publish documentation.
2. Coordinate a pause in invitations, schedules, in-process work and external sends. Account for in-flight provider calls and mail drafts. Record the most recent response, job, report and delivery checkpoints in restricted storage.
3. Take restorable backups of **both** PostgreSQL targets using the approved Neon recovery point or encrypted logical backups. Verify scope and retention. Retain the legacy integration volume separately if used. Secure the Form, response Sheet and sharing configuration under the institution’s retention policy.
4. Restore to isolated targets first. Check schema revisions, counts, relationships, invitation uniqueness, suppression and withdrawal records, saved report hashes, review history, delivery keys and the provider ledger. Keep all workers, provider calls and sends disabled during verification.

### Release sequence

Both `render.yaml` files specify `autoDeploy: false`. Verify dashboard overrides before pushing a release. Apply only an approved revision, preferably after an isolated compatibility check.

- **Engine API:** Render root `backend`; build `pip install -r requirements.txt`. Startup runs `alembic upgrade head` before `uvicorn main:app --host 0.0.0.0 --port $PORT`. Verify schema availability, API revision and capability flags first.
- **Outreach:** repository root; build `pip install '.[gmail,cloud]'`. Start `python scripts/run_outreach_v2.py serve --host 0.0.0.0 --port $PORT`. Review migration and runner settings before startup.
- **Engine UI:** in Vercel use `frontend/`, `npm ci`, `npm run build` and Vite output `dist/`. Check the production API origin, SPA rewrites in `frontend/vercel.json` and allowed origins before promoting an alias.

### If recovery is needed

Keep automation paused. Roll back application code only if the current schema is compatible. Otherwise restore the validated pair to new targets and reconcile newer withdrawals, submissions, external charges and sent messages before an approved cutover. Preserve the old targets until sign-off. Resume one subsystem at a time and check saved state before allowing sends.

## 11. Ownership, cost and maintenance

### Access transfer

| Owner | Required access and responsibility |
| --- | --- |
| Principal investigator or delegate | Approve research scope, retention, roles, sender mailboxes, report release and budget. Assign an institutional backup owner. |
| Maintainer | GitHub review and Actions administration, both Render services and Vercel deployment access. Confirm production targets and store rollback metadata privately. |
| Data steward | Neon projects, recovery privileges, restricted backups, Google Form and Sheet ownership, service-account grants and audit history. |
| Institutional IT and billing owner | Outlook send-as rights, Graph app consent and mailbox restrictions, OpenAI and Exa project credentials, usage limits and billing notifications. |

**Rotation procedure.** Inventory the issuer, consumers, expiry and institutional owner without recording values. Issue replacements into the approved secret manager. Coordinate paired token changes while callers are paused; a one-sided change breaks service authentication. Validate access without initiating research or mail, then revoke superseded grants and sessions. Record completion and remove personal dependencies only after the replacement owner confirms access.

**Historical exposure.** Older Engine revisions may contain sensitive browser state and local exports. Removing files from the handoff tip does not remove earlier commits or copies. Review the affected locations privately, revoke affected sessions, rotate any exposed credentials at the issuer, and coordinate access or history remediation with the data owner.

### Costs and limits

The blueprints request Render Starter for Engine with a 1 GB disk and Free for Outreach. Check [Render billing](https://render.com/pricing) and [free-service limits](https://render.com/docs/free) for the actual services. Monitor [Neon](https://neon.com/pricing) compute, storage, network transfer and restore retention. Avoid repeated full-table exports or bulk report downloads when investigating transfer pressure. Review [Vercel environments](https://vercel.com/docs/deployments/environments), Actions minutes, Google API quotas, Microsoft sending limits and provider budgets before scaling.

The reviewed `OutreachProviderBudget` enforces a **per-job** ledger ceiling of USD 5, six model calls and three searches including explicitly authorized recovery searches. These are code limits, not a price quote or project-wide cap. A missing settlement is not permission to spend again. Reconcile existing checkpoints and provider charges before any exact-key recovery.

**Maintenance priority.** Verify deployed revisions and private access first. Reconcile scheduled payloads with the V2 worker API, confirm a supported delivery path, and resolve manual identity compatibility before expanding automation. Check failed runs and queue age during campaigns; review spend and restore readiness before each new cohort.
