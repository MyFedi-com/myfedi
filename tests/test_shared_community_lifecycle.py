"""Creating and editing a community: make_community and edit_community (app/shared/community.py).

make_community ends by calling edit_community(from_scratch=True), which skips the permission check, the comparison with
the stored images and the language rebuild. from_scratch=False is an ordinary edit. The API is the only caller of
make_community in the app, so the tests that pass SRC_WEB to it, or to edit_community with from_scratch=True, reach
those arms by calling the function directly.

is_image_url sends a real request, so tests leave the image URLs as None or replace it. Replacements go on
app.shared.community, which imported the names. An edit calls is_image_url only for an image it sees as changed, so the
image tests record its calls.
"""
from datetime import timedelta
from types import SimpleNamespace

import pytest
from flask import g
from slugify import slugify
from sqlalchemy import event, text

from app import db
from app.constants import SRC_API, SRC_WEB
from app.models import Community, CommunityMember, File, Language, SiteDomain, Topic, User, utcnow
# the module as well, so a test can wrap the real authorise_api_user
from app.shared import community as community_module
from app.shared.community import edit_community, make_community
from app.storefront import clear_domain_cache, domain_for_host
from app.utils import markdown_to_html, piefed_markdown_to_lemmy_markdown
# aliased, because `make_community` in this file is the app's function and not the row factory
from tests.factories import staff_role, bearer, make_community as make_community_factory, make_community_member, \
    make_instance, make_user, web_ctx


def _burn_a_seed():
    """Use up user id 1, who is always an admin. The community factory also names user 1 and instance 1 in its foreign
    keys."""
    inst = make_instance('burn.test')
    burn = make_user(inst, 'burn')
    assert burn.id == 1, f'expected the burn user at id 1, got {burn.id}'
    return inst


def _seed():
    """alice, a local user who is not an admin, a `community`, and a `bystander` community. The bystander takes
    community id 1, so an id hard-coded in the code would show."""
    _burn_a_seed()
    instance = make_instance('test.piefed.local')
    user = make_user(instance, 'alice', local=True)
    bystander = make_community_factory('bystander', host='bystander.example')
    community = make_community_factory()
    return SimpleNamespace(instance=instance, user=user, community=community, bystander=bystander)


def _api_input(**overrides):
    """An API request's fields, for both functions: only make_community reads `name`, and only edit_community reads
    description, rules, icon_url and banner_url. The image URLs are None so that nothing is fetched."""
    data = {
        'name': 'newcommunity',
        'title': 'A Title',
        'description': 'A description',
        'rules': 'Be nice',
        'icon_url': None,
        'banner_url': None,
        'nsfw': False,
        'restricted_to_mods': False,
        'local_only': False,
        'discussion_languages': [],
        'question_answer': False,
    }
    data.update(overrides)
    return data


class _RecordingDict(dict):
    """An API input that records each key read with `[]` in `reads`, so a test can check a key whose value has no
    visible effect. Reads by `.get()` and `in` are not recorded."""

    def __init__(self, data):
        super().__init__(data)
        self.reads = []

    def __getitem__(self, key):
        self.reads.append(key)
        return super().__getitem__(key)


class _Field:
    """Stands in for a WTForms field, of which the app reads only `.data`."""

    def __init__(self, data):
        self.data = data


def _web_input(**overrides):
    """The create form's fields, for the web arm of both functions: only make_community reads `url` and `ai_generated`,
    and only edit_community reads description and rules. Images are not in the form: they are separate arguments."""
    values = {
        'url': 'newcommunity',
        'community_name': 'A Title',
        'description': 'A description',
        'rules': 'Be nice',
        'nsfw': False,
        'restricted_to_mods': False,
        'local_only': False,
        'languages': [],
        'question_answer': False,
        'ai_generated': False,
    }
    values.update(overrides)
    return SimpleNamespace(**{key: _Field(value) for key, value in values.items()})


class _RecordingInput:
    """Wraps `_web_input`'s form and records the name of each attribute read in `reads`, as _RecordingDict does for the
    API."""

    def __init__(self, form):
        self._form = form
        self.reads = []

    def __getattr__(self, name):
        self.reads.append(name)
        return getattr(self._form, name)


def test_edit_community_api_arm_reads_all_ten_keys_and_authorises_user(
        app, db_session, monkeypatch):
    """The description keeps its `\\r\\n`, which only the web arm converts. The acting user is not returned here, so
    they are seen through the four memoized caches cleared for them."""
    s = _seed()
    raw_description = 'a paragraph\r\nmore text'
    api_input = _RecordingDict(_api_input(title='API Title', description=raw_description,
                                          rules='API rules', nsfw=True,
                                          restricted_to_mods=True, local_only=True,
                                          question_answer=True))
    auth = bearer(s.user)

    authorise_calls = []
    real_authorise_api_user = community_module.authorise_api_user

    def _spy_authorise_api_user(*args, **kwargs):
        authorise_calls.append((args, kwargs))
        return real_authorise_api_user(*args, **kwargs)

    monkeypatch.setattr('app.shared.community.authorise_api_user', _spy_authorise_api_user)

    acting_user_ids = []
    monkeypatch.setattr(
        'app.shared.community.cache.delete_memoized',
        lambda *args, **kwargs: acting_user_ids.append(getattr(args[1], 'id', args[1])))

    result = edit_community(api_input, s.community, SRC_API, auth, from_scratch=True)

    assert sorted(api_input.reads) == sorted([
        'title', 'description', 'rules', 'icon_url', 'banner_url', 'nsfw',
        'restricted_to_mods', 'local_only', 'discussion_languages', 'question_answer'])
    assert authorise_calls == [((auth,), {'return_type': 'model'})]
    assert acting_user_ids == [s.user.id] * 4
    assert result is s.community
    assert s.community.title == 'API Title'
    assert s.community.description == raw_description
    assert s.community.description_html == markdown_to_html(raw_description)
    assert s.community.rules == 'API rules'
    assert s.community.nsfw is True
    assert s.community.restricted_to_mods is True
    assert s.community.local_only is True
    assert s.community.question_answer is True


def test_edit_community_web_arm_reads_all_fields_and_converts_description(
        app, db_session, monkeypatch):
    """The description's `\\r\\n` is converted, unlike the API's. The acting user is seen through the four memoized
    caches cleared for them, and is reduced to an id at once because `current_user` is unbound after the request."""
    s = _seed()
    calls = []
    monkeypatch.setattr('app.shared.community.process_upload',
                        lambda *a, **kw: calls.append((a, kw)))
    acting_user_ids = []
    monkeypatch.setattr(
        'app.shared.community.cache.delete_memoized',
        lambda *args, **kwargs: acting_user_ids.append(getattr(args[1], 'id', args[1])))
    raw_description = 'a paragraph\r\nmore text'
    web_input = _RecordingInput(
        _web_input(community_name='Web Title', description=raw_description,
                   rules='Web rules', nsfw=True, restricted_to_mods=True,
                   local_only=True, question_answer=True))

    with web_ctx(app, s.user):
        result = edit_community(web_input, s.community, SRC_WEB, from_scratch=True)

    assert sorted(web_input.reads) == sorted([
        'community_name', 'description', 'rules', 'nsfw', 'restricted_to_mods',
        'local_only', 'languages', 'question_answer'])
    assert acting_user_ids == [s.user.id] * 4
    assert result is s.community
    assert calls == []
    assert s.community.title == 'Web Title'
    assert s.community.description == piefed_markdown_to_lemmy_markdown(raw_description)
    assert s.community.description != raw_description
    assert s.community.rules == 'Web rules'
    assert s.community.nsfw is True
    assert s.community.restricted_to_mods is True
    assert s.community.local_only is True
    assert s.community.question_answer is True


