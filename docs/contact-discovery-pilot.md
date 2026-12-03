# Contact discovery pilot (staging)

Contact discovery is a durable, deterministic workflow. It does not call an LLM
or search provider, create invitation records, or send mail. The service is
deployed with `OUTREACH_CONTACT_DISCOVERY_ENABLED=false`; the Start endpoint
rejects requests until an administrator explicitly enables the feature.

## Prepared 100-candidate pilot

- Scope A only: verified and qualified candidates with no stored email and an
  existing first-party `CONTACT_PAGE` URL.
- Candidate limit: 100; concurrency: 2; per-domain delay: at least 3 seconds.
- Maximum four HTML pages per candidate. The static HTTP path permits at most
  one same-site redirect for each robots or page request and counts every
  request. The conservative upper bound is 1,600 HTTP requests: 800 page
  requests and up to 800 robots-policy requests, including redirects.
- Third-party provider/API spend: $0.00. Network and service costs are still
  subject to Render plan limits.
- It does not bypass robots, authentication, CAPTCHAs, rate limits or access
  controls. It never submits contact forms and never guesses email patterns.
- Public JavaScript-only pages are marked `MANUAL_REVIEW_REQUIRED` by the
  default static worker. Browser rendering is not installed/enabled on the
  existing Render Free Web Service; do not treat such pages as having no email.

## Start after separate live-collection authorization

1. In the existing Render staging service, set
   `OUTREACH_CONTACT_DISCOVERY_ENABLED=true` and deploy/restart the service.
   Verify `/health` and confirm the Contact Discovery page reports the runner
   as `RUNNING`. Do not change the personalization or invitation runner flags.
2. Sign in as an Outreach `ADMIN` and open **Contact Discovery**.
3. Select **Scope A**, set limit **100**, concurrency **2**, and delay **3**
   seconds. Check the displayed request bound and choose **Start collection**.
4. Monitor campaign progress and review every non-persisted finding. Pause or
   cancel from the campaign card at any time; completed evidence and audit
   events remain stored.
5. To stop future collection, set the feature flag back to `false` and restart.
   An active campaign remains persisted, but no worker will claim additional
   items until the feature is explicitly enabled again.

## Data handling

The campaign and item checkpoints are durable and idempotent. New contacts are
inserted only when the exact public address appears in same-site evidence and
the existing purpose classifier accepts it as a general business channel.
Existing contact rows are only revalidated when the same exact address appears
in current same-site evidence with accepted general-business context. Before a
supported correction, the previous kind, purpose, verification, source URL,
evidence, checksum and source reference are appended to the contact's
reverification history; an audit event is also written. Suppressed, invalid,
rejected and explicitly blocked rows are never overridden. A different address
matching an existing record remains a manual-review finding rather than
replacing the old record. Candidate suppression, synthetic-fixture, website
identity, qualification, prior confirmed send and recorded consent safeguards
are checked before campaign selection and again before persistence.
