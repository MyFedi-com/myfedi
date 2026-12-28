"""`add_post` (app/community/routes.py), the new-post page: who may use it, how each post type's form is filled in,
cross-posting, uploads, polls, and what happens when `make_post` fails.

`community_add_post_poster` (tests/shared_fixtures/community_add_post.py) gives a signed-in client, a CSRF token, a
community, its author and English. Most tests patch `render_template`, and many read the form it was given.
"""
import io
from unittest.mock import patch

import pytest

from app import db
from app.constants import POST_STATUS_PUBLISHED, POST_STATUS_REVIEWING
from app.models import Community, Language, Notification, Post, Role, RolePermission, Site
from tests.factories import (make_community, make_community_member,
                             make_instance, make_user)

pytestmark = pytest.mark.usefixtures('site')

POST_TYPE_LINK = 1


def instance(domain='test.piefed.local', software='piefed'):
    """The instance for `domain`, made if it is missing."""
    from app.models import Instance

    existing = Instance.query.filter_by(domain=domain).first()
    return existing if existing is not None else make_instance(domain,
                                                               software=software)


def login(client, user):
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True


def csrf(app, client):
    """A valid token, with its raw half put into the client's session."""
    from flask import session as flask_session
    from flask_wtf.csrf import generate_csrf

    with app.test_request_context():
        token = generate_csrf()
        raw = flask_session['csrf_token']
    with client.session_transaction() as session:
        session['csrf_token'] = raw
    return token


def url(app, endpoint, **values):
    from flask import url_for

    with app.test_request_context():
        return url_for(endpoint, **values)


def able_to_post(user):
    """Pass validation_required and approval_required. Without this the account is redirected before the route runs,
    and the 302 looks like the refusal a test is asking about.
    """
    user.verified = True
    user.private_key = 'a private key'
    db.session.commit()
    return user


def _post_payload(token, english, community, **overrides):
    """A submission the form accepts. The timezone field is a list by region, so a bare 'UTC' is not one of its
    choices.
    """
    data = {'title': 'A new post', 'body': 'the body',
            'communities': str(community.id),
            'language_id': str(english.id), 'notify_author': 'y',
            'timezone': 'Europe/London', 'submit': 'Save', 'csrf_token': token}
    data.update(overrides)
    return data


def _private_post(author_id, title='Private plans', body='the secret body'):
    """A post in a private, local-only community the caller is not in."""
    secret = make_community('secret')
    secret.private = True
    secret.local_only = True
    db.session.commit()
    hidden = Post(user_id=author_id, community_id=secret.id, title=title,
                  body=body, url='https://secret.example/x',
                  ap_id='https://test.piefed.local/post/secret')
    db.session.add(hidden)
    db.session.commit()
    return secret, hidden


def test_a_private_posts_content_is_not_leaked_through_the_crosspost_form(
        app, community_add_post_poster):
    """`?source=` copies a post's title, body, url and tags into the form, so without its own check anyone who knew the
    id of a private post could read it from the new-post page of a community they can post to.
    """
    client, token, community, author, english = community_add_post_poster
    secret, hidden = _private_post(author_id=1)
    assert not secret.is_member(author)

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.get(url(app, 'community.add_post',
                                  actor=community.name, type='link')
                              + f'?source={hidden.id}')

    assert response.status_code == 403
    assert render.call_args_list == []


def test_a_member_of_the_private_community_can_still_crosspost_from_it(
        app, community_add_post_poster):
    client, token, community, author, english = community_add_post_poster
    secret, hidden = _private_post(author_id=author.id)
    make_community_member(author, secret)
    db.session.commit()

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.get(url(app, 'community.add_post',
                                  actor=community.name, type='link')
                              + f'?source={hidden.id}')

    assert response.status_code == 200
    form = render.call_args.kwargs['form']
    assert form.title.data == 'Private plans'
    assert form.link_url.data == 'https://secret.example/x'


def test_crossposting_from_a_public_post_still_works(app, community_add_post_poster):
    client, token, community, author, english = community_add_post_poster
    elsewhere = make_community('elsewhere')
    db.session.commit()
    source = Post(user_id=author.id, community_id=elsewhere.id,
                  title='Worth sharing', body='the body',
                  url='https://example.com/article',
                  ap_id='https://test.piefed.local/post/worth')
    db.session.add(source)
    db.session.commit()

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.get(url(app, 'community.add_post',
                                  actor=community.name, type='link')
                              + f'?source={source.id}')

    assert response.status_code == 200
    form = render.call_args.kwargs['form']
    assert form.title.data == 'Worth sharing'
    assert form.body.data == 'the body'
    assert form.link_url.data == 'https://example.com/article'


