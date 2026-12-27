"""Inviting people to a community (app/shared/community.py: create_invite_token, invite_with_email, invite_with_chat)
and its flairs (get_comm_flair_list in app/shared/community_flair.py, and comm_flair_ap_format).

invite_with_chat's message depends on whether the recipient is local, their server's software, who may join and
whether the community is local-only. Most arms are tested from the web and from the API, because the text must not
depend on where the invite came from. Its refusals and a failed delivery return 0 (a missing community raises instead),
so those tests also check whether a conversation was made. send_message, send_email and the like are stubbed.
"""
from types import SimpleNamespace

import pytest
from flask import render_template
from sqlalchemy.exc import NoResultFound

from app import db
from app.constants import INVITE_APPLY, INVITE_MODS_ONLY, SRC_API, SRC_WEB
from app.models import Community, CommunityFlair, CommunityInvitation, Conversation
from app.shared.community import comm_flair_ap_format, create_invite_token, invite_with_chat, invite_with_email
from app.shared.community_flair import get_comm_flair_list
from app.utils import markdown_to_html
from tests.factories import (bearer, make_community, make_community_flair, make_community_member,
                             make_conversation, make_instance, make_user, web_ctx)


def _burn_a_seed():
    """Use up user id 1, who is always an admin. make_community also names user 1 and instance 1 in its foreign keys."""
    inst = make_instance('burn.test')
    burn = make_user(inst, 'burn')
    assert burn.id == 1, f'expected the burn user at id 1, got {burn.id}'
    return inst


def _seed():
    """alice, a member of `community`, and a `bystander` community. The bystander takes community id 1, so an id
    hard-coded in the code would show, and it can hold rows that a query for `community` must leave out."""
    _burn_a_seed()
    instance = make_instance('test.piefed.local')
    user = make_user(instance, 'alice', local=True)
    bystander = make_community('bystander', host='bystander.example')
    community = make_community()
    # a member, so can_invite() passes at INVITE_MEMBERS_ONLY (INVITE_APPLY + 1)
    make_community_member(user, community)
    return SimpleNamespace(instance=instance, user=user, community=community, bystander=bystander)


def test_create_invite_token_mints_a_token_when_none_exists(app, db_session):
    s = _seed()
    recipient = make_user(s.instance, 'bob', local=True)
    assert db.session.query(CommunityInvitation).count() == 0

    token = create_invite_token(s.community, recipient, s.user)

    rows = db.session.query(CommunityInvitation).filter_by(
        community_id=s.community.id, user_id=recipient.id).all()
    assert len(rows) == 1
    assert rows[0].token == token
    assert rows[0].inviter_id == s.user.id


def test_create_invite_token_returns_the_existing_token_unchanged(app, db_session):
    s = _seed()
    recipient = make_user(s.instance, 'bob', local=True)
    existing = CommunityInvitation(token='seededtoken123', community_id=s.community.id,
                                    user_id=recipient.id, inviter_id=s.user.id)
    db.session.add(existing)
    db.session.commit()

    token = create_invite_token(s.community, recipient, s.user)

    assert token == 'seededtoken123'
    assert db.session.query(CommunityInvitation).filter_by(
        community_id=s.community.id, user_id=recipient.id).count() == 1


def test_create_invite_token_ignores_invitations_for_another_user_or_community(
        app, db_session):
    """One decoy invitation shares only the community, the other only the recipient, so a lookup that ignored either
    would return a decoy's token."""
    s = _seed()
    recipient = make_user(s.instance, 'bob', local=True)
    other_user = make_user(s.instance, 'carol', local=True)
    decoy_same_community = CommunityInvitation(
        token='decoysamecommunity', community_id=s.community.id,
        user_id=other_user.id, inviter_id=s.user.id)
    decoy_same_user = CommunityInvitation(
        token='decoysameuser', community_id=s.bystander.id,
        user_id=recipient.id, inviter_id=s.user.id)
    db.session.add_all([decoy_same_community, decoy_same_user])
    db.session.commit()

    token = create_invite_token(s.community, recipient, s.user)

    assert token != 'decoysamecommunity'
    assert token != 'decoysameuser'
    minted = db.session.query(CommunityInvitation).filter_by(
        community_id=s.community.id, user_id=recipient.id).all()
    assert len(minted) == 1
    assert minted[0].token == token
    assert db.session.query(CommunityInvitation).count() == 3


def test_get_comm_flair_list_int_arg_looks_up_by_id(app, db_session):
    s = _seed()
    make_community_flair(s.community, name='alpha')

    result = get_comm_flair_list(s.community.id)

    assert [f.flair for f in result] == ['alpha']


def test_get_comm_flair_list_int_arg_missing_id_raises_NoResultFound(app, db_session):
    _seed()

    with pytest.raises(NoResultFound):
        get_comm_flair_list(999999)


def test_get_comm_flair_list_community_arg_uses_id_directly(app, db_session):
    s = _seed()
    make_community_flair(s.community, name='alpha')

    result = get_comm_flair_list(s.community)

    assert [f.flair for f in result] == ['alpha']


def test_get_comm_flair_list_str_arg_exact_match(app, db_session):
    s = _seed()
    make_community_flair(s.community, name='alpha')
    lookup = f'{s.community.name}@{s.community.ap_domain}'

    result = get_comm_flair_list(lookup)

    assert [f.flair for f in result] == ['alpha']


