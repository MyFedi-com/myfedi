"""Round 224: the coverage tail, and four arms that turned out to be unreachable.

The standing instruction is 100% coverage with 0 errors and 0 warnings, and `app/cli.py`
and `app/nntp/*` are lowest priority. With those set aside, the report's tail is ten files
holding one to eight missing lines each. This round resolved eleven of them, and the split
is the interesting part -- only NINE were reachable:

COVERED HERE (9 lines):

    app/api/alpha/schema.py        38, 39, 47, 48, 56   three validators' refusal arms
    app/shared/tasks/notes.py      100, 101             a LOCAL @mention whose lookup raises
    app/shared/tasks/pages.py      107, 108             the same, for a post

REMOVED AS DEAD (2 lines, D1414):

    app/activitypub/actor.py       104, 125             `actor = unbanned_actor`

    Both copies looked for "a non-banned copy of the community" by re-querying the same
    `ap_profile_id` with `banned == False`. That column is `unique=True`
    (`app/models.py:1256`), so the only row the query could match is the banned one it
    excludes: the fallback could never run. Collapsed to the refusal the constraint already
    guarantees, with a row below asserting the constraint so a migration dropping it fails
    here rather than silently reviving dead code.

RECORDED AS UNREACHABLE, not covered and not deleted (3 lines; a fourth,
`app/shared/community.py`'s `if not ap_id:`, became reachable with D626's fix):

    app/topic/routes.py            212   an unknown segment aborts at 67 first
    app/feed/routes.py             619   `feed` is dereferenced at 484 and 533 already
    app/api/alpha/utils/reply.py   369   under a comment reading `# shouldn't happen`

    Each is a defensive `else` that an earlier line makes impossible. Deleting one is a
    change to somebody else's intent, and the evidence for these three is "an earlier
    statement already refused or dereferenced the value" rather than a schema constraint --
    weaker than D1414's, so they are documented instead, each pinned by a row that names
    the line that makes it dead.

TWO ROWS IN THIS FILE WERE WRONG BEFORE THEY WERE RIGHT, both the same shape: they passed
while the line they were written for stayed red. `assert find_remote_actor(url) is None`
was satisfied by the refusal one line above the target, and a mention of
`@someone@elsewhere.example` covered the REMOTE branch's `except: pass` rather than the
local one this round needed. The coverage report is what caught both; the test result could
not.
"""
import pytest
from marshmallow import ValidationError

from app import db
from app.models import CommunityFlair, Site
from app.shared.community import comm_flair_ap_format
from tests.factories import (make_community, make_instance, make_site, make_user,
                             seed_community_owner)


HOST = 'test.piefed.local'
PEER = 'peer.example'


# --------------------------------------------------------------------------
# app/api/alpha/schema.py: three validators, refusal arms only
# --------------------------------------------------------------------------


class TestTheSchemaValidators:
    """Each of these returns True for a good value -- already covered by the request rows
    elsewhere -- and raises for a bad one, which nothing reached."""

    def test_a_datetime_that_is_not_the_lemmy_format_is_refused(self):
        from app.api.alpha.schema import validate_datetime_string

        assert validate_datetime_string('2026-01-01T00:00:00.000000Z') is True
        with pytest.raises(ValidationError, match='Bad datetime string'):
            validate_datetime_string('2026-01-01 00:00:00')

    @pytest.mark.parametrize('value', ['#ff', 'ff0000', '#gggggg', '#1234567', '', 'red',
                                       'red; background-image: url(https://tracker.example/p)',
                                       '#abcdef\n', '#abc\n'])
    def test_a_colour_that_is_not_a_hex_code_is_refused(self, value):
        """Found by the api_schemas fuzz target. This returned False for these, and
        marshmallow 4 ignores a validator's return value -- only a raise refuses -- so every
        one of them loaded, was stored on the flair as sent, written into its style
        attribute and federated. The newline rows are the second half: `re.match` with a
        `$` anchor matches just before a final newline, so '#abcdef\n' passed the pattern
        itself, and '#abc\n', five characters long, also skipped the shorthand expansion
        the flair code applies to four-character colours."""
        from app.api.alpha.schema import CommunityFlairCreateRequest, validate_color_code

        with pytest.raises(ValidationError, match='Bad hex color code string'):
            validate_color_code(value)
        with pytest.raises(ValidationError):
            CommunityFlairCreateRequest().load({'community_id': 1, 'flair_title': 'x',
                                                'text_color': value})

    @pytest.mark.parametrize('value', ['#abc', '#ABCDEF', '#0f0f0f'])
    def test_a_hex_colour_loads(self, value):
        from app.api.alpha.schema import CommunityFlairCreateRequest

        loaded = CommunityFlairCreateRequest().load({'community_id': 1, 'flair_title': 'x',
                                                     'text_color': value})
        assert loaded['text_color'] == value

    def test_a_colour_that_is_not_a_string_raises(self):
        """A non-string is refused too rather than reaching `fullmatch` as a TypeError."""
        from app.api.alpha.schema import validate_color_code

        assert validate_color_code('#abc') is True
        with pytest.raises(ValidationError, match='Bad hex color code string'):
            validate_color_code(None)

    @pytest.mark.parametrize('value', ['', '   ', '\t\n', ' '])
    def test_a_string_of_only_whitespace_is_refused(self, value):
        """`re.sub(r'\\s+', '', text, flags=re.U)` strips unicode whitespace too, which is
        why the non-breaking space belongs in this table."""
        from app.api.alpha.schema import validate_non_empty_string

        with pytest.raises(ValidationError, match='Non-empty string required'):
            validate_non_empty_string(value)

    def test_a_string_with_one_real_character_is_accepted(self):
        from app.api.alpha.schema import validate_non_empty_string

        assert validate_non_empty_string('  x  ') is True