def test_crossposting_a_video_copies_the_url_into_the_video_field(app, community_add_post_poster):
    client, token, community, author, english = community_add_post_poster
    elsewhere = make_community('elsewhere')
    db.session.commit()
    source = Post(user_id=author.id, community_id=elsewhere.id,
                  title='A video', body='', url='https://example.com/v.mp4',
                  ap_id='https://test.piefed.local/post/video')
    db.session.add(source)
    db.session.commit()

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        client.get(url(app, 'community.add_post', actor=community.name,
                       type='video') + f'?source={source.id}')

    assert render.call_args.kwargs['form'].video_url.data == 'https://example.com/v.mp4'


def test_crossposting_a_deleted_post_is_a_404(app, community_add_post_poster):
    """A deleted post's content must not come back this way."""
    client, token, community, author, english = community_add_post_poster
    elsewhere = make_community('elsewhere')
    db.session.commit()
    source = Post(user_id=author.id, community_id=elsewhere.id, title='Gone',
                  body='', url='https://example.com/x', deleted=True,
                  ap_id='https://test.piefed.local/post/gone')
    db.session.add(source)
    db.session.commit()

    response = client.get(url(app, 'community.add_post', actor=community.name,
                              type='link') + f'?source={source.id}')

    assert response.status_code == 404


def test_a_source_id_that_does_not_exist_is_a_404(app, community_add_post_poster):
    client, token, community, author, english = community_add_post_poster

    response = client.get(url(app, 'community.add_post', actor=community.name,
                              type='link') + '?source=999999')

    assert response.status_code == 404


def test_an_unresolvable_community_is_a_404(app, community_add_post_poster):
    client, token, community, author, english = community_add_post_poster

    response = client.get(url(app, 'community.add_post',
                              actor='no-such-community', type='discussion'))

    assert response.status_code == 404


def test_an_unknown_post_type_is_a_404(app, community_add_post_poster):
    client, token, community, author, english = community_add_post_poster

    response = client.get(url(app, 'community.add_post', actor=community.name,
                              type='not-a-type'))

    assert response.status_code == 404


def test_a_failed_post_does_not_put_the_exception_on_the_page(app, community_add_post_poster,
                                                              caplog):
    """make_post reaches image processing, remote fetches and plugin hooks, so an exception's text can name a path, a
    host or a library internal. It goes to the log and not to the page.
    """
    client, token, community, author, english = community_add_post_poster
    secret = '/srv/piefed/media/tmp/upload-4f2a.png: Permission denied'

    with patch('app.shared.post.make_post', side_effect=RuntimeError(secret)):
        with patch('app.community.routes.flash') as flashed:
            with patch('app.community.routes.render_template', return_value='rendered'):
                client.post(url(app, 'community.add_post',
                                actor=community.name, type='discussion'),
                            data=_post_payload(token, english, community),
                            content_type='multipart/form-data')

    flashed_text = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert flashed_text, 'the form did not validate, so make_post was never reached'
    assert secret not in flashed_text
    assert 'server log' in flashed_text
    assert secret in caplog.text


def test_a_non_moderator_cannot_sticky_their_own_post(app, community_add_post_poster):
    """The route only disables the checkbox, which a client can submit anyway. The real check is in make_post, and this
    test reaches it.
    """
    client, token, community, author, english = community_add_post_poster
    assert not community.is_moderator(author)

    with patch('app.community.routes.render_template', return_value='rendered'):
        client.post(url(app, 'community.add_post', actor=community.name,
                        type='discussion'),
                    data=_post_payload(token, english, community, title='Not pinned',
                                       sticky='y'),
                    content_type='multipart/form-data')

    post = Post.query.filter_by(title='Not pinned').first()
    assert post is not None
    assert post.sticky is False


def test_a_moderator_can_sticky_their_own_post(app, community_add_post_poster):
    from app.models import CommunityMember

    client, token, community, author, english = community_add_post_poster
    # the fixture already made them a member, and a second row would break the primary key
    membership = CommunityMember.query.filter_by(community_id=community.id,
                                                 user_id=author.id).one()
    membership.is_moderator = True
    db.session.commit()

    with patch('app.shared.post.sticky_post') as sticky:
        with patch('app.community.routes.render_template', return_value='rendered'):
            client.post(url(app, 'community.add_post', actor=community.name,
                            type='discussion'),
                        data=_post_payload(token, english, community, title='Pinned',
                                           sticky='y'),
                        content_type='multipart/form-data')

    post = Post.query.filter_by(title='Pinned').first()
    assert post is not None and post.sticky is True
    # stickiness federates separately from the post itself
    assert sticky.call_args.args == (post.id, True, 1)


@pytest.mark.parametrize('type_name', ['discussion', 'link', 'image', 'video',
                                       'poll', 'event'])
def test_each_post_type_renders_its_own_form(app, community_add_post_poster, type_name):
    client, token, community, author, english = community_add_post_poster

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.get(url(app, 'community.add_post',
                                  actor=community.name, type=type_name))

    assert response.status_code == 200
    assert render.call_args.kwargs['form'] is not None