def test_edit_community_web_arm_processes_uploaded_icon_via_process_upload(
        app, db_session, monkeypatch):
    """process_upload answers None here, so no image URL is checked or stored."""
    s = _seed()
    calls = []
    monkeypatch.setattr('app.shared.community.process_upload',
                        lambda *a, **kw: calls.append((a, kw)))
    web_input = _web_input()

    with web_ctx(app, s.user):
        edit_community(web_input, s.community, SRC_WEB, uploaded_icon_file='FAKE_ICON_FILE',
                       from_scratch=True)

    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args == ('FAKE_ICON_FILE',)
    assert kwargs == {'destination': 'communities'}


def test_edit_community_web_arm_processes_uploaded_banner_via_process_upload(
        app, db_session, monkeypatch):
    s = _seed()
    calls = []
    monkeypatch.setattr('app.shared.community.process_upload',
                        lambda *a, **kw: calls.append((a, kw)))
    web_input = _web_input()

    with web_ctx(app, s.user):
        edit_community(web_input, s.community, SRC_WEB, uploaded_banner_file='FAKE_BANNER_FILE',
                       from_scratch=True)

    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args == ('FAKE_BANNER_FILE',)
    assert kwargs == {'destination': 'communities'}


def _make_site_admin(user):
    """Give `user` the built-in role named 'Admin'."""
    from app.models import Role, role_grant
    role = Role(name='Admin', built_in=True)
    db.session.add(role)
    db.session.commit()
    db.session.execute(role_grant.insert().values(user_id=user.id, role_id=role.id))
    db.session.commit()
    return role


def _make_site_staff(user):
    """Give `user` the Staff role, an ordinary role whose rights are the permissions it holds."""
    from app.models import Role, role_grant
    role = staff_role()
    db.session.add(role)
    db.session.commit()
    db.session.execute(role_grant.insert().values(user_id=user.id, role_id=role.id))
    db.session.commit()
    return role


def _seed_und_language():
    """The 'und' (undetermined) language, which both functions add to every community that lacks it."""
    und = Language(code='und', name='Undetermined')
    db.session.add(und)
    db.session.commit()
    return und


def test_edit_community_permission_guard_moderator_not_admin_is_admitted(
        app, db_session, monkeypatch):
    s = _seed()
    _seed_und_language()
    make_community_member(s.user, s.community, is_moderator=True)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)
    api_input = _api_input(title='Modded Title')

    result = edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=False)

    assert result == s.user.id
    assert s.community.title == 'Modded Title'


def test_edit_community_permission_guard_admin_not_member_is_admitted(
        app, db_session, monkeypatch):
    s = _seed()
    _seed_und_language()
    _make_site_admin(s.user)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)
    # The text is its moderators' (tests/test_community_text.py), so the settings show the admin was let in
    api_input = _api_input(title=s.community.title, description=s.community.description, rules=s.community.rules,
                           restricted_to_mods=True)

    result = edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=False)

    assert result == s.user.id
    assert s.community.restricted_to_mods is True


def test_edit_community_permission_guard_neither_raises_and_leaves_community_untouched(
        app, db_session):
    """Every field is given a new value, so a write made before the refusal would show."""
    s = _seed()

    def _row_fields():
        return (s.community.title, s.community.description,
                s.community.description_html, s.community.rules,
                s.community.nsfw, s.community.restricted_to_mods,
                s.community.local_only, s.community.question_answer)

    before = _row_fields()
    api_input = _api_input(title='Should Not Land', description='Nor should this',
                           rules='Nor these', nsfw=True, restricted_to_mods=True,
                           local_only=True, question_answer=True)

    with pytest.raises(Exception, match='incorrect_login'):
        edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=False)

    assert before[0] != 'Should Not Land'
    assert _row_fields() == before


def test_edit_community_permission_guard_staff_alone_is_admitted(app, db_session):
    s = _seed()
    _make_site_staff(s.user)
    api_input = _api_input(title=s.community.title, description=s.community.description, rules=s.community.rules,
                           restricted_to_mods=True)

    edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=False)

    assert s.community.restricted_to_mods is True


def test_edit_community_icon_block_no_icon_id_marks_changed_without_delete(
        app, db_session, monkeypatch):
    s = _seed()
    _seed_und_language()
    make_community_member(s.user, s.community, is_moderator=True)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)
    image_url_calls = []
    monkeypatch.setattr('app.shared.community.is_image_url',
                        lambda url: image_url_calls.append(url) or False)
    delete_calls = []
    monkeypatch.setattr(File, 'delete_from_disk', lambda self, *a, **kw: delete_calls.append(self.id))
    assert s.community.icon_id is None
    api_input = _api_input(icon_url='https://icon.example/candidate.png', banner_url=None)

    edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=False)

    assert image_url_calls == ['https://icon.example/candidate.png']
    assert delete_calls == []
    assert s.community.icon_id is None


def test_edit_community_icon_block_icon_url_matches_source_url_no_change(
        app, db_session, monkeypatch):
    s = _seed()
    _seed_und_language()
    make_community_member(s.user, s.community, is_moderator=True)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)
    icon_file = File(source_url='https://icon.example/original.png',
                     file_path='app/static/media/communities/thumb.png')
    db.session.add(icon_file)
    db.session.commit()
    s.community.icon_id = icon_file.id
    db.session.commit()
    image_url_calls = []
    monkeypatch.setattr('app.shared.community.is_image_url',
                        lambda url: image_url_calls.append(url) or False)
    delete_calls = []
    monkeypatch.setattr(File, 'delete_from_disk', lambda self, *a, **kw: delete_calls.append(self.id))
    api_input = _api_input(icon_url=icon_file.source_url, banner_url=None)

    edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=False)

    assert image_url_calls == []
    assert delete_calls == []
    assert s.community.icon_id == icon_file.id


def test_edit_community_icon_block_icon_url_matches_medium_url_no_change(
        app, db_session, monkeypatch):
    s = _seed()
    _seed_und_language()
    make_community_member(s.user, s.community, is_moderator=True)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)
    icon_file = File(source_url='https://icon.example/original.png',
                     file_path='app/static/media/communities/thumb.png')
    db.session.add(icon_file)
    db.session.commit()
    s.community.icon_id = icon_file.id
    db.session.commit()
    medium_url = icon_file.medium_url()
    assert medium_url != icon_file.source_url, 'test setup must diverge source_url from medium_url'
    image_url_calls = []
    monkeypatch.setattr('app.shared.community.is_image_url',
                        lambda url: image_url_calls.append(url) or False)
    delete_calls = []
    monkeypatch.setattr(File, 'delete_from_disk', lambda self, *a, **kw: delete_calls.append(self.id))
    api_input = _api_input(icon_url=medium_url, banner_url=None)

    edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=False)

    assert image_url_calls == []
    assert delete_calls == []
    assert s.community.icon_id == icon_file.id


