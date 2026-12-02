# Professor invitation and participation form revision

This release changes the default invitation used for newly generated drafts and adds support for importing the revised Google Form while retaining the legacy response contract. It does not send or regenerate invitations.

## Invitation copy

New invitation drafts use the professor-approved wording in `outreach_v2.template.DEFAULT_INVITATION_BODY`. Company, form URL, and unique reference are rendered from the reviewed invitation record. The current contact model does not provide a verified recipient display name, so the greeting safely falls back to “Business representative”; no name is guessed from an email address. The fixed professor signatures remain in the template.

Migration 18 adds a new versioned active template only when the current active invitation template body exactly matches the old built-in default. It deactivates, but does not overwrite or delete, that previous template. A custom active template is left untouched for administrator review. Existing queued generation batches retain their frozen template snapshots.

## Existing Google Form update (manual, after review)

The Form editor was accessible read-only during implementation. The live form and its 12 existing responses were not changed. After this PR is reviewed and the owner authorizes the live update:

1. Edit the existing form `GEO Research Participation Survey` (do not create a replacement) and retain its linked response spreadsheet.
2. Set the title to **Get Noticed by AI: A Research Study on Business Visibility** and use this description:

   > Thank you for considering participation in this research study.
>
> Any information you provide that is not publicly available will be kept confidential. Please do not provide passwords, confidential business information, or customer data.

3. Create a **Study Participation** section with the required multiple-choice question **Would you like to participate in this research study?** and options **Yes, I agree to participate.** and **No, I do not wish to participate.** Enable **Go to section based on answer**: Yes goes to **Invitation Reference**; No submits the form.
4. In the Invitation Reference section, retain/edit the existing `Invitation Reference` question in place so its prefilled `entry.1773870597` identifier remains valid. Keep it required and set its description to: “Enter the reference code from your invitation email so we can match your response to your company.” Continue to **Contact Details**.
5. In **Contact Details**, use the description “Please provide your details so we can follow up about the study.” Add required short-answer questions **Your full name**, **Your job title**, and **Your business email address**, plus optional **Questions or comments**.
6. Set the confirmation to **Thank you. Your response has been recorded.** Turn off automatic email collection, sign-in restrictions, and any other required fields that would prevent a No respondent from submitting immediately.
7. Verify the published responder link and a Yes/No preview without submitting test data. Confirm existing response history and the linked response spreadsheet remain attached.

### Important correlation limit for No responses

Google Forms section branching means a No respondent submits before seeing the Invitation Reference question. Google Forms has no hidden prefilled field, so those No responses cannot be linked to a specific invitation unless an additional field is shown before branching (which would violate the requested immediate-submit flow). The importer records such a No as `DECLINED_UNMATCHED` with no invitation link; a Yes response carries its prefilled reference. No is never treated as acceptance or authorization. If invitation-specific decline tracking is required, the owner must choose whether to show the reference question before the Yes/No branch.

## Consent and response compatibility

Legacy forms continue to require both separate Yes/No consent answers and the existing verified-respondent safeguards. The revised form records participation interest only. A No is stored as a decline (unmatched if the branch omitted its reference). A Yes remains blocked from research until the existing independent authorization and identity controls are satisfied; self-reported business email and a public invitation reference do not authorize research. Historical rows and existing invitations are not rewritten.