def test_the_default_post_type_is_used_when_none_is_given(app, community_add_post_poster):
    """The community chooses what its new-post page opens on."""
    client, token, community, author, english = community_add_post_poster
    community.default_post_type = 'discussion'
    db.session.commit()

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        client.get(url(app, 'community.add_post', actor=community.name))

    from app.constants import POST_TYPE_ARTICLE
    assert render.call_args.kwargs['post_type'] == POST_TYPE_ARTICLE


def test_a_community_with_no_default_falls_back_to_link(app, community_add_post_poster):
    client, token, community, author, english = community_add_post_poster
    community.default_post_type = None
    db.session.commit()

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        client.get(url(app, 'community.add_post', actor=community.name))

    from app.constants import POST_TYPE_LINK as LINK
    assert render.call_args.kwargs['post_type'] == LINK


@pytest.mark.parametrize('column, field', [('nsfw', 'nsfw'), ('nsfl', 'nsfl'),
                                           ('ai_generated', 'ai_generated')])
def test_a_communitys_content_flags_are_forced_on(app, community_add_post_poster, column, field):
    """The matching checkbox is ticked and disabled, so every post inherits the flag."""
    client, token, community, author, english = community_add_post_poster
    setattr(community, column, True)
    db.session.commit()

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        client.get(url(app, 'community.add_post', actor=community.name,
                       type='discussion'))

    form = render.call_args.kwargs['form']
    assert getattr(form, field).data is True
    flags = ('nsfw', 'nsfl', 'ai_generated')
    assert [flag for flag in flags if (getattr(form, flag).render_kw or {}).get('disabled')] == [field]


def test_a_community_with_flair_offers_it(app, community_add_post_poster):
    from app.models import CommunityFlair

    client, token, community, author, english = community_add_post_poster
    db.session.add(CommunityFlair(community_id=community.id, flair='Question',
                                  text_color='#000000',
                                  background_color='#ffffff'))
    db.session.commit()

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        client.get(url(app, 'community.add_post', actor=community.name,
                       type='discussion'))

    form = render.call_args.kwargs['form']
    assert form.flair is not None
    assert 'Question' in [choice.label for choice in form.flair.choices]


def test_a_community_without_flair_drops_the_field(app, community_add_post_poster):
    """`del form.flair` takes the field out of `_fields` but leaves the attribute as None, so `hasattr` would not show
    that it is gone.
    """
    client, token, community, author, english = community_add_post_poster

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        client.get(url(app, 'community.add_post', actor=community.name,
                       type='discussion'))

    form = render.call_args.kwargs['form']
    assert form.flair is None
    assert 'flair' not in form._fields


def test_a_poll_opens_with_a_three_day_default(app, community_add_post_poster):
    """A poll with no end date never closes."""
    client, token, community, author, english = community_add_post_poster

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        client.get(url(app, 'community.add_post', actor=community.name,
                       type='poll'))

    assert render.call_args.kwargs['form'].finish_in.data == '3d'


def test_an_event_opens_online_in_the_users_timezone(app, community_add_post_poster):
    client, token, community, author, english = community_add_post_poster
    author.timezone = 'Europe/London'
    db.session.commit()

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        client.get(url(app, 'community.add_post', actor=community.name,
                       type='event'))

    form = render.call_args.kwargs['form']
    assert form.online.data is True
    assert form.event_timezone.data == 'Europe/London'


@pytest.mark.parametrize('owner, attribute', [('community', 'posting_warning'),
                                              ('instance', 'posting_warning')])
def test_a_posting_warning_is_shown(app, community_add_post_poster, owner, attribute):
    """The community and its instance each have a warning of their own."""
    client, token, community, author, english = community_add_post_poster
    target = community if owner == 'community' else community.instance
    setattr(target, attribute, 'Read the rules first')
    db.session.commit()

    with patch('app.community.routes.flash') as flashed:
        with patch('app.community.routes.render_template', return_value='rendered'):
            client.get(url(app, 'community.add_post', actor=community.name,
                           type='discussion'))

    assert 'Read the rules first' in [call.args[0] for call in flashed.call_args_list]


@pytest.mark.parametrize('type_name, field', [('link', 'link_url'),
                                              ('video', 'video_url')])
def test_a_link_query_parameter_prefills_the_form(app, community_add_post_poster, type_name,
                                                  field):
    """Bookmarklets and share targets arrive this way."""
    client, token, community, author, english = community_add_post_poster

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        client.get(url(app, 'community.add_post', actor=community.name,
                       type=type_name)
                   + '?link=https://example.com/x&title=Shared')

    form = render.call_args.kwargs['form']
    assert getattr(form, field).data == 'https://example.com/x'
    assert form.title.data == 'Shared'