def test_edit_community_icon_block_icon_url_matches_neither_clears_and_deletes(
        app, db_session, monkeypatch):
    s = _seed()
    _seed_und_language()
    make_community_member(s.user, s.community, is_moderator=True)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)
    icon_file = File(source_url='https://icon.example/original.png',
                     file_path='app/static/media/communities/thumb.png')
    db.session.add(icon_file)
    db.session.commit()
    s.community.icon_id = icon_file.id
    db.session.commit()
    image_url_calls = []
    monkeypatch.setattr('app.shared.community.is_image_url',
                        lambda url: image_url_calls.append(url) or False)
    delete_calls = []
    monkeypatch.setattr(File, 'delete_from_disk', lambda self, *a, **kw: delete_calls.append(self.id))
    api_input = _api_input(icon_url='https://icon.example/totally-different.png', banner_url=None)

    edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=False)

    assert image_url_calls == ['https://icon.example/totally-different.png']
    assert delete_calls == [icon_file.id]
    assert s.community.icon_id is None
    # no orphaned row is left behind
    assert db.session.get(File, icon_file.id) is None


def test_edit_community_icon_block_orphaned_icon_id_clears_without_delete(
        app, db_session, monkeypatch):
    """The File row is gone by the time it is looked up, as after a concurrent delete, while the loaded `community.icon`
    still has it. The dead id must be cleared all the same. Only lookups of a File answer None."""
    s = _seed()
    _seed_und_language()
    make_community_member(s.user, s.community, is_moderator=True)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)
    icon_file = File(source_url='https://icon.example/original.png',
                     file_path='app/static/media/communities/thumb.png')
    db.session.add(icon_file)
    db.session.commit()
    s.community.icon_id = icon_file.id
    db.session.commit()
    image_url_calls = []
    monkeypatch.setattr('app.shared.community.is_image_url',
                        lambda url: image_url_calls.append(url) or False)
    delete_calls = []
    monkeypatch.setattr(File, 'delete_from_disk', lambda self, *a, **kw: delete_calls.append(self.id))

    _real_session_get = db.session.get

    def _file_is_missing(entity, ident, *args, **kwargs):
        if entity is File:
            return None
        return _real_session_get(entity, ident, *args, **kwargs)

    monkeypatch.setattr(db.session, 'get', _file_is_missing)
    api_input = _api_input(icon_url='https://icon.example/totally-different.png', banner_url=None)

    edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=False)

    assert image_url_calls == ['https://icon.example/totally-different.png']
    assert delete_calls == []
    assert s.community.icon_id is None


def test_edit_community_banner_block_no_image_id_marks_changed_without_delete(
        app, db_session, monkeypatch):
    s = _seed()
    _seed_und_language()
    make_community_member(s.user, s.community, is_moderator=True)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)
    image_url_calls = []
    monkeypatch.setattr('app.shared.community.is_image_url',
                        lambda url: image_url_calls.append(url) or False)
    delete_calls = []
    monkeypatch.setattr(File, 'delete_from_disk', lambda self, *a, **kw: delete_calls.append(self.id))
    assert s.community.image_id is None
    api_input = _api_input(icon_url=None, banner_url='https://banner.example/candidate.png')

    edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=False)

    assert image_url_calls == ['https://banner.example/candidate.png']
    assert delete_calls == []
    assert s.community.image_id is None


def test_edit_community_banner_block_banner_url_matches_source_url_no_change(
        app, db_session, monkeypatch):
    s = _seed()
    _seed_und_language()
    make_community_member(s.user, s.community, is_moderator=True)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)
    banner_file = File(source_url='https://banner.example/original.png',
                       file_path='app/static/media/communities/banner.png')
    db.session.add(banner_file)
    db.session.commit()
    s.community.image_id = banner_file.id
    db.session.commit()
    image_url_calls = []
    monkeypatch.setattr('app.shared.community.is_image_url',
                        lambda url: image_url_calls.append(url) or False)
    delete_calls = []
    monkeypatch.setattr(File, 'delete_from_disk', lambda self, *a, **kw: delete_calls.append(self.id))
    api_input = _api_input(icon_url=None, banner_url=banner_file.source_url)

    edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=False)

    assert image_url_calls == []
    assert delete_calls == []
    assert s.community.image_id == banner_file.id


def test_edit_community_banner_block_banner_url_matches_medium_url_no_change(
        app, db_session, monkeypatch):
    s = _seed()
    _seed_und_language()
    make_community_member(s.user, s.community, is_moderator=True)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)
    banner_file = File(source_url='https://banner.example/original.png',
                       file_path='app/static/media/communities/banner.png')
    db.session.add(banner_file)
    db.session.commit()
    s.community.image_id = banner_file.id
    db.session.commit()
    medium_url = banner_file.medium_url()
    assert medium_url != banner_file.source_url, 'test setup must diverge source_url from medium_url'
    image_url_calls = []
    monkeypatch.setattr('app.shared.community.is_image_url',
                        lambda url: image_url_calls.append(url) or False)
    delete_calls = []
    monkeypatch.setattr(File, 'delete_from_disk', lambda self, *a, **kw: delete_calls.append(self.id))
    api_input = _api_input(icon_url=None, banner_url=medium_url)

    edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=False)

    assert image_url_calls == []
    assert delete_calls == []
    assert s.community.image_id == banner_file.id


def test_edit_community_banner_block_banner_url_matches_neither_clears_and_deletes(
        app, db_session, monkeypatch):
    s = _seed()
    _seed_und_language()
    make_community_member(s.user, s.community, is_moderator=True)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)
    banner_file = File(source_url='https://banner.example/original.png',
                       file_path='app/static/media/communities/banner.png')
    db.session.add(banner_file)
    db.session.commit()
    s.community.image_id = banner_file.id
    db.session.commit()
    image_url_calls = []
    monkeypatch.setattr('app.shared.community.is_image_url',
                        lambda url: image_url_calls.append(url) or False)
    delete_calls = []
    monkeypatch.setattr(File, 'delete_from_disk', lambda self, *a, **kw: delete_calls.append(self.id))
    api_input = _api_input(icon_url=None, banner_url='https://banner.example/totally-different.png')

    edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=False)

    assert image_url_calls == ['https://banner.example/totally-different.png']
    assert delete_calls == [banner_file.id]
    assert s.community.image_id is None
    # no orphaned row is left behind
    assert db.session.get(File, banner_file.id) is None


def test_edit_community_banner_block_orphaned_image_id_clears_without_delete(
        app, db_session, monkeypatch):
    """The banner twin of the orphaned icon test above."""
    s = _seed()
    _seed_und_language()
    make_community_member(s.user, s.community, is_moderator=True)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)
    banner_file = File(source_url='https://banner.example/original.png',
                       file_path='app/static/media/communities/banner.png')
    db.session.add(banner_file)
    db.session.commit()
    s.community.image_id = banner_file.id
    db.session.commit()
    image_url_calls = []
    monkeypatch.setattr('app.shared.community.is_image_url',
                        lambda url: image_url_calls.append(url) or False)
    delete_calls = []
    monkeypatch.setattr(File, 'delete_from_disk', lambda self, *a, **kw: delete_calls.append(self.id))

    _real_session_get = db.session.get

    def _file_is_missing(entity, ident, *args, **kwargs):
        if entity is File:
            return None
        return _real_session_get(entity, ident, *args, **kwargs)

    monkeypatch.setattr(db.session, 'get', _file_is_missing)
    api_input = _api_input(icon_url=None, banner_url='https://banner.example/totally-different.png')

    edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=False)

    assert image_url_calls == ['https://banner.example/totally-different.png']
    assert delete_calls == []
    assert s.community.image_id is None


