# GEO Research Outreach

The research team uses Outreach to select businesses, review invitation packages, record external sends, match consent, and review reports. GEO Engine performs authorized website research. **Downloading a ZIP does not send invitations. Approving a report does not prove delivery.**

## Start here

| Audience | Read online | Print or share with approved readers |
| --- | --- | --- |
| Faculty and research assistants | [User Manual](docs/handoff/user-manual.md) | [PDF](docs/handoff/user-manual.pdf) |
| Maintaining both services | [Technical and Maintenance Manual](docs/handoff/technical-maintenance-manual.md) | [PDF](docs/handoff/technical-maintenance-manual.pdf) |
| Project and account owners | [Final Handoff Summary](docs/handoff/final-handoff-summary.md) | [PDF](docs/handoff/final-handoff-summary.pdf) |

This is the shared manual set for Outreach and [GEO Engine](https://github.com/MelanthaChen/geo-engine/tree/geo-handoff-2026-12). Edit the Markdown here rather than maintaining two copies. For this repository's entry points and operational checks see [Outreach operations](docs/operations.md).

## Run an isolated development workspace

Use Python 3.12 or newer and uv. Start in a clean shell at the repository root, with **no inherited service credentials, worker switches, or production database URLs**. The following POSIX example is for a new, disposable local database only. Choose a private password of at least 14 characters when prompted.

```sh
uv sync --frozen --extra dev --extra gmail --extra cloud
mkdir -p data
export OUTREACH_V2_DATABASE_URL=sqlite:///data/outreach_v2.db
export OUTREACH_ADMIN_EMAIL=admin@example.invalid
export OUTREACH_COOKIE_SECURE=false
keydir="$(mktemp -d)"
.venv/bin/python scripts/init_admin_password.py --output "$keydir/admin-password-hash"
export OUTREACH_ADMIN_PASSWORD_HASH="$(cat "$keydir/admin-password-hash")"
.venv/bin/python scripts/run_outreach_v2.py serve --host 127.0.0.1 --port 8020
```

Open [the local dashboard](http://127.0.0.1:8020/) and sign in with the local email and the password you just set. An empty list is normal: this initializes tables, not a candidate dataset. Remove the temporary hash file securely and close the shell after use. Secure cookies must stay enabled on hosted HTTPS services.

Both `serve` and `init` call database initialization, which can **remove legacy data**. Do not point these commands at a shared database to check connectivity. SQLite does not validate the hosted PostgreSQL worker path. Do not run `tick` as a smoke test: it can ingest responses, invoke paid research or deliver reports when configured.

## Repository map

- [src/outreach_v2](src/outreach_v2/): FastAPI, dashboard assets, roles, eligibility, batch processing, consent, integrations and worker lifecycle.
- [src/outreach_agent](src/outreach_agent/): active Forms parsing and report rendering helpers. The older package name does not mean these modules are obsolete.
- [scripts](scripts/), [templates](templates/) and [tests](tests/): CLI entry points, maintenance utilities, the report template and regression coverage.
- [render.yaml](render.yaml), [GitHub Actions](.github/workflows/) and [.env.example](.env.example): deployment blueprint, workflow definitions and configuration reference. Review the service branch and the default branch separately.

Keep exports, reports, form responses, secrets, screenshots and database copies outside version control. The reviewed application code is on `codex/outreach-platform-rebuild`; the default branch `main` carries separate scheduled workflows. This review branch is not a release or evidence of a live deployment.
