"""Entries of a peer's arrays, and its `object`, that are not JSON objects.

Readers ask `'type' in entry and entry['type'] == ...`. Over a string that is a substring test, so a url such as
https://peer.test/u/prototype passes it and the subscript raises TypeError; over a number the test itself raises.
`_as_dict` coerces such a value to `{}`, and one junk entry must not lose the post, the poll or the backfill around it.
Where a bare string is real data, such as a moderator named by url, it is read.

Every function is called directly.
"""
import contextlib

import pytest

from app import db
from app.models import CommunityMember, Post, PollChoice, utcnow
from app.ap_values import _as_dict
from app.shared.new_content import new_post
from tests.factories import (make_community, make_instance, make_poll, make_post,
                             make_post_reply, make_site, make_user,
                             seed_community_owner)

PEER = 'peer.test'


class _RedisLockOnlyDouble:
    """`app.redis_client` stand-in for the functions that open with `redis_client.lock(...)`. The shared `redis_double`
    cannot serve that: fakeredis without lupa has no Lua scripting, which redis-py's `Lock.release()` needs.
    """

    def lock(self, *args, **kwargs):
        return contextlib.nullcontext()

    def set(self, *args, **kwargs):   # mark_site_active: new content stamps the site's ETag clock
        return True

    def get(self, *args, **kwargs):
        return None


@pytest.fixture
def redis_lock_only_double(monkeypatch):
    monkeypatch.setattr('app.redis_client', _RedisLockOnlyDouble())

# Actor urls that contain the key being looked for, so `'type' in element` is True and the subscript is reached.
URLS_CONTAINING_TYPE = [
    'https://peer.test/u/prototype',
    'https://peer.test/u/typewriter',
    'https://peer.test/users/stereotype',
    'https://peer.test/type/1',
    'https://peer.test/@type',
]

# The same without 'type': nothing raises, and nothing is read either.
URLS_WITHOUT_TYPE = [
    'https://peer.test/u/alice',
    'https://peer.test/c/books',
]

# Values for which `'anything' in value` raises, so they test a reader whatever keys it reads. A string only reaches the
# subscript when the key happens to be a substring of it.
NOT_ITERABLE = [42, 0, None, True, 3.5]

# Iterable but not a mapping: `'k' in value` answers False, so these prove only that the loop survives them.
ITERABLE_NOT_MAPPING = [['nested'], (), 'https://peer.test/u/alice']

NOT_OBJECTS = URLS_CONTAINING_TYPE + URLS_WITHOUT_TYPE + NOT_ITERABLE + [
    ['nested'], ()]

# Urls containing the keys the attachment loops read, so a string element reaches each of those subscripts too.
URLS_CONTAINING_ATTACHMENT_KEYS = [
    'https://peer.test/href/1',
    'https://peer.test/url/1',
    'https://peer.test/name/1',
    'https://peer.test/type/1',
]

BAD_ATTACHMENTS = URLS_CONTAINING_ATTACHMENT_KEYS + NOT_ITERABLE + [['nested'], ()]

# The vote loops read 'name', 'replies' and 'totalItems'.
BAD_VOTES = ['https://peer.test/name/1', 'https://peer.test/replies/1'] + \
    NOT_ITERABLE + [['nested'], ()]


class TestTheCoercion:
    def test_a_dict_is_itself(self):
        value = {'type': 'Mention', 'href': 'https://peer.test/u/alice'}
        assert _as_dict(value) is value

    @pytest.mark.parametrize('value', NOT_OBJECTS)
    def test_anything_else_is_an_empty_dict(self, value):
        assert _as_dict(value) == {}

    @pytest.mark.parametrize('value', NOT_OBJECTS)
    def test_the_result_answers_every_read_the_callers_make(self, value):
        """Why `{}` and not None: each caller goes straight on to `'k' in x`, `x['k']` or `x.get('k')`."""
        coerced = _as_dict(value)
        assert ('type' in coerced) is False
        assert coerced.get('type') is None

    def test_an_empty_dict_is_not_replaced(self):
        """The coercion tests the type, not the truth, so a legitimately empty object is kept."""
        value = {}
        assert _as_dict(value) is value


