"""actor_json_to_model's `Group` branch, which turns a peer's actor document into a Community row.

The guards that run before the type dispatch are covered in tests/test_ap_actor_json_person.py.

Documents come from peer_actor_json, whose Group baseline holds only the keys the branch needs, plus `name` and
`inbox`; every optional key is opted into by name. Most tests create the peer's Instance with peer_instance first,
because find_instance_id would otherwise fetch the peer's nodeinfo over HTTP.
"""
from datetime import datetime

import pytest

from app import db
from app.activitypub import util as activitypub_util
from app.activitypub.util import actor_json_to_model
from app.models import Community, CommunityFlair, File, Instance, Language, User, utcnow
from app.utils import set_setting
from tests.factories import peer_actor_json, peer_instance

PEER = 'peer.example'


def _group(name='memes', **kwargs):
    return peer_actor_json('Group', name=name, server=PEER, **kwargs)


class TestGroupDispatch:
    """Which documents reach the Group branch, and what happens to the ones that match no branch."""

    def test_group_document_creates_a_community(self, app, db_session):
        peer_instance(PEER)
        community = actor_json_to_model(_group('memes'), '!memes', PEER)
        assert isinstance(community, Community)
        assert community.name == 'memes'
        assert community.title == 'Memes'
        assert community.ap_id == f'memes@{PEER}'
        assert community.ap_domain == PEER
        assert community.ap_profile_id == f'https://{PEER}/c/memes'
        assert community.ap_public_url == f'https://{PEER}/c/memes'
        assert community.ap_outbox_url == f'https://{PEER}/c/memes/outbox'
        assert community.public_key.startswith('-----BEGIN PUBLIC KEY-----')
        assert db.session.query(Community).count() == 1

    @pytest.mark.parametrize('actor_type', ['Person', 'Group'])
    @pytest.mark.parametrize('scheme', ['javascript', 'data', 'ftp'])
    def test_an_id_that_is_no_web_address_is_refused(self, app, db_session, actor_type, scheme):
        """Its host is the server's own, so only the scheme gives it away."""
        peer_instance(PEER)
        document = peer_actor_json(actor_type, server=PEER, fields={'id': f'{scheme}://{PEER}/%0aalert(1)'})
        assert actor_json_to_model(document, '!memes', PEER) is None
        assert db.session.query(Community).count() == 0

    def test_unrecognised_actor_type_is_not_built_as_a_community(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'type': 'Organization'})
        assert actor_json_to_model(document, '!memes', PEER) is None
        assert db.session.query(Community).count() == 0

    def test_a_person_document_is_not_handled_here(self, app, db_session):
        peer_instance(PEER)
        result = actor_json_to_model(peer_actor_json(name='alice', server=PEER), 'alice', PEER)
        assert isinstance(result, User)
        assert db.session.query(Community).count() == 0