def test_a_post_in_an_unexpected_language_warns(app, community_add_post_poster):
    """The community lists the languages it wants. The warning is advice, not a refusal."""
    client, token, community, author, english = community_add_post_poster
    french = Language(code='fr', name='French')
    db.session.add(french)
    db.session.commit()
    community.languages.append(french)
    db.session.commit()
    author.language_id = english.id
    db.session.commit()

    with patch('app.community.routes.flash') as flashed:
        with patch('app.community.routes.render_template', return_value='rendered'):
            client.get(url(app, 'community.add_post', actor=community.name,
                           type='discussion'))

    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'prefers posts in' in messages


def test_a_community_that_only_accepts_undetermined_does_not_warn(app, community_add_post_poster):
    """Language 1 is always "Undetermined", and a community that lists only that has stated no preference."""
    client, token, community, author, english = community_add_post_poster

    with patch('app.community.routes.flash') as flashed:
        with patch('app.community.routes.render_template', return_value='rendered'):
            client.get(url(app, 'community.add_post', actor=community.name,
                           type='discussion'))

    messages = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'prefers posts in' not in messages


def test_a_banned_user_cannot_post(app, community_add_post_poster):
    client, token, community, author, english = community_add_post_poster
    author.banned = True
    db.session.commit()

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        client.get(url(app, 'community.add_post', actor=community.name,
                       type='discussion'))

    assert render.call_args_list == []


def test_a_user_banned_from_posting_still_gets_the_form(app, community_add_post_poster):
    """The account may post, but make_post holds what it posts for review (POST_STATUS_REVIEWING)."""
    client, token, community, author, english = community_add_post_poster
    author.ban_posts = True
    db.session.commit()

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        client.get(url(app, 'community.add_post', actor=community.name,
                       type='discussion'))

    assert render.call_args.args[0] == 'community/add_post.html'


def test_a_post_held_for_review_tells_its_author_and_asks_the_admins_and_staff(app, community_add_post_poster):
    """Whoever holds `administer communities pages` is notified, with a link to the approval queue
    (notify_admins_of_post_needing_approval).
    """
    client, token, community, author, english = community_add_post_poster
    author.ban_posts = True
    admin, staffer = make_user(author.instance, 'boss', local=True), make_user(author.instance, 'helper', local=True)
    admin.roles.append(Role.admin() or Role(name='Admin', built_in=True))
    staff_role = Role.query.filter_by(name='Staff').first() or Role(name='Staff')
    staffer.roles.append(staff_role)
    db.session.flush()
    db.session.add(RolePermission(role_id=staff_role.id, permission='administer communities pages'))
    db.session.commit()
    hooked = []

    def hook(name, data=None, **kwargs):  # every hook goes through fire_hook, so pass the data on
        hooked.append(name)
        return data

    with patch('app.community.util.plugins.fire_hook', side_effect=hook), \
            patch('app.community.routes.render_template', return_value='rendered'):
        response = client.post(url(app, 'community.add_post', actor=community.name, type='discussion'),
                               data=_post_payload(token, english, community, title='Held back'),
                               content_type='multipart/form-data')

    assert response.status_code == 302
    post = Post.query.filter_by(title='Held back').one()
    assert post.status == POST_STATUS_REVIEWING
    asked = Notification.query.filter_by(subtype='new_post_for_approval').all()
    assert {n.user_id for n in asked} >= {admin.id, staffer.id}
    assert {n.url for n in asked} == {'/admin/content?show=approval'}
    assert 'new_post_for_approval' in hooked


def test_a_successful_post_clears_the_draft_cookies(app, community_add_post_poster):
    """The title and body are kept in cookies while the user switches post type. Left there, they would fill in the
    next new post.
    """
    client, token, community, author, english = community_add_post_poster

    with patch('app.community.routes.render_template', return_value='rendered'):
        response = client.post(url(app, 'community.add_post',
                                   actor=community.name, type='discussion'),
                               data=_post_payload(token, english, community,
                                                  title='Draft cleared'),
                               content_type='multipart/form-data')

    assert response.status_code == 302
    cleared = ' '.join(response.headers.getlist('Set-Cookie'))
    for cookie in ('post_title', 'post_description', 'post_tags'):
        assert cookie in cleared


def test_posting_to_a_community_chosen_in_the_form_uses_that_community(app,
                                                                        community_add_post_poster):
    """The form names the community, so the target can differ from the one in the URL."""
    client, token, community, author, english = community_add_post_poster
    elsewhere = make_community('elsewhere')
    db.session.commit()
    make_community_member(author, elsewhere)
    db.session.commit()

    with patch('app.community.routes.render_template', return_value='rendered'):
        client.post(url(app, 'community.add_post', actor=community.name,
                        type='discussion'),
                    data=_post_payload(token, english, elsewhere,
                                       title='Went elsewhere'),
                    content_type='multipart/form-data')

    post = Post.query.filter_by(title='Went elsewhere').first()
    assert post is not None
    assert post.community_id == elsewhere.id


class FakePost:
    """What a patched make_post returns: the attributes the route reads afterwards. A MagicMock will not do, because
    the route may look the post up by its `id`.
    """

    sticky = False
    slug = '/post/1'
    status = POST_STATUS_PUBLISHED   # not REVIEWING: the route takes the published path
    id = 1