class TestFindCommunitysObject:
    @pytest.mark.parametrize('obj', NOT_OBJECTS)
    def test_an_object_that_is_not_one_answers_none(self, app, db_session, obj):
        from app.activitypub.util import find_community
        seed_community_owner()
        make_community('somewhere')

        assert find_community({'type': 'Create', 'object': obj}) is None

    def test_a_string_object_does_not_stop_the_outer_addressing_from_matching(
            self, app, db_session):
        """An `Add` carries a string object in ordinary federation, and the outer activity's own addressing must still
        match.
        """
        from app.activitypub.util import find_community
        seed_community_owner()
        community = make_community('addressed')

        result = find_community({'type': 'Add',
                                 'object': 'https://peer.test/u/alice',
                                 'audience': community.ap_profile_id})

        assert result == community

    def test_a_dict_object_still_supplies_in_reply_to(self, app, db_session):
        """The control: a dict `object` is still where `inReplyTo` is read from."""
        from app.activitypub.util import find_community
        seed_community_owner()
        community = make_community('parenthome')
        author = make_user(make_instance(PEER), 'author')
        parent = make_post(community, author, ap_id=f'https://{PEER}/objects/1')
        db.session.commit()

        result = find_community({'type': 'Create',
                                 'object': {'inReplyTo': parent.ap_id}})

        assert result == community

    def test_an_activity_with_no_object_still_reads_its_own_in_reply_to(
            self, app, db_session):
        """With no `object` at all, the outer activity itself is read."""
        from app.activitypub.util import find_community
        seed_community_owner()
        community = make_community('parenthome')
        author = make_user(make_instance(PEER), 'author')
        parent = make_post(community, author, ap_id=f'https://{PEER}/objects/1')
        db.session.commit()

        assert find_community({'inReplyTo': parent.ap_id}) == community

    @pytest.mark.parametrize('element', NOT_OBJECTS)
    def test_a_video_attributed_to_something_that_is_not_an_object(
            self, app, db_session, element):
        """Strings are read as urls; everything else goes on to the `type` check."""
        from app.activitypub.util import find_community
        seed_community_owner()
        make_community('videohome')

        result = find_community({'type': 'Video', 'attributedTo': [element]})

        assert result is None

    def test_a_video_attributed_to_a_group_object_still_matches(self, app,
                                                               db_session):
        """The control: `attributedTo` is still read."""
        from app.activitypub.util import find_community
        seed_community_owner()
        community = make_community('videohome')

        result = find_community({'type': 'Video', 'attributedTo': [
            {'type': 'Group', 'id': community.ap_profile_id}]})

        assert result == community

    def test_a_group_object_whose_id_is_not_a_string(self, app, db_session):
        from app.activitypub.util import find_community
        seed_community_owner()
        make_community('videohome')

        result = find_community({'type': 'Video', 'attributedTo': [
            {'type': 'Group', 'id': 42}]})

        assert result is None


@pytest.fixture
def ingest(app, db_session, redis_lock_only_double):
    """A remote community on PEER with one post and one reply, for the functions that take a loaded row and the peer's
    dict.
    """
    from types import SimpleNamespace
    make_site()
    instance = make_instance(PEER, software='lemmy')
    make_user(instance, 'community_owner')
    community = make_community(host=PEER)
    community.ap_fetched_at = utcnow()
    author = make_user(instance, 'author')
    post = make_post(community, author, ap_id=f'https://{PEER}/objects/1')
    reply = make_post_reply(post, author, body='a reply')
    # `make_post_reply` takes no ap_id, and the row should look remote.
    reply.ap_id = f'https://{PEER}/comments/1'
    db.session.commit()
    return SimpleNamespace(community=community, author=author, post=post,
                           reply=reply, instance=instance)