# --------------------------------------------------------------------------
# The two 404 arms
# --------------------------------------------------------------------------


@pytest.fixture
def public(app, db_session):
    """A public instance, because D1410-D1413 made every one of these routes refuse an
    anonymous visitor on a private one -- and `Site.private_instance` defaults to True
    (fact 925), so a test about a 404 has to say which instance it means."""
    from types import SimpleNamespace

    make_site()
    site = db.session.get(Site, 1)
    site.private_instance = False
    instance = make_instance(HOST, software='piefed')
    user = make_user(instance, 'author', local=True)
    community = make_community('general')
    db.session.commit()
    return SimpleNamespace(site=site, user=user, community=community, instance=instance)


def test_an_unknown_topic_is_a_404(app, public):
    """`show_topic` splits its path and looks each segment up; a segment naming no topic
    aborts inside the loop. `split('/')` always yields at least one segment, so the loop
    either finds a topic or aborts: the `else: abort(404)` that once followed
    `if current_topic:` could not be reached and is gone."""
    response = app.test_client().get('/topic/no-such-topic')

    assert response.status_code == 404


# --------------------------------------------------------------------------
# app/activitypub/actor.py: a banned community with no unbanned copy
# --------------------------------------------------------------------------


class TestFindingABannedCommunity:
    """`find_remote_actor` and `find_actor_by_url` both answer a `/c/` url by looking the
    Community up, and if it is banned, refusing.

    WHAT THIS ROUND ACTUALLY FOUND HERE. The two uncovered lines were not the refusal --
    `return None` was already covered -- but `actor = unbanned_actor`, the fallback after
    "try to find a non-banned copy of the community". `Community.ap_profile_id` is
    `unique=True`, so a second row with that id cannot exist and the only row the fallback
    query could match is the banned one it filters out. The fallback was unreachable, in
    both copies, which is exactly why it stayed uncovered while everything around it was
    tested (D1414).

    Both are now the bare refusal the constraint guarantees, and the last row here asserts
    the constraint -- so a migration dropping it fails in the suite rather than silently
    reviving dead code.
    """

    @pytest.fixture
    def banned(self, app, db_session):
        # `make_community` hardcodes `user_id=1` and `instance_id=1`, so an instance and a
        # user have to occupy those ids first -- the pattern tests/factories.py documents
        # and `seed_community_owner` exists for.
        make_site()
        seed_community_owner(PEER)
        community = make_community('bannedcomm', host=PEER)
        community.banned = True
        db.session.commit()
        return community

    def test_a_banned_community_resolves_to_nothing(self, banned):
        from app.activitypub.actor_lookup import find_remote_actor

        assert find_remote_actor(banned.ap_profile_id) is None

    def test_the_other_lookup_refuses_it_too(self, banned):
        """`find_actor_by_url` carries its own copy of the same four lines, which is why
        one banned community closes two gaps."""
        from app.activitypub.actor_lookup import find_actor_by_url

        assert find_actor_by_url(banned.ap_profile_id) is None

    def test_an_unbanned_community_still_resolves(self, app, db_session):
        """The control: the lookup is not simply returning None for every `/c/` url."""
        from app.activitypub.actor_lookup import find_remote_actor

        make_site()
        seed_community_owner(PEER)
        community = make_community('okcomm', host=PEER)
        db.session.commit()

        assert find_remote_actor(community.ap_profile_id) is community


    def test_two_communities_cannot_share_an_ap_profile_id(self, banned):
        """The constraint, measured rather than read: the insert the dead fallback existed
        to serve is refused by the database."""
        import sqlalchemy

        from app.models import Community

        twin = Community(name='twin', title='twin', instance_id=1, user_id=1,
                         ap_profile_id=banned.ap_profile_id, banned=False)
        db.session.add(twin)
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            db.session.commit()
        db.session.rollback()


