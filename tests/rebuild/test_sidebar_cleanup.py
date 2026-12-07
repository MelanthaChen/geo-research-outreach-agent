from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[2]


def test_sidebar_contains_only_the_seven_core_pages_in_order():
    html = (ROOT / 'src/outreach_v2/static/index.html').read_text()
    nav = re.search(r'<nav>(.*?)</nav>', html).group(1)
    labels = re.findall(r'<button[^>]*data-page="[^"]+"[^>]*>(.*?)</button>', nav)
    assert labels == [
        'Overview', 'Email Templates', 'Companies & hotels', 'Invitations', 'Research Progress',
        'Administration', 'Settings',
    ]
    assert 'class="hidden"' in nav  # Existing role-based restrictions remain in place.


def test_removed_pages_have_no_frontend_routes_shortcuts_or_initializers():
    html = (ROOT / 'src/outreach_v2/static/index.html').read_text()
    app = (ROOT / 'src/outreach_v2/static/app.js').read_text()
    for page_name in ('contact-discovery', 'gpt-personalization', 'obsolete-demo'):
        assert f'data-page="{page_name}"' not in html
        assert f"name==='{page_name}'" not in app
    assert 'contact-discovery.js' not in html
    assert not (ROOT / 'src/outreach_v2/static/contact-discovery.js').exists()
    assert 'Open GPT Personalization' not in app
    assert 'loadPersonalizationBatch' not in app
    assert 'loadObsoleteDemo' not in app