class TestTheTagArray:
    @pytest.mark.parametrize('element', URLS_CONTAINING_TYPE)
    def test_updating_a_post_with_a_string_tag(self, ingest, element):
        """`tag` is read three times here: for hashtags, community tags and mentions."""
        from app.activitypub.util import update_post_from_activity

        update_post_from_activity(ingest.post, {'object': {
            'id': ingest.post.ap_id, 'name': 'a new title',
            'tag': [element, element]}})

        assert ingest.post.title == 'a new title'

    @pytest.mark.parametrize('element', URLS_CONTAINING_TYPE)
    def test_updating_a_reply_with_a_string_tag(self, ingest, element):
        """The loop runs only for more than one tag, so two are sent."""
        from app.activitypub.util import update_post_reply_from_activity

        update_post_reply_from_activity(ingest.reply, {'object': {
            'id': ingest.reply.ap_id, 'content': '<p>edited</p>',
            'tag': [element, element]}})

        assert 'edited' in ingest.reply.body_html

    def test_a_real_mention_is_still_read_past_a_string_tag(self, ingest):
        """A peer must not be able to suppress the tags behind one junk entry."""
        from app.activitypub.util import update_post_from_activity
        local = make_user(db.session.get(type(ingest.instance), 1), 'localreader',
                          local=True)
        local.ap_profile_id = f'https://test.piefed.local/u/{local.user_name}'
        db.session.commit()

        update_post_from_activity(ingest.post, {'object': {
            'id': ingest.post.ap_id, 'name': 'a new title',
            'tag': ['https://peer.test/u/prototype',
                    {'type': 'Hashtag', 'name': '#solarstorm'}]}})

        assert [tag.name for tag in ingest.post.tags] == ['solarstorm']


# A typed object to put first, so that the pre-check passes and the loop is entered.
A_TYPED_ELEMENT = {'type': 'Note'}


class TestTheAttachmentArray:
    @pytest.mark.parametrize('element', BAD_ATTACHMENTS)
    def test_the_pre_check_survives_an_element_zero_that_is_not_an_object(
            self, ingest, element):
        """The pre-check looks for `type` in the elements, so a non-object must survive that first."""
        from app.activitypub.util import update_post_from_activity

        update_post_from_activity(ingest.post, {'object': {
            'id': ingest.post.ap_id, 'name': 'a new title',
            'attachment': [element]}})

        assert ingest.post.title == 'a new title'

    @pytest.mark.parametrize('element', BAD_ATTACHMENTS)
    def test_a_later_element_that_is_not_an_object(self, ingest, element):
        """The loop body, reached by putting a typed object in front."""
        from app.activitypub.util import update_post_from_activity

        update_post_from_activity(ingest.post, {'object': {
            'id': ingest.post.ap_id, 'name': 'a new title',
            'attachment': [A_TYPED_ELEMENT, element]}})

        assert ingest.post.title == 'a new title'

    def test_a_dict_attachment_with_no_type_is_skipped_not_a_crash(self, ingest):
        from app.activitypub.util import update_post_from_activity

        update_post_from_activity(ingest.post, {'object': {
            'id': ingest.post.ap_id, 'name': 'a new title',
            'attachment': [{'href': 'https://peer.test/pic.png'}]}})

        assert ingest.post.title == 'a new title'

    def test_a_real_link_attachment_still_sets_the_url(self, ingest, http_mock):
        """The control. A changed url is HEADed for its content type, hence `http_mock`."""
        from app.activitypub.util import update_post_from_activity
        http_mock.head('https://example.test/an-article').respond(
            200, headers={'Content-Type': 'text/html'})

        update_post_from_activity(ingest.post, {'object': {
            'id': ingest.post.ap_id, 'name': 'a new title',
            'attachment': [{'type': 'Link',
                            'href': 'https://example.test/an-article'}]}})

        assert ingest.post.url == 'https://example.test/an-article'

    def test_a_junk_first_element_no_longer_hides_the_attachments_behind_it(
            self, ingest, http_mock):
        """The pre-check scans every element, or a peer could suppress a post's url with one junk entry in front."""
        from app.activitypub.util import update_post_from_activity
        http_mock.head('https://example.test/an-article').respond(
            200, headers={'Content-Type': 'text/html'})

        update_post_from_activity(ingest.post, {'object': {
            'id': ingest.post.ap_id, 'name': 'a new title',
            'attachment': ['https://peer.test/type/1',
                           {'type': 'Link',
                            'href': 'https://example.test/an-article'}]}})

        assert ingest.post.title == 'a new title'
        assert ingest.post.url == 'https://example.test/an-article'

    def test_an_image_behind_a_junk_first_element_does_not_crash_the_alt_text_read(
            self, ingest, http_mock):
        """The image arm also reads element 0 for its alt text, and element 0 can be anything."""
        from app.activitypub.util import update_post_from_activity
        http_mock.head('https://example.test/pic.png').respond(
            200, headers={'Content-Type': 'image/png'})

        update_post_from_activity(ingest.post, {'object': {
            'id': ingest.post.ap_id, 'name': 'a new title',
            'attachment': [42, {'type': 'Image', 'url': 'https://example.test/pic.png'}]}})

        assert ingest.post.url == 'https://example.test/pic.png'

    def test_a_single_dict_attachment_with_no_url(self, ingest):
        """Mastodon and a.gup.pe send a single dict here."""
        from app.activitypub.util import update_post_from_activity

        update_post_from_activity(ingest.post, {'object': {
            'id': ingest.post.ap_id, 'name': 'a new title',
            'attachment': {'type': 'Document'}}})

        assert ingest.post.title == 'a new title'

    @pytest.mark.parametrize('element', BAD_ATTACHMENTS)
    def test_a_replys_attachment_that_is_not_an_object(self, ingest, element):
        """The reply's loop has no pre-check in front of it."""
        from app.activitypub.util import update_post_reply_from_activity

        update_post_reply_from_activity(ingest.reply, {'object': {
            'id': ingest.reply.ap_id, 'content': '<p>edited</p>',
            'attachment': [element]}})

        assert 'edited' in ingest.reply.body_html

    @pytest.mark.parametrize('element', BAD_ATTACHMENTS)
    def test_a_replys_attachment_reached_through_the_image_loop(self, ingest,
                                                              element):
        """The last attachment loop, for image posts, runs only when nothing before it produced a url, so the typed
        element in front must match none of the earlier arms.
        """
        from app.activitypub.util import update_post_from_activity

        update_post_from_activity(ingest.post, {'object': {
            'id': ingest.post.ap_id, 'name': 'a new title',
            'attachment': [A_TYPED_ELEMENT, element]}})

        assert ingest.post.title == 'a new title'
        assert ingest.post.url is None


