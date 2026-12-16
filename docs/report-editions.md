# Business and technical report editions

The scheduled ordinary business worker still validates and stores the same immutable
research envelope. Once the associated DOCX passes the existing evidence gate, it
also renders a reader-oriented Business-facing GEO Report and an administrative
Technical Research Report. Both presentation editions point to the same sealed
source result and source DOCX; neither supersedes or modifies them. A rendering
failure does not requeue model calls. In Research Progress, administrators can
create the pair from a selected, eligible saved source if needed.

- **Business-facing GEO Report** is a separately reviewable DOCX. Review attaches
  to its exact ID and SHA-256, not to an approval on the legacy source or the
  technical edition. Missing evidence remains missing; rendering generates no
  new findings or recommendations.
- **Technical Research Report** is internal, readable only by an administrator.
  It contains the technical appendix and archived measurement evidence available
  to the renderer, not credentials or unavailable raw provider data.
- On eligible ordinary jobs, delivery still needs the exact business edition's
  approval **and** separate delivery authorization. Creating, reviewing, or
  authorizing an edition does not schedule mail. Controlled studies remain
  review-only. Technical reports do not enter the delivery workflow.
- Creation is idempotent for the same source and presentation revision. Publishing
  a new presentation revision requires changing the presentation version rather
  than rewriting DOCX bytes, hashes, or existing review history.

The reporting feature does not change scientific phase admission, research budget,
consent matching, or site-publishing permissions. A separately recorded failed
recovery may be attached to the technical report as a diagnostic only; it does
not enter the historical measured coverage or become a new result.

A business-only presentation update leaves an existing technical file byte-for-byte
unchanged. The prior business approval remains attached to its own edition; it is
not inherited by a new draft. A new release does not change the current edition
of a specific case until that case's new pair is saved.