def test_edit_community_language_delete_scoped_to_community_not_bystander(
        app, db_session, monkeypatch):
    """The bystander's language must survive. The community's two are checked by id, because 'und' is added back to
    it."""
    s = _seed()
    _seed_und_language()
    english = Language(code='en', name='English')
    french = Language(code='fr', name='French')
    db.session.add_all([english, french])
    db.session.commit()
    db.session.execute(text('INSERT INTO "community_language" (community_id, language_id) '
                            'VALUES (:community_id, :language_id)'),
                       {'community_id': s.community.id, 'language_id': english.id})
    db.session.execute(text('INSERT INTO "community_language" (community_id, language_id) '
                            'VALUES (:community_id, :language_id)'),
                       {'community_id': s.community.id, 'language_id': french.id})
    db.session.execute(text('INSERT INTO "community_language" (community_id, language_id) '
                            'VALUES (:community_id, :language_id)'),
                       {'community_id': s.bystander.id, 'language_id': english.id})
    db.session.commit()
    make_community_member(s.user, s.community, is_moderator=True)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)
    monkeypatch.setattr('app.shared.community.is_image_url', lambda url: False)
    api_input = _api_input()

    edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=False)

    remaining = db.session.execute(text(
        'SELECT community_id, language_id FROM "community_language" '
        'WHERE community_id IN (:community_id, :bystander_id)'),
        {'community_id': s.community.id, 'bystander_id': s.bystander.id}).fetchall()
    remaining_pairs = {(row[0], row[1]) for row in remaining}

    assert (s.community.id, english.id) not in remaining_pairs
    assert (s.community.id, french.id) not in remaining_pairs
    assert (s.bystander.id, english.id) in remaining_pairs


def test_edit_community_icon_creation_from_scratch_true_creates_file_and_sizes(
        app, db_session, monkeypatch):
    """The two numbers passed to make_image_sizes are an icon's thumbnail and medium widths."""
    s = _seed()
    is_image_url_calls = []
    monkeypatch.setattr('app.shared.community.is_image_url',
                        lambda url: is_image_url_calls.append(url) or True)
    make_image_sizes_calls = []
    monkeypatch.setattr('app.shared.community.make_image_sizes',
                        lambda *a: make_image_sizes_calls.append(a))
    icon_url = 'https://icon.example/new-icon.png'
    api_input = _api_input(icon_url=icon_url, banner_url=None)

    result = edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=True)

    assert result is s.community
    assert is_image_url_calls == [icon_url]
    new_file = File.query.filter_by(source_url=icon_url).one()
    assert s.community.icon_id == new_file.id
    assert make_image_sizes_calls == [
        (s.community.icon_id, 40, 250, 'communities', s.community.low_quality),
    ]


def test_edit_community_banner_creation_from_scratch_true_creates_file_and_sizes(
        app, db_session, monkeypatch):
    s = _seed()
    is_image_url_calls = []
    monkeypatch.setattr('app.shared.community.is_image_url',
                        lambda url: is_image_url_calls.append(url) or True)
    make_image_sizes_calls = []
    monkeypatch.setattr('app.shared.community.make_image_sizes',
                        lambda *a: make_image_sizes_calls.append(a))
    banner_url = 'https://banner.example/new-banner.png'
    api_input = _api_input(icon_url=None, banner_url=banner_url)

    result = edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=True)

    assert result is s.community
    assert is_image_url_calls == [banner_url]
    new_file = File.query.filter_by(source_url=banner_url).one()
    assert s.community.image_id == new_file.id
    assert make_image_sizes_calls == [
        (s.community.image_id, 878, 1600, 'communities', s.community.low_quality),
    ]


def test_edit_community_icon_creation_via_icon_url_changed_when_not_from_scratch(
        app, db_session, monkeypatch):
    s = _seed()
    _seed_und_language()
    make_community_member(s.user, s.community, is_moderator=True)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)
    old_icon = File(source_url='https://icon.example/original.png',
                    file_path='app/static/media/communities/thumb.png')
    db.session.add(old_icon)
    db.session.commit()
    s.community.icon_id = old_icon.id
    db.session.commit()
    is_image_url_calls = []
    monkeypatch.setattr('app.shared.community.is_image_url',
                        lambda url: is_image_url_calls.append(url) or True)
    make_image_sizes_calls = []
    monkeypatch.setattr('app.shared.community.make_image_sizes',
                        lambda *a: make_image_sizes_calls.append(a))
    new_icon_url = 'https://icon.example/totally-different.png'
    api_input = _api_input(icon_url=new_icon_url, banner_url=None)

    edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=False)

    assert is_image_url_calls == [new_icon_url]
    new_file = File.query.filter_by(source_url=new_icon_url).one()
    assert s.community.icon_id == new_file.id
    assert s.community.icon_id != old_icon.id
    assert make_image_sizes_calls == [
        (s.community.icon_id, 40, 250, 'communities', s.community.low_quality),
    ]


def test_edit_community_banner_creation_via_banner_url_changed_when_not_from_scratch(
        app, db_session, monkeypatch):
    s = _seed()
    _seed_und_language()
    make_community_member(s.user, s.community, is_moderator=True)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)
    old_banner = File(source_url='https://banner.example/original.png',
                      file_path='app/static/media/communities/banner.png')
    db.session.add(old_banner)
    db.session.commit()
    s.community.image_id = old_banner.id
    db.session.commit()
    is_image_url_calls = []
    monkeypatch.setattr('app.shared.community.is_image_url',
                        lambda url: is_image_url_calls.append(url) or True)
    make_image_sizes_calls = []
    monkeypatch.setattr('app.shared.community.make_image_sizes',
                        lambda *a: make_image_sizes_calls.append(a))
    new_banner_url = 'https://banner.example/totally-different.png'
    api_input = _api_input(icon_url=None, banner_url=new_banner_url)

    edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=False)

    assert is_image_url_calls == [new_banner_url]
    new_file = File.query.filter_by(source_url=new_banner_url).one()
    assert s.community.image_id == new_file.id
    assert s.community.image_id != old_banner.id
    assert make_image_sizes_calls == [
        (s.community.image_id, 878, 1600, 'communities', s.community.low_quality),
    ]


def test_edit_community_language_loop_appends_valid_skips_invalid(
        app, db_session, monkeypatch):
    s = _seed()
    _seed_und_language()
    make_community_member(s.user, s.community, is_moderator=True)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)
    monkeypatch.setattr('app.shared.community.is_image_url', lambda url: False)
    english = Language(code='en', name='English')
    db.session.add(english)
    db.session.commit()
    nonexistent_id = english.id + 10000
    assert db.session.get(Language, nonexistent_id) is None, 'test setup must pick a truly absent id'
    api_input = _api_input(discussion_languages=[english.id, nonexistent_id])

    edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=False)

    community_language_ids = {language.id for language in s.community.languages}
    assert english.id in community_language_ids
    assert nonexistent_id not in community_language_ids