class TestPollVotes:
    """Choices and totals in an Update of a poll. The vote loops run only for `type: 'Question'` and only edit a poll
    that exists, so each test sends the one and creates the other; without them it would prove nothing.
    """

    def _question(self, post, **fields):
        object_fields = {'id': post.ap_id, 'type': 'Question',
                         'name': 'a new title',
                         'endTime': '2050-01-01T00:00:00Z'}
        object_fields.update(fields)
        return {'object': object_fields}

    @pytest.mark.parametrize('element', BAD_VOTES)
    def test_a_vote_entry_that_is_not_an_object(self, ingest, element):
        """One junk choice must not lose the whole edit."""
        from app.activitypub.util import update_post_from_activity
        make_poll(ingest.post)

        update_post_from_activity(ingest.post,
                                  self._question(ingest.post, oneOf=[element]))

        assert ingest.post.title == 'a new title'
        assert PollChoice.query.filter_by(post_id=ingest.post.id).count() == 0

    @pytest.mark.parametrize('replies', NOT_ITERABLE)
    def test_a_vote_whose_replies_is_not_an_object(self, ingest, replies):
        """The values are ones for which `'totalItems' in replies` raises. A string answers False and would prove
        nothing.
        """
        from app.activitypub.util import update_post_from_activity
        make_poll(ingest.post)

        update_post_from_activity(ingest.post, self._question(
            ingest.post, oneOf=[{'name': 'yes', 'replies': replies}]))

        assert ingest.post.title == 'a new title'
        # A vote with no usable `replies` counts as zero votes, so this is an edit of the choices and not a totals
        # update.
        assert [c.choice_text for c in PollChoice.query.filter_by(
            post_id=ingest.post.id).all()] == ['yes']

    @pytest.mark.parametrize('replies', NOT_ITERABLE)
    def test_a_totals_update_whose_replies_is_not_an_object(self, ingest,
                                                           replies):
        """The totals loop reads `replies` again. It runs only when some entry reports a non-zero count, so a real one
        is sent too.
        """
        from app.activitypub.util import update_post_from_activity
        from tests.factories import make_poll_choice
        make_poll(ingest.post)
        make_poll_choice(ingest.post, 'yes', sort_order=1)
        make_poll_choice(ingest.post, 'no', sort_order=2)

        update_post_from_activity(ingest.post, self._question(
            ingest.post, oneOf=[{'name': 'yes', 'replies': {'totalItems': 4}},
                                {'name': 'no', 'replies': replies}]))

        counts = {c.choice_text: c.num_votes
                  for c in PollChoice.query.filter_by(post_id=ingest.post.id)}
        assert counts == {'yes': 4, 'no': 0}

    @pytest.mark.parametrize('element', BAD_VOTES)
    def test_a_totals_update_past_an_entry_that_is_not_an_object(self, ingest,
                                                                element):
        """The totals loop also coerces the entry itself."""
        from app.activitypub.util import update_post_from_activity
        from tests.factories import make_poll_choice
        make_poll(ingest.post)
        make_poll_choice(ingest.post, 'yes', sort_order=1)

        update_post_from_activity(ingest.post, self._question(
            ingest.post, oneOf=[{'name': 'yes', 'replies': {'totalItems': 4}},
                                element]))

        counts = {c.choice_text: c.num_votes
                  for c in PollChoice.query.filter_by(post_id=ingest.post.id)}
        assert counts == {'yes': 4}

    def test_a_real_poll_is_still_built_past_a_junk_entry(self, ingest):
        """The control: the choices behind the junk entry survive."""
        from app.activitypub.util import update_post_from_activity
        make_poll(ingest.post)

        update_post_from_activity(ingest.post, self._question(
            ingest.post,
            oneOf=['https://peer.test/type/1', {'name': 'yes'}, {'name': 'no'}]))

        choices = PollChoice.query.filter_by(post_id=ingest.post.id).order_by(
            PollChoice.sort_order).all()
        assert [choice.choice_text for choice in choices] == ['yes', 'no']

    def test_a_totals_update_past_a_junk_entry(self, ingest):
        from app.activitypub.util import update_post_from_activity
        from tests.factories import make_poll_choice
        make_poll(ingest.post)
        make_poll_choice(ingest.post, 'yes', sort_order=1)
        make_poll_choice(ingest.post, 'no', sort_order=2)

        update_post_from_activity(ingest.post, self._question(
            ingest.post, oneOf=[
                'https://peer.test/type/1',
                {'name': 'yes', 'replies': {'totalItems': 7}},
                {'name': 'no', 'replies': {'totalItems': 2}}]))

        counts = {c.choice_text: c.num_votes
                  for c in PollChoice.query.filter_by(post_id=ingest.post.id)}
        assert counts == {'yes': 7, 'no': 2}


