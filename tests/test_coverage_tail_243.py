"""Three parts of app/activitypub/util.py: a reported comment in a community that nobody moderates, which goes to the
admins, the Accept sent to a peer that asks to quote a post, and the languages and emojis of the /api/v3/site document.
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import g

from app import db
from app.activitypub.util import process_quote_boost, process_report
from app.constants import NOTIF_REPORT
from app.models import (Community, Emoji, Instance, Language, Notification, Post,
                        PostReply, Report, Site, User)
from tests.factories import (make_community, make_community_member, make_instance,
                             make_post, make_post_reply, make_user)


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    g.site.private_instance = False
    return SimpleNamespace(app=app, site=g.site, baseline=api_baseline)


class TestReportingACommentNobodyModerates:
    """`un_moderated` marks a community whose moderators are all inactive. Without the admins, nobody would see a
    report there.
    """

    @pytest.fixture
    def seeded(self, env):
        community = make_community('quietland')
        community.un_moderated = True
        author = make_user(env.baseline.instance_local, 'commentauthor', local=True)
        admin = make_user(env.baseline.instance_local, 'siteadmin', local=True)
        reporter = make_user(env.baseline.instance_remote, 'reporter')
        reporter.ap_id = 'reporter@remote.test'
        db.session.commit()
        make_community_member(author, community)
        post = make_post(community, author, ap_id='https://test.piefed.local/p/1')
        db.session.commit()
        reply = make_post_reply(post, author, body='the reported comment')
        reply.ap_id = 'https://test.piefed.local/comment/1'
        db.session.commit()
        g.admin_ids = [admin.id]
        env.community = community
        env.post = post
        env.reply = reply
        env.admin = admin
        env.reporter = reporter
        return env

    def _report(self, env, reported=None):
        return process_report(env.reporter, reported or env.reply,
                              {'summary': 'spam'}, db.session)

    def test_the_admins_are_told_about_a_comment_nobody_moderates(self, seeded):
        """The template shows a different block for each subtype."""
        assert self._report(seeded) is True

        notification = Notification.query.filter_by(user_id=seeded.admin.id).one()
        assert notification.subtype == 'comment_reported'
        assert notification.notif_type == NOTIF_REPORT
        assert notification.url.startswith('/admin/report')

    def test_the_admin_notification_counter_goes_up(self, seeded):
        """The badge is what an admin sees first."""
        before = seeded.admin.unread_notifications or 0

        self._report(seeded)

        db.session.refresh(seeded.admin)
        assert seeded.admin.unread_notifications == before + 1

    def test_a_moderated_community_does_not_escalate(self, seeded):
        """Its moderators were told already. Telling the admins too would make every report a site-wide alert."""
        seeded.community.un_moderated = False
        db.session.commit()

        self._report(seeded)

        assert Notification.query.filter_by(user_id=seeded.admin.id).count() == 0

    def test_a_remote_community_does_not_escalate(self, seeded):
        """A remote community's moderators are on its own instance."""
        seeded.community.ap_id = 'quietland@remote.test'
        seeded.community.ap_profile_id = 'https://remote.test/c/quietland'
        db.session.commit()

        self._report(seeded)

        assert Notification.query.filter_by(user_id=seeded.admin.id).count() == 0

    def test_the_report_is_filed_and_counted_either_way(self, seeded):
        """The report itself does not depend on who was notified."""
        seeded.community.un_moderated = False
        db.session.commit()

        assert self._report(seeded) is True

        db.session.refresh(seeded.reply)
        assert seeded.reply.reports == 1
        assert Report.query.filter_by(suspect_post_reply_id=seeded.reply.id).count() == 1

    def test_a_comment_exempt_from_reports_records_nothing(self, seeded):
        """`reports == -1` exempts a comment. The False tells the caller not to log a success."""
        seeded.reply.reports = -1
        db.session.commit()

        assert self._report(seeded) is False
        assert Report.query.count() == 0