def test_get_comm_flair_list_str_arg_case_insensitive_fallback(app, db_session):
    s = _seed()
    make_community_flair(s.community, name='alpha')
    exact = f'{s.community.name}@{s.community.ap_domain}'
    assert db.session.query(Community).filter_by(
        name=s.community.name, ap_domain=s.community.ap_domain).first() is not None
    mismatched_case = exact.upper()
    assert mismatched_case != exact
    assert db.session.query(Community).filter_by(
        name=mismatched_case.split('@')[0], ap_domain=mismatched_case.split('@')[1]).first() is None

    result = get_comm_flair_list(mismatched_case)

    assert [f.flair for f in result] == ['alpha']


def test_get_comm_flair_list_str_arg_no_match_raises_NoResultFound(app, db_session):
    _seed()

    with pytest.raises(NoResultFound):
        get_comm_flair_list('nobody@nowhere.example')


def test_get_comm_flair_list_orders_by_flair_name(app, db_session):
    """Made out of order, so the result is not just the order of insertion."""
    s = _seed()
    make_community_flair(s.community, name='zebra')
    make_community_flair(s.community, name='apple')

    result = get_comm_flair_list(s.community)

    assert [f.flair for f in result] == ['apple', 'zebra']


def test_get_comm_flair_list_out_of_contract_arg_raises_TypeError(app, db_session):
    _seed()

    with pytest.raises(TypeError, match='NoneType'):
        get_comm_flair_list(None)


def test_get_comm_flair_list_excludes_a_flair_belonging_to_another_community(
        app, db_session):
    s = _seed()
    make_community_flair(s.community, name='wanted')
    make_community_flair(s.bystander, name='unwanted')

    result = get_comm_flair_list(s.community)

    assert {f.flair for f in result} == {'wanted'}


def test_get_comm_flair_list_str_arg_exact_match_requires_the_ap_domain_too(
        app, db_session):
    """Two communities share a name, so a lookup by name alone could return the wrong one. The query below stands in for
    that lookup, and whichever row it returns gets the unwanted flair: without an ORDER BY the row is PostgreSQL's
    choice, not always the first one made."""
    _seed()
    first = make_community('shared', host='decoy.example')
    second = make_community('shared', host='target.example')
    assert first.name == second.name
    assert first.ap_domain != second.ap_domain

    decoy_id = db.session.query(Community).filter_by(name='shared').first().id
    decoy, target = (first, second) if decoy_id == first.id else (second, first)
    make_community_flair(decoy, name='unwanted')
    make_community_flair(target, name='wanted')

    result = get_comm_flair_list(f'{target.name}@{target.ap_domain}')

    assert {f.flair for f in result} == {'wanted'}


def test_comm_flair_ap_format_int_arg_with_existing_ap_id_returns_full_dict(
        app, db_session):
    """The decoy, made first, has other values, so a query that ignored the id would show."""
    s = _seed()
    decoy = make_community_flair(
        s.bystander, name='decoy', ap_id='https://test.piefed.local/c/decoy/tag/decoy')
    decoy.text_color = '#000000'
    decoy.background_color = '#000000'
    decoy.blur_images = False
    db.session.commit()
    flair = make_community_flair(
        s.community, name='alpha', ap_id='https://test.piefed.local/c/x/tag/existing')
    flair.text_color = '#ff0000'
    flair.background_color = '#00ff00'
    flair.blur_images = True
    db.session.commit()
    assert flair.id != decoy.id

    result = comm_flair_ap_format(flair.id)

    assert result == {
        'type': 'CommunityPostTag',
        'id': 'https://test.piefed.local/c/x/tag/existing',
        'preferredUsername': 'alpha',
        'textColor': '#ff0000',
        'backgroundColor': '#00ff00',
        'blurImages': True,
    }


def test_comm_flair_ap_format_int_arg_missing_id_returns_none(app, db_session):
    """A flair exists, so a query that ignored the id would return it."""
    s = _seed()
    make_community_flair(
        s.community, name='present', ap_id='https://test.piefed.local/c/x/tag/present')

    result = comm_flair_ap_format(999999)

    assert result is None


def test_comm_flair_ap_format_str_arg_returns_full_dict(app, db_session):
    """The decoy, made first, has other values, so a query that ignored the ap_id would show."""
    s = _seed()
    decoy = make_community_flair(
        s.bystander, name='decoy', ap_id='https://test.piefed.local/c/decoy/tag/decoy')
    decoy.text_color = '#000000'
    decoy.background_color = '#000000'
    decoy.blur_images = True
    db.session.commit()
    flair = make_community_flair(
        s.community, name='beta', ap_id='https://test.piefed.local/c/x/tag/beta')
    flair.text_color = '#111111'
    flair.background_color = '#222222'
    flair.blur_images = False
    db.session.commit()

    result = comm_flair_ap_format('https://test.piefed.local/c/x/tag/beta')

    assert result == {
        'type': 'CommunityPostTag',
        'id': 'https://test.piefed.local/c/x/tag/beta',
        'preferredUsername': 'beta',
        'textColor': '#111111',
        'backgroundColor': '#222222',
        'blurImages': False,
    }


