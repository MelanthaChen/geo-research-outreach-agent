# GEO Research Platform - User Manual

For faculty, research assistants, invitation operators and report reviewers.

Use **GEO Research Outreach** to decide whom to invite, record what was sent, check consent and review each report. **GEO Engine** examines an authorized public website and returns evidence about how well its information can be found and used in AI-generated answers. This research workflow does not edit the business’s website.

**Version check:** This guide describes the Outreach V2 and Engine integration source reviewed for handoff, not a live acceptance test. Ask the project owner for the approved addresses and release versions. If you see an older Research Queue or a CSV-only export instead of the controls below, stop. The older interface has a different workflow.

## 1. Know the four decisions

| Decision | Who acts | What changes |
| --- | --- | --- |
| Who may be invited? | Operator checks evidence. An approver reviews the saved package. | An approved ZIP becomes available. No invitation goes out. |
| Was the invitation sent? | Operator sends through Word and Outlook, then records the actual sends. | Outreach records a confirmation, not proof of receipt. |
| May research begin? | A representative authorizes research. Outreach checks the response when it is imported. | A qualifying match creates a queued job. An ambiguous response needs review. |
| May the report be released? | An approver reviews the specific Word document. | That version can become eligible for delivery. Release is not guaranteed. |

The distinction matters. A hotel can have a prepared invitation while its participation status is still **Pending**. Likewise, **Completed** in Research does not mean a report was approved or emailed.

## 2. Sign in and find your workspace

1. **Confirm the environment.** Obtain the team's current Outreach link. The [recorded staging address](https://geo-research-outreach-staging.onrender.com) is a historical reference, not a confirmed V2 login or a safe training site. Never try a practice send or a sample consent submission there.
2. **Sign in to Outreach.** On **Welcome back**, enter your assigned email and password, then choose **Sign in**. Check the account and role in the sidebar. If given a one-time setup token, ask the administrator for the secure activation procedure; the token is not your password.
3. **Check Overview.** Look for the latest worker run, when it started and which steps require attention. A worker is a background process. A successful run can finish without processing your particular record.
4. **Check Settings.** Review the displayed connection indicators and sender. A configured connection is not proof of access or recent synchronization. If anything is missing, ask the administrator before preparing a batch.
5. **Use Engine only if required.** Ask the maintainer for its separately approved web address and any hosting sign-in instructions. Engine has no equivalent Outreach sign-in screen in the reviewed interface. Do not enter Outreach passwords or integration credentials there. Most operators can finish their work entirely in Outreach.

### What your role allows

| Role | Responsibilities in Outreach |
| --- | --- |
| OPERATOR | Review recipients, prepare batches, download approved ZIPs, record manual sends and discard eligible drafts. Cannot approve a batch or report. |
| APPROVER | Inspect and approve invitation packages, download approved ZIPs, review reports and request changes. Cannot prepare batches or record manual sends. |
| ADMIN | Perform both sets of duties, manage access and templates, correct mistaken send confirmations and resolve eligible form exceptions. |

Use your own account. A role in Outreach does not grant permission to send from someone else's Outlook mailbox. Keep downloads in approved restricted storage and use **Sign out** when finished.

## 3. Find businesses and check contacts

1. Open **Companies & hotels**. Search by company name or website, choose **Type** and **Status**, then choose **Apply filters**. Start with **Pending** for a new invitation list.
2. Choose a business name. Check the official website, location and industry against the intended organization. For a hotel, check the specific property, not just the parent brand.
3. Inspect **Saved contacts** and **Source evidence**. The address should appear on the business's own site and be appropriate for a research invitation. An address for an unrelated purpose, an opt-out or a mismatched website is a reason to stop.
4. Close the details and select individual rows. **Select All** covers all matching results, not just the page in view. Check the selected total and use **Clear** if it is larger than expected.

The dashboard searches records already in the project. It is not a live search of the entire web. To add a missing organization, correct an address or investigate missing evidence, give the administrator the official public page through the team's private channel. Do not add a guessed address to the spreadsheet. Contact discovery is a separate administrator-managed process.

| Status | How to use it |
| --- | --- |
| Pending | No confirmed participation decision is shown. Check for an existing unsent draft in Invitations before preparing another. |
| No Contact | No eligible public email is available. Leave it out until evidence is resolved. |
| Invited | A send has been recorded. Do not resend solely because there is no response. |
| Accepted | Participation has been authorized. Check Research Progress for the separate job state. |
| Rejected | A negative response is recorded. Do not reinvite or start research. |

## 4. Prepare a batch for review

