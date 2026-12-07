from pathlib import Path


def test_admin_role_refreshes_template_editor_permission_after_session_load():
    source = (Path(__file__).parents[1] / 'src/outreach_v2/static/app.js').read_text()
    workspace = source.split('function showWorkspace(data){', 1)[1].split('\nfunction ', 1)[0]
    template = source.split('async function loadEmailTemplates(other){', 1)[1].split('\nasync function ', 1)[0]
    session_startup = source.split('(async()=>{try{', 1)[1].split('})();', 1)[0]

    assert "currentRole=data.role||''" in workspace
    assert 'window.refreshTemplateEditorPermission?.()' in workspace
    assert 'showWorkspace(await res.json());await loadPage(current)' in session_startup
    assert "canEdit=currentRole==='ADMIN'" in template
    assert 'editMode.disabled=!canEdit' in template
    assert 'window.refreshTemplateEditorPermission?.();mode=next' in template
    assert 'save.disabled=!canEdit||!dirty' in template
    assert 'Save blocked: fixed template fields' in template