def _type_extras(type_name):
    """The fields each post type requires. Without them the form refuses the submission and make_post is never reached.
    """
    if type_name == 'image':
        return {}
    if type_name == 'video':
        return {'video_url': 'https://example.com/v.mp4'}
    if type_name == 'poll':
        return {'mode': 'single', 'finish_in': '3d',
                'choice_1': 'Yes', 'choice_2': 'No'}
    if type_name == 'link':
        return {'link_url': 'https://example.com/a'}
    if type_name == 'event':
        return {'start_datetime': '2099-01-01T10:00',
                'end_datetime': '2099-01-01T12:00',
                'event_timezone': 'Europe/London', 'online': 'y',
                'online_link': 'https://example.com/call',
                'max_attendees': '10', 'join_mode': 'free'}
    return {}


def test_a_post_without_a_community_field_falls_back_to_the_actor(app, community_add_post_poster):
    """`communities` is a required field, so the form is refused, but the community is looked up before that and the
    page is shown again for the one in the URL.
    """
    client, token, community, author, english = community_add_post_poster
    payload = _post_payload(token, english, community)
    del payload['communities']

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.post(url(app, 'community.add_post',
                                   actor=community.name, type='discussion'),
                               data=payload,
                               content_type='multipart/form-data')

    assert response.status_code == 200
    assert render.call_args.kwargs['community'].id == community.id


@pytest.mark.parametrize('type_name', ['image', 'event', 'video'])
def test_the_upload_types_pass_the_file_through(app, community_add_post_poster, type_name):
    client, token, community, author, english = community_add_post_poster
    payload = _post_payload(token, english, community, title='With a file',
                            **_type_extras(type_name))
    payload['image_file'] = (io.BytesIO(b'not really a png'), 'x.png')

    # a video file is taken only in a video channel, from somebody can_upload_media admits
    with patch('app.shared.post.make_post', return_value=FakePost()) as make, \
            patch('app.community.routes.media_kind_for', return_value='video'):
        with patch('app.community.routes.can_upload_media', return_value=True):
            with patch('app.community.routes.render_template', return_value='rendered') as render:
                client.post(url(app, 'community.add_post',
                                actor=community.name, type=type_name),
                            data=payload, content_type='multipart/form-data')

    assert make.call_args is not None, render.call_args.kwargs['form'].errors
    assert make.call_args.kwargs['uploaded_file'].filename == 'x.png'


def test_a_before_post_create_plugin_can_rewrite_the_title_and_body(app, community_add_post_poster):
    """The post is made from what fire_hook returns, as in the API."""
    client, token, community, author, english = community_add_post_poster

    def rewrite(hook_name, data=None, **kwargs):
        if hook_name != 'before_post_create':
            return data
        return {**data, 'title': 'rewritten title', 'content': 'rewritten body'}

    with patch('app.plugins.fire_hook', side_effect=rewrite), \
            patch('app.shared.post.make_post', return_value=FakePost()) as make:
        with patch('app.community.routes.render_template', return_value='rendered') as render:
            client.post(url(app, 'community.add_post', actor=community.name, type='discussion'),
                        data=_post_payload(token, english, community, title='original'),
                        content_type='multipart/form-data')

    assert make.call_args is not None, render.call_args.kwargs['form'].errors
    form = make.call_args.args[0]
    assert form.title.data == 'rewritten title'
    assert form.body.data == 'rewritten body'


def test_a_video_post_without_upload_permission_gets_no_file(app, community_add_post_poster):
    """The account can still post a video by its URL, and the file it attached is dropped."""
    client, token, community, author, english = community_add_post_poster
    payload = _post_payload(token, english, community, title='No video upload',
                            **_type_extras('video'))
    payload['image_file'] = (io.BytesIO(b'not really a png'), 'x.png')

    with patch('app.shared.post.make_post', return_value=FakePost()) as make, \
            patch('app.community.routes.media_kind_for', return_value='video'):
        with patch('app.community.routes.can_upload_media', return_value=False):
            with patch('app.community.routes.render_template', return_value='rendered') as render:
                client.post(url(app, 'community.add_post',
                                actor=community.name, type='video'),
                            data=payload, content_type='multipart/form-data')

    assert make.call_args is not None, render.call_args.kwargs['form'].errors
    assert make.call_args.kwargs['uploaded_file'] is None


@pytest.mark.parametrize('type_name', ['discussion', 'link', 'poll'])
def test_the_other_types_pass_no_file(app, community_add_post_poster, type_name):
    client, token, community, author, english = community_add_post_poster

    with patch('app.shared.post.make_post', return_value=FakePost()) as make:
        with patch('app.community.routes.render_template', return_value='rendered') as render:
            client.post(url(app, 'community.add_post', actor=community.name,
                            type=type_name),
                        data=_post_payload(token, english, community,
                                           title='No file here',
                                           **_type_extras(type_name)),
                        content_type='multipart/form-data')

    assert make.call_args is not None, render.call_args.kwargs['form'].errors
    assert make.call_args.kwargs['uploaded_file'] is None