class TestAcceptingAQuoteRequest:
    """FEP-044f: a peer that wants to quote a post here sends a QuoteRequest, and this instance answers with an Accept
    signed by the post's author.
    """

    @pytest.fixture
    def seeded(self, env):
        community = make_community('quoteland')
        author = make_user(env.baseline.instance_local, 'quotedauthor', local=True)
        author.private_key = 'a private key'
        peer = make_instance('quoter.example')
        peer.inbox = 'https://quoter.example/inbox'
        quoter = make_user(peer, 'thequoter')
        quoter.ap_id = 'thequoter@quoter.example'
        quoter.ap_profile_id = 'https://quoter.example/u/thequoter'
        db.session.commit()
        make_community_member(author, community)
        post = make_post(community, author, ap_id='https://test.piefed.local/p/1')
        db.session.commit()
        env.post = post
        env.author = author
        env.quoter = quoter
        env.peer = peer
        env.community = community
        return env

    def _activity(self, seeded):
        return {'type': 'QuoteRequest',
                'id': 'https://quoter.example/activities/1',
                'actor': seeded.quoter.ap_profile_id,
                'object': seeded.post.ap_id,
                'instrument': {'id': 'https://quoter.example/p/9'}}

    def _boost(self, seeded, post_ap=None):
        """Process the request. Returns the calls that would have sent an Accept."""
        sent = []
        with patch('app.activitypub.util.find_actor_or_create_cached',
                   return_value=seeded.quoter), \
                patch('app.activitypub.util.send_post_request',
                      side_effect=lambda *args, **kwargs: sent.append((args, kwargs))):
            process_quote_boost(self._activity(seeded),
                                post_ap if post_ap is not None else seeded.post.ap_id,
                                'https://quoter.example/p/9')
        return sent

    def test_an_accept_is_sent_to_the_quoters_inbox_signed_by_the_author(self, seeded):
        """It goes to the inbox of the quoter's instance, signed with the key of the post's author and not the
        instance's.
        """
        sent = self._boost(seeded)

        assert len(sent) == 1
        args, _kwargs = sent[0]
        assert args[0] == 'https://quoter.example/inbox'
        assert args[2] == 'a private key'

    def test_the_accept_names_the_request_it_answers(self, seeded):
        """Without the request in it, the peer could not tell what was granted."""
        args, _kwargs = self._boost(seeded)[0]
        accept = args[1]

        assert accept['type'] == 'Accept'
        assert accept['object'] == self._activity(seeded)
        assert accept['actor'] == seeded.author.public_url()
        assert accept['to'] == seeded.quoter.ap_profile_id

    def test_the_accept_carries_a_stamped_authorisation_url(self, seeded):
        """`result` is where the quote can be verified, so it must be on this instance."""
        args, _kwargs = self._boost(seeded)[0]

        assert args[1]['result'].startswith(
            f"{seeded.app.config['SERVER_URL']}/quote_boost_auth?stamp=")

    def test_a_quote_of_a_reply_is_answered_too(self, seeded):
        """The quoted object may be a comment."""
        reply = make_post_reply(seeded.post, seeded.author, body='a quoted comment')
        reply.ap_id = 'https://test.piefed.local/comment/1'
        db.session.commit()

        sent = self._boost(seeded, post_ap=reply.ap_id)

        assert len(sent) == 1

    def test_nothing_is_sent_for_a_post_this_instance_does_not_have(self, seeded):
        """The id comes from the peer, so it may name anything."""
        assert self._boost(seeded, post_ap='https://quoter.example/p/nothing') == []

    def test_nothing_is_sent_for_a_remote_authors_post(self, seeded):
        """Only the author can allow a quote. A post that this instance merely holds a copy of is not ours to accept."""
        seeded.author.ap_id = 'quotedauthor@remote.test'
        seeded.author.ap_profile_id = 'https://remote.test/u/quotedauthor'
        db.session.commit()

        assert self._boost(seeded) == []

    def test_nothing_is_sent_when_the_quoters_instance_has_no_inbox(self, seeded):
        seeded.peer.inbox = None
        db.session.commit()

        assert self._boost(seeded) == []


class TestWhatTheSiteDictPublishes:
    """`lemmy_site_data()` builds the /api/v3/site document that Lemmy-compatible clients read."""

    @pytest.fixture
    def seeded(self, env):
        for code, name in (('und', 'Undetermined'), ('en', 'English'),
                           ('fr', 'French')):
            if Language.query.filter_by(code=code).first() is None:
                db.session.add(Language(code=code, name=name))
        db.session.commit()
        return env

    def _dict(self):
        from app.activitypub.util import lemmy_site_data
        from app.storefront import primary_domain

        return lemmy_site_data(primary_domain())

    def test_every_language_is_listed_but_only_two_are_discussion_languages(self, seeded):
        """The discussion languages are fixed in the code to undetermined and English, until there is an admin setting.
        """
        data = self._dict()

        codes = {entry['code'] for entry in data['all_languages']}
        assert {'und', 'en', 'fr'} <= codes

        discussion = set(data['discussion_languages'])
        english = Language.query.filter_by(code='en').one()
        french = Language.query.filter_by(code='fr').one()
        assert english.id in discussion
        assert french.id not in discussion

    def test_a_local_emoji_is_published_with_its_shortcode_and_keywords(self, seeded):
        """The shortcode loses the token's colons, and each alias becomes a keyword object."""
        db.session.add(Emoji(token=':partyparrot:', url='https://test.piefed.local/e.png',
                             category='fun', aliases='party parrot', instance_id=1))
        db.session.commit()

        emojis = self._dict()['custom_emojis']

        entry = next(e for e in emojis
                     if e['custom_emoji']['shortcode'] == 'partyparrot')
        assert entry['custom_emoji']['image_url'] == 'https://test.piefed.local/e.png'
        assert entry['custom_emoji']['category'] == 'fun'
        # each keyword names its emoji, as Lemmy 0.19's model requires (Jerboa decodes this document)
        assert [keyword['keyword'] for keyword in entry['keywords']] == ['party', 'parrot']
        assert {keyword['custom_emoji_id'] for keyword in entry['keywords']} == {entry['custom_emoji']['id']}

    def test_an_emoji_with_no_aliases_or_category_still_publishes(self, seeded):
        """Neither field is required of an admin."""
        db.session.add(Emoji(token=':plain:', url='https://test.piefed.local/p.png',
                             instance_id=1))
        db.session.commit()

        entry = next(e for e in self._dict()['custom_emojis']
                     if e['custom_emoji']['shortcode'] == 'plain')

        assert entry['keywords'] == []
        assert entry['custom_emoji']['category'] == ''

    def test_a_remote_emoji_is_not_published_as_ours(self, seeded):
        """Emojis also arrive from peers, with their posts."""
        peer = make_instance('emoji.example')
        db.session.commit()
        db.session.add(Emoji(token=':theirs:', url='https://emoji.example/e.png',
                             instance_id=peer.id))
        db.session.commit()

        shortcodes = {e['custom_emoji']['shortcode']
                      for e in self._dict()['custom_emojis']}

        assert 'theirs' not in shortcodes
