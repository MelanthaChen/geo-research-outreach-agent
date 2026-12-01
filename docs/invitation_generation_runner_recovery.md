# Durable invitation generation runner

## Root cause

At the deployed `b800586` revision, `POST /api/batches` calls `enqueue`: it commits the reviewed recipient snapshot, the generation row, and its pending items, then returns `QUEUED`. It does not dispatch work. Processing is only entered through the token-protected `/api/internal/invitation-generation-tick` endpoint. The deployed Render configuration starts a Web Service and defines no invitation worker process. Render logs for the affected batch showed no tick/checkpoint request. As a result, an accepted batch can remain durably queued indefinitely when the external tick is not delivered.

The repository has separate GitHub Actions/Render scheduler configurations, but the read-only Render evidence did not show a successful tick. Their run history and secret configuration were not available during this change, so this does not attribute the missing request to a specific Actions setting or Render plan limitation.

## Execution and safety

When `OUTREACH_INVITATION_GENERATION_ENABLED=true`, the app now starts a bounded polling task in its ASGI lifespan. It checks the persisted queue immediately and every 15 seconds by default (`OUTREACH_INVITATION_GENERATION_POLL_SECONDS`, allowed range 5–60). It processes no work unless the database is PostgreSQL and due generation items exist. The runner calls the existing generation tick under the same PostgreSQL advisory lock as the internal endpoint; a second service instance or external tick cannot claim the same work concurrently.

The runner only reads the saved recipient/candidate/template snapshot and produces unsent invitation drafts. Existing chunk transactions, item uniqueness, eligibility rechecks, audit events, approval gates, and send safeguards remain in force. A restart simply polls the same batch and resumes from committed item statuses. The runner remains off when the existing `OUTREACH_INVITATION_GENERATION_ENABLED` flag is off.

Migration 16 (from PR #39) removes only the candidate-level unique constraint on invitations, retaining its lookup index and historical rows so a company can have multiple unsent draft versions. Migration 17 adds nullable `last_heartbeat_at` to `invitation_generation_batches`. Both use the existing schema migration ledger; v16 preserves invitation foreign keys and v17 is additive and safe to rerun. The batch status API now returns item counts, last worker heartbeat, last committed checkpoint, errors, a derived display status, and whether the runner is enabled. Queued work with no fresh heartbeat is shown as `STALLED` after two minutes; `BLOCKED` is presented as `FAILED`. Raw persisted lifecycle states are unchanged.

## Recovery procedure for the existing 223-item batch

This repository change has not contacted or changed staging. After review and explicit deployment authorization:

1. Deploy the reviewed branch to the existing Outreach Web Service. Do not create another batch or submit another Generate request. The additive migration runs at service initialization.
2. Confirm the service has `OUTREACH_INVITATION_GENERATION_ENABLED=true`. If it is false or unset, set it to `true` and restart the Web Service only after deployment is authorized. No separate Render Worker, Cron service, one-off job, paid API, or new batch is required.
3. Read `GET /api/batches/batch-ee82d654e2e04300b7a3ea7f452f579f/generation` using an authorized session. Expect the same `batch_id`, `runner_enabled=true`, an advancing `last_heartbeat_at` / `last_checkpoint_at`, and pending counts decreasing. The worker starts from the stored batch and item rows.
4. Wait for `display_status=COMPLETED` and raw status `COMPLETED` or `COMPLETED_WITH_EXCLUSIONS`, then verify `generated_items`, `failed_items`, and `invitation_count`. The package remains in `PENDING_REVIEW`; a human must review it. Generation does not approve or send email.
5. If the API reports `FAILED`, inspect its `error` and stop for operator review. A `BLOCKED` batch is not silently reset; the existing explicit resume endpoint is limited to the same saved snapshot and requires an authorized, confirmed recovery action.

## Rollback

To stop automatic processing, set `OUTREACH_INVITATION_GENERATION_ENABLED=false` and restart the Web Service, or redeploy the previous revision. This does not delete the batch, generated drafts, checkpoints, or audit events. Already committed invitation drafts remain unsent and review-gated. Re-enabling the runner resumes eligible pending items from the same batch; do not enqueue a replacement.