class TestExistingCommunity:
    """A document whose id is already stored returns that row, before any other key is read.

    The second and third tests strip keys the insert needs. Without that, a broken lookup would pass: the
    insert would collide on ap_profile_id and the IntegrityError handler would return the same row.
    """

    def test_a_second_call_with_the_same_document_returns_the_same_row(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes')
        first = actor_json_to_model(document, '!memes', PEER)
        second = actor_json_to_model(document, '!memes', PEER)
        assert second.id == first.id
        assert db.session.query(Community).count() == 1

    def test_existing_community_is_returned_before_any_other_key_is_read(self, app, db_session):
        peer_instance(PEER)
        existing = actor_json_to_model(_group('memes'), '!memes', PEER)
        stripped = _group('memes', omit=('preferredUsername', 'name', 'outbox'))
        result = actor_json_to_model(stripped, '!memes', PEER)
        assert result.id == existing.id
        assert db.session.query(Community).count() == 1

    def test_lookup_of_an_existing_community_lowercases_the_id(self, app, db_session):
        """Only the path varies in case. The host guard lowercases hosts itself, so an upper-cased host would
        not exercise this lookup.
        """
        peer_instance(PEER)
        existing = actor_json_to_model(_group('memes'), '!memes', PEER)
        document = _group('memes', fields={'id': f'https://{PEER}/c/MEMES'},
                          omit=('outbox',))
        result = actor_json_to_model(document, '!memes', PEER)
        assert result.id == existing.id
        assert db.session.query(Community).count() == 1


class TestRequiredFieldsMissing:
    """A Group document without an actor name, outbox or usable public key is refused with None and leaves no
    Community row.

    `inbox` is optional; see TestInboxResolution.
    """

    @pytest.mark.parametrize('missing', ['preferredUsername', 'outbox'])
    def test_a_missing_constructor_key_is_refused(self, app, db_session, missing):
        peer_instance(PEER)
        document = _group('memes', omit=(missing,))
        assert actor_json_to_model(document, '!memes', PEER) is None
        assert db.session.query(Community).count() == 0

    def test_a_group_with_no_name_is_titled_after_its_actor_name(self, app, db_session):
        """Several implementations send no `name`. Refusing them would keep every post of the community out."""
        peer_instance(PEER)
        document = _group('memes', omit=('name',))

        community = actor_json_to_model(document, '!memes', PEER)

        assert community is not None
        assert community.title == 'memes'
        assert community.name == 'memes'

    def test_a_missing_public_key_is_refused(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', omit=('publicKey',))
        assert actor_json_to_model(document, '!memes', PEER) is None
        assert db.session.query(Community).count() == 0

    def test_a_public_key_without_a_pem_is_refused(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'publicKey': {'id': 'x'}})
        assert actor_json_to_model(document, '!memes', PEER) is None
        assert db.session.query(Community).count() == 0


class TestASideEffectingArgumentIsNotEvaluatedBeforeTheOnesThatCanFail:
    """`find_instance_id` commits an Instance row and spawns a profile fetch for a new peer, so it must run only
    once the Community has been built. The config read sits outside the `except KeyError`, so a missing
    setting is not logged as a malformed peer document.
    """

    def test_a_new_peer_gets_its_instance_row_on_the_happy_path(self, app, db_session):
        """The control: the row must still be created, only later."""
        assert db.session.query(Instance).filter_by(domain=PEER).count() == 0

        community = actor_json_to_model(_group('memes'), '!memes', PEER)

        assert community is not None
        instance = db.session.query(Instance).filter_by(domain=PEER).one()
        assert community.instance_id == instance.id

    def test_a_missing_config_key_leaves_no_instance_row_behind(self, app, db_session, monkeypatch):
        monkeypatch.delitem(app.config, 'DEFAULT_CONTENT_RETENTION')

        with pytest.raises(KeyError):
            actor_json_to_model(_group('memes'), '!memes', PEER)

        assert db.session.query(Instance).filter_by(domain=PEER).count() == 0
        assert db.session.query(Community).count() == 0

    def test_a_missing_config_key_is_not_reported_as_a_peer_problem(self, app, db_session, monkeypatch):
        """The KeyError reaches the operator instead of becoming a None that blames the peer. The key name is
        asserted because a missing peer key would also raise KeyError.
        """
        monkeypatch.delitem(app.config, 'DEFAULT_CONTENT_RETENTION')

        with pytest.raises(KeyError) as excinfo:
            actor_json_to_model(_group('memes'), '!memes', PEER)

        assert excinfo.value.args[0] == 'DEFAULT_CONTENT_RETENTION'

    def test_no_argument_after_the_side_effect_can_orphan_a_row(self, app, db_session):
        """Makes the last constructor argument raise, so moving `find_instance_id` back into the argument list
        fails here.

        The document raises, not a patched `utcnow`: `find_instance_id` calls `utcnow` itself, before its own
        commit, so that patch would hide the fault.
        """
        class RaisingOnLastKey(dict):
            """A peer document that raises when asked about `postUrlType`."""

            def __contains__(self, key):
                if key == 'postUrlType':
                    raise RuntimeError('the argument after the side effect')
                return super().__contains__(key)

        document = RaisingOnLastKey(_group('memes'))

        with pytest.raises(RuntimeError, match='the argument after the side effect'):
            actor_json_to_model(document, '!memes', PEER)

        assert db.session.query(Instance).filter_by(domain=PEER).count() == 0
        assert db.session.query(Community).count() == 0

    def test_a_malformed_peer_document_still_leaves_no_instance_row(self, app, db_session):
        assert actor_json_to_model(_group('memes', omit=('outbox',)), '!memes', PEER) is None

        assert db.session.query(Instance).filter_by(domain=PEER).count() == 0
        assert db.session.query(Community).count() == 0


class TestModeratorsUrl:
    """ap_moderators_url comes from a string `attributedTo`, else from `moderators`, else it is None."""

    def test_attributed_to_string_becomes_the_moderators_url(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'attributedTo': f'https://{PEER}/c/memes/moderators'})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.ap_moderators_url == f'https://{PEER}/c/memes/moderators'

    def test_moderators_is_used_when_attributed_to_is_absent(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'moderators': f'https://{PEER}/c/memes/mods'})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.ap_moderators_url == f'https://{PEER}/c/memes/mods'

    def test_non_string_attributed_to_falls_through_to_moderators(self, app, db_session):
        """Mastodon-style peers publish attributedTo as a list of actors."""
        peer_instance(PEER)
        document = _group('memes', fields={
            'attributedTo': [{'type': 'Person', 'id': f'https://{PEER}/u/mod'}],
            'moderators': f'https://{PEER}/c/memes/mods',
        })
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.ap_moderators_url == f'https://{PEER}/c/memes/mods'

    def test_attributed_to_wins_over_moderators_when_both_are_strings(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={
            'attributedTo': f'https://{PEER}/c/memes/moderators',
            'moderators': f'https://{PEER}/c/memes/mods',
        })
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.ap_moderators_url == f'https://{PEER}/c/memes/moderators'

    def test_a_moderators_object_is_read_by_its_id(self, app, db_session):
        """AS2 Core §4.1: a property may hold the embedded object, whose `id` the consumer takes."""
        peer_instance(PEER)
        document = _group('memes', fields={
            'moderators': {'type': 'OrderedCollection', 'id': f'https://{PEER}/c/memes/mods'}})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.ap_moderators_url == f'https://{PEER}/c/memes/mods'

    @pytest.mark.parametrize('moderators', [{'type': 'OrderedCollection'}, {'id': 42}, '', 7])
    def test_a_moderators_value_with_no_usable_id_leaves_no_moderators_url(self, app, db_session, moderators):
        peer_instance(PEER)
        community = actor_json_to_model(_group('memes', fields={'moderators': moderators}), '!memes', PEER)
        assert community.ap_moderators_url is None

    def test_neither_key_leaves_no_moderators_url(self, app, db_session):
        peer_instance(PEER)
        community = actor_json_to_model(_group('memes'), '!memes', PEER)
        assert community.ap_moderators_url is None