def test_comm_flair_ap_format_str_arg_no_match_returns_none(app, db_session):
    """A flair exists, so a query that ignored the ap_id would return it."""
    s = _seed()
    make_community_flair(
        s.community, name='present', ap_id='https://test.piefed.local/c/x/tag/present')

    result = comm_flair_ap_format('no-such-ap-id')

    assert result is None


def test_comm_flair_ap_format_instance_arg_mints_and_persists_ap_id(app, db_session):
    """The row is read again after expire_all(), to see that the new ap_id was committed."""
    s = _seed()
    flair = make_community_flair(s.community, name='gamma', ap_id=None)
    flair.text_color = '#333333'
    flair.background_color = '#444444'
    flair.blur_images = True
    db.session.commit()
    assert flair.ap_id is None

    result = comm_flair_ap_format(flair)

    expected_ap_id = s.community.ap_profile_id + f'/tag/{flair.id}'
    assert result == {
        'type': 'CommunityPostTag',
        'id': expected_ap_id,
        'preferredUsername': 'gamma',
        'textColor': '#333333',
        'backgroundColor': '#444444',
        'blurImages': True,
    }
    db.session.expire_all()
    persisted = db.session.query(CommunityFlair).filter_by(id=flair.id).one()
    assert persisted.ap_id == expected_ap_id


def test_invite_with_email_api_src_authorises_user_and_sends_plain_invite(
        app, db_session, monkeypatch):
    """The expected body is rendered here with the same template. send_email is replaced in app.shared.community, which
    imported it by name."""
    s = _seed()
    calls = []
    monkeypatch.setattr('app.shared.community.send_email',
                        lambda *a, **kw: calls.append(a))

    result = invite_with_email(s.community.id, 'invitee@example.com', SRC_API, bearer(s.user))

    assert result == 1
    assert len(calls) == 1
    subject, sender, recipients, text_body, html_body = calls[0]
    assert subject == f"{s.community.display_name()} on {app.config['SERVER_NAME']}"
    assert sender == f"{s.user.display_name()} <{app.config['MAIL_FROM']}>"
    assert recipients == ['invitee@example.com']
    expected_message = render_template(
        'email/invite_to_community.txt', user=s.user, community=s.community,
        host=app.config['SERVER_URL'], subscribe='subscribe')
    assert text_body == expected_message
    assert html_body == markdown_to_html(expected_message)


def test_invite_with_email_web_src_uses_current_user_and_lemmy_link_when_apply_required(
        app, db_session, monkeypatch):
    """The link carries the inviter's handle instead of a token on purpose: an invitation row needs a recipient with an
    account, and an email invitee may have none. The accept_invite route recognises the '@' and says whom to ask."""
    s = _seed()
    s.community.invitations = INVITE_APPLY + 1
    db.session.commit()
    calls = []
    monkeypatch.setattr('app.shared.community.send_email',
                        lambda *a, **kw: calls.append(a))

    with web_ctx(app, s.user):
        result = invite_with_email(s.community.id, 'invitee@example.com', SRC_WEB)

    assert result == 1
    assert len(calls) == 1
    subject, sender, recipients, text_body, html_body = calls[0]
    assert subject == f"{s.community.display_name()} on {app.config['SERVER_NAME']}"
    assert sender == f"{s.user.display_name()} <{app.config['MAIL_FROM']}>"
    assert recipients == ['invitee@example.com']
    expected_subscribe = f'accept_invite/{s.user.lemmy_link()}'
    assert '@' in s.user.lemmy_link()
    expected_message = render_template(
        'email/invite_to_community.txt', user=s.user, community=s.community,
        host=app.config['SERVER_URL'], subscribe=expected_subscribe)
    assert text_body == expected_message
    assert html_body == markdown_to_html(expected_message)


def test_invite_with_email_api_src_with_invitations_above_apply_uses_lemmy_link(
        app, db_session, monkeypatch):
    """The same link from the API: it depends on the community's setting, not on where the invite came from."""
    s = _seed()
    s.community.invitations = INVITE_APPLY + 1
    db.session.commit()
    calls = []
    monkeypatch.setattr('app.shared.community.send_email',
                        lambda *a, **kw: calls.append(a))

    result = invite_with_email(s.community.id, 'invitee@example.com', SRC_API, bearer(s.user))

    assert result == 1
    assert len(calls) == 1
    subject, sender, recipients, text_body, html_body = calls[0]
    assert subject == f"{s.community.display_name()} on {app.config['SERVER_NAME']}"
    assert sender == f"{s.user.display_name()} <{app.config['MAIL_FROM']}>"
    assert recipients == ['invitee@example.com']
    expected_subscribe = f'accept_invite/{s.user.lemmy_link()}'
    assert '@' in s.user.lemmy_link()
    expected_message = render_template(
        'email/invite_to_community.txt', user=s.user, community=s.community,
        host=app.config['SERVER_URL'], subscribe=expected_subscribe)
    assert text_body == expected_message
    assert html_body == markdown_to_html(expected_message)


def test_invite_with_email_banned_community_returns_0(app, db_session, monkeypatch):
    s = _seed()
    s.community.banned = True
    db.session.commit()
    calls = []
    monkeypatch.setattr('app.shared.community.send_email',
                        lambda *a, **kw: calls.append(a))

    with web_ctx(app, s.user):
        result = invite_with_email(s.community.id, 'invitee@example.com', SRC_WEB)

    assert result == 0
    assert calls == []


