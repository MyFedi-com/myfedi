"""The world the browser checks see (plan P0 task 9): run once inside test-runner, after `flask db upgrade`, before
the app serves them. The people and posts are the mockups' invented ones; every domain is under example.*. Dates and
ages are the same on every run, so screenshots do not change from run to run.

    python -m tests.ui.seed
"""
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy_searchable import sql_expressions

from app import create_app, db
from app.activitypub.util import find_microblogging_community
from app.clock import utcnow
from app.constants import (COMMUNITY_KIND_PODCAST, COMMUNITY_KIND_VIDEO_CHANNEL, NOTIF_COMMUNITY, NOTIF_POST, POST_TYPE_LINK,
                           POST_TYPE_VIDEO)
from app.models import (Community, CommunityMember, MediaCaption, Notification, PostBoost, ProfileFeature, ProfilePin,
                        UserExtraField, UserFollower, default_config)
from tests.factories import make_community, make_instance, make_post, make_post_reply, make_site, make_user

# Dates a page prints as dates. Never for anything whose age matters: a fixed day grows older, and the page changes
# with it (a member is "New here" for a week, and their website stays hidden).
FIXED = datetime(2026, 11, 30, 9, 12)
CUSTOMIZER_TOKEN = 'ui-checks-customizer-token-not-a-secret'  # noqa: S105 -- a made-up token, customizer.spec.mjs's
AGE = timedelta(days=3)                   # posts and replies: pages show their age, so it is the same on every run
SEEN = timedelta(days=2)                  # when Ana last read her timeline: after every post
ESTABLISHED = timedelta(days=45)          # members long past "New here"; "1 month ago" whatever the month's length
UI_PASSWORD = 'ui-checks-only-not-a-secret'   # the browser checks' sign-in, in the disposable test database alone