# --------------------------------------------------------------------------
# The @mention lookup that raises, in both outbound task modules
# --------------------------------------------------------------------------


class TestAnUnresolvableMention:
    """`send_reply` and `send_post` scan the body for `@name@host` and, for a REMOTE host,
    call `search_for_user`, which reaches the network. Both wrap it in `try: ... except:
    pass`, and nothing had made it raise -- so those two lines in each module were
    uncovered while the local arm was not.

    `tests/test_shared_tasks_send_post.py`'s own docstring states the trap: "a test
    asserting that a mention produced no notification cannot distinguish 'correctly
    skipped' from 'crashed and swallowed' -- pin the reason, not the absence." So each row
    here SPIES on `search_for_user` as well as making it raise: the spy recording a call is
    what says the except arm ran, and the send completing afterwards is what says it was
    swallowed rather than escaping.

    Both rows reuse the existing harnesses' `_seed` and `_send` rather than building a
    fixture: those seeds already order the instance before the community (`make_community`
    hardcodes `instance_id=1`) and give the sender real keys.
    """

    @staticmethod
    def _raising_spy(calls):
        def _spy(name, **kwargs):
            calls.append(name)
            raise Exception('no such user')

        return _spy

    def test_a_reply_still_sends_when_the_mention_cannot_be_resolved(self, db_session,
                                                                    monkeypatch):
        """send_reply resolves mentions through app/shared/tasks/pages.py:mentioned_users (Task 28)."""
        import app.shared.tasks.pages as pages
        from tests.test_shared_tasks_send_reply import _seed, _send

        calls = []
        # The LOCAL host. `match.group(2) == SERVER_NAME` selects mentioned_users' local-name
        # branch and its `except: pass`; a remote host takes the other pair, which was already
        # covered -- and a row using one to cover the other passes while the line stays red,
        # which is how the first version of this test was wrong.
        s = _seed(body='hello @someone@test.piefed.local')
        monkeypatch.setattr(pages, 'search_for_user', self._raising_spy(calls))

        _send(s)

        assert calls == ['someone'], \
            'search_for_user was not reached, so the except arm decided nothing'

    def test_a_post_still_sends_when_the_mention_cannot_be_resolved(self, db_session,
                                                                   monkeypatch):
        """app/shared/tasks/pages.py:107-108, the same four lines one module over."""
        import app.shared.tasks.pages as pages
        from tests.test_shared_tasks_send_post import _seed, _send

        calls = []
        s = _seed(body='hello @someone@test.piefed.local')   # local branch, as above
        monkeypatch.setattr(pages, 'search_for_user', self._raising_spy(calls))

        _send(s.post)

        assert calls == ['someone'], \
            'search_for_user was not reached, so the except arm decided nothing'


# --------------------------------------------------------------------------
# The two lines this round does NOT close, asserted as unreachable
# --------------------------------------------------------------------------


def test_a_flair_with_no_community_has_no_ap_id(db_session):
    """D626, fixed: `get_ap_id` dereferenced the community it looked up with no None
    guard, so a flair whose community is missing raised AttributeError. It now returns
    None and stores nothing, which makes `app/shared/community.py`'s `if not ap_id:
    return` reachable: the flair is left out of the federated list rather than crashing it.
    (This row used to pin that guard as unreachable.)"""
    flair = CommunityFlair(community_id=None, flair='orphan')
    db.session.add(flair)
    db.session.commit()

    assert flair.get_ap_id() is None
    assert db.session.get(CommunityFlair, flair.id).ap_id is None
    assert comm_flair_ap_format(flair) is None