def test_invite_with_email_missing_community_raises_NoResultFound(app, db_session):
    s = _seed()

    with web_ctx(app, s.user):
        with pytest.raises(NoResultFound):
            invite_with_email(999999, 'invitee@example.com', SRC_WEB)


def test_invite_with_chat_no_matching_recipient_returns_0_and_creates_no_conversation(
        app, db_session, monkeypatch):
    """search_for_user is replaced in app.shared.community, which imported it by name."""
    s = _seed()
    monkeypatch.setattr('app.shared.community.search_for_user', lambda handle: None)

    result = invite_with_chat(s.community.id, 'nobody', SRC_API, bearer(s.user))

    assert result == 0
    assert db.session.query(Conversation).count() == 0


def test_invite_with_chat_banned_recipient_returns_0_and_creates_no_conversation(
        app, db_session, monkeypatch):
    """Only the recipient's own ban is at work: their instance is allowed."""
    s = _seed()
    recipient = make_user(s.instance, 'banneduser', local=True)
    recipient.banned = True
    db.session.commit()
    monkeypatch.setattr('app.shared.community.search_for_user', lambda handle: recipient)
    monkeypatch.setattr('app.shared.community.instance_banned', lambda domain: False)

    with web_ctx(app, s.user):
        result = invite_with_chat(s.community.id, 'banneduser', SRC_WEB)

    assert result == 0
    assert db.session.query(Conversation).count() == 0


def test_invite_with_chat_banned_instance_returns_0_and_creates_no_conversation(
        app, db_session, monkeypatch):
    """Only the instance's ban is at work: the recipient's own account is not banned."""
    s = _seed()
    recipient = make_user(s.instance, 'remoteuser', local=True)
    recipient.banned = False
    db.session.commit()
    monkeypatch.setattr('app.shared.community.search_for_user', lambda handle: recipient)
    monkeypatch.setattr('app.shared.community.instance_banned', lambda domain: True)

    result = invite_with_chat(s.community.id, 'remoteuser', SRC_API, bearer(s.user))

    assert result == 0
    assert db.session.query(Conversation).count() == 0


def test_invite_with_chat_missing_community_raises_NoResultFound(app, db_session):
    """The error must come before anything is stored, so the conversations are counted too."""
    s = _seed()
    make_user(s.instance, 'bob', local=True)

    with web_ctx(app, s.user):
        with pytest.raises(NoResultFound):
            invite_with_chat(999999, 'bob', SRC_WEB)

    assert db.session.query(Conversation).count() == 0


def test_invite_with_chat_banned_community_returns_0_and_creates_no_conversation(
        app, db_session):
    s = _seed()
    make_user(s.instance, 'carol', local=True)
    s.community.banned = True
    db.session.commit()

    result = invite_with_chat(s.community.id, 'carol', SRC_API, bearer(s.user))

    assert result == 0
    assert db.session.query(Conversation).count() == 0


def test_invite_with_chat_banned_community_web_src_returns_0_and_creates_no_conversation(
        app, db_session):
    s = _seed()
    make_user(s.instance, 'dana', local=True)
    s.community.banned = True
    db.session.commit()

    with web_ctx(app, s.user):
        result = invite_with_chat(s.community.id, 'dana', SRC_WEB)

    assert result == 0
    assert db.session.query(Conversation).count() == 0


def test_invite_with_chat_public_community_message_embeds_community_link(
        app, db_session, monkeypatch):
    """The title differs from the name, so the link and the display name cannot be confused. Also checks that the new
    conversation belongs to the inviter and that the message is sent to it, not to the unrelated conversation."""
    s = _seed()
    s.community.title = 'A Community Worth Joining'
    assert s.community.title != s.community.name
    db.session.commit()
    recipient = make_user(s.instance, 'dora', local=True)
    decoy_a = make_user(s.instance, 'decoy_a', local=True)
    decoy_b = make_user(s.instance, 'decoy_b', local=True)
    make_conversation(decoy_a, decoy_b)
    calls = []
    monkeypatch.setattr('app.chat.util.send_message',
                        lambda message, conversation_id, user=None:
                        calls.append((message, conversation_id)) or object())

    with web_ctx(app, s.user):
        result = invite_with_chat(s.community.id, 'dora', SRC_WEB)

    assert result == 1
    assert len(calls) == 1
    message, sent_to_conversation_id = calls[0]
    pattern_public = (f"this community, check it out: {app.config['SERVER_URL']}/c/"
                      f"{s.community.link()}.\n\n")
    assert pattern_public in message
    assert 'the private community called' not in message

    all_conversations = db.session.query(Conversation).all()
    assert len(all_conversations) == 2
    matches = [c for c in all_conversations
              if {m.id for m in c.members} == {s.user.id, recipient.id}]
    assert len(matches) == 1
    assert matches[0].user_id == s.user.id
    assert sent_to_conversation_id == matches[0].id