def test_a_failure_is_logged_and_the_reason_is_not_shown(app, community_add_post_poster):
    client, token, community, author, english = community_add_post_poster

    with patch('app.shared.post.make_post',
               side_effect=RuntimeError('/srv/piefed/media/tmp/secret.png')):
        with patch('app.community.routes.flash') as flashed:
            with patch('app.community.routes.render_template', return_value='rendered'):
                response = client.post(url(app, 'community.add_post',
                                           actor=community.name,
                                           type='discussion'),
                                       data=_post_payload(token, english,
                                                          community),
                                       content_type='multipart/form-data')

    assert response.status_code == 302
    shown = ' '.join(str(call.args[0]) for call in flashed.call_args_list)
    assert 'secret.png' not in shown
    assert 'server log' in shown


def test_a_failure_in_debug_mode_raises(app, community_add_post_poster):
    """A developer wants the traceback, which the redirect would hide."""
    client, token, community, author, english = community_add_post_poster
    app.debug = True
    try:
        with patch('app.shared.post.make_post',
                   side_effect=RuntimeError('boom')):
            with patch('app.community.routes.render_template', return_value='rendered'):
                with pytest.raises(RuntimeError, match='boom'):
                    client.post(url(app, 'community.add_post',
                                    actor=community.name, type='discussion'),
                                data=_post_payload(token, english, community),
                                content_type='multipart/form-data')
    finally:
        app.debug = False


def test_an_instance_that_refuses_local_image_posts_refuses_them(app, community_add_post_poster):
    """`allow_local_image_posts` off must make the form fail, and not only add an error to it."""
    client, token, community, author, english = community_add_post_poster
    site = db.session.get(Site, 1)
    site.allow_local_image_posts = False
    db.session.commit()
    assert community.is_local()

    payload = _post_payload(token, english, community, title='An image post')
    payload['image_file'] = (io.BytesIO(b'x' * 32), 'photo.png')

    with patch('app.shared.post.make_post', return_value=FakePost()) as make:
        with patch('app.community.routes.render_template', return_value='rendered') as render:
            response = client.post(url(app, 'community.add_post',
                                       actor=community.name, type='image'),
                                   data=payload,
                                   content_type='multipart/form-data')

    assert response.status_code == 200
    assert make.call_args is None
    assert render.call_args.kwargs['form'].communities.errors != []


def test_an_instance_that_allows_local_image_posts_accepts_them(app, community_add_post_poster):
    client, token, community, author, english = community_add_post_poster
    site = db.session.get(Site, 1)
    site.allow_local_image_posts = True
    db.session.commit()

    payload = _post_payload(token, english, community, title='An image post')
    payload['image_file'] = (io.BytesIO(b'x' * 32), 'photo.png')

    with patch('app.shared.post.make_post', return_value=FakePost()) as make:
        with patch('app.community.routes.render_template', return_value='rendered'):
            client.post(url(app, 'community.add_post', actor=community.name,
                            type='image'), data=payload,
                        content_type='multipart/form-data')

    assert make.call_args is not None


@pytest.mark.parametrize('field, submitted, stored', [
    ('language_id', 'french', 'english'),
    ('timezone', 'Europe/London', 'Europe/Paris'),
])
def test_a_refused_post_keeps_what_was_typed(app, community_add_post_poster, field, submitted,
                                             stored):
    """A refused submission is shown again as it was typed. Only a GET fills the form in from the account's settings.
    """
    client, token, community, author, english = community_add_post_poster
    french = Language(code='fr', name='French')
    db.session.add(french)
    db.session.commit()
    author.language_id = english.id
    author.timezone = 'Europe/Paris'
    db.session.commit()

    payload = _post_payload(token, english, community, title='x')  # too short
    payload['language_id'] = str(french.id)
    payload['timezone'] = 'Europe/London'

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        response = client.post(url(app, 'community.add_post',
                                   actor=community.name, type='discussion'),
                               data=payload,
                               content_type='multipart/form-data')

    assert response.status_code == 200
    form = render.call_args.kwargs['form']
    expected = french.id if submitted == 'french' else submitted
    assert getattr(form, field).data == expected


def test_a_refused_post_keeps_a_cleared_checkbox(app, community_add_post_poster):
    """A GET ticks `notify_author`, so doing the same for a refused POST would quietly turn notifications back on."""
    client, token, community, author, english = community_add_post_poster
    payload = _post_payload(token, english, community, title='x')
    del payload['notify_author']

    with patch('app.community.routes.render_template', return_value='rendered') as render:
        client.post(url(app, 'community.add_post', actor=community.name,
                        type='discussion'),
                    data=payload, content_type='multipart/form-data')

    assert render.call_args.kwargs['form'].notify_author.data is False


