"""The settings page grouped by what each setting is about (usability M12).

The form had 35 fields under five headings that mixed things up: "Visibility" held who sees you and also
hide_read_posts, which is what you see, and the filters page used "Visibility" for what you see. Now the settings page
has five sections with in-page links (Privacy: who sees you; Feed and content: what you see, linking to Blocks &
Filters; Appearance; Email; Time limits), the filters page heads its section "Hide from your feed", and the profile
page folds its four extra field pairs behind "Add a profile field" until one is filled in. No field was added, removed
or renamed.
"""
import re
from pathlib import Path

import pytest

from app import db
from app.models import Site, User
from app.user.forms import SettingsForm
from tests.conftest import forget_login
from tests.factories import make_instance, make_user
from tests.test_user_settings import csrf, settings_payload

pytestmark = pytest.mark.usefixtures('site')

TEMPLATES = Path(__file__).resolve().parent.parent / 'app' / 'templates' / 'user'
SECTIONS = {
    'privacy': {'searchable', 'indexable', 'profile_in_search', 'show_subscribed_communities', 'profile_community_posts',
                'profile_comments', 'profile_followers', 'manually_approves_followers', 'accept_private_messages',
                'federate_votes', 'microblog_feed', 'microblog_privacy'},
    'feed': {'read_languages', 'hide_read_posts', 'home_followed_tags', 'default_sort', 'default_comment_sort', 'default_filter',
             'page_length', 'feed_auto_follow', 'feed_auto_leave'},
    'appearance': {'interface_language', 'theme', 'compaction', 'font', 'allow_community_themes',
                   'show_instance_details', 'markdown_editor', 'low_bandwidth_mode', 'keyboard_shortcuts',
                   'code_style', 'additional_css'},
    'email': {'newsletter', 'email_unread'},
    'time': {'max_hours_per_day', 'max_hours_change_restriction'},
}


@pytest.fixture
def member(app, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the pages render form.csrf_token
    db.session.get(Site, 1).private_instance = False
    db.session.commit()
    local = make_instance('test.piefed.local', software='piefed')
    assert make_user(local, 'founder', local=True).id == 1
    user = make_user(local, 'tidy', local=True)
    forget_login()
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    return client, user


def _sections(html):
    found = {}
    for key, body in re.findall(r'<section id="([a-z]+)" aria-labelledby="\1-heading">(.*?)</section>', html, re.S):
        # a field by its inputs' names, or by its id: read_languages has no inputs while no language is stored
        found[key] = (set(re.findall(r'name="([a-z_]+)"', body)) | set(re.findall(r'id="(read_languages)"', body))) \
            - {'csrf_token'}
    return found


def test_every_field_of_the_form_is_in_exactly_one_section(app, member):
    client, _user = member
    html = client.get('/user/settings').get_data(as_text=True)
    sections = _sections(html)
    assert sections == SECTIONS
    with app.test_request_context():
        fields = {field.name for field in SettingsForm(meta={'csrf': False})} - {'submit'}
    # in the form class but never drawn on this page, before the regrouping either: Blocks & Filters has its own
    # 'ui' is drawn only where the modern UI is offered, in Appearance (tests/test_modern_ui.py); 'profiles_layout'
    # only on the modern settings page (modern UI P4: profile layouts are the modern profile's), as is
    # 'reading_style' (calm reading §8: its Calm style changes only the modern UI)
    never_shown = {'nsfw', 'nsfl', 'ignore_bots', 'reply_collapse_threshold', 'reply_hide_threshold', 'ui',
                   'profiles_layout', 'reading_style'}
    assert set().union(*SECTIONS.values()) == fields - never_shown


def test_the_page_links_to_each_section_in_order(member):
    html = member[0].get('/user/settings').get_data(as_text=True)
    nav = re.search(r'<nav aria-label="Settings sections".*?</nav>', html, re.S).group(0)
    assert re.findall(r'href="#([a-z]+)"', nav) == ['privacy', 'feed', 'appearance', 'email', 'time']
    assert [html.index(f'id="{key}-heading"') for key in SECTIONS] == sorted(
        html.index(f'id="{key}-heading"') for key in SECTIONS)
    assert '<h2 class="h5" id="privacy-heading">Privacy: who sees you</h2>' in html
    assert '<h2 class="h5" id="feed-heading">Feed and content: what you see</h2>' in html


def test_what_you_see_links_to_the_filters(member):
    feed = re.search(r'<section id="feed".*?</section>', member[0].get('/user/settings').get_data(as_text=True),
                     re.S).group(0)
    assert '<a href="/user/settings/filters">Hide bots, NSFW posts, keywords and people: Blocks & Filters</a>' \
        in feed


def test_saving_still_works(app, member):
    client, user = member
    response = client.post('/user/settings', data=settings_payload(csrf(app, client), hide_read_posts='y'))
    assert response.status_code == 302
    db.session.expire_all()
    assert db.session.get(User, user.id).hide_read_posts is True


def test_visibility_no_longer_means_two_things():
    assert "_('Visibility')" not in (TEMPLATES / 'edit_settings.html').read_text()
    filters = (TEMPLATES / 'filters.html').read_text()
    assert "_('Visibility')" not in filters and "<h5>{{ _('Hide from your feed') }}</h5>" in filters


def test_the_filters_page_heads_what_you_see(member):
    html = member[0].get('/user/settings/filters').get_data(as_text=True)
    assert '<h5>Hide from your feed</h5>' in html


def _profile(member):
    client, user = member
    return client.get(f'/u/{user.link()}/profile').get_data(as_text=True)


def test_the_extra_fields_are_folded_until_used(member):
    html = _profile(member)
    details = re.search(r'<details class="mt-2 mb-3" id="extra_fields"[^>]*>', html).group(0)
    assert ' open' not in details
    assert '<summary>Add a profile field</summary>' in html
    assert 'name="extra_label_1"' in html and 'name="extra_text_4"' in html   # still in the form


def test_a_filled_field_keeps_them_open(member):
    from app.models import UserExtraField
    client, user = member
    db.session.add(UserExtraField(user_id=user.id, label='Pronouns', text='they/them'))
    db.session.commit()
    html = _profile(member)
    assert re.search(r'<details class="mt-2 mb-3" id="extra_fields" open>', html)
    assert '<summary>Profile fields</summary>' in html


def test_a_find_a_setting_box_the_script_shows(member):
    """settings_search.js narrows the page as one types. The box is drawn hidden, has no name, so nothing extra is
    sent with the form, and its status line is read out."""
    html = member[0].get('/user/settings').get_data(as_text=True)
    box = re.search(r'<div class="mb-3 settings_search" hidden>(.*?)</div>', html, re.S).group(1)
    assert '<label class="form-label" for="settings-search">Find a setting</label>' in box
    field = re.search(r'<input type="search"[^>]*>', box).group(0)
    assert 'id="settings-search"' in field and 'name=' not in field
    assert 'aria-live="polite"' in box and 'data-many="{n} settings match."' in box
    assert 'js/settings_search.js' in html
    assert html.index('settings_search" hidden') < html.index('<section id="privacy"')