class TestPostNew:
    def _activity(self, community, author, **object_fields):
        fields = {'id': f'https://{PEER}/objects/99', 'type': 'Page',
                  'attributedTo': author.ap_profile_id,
                  'audience': community.ap_profile_id,
                  'name': 'an ingested post'}
        fields.update(object_fields)
        return {'id': f'https://{PEER}/activities/99', 'type': 'Create',
                'actor': author.ap_profile_id, 'object': fields}

    @pytest.mark.parametrize('element', URLS_CONTAINING_TYPE)
    def test_a_string_tag_does_not_stop_the_post_being_created(self, ingest,
                                                              element):
        """The Post is already in the session when this loop runs, so an error would take a half-written row with it."""
        post = new_post(ingest.author, ingest.community,
                        self._activity(ingest.community, ingest.author,
                                       tag=[element]))

        assert post is not None
        assert post.title == 'an ingested post'

    @pytest.mark.parametrize('element', NOT_OBJECTS)
    def test_an_attachment_entry_that_is_not_an_object(self, ingest, element):
        post = new_post(ingest.author, ingest.community,
                        self._activity(ingest.community, ingest.author,
                                       attachment=[element]))

        assert post is not None
        assert post.url is None

    def test_a_real_link_attachment_still_sets_the_url(self, ingest, http_mock):
        """`new_post` HEADs a url to learn its content type, hence `http_mock`."""
        http_mock.head('https://example.test/a').respond(
            200, headers={'Content-Type': 'text/html'})

        post = new_post(ingest.author, ingest.community,
                        self._activity(ingest.community, ingest.author,
                                       attachment=[{'type': 'Link',
                                                    'href': 'https://example.test/a'}]))

        assert post.url == 'https://example.test/a'

    def test_a_link_after_a_junk_entry_is_found(self, ingest, http_mock):
        """Like the Update's, this pre-check scans every element."""
        http_mock.head('https://example.test/a').respond(
            200, headers={'Content-Type': 'text/html'})

        post = new_post(ingest.author, ingest.community,
                        self._activity(ingest.community, ingest.author,
                                       attachment=[42, {'type': 'Link',
                                                        'href': 'https://example.test/a'}]))

        assert post.url == 'https://example.test/a'

    @pytest.mark.parametrize('element', BAD_ATTACHMENTS)
    def test_an_events_attachment_entry_that_is_not_an_object(self, ingest,
                                                             element):
        """The Event branch has its own attachment loop, where Mobilizon puts a link. It has no pre-check, and runs only
        for an `Event` with a `startTime`.
        """
        post = new_post(ingest.author, ingest.community,
                        self._activity(ingest.community, ingest.author,
                                       type='Event',
                                       startTime='2050-01-01T00:00:00Z',
                                       attachment=[element]))

        assert post is not None
        assert post.url is None

    def test_an_events_real_link_attachment_still_sets_the_url(self, ingest,
                                                              http_mock):
        """The control for that loop. The first attachment block also sees the typed `Link` and HEADs it, hence
        `http_mock` here and not in the test above.
        """
        http_mock.head('https://example.test/an-event').respond(
            200, headers={'Content-Type': 'text/html'})

        post = new_post(ingest.author, ingest.community,
                        self._activity(ingest.community, ingest.author,
                                       type='Event',
                                       startTime='2050-01-01T00:00:00Z',
                                       attachment=[{'type': 'Link',
                                                    'href': 'https://example.test/an-event'}]))

        assert post.url == 'https://example.test/an-event'

    def test_an_events_link_after_a_junk_entry_is_still_found(self, ingest, http_mock):
        """The first block finds the Link too and HEADs it, hence `http_mock`."""
        http_mock.head('https://example.test/an-event').respond(
            200, headers={'Content-Type': 'text/html'})
        post = new_post(ingest.author, ingest.community,
                        self._activity(ingest.community, ingest.author,
                                       type='Event',
                                       startTime='2050-01-01T00:00:00Z',
                                       attachment=[42,
                                                   {'type': 'Link',
                                                    'href': 'https://example.test/an-event'}]))

        assert post.url == 'https://example.test/an-event'