def test_edit_community_und_already_in_discussion_languages_skips_duplicate_append(
        app, db_session, monkeypatch):
    """SQLAlchemy stores an object appended twice only once, so the row count cannot show a second append. The append
    event can: it fires for each call."""
    s = _seed()
    und = _seed_und_language()
    make_community_member(s.user, s.community, is_moderator=True)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)
    monkeypatch.setattr('app.shared.community.is_image_url', lambda url: False)
    api_input = _api_input(discussion_languages=[und.id])
    append_calls = []

    def _record_append(target, value, initiator):
        if target is s.community:
            append_calls.append(value.id)
        return value

    event.listen(Community.languages, 'append', _record_append)
    try:
        edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=False)
    finally:
        event.remove(Community.languages, 'append', _record_append)

    matching = [language for language in s.community.languages if language.id == und.id]
    assert len(matching) == 1
    assert append_calls.count(und.id) == 1


def test_edit_community_undetermined_language_appended_and_correct_row_selected(
        app, db_session, monkeypatch):
    """The decoy language is made first, so taking any language instead of 'und' would show."""
    s = _seed()
    decoy = Language(code='xx', name='Decoy, must sort before und')
    db.session.add(decoy)
    db.session.commit()
    _seed_und_language()
    make_community_member(s.user, s.community, is_moderator=True)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)
    monkeypatch.setattr('app.shared.community.is_image_url', lambda url: False)
    api_input = _api_input()

    edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=False)

    community_language_codes = {language.code for language in s.community.languages}
    assert 'und' in community_language_codes
    assert 'xx' not in community_language_codes


def test_edit_community_task_selector_and_return_use_distinct_user_and_community_ids(
        app, db_session, monkeypatch):
    """The acting user is made after _seed(), so their id differs from the community's and swapped ids would show."""
    s = _seed()
    _seed_und_language()
    moderator = make_user(s.instance, 'taskselectormod', local=True)
    make_community_member(moderator, s.community, is_moderator=True)
    monkeypatch.setattr('app.shared.community.is_image_url', lambda url: False)
    calls = []
    monkeypatch.setattr('app.shared.community.task_selector',
                        lambda *a, **kw: calls.append((a, kw)))
    api_input = _api_input()

    result = edit_community(api_input, s.community, SRC_API, bearer(moderator),
                            from_scratch=False)

    assert s.community.id != 1
    assert moderator.id != s.community.id, 'test setup must desynchronise the two id sequences'
    assert calls == [(('edit_community',),
                      {'user_id': moderator.id, 'community_id': s.community.id})]
    assert result == moderator.id


def test_edit_community_with_no_undetermined_language_row_still_saves(
        app, db_session, monkeypatch):
    """No 'und' row is made, and the lookup is replaced so that it finds none whatever the table holds."""
    s = _seed()
    make_community_member(s.user, s.community, is_moderator=True)
    real_query = Language.query

    class _NoUndeterminedQuery:
        """Stands in for Language.query, with no 'und' row to find."""

        def get(self, ident):
            return real_query.get(ident)

        def filter(self, *a, **kw):
            class _EmptyResult:
                """A result with no row."""

                def first(self):
                    return None
            return _EmptyResult()

    monkeypatch.setattr(Language, 'query', _NoUndeterminedQuery())
    api_input = _api_input()

    edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=False)

    assert 'und' not in [language.code for language in s.community.languages]


def _keyed_user(instance, name):
    """A local, verified user with a key pair, who may create a community."""
    user = make_user(instance, name, local=True, with_keys=True)
    user.created = utcnow() - timedelta(days=2)   # a day old, as an API's create asks (the web's create page's rule)
    db.session.commit()
    return user


def _existing_user_with_ap_profile_id(app, instance, unique_name, ap_profile_slug):
    """A user whose `ap_profile_id` is the /u/ address on this server that make_community checks a new name against."""
    user = make_user(instance, unique_name, local=False)
    user.ap_profile_id = f"https://{app.config['SERVER_NAME']}/u/{ap_profile_slug}"
    db.session.commit()
    return user


def test_make_community_guard_unverified_with_key_raises(app, db_session):
    """From the web, because on the API authorise_api_user refuses an unverified user first."""
    s = _seed()
    user = _keyed_user(s.instance, 'unverified')
    user.verified = False
    db.session.commit()
    web_input = _web_input(url='newcommunity1')

    with web_ctx(app, user):
        with pytest.raises(Exception) as exc_info:
            make_community(web_input, SRC_WEB)

    assert str(exc_info.value) == "You can't create a community until your account is verified."


def test_make_community_guard_verified_without_key_raises(app, db_session):
    s = _seed()
    user = make_user(s.instance, 'unkeyed', local=True)
    api_input = _api_input(name='newcommunity2')

    with pytest.raises(Exception) as exc_info:
        make_community(api_input, SRC_API, bearer(user))

    assert str(exc_info.value) == "You can't create a community until your account is verified."


def test_make_community_guard_verified_with_key_passes_and_creates_community(app, db_session):
    s = _seed()
    _seed_und_language()
    user = _keyed_user(s.instance, 'creator')
    api_input = _api_input(name='brandnewcommunity')

    result = make_community(api_input, SRC_API, bearer(user))

    community = Community.query.filter_by(name='brandnewcommunity').one()
    assert result == (user.id, community.id)


def test_make_community_api_arm_slugifies_name_and_reads_seven_keys(app, db_session):
    """The community is fetched by the returned id, so a wrong name fails on the comparison and not in the lookup."""
    s = _seed()
    _seed_und_language()
    user = _keyed_user(s.instance, 'apicreator')
    raw_name = 'My Cool COMMUNITY!'
    expected_name = slugify(raw_name, separator='_').lower()
    api_input = _api_input(name=raw_name, title='API Title', nsfw=True,
                           restricted_to_mods=True, local_only=True,
                           question_answer=True)

    result = make_community(api_input, SRC_API, bearer(user))

    user_id, community_id = result
    assert user_id == user.id
    community = db.session.get(Community, community_id)
    assert community.name == expected_name
    assert community.title == 'API Title'
    assert community.nsfw is True
    assert community.restricted_to_mods is True
    assert community.local_only is True
    assert community.question_answer is True


def test_make_community_web_arm_strips_leading_c_prefix_and_reads_seven_attributes(
        app, db_session):
    s = _seed()
    _seed_und_language()
    user = _keyed_user(s.instance, 'webcreator1')
    raw_url = '/c/My Web COMMUNITY!'
    expected_name = slugify(raw_url[3:].strip(), separator='_').lower()
    web_input = _web_input(url=raw_url, community_name='Web Title', nsfw=True,
                           restricted_to_mods=True, local_only=True,
                           question_answer=True)

    with web_ctx(app, user):
        result = make_community(web_input, SRC_WEB)

    assert result == expected_name
    community = Community.query.filter_by(name=result).one()
    assert community.title == 'Web Title'
    assert community.nsfw is True
    assert community.restricted_to_mods is True
    assert community.local_only is True
    assert community.question_answer is True