1. In **Companies & hotels**, check **Send from**. The dashboard can retain your previous choice or select your sign-in address if eligible. Verify the displayed researcher name and email against the approved mailbox. If the name is missing or wrong, ask an ADMIN to correct the sender first.
2. Choose **Review Recipients**. Compare **Selected total**, **Valid recipients** and **Excluded**. Inspect the reasons: a previously sent invitation, reused address, suppressed record, invalid website or lack of first-party evidence can exclude a row.
3. If the panel offers alternatives, choose a documented public business email and select **Recheck recipient selections**. Do not work around an exclusion. A change of sender or selection requires a fresh review.
4. Set **Recipients per Excel file**. The default is 250. For example, 206 eligible invitations split into groups of 100 produce three workbooks: 100, 100 and 6. Group size is not permission to exceed the institution's mail limits.
5. Choose **Prepare … eligible invitations for review** once. Look for a saved batch ID. In **Invitations**, check **Generation details** as the package is prepared. Wait for **Pending review** and check actual eligible counts and exclusions. Nothing has been sent.

### If the browser times out

Return to **Invitations** in the same browser. If a recovery card appears, select **Check saved request** first. Use **Retry safely with same request key** only for that original request if it still needs submission. Do not submit the selection again under a new batch. If counts disagree or generation remains blocked, see section 10.

## 5. Approve and export the right package

1. Open **Invitations** and identify the batch by ID and creation time. Expand **Show company invitations and sending groups**. Open each company to inspect recipient, website and invitation reference. Expand **Email subject** and **Full email body**.
2. Check the wording, sender, organization and participation link against the approved study materials. Verify that each reference belongs to that invitation. Never submit a response for the recipient.
3. Under **Full Batch Details**, review exclusions and the package fingerprint, labeled **SHA-256**. This identifies one saved package. Only an ADMIN or APPROVER who has reviewed it should select **Approve exact reviewed package** and confirm.
4. Wait for **Approved**, then choose **Download ZIP**. Extract it in restricted storage. If the download remains disabled, refresh **Full Batch Details** and check your role and review state.
5. Compare the exported recipient counts with the sending groups before opening Word. If any information differs, stop and request a review rather than editing the export.

| File | Purpose |
| --- | --- |
| Invitation_Template.docx | Word mail-merge template. Unmerged fields are normal before connecting a workbook. |
| Part_01.xlsx, Part_02.xlsx and so on | One workbook per sending group. Use the Invitations sheet. Keep the email, questionnaire URL and body fields together. |
| manifest.json | Restricted record of the approved bulk subject, recipient mapping, invitation references and exclusions. It is not a live sent-mail log. |
| READ-ME.txt | The package's Word and Outlook instructions. |

**Do not email the ZIP to participants.** It contains other people's contact details and individual response links. Re-downloading the ZIP includes the original recipients, even those already sent.

## 6. Send through Word and Outlook

This is a **manual, external action**. Use the approved Word for Mac and Outlook Desktop setup. If your version does not offer email merge, stop and ask institutional IT for a supported setup. Only one operator should handle a given group at a time.

1. In Outlook, confirm the actual sending mailbox and permission to use it. Compare it with the batch's **Send from** identity. Check the group against Sent Items and Outreach before resuming prior work.
2. Open **Invitation_Template.docx** in Word. Under **Mailings**, choose **Start Mail Merge** then **E-mail Messages**. Choose **Select Recipients** then **Use an Existing List**. Select the workbook for the intended group and its **Invitations** sheet.
3. Use **Preview Results** to inspect every record. Check the business, greeting, reference and destination of **Click here**. Compare the link with that row's questionnaire URL. Stop if a placeholder, broken link or another company's reference appears.
4. Choose **Finish & Merge** then **Merge to E-Mail**. Set **To** to **Email Address**, use the approved bulk subject from the manifest and choose **HTML** to preserve links. Confirm the exact unsent records and mailbox before authorizing the send. Do not use a recipient-specific subject from one preview for the whole group.
5. Check Outlook's Outbox and Sent Items. If Word stops midway, reconcile the individual messages first. Do not repeat the whole merge.
6. Back in **Invitations**, open the same batch and group. Use **Mark group as Sent** only when every remaining invitation in that group was actually sent. Otherwise select just the confirmed rows and choose **Mark selected as Sent**. Confirm and, if useful, add an internal sending reference.

**Expected result:** The sent and remaining counts change. This action records the manual send; it does not send another message. If 97 of 100 are confirmed, mark those 97 only. Resolve the other three before attempting anything further.

## 7. Match the Google Form and consent

1. The recipient uses the individual link in the invitation. The form carries an **Invitation Reference**. The representative provides their name, role, business email and authorization decision. The response is collected separately from Outlook.
2. When a worker imports the response, Outreach compares the exact reference, website, submission time, respondent details, authority and decision. A qualifying email matches the original recipient or the invited business domain. This is not proof of mailbox ownership.
3. A valid, unambiguous **Yes** can create a research job automatically during import. An explicit **No** does not authorize research. Missing details, conflicting answers or a changed website need attention. If participation is withdrawn, pause work and alert the study lead immediately.
4. Check **Research Progress** and **Overview**. Do not assume a form submission has been imported merely because it appears in Google Sheets. The scheduled worker and the reviewed application expect different request details, so unattended processing is not confirmed.

### Administrator action only