def test_invite_with_chat_private_community_message_embeds_display_name(
        app, db_session, monkeypatch):
    """The private counterpart of the test above: the greeting names the community and does not link to it."""
    s = _seed()
    s.community.title = 'A Secret Society'
    assert s.community.title != s.community.name
    s.community.private = True
    db.session.commit()
    recipient = make_user(s.instance, 'erin', local=True)
    decoy_a = make_user(s.instance, 'decoy_c', local=True)
    decoy_b = make_user(s.instance, 'decoy_d', local=True)
    make_conversation(decoy_a, decoy_b)
    calls = []
    monkeypatch.setattr('app.chat.util.send_message',
                        lambda message, conversation_id, user=None: calls.append(message) or object())

    with web_ctx(app, s.user):
        result = invite_with_chat(s.community.id, 'erin', SRC_WEB)

    assert result == 1
    assert len(calls) == 1
    message = calls[0]
    pattern_private = (f"the private community called {s.community.display_name()} on "
                       f"{app.config['SERVER_NAME']}")
    assert pattern_private in message
    assert 'check it out' not in message

    all_conversations = db.session.query(Conversation).all()
    assert len(all_conversations) == 2
    matches = [c for c in all_conversations
              if {m.id for m in c.members} == {s.user.id, recipient.id}]
    assert len(matches) == 1


def test_invite_with_chat_private_community_api_src_still_embeds_display_name(
        app, db_session, monkeypatch):
    """Also checks that the message is sent as the authorised user: send_message defaults to `current_user`, which is
    not the caller of an API request."""
    s = _seed()
    s.community.title = 'An Invitation-Only Circle'
    assert s.community.title != s.community.name
    s.community.private = True
    db.session.commit()
    make_user(s.instance, 'rosa', local=True)
    calls = []
    senders = []
    monkeypatch.setattr('app.chat.util.send_message',
                        lambda message, conversation_id, user=None:
                        senders.append(user) or calls.append(message) or object())

    result = invite_with_chat(s.community.id, 'rosa', SRC_API, bearer(s.user))

    assert result == 1
    assert len(calls) == 1
    assert [sender.id if sender is not None else None for sender in senders] == [s.user.id]
    message = calls[0]
    pattern_private = (f"the private community called {s.community.display_name()} on "
                       f"{app.config['SERVER_NAME']}")
    assert pattern_private in message
    assert 'check it out' not in message


def test_invite_with_chat_local_recipient_apply_open_message_has_subscribe_link(
        app, db_session, monkeypatch):
    s = _seed()
    recipient = make_user(s.instance, 'fiona', local=True)
    decoy_a = make_user(s.instance, 'decoy_e', local=True)
    decoy_b = make_user(s.instance, 'decoy_f', local=True)
    make_conversation(decoy_a, decoy_b)
    calls = []
    monkeypatch.setattr('app.chat.util.send_message',
                        lambda message, conversation_id, user=None: calls.append(message) or object())

    result = invite_with_chat(s.community.id, 'fiona', SRC_API, bearer(s.user))

    assert result == 1
    assert len(calls) == 1
    message = calls[0]
    assert 'check it out' in message
    assert f"{app.config['SERVER_URL']}/c/{s.community.link()}/subscribe." in message
    assert 'accept_invite' not in message
    assert db.session.query(CommunityInvitation).count() == 0

    all_conversations = db.session.query(Conversation).all()
    assert len(all_conversations) == 2
    matches = [c for c in all_conversations
              if {m.id for m in c.members} == {s.user.id, recipient.id}]
    assert len(matches) == 1


def test_invite_with_chat_local_recipient_invite_required_message_has_token_accept_invite_link(
        app, db_session, monkeypatch):
    s = _seed()
    s.community.invitations = INVITE_APPLY + 1
    db.session.commit()
    recipient = make_user(s.instance, 'gabe', local=True)
    calls = []
    monkeypatch.setattr('app.chat.util.send_message',
                        lambda message, conversation_id, user=None: calls.append(message) or object())

    result = invite_with_chat(s.community.id, 'gabe', SRC_API, bearer(s.user))

    assert result == 1
    assert len(calls) == 1
    message = calls[0]
    invite_row = db.session.query(CommunityInvitation).filter_by(
        community_id=s.community.id, user_id=recipient.id).one()
    assert (f"{app.config['SERVER_URL']}/community/{s.community.link()}/accept_invite/"
           f"{invite_row.token}.") in message
    assert 'subscribe' not in message


def test_invite_with_chat_local_recipient_invite_required_web_src_still_has_token_accept_invite_link(
        app, db_session, monkeypatch):
    s = _seed()
    s.community.invitations = INVITE_APPLY + 1
    db.session.commit()
    recipient = make_user(s.instance, 'silas', local=True)
    calls = []
    monkeypatch.setattr('app.chat.util.send_message',
                        lambda message, conversation_id, user=None: calls.append(message) or object())

    with web_ctx(app, s.user):
        result = invite_with_chat(s.community.id, 'silas', SRC_WEB)

    assert result == 1
    assert len(calls) == 1
    message = calls[0]
    assert 'accept_invite' in message
    assert 'subscribe' not in message
    invite_row = db.session.query(CommunityInvitation).filter_by(
        community_id=s.community.id, user_id=recipient.id).one()
    assert (f"{app.config['SERVER_URL']}/community/{s.community.link()}/accept_invite/"
           f"{invite_row.token}.") in message