class TestCreatingAReply:
    """`create_post_reply` has its own copies of the attachment loop and the tag loop. The object must be addressed to
    Public, or the visibility check refuses it before either runs.
    """

    def _doc(self, **fields):
        obj = {'id': f'https://{PEER}/comments/99', 'type': 'Note',
               'to': ['https://www.w3.org/ns/activitystreams#Public'], 'cc': [],
               'content': '<p>a reply</p>'}
        obj.update(fields)
        return {'id': f'https://{PEER}/activities/create/99', 'type': 'Create',
                'object': obj}

    @pytest.fixture
    def replier(self, ingest):
        """A second remote account. `ingest.author` already has a reply under this post, and `create_post_reply` refuses
        a duplicate with None, which would look like the failure under test.
        """
        user = make_user(ingest.instance, 'replier')
        db.session.commit()
        return user

    def _create(self, ingest, replier, **fields):
        from app.activitypub.util import create_post_reply
        return create_post_reply(store_ap_json=False,
                                 community=ingest.community,
                                 in_reply_to=ingest.post.ap_id,
                                 request_json=self._doc(**fields),
                                 user=replier)

    @pytest.mark.parametrize('element', BAD_ATTACHMENTS)
    def test_an_attachment_that_is_not_an_object(self, ingest, replier, element):
        reply = self._create(ingest, replier, attachment=[element])

        assert reply is not None
        assert 'a reply' in reply.body_html

    @pytest.mark.parametrize('element', URLS_CONTAINING_TYPE + NOT_ITERABLE)
    def test_a_tag_that_is_not_an_object(self, ingest, replier, element):
        """The loop runs only for more than one tag."""
        reply = self._create(ingest, replier, tag=[element, element])

        assert reply is not None
        assert 'a reply' in reply.body_html

    def test_a_real_attachment_is_still_appended_to_the_body(self, ingest,
                                                            replier):
        """The control: a coercion that dropped every element would go unnoticed without it."""
        reply = self._create(ingest, replier, attachment=[
            {'type': 'Image', 'url': 'https://peer.test/pic.png',
             'name': 'a picture'}])

        assert '![a picture](https://peer.test/pic.png)' in reply.body