class TestNsfwAndNsflGuards:
    """A community marked `sensitive` or `nsfl` is refused unless this instance enables that content."""

    def test_sensitive_document_is_rejected_when_nsfw_is_off(self, app, db_session, site):
        peer_instance(PEER)
        assert site.enable_nsfw is not True
        document = _group('memes', fields={'sensitive': True})
        assert actor_json_to_model(document, '!memes', PEER) is None
        assert db.session.query(Community).count() == 0

    def test_sensitive_document_is_accepted_when_the_instance_enables_nsfw(self, app, db_session, site):
        peer_instance(PEER)
        site.enable_nsfw = True
        db.session.commit()
        document = _group('memes', fields={'sensitive': True})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community is not None
        assert community.nsfw is True

    def test_sensitive_false_is_not_blocked(self, app, db_session, site):
        peer_instance(PEER)
        document = _group('memes', fields={'sensitive': False})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community is not None
        assert community.nsfw is False

    def test_nsfl_document_is_rejected_when_nsfl_is_off(self, app, db_session, site):
        peer_instance(PEER)
        assert site.enable_nsfl is not True
        document = _group('memes', fields={'nsfl': True})
        assert actor_json_to_model(document, '!memes', PEER) is None
        assert db.session.query(Community).count() == 0

    def test_nsfl_document_is_accepted_when_the_instance_enables_nsfl(self, app, db_session, site):
        """Community has no nsfl column, so the only outcome to see is that a row exists."""
        peer_instance(PEER)
        site.enable_nsfl = True
        db.session.commit()
        document = _group('memes', fields={'nsfl': True})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community is not None
        assert db.session.query(Community).count() == 1

    def test_nsfl_false_is_not_blocked(self, app, db_session, site):
        peer_instance(PEER)
        document = _group('memes', fields={'nsfl': False})
        assert actor_json_to_model(document, '!memes', PEER) is not None


class TestScalarOptionalFields:
    """The scalar optional fields of the Community() call, each present and absent.

    `ap_id` and the inbox need more than one document each; see TestApIdFromAddress and TestInboxResolution.
    """

    def test_every_scalar_optional_present_is_copied(self, app, db_session, site):
        peer_instance(PEER)
        site.enable_nsfw = True
        db.session.commit()
        document = _group('memes', fields={
            'sensitive': True,
            'genAI': True,
            'postingRestrictedToMods': True,
            'newModsWanted': True,
            'privateMods': True,
            'questionAnswer': True,
            'defaultPostType': 'image',
            'published': '2024-01-02T03:04:05Z',
            'updated': '2024-03-04T05:06:07Z',
            'postingWarning': 'read the rules',
            'followers': f'https://{PEER}/c/memes/followers',
            'featured': f'https://{PEER}/c/memes/featured',
            'postUrlType': 'thumbnail',
        })
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.nsfw is True
        assert community.ai_generated is True
        assert community.restricted_to_mods is True
        assert community.new_mods_wanted is True
        assert community.private_mods is True
        assert community.question_answer is True
        assert community.default_post_type == 'image'
        assert community.created_at == datetime(2024, 1, 2, 3, 4, 5)
        assert community.last_active == datetime(2024, 3, 4, 5, 6, 7)
        assert community.posting_warning == 'read the rules'
        assert community.ap_followers_url == f'https://{PEER}/c/memes/followers'
        assert community.ap_featured_url == f'https://{PEER}/c/memes/featured'
        assert community.post_url_type == 'thumbnail'

    def test_every_scalar_optional_absent_takes_its_default(self, app, db_session):
        peer_instance(PEER)
        before = utcnow()
        community = actor_json_to_model(_group('memes'), '!memes', PEER)
        assert community.nsfw is False
        assert community.ai_generated is False
        assert community.restricted_to_mods is False
        assert community.new_mods_wanted is False
        assert community.private_mods is False
        assert community.question_answer is False
        assert community.default_post_type == 'link'
        # Bounded by now, because `is not None` would also accept a peer's timestamp.
        assert before <= community.created_at <= utcnow()
        assert before <= community.last_active <= utcnow()
        assert community.posting_warning is None
        assert community.ap_followers_url is None
        assert community.ap_featured_url == ''
        assert community.post_url_type is None