def test_invite_with_chat_remote_piefed_apply_open_message_has_remote_subscribe_link(
        app, db_session, monkeypatch):
    """The software name is in mixed case, because the comparison must ignore case."""
    s = _seed()
    remote_instance = make_instance('remote-piefed-open.example', software='PieFed')
    recipient = make_user(remote_instance, 'hana', local=False)
    calls = []
    monkeypatch.setattr('app.chat.util.send_message',
                        lambda message, conversation_id, user=None: calls.append(message) or object())

    with web_ctx(app, s.user):
        result = invite_with_chat(s.community.id, recipient.ap_id, SRC_WEB)

    assert result == 1
    assert len(calls) == 1
    message = calls[0]
    assert (f"https://{remote_instance.domain}/c/{s.community.link()}@{s.community.ap_domain}"
           f"/subscribe") in message
    assert f"https://{remote_instance.domain}/community/add_remote." in message
    assert 'accept_invite' not in message
    assert 'You need to be logged in' not in message


def test_invite_with_chat_remote_piefed_apply_open_api_src_still_has_remote_subscribe_link(
        app, db_session, monkeypatch):
    s = _seed()
    remote_instance = make_instance('remote-piefed-open-api.example', software='piefed')
    recipient = make_user(remote_instance, 'nadia', local=False)
    calls = []
    monkeypatch.setattr('app.chat.util.send_message',
                        lambda message, conversation_id, user=None: calls.append(message) or object())

    result = invite_with_chat(s.community.id, recipient.ap_id, SRC_API, bearer(s.user))

    assert result == 1
    assert len(calls) == 1
    message = calls[0]
    assert (f"https://{remote_instance.domain}/c/{s.community.link()}@{s.community.ap_domain}"
           f"/subscribe") in message
    assert f"https://{remote_instance.domain}/community/add_remote." in message
    assert 'accept_invite' not in message
    assert 'You need to be logged in' not in message


def test_invite_with_chat_remote_piefed_local_only_invite_required_message_has_local_accept_invite_link(
        app, db_session, monkeypatch):
    """A local-only community cannot be reached from the recipient's server, so the link is to ours. Pylova is treated
    as PieFed."""
    s = _seed()
    s.community.invitations = INVITE_APPLY + 1
    s.community.local_only = True
    db.session.commit()
    remote_instance = make_instance('remote-piefed-local-only.example', software='pylova')
    recipient = make_user(remote_instance, 'ivan', local=False)
    calls = []
    monkeypatch.setattr('app.chat.util.send_message',
                        lambda message, conversation_id, user=None: calls.append(message) or object())

    with web_ctx(app, s.user):
        result = invite_with_chat(s.community.id, recipient.ap_id, SRC_WEB)

    assert result == 1
    assert len(calls) == 1
    message = calls[0]
    invite_row = db.session.query(CommunityInvitation).filter_by(
        community_id=s.community.id, user_id=recipient.id).one()
    assert (f"{app.config['SERVER_URL']}/community/{s.community.link()}/accept_invite/"
           f"{invite_row.token}.") in message
    assert 'You need to be logged in to a' in message
    assert 'add_remote' not in message
    assert remote_instance.domain not in message


def test_invite_with_chat_remote_piefed_local_only_invite_required_api_src_still_has_local_accept_invite_link(
        app, db_session, monkeypatch):
    s = _seed()
    s.community.invitations = INVITE_APPLY + 1
    s.community.local_only = True
    db.session.commit()
    remote_instance = make_instance('remote-piefed-local-only-api.example', software='pylova')
    recipient = make_user(remote_instance, 'oscar', local=False)
    calls = []
    monkeypatch.setattr('app.chat.util.send_message',
                        lambda message, conversation_id, user=None: calls.append(message) or object())

    result = invite_with_chat(s.community.id, recipient.ap_id, SRC_API, bearer(s.user))

    assert result == 1
    assert len(calls) == 1
    message = calls[0]
    invite_row = db.session.query(CommunityInvitation).filter_by(
        community_id=s.community.id, user_id=recipient.id).one()
    assert (f"{app.config['SERVER_URL']}/community/{s.community.link()}/accept_invite/"
           f"{invite_row.token}.") in message
    assert 'You need to be logged in to a' in message
    assert 'add_remote' not in message
    assert remote_instance.domain not in message


def test_invite_with_chat_remote_piefed_not_local_only_invite_required_message_has_remote_accept_invite_link(
        app, db_session, monkeypatch):
    """The link is to the recipient's own server, with the add_remote page as a fallback."""
    s = _seed()
    s.community.invitations = INVITE_APPLY + 1
    assert s.community.local_only is False
    db.session.commit()
    remote_instance = make_instance('remote-piefed-remote.example', software='piefed')
    recipient = make_user(remote_instance, 'jill', local=False)
    calls = []
    monkeypatch.setattr('app.chat.util.send_message',
                        lambda message, conversation_id, user=None: calls.append(message) or object())

    result = invite_with_chat(s.community.id, recipient.ap_id, SRC_API, bearer(s.user))

    assert result == 1
    assert len(calls) == 1
    message = calls[0]
    invite_row = db.session.query(CommunityInvitation).filter_by(
        community_id=s.community.id, user_id=recipient.id).one()
    assert (f"https://{remote_instance.domain}/community/{s.community.link()}@"
           f"{s.community.ap_domain}/accept_invite/{invite_row.token}") in message
    assert f"https://{remote_instance.domain}/community/add_remote." in message
    assert 'You need to be logged in' not in message