def test_poll_choices_past_the_ninth_are_counted(app, community_add_post_poster):
    """The form has fifteen choice fields and the validator has to count them all, as make_post reads them all."""
    client, token, community, author, english = community_add_post_poster
    payload = _post_payload(token, english, community, title='A poll',
                            mode='single', finish_in='3d')
    for i in range(10, 16):
        payload[f'choice_{i}'] = f'Option {i}'

    with patch('app.shared.post.make_post', return_value=FakePost()) as make:
        with patch('app.community.routes.render_template', return_value='rendered') as render:
            client.post(url(app, 'community.add_post', actor=community.name,
                            type='poll'), data=payload,
                        content_type='multipart/form-data')

    assert make.call_args is not None, render.call_args.kwargs['form'].errors


def test_a_poll_with_one_choice_is_still_refused(app, community_add_post_poster):
    client, token, community, author, english = community_add_post_poster
    payload = _post_payload(token, english, community, title='A poll',
                            mode='single', finish_in='3d', choice_12='Only')

    with patch('app.shared.post.make_post', return_value=FakePost()) as make:
        with patch('app.community.routes.render_template', return_value='rendered') as render:
            client.post(url(app, 'community.add_post', actor=community.name,
                            type='poll'), data=payload,
                        content_type='multipart/form-data')

    assert make.call_args is None
    assert render.call_args.kwargs['form'].choice_2.errors != []


def test_a_poll_with_no_choices_is_refused(app, community_add_post_poster):
    client, token, community, author, english = community_add_post_poster
    payload = _post_payload(token, english, community, title='A poll',
                            mode='single', finish_in='3d')

    with patch('app.shared.post.make_post', return_value=FakePost()) as make:
        with patch('app.community.routes.render_template', return_value='rendered') as render:
            client.post(url(app, 'community.add_post', actor=community.name,
                            type='poll'), data=payload,
                        content_type='multipart/form-data')

    assert make.call_args is None
    assert render.call_args.kwargs['form'].choice_1.errors != []


def test_a_poll_submission_that_omits_a_choice_field_is_not_a_500(app, community_add_post_poster):
    """WTForms leaves a StringField that was not submitted at None and not ''. A browser sends all fifteen choices, but
    other clients need not.
    """
    client, token, community, author, english = community_add_post_poster
    payload = _post_payload(token, english, community, title='A poll',
                            mode='single', finish_in='3d',
                            choice_1='Yes', choice_2='No')

    with patch('app.shared.post.make_post', return_value=FakePost()) as make:
        with patch('app.community.routes.render_template', return_value='rendered'):
            client.post(url(app, 'community.add_post', actor=community.name,
                            type='poll'), data=payload,
                        content_type='multipart/form-data')

    assert make.call_args is not None


def test_a_poll_may_not_repeat(app, community_add_post_poster):
    client, token, community, author, english = community_add_post_poster
    payload = _post_payload(token, english, community, title='A poll',
                            mode='single', finish_in='3d', repeat='weekly',
                            choice_1='Yes', choice_2='No')

    with patch('app.shared.post.make_post', return_value=FakePost()) as make:
        with patch('app.community.routes.render_template', return_value='rendered') as render:
            client.post(url(app, 'community.add_post', actor=community.name,
                            type='poll'), data=payload,
                        content_type='multipart/form-data')

    assert make.call_args is None
    assert render.call_args.kwargs['form'].repeat.errors != []


def test_a_remote_community_still_accepts_images(app, community_add_post_poster):
    """`allow_local_image_posts` is only about local communities."""
    client, token, community, author, english = community_add_post_poster
    site = db.session.get(Site, 1)
    site.allow_local_image_posts = False
    db.session.commit()

    remote = make_community('remote', host='other.example')
    remote.ap_id = 'remote@other.example'
    db.session.commit()
    make_community_member(author, remote)
    db.session.commit()
    assert not remote.is_local()

    payload = _post_payload(token, english, remote, title='A remote image')
    payload['image_file'] = (io.BytesIO(b'x' * 32), 'photo.png')

    with patch('app.shared.post.make_post', return_value=FakePost()) as make:
        with patch('app.community.routes.render_template', return_value='rendered') as render:
            client.post(url(app, 'community.add_post', actor=remote.name,
                            type='image'), data=payload,
                        content_type='multipart/form-data')

    assert make.call_args is not None, render.call_args.kwargs['form'].errors


def test_a_post_with_no_timezone_left_on_the_form_skips_the_timezone_update(app, community_add_post_poster):
    """The timezone field is required, so only a make_post (or a plugin) that clears it gets here. The user's stored
    timezone is then left alone.
    """
    client, token, community, author, english = community_add_post_poster
    author.timezone = 'Europe/Paris'
    db.session.commit()

    def clearing_make_post(form, *args, **kwargs):
        form.timezone.data = ''
        return FakePost()

    with patch('app.shared.post.make_post', side_effect=clearing_make_post):
        response = client.post(url(app, 'community.add_post', actor=community.name, type='discussion'),
                               data=_post_payload(token, english, community), content_type='multipart/form-data')

    assert response.status_code == 302
    db.session.expire_all()
    assert db.session.get(type(author), author.id).timezone == 'Europe/Paris'