class TestModeratorsFromAttributedTo:
    """`retrieve_mods_and_backfill` reading moderators from `attributedTo`, where a plain string names an actor."""

    @pytest.fixture
    def remote(self, app, db_session):
        """A remote community with no `ap_moderators_url`, which is what makes `retrieve_mods_and_backfill` read
        `attributedTo`.
        """
        from types import SimpleNamespace
        make_site()
        instance = make_instance(PEER, software='lemmy')
        make_user(instance, 'community_owner')
        community = make_community(host=PEER)
        community.ap_id = f'microblogs@{PEER}'   # a local community is never backfilled
        community.ap_moderators_url = None
        community.ap_outbox_url = None
        alice = make_user(instance, 'alice')
        alice.ap_profile_id = f'https://{PEER}/u/alice'
        db.session.commit()
        return SimpleNamespace(community=community, alice=alice,
                               instance=instance)

    def _run(self, remote, attributed_to):
        from app.community.backfill import retrieve_mods_and_backfill
        retrieve_mods_and_backfill(remote.community.id, PEER,
                                   remote.community.name,
                                   {'type': 'Group', 'attributedTo': attributed_to})

    def _moderators(self, remote):
        rows = CommunityMember.query.filter_by(community_id=remote.community.id,
                                              is_moderator=True).all()
        return sorted(row.user_id for row in rows)

    def test_a_moderator_named_by_url_is_recorded(self, remote):
        """Otherwise a community whose peer lists its moderators by url would silently have none here."""
        self._run(remote, [f'https://{PEER}/u/alice'])

        assert self._moderators(remote) == [remote.alice.id]

    def test_a_moderator_named_by_an_embedded_person_is_still_recorded(self,
                                                                     remote):
        self._run(remote, [{'type': 'Person', 'id': f'https://{PEER}/u/alice'}])

        assert self._moderators(remote) == [remote.alice.id]

    @pytest.mark.parametrize('element', [42, None, True, ['nested'], {},
                                         {'type': 'Person'},
                                         {'type': 'Group',
                                          'id': f'https://{PEER}/c/books'},
                                         {'id': f'https://{PEER}/u/alice'}])
    def test_an_entry_that_names_no_person_records_nobody(self, remote, element):
        """An entry needs both the `Person` type and an `id` to name a moderator."""
        self._run(remote, [element])

        assert self._moderators(remote) == []

    @pytest.mark.parametrize('element', URLS_CONTAINING_TYPE)
    def test_a_url_containing_the_word_type_is_looked_up_as_an_actor(
            self, remote, element, monkeypatch):
        """Checked on the lookup rather than on the membership rows: the real `find_actor_or_create` would fetch a url
        this peer does not host. The tests above prove that a successful lookup becomes a moderator.
        """
        seen = []
        monkeypatch.setattr('app.community.backfill.find_actor_or_create',
                            lambda actor, *a, **kw: seen.append(actor))

        self._run(remote, [element])

        assert seen == [element]
        assert self._moderators(remote) == []

    def test_a_real_moderator_after_a_junk_entry_is_still_recorded(self, remote):
        self._run(remote, [42, f'https://{PEER}/u/alice'])

        assert self._moderators(remote) == [remote.alice.id]

    def test_attributed_to_that_is_not_a_list_records_nobody(self, remote):
        """A string `attributedTo` is a moderators url, not a list of actors, and `actor_json_to_model` handles it."""
        self._run(remote, f'https://{PEER}/c/books/moderators')

        assert self._moderators(remote) == []


