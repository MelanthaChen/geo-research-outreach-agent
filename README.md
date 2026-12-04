# GEO Research Outreach

The current application is the authenticated V2 workflow. It filters companies and hotels, validates and selects recipients, generates invitation packages, requires review before ZIP download, records manual send confirmation, ingests Google Forms consent, hands authorized research to the GEO Engine, and generates and delivers reports.

## Run locally

```sh
uv sync --extra dev --extra gmail --extra cloud
export OUTREACH_V2_DATABASE_URL=sqlite:///data/outreach_v2.db
uv run python scripts/run_outreach_v2.py init
uv run python scripts/run_outreach_v2.py serve --host 127.0.0.1 --port 8020
```

Set `OUTREACH_ADMIN_EMAIL` and `OUTREACH_ADMIN_PASSWORD_HASH` for administrator login. Keep database URLs, service-account credentials, Graph credentials, and Engine tokens in the environment or hosting secret store.

## Invitation and research operation

Use Companies or Hotels filters to find candidates. Review the displayed contact evidence and eligibility before generating an invitation batch. Review each generated package, approve it in the application, then download the approved ZIP. Send invitations through the approved manual mail process and record the actual send evidence in the batch; that record is an operator attestation, not delivery verification.

Google Forms responses are read through the authenticated Sheets integration. Consent must be affirmative and identity checks must pass before the worker starts a GEO Engine job. Reports are generated from completed Engine results and delivered to the authorized recipient. These operations remain subject to the configured research and report-delivery safeguards.

For deployment, authentication, consent integration, and runtime operations, see the current notes under `docs/`.