class TestWhitespaceInThePeersNames:
    """`preferredUsername` and `name` are free text a remote admin types, so padding is stripped from both."""

    def test_a_padded_preferred_username_is_stripped_into_the_name_column(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'preferredUsername': ' memes '})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.name == 'memes'
        assert db.session.query(Community).one().name == 'memes'

    def test_a_padded_name_is_stripped_into_the_title_column(self, app, db_session):
        """Padded with a tab and a newline, so stripping only spaces fails too."""
        peer_instance(PEER)
        document = _group('memes', fields={'name': '\t Memes and Such \n'})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.title == 'Memes and Such'
        assert db.session.query(Community).one().title == 'Memes and Such'


class TestApIdFromAddress:
    """Callers pass the address with or without Lemmy's '!' sigil. Both forms give the same lowercase ap_id."""

    def test_sigil_prefixed_address_loses_the_sigil(self, app, db_session):
        peer_instance(PEER)
        community = actor_json_to_model(_group('memes'), '!memes', PEER)
        assert community.ap_id == f'memes@{PEER}'

    def test_bare_address_keeps_all_of_its_characters(self, app, db_session):
        peer_instance(PEER)
        community = actor_json_to_model(_group('memes'), 'memes', PEER)
        assert community.ap_id == f'memes@{PEER}'

    def test_both_arms_lower_case_the_address_and_the_server(self, app, db_session):
        peer_instance(PEER)
        community = actor_json_to_model(_group('memes'), '!MEMES', PEER)
        assert community.ap_id == f'memes@{PEER}'
        assert community.ap_domain == PEER


class TestInboxResolution:
    """`endpoints.sharedInbox` wins, then the actor's own `inbox`, then an empty string."""

    def test_shared_inbox_wins_when_endpoints_present(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'endpoints': {'sharedInbox': f'https://{PEER}/inbox'}})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.ap_inbox_url == f'https://{PEER}/inbox'

    def test_inbox_used_when_endpoints_absent(self, app, db_session):
        peer_instance(PEER)
        community = actor_json_to_model(_group('memes'), '!memes', PEER)
        assert community.ap_inbox_url == f'https://{PEER}/c/memes/inbox'

    def test_neither_endpoints_nor_inbox_stores_an_empty_string(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', omit=('inbox',))
        community = actor_json_to_model(document, '!memes', PEER)
        assert community is not None
        assert community.ap_inbox_url == ''
        assert db.session.query(Community).count() == 1


class TestInstanceDerivedVisibility:
    """show_popular and show_all are taken from the peer's Instance row."""

    def test_defaults_come_from_an_ordinary_instance(self, app, db_session):
        peer_instance(PEER)
        community = actor_json_to_model(_group('memes'), '!memes', PEER)
        assert community.show_popular is True
        assert community.show_all is True

    def test_a_silenced_unpopular_instance_hides_its_communities(self, app, db_session):
        instance = peer_instance(PEER)
        instance.popular = False
        instance.silenced = True
        db.session.commit()
        community = actor_json_to_model(_group('memes'), '!memes', PEER)
        assert community.show_popular is False
        assert community.show_all is False


class TestLowQualityMemeCommunities:
    """With `meme_comms_low_quality` on, a community named after memes or shitposts is marked low quality."""

    def test_setting_on_marks_a_memes_community_low_quality(self, app, db_session):
        peer_instance(PEER)
        set_setting('meme_comms_low_quality', True)
        community = actor_json_to_model(_group('memes'), '!memes', PEER)
        assert community.low_quality is True

    def test_setting_on_marks_a_shitpost_community_low_quality(self, app, db_session):
        peer_instance(PEER)
        set_setting('meme_comms_low_quality', True)
        community = actor_json_to_model(_group('shitposting'), '!shitposting', PEER)
        assert community.low_quality is True

    def test_setting_on_leaves_an_ordinary_community_alone(self, app, db_session):
        peer_instance(PEER)
        set_setting('meme_comms_low_quality', True)
        community = actor_json_to_model(_group('gardening'), '!gardening', PEER)
        assert community.low_quality is False

    def test_setting_off_leaves_a_meme_community_alone(self, app, db_session):
        peer_instance(PEER)
        community = actor_json_to_model(_group('memes'), '!memes', PEER)
        assert community.low_quality is False


class TestDescription:
    """The description comes from `summary`, else `content`. HTML is allowlisted, bare text (PeerTube) is
    wrapped in a paragraph, and a markdown `source` replaces both.
    """

    def test_html_summary_is_allowlisted_not_wrapped(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'summary': '<p>hello <script>x</script></p>'})
        community = actor_json_to_model(document, '!memes', PEER)
        assert '<script>' not in community.description_html
        assert 'hello' in community.description_html
        assert community.description_html.startswith('<p>')

    def test_plain_text_summary_is_wrapped_in_a_paragraph(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'summary': 'just words'})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.description_html.strip().startswith('<p>')
        assert 'just words' in community.description_html

    def test_content_is_used_when_summary_is_absent(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'content': '<p>from content</p>'})
        community = actor_json_to_model(document, '!memes', PEER)
        assert 'from content' in community.description_html

    def test_summary_wins_over_content_when_both_are_present(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'summary': '<p>from summary</p>',
                                           'content': '<p>from content</p>'})
        community = actor_json_to_model(document, '!memes', PEER)
        assert 'from summary' in community.description_html
        assert 'from content' not in community.description_html

    def test_neither_key_leaves_the_description_unset(self, app, db_session):
        peer_instance(PEER)
        community = actor_json_to_model(_group('memes'), '!memes', PEER)
        assert not community.description_html
        assert not community.description

    def test_null_summary_leaves_the_description_unset(self, app, db_session):
        """Several peers send a null summary. Unlike the Person branch, which stores '', this branch leaves the
        column unset.
        """
        peer_instance(PEER)
        document = _group('memes', fields={'summary': None})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.description_html is None
        assert community.description is None

    def test_empty_summary_leaves_the_description_unset(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'summary': ''})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.description_html is None

    def test_markdown_source_overwrites_the_html_derived_description(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={
            'summary': '<p>from html</p>',
            'source': {'mediaType': 'text/markdown', 'content': '**from markdown**'},
        })
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.description == '**from markdown**'
        assert '<strong>from markdown</strong>' in community.description_html

    def test_source_with_another_media_type_leaves_the_description_from_the_html(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={
            'summary': '<p>from html</p>',
            'source': {'mediaType': 'text/html', 'content': '**from markdown**'},
        })
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.description.strip() == 'from html'

    def test_source_is_ignored_when_there_is_no_description_at_all(self, app, db_session):
        """The markdown override applies only when there is a summary or content. The Person branch reads
        `source` on its own.
        """
        peer_instance(PEER)
        document = _group('memes', fields={
            'source': {'mediaType': 'text/markdown', 'content': '**ignored**'},
        })
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.description is None
        assert community.description_html is None


