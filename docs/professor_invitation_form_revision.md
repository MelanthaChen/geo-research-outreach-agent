# Professor invitation and participation form revision

This release changes the default invitation used for newly generated drafts and adds support for importing the revised Google Form while retaining the legacy response contract. It does not send or regenerate invitations.

## Invitation copy

New invitation drafts use the professor-approved wording in `outreach_v2.template.DEFAULT_INVITATION_BODY`. Company, form URL, and unique reference are rendered from the reviewed invitation record. The current contact model does not provide a verified recipient display name, so the greeting safely falls back to “Business representative”; no name is guessed from an email address. The fixed professor signatures remain in the template.

The exact fixed subject is **Invitation to participate in a study on AI search visibility**. Template validation explicitly permits this professor-approved fixed subject; other static subjects remain rejected unless they include the company-name variable. The body retains the professor's study description, voluntary-participation language, request for an authorized company representative, 1–2 minute estimate, and both signatures verbatim. The generated body uses the safe greeting fallback and resolves the existing public form URL and invitation reference from the reviewed record.

Migration 18 adds a new versioned active template only when the current active invitation template body exactly matches the old built-in default. It deactivates, but does not overwrite or delete, that previous template. A custom active template is left untouched for administrator review. Existing queued generation batches retain their frozen template snapshots.

Migration 19 promotes the professor-approved template when the active template is the known legacy copy (including its punctuation-only variant). Other administrator-edited templates remain active for manual review. Existing invitation rows, batch snapshots, personalization, response rows, and invitation history are never rewritten. New exports use the professor-approved fixed subject for both per-invitation and mail-merge subject fields. The existing 223-item batch is terminal and remains unchanged; migration and runner startup do not reprocess it.

## Existing Google Form update (published)

The existing form is published at [the public respondent URL](https://docs.google.com/forms/d/e/1FAIpQLSe_a-Dg-qahIGMNfnjH8x3kYfn_R_e9lFaO4_fQPBIPIfLq-w/viewform). Its 12 historical responses and linked response spreadsheet remain attached. Automatic email collection is off. The public form was inspected without submitting a response: No proceeds to submit without extra fields; Yes reveals required name, job title, business email, and invitation reference fields.

1. The Yes-branch Invitation Reference field is `entry.1505759718`; `prefilled_form_url` must use this identifier. The former field `entry.1773870597` remains only in the hidden historical section and must not be used for new invitations.
2. New invitation links use the same public responder URL with a `usp=pp_url` query and the encoded invitation reference, for example `...?usp=pp_url&entry.1505759718=GEO-...`. The reference was verified to appear in the required Yes-branch field. No response was submitted.
3. The form is titled **Get Noticed by AI: A Research Study on Business Visibility** and uses this description:

   > Thank you for considering participation in this research study.
>
> Any information you provide that is not publicly available will be kept confidential. Please do not provide passwords, confidential business information, or customer data.

4. The required **Study Participation** question is **Would you like to participate in this research study?** with options **Yes, I agree to participate.** and **No, I do not wish to participate.** Yes routes to **Invitation Reference and Contact Details**; No submits immediately.
5. The Yes section asks, in order: **Invitation Reference**, **Your full name**, **Your job title**, **Your business email address**, and **Questions or comments (Optional)**. The reference field says “Enter the reference code from your invitation email so we can match your response to your company.” The optional paragraph description is “If you requested more information, please specify what you would like to know. Otherwise, this question is optional.” Automatic email collection is off and does not block the No branch.
6. The confirmation is **Thank you. Your response has been recorded.** Both branches were inspected on the published respondent page without submitting test data. Existing response history and linked response spreadsheet remain attached.

### Important correlation limit for No responses

Google Forms section branching means a No respondent submits before seeing the Invitation Reference question. Google Forms has no hidden prefilled field, so those No responses cannot be linked to a specific invitation unless an additional field is shown before branching (which would violate the requested immediate-submit flow). The importer records such a No as `DECLINED_UNMATCHED` with no invitation link; a Yes response carries its prefilled reference. No is never treated as acceptance or authorization. If invitation-specific decline tracking is required, the owner must choose whether to show the reference question before the Yes/No branch.

## Consent and response compatibility

Legacy forms continue to require both separate Yes/No consent answers and the existing verified-respondent safeguards. The revised form records participation interest only. A No is stored as a decline (unmatched if the branch omitted its reference). A Yes remains blocked from research until the existing independent authorization and identity controls are satisfied; self-reported business email and a public invitation reference do not authorize research. Historical rows and existing invitations are not rewritten.