def test_invite_with_chat_remote_piefed_not_local_only_invite_required_web_src_still_has_remote_accept_invite_link(
        app, db_session, monkeypatch):
    s = _seed()
    s.community.invitations = INVITE_APPLY + 1
    assert s.community.local_only is False
    db.session.commit()
    remote_instance = make_instance('remote-piefed-remote-web.example', software='piefed')
    recipient = make_user(remote_instance, 'tariq', local=False)
    calls = []
    monkeypatch.setattr('app.chat.util.send_message',
                        lambda message, conversation_id, user=None: calls.append(message) or object())

    with web_ctx(app, s.user):
        result = invite_with_chat(s.community.id, recipient.ap_id, SRC_WEB)

    assert result == 1
    assert len(calls) == 1
    message = calls[0]
    invite_row = db.session.query(CommunityInvitation).filter_by(
        community_id=s.community.id, user_id=recipient.id).one()
    assert (f"https://{remote_instance.domain}/community/{s.community.link()}@"
           f"{s.community.ap_domain}/accept_invite/{invite_row.token}") in message
    assert f"https://{remote_instance.domain}/community/add_remote." in message
    assert 'You need to be logged in' not in message


def test_invite_with_chat_remote_lemmy_apply_open_message_has_join_link(
        app, db_session, monkeypatch):
    """The software name is in mixed case, because the comparison must ignore case."""
    s = _seed()
    remote_instance = make_instance('remote-lemmy-open.example', software='LEMMY')
    recipient = make_user(remote_instance, 'kara', local=False)
    calls = []
    monkeypatch.setattr('app.chat.util.send_message',
                        lambda message, conversation_id, user=None: calls.append(message) or object())

    with web_ctx(app, s.user):
        result = invite_with_chat(s.community.id, recipient.ap_id, SRC_WEB)

    assert result == 1
    assert len(calls) == 1
    message = calls[0]
    assert (f"clicking 'Join' at https://{remote_instance.domain}/c/{s.community.link()}@"
           f"{s.community.ap_domain}") in message
    assert 'into your search function.' in message
    assert 'accept_invite' not in message
    assert 'You need to be logged in' not in message


def test_invite_with_chat_remote_lemmy_apply_open_api_src_still_has_join_link(
        app, db_session, monkeypatch):
    s = _seed()
    remote_instance = make_instance('remote-lemmy-open-api.example', software='lemmy')
    recipient = make_user(remote_instance, 'petra', local=False)
    calls = []
    monkeypatch.setattr('app.chat.util.send_message',
                        lambda message, conversation_id, user=None: calls.append(message) or object())

    result = invite_with_chat(s.community.id, recipient.ap_id, SRC_API, bearer(s.user))

    assert result == 1
    assert len(calls) == 1
    message = calls[0]
    assert (f"clicking 'Join' at https://{remote_instance.domain}/c/{s.community.link()}@"
           f"{s.community.ap_domain}") in message
    assert 'into your search function.' in message
    assert 'accept_invite' not in message
    assert 'You need to be logged in' not in message


def test_invite_with_chat_remote_mbin_invite_required_message_has_token_accept_invite_link(
        app, db_session, monkeypatch):
    """Lemmy and Mbin have no page that accepts an invite, so the link is to our server. Mbin is treated as Lemmy."""
    s = _seed()
    s.community.invitations = INVITE_APPLY + 1
    db.session.commit()
    remote_instance = make_instance('remote-mbin-token.example', software='mbin')
    recipient = make_user(remote_instance, 'liam', local=False)
    calls = []
    monkeypatch.setattr('app.chat.util.send_message',
                        lambda message, conversation_id, user=None: calls.append(message) or object())

    result = invite_with_chat(s.community.id, recipient.ap_id, SRC_API, bearer(s.user))

    assert result == 1
    assert len(calls) == 1
    message = calls[0]
    invite_row = db.session.query(CommunityInvitation).filter_by(
        community_id=s.community.id, user_id=recipient.id).one()
    assert (f"{app.config['SERVER_URL']}/community/{s.community.link()}/accept_invite/"
           f"{invite_row.token}.") in message
    assert 'You need to be logged in to a' in message
    assert "clicking 'Join'" not in message


def test_invite_with_chat_remote_mbin_invite_required_web_src_still_has_token_accept_invite_link(
        app, db_session, monkeypatch):
    s = _seed()
    s.community.invitations = INVITE_APPLY + 1
    db.session.commit()
    remote_instance = make_instance('remote-mbin-token-web.example', software='mbin')
    recipient = make_user(remote_instance, 'ursula', local=False)
    calls = []
    monkeypatch.setattr('app.chat.util.send_message',
                        lambda message, conversation_id, user=None: calls.append(message) or object())

    with web_ctx(app, s.user):
        result = invite_with_chat(s.community.id, recipient.ap_id, SRC_WEB)

    assert result == 1
    assert len(calls) == 1
    message = calls[0]
    assert "clicking 'Join'" not in message
    assert 'You need to be logged in to a' in message
    invite_row = db.session.query(CommunityInvitation).filter_by(
        community_id=s.community.id, user_id=recipient.id).one()
    assert (f"{app.config['SERVER_URL']}/community/{s.community.link()}/accept_invite/"
           f"{invite_row.token}.") in message