def seed() -> None:
    # The full-text search functions production gets at create_all time (as tests/conftest.py installs them for pytest);
    # `flask db upgrade` alone leaves them out, and search answers 500 without them.
    db.session.execute(text(str(sql_expressions)))
    site = make_site()
    site.name = 'Site name'
    instance = make_instance('test.piefed.local', software='piefed')
    founder = make_user(instance, 'founder', local=True)
    ana = make_user(instance, 'ana', local=True, with_keys=True)
    ben = make_user(instance, 'ben', local=True)
    # Ben is new here and Ana is not, so the pages show both
    for user, name, joined in ((founder, 'Site founder', ESTABLISHED), (ana, 'Ana Ruiz', ESTABLISHED),
                               (ben, 'Ben Okafor', AGE)):
        user.title, user.verified, user.created = name, True, utcnow() - joined
    community = make_community('woodworking', host='test.piefed.local')
    community.ap_id, community.title = None, 'Woodworking'
    community.description = 'Hand tools, power tools and the things we make with them. Beginners very welcome.'
    post = make_post(community, ana, None, title='Finally finished the walnut side table')
    post.body = 'A few things I learned about drawbore pins, mostly the hard way.'
    post.body_html = '<p>' + post.body + '</p>'
    post.posted_at = post.created_at = utcnow() - AGE
    reply = make_post_reply(post, ben, body='Did you offset the holes by more than 2 mm? Mine split at 3.')
    reply.posted_at = reply.created_at = utcnow() - AGE
    reply.body_html = '<p>' + reply.body + '</p>'
    answer = make_post_reply(post, ana, body='About 1.5 mm. Any more and oak splits too.')
    answer.parent_id, answer.depth, answer.body_html = reply.id, 1, '<p>About 1.5 mm. Any more and oak splits too.</p>'
    answer.posted_at = answer.created_at = utcnow() - AGE
    post.reply_count = 2
    # The signed-in checks (plan P1 task 14) sign in as Ana through the login form, with a password used nowhere else.
    ana.set_password(UI_PASSWORD)
    founder.set_password(UI_PASSWORD)   # user 1, who may see every admin page
    ana.unread_notifications = 1
    db.session.add_all([
        Notification(title='Ben Okafor replied to your post', user_id=ana.id, author_id=ben.id, notif_type=NOTIF_POST,
                     targets={'gen': '0', 'post_id': post.id, 'post_title': post.title, 'author_user_name': 'ben',
                              'comment_body': reply.body}, created_at=utcnow() - AGE),   # shown as an age: the same on every run
        Notification(title='New post in Woodworking', user_id=ana.id, author_id=ben.id, notif_type=NOTIF_COMMUNITY,
                     targets={'gen': '0', 'post_id': post.id, 'community_name': 'woodworking'}, created_at=utcnow() - AGE,
                     read=True),
    ])
    # The microblogs community, which the app would otherwise make on the first request after this, a moment later
    microblogs = find_microblogging_community()
    # Microblog mode (plan P2): Ana follows Ben; Ben's notes, one a self-thread, Ana's reply to one; Ben boosts Ana's
    # discussion. Ana saw the top of her timeline after all of it, so the caught-up divider is first on every visit.
    db.session.add(UserFollower(local_user_id=ana.id, remote_user_id=ben.id, is_accepted=True, is_inward=False))
    notes = []
    for author, words in ((ben, 'Is there a reading list for people starting out with hand tools? Books, not videos.'),
                         (ben, 'Sharpening first. Everything gets easier once your edges are good.'),
                         (ana, 'The shop is finally insulated. Warm hands, straight cuts.')):
        note = make_post(microblogs, author, None, title='', microblog=True)
        note.private = False
        note.body = words
        note.body_html = '<p>' + words + '</p>'
        note.title = words[:50]
        note.posted_at = note.created_at = utcnow() - AGE
        notes.append(note)
    db.session.flush()
    thread = make_post_reply(notes[1], ben, body='2/ A cheap diamond plate is enough to start.')
    thread.body_html = '<p>2/ A cheap diamond plate is enough to start.</p>'
    thread.posted_at = thread.created_at = utcnow() - AGE
    ana_reply = make_post_reply(notes[0], ana, body='Start with one book on sharpening and nothing else for a month.')
    ana_reply.body_html = '<p>Start with one book on sharpening and nothing else for a month.</p>'
    ana_reply.posted_at = ana_reply.created_at = utcnow() - AGE
    notes[0].reply_count = notes[1].reply_count = 1
    db.session.add(PostBoost(user_id=ben.id, post_id=post.id, created_at=utcnow() - AGE))
    ana.timeline_seen_at = utcnow() - SEEN
    # Tube mode (plan P3): Ana's video channel with a ready upload (chapters and English captions), and a podcast show
    # with an episode. Local addresses only: the checks reach nothing outside the test network.
    channel = make_community('carpentry', host='test.piefed.local', kind=COMMUNITY_KIND_VIDEO_CHANNEL)
    channel.ap_id, channel.title = None, 'Carpentry'
    channel.description = 'Slow, careful videos of hand-tool work.'
    show = make_community('joineryhour', host='test.piefed.local', kind=COMMUNITY_KIND_PODCAST)
    show.ap_id, show.title = None, 'The Joinery Hour'
    db.session.flush()
    for each in (channel, show):
        db.session.add(CommunityMember(user_id=ana.id, community_id=each.id, is_moderator=True, is_owner=True))
    video = make_post(channel, ana, None, title='Cutting dovetails by hand: the whole process, slowly')
    video.type, video.url = POST_TYPE_VIDEO, 'https://test.piefed.local/static/media/posts/ui/ck/dovetails.mp4'
    video.body = 'No jigs, no router. The pencil trick is at 2:14.'
    video.body_html = '<p>No jigs, no router. The pencil trick is at 2:14.</p>'
    video.extensions = {'media': {'status': 'ready', 'duration_s': 760, 'mime': 'video/mp4', 'width': 1280,
                                  'height': 720, 'bytes': 1000},
                        'chapters': [{'start_s': 0, 'title': 'Tools you need'}, {'start_s': 134, 'title': 'Marking out'},
                                     {'start_s': 320, 'title': 'Sawing the tails'}]}
    video.posted_at = video.created_at = utcnow() - AGE
    episode = make_post(show, ana, None, title='Episode 18: drawbore pins')
    episode.type, episode.url = POST_TYPE_LINK, 'https://test.piefed.local/static/media/posts/ui/ck/ep18.mp3'
    episode.body_html = '<p>Why a drawbore joint holds without glue.</p>'
    episode.extensions = {'media_type': 'audio', 'podcast': {'season': 2, 'episode_number': 18},
                          'media': {'duration_s': 2470}}
    episode.posted_at = episode.created_at = utcnow() - AGE
    db.session.flush()
    # Profile customization (plan P4): Ana pins her table post, shows two fields (one verified), and features a
    # heading, her community and her shop; her picture is a rounded square
    db.session.add(ProfilePin(user_id=ana.id, post_id=post.id, position=0))
    db.session.add_all([UserExtraField(user_id=ana.id, label='Website', text='https://anaruiz.example', position=0,
                                       verified_at=FIXED, checked_at=FIXED),
                        UserExtraField(user_id=ana.id, label='Based in', text='Valencia', position=1)])
    db.session.add_all([ProfileFeature(user_id=ana.id, kind='heading', title='Start here', position=0),
                        ProfileFeature(user_id=ana.id, kind='post', target_id=post.id, position=1),
                        ProfileFeature(user_id=ana.id, kind='community', target_id=community.id, position=2),
                        ProfileFeature(user_id=ana.id, kind='link', url='https://shop.example/ana', title='Shop', position=3)])
    ana.profile_style = {'layout': 'feed', 'avatar_shape': 'rounded', 'avatar_focus': [50, 50],
                         'banner_focus': [50, 50], 'banner_alt': ''}
    ana.profile_community_posts = True
    db.session.add(MediaCaption(post_id=video.id, language='en', label='English', user_id=ana.id,
                                vtt='WEBVTT\n\n00:00:01.000 --> 00:00:04.000\nToday: dovetails, by hand.\n\n'
                                    '00:02:14.000 --> 00:02:18.000\nA pencil line shows up on end grain.\n'))
    # Community theming (plan P5): Ana's channel has a published theme in two versions (a moss accent, Fraunces
    # headings), a draft, a compact header and a reordered sidebar
    from app.tokens import sets as token_sets
    import json as _json
    from app.tokens import DEFAULT_PATH
    with open(DEFAULT_PATH, encoding='utf-8') as handle:
        themed = _json.load(handle)
    themed.pop('$description', None)
    assert token_sets.publish('community', channel.id, ana, data={'shape': themed['shape']}) == []
    moss = {'colorSpace': 'srgb', 'components': [0.239216, 0.403922, 0.215686], 'hex': '#3d6737'}
    themed['color']['accent']['light']['$value'] = moss
    themed['color']['link']['light']['$value'] = moss
    themed['type']['heading']['$value'] = 'fraunces'
    assert token_sets.publish('community', channel.id, ana, data=themed) == []
    assert token_sets.save_draft('community', channel.id, {'density': {'$type': 'number', '$value': 1.1}}) == []
    themed_row = token_sets.row_of('community', channel.id)   # dates the editor shows: the same on every run
    themed_row.updated_at = themed_row.draft_updated_at = FIXED
    for kept in token_sets.history('community', channel.id):
        kept.published_at = FIXED
    channel.appearance = {'header': 'compact', 'banner_alt': '', 'banner_decorative': True,
                          'banner_focus': [50, 30], 'sidebar': 'related_communities,about_community'}
    channel.default_sort = 'new'
    # The customizer check (plan P8): a customizer origin, and an OAuth token for Ana with a known value
    from app.oauth_server import tokens as oauth_tokens
    from app.utils import set_setting
    set_setting('customizer_url', 'https://customizer.example')
    customizer, _secret = oauth_tokens.register_app('Customizer (UI checks)', ['urn:ietf:wg:oauth:2.0:oob'], 'tokens',
                                                    None)
    # Used already, so that the apps page shows "Last used" whether or not customizer.spec.mjs ran before its screenshot
    oauth_tokens.store_token(customizer, ana, 'tokens', CUSTOMIZER_TOKEN, None).last_used_at = utcnow()
    # A merged page (plan P7): a local "turning" and a remote one of the same name, so /c/turning shows both and
    # "New post" asks which
    turning = make_community('turning', host='test.piefed.local')
    turning.ap_id, turning.title = None, 'Turning'
    turning.description = 'Bowls, spindles and the lathe.'
    elsewhere = make_instance('lathe.example', software='lemmy')
    remote_turning = Community(name='turning', title='Turning', instance_id=elsewhere.id, user_id=ana.id,
                               ap_id='turning@lathe.example', ap_profile_id='https://lathe.example/c/turning',
                               ap_public_url='https://lathe.example/c/turning', ap_domain='lathe.example',
                               subscriptions_count=1, local_only=False, nsfw=False)
    db.session.add(remote_turning)
    db.session.flush()
    bowl = make_post(turning, ana, None, title='A first bowl from green ash')
    bowl.posted_at = bowl.created_at = utcnow() - AGE
    # Every community's ages: shown as "3 days ago", the same on every run
    for each in Community.query.all():
        each.last_active = each.created_at = utcnow() - AGE
    config = default_config()
    config.default_ui, config.offer_modern_ui, config.private_instance = 'modern', True, False
    db.session.commit()
    print(f'seeded: community {community.id}, post {post.id}, user {ana.user_name}, channel {channel.id}')


if __name__ == '__main__':
    app = create_app()
    with app.app_context():
        seed()
