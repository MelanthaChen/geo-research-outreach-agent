# Durable invitation generation runner

## Root cause

At the deployed `b800586` revision, `POST /api/batches` calls `enqueue`: it commits the reviewed recipient snapshot, the generation row, and its pending items, then returns `QUEUED`. It does not dispatch work. Processing is only entered through the token-protected `/api/internal/invitation-generation-tick` endpoint. The deployed Render configuration starts a Web Service and defines no invitation worker process. Render logs for the affected batch showed no tick/checkpoint request. As a result, an accepted batch can remain durably queued indefinitely when the external tick is not delivered.

The repository has separate GitHub Actions/Render scheduler configurations, but the read-only Render evidence did not show a successful tick. Their run history and secret configuration were not available during this change, so this does not attribute the missing request to a specific Actions setting or Render plan limitation.

## Execution and safety

When `OUTREACH_INVITATION_GENERATION_ENABLED=true`, the app now starts a bounded polling task in its ASGI lifespan. It checks the persisted queue immediately and every 15 seconds by default (`OUTREACH_INVITATION_GENERATION_POLL_SECONDS`, allowed range 5–60). It processes no work unless the database is PostgreSQL and due generation items exist. The runner calls the existing generation tick under the same PostgreSQL advisory lock as the internal endpoint; a second service instance or external tick cannot claim the same work concurrently.

The runner only reads the saved recipient/candidate/template snapshot and produces unsent invitation drafts. Existing chunk transactions, item uniqueness, eligibility rechecks, audit events, approval gates, and send safeguards remain in force. A restart simply polls the same batch and resumes from committed item statuses. The runner remains off when the existing `OUTREACH_INVITATION_GENERATION_ENABLED` flag is off.

Migration 16 (from PR #39) removes only the candidate-level unique constraint on invitations, retaining its lookup index and historical rows so a company can have multiple unsent draft versions. Migration 17 adds nullable `last_heartbeat_at` to `invitation_generation_batches`. Both use the existing schema migration ledger; v16 preserves invitation foreign keys and v17 is additive and safe to rerun. The batch status API now returns item counts, last worker heartbeat, last committed checkpoint, errors, a derived display status, and whether the runner is enabled. Queued work with no fresh heartbeat is shown as `STALLED` after two minutes; `BLOCKED` is presented as `FAILED`. Raw persisted lifecycle states are unchanged.

## Migration preflight and rollback

The code baseline `b800586` records migrations through v15. The local disposable PostgreSQL rehearsal created that schema, inserted an unsent historical invitation, then applied v16 and v17: the history remained intact, the candidate uniqueness constraint was removed, and a second unsent draft could be stored. Live staging credentials were not available to this change, so its migration ledger has **not** been directly queried. Before deployment, use a read-only staging connection to run:

```sql
SELECT version, name, applied_at
FROM outreach_v2.schema_migrations
ORDER BY version;
```

Proceed only if existing versions 1–15 match the deployed migration history and any existing v16/v17 rows, if present, have the expected names `allow-versioned-unsent-invitation-drafts` and `generation-worker-heartbeat`. If a version number is already used by another migration, or the ledger/schema disagree, stop and reconcile the version plan before starting the Web Service. No backfill is required: the projection/runner state is the already persisted queue and checkpoint data; migration 17 only adds a nullable heartbeat column.

Deploy the combined PR once, with the runner flag set to `true`; startup applies migrations serially before the ASGI lifespan starts polling. Verify the migration ledger and the existing batch ID/status/progress endpoint before waiting for completion. To roll back runner execution, set `OUTREACH_INVITATION_GENERATION_ENABLED=false` and restart/redeploy. Do not delete checkpoints or revert generated drafts. Migration 17 is additive and can remain in place. Migration 16 is intentionally not automatically reversible because new draft versions may have been created; restoring the old uniqueness constraint could fail and would discard supported behavior. If rollback of application code is needed, leave schema v16/v17 in place and restore the old application revision only after confirming it tolerates those additive schema changes. Generated invitation drafts stay unsent and review-gated.

## Recovery procedure for the existing 223-item batch

This repository change has not contacted or changed staging. After review and explicit deployment authorization:

1. Deploy the reviewed branch to the existing Outreach Web Service. Do not create another batch or submit another Generate request. The additive migration runs at service initialization.
2. Confirm the service has `OUTREACH_INVITATION_GENERATION_ENABLED=true`. If it is false or unset, set it to `true` and restart the Web Service only after deployment is authorized. No separate Render Worker, Cron service, one-off job, paid API, or new batch is required.
3. Read `GET /api/batches/batch-ee82d654e2e04300b7a3ea7f452f579f/generation` using an authorized session. Expect the same `batch_id`, `runner_enabled=true`, an advancing `last_heartbeat_at` / `last_checkpoint_at`, and pending counts decreasing. The worker starts from the stored batch and item rows.
4. Wait for `display_status=COMPLETED` and raw status `COMPLETED` or `COMPLETED_WITH_EXCLUSIONS`, then verify `generated_items`, `failed_items`, and `invitation_count`. The package remains in `PENDING_REVIEW`; a human must review it. Generation does not approve or send email.
5. If the API reports `FAILED`, inspect its `error` and stop for operator review. A `BLOCKED` batch is not silently reset; the existing explicit resume endpoint is limited to the same saved snapshot and requires an authorized, confirmed recovery action.

## Rollback

To stop automatic processing, set `OUTREACH_INVITATION_GENERATION_ENABLED=false` and restart the Web Service, or redeploy the previous revision. This does not delete the batch, generated drafts, checkpoints, or audit events. Already committed invitation drafts remain unsent and review-gated. Re-enabling the runner resumes eligible pending items from the same batch; do not enqueue a replacement.