def test_invite_with_chat_remote_other_software_message_replaces_greeting_with_rendered_template(
        app, db_session, monkeypatch):
    """For other software the rendered template replaces the greeting instead of being added to it. The template also
    opens with "Hi there,", so the greeting's own words are checked to be gone."""
    s = _seed()
    assert s.community.private is False
    remote_instance = make_instance('remote-other-software.example')
    assert remote_instance.software == 'mastodon'
    recipient = make_user(remote_instance, 'maya', local=False)
    calls = []
    monkeypatch.setattr('app.chat.util.send_message',
                        lambda message, conversation_id, user=None: calls.append(message) or object())

    result = invite_with_chat(s.community.id, recipient.ap_id, SRC_API, bearer(s.user))

    assert result == 1
    assert len(calls) == 1
    message = calls[0]
    expected_message = render_template('email/invite_to_community.txt', user=s.user,
                                       community=s.community, host=app.config['SERVER_NAME'])
    assert message == expected_message
    assert 'check it out' not in message
    assert 'Create an account' in message


def test_invite_with_chat_remote_other_software_web_src_still_replaces_greeting_with_rendered_template(
        app, db_session, monkeypatch):
    s = _seed()
    assert s.community.private is False
    remote_instance = make_instance('remote-other-software-web.example')
    assert remote_instance.software == 'mastodon'
    recipient = make_user(remote_instance, 'quinn', local=False)
    calls = []
    monkeypatch.setattr('app.chat.util.send_message',
                        lambda message, conversation_id, user=None: calls.append(message) or object())

    with web_ctx(app, s.user):
        result = invite_with_chat(s.community.id, recipient.ap_id, SRC_WEB)

    assert result == 1
    assert len(calls) == 1
    message = calls[0]
    expected_message = render_template('email/invite_to_community.txt', user=s.user,
                                       community=s.community, host=app.config['SERVER_NAME'])
    assert message == expected_message
    assert 'check it out' not in message
    assert 'Create an account' in message


def test_invite_with_chat_failed_delivery_returns_0_and_still_creates_conversation(
        app, db_session, monkeypatch):
    """Unlike the refusals, which also return 0, this happens after the conversation is stored."""
    s = _seed()
    recipient = make_user(s.instance, 'noor', local=True)
    calls = []
    monkeypatch.setattr('app.chat.util.send_message',
                        lambda message, conversation_id, user=None: calls.append(message) or None)

    with web_ctx(app, s.user):
        result = invite_with_chat(s.community.id, 'noor', SRC_WEB)

    assert result == 0
    assert len(calls) == 1
    message = calls[0]
    assert f"{app.config['SERVER_URL']}/c/{s.community.link()}/subscribe." in message
    assert 'accept_invite' not in message

    all_conversations = db.session.query(Conversation).all()
    assert len(all_conversations) == 1
    assert {m.id for m in all_conversations[0].members} == {s.user.id, recipient.id}


def test_invite_with_chat_failed_delivery_api_src_also_returns_0(
        app, db_session, monkeypatch):
    s = _seed()
    recipient = make_user(s.instance, 'viktor', local=True)
    calls = []
    monkeypatch.setattr('app.chat.util.send_message',
                        lambda message, conversation_id, user=None: calls.append(message) or None)

    result = invite_with_chat(s.community.id, 'viktor', SRC_API, bearer(s.user))

    assert result == 0
    assert len(calls) == 1

    all_conversations = db.session.query(Conversation).all()
    assert len(all_conversations) == 1
    assert {m.id for m in all_conversations[0].members} == {s.user.id, recipient.id}


def test_comm_flair_ap_format_declares_that_it_can_return_none():
    import typing
    from app.shared import community as community_module

    hints = typing.get_type_hints(community_module.comm_flair_ap_format)

    assert type(None) in typing.get_args(hints['return'])


def test_invite_with_email_refuses_a_user_the_community_does_not_let_invite(app, db_session, monkeypatch):
    """The web route checks can_invite() too, but an API caller has only this check."""
    s = _seed()
    s.community.invitations = INVITE_MODS_ONLY
    db.session.commit()
    calls = []
    monkeypatch.setattr('app.shared.community.send_email',
                        lambda *a, **kw: calls.append(a))

    result = invite_with_email(s.community.id, 'invitee@example.com', SRC_API, auth=bearer(s.user))

    assert result == 0
    assert calls == []


def test_invite_with_chat_refuses_a_user_the_community_does_not_let_invite(app, db_session, monkeypatch):
    s = _seed()
    s.community.invitations = INVITE_MODS_ONLY
    recipient = make_user(s.instance, 'invitee', local=True)
    db.session.commit()
    monkeypatch.setattr('app.shared.community.search_for_user', lambda handle: recipient)
    monkeypatch.setattr('app.shared.community.instance_banned', lambda domain: False)

    result = invite_with_chat(s.community.id, 'invitee', SRC_API, auth=bearer(s.user))

    assert result == 0
    assert db.session.query(Conversation).count() == 0