class TestTheme:
    """A theme is stored only when it is one this instance ships (`received_theme`)."""

    def test_theme_is_copied(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'theme': 'high_contrast'})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.theme == 'high_contrast'

    def test_empty_theme_is_not_copied(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'theme': ''})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.theme == ''

    def test_falsy_non_string_theme_is_not_copied(self, app, db_session):
        """Without a check, a JSON `false` would reach the String column as the text 'false'."""
        peer_instance(PEER)
        document = _group('memes', fields={'theme': False})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.theme == ''

    def test_absent_theme_leaves_the_default(self, app, db_session):
        peer_instance(PEER)
        community = actor_json_to_model(_group('memes'), '!memes', PEER)
        assert community.theme == ''


class TestIcon:
    """The icon is read from a dict, a list (its last entry, conventionally the largest) or a bare url string."""

    def test_icon_as_a_dict(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'icon': {'url': f'https://{PEER}/a.png'}})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.icon_id is not None
        assert db.session.get(File, community.icon_id).source_url == f'https://{PEER}/a.png'

    def test_icon_as_a_list_takes_the_last_entry(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'icon': [
            {'url': f'https://{PEER}/small.png'},
            {'url': f'https://{PEER}/large.png'},
        ]})
        community = actor_json_to_model(document, '!memes', PEER)
        assert db.session.get(File, community.icon_id).source_url == f'https://{PEER}/large.png'

    def test_icon_as_a_bare_string(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'icon': f'https://{PEER}/a.png'})
        community = actor_json_to_model(document, '!memes', PEER)
        assert db.session.get(File, community.icon_id).source_url == f'https://{PEER}/a.png'

    def test_icon_of_an_unrecognised_shape_creates_no_file(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'icon': {'mediaType': 'image/png'}})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.icon_id is None
        assert db.session.query(File).count() == 0

    def test_null_icon_creates_no_file(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'icon': None})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.icon_id is None

    def test_absent_icon_creates_no_file(self, app, db_session):
        peer_instance(PEER)
        community = actor_json_to_model(_group('memes'), '!memes', PEER)
        assert community.icon_id is None
        assert db.session.query(File).count() == 0


class TestImage:
    """The banner is read from the same shapes as the icon, except that a list gives its first entry."""

    def test_image_as_a_dict(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'image': {'url': f'https://{PEER}/c.png'}})
        community = actor_json_to_model(document, '!memes', PEER)
        assert db.session.get(File, community.image_id).source_url == f'https://{PEER}/c.png'

    def test_image_as_a_list_takes_the_first_entry(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'image': [
            {'url': f'https://{PEER}/first.png'},
            {'url': f'https://{PEER}/second.png'},
        ]})
        community = actor_json_to_model(document, '!memes', PEER)
        assert db.session.get(File, community.image_id).source_url == f'https://{PEER}/first.png'

    def test_image_as_a_bare_string_is_taken(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'image': f'https://{PEER}/c.png'})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.image.source_url == f'https://{PEER}/c.png'

    def test_null_image_creates_no_file(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'image': None})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.image_id is None

    def test_absent_image_creates_no_file(self, app, db_session):
        peer_instance(PEER)
        community = actor_json_to_model(_group('memes'), '!memes', PEER)
        assert community.image_id is None