Under **Administration**, find **Questionnaire response processing**. For an existing response whose processing has been authorized, enter its exact invitation reference and use **Process existing response**. Read both the response status and the research execution result. **This can start research immediately and may incur costs. It is not a lookup button.**

In **Manual review queue**, compare the original invitation, website, respondent information and recorded decision. If evidence resolves an ambiguity and the study permits proceeding, add a factual review note and choose **Resolve response and start research**. Never change a No into Yes or infer consent from interest. Leave unresolved conflicts for the study lead. An administrator review does not override Engine’s consent checks. If Engine blocks a job on consent or identity, leave it blocked and ask a maintainer to investigate. Do not edit the linked spreadsheet to force a match.

## 8. Follow the research and inspect evidence

1. Open **Research Progress** in Outreach. Match the company and original recipient. Read **Research**, **Review** and **Delivery** independently. If an older job is missing, ask a maintainer to locate it by its existing reference before starting anything new.
2. Once an authorized job is picked up, the worker checks for existing Engine work before starting or advancing an analysis. The Engine examines the approved public website and returns research evidence. No separate manual Engine experiment is required.
3. If asked to inspect the evidence, open the approved Engine dashboard. Under **Properties**, select the matching business and verify its domain. If missing, try **Refresh Properties**. Do not create another property to force a match.
4. In **Website Audit**, inspect the saved **Crawl & Evidence Summary** and **Content Evidence**. Compare pages successfully analyzed with pages discovered. A web response is not necessarily usable content. Review page URLs and supporting text before accepting a claim. Insufficient evidence is a limitation, not a poor performance score.

| Research state | What to do |
| --- | --- |
| QUEUED or RUNNING | Work is waiting or underway. Keep the reference and check for progress on the same job. |
| RETRY_PENDING | A later attempt may be needed. Check worker activity rather than launching a replacement. |
| BLOCKED_CONSENT | Stop. Ask the administrator to check the decision, scope and any withdrawal. |
| BLOCKED_CONFIGURATION or FAILED | Give the maintainer the stage, time and error through a restricted channel. Do not submit another form. |
| COMPLETED | Look for a separate report download and review status. Research completion alone does not release a document. |

Engine's **Teacher Pipeline**, **Experiment Lab**, **GEO Predictor** and **Citation Tests** are separate research tools. **Social Media Track**, **Publishing Queue** and **Content History** are not the participant report queue. Do not launch new analysis, publish material or modify a property as part of routine invitation follow-up.

## 9. Review the report and confirm delivery

1. When the report worker has converted a valid result into a Word document, **Download DOCX** appears in **Research Progress**. If no document is available, ask the maintainer to check the report stage for the existing job.
2. Open the current file privately. Compare the report with the invited organization, domain and study scope. Check that findings cite evidence, recommendations match the actual pages, limitations are visible and no other participant's information appears.
3. If corrections are needed, an ADMIN or APPROVER selects **Request changes**, describes the issue and confirms. This records the decision; it does not automatically rewrite the file. Ask the maintainer to prepare a corrected version. Download and review it again.
4. If the report is ready and release is authorized, verify its displayed SHA-256 fingerprint has not changed since download. Choose **Approve this exact DOCX**. Approval applies only to this version. A locally edited copy is not the approved report.
5. Check **Delivery** separately. The report delivery worker needs an enabled connection to Microsoft Graph, a valid approval and the original invitation recipient. It does not automatically redirect to a different form respondent. The dashboard approval is not itself an email send.

**ACCEPTED** in Delivery means the provider accepted the message, not that it reached the inbox. **BLOCKED**, a missing status or an uncertain send requires a check of the delivery record. Do not send a second copy manually while the first attempt is unresolved.

## 10. Resolve common problems

| What you see | Safe next step |
| --- | --- |
| Sign-in failed or session expired | Sign in again at the approved address. After repeated failures, wait 15 minutes and contact the administrator. Never share passwords. |
| Sender unavailable or review disabled | Check the selection, role, saved sender name and reply-to identity. Ask an ADMIN to resolve missing sender details. |
| Generation stopped or counts differ | Open Generation details. If finalization is explicitly stalled and **Recover saved finalization** appears, an authorized operator can rebuild from saved rows. Otherwise escalate the existing batch ID. |
| Wrong draft or mistaken confirmation | For an eligible unused draft, **Discard Batch** moves it to the audit archive. For an incorrect manual send record, an ADMIN can use **Correct sent confirmation** with a reason. Neither action recalls email. |
| Form or report appears stuck | Check the last worker run and exact stage. Ask an ADMIN to verify the response, or a maintainer to reconcile the existing job. Do not create a duplicate. |
| Wrong recipient, disputed consent or possible data exposure | Stop further sends and research. Notify the project lead promptly using the approved private channel. Follow institutional incident procedures. |

### Before leaving a session

Record only the minimum needed for the next authorized operator: batch or job reference, completed groups, outstanding decisions and who owns the next step. Store this in the team's restricted workspace. Do not include private links, raw form answers or downloaded workbooks in a public issue. Sign out and follow the study's retention rules for local copies.