def test_make_community_web_arm_without_c_prefix_reads_seven_attributes_unchanged(
        app, db_session):
    s = _seed()
    _seed_und_language()
    user = _keyed_user(s.instance, 'webcreator2')
    raw_url = 'My Other COMMUNITY!'
    expected_name = slugify(raw_url.strip(), separator='_').lower()
    web_input = _web_input(url=raw_url, community_name='Other Web Title', nsfw=True,
                           restricted_to_mods=True, local_only=True,
                           question_answer=True)

    with web_ctx(app, user):
        result = make_community(web_input, SRC_WEB)

    assert result == expected_name
    community = Community.query.filter_by(name=result).one()
    assert community.title == 'Other Web Title'
    assert community.nsfw is True
    assert community.restricted_to_mods is True
    assert community.local_only is True
    assert community.question_answer is True


def test_make_community_existing_user_with_same_name_raises_exact_message(app, db_session):
    s = _seed()
    user = _keyed_user(s.instance, 'namecollider')
    target_slug = 'takenname'
    _existing_user_with_ap_profile_id(app, s.instance, 'blocker', target_slug)
    api_input = _api_input(name=target_slug)

    with pytest.raises(Exception) as exc_info:
        make_community(api_input, SRC_API, bearer(user))

    assert str(exc_info.value) == \
        'A User with that name already exists, so it cannot be used for a Community'


def test_make_community_no_existing_user_conflict_creates_successfully(app, db_session):
    """Another user holds a different address, so a check that ignored the address would refuse the name."""
    s = _seed()
    _seed_und_language()
    user = _keyed_user(s.instance, 'namecollider2')
    _existing_user_with_ap_profile_id(app, s.instance, 'decoyuser', 'someone-else-entirely')
    api_input = _api_input(name='freshcommunityname')

    make_community(api_input, SRC_API, bearer(user))

    assert Community.query.filter_by(name='freshcommunityname').one() is not None


def test_make_community_existing_community_with_same_name_raises_lowercase_c_message(
        app, db_session):
    """The lower-case 'community' tells this check from the refusal after a failed insert, which has a capital."""
    s = _seed()
    s.community.name = 'collider'   # `microblogs` itself is reserved
    db.session.commit()
    user = _keyed_user(s.instance, 'communitycollider')
    api_input = _api_input(name='collider')

    with pytest.raises(Exception) as exc_info:
        make_community(api_input, SRC_API, bearer(user))

    assert str(exc_info.value) == 'community with that name already exists'


def test_make_community_no_existing_community_conflict_creates_successfully(app, db_session):
    """_seed()'s two communities have other addresses, so a check that ignored the address would refuse the name."""
    s = _seed()
    _seed_und_language()
    user = _keyed_user(s.instance, 'communitycollider2')
    api_input = _api_input(name='totallyfreshcommunity')

    make_community(api_input, SRC_API, bearer(user))

    assert Community.query.filter_by(name='totallyfreshcommunity').one() is not None


def test_make_community_guard_refuses_a_user_whose_verified_is_none(app, db_session):
    """None must count as unverified. The column is NOT NULL, so None is set in memory only. From the web, because on
    the API authorise_api_user refuses the user first."""
    s = _seed()
    _seed_und_language()
    user = _keyed_user(s.instance, 'nullverified')
    user.verified = None
    web_input = _web_input(url='defectcommunity')

    with web_ctx(app, user):
        with pytest.raises(Exception) as exc_info:
            make_community(web_input, SRC_WEB)

    assert str(exc_info.value) == "You can't create a community until your account is verified."


def test_make_community_construction_sets_ap_fields_and_membership_flags(app, db_session):
    """The extra user keeps the new community's id different from its creator's. The membership is looked up by
    community alone, so swapped ids would show."""
    s = _seed()
    _seed_und_language()
    _decoy_user = make_user(s.instance, 'fieldsdecoy', local=True)
    user = _keyed_user(s.instance, 'fieldscreator')
    api_input = _api_input(name='freshfields')

    make_community(api_input, SRC_API, bearer(user))

    community = Community.query.filter_by(name='freshfields').one()
    assert user.id != community.id, 'test setup must desynchronise the two id sequences'
    server_name = app.config['SERVER_NAME']
    assert community.ap_profile_id == f'https://{server_name}/c/freshfields'
    assert community.ap_public_url == f'https://{server_name}/c/freshfields'
    assert community.ap_followers_url == f'https://{server_name}/c/freshfields/followers'
    assert community.ap_domain == server_name
    assert community.instance_id == 1
    assert community.subscriptions_count == 1
    assert community.low_quality is False
    membership = CommunityMember.query.filter_by(community_id=community.id).one()
    assert membership.user_id == user.id
    assert membership.community_id == community.id
    assert membership.is_moderator is True
    assert membership.is_owner is True


def test_make_community_low_quality_true_when_name_contains_memes(app, db_session):
    s = _seed()
    _seed_und_language()
    user = _keyed_user(s.instance, 'memescreator')
    api_input = _api_input(name='cool_memes_hub')

    make_community(api_input, SRC_API, bearer(user))

    community = Community.query.filter_by(name='cool_memes_hub').one()
    assert community.low_quality is True


def test_make_community_genuine_duplicate_raises_capital_c_message_and_rolls_back(
        app, db_session, monkeypatch):
    """Two requests for one name at once: the first check finds nothing, then the database's unique index refuses the
    insert. The check is blinded by a replaced db.session.query, and the IntegrityError is real."""
    s = _seed()
    user = _keyed_user(s.instance, 'racer')
    make_community_factory('racecommunity')
    real_query = db.session.query

    class _AlwaysEmptyCommunityFilter:
        """A query on Community that finds nothing, whatever the filter."""

        def filter_by(self, **kwargs):
            class _Result:
                """A result with no row."""

                def first(self):
                    return None
            return _Result()

        def filter(self, *criteria):   # the by-name check, which looks across every domain
            return self.filter_by()

    def _query_stub(*args, **kwargs):
        if args and args[0] is Community:
            return _AlwaysEmptyCommunityFilter()
        return real_query(*args, **kwargs)

    monkeypatch.setattr(db.session, 'query', _query_stub)
    api_input = _api_input(name='racecommunity')

    with pytest.raises(Exception) as exc_info:
        make_community(api_input, SRC_API, bearer(user))
    monkeypatch.undo()

    assert str(exc_info.value) == 'Community with that name already exists'
    # a failed flush leaves the session inactive until it is rolled back
    assert db.session.is_active
    surviving = Community.query.filter_by(name='racecommunity').one()
    assert surviving.ap_profile_id == f"https://{app.config['SERVER_NAME']}/c/racecommunity"


def test_make_community_discussion_languages_loop_appends_valid_skips_invalid(
        app, db_session):
    """The decoy language is made first, so a lookup that ignored the id would return it."""
    s = _seed()
    decoy = Language(code='zz', name='Decoy, must sort before english')
    db.session.add(decoy)
    db.session.commit()
    english = Language(code='en', name='English')
    db.session.add(english)
    db.session.commit()
    _seed_und_language()
    user = _keyed_user(s.instance, 'languagecreator')
    nonexistent_id = english.id + 10000
    assert db.session.get(Language, nonexistent_id) is None, 'test setup must pick a truly absent id'
    api_input = _api_input(name='languagecommunity',
                           discussion_languages=[english.id, nonexistent_id])

    make_community(api_input, SRC_API, bearer(user))

    community = Community.query.filter_by(name='languagecommunity').one()
    community_language_ids = {language.id for language in community.languages}
    assert english.id in community_language_ids
    assert decoy.id not in community_language_ids
    assert nonexistent_id not in community_language_ids


