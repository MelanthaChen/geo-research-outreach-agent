from pathlib import Path


def test_admin_edit_availability_is_not_gated_by_template_field_validation():
    source = (Path(__file__).parents[1] / 'src/outreach_v2/static/app.js').read_text()
    workspace = source.split('function showWorkspace(data){', 1)[1].split('\nfunction ', 1)[0]
    template = source.split('async function loadEmailTemplates(other){', 1)[1].split('\nasync function ', 1)[0]
    session_startup = source.split('(async()=>{try{', 1)[1].split('})();', 1)[0]

    assert "currentRole=data.role||''" in workspace
    assert 'showWorkspace(await res.json());await loadPage(current)' in session_startup
    assert "const data=await(await api('admin/email-templates')).json(),canEdit=currentRole==='ADMIN'" in template
    assert 'editMode.disabled=!canEdit;' in template
    assert 'invitationContracts' not in template
    assert "const actual=tokenSequence(bodyText())" in template
    assert 'Save blocked: fixed personalization fields' in template