@pytest.mark.parametrize('kind', ['link', 'discussion', 'image', 'video', 'audio', 'poll', 'event'])
def test_the_compose_forms_community_picker_keeps_the_type_it_is_on(app, community_add_post_poster, kind, monkeypatch):
    """The type buttons belong to the community the form opened on, so the picker's links go back through
    main.add_post, which builds the form again for the community picked. Only a podcast has the audio form, so the
    community is one here.
    """
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the real template renders form.csrf_token
    client, token, community, author, english = community_add_post_poster
    community.kind = 'podcast'
    db.session.commit()

    html = client.get(url(app, 'community.add_post', actor=community.name, type=kind)).get_data(as_text=True)

    assert f'href="/add_post?community={community.id}&amp;type={kind}"' in html


def test_a_compose_form_opened_without_a_type_keeps_the_type_it_chose(app, community_add_post_poster, monkeypatch):
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    client, token, community, author, english = community_add_post_poster

    html = client.get(url(app, 'community.add_post', actor=community.name)).get_data(as_text=True)

    assert f'&amp;type={community.default_post_type or "link"}"' in html


def test_the_compose_form_names_its_community_and_posts_to_it(app, community_add_post_poster, monkeypatch):
    """The community is shown rather than chosen from a select of them all. The picker changes it, and the hidden
    `communities` field is what the POST reads.
    """
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    client, token, community, author, english = community_add_post_poster

    html = client.get(url(app, 'community.add_post', actor=community.name)).get_data(as_text=True)

    assert f'<strong>{community.display_name()}</strong>' in html
    assert f'<input type="hidden" name="communities" value="{community.id}">' in html
    assert '<select' not in html.split('id="type_of_post"')[1].split('</details>')[0]
    assert 'class="dropdown-item active"' in html


@pytest.fixture
def lemmy_community(community_add_post_poster):
    """A remote community on a Lemmy instance, which takes neither polls nor events (Instance.can_poll/can_event)."""
    client, token, community, author, english = community_add_post_poster
    lemmy = instance('lemmy.example', software='lemmy')
    remote = make_community('remote', host='lemmy.example')
    remote.ap_id = 'remote@lemmy.example'
    remote.instance_id = lemmy.id
    db.session.commit()
    make_community_member(author, remote)
    db.session.commit()
    return remote


def type_buttons(html):
    import re
    return re.search(r'id="type_of_post".*?</div>', html, re.S).group(0)


def test_a_community_that_takes_polls_and_events_shows_their_buttons(app, community_add_post_poster, monkeypatch):
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)   # the real template renders form.csrf_token
    client, token, community, author, english = community_add_post_poster

    buttons = type_buttons(client.get(url(app, 'community.add_post', actor=community.name)).get_data(as_text=True))

    assert f'/community/{community.name}/submit/poll"' in buttons
    assert f'/community/{community.name}/submit/event"' in buttons


def test_a_community_that_takes_no_polls_or_events_shows_no_buttons_for_them(app, community_add_post_poster, lemmy_community,
                                                                              monkeypatch):
    """A disabled button would be a link that does nothing."""
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    client = community_add_post_poster[0]

    buttons = type_buttons(client.get(url(app, 'community.add_post', actor=lemmy_community.link(),
                                          type='link')).get_data(as_text=True))

    assert 'Poll' not in buttons and 'Event' not in buttons
    assert 'href="#"' not in buttons and 'aria-disabled' not in buttons


@pytest.mark.parametrize('kind', ['poll', 'event'])
def test_opening_a_form_the_community_cannot_take_goes_to_its_link_form(app, community_add_post_poster, lemmy_community, kind):
    """Reached when the compose form's community switcher keeps a poll or event type for a Lemmy community."""
    client = community_add_post_poster[0]

    response = client.get(url(app, 'community.add_post', actor=lemmy_community.link(), type=kind))

    assert response.status_code == 302
    assert response.headers['Location'] == f'/community/{lemmy_community.link()}/submit/link'


@pytest.mark.parametrize('kind', ['poll', 'event'])
def test_posting_a_type_the_community_cannot_take_is_refused(app, community_add_post_poster, lemmy_community, kind):
    """The POST's community comes from the form's `communities` field, so a poll form can name a Lemmy community."""
    client, token, community, author, english = community_add_post_poster

    with patch('app.shared.post.make_post', return_value=FakePost()) as make:
        response = client.post(url(app, 'community.add_post', actor=community.name, type=kind),
                               data=_post_payload(token, english, lemmy_community), content_type='multipart/form-data')

    assert response.status_code == 400
    assert make.call_args is None