class TestRemoteImageResizing:
    """A remote community's icon and banner are always resized. Unlike the Person branch, this one does not
    consult `cache_remote_images_locally`.

    Celery is eager here, so the resize fetches the source url. http_mock fails the test if that fetch never
    happens; the 404 stops the task before it writes files.
    """

    def test_icon_is_sent_for_resizing(self, app, db_session, http_mock):
        peer_instance(PEER)
        http_mock.get(f'https://{PEER}/a.png').respond(404)
        document = _group('memes', fields={'icon': {'url': f'https://{PEER}/a.png'}})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.icon_id is not None

    def test_banner_is_sent_for_resizing(self, app, db_session, http_mock):
        peer_instance(PEER)
        http_mock.get(f'https://{PEER}/c.png').respond(404)
        document = _group('memes', fields={'image': {'url': f'https://{PEER}/c.png'}})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.image_id is not None


class TestLanguages:
    """`language` is a list of objects, each found or created and linked to the community."""

    def test_languages_are_created_and_linked(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'language': [
            {'identifier': 'en', 'name': 'English'},
            {'identifier': 'de', 'name': 'German'},
        ]})
        community = actor_json_to_model(document, '!memes', PEER)
        assert sorted(lang.code for lang in community.languages) == ['de', 'en']
        assert db.session.query(Language).filter_by(code='de').one().name == 'German'

    def test_an_existing_language_is_reused_not_duplicated(self, app, db_session):
        peer_instance(PEER)
        db.session.add(Language(code='en', name='English'))
        db.session.commit()
        document = _group('memes', fields={'language': [{'identifier': 'en', 'name': 'Englisch'}]})
        community = actor_json_to_model(document, '!memes', PEER)
        assert [lang.code for lang in community.languages] == ['en']
        assert db.session.query(Language).filter_by(code='en').count() == 1
        assert db.session.query(Language).filter_by(code='en').one().name == 'English'

    def test_language_that_is_not_a_list_is_ignored(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'language': {'identifier': 'en', 'name': 'English'}})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.languages.count() == 0

    def test_absent_language_leaves_no_languages(self, app, db_session):
        peer_instance(PEER)
        community = actor_json_to_model(_group('memes'), '!memes', PEER)
        assert community.languages.count() == 0


