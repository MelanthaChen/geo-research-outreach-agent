(() => {
  let refreshTimer;
  const STATUS_LABELS = {
    NOT_ATTEMPTED: 'Not attempted', QUEUED: 'Queued', PROCESSING: 'Processing',
    EMAIL_FOUND: 'Email found', NO_PUBLIC_EMAIL_FOUND: 'No public email found',
    CONTACT_FORM_ONLY: 'Contact form only', ACCESS_BLOCKED: 'Access blocked',
    ROBOTS_DENIED: 'Robots denied', RATE_LIMITED: 'Rate limited', FETCH_FAILED: 'Fetch failed',
    EXTRACTION_FAILED: 'Extraction failed', PURPOSE_REJECTED: 'Purpose rejected',
    EVIDENCE_REJECTED: 'Evidence rejected', MANUAL_REVIEW_REQUIRED: 'Manual review required',
    RETRY_PENDING: 'Retry pending', COMPLETED: 'Completed', PAUSED: 'Paused', CANCELLED: 'Cancelled'
  };
  const active = status => ['RUNNING', 'PAUSED'].includes(status);
  const total = counts => Object.values(counts || {}).reduce((sum, value) => sum + value, 0);
  const label = value => STATUS_LABELS[value] || String(value || 'Unknown').replaceAll('_', ' ').toLowerCase();

  function metricCards(data) {
    const grid = el('div', undefined, 'cards');
    for (const [title, value] of [
      ['Scope A · saved contact page', data.scopes.A],
      ['Scope B · no known contact page', data.scopes.B],
      ['Scope C · existing rejected email', data.scopes.C],
      ['Runner', data.runner_status]
    ]) {
      const card = el('div', undefined, 'card'); card.append(el('span', title), el('strong', String(value ?? 'Unknown'))); grid.append(card);
    }
    return grid;
  }

  function campaignCard(row, host, refresh) {
    const card = el('section', undefined, 'card contact-campaign');
    const counts = row.counts || {};
    const found = row.emails_discovered || 0;
    const attempted = row.attempted || 0;
    card.append(el('h3', `${label(row.scope)} · ${label(row.status)}`),
      el('p', `${row.id} · Started ${row.started_at || row.created_at}`),
      el('p', `${row.attempted_candidates ?? attempted}/${total(counts)} candidates attempted · ${row.remaining} remaining · ${found} distinct public emails found · ${row.new_contacts_persisted} new contacts saved · ${row.existing_contacts_revalidated||0} existing contacts revalidated · ${row.newly_invitation_ready_candidates||0} newly invitation-ready · ${row.manual_review_required} manual review`),
      el('p', `${row.actual_http_requests||0} actual HTTP requests · Last checkpoint: ${row.last_checkpoint_at || 'not yet recorded'} · ${row.concurrency} workers · ${row.domain_delay_seconds}s per domain · Provider/API spend $${row.provider_api_spend_usd||'0.00'}`));
    const reasons = Object.entries(counts).filter(([state]) => !['QUEUED', 'PROCESSING', 'RETRY_PENDING'].includes(state));
    if (reasons.length) card.append(el('p', 'Outcomes: ' + reasons.map(([state, count]) => `${label(state)} ${count}`).join(' · ')));
    const controls = el('div', undefined, 'contact-actions');
    if (row.status === 'RUNNING') {
      const pause = el('button', 'Pause', 'secondary'); pause.onclick = () => act(row.id, 'pause', refresh); controls.append(pause);
      const cancel = el('button', 'Cancel', 'secondary'); cancel.onclick = () => { if (confirm('Cancel this collection campaign? Completed findings and audit history will remain.')) act(row.id, 'cancel', refresh); }; controls.append(cancel);
    } else if (row.status === 'PAUSED') {
      const resume = el('button', 'Resume'); resume.onclick = () => act(row.id, 'resume', refresh); controls.append(resume);
      const cancel = el('button', 'Cancel', 'secondary'); cancel.onclick = () => { if (confirm('Cancel this campaign? Completed findings and audit history will remain.')) act(row.id, 'cancel', refresh); }; controls.append(cancel);
    }
    const view = el('button', 'Review results', 'quiet'); view.onclick = () => loadItems(row.id, card); controls.append(view);
    card.append(controls); host.append(card);
  }

  async function act(id, action, refresh) {
    try { await api(`admin/contact-discovery/campaigns/${encodeURIComponent(id)}/${action}`, {method:'POST', body:'{}'}); message(`Contact discovery ${action} recorded.`); await refresh(); }
    catch (error) { message(error.message); }
  }

  async function loadItems(id, card) {
    let host=card.querySelector('.contact-results');if(!host){host=el('section',undefined,'contact-results');card.append(host)}host.replaceChildren(el('p','Loading campaign results…'));
    try {
      const status = host.dataset.status || '', findingStatus=host.dataset.findingStatus||'';
      const data = await (await api(`admin/contact-discovery/campaigns/${encodeURIComponent(id)}/items?page=1&page_size=100${status ? `&status=${encodeURIComponent(status)}` : ''}${findingStatus?`&finding_status=${encodeURIComponent(findingStatus)}`:''}`)).json();
      host.replaceChildren();
      const select = el('select');
      [['','All outcomes'], ...Object.keys(STATUS_LABELS).map(key=>[key,label(key)])].forEach(([value,text])=>{const option=el('option',text);option.value=value;select.append(option)});
      select.value=status;select.onchange=()=>{host.dataset.status=select.value;loadItems(id,card)};
      const findingSelect=el('select');[['','All finding decisions'],['PERSISTED','New contact saved'],['REVALIDATED','Existing contact revalidated'],['REJECTED','Rejected by validation'],['MANUAL_REVIEW_REQUIRED','Needs manual review']].forEach(([value,text])=>{const option=el('option',text);option.value=value;findingSelect.append(option)});
      findingSelect.value=findingStatus;findingSelect.onchange=()=>{host.dataset.findingStatus=findingSelect.value;loadItems(id,card)};
      host.append(el('h4', `Candidate results · ${data.total}`), select, findingSelect);
      const table=el('table'),head=el('tr'),body=el('tbody');
      ['Candidate','Outcome','Attempts / checkpoint','Evidence and disposition'].forEach(value=>head.append(el('th',value)));table.append(head,body);
      for(const row of data.rows){
        const tr=el('tr');tr.append(el('td',`${row.name} · ${row.candidate_id}`),el('td',label(row.status)),el('td',`${row.attempts} · ${row.last_attempt_at||'not attempted'}${row.error_detail?`\n${row.error_detail}`:''}`));
        const details=el('td');
        if(!row.findings.length)details.textContent='No email finding saved.';
        for(const finding of row.findings){
          const block=el('details');block.append(el('summary',`${finding.email} · ${label(finding.review_status)}`),
            el('p',`${finding.extraction_method} · ${finding.source_domain} · purpose ${finding.purpose_classification} · kind ${finding.contact_kind} · ${finding.verification_result}`),
            el('p',finding.source_url),el('blockquote',finding.evidence),el('p',`Context: ${finding.context||'None saved'}${finding.rejection_reason?` · ${finding.rejection_reason}`:''}`));details.append(block);
        }
        tr.append(details);body.append(tr);
      }
      const wrap=el('div',undefined,'table-wrap');wrap.append(table);host.append(wrap);
      host.append(el('p',`Showing ${data.rows.length} of ${data.total}. Findings preserve the exact public address, source URL, evidence excerpt, context, extraction method, purpose classification and validation result.`));
    } catch(error) { host.replaceChildren(el('p',`Unable to load results: ${error.message}`)); }
  }

  window.loadContactDiscoveryPage = async function(host) {
    clearInterval(refreshTimer); host.replaceChildren(el('p','Loading contact discovery status…'));
    let data;
    try { data = await (await api('admin/contact-discovery')).json(); }
    catch(error) { host.replaceChildren(el('section',`Contact discovery is unavailable: ${error.message}`,'card')); return; }
    host.replaceChildren();
    host.append(el('p','Discover public business email addresses from verified official websites. This workflow is independent of personalization, invitations and research. It does not use an LLM, submit contact forms, or send email. Collection is disabled until deployment configuration explicitly enables it.'), metricCards(data));
    const limits=el('section',undefined,'card');limits.append(el('h2','Bounded 100-candidate pilot · Scope A'),el('p',`Up to ${data.pilot.total_http_requests_upper_bound} HTTP requests maximum, concurrency ${data.pilot.max_concurrency}, at least ${data.pilot.minimum_domain_delay_seconds}s between requests to the same domain, four pages per candidate. Browser rendering: ${data.browser_enabled?'enabled with an additional same-site request cap':'off; JavaScript-only pages go to manual review'}. Provider/API spend: $0.00. Website owners may receive requests; limits do not guarantee discovery.`));
    limits.append(el('p',`Runner: ${data.runner_status}. ${data.enabled?'Explicit Start is available.':'No collection can start; OUTREACH_CONTACT_DISCOVERY_ENABLED is off.'}`));
    const form=el('form',undefined,'contact-start-form');
    const scopeLabel=el('label','Collection scope');const scope=el('select');
    for(const [key,text] of [['A','A · Verified/qualified, no stored email, saved CONTACT_PAGE'],['B','B · Verified/qualified, no stored email, no known contact-page URL'],['C','C · Existing email fails current evidence/purpose/kind checks']]){const option=el('option',text);option.value=key;scope.append(option)}scopeLabel.append(scope);
    const limitLabel=el('label','Candidate limit');const limit=el('input');limit.type='number';limit.min='1';limit.max='5000';limit.value='100';limitLabel.append(limit);
    const concurrencyLabel=el('label','Maximum concurrency');const concurrency=el('input');concurrency.type='number';concurrency.min='1';concurrency.max='5';concurrency.value='2';concurrencyLabel.append(concurrency);
    const paceLabel=el('label','Minimum delay per domain (seconds)');const pace=el('input');pace.type='number';pace.min='2';pace.max='120';pace.value='3';paceLabel.append(pace);
    const start=el('button','Start collection');start.disabled=!data.enabled;
    form.append(scopeLabel,limitLabel,concurrencyLabel,paceLabel,start);form.onsubmit=async event=>{event.preventDefault();if(!data.enabled)return;if(!confirm(`Start ${limit.value} candidates from scope ${scope.value}? This will make bounded public website requests. It will not generate invitations or send email.`))return;start.disabled=true;try{await api('admin/contact-discovery/campaigns',{method:'POST',body:JSON.stringify({scope:scope.value,candidate_limit:Number(limit.value),concurrency:Number(concurrency.value),domain_delay_seconds:Number(pace.value)})});message('Contact discovery campaign started.');await window.loadContactDiscoveryPage(host)}catch(error){message(error.message);start.disabled=!data.enabled}};
    limits.append(form);host.append(limits);
    const history=el('section',undefined,'contact-campaign-history');history.append(el('h2','Campaign history'));host.append(history);
    for(const row of data.campaigns||[])campaignCard(row,history,()=>window.loadContactDiscoveryPage(host));
    if(!(data.campaigns||[]).length)history.append(el('p','No collection campaign has been created.'));
    if((data.campaigns||[]).some(row=>active(row.status)))refreshTimer=setInterval(()=>window.loadContactDiscoveryPage(host),10000);
  };
})();
