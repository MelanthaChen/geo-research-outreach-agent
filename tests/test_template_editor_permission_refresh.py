from pathlib import Path


def test_admin_role_refreshes_template_edit_permission_after_session_load():
    source = (Path(__file__).parents[1] / 'src/outreach_v2/static/app.js').read_text()
    workspace = source.split('function showWorkspace(data){', 1)[1].split('\nfunction ', 1)[0]
    template = source.split('async function loadEmailTemplates(other){', 1)[1].split('\nasync function ', 1)[0]

    assert 'window.refreshTemplateEditorPermission?.()' in workspace
    assert "canEdit=currentRole==='ADMIN'" in template
    assert 'editMode.disabled=!canEdit' in template
    assert 'window.refreshTemplateEditorPermission?.();mode=next' in template
    assert 'save.disabled=!canEdit||!dirty' in template
