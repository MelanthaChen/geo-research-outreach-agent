# GEO Research Platform - Final Handoff Summary

**16 December 2026 · For the professor and incoming research team**

GEO Research Outreach recruits businesses and records permission to study their websites. GEO Engine compares model responses using the original website evidence and a proposed improvement. The results support research and discussion; they do not establish a live ranking change.

## What the team is receiving

| Platform | Capabilities in the handoff branch |
| --- | --- |
| [GEO Research Outreach](https://github.com/MelanthaChen/geo-research-outreach-agent) | Contact screening, sender selection, Word and Excel packages, manual Outlook send tracking, Google Forms matching, consent records, job tracking and version-specific report review. |
| [GEO Engine](https://github.com/MelanthaChen/geo-engine) | Consent-gated job intake, website audit, evidence retrieval, model comparison and saved results for the Outreach report. |

## Before the next cohort

1. **Confirm the live versions.** The [recorded Outreach staging site](https://geo-research-outreach-staging.onrender.com) has a deployment record for an older dashboard. Confirm V2 and the [Engine API](https://geo-engine.onrender.com) in [Render](https://dashboard.render.com/). Obtain the approved Engine frontend address from the owner’s [Vercel dashboard](https://vercel.com/dashboard). The handoff does not deploy either application.
2. **Verify the automation.** The recurring research request lacks the selectors required by V2. A manual identity review may also need further Engine verification. An eligible response can queue work without completing it. Do not promise unattended processing or delivery.
3. **Keep human approval.** Staff must send invitations in Outlook. An administrator or approver reviews the exact report file. Approval is not proof that Microsoft Graph sent it or that the participant received it.

## Ownership still to confirm

- **Professor:** name the study administrator, approve the cohort, retention rules, sender and spending limits.
- **Maintainer:** obtain GitHub, Render, Vercel and Neon access. Verify backups, reconcile worker failures and review provider spending before each campaign.
- **Institutional IT:** confirm Google Form, Sheet and service-account access, Outlook and Graph grants, OpenAI and Exa billing ownership. Rotate credentials through approved channels and review historical browser artifacts.

No accounts, credentials or permissions were transferred. For daily work, start with the [User Manual](user-manual.md). For deployment, recovery and access transfer, use the [Technical and Maintenance Manual](technical-maintenance-manual.md).