def test_make_community_und_not_already_requested_gets_appended(app, db_session):
    """The decoy language is made first, so taking any language instead of 'und' would show."""
    s = _seed()
    decoy = Language(code='xx', name='Decoy, must sort before und')
    db.session.add(decoy)
    db.session.commit()
    _seed_und_language()
    user = _keyed_user(s.instance, 'undappendcreator')
    api_input = _api_input(name='undappendcommunity')

    make_community(api_input, SRC_API, bearer(user))

    community = Community.query.filter_by(name='undappendcommunity').one()
    community_language_codes = {language.code for language in community.languages}
    assert 'und' in community_language_codes
    assert 'xx' not in community_language_codes


def test_make_community_und_already_requested_skips_duplicate_append(app, db_session):
    """Counts append events, because SQLAlchemy stores an object appended twice only once."""
    s = _seed()
    und = _seed_und_language()
    user = _keyed_user(s.instance, 'undskipcreator')
    api_input = _api_input(name='undskipcommunity', discussion_languages=[und.id])
    # the community does not exist yet, so every append is recorded and filtered by community afterwards
    append_calls = []

    def _record_append(target, value, initiator):
        append_calls.append((target, value.id))
        return value

    event.listen(Community.languages, 'append', _record_append)
    try:
        make_community(api_input, SRC_API, bearer(user))
    finally:
        event.remove(Community.languages, 'append', _record_append)

    community = Community.query.filter_by(name='undskipcommunity').one()
    matching = [language for language in community.languages if language.id == und.id]
    assert len(matching) == 1
    community_append_calls = [value_id for target, value_id in append_calls if target is community]
    assert community_append_calls.count(und.id) == 1


def test_make_community_language_loop_true_arm_independent_of_und_false_arm(app, db_session):
    """With 'und' as the only language, it would be stored whether the loop or the default added it. English can only
    come from the loop."""
    s = _seed()
    decoy = Language(code='yy', name='Decoy, must sort before english and und')
    db.session.add(decoy)
    db.session.commit()
    english = Language(code='en', name='English')
    db.session.add(english)
    db.session.commit()
    und = _seed_und_language()
    user = _keyed_user(s.instance, 'lockstepcreator')
    api_input = _api_input(name='lockstepcommunity', discussion_languages=[english.id, und.id])
    append_calls = []

    def _record_append(target, value, initiator):
        append_calls.append((target, value.id))
        return value

    event.listen(Community.languages, 'append', _record_append)
    try:
        make_community(api_input, SRC_API, bearer(user))
    finally:
        event.remove(Community.languages, 'append', _record_append)

    community = Community.query.filter_by(name='lockstepcommunity').one()
    community_language_ids = {language.id for language in community.languages}
    assert english.id in community_language_ids
    assert decoy.id not in community_language_ids
    assert und.id in community_language_ids
    community_append_calls = [value_id for target, value_id in append_calls if target is community]
    assert community_append_calls.count(und.id) == 1


def test_make_community_calls_edit_community_from_scratch_and_returns_api_tuple(app, db_session):
    """Only edit_community stores the description and rules, so they show that it ran. The extra user keeps the new
    community's id different from its creator's, so a swapped tuple would show."""
    s = _seed()
    _seed_und_language()
    _decoy_user = make_user(s.instance, 'editscratchdecoy', local=True)
    user = _keyed_user(s.instance, 'editscratchcreator')
    api_input = _api_input(name='editscratchcommunity', description='Custom Desc',
                           rules='Custom Rules')

    result = make_community(api_input, SRC_API, bearer(user))

    community = Community.query.filter_by(name='editscratchcommunity').one()
    assert user.id != community.id, 'test setup must desynchronise the two id sequences'
    assert result == (user.id, community.id)
    assert community.description == 'Custom Desc'
    assert community.rules == 'Custom Rules'


def test_make_community_fires_new_local_community_plugin_hook(app, db_session, monkeypatch):
    s = _seed()
    _seed_und_language()
    user = _keyed_user(s.instance, 'hookcreator')
    api_input = _api_input(name='hookcommunity')
    calls = []

    class _FakePlugins:
        """Records the hooks fired instead of running plugins."""

        def fire_hook(self, *args, **kwargs):
            calls.append((args, kwargs))

    monkeypatch.setattr('app.shared.community.plugins', _FakePlugins())

    make_community(api_input, SRC_API, bearer(user))

    community = Community.query.filter_by(name='hookcommunity').one()
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args == ('new_local_community', community)
    assert kwargs == {}
    assert args[1] is community


def test_edit_community_web_arm_icon_and_banner_uploads_are_not_crossed(
        app, db_session, monkeypatch):
    """Both files go in one call, and each gets a URL of its own, so an exchange of icon and banner would show."""
    s = _seed()
    process_upload_calls = []

    def _fake_process_upload(uploaded_file, destination):
        process_upload_calls.append((uploaded_file, destination))
        return f'https://uploads.example/{uploaded_file}.png'

    monkeypatch.setattr('app.shared.community.process_upload', _fake_process_upload)
    monkeypatch.setattr('app.shared.community.is_image_url', lambda url: True)
    make_image_sizes_calls = []
    monkeypatch.setattr('app.shared.community.make_image_sizes',
                        lambda *a: make_image_sizes_calls.append(a))
    web_input = _web_input()

    with web_ctx(app, s.user):
        result = edit_community(web_input, s.community, SRC_WEB,
                                uploaded_icon_file='FAKE_ICON_FILE',
                                uploaded_banner_file='FAKE_BANNER_FILE',
                                from_scratch=True)

    assert result is s.community
    assert process_upload_calls == [('FAKE_ICON_FILE', 'communities'),
                                    ('FAKE_BANNER_FILE', 'communities')]
    icon_file = File.query.filter_by(
        source_url='https://uploads.example/FAKE_ICON_FILE.png').one()
    banner_file = File.query.filter_by(
        source_url='https://uploads.example/FAKE_BANNER_FILE.png').one()
    assert icon_file.id != banner_file.id, 'the two uploads must be distinguishable'
    assert s.community.icon_id == icon_file.id
    assert s.community.image_id == banner_file.id
    assert make_image_sizes_calls == [
        (icon_file.id, 40, 250, 'communities', s.community.low_quality),
        (banner_file.id, 878, 1600, 'communities', s.community.low_quality),
    ]


def test_edit_community_api_arm_restricted_to_mods_and_local_only_are_not_crossed(
        app, db_session):
    """The two flags differ, so an exchange of them would show. The same holds for the three tests below."""
    s = _seed()
    api_input = _api_input(restricted_to_mods=True, local_only=False)

    result = edit_community(api_input, s.community, SRC_API, bearer(s.user),
                            from_scratch=True)

    assert result is s.community
    assert s.community.restricted_to_mods is True
    assert s.community.local_only is False


def test_edit_community_web_arm_restricted_to_mods_and_local_only_are_not_crossed(
        app, db_session):
    s = _seed()
    web_input = _web_input(restricted_to_mods=True, local_only=False)

    with web_ctx(app, s.user):
        result = edit_community(web_input, s.community, SRC_WEB, from_scratch=True)

    assert result is s.community
    assert s.community.restricted_to_mods is True
    assert s.community.local_only is False