class TestNewStylePostFlair:
    """`tag` entries of type CommunityPostTag become community flair. find_flair_or_create itself is covered in
    tests/test_ap_find_flair_or_create.py.
    """

    def test_community_post_tag_becomes_community_flair(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'tag': [{
            'type': 'CommunityPostTag',
            'id': f'https://{PEER}/c/memes/tag/1',
            'preferredUsername': 'Discussion',
            'textColor': '#ffffff',
            'backgroundColor': '#000000',
            'blurImages': True,
        }]})
        community = actor_json_to_model(document, '!memes', PEER)
        assert [f.flair for f in community.flair] == ['Discussion']
        stored = db.session.query(CommunityFlair).one()
        assert stored.community_id == community.id
        assert stored.ap_id == f'https://{PEER}/c/memes/tag/1'
        assert stored.text_color == '#ffffff'
        assert stored.background_color == '#000000'
        assert stored.blur_images is True

    def test_non_community_post_tag_entries_are_skipped(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'tag': [
            {'type': 'Hashtag', 'name': '#memes', 'href': f'https://{PEER}/tag/memes'},
            {'type': 'lemmy:CommunityTag', 'id': f'https://{PEER}/c/memes/tag/9',
             'display_name': 'Legacy'},
            {'type': 'CommunityPostTag', 'id': f'https://{PEER}/c/memes/tag/1',
             'preferredUsername': 'Discussion'},
        ]})
        community = actor_json_to_model(document, '!memes', PEER)
        assert [f.flair for f in community.flair] == ['Discussion']
        assert db.session.query(CommunityFlair).count() == 1

    def test_a_tag_find_flair_or_create_rejects_is_not_appended(self, app, db_session):
        """find_flair_or_create returns None for a tag with no usable name."""
        peer_instance(PEER)
        document = _group('memes', fields={'tag': [{
            'type': 'CommunityPostTag',
            'id': f'https://{PEER}/c/memes/tag/1',
            'preferredUsername': '',
        }]})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.flair == []
        assert db.session.query(CommunityFlair).count() == 0

    def test_tag_that_is_not_a_list_is_ignored(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'tag': {'type': 'CommunityPostTag',
                                                   'preferredUsername': 'Discussion'}})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.flair == []
        assert db.session.query(CommunityFlair).count() == 0

    def test_absent_tag_leaves_no_flair(self, app, db_session):
        peer_instance(PEER)
        community = actor_json_to_model(_group('memes'), '!memes', PEER)
        assert community.flair == []

    def test_a_tag_entry_without_a_type_is_skipped_and_the_rest_ingest(self, app, db_session, caplog):
        """The Community is already committed when flair is read, so raising here would leave a community
        without flair and an error at the caller. The entry is skipped and logged instead.

        The bad entry is in the middle, so abandoning the list at that point would fail too.
        """
        peer_instance(PEER)
        document = _group('memes', fields={'tag': [
            {'type': 'CommunityPostTag', 'id': f'https://{PEER}/c/memes/tag/1',
             'preferredUsername': 'Discussion'},
            {'id': f'https://{PEER}/c/memes/tag/2', 'preferredUsername': 'Nameless'},
            {'type': 'CommunityPostTag', 'id': f'https://{PEER}/c/memes/tag/3',
             'preferredUsername': 'Meta'},
        ]})
        with caplog.at_level('WARNING'):
            community = actor_json_to_model(document, '!memes', PEER)
        assert community is not None
        assert db.session.query(Community).count() == 1
        assert sorted(f.flair for f in community.flair) == ['Discussion', 'Meta']
        assert db.session.query(CommunityFlair).count() == 2

        skips = [r for r in caplog.records if 'actor_json_to_model' in r.getMessage()]
        assert len(skips) == 1
        assert skips[0].levelname == 'WARNING'
        assert "'tag' entry" in skips[0].getMessage()
        assert f'https://{PEER}/c/memes' in skips[0].getMessage()
        assert "not an object carrying a 'type'" in skips[0].getMessage()

    def test_a_tag_entry_that_is_not_an_object_is_skipped_and_the_rest_ingest(self, app, db_session, caplog):
        """The bad entries make the isinstance check load-bearing: `"type" not in flair` is a substring test on
        a string, so the string used here contains 'type', and it raises TypeError on an integer.

        The warning fires once per entry, so an operator can tell how much was lost.
        """
        peer_instance(PEER)
        document = _group('memes', fields={'tag': [
            {'type': 'CommunityPostTag', 'id': f'https://{PEER}/c/memes/tag/1',
             'preferredUsername': 'Discussion'},
            '{"type": "CommunityPostTag"}',
            5,
            {'type': 'CommunityPostTag', 'id': f'https://{PEER}/c/memes/tag/3',
             'preferredUsername': 'Meta'},
        ]})
        with caplog.at_level('WARNING'):
            community = actor_json_to_model(document, '!memes', PEER)
        assert community is not None
        assert db.session.query(Community).count() == 1
        assert sorted(f.flair for f in community.flair) == ['Discussion', 'Meta']
        assert db.session.query(CommunityFlair).count() == 2

        skips = [r for r in caplog.records if 'actor_json_to_model' in r.getMessage()]
        assert len(skips) == 2
        assert all(r.levelname == 'WARNING' for r in skips)
        assert all("'tag' entry" in r.getMessage() for r in skips)
        assert all(f'https://{PEER}/c/memes' in r.getMessage() for r in skips)
        assert all("not an object carrying a 'type'" in r.getMessage() for r in skips)