class TestTheModeratorsCollection:
    """The moderators named by `ap_moderators_url`. `remote_object_to_json` is patched: the question is what is done
    with the document, and the fetch has its own tests.
    """

    @pytest.fixture
    def remote(self, app, db_session):
        from types import SimpleNamespace
        make_site()
        instance = make_instance(PEER, software='lemmy')
        make_user(instance, 'community_owner')
        community = make_community(host=PEER)
        community.ap_id = f'microblogs@{PEER}'   # a local community is never backfilled
        community.ap_moderators_url = f'https://{PEER}/c/books/moderators'
        community.ap_outbox_url = None
        alice = make_user(instance, 'alice')
        alice.ap_profile_id = f'https://{PEER}/u/alice'
        db.session.commit()
        return SimpleNamespace(community=community, alice=alice)

    def _run(self, remote, monkeypatch, document):
        from app.community.backfill import retrieve_mods_and_backfill
        monkeypatch.setattr('app.community.backfill.remote_object_to_json',
                            lambda uri: document)
        monkeypatch.setattr('app.community.backfill.sleep', lambda seconds: None)
        retrieve_mods_and_backfill(remote.community.id, PEER,
                                   remote.community.name, None)

    def _moderators(self, remote):
        rows = CommunityMember.query.filter_by(community_id=remote.community.id,
                                              is_moderator=True).all()
        return sorted(row.user_id for row in rows)

    def test_a_real_collection_records_its_moderators(self, remote, monkeypatch):
        """The control."""
        self._run(remote, monkeypatch, {
            'type': 'OrderedCollection',
            'orderedItems': [f'https://{PEER}/u/alice']})

        assert self._moderators(remote) == [remote.alice.id]

    @pytest.mark.parametrize('ordered_items', [
        'https://peer.test/u/alice',
        42, None, True, {'a': 1},
    ])
    def test_ordered_items_that_is_not_a_list_records_nobody(
            self, remote, monkeypatch, ordered_items):
        """A string must not be iterated one character at a time into `find_actor_or_create`, and a number must not
        raise.
        """
        seen = []
        monkeypatch.setattr('app.community.backfill.find_actor_or_create',
                            lambda actor, *a, **kw: seen.append(actor))

        self._run(remote, monkeypatch, {'type': 'OrderedCollection',
                                        'orderedItems': ordered_items})

        assert seen == []
        assert self._moderators(remote) == []

    @pytest.mark.parametrize('document', ['not a document', 42, ['a', 'b'], None])
    def test_a_collection_that_is_not_an_object_records_nobody(
            self, remote, monkeypatch, document):
        self._run(remote, monkeypatch, document)

        assert self._moderators(remote) == []


class TestTheOutboxBackfill:
    """The entries of the `ap_outbox_url` collection. No document here has a usable entry, so nothing is fetched beyond
    the patched document.
    """

    @pytest.fixture
    def remote(self, app, db_session):
        from types import SimpleNamespace
        make_site()
        instance = make_instance(PEER, software='lemmy')
        make_user(instance, 'community_owner')
        community = make_community(host=PEER)
        community.ap_moderators_url = None
        community.ap_outbox_url = f'https://{PEER}/c/books/outbox'
        db.session.commit()
        return SimpleNamespace(community=community, instance=instance)

    def _run(self, remote, monkeypatch, document):
        from app.community.backfill import retrieve_mods_and_backfill
        monkeypatch.setattr('app.community.backfill.remote_object_to_json',
                            lambda uri: document)
        retrieve_mods_and_backfill(remote.community.id, PEER,
                                   remote.community.name, None)

    @pytest.mark.parametrize('element', NOT_ITERABLE + [
        'https://peer.test/object/1', 'https://peer.test/type/1'])
    def test_an_outbox_entry_that_is_not_an_object_is_skipped(
            self, remote, monkeypatch, element):
        """An error on one entry would end the backfill for the whole community."""
        self._run(remote, monkeypatch, {
            'type': 'OrderedCollection',
            'totalItems': 1,
            'orderedItems': [element]})

        assert Post.query.count() == 0

    def test_an_entry_whose_object_is_not_an_object_is_skipped(self, remote,
                                                              monkeypatch):
        """The entry is an object, and the `object` inside it is not."""
        self._run(remote, monkeypatch, {
            'type': 'OrderedCollection',
            'totalItems': 1,
            'orderedItems': [{'object': 'https://peer.test/object/1'}]})

        assert Post.query.count() == 0


@pytest.mark.parametrize('value', [float('inf'), float('-inf'), float('nan')])
def test_a_number_that_is_not_finite_is_no_integer(value):
    """Python's json module, and so Flask's get_json, reads NaN and Infinity as floats, and int() of those raises. That
    would lose a post whose picture had such a width or height, among others.
    """
    from app.ap_values import _as_int

    assert _as_int(value, None) is None
    assert _as_int(value, 7) == 7


def test_an_integer_too_large_for_a_float_is_no_float():
    """JSON integers have no size limit short of Python's 4300 digits, and float() of one past about 1e308 raises
    OverflowError.
    """
    from app.ap_values import _as_float

    assert _as_float(10 ** 400, None) is None
    assert _as_float(10 ** 300, None) == 1e300