def test_make_community_api_arm_restricted_to_mods_and_local_only_are_not_crossed(
        app, db_session, monkeypatch):
    """edit_community reads the two flags again and would hide a mistake made here, so it is replaced by a spy that
    records what make_community had set."""
    s = _seed()
    _seed_und_language()
    user = _keyed_user(s.instance, 'mcapiflagscreator')
    observed = []

    def _spy_edit_community(input, community, src, auth=None, uploaded_icon_file=None,
                            uploaded_banner_file=None, from_scratch=False):
        observed.append((community.restricted_to_mods, community.local_only))
        return community

    monkeypatch.setattr('app.shared.community.edit_community', _spy_edit_community)
    api_input = _api_input(name='mcapiflags', restricted_to_mods=True, local_only=False)

    make_community(api_input, SRC_API, bearer(user))

    assert observed == [(True, False)]
    community = Community.query.filter_by(name='mcapiflags').one()
    assert community.restricted_to_mods is True
    assert community.local_only is False


def test_make_community_web_arm_restricted_to_mods_and_local_only_are_not_crossed(
        app, db_session, monkeypatch):
    """edit_community is replaced for the same reason as in the API test above."""
    s = _seed()
    _seed_und_language()
    user = _keyed_user(s.instance, 'mcwebflagscreator')
    observed = []

    def _spy_edit_community(input, community, src, auth=None, uploaded_icon_file=None,
                            uploaded_banner_file=None, from_scratch=False):
        observed.append((community.restricted_to_mods, community.local_only))
        return community

    monkeypatch.setattr('app.shared.community.edit_community', _spy_edit_community)
    web_input = _web_input(url='mcwebflags', restricted_to_mods=True, local_only=False)

    with web_ctx(app, user):
        result = make_community(web_input, SRC_WEB)

    assert result == 'mcwebflags'
    assert observed == [(True, False)]
    community = Community.query.filter_by(name='mcwebflags').one()
    assert community.restricted_to_mods is True
    assert community.local_only is False


def test_make_community_keypair_halves_are_not_transposed(app, db_session):
    s = _seed()
    _seed_und_language()
    user = _keyed_user(s.instance, 'keypaircreator')
    api_input = _api_input(name='keypaircommunity')

    make_community(api_input, SRC_API, bearer(user))

    community = Community.query.filter_by(name='keypaircommunity').one()
    assert 'BEGIN PRIVATE KEY' in community.private_key
    assert 'BEGIN PUBLIC KEY' in community.public_key
    assert 'PRIVATE' not in community.public_key
    assert 'PUBLIC' not in community.private_key


def test_edit_community_field_writes_are_committed_not_merely_flushed(app, db_session):
    """Uncommitted writes are visible in the session that made them, so the test rolls back before it reads the title.
    It also expects exactly one commit."""
    s = _seed()
    community_id = s.community.id
    seeded_title = s.community.title
    api_input = _api_input(title='Durable Title')
    commits = []

    def _count_commit(session):
        commits.append(1)

    event.listen(db.session, 'after_commit', _count_commit)
    try:
        edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=True)
    finally:
        event.remove(db.session, 'after_commit', _count_commit)

    # otherwise the title below would prove nothing
    assert seeded_title != 'Durable Title'
    db.session.rollback()
    assert db.session.get(Community, community_id).title == 'Durable Title'
    assert len(commits) == 1


def test_edit_community_giving_a_topicless_community_a_topic_counts_it_in_the_topic(
        app, db_session, monkeypatch):
    """A community with no topic that is given one has no previous topic to
    recount; only the new topic's `num_communities` moves, from 0 to 1."""
    s = _seed()
    _seed_und_language()
    make_community_member(s.user, s.community, is_moderator=True)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)
    monkeypatch.setattr('app.shared.community.is_image_url', lambda url: False)
    topic = Topic(machine_name='coverage', name='Coverage', num_communities=0)
    db.session.add(topic)
    db.session.commit()
    assert s.community.topic_id is None

    edit_community(_api_input(topic_id=topic.id), s.community, SRC_API, bearer(s.user),
                   from_scratch=False)

    db.session.refresh(topic)
    assert s.community.topic_id == topic.id
    assert topic.num_communities == 1


def _onion_registered():
    if SiteDomain.query.filter_by(domain='test.piefed.local').first() is None:   # the canonical host stays served
        db.session.add(SiteDomain(domain='test.piefed.local', scheme='https', is_primary=True))
    db.session.add(SiteDomain(domain='abc.onion', scheme='http', federates=False))
    db.session.commit()
    clear_domain_cache()


@pytest.mark.parametrize('field', ['icon', 'image'])
@pytest.mark.parametrize('request_host, sent_origin', [
    ('abc.onion', 'https://test.piefed.local'),     # read on the clearnet, edited on the onion
    ('test.piefed.local', 'http://abc.onion'),      # read on the onion, edited on the clearnet
])
def test_edit_community_keeps_an_upload_named_on_another_storefront(app, db_session, monkeypatch, field,
                                                                     request_host, sent_origin):
    s = _seed()
    _seed_und_language()
    _onion_registered()
    make_community_member(s.user, s.community, is_moderator=True)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)
    upload = File(file_path='app/static/media/communities/ab/cd/upload.png')
    db.session.add(upload)
    db.session.commit()
    setattr(s.community, f'{field}_id', upload.id)
    db.session.commit()
    monkeypatch.setattr('app.shared.community.is_image_url', lambda url: pytest.fail(f'refetched {url}'))
    delete_calls = []
    monkeypatch.setattr(File, 'delete_from_disk', lambda self, *a, **kw: delete_calls.append(self.id))
    sent = f'{sent_origin}/static/media/communities/ab/cd/upload.png'
    api_input = _api_input(icon_url=sent if field == 'icon' else None, banner_url=sent if field == 'image' else None)

    with app.test_request_context(base_url=f'http://{request_host}'):
        g.storefront = domain_for_host(request_host)
        edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=False)

    clear_domain_cache()
    assert delete_calls == []
    assert getattr(s.community, f'{field}_id') == upload.id
    assert db.session.get(File, upload.id).source_url is None


def test_edit_community_stores_a_new_image_named_on_the_onion_canonically(app, db_session, monkeypatch):
    s = _seed()
    _seed_und_language()
    _onion_registered()
    make_community_member(s.user, s.community, is_moderator=True)
    monkeypatch.setattr('app.shared.community.task_selector', lambda *a, **kw: None)
    monkeypatch.setattr('app.shared.community.is_image_url', lambda url: True)
    monkeypatch.setattr('app.shared.community.make_image_sizes', lambda *a, **kw: None)
    api_input = _api_input(icon_url='http://abc.onion/static/media/communities/ab/cd/other.png', banner_url=None)

    with app.test_request_context(base_url='http://abc.onion'):
        g.storefront = domain_for_host('abc.onion')
        edit_community(api_input, s.community, SRC_API, bearer(s.user), from_scratch=False)

    clear_domain_cache()
    assert db.session.get(File, s.community.icon_id).source_url == \
        'https://test.piefed.local/static/media/communities/ab/cd/other.png'