class TestLegacyPostFlair:
    """`lemmy:tagsForPosts` is read only when there is no `tag` list. Each entry is copied key by key, so
    find_flair_or_create applies its own default to a key the peer left out.
    """

    def test_a_tag_with_every_optional_key_copies_all_of_them(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'lemmy:tagsForPosts': [{
            'display_name': 'Discussion',
            'text_color': '#ffffff',
            'background_color': '#000000',
            'blur_images': True,
            'id': f'https://{PEER}/c/memes/tag/1',
        }]})
        community = actor_json_to_model(document, '!memes', PEER)
        assert [f.flair for f in community.flair] == ['Discussion']
        stored = db.session.query(CommunityFlair).one()
        assert stored.community_id == community.id
        assert stored.text_color == '#ffffff'
        assert stored.background_color == '#000000'
        assert stored.blur_images is True
        assert stored.ap_id == f'https://{PEER}/c/memes/tag/1'

    def test_a_tag_with_only_a_display_name_takes_every_default(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'lemmy:tagsForPosts': [{'display_name': 'Discussion'}]})
        community = actor_json_to_model(document, '!memes', PEER)
        stored = db.session.query(CommunityFlair).one()
        assert stored.flair == 'Discussion'
        assert stored.text_color == ''
        assert stored.background_color == ''
        assert stored.blur_images is False
        assert stored.ap_id is None
        assert [f.id for f in community.flair] == [stored.id]

    def test_several_tags_all_become_flair(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'lemmy:tagsForPosts': [
            {'display_name': 'Discussion'},
            {'display_name': 'Meta'},
        ]})
        community = actor_json_to_model(document, '!memes', PEER)
        assert sorted(f.flair for f in community.flair) == ['Discussion', 'Meta']
        assert db.session.query(CommunityFlair).count() == 2

    def test_a_tag_with_an_empty_display_name_is_not_appended(self, app, db_session):
        """find_flair_or_create returns None for an empty name."""
        peer_instance(PEER)
        document = _group('memes', fields={'lemmy:tagsForPosts': [{'display_name': ''}]})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.flair == []
        assert db.session.query(CommunityFlair).count() == 0

    def test_tags_for_posts_that_is_not_a_list_is_ignored(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={'lemmy:tagsForPosts': {'display_name': 'Discussion'}})
        community = actor_json_to_model(document, '!memes', PEER)
        assert community.flair == []
        assert db.session.query(CommunityFlair).count() == 0

    def test_new_style_tag_wins_when_both_spellings_are_present(self, app, db_session):
        peer_instance(PEER)
        document = _group('memes', fields={
            'tag': [{'type': 'CommunityPostTag', 'id': f'https://{PEER}/c/memes/tag/1',
                     'preferredUsername': 'New'}],
            'lemmy:tagsForPosts': [{'display_name': 'Legacy'}],
        })
        community = actor_json_to_model(document, '!memes', PEER)
        assert [f.flair for f in community.flair] == ['New']
        assert db.session.query(CommunityFlair).count() == 1

    def test_a_tag_without_a_display_name_is_skipped_and_the_rest_ingest(self, app, db_session, caplog):
        """The Community is already committed when flair is read, so a bad entry is skipped and logged, not
        raised. It is in the middle, so abandoning the list at that point would fail too.

        The warning must name the entry, the document and the reason: a peer's data is not dropped silently.
        """
        peer_instance(PEER)
        document = _group('memes', fields={'lemmy:tagsForPosts': [
            {'display_name': 'Discussion'},
            {'id': 'https://x/1'},
            {'display_name': 'Meta'},
        ]})
        with caplog.at_level('WARNING'):
            community = actor_json_to_model(document, '!memes', PEER)
        assert community is not None
        assert db.session.query(Community).count() == 1
        assert sorted(f.flair for f in community.flair) == ['Discussion', 'Meta']
        assert db.session.query(CommunityFlair).count() == 2

        skips = [r for r in caplog.records if 'actor_json_to_model' in r.getMessage()]
        assert len(skips) == 1
        assert skips[0].levelname == 'WARNING'
        assert "'lemmy:tagsForPosts' entry" in skips[0].getMessage()
        assert "'https://x/1'" in skips[0].getMessage()
        assert f'https://{PEER}/c/memes' in skips[0].getMessage()
        assert "not an object carrying a 'display_name'" in skips[0].getMessage()

    def test_a_tag_that_is_not_an_object_is_skipped_and_the_rest_ingest(self, app, db_session, caplog):
        """As in TestNewStylePostFlair: the string contains 'display_name', so only the isinstance check refuses
        it, and membership on an integer raises TypeError. The warning fires once per entry.
        """
        peer_instance(PEER)
        document = _group('memes', fields={'lemmy:tagsForPosts': [
            {'display_name': 'Discussion'},
            '{"display_name": "Doubled"}',
            5,
            {'display_name': 'Meta'},
        ]})
        with caplog.at_level('WARNING'):
            community = actor_json_to_model(document, '!memes', PEER)
        assert community is not None
        assert db.session.query(Community).count() == 1
        assert sorted(f.flair for f in community.flair) == ['Discussion', 'Meta']
        assert db.session.query(CommunityFlair).count() == 2

        skips = [r for r in caplog.records if 'actor_json_to_model' in r.getMessage()]
        assert len(skips) == 2
        assert all(r.levelname == 'WARNING' for r in skips)
        assert all("'lemmy:tagsForPosts' entry" in r.getMessage() for r in skips)
        assert all(f'https://{PEER}/c/memes' in r.getMessage() for r in skips)
        assert all("not an object carrying a 'display_name'" in r.getMessage() for r in skips)
        assert '\'{"display_name": "Doubled"}\'' in skips[0].getMessage()
        assert ' 5 of ' in skips[1].getMessage()


class TestConcurrentInsert:
    """A second writer commits the same ap_profile_id after this call's lookup and before its insert, and the
    stored row is returned.

    `find_instance_id` runs in that window, so the test wraps it to commit the rival row first. The collision
    is then a real Postgres unique violation. The rival's title is not in the peer's document, which shows
    whose row came back.
    """

    def test_a_rival_commit_during_the_call_returns_the_row_that_won(
            self, app, db_session, monkeypatch):
        instance = peer_instance(PEER)
        document = _group('memes')
        real_find_instance_id = activitypub_util.find_instance_id

        def commit_the_rival_row_first(server, **kwargs):
            instance_id = real_find_instance_id(server, **kwargs)
            rival = Community(name='memes', title='the row that won',
                              instance_id=instance.id, ap_domain=PEER,
                              ap_profile_id=document['id'].lower(),
                              ap_public_url=document['id'])
            db.session.add(rival)
            db.session.commit()
            return instance_id

        monkeypatch.setattr(activitypub_util, 'find_instance_id',
                            commit_the_rival_row_first)
        result = actor_json_to_model(document, '!memes', PEER)

        assert result is not None
        assert result.title == 'the row that won'
        assert result.ap_profile_id == document['id'].lower()
        assert db.session.query(Community).count() == 1
