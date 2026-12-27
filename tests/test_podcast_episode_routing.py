"""Where a Castopod podcast's Notes are filed: an episode goes to the podcast's own community, not to `microblogs`,
whether it arrives in the inbox or is resolved through the API.
"""
from types import SimpleNamespace

import pytest

from app.activitypub.routes import process_new_content
from app.activitypub.util import actor_json_to_model
from app.api.alpha.utils.misc import get_resolve_object
from app.discovery.podcast import podcast_community_for
from app import db
from flask import current_app as app
from app.models import ActivityPubLog, Community, Post, PostReply
from tests.factories import ban_user_from_community, make_instance_ban, make_site, peer_actor_json, peer_instance, \
    seed_community_owner

PEER = 'peer.example'
PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'
EPISODE = f'https://{PEER}/@mypodcast/episodes/ep-1'
AUDIO = f'https://{PEER}/media/ep1.mp3'
COVER = f'https://{PEER}/media/ep1.jpg'
ANNOUNCEMENT = f'<a href="{EPISODE}">Episode 1: Hello</a><br/><p>New episode is out!</p>'


@pytest.fixture
def world(app, db_session):
    seed_community_owner('local.example')   # instance 1 and user 1, which the microblogs community needs
    make_site()
    peer_instance(PEER)
    # no rssFeed, so no credits are fetched
    podcast = actor_json_to_model(peer_actor_json('Person', name='mypodcast', server=PEER,
                                                  fields={'type': 'Podcast', 'name': 'My Podcast'}),
                                  'mypodcast', PEER)
    alice = actor_json_to_model(peer_actor_json('Person', name='alice', server=PEER), 'alice', PEER)
    return SimpleNamespace(podcast=podcast, alice=alice)


def create(author, note_id, content='<p>new episode</p>', in_reply_to=None):
    obj = {'id': note_id, 'type': 'Note', 'content': content, 'attributedTo': author.ap_profile_id,
           'to': [PUBLIC], 'cc': []}
    if in_reply_to:
        obj['inReplyTo'] = in_reply_to
    return {'id': f'{note_id}/activity', 'type': 'Create', 'actor': author.ap_profile_id, 'to': [PUBLIC], 'cc': [],
            'object': obj}


def test_an_episode_from_a_podcast_lands_in_its_community(world):
    process_new_content(world.podcast, None, False, create(world.podcast, f'https://{PEER}/n/1'), False)

    post = Post.query.one()
    assert post.community_id == podcast_community_for(world.podcast).id
    assert post.user_id == world.podcast.id


def test_a_note_from_a_person_still_goes_to_microblogs(world):
    process_new_content(world.alice, None, False, create(world.alice, f'https://{PEER}/n/2'), False)

    assert Post.query.one().community.name == 'microblogs'


def test_a_reply_from_a_podcast_keeps_the_reply_routing(world):
    process_new_content(world.alice, None, False, create(world.alice, f'https://{PEER}/n/3'), False)
    parent = Post.query.one()

    process_new_content(world.podcast, None, False,
                        create(world.podcast, f'https://{PEER}/n/4', in_reply_to=parent.ap_id), False)

    assert Post.query.count() == 1                        # no new post, in particular none in the podcast community
    assert PostReply.query.one().community_id == parent.community_id   # the reply stays in microblogs


def test_the_episode_audio_still_arrives(world, http_mock):
    http_mock.get(EPISODE).respond(json={
        'id': EPISODE, 'type': 'PodcastEpisode', 'attributedTo': world.podcast.ap_profile_id,
        'image': {'type': 'Image', 'mediaType': 'image/jpeg', 'url': COVER},
        'audio': {'id': AUDIO, 'type': 'Audio', 'url': {'href': AUDIO, 'type': 'Link', 'mediaType': 'audio/mpeg'}}})
    http_mock.get(COVER).respond(404)

    process_new_content(world.podcast, None, False,
                        create(world.podcast, f'https://{PEER}/@mypodcast/posts/1', ANNOUNCEMENT), False)

    post = Post.query.one()
    assert post.url == AUDIO
    assert post.community_id == podcast_community_for(world.podcast).id


def test_a_banned_podcast_community_drops_its_episode(world, monkeypatch):
    monkeypatch.setitem(app.config, 'LOG_ACTIVITYPUB_TO_DB', True)
    podcast_community_for(world.podcast).banned = True
    db.session.commit()

    process_new_content(world.podcast, None, False, create(world.podcast, f'https://{PEER}/n/5'), False)

    assert Post.query.count() == 0
    assert ActivityPubLog.query.filter_by(result='ignored').count() == 1


def test_a_podcast_without_a_community_row_goes_to_microblogs(world):
    Community.query.filter_by(ap_profile_id=world.podcast.ap_profile_id).delete()
    db.session.commit()

    process_new_content(world.podcast, None, False, create(world.podcast, f'https://{PEER}/n/6'), False)

    assert Post.query.one().community.name == 'microblogs'


def test_the_api_resolves_a_podcasts_own_episode_into_its_community(world, http_mock):
    note_id = f'https://{PEER}/@mypodcast/posts/9'
    note = create(world.podcast, note_id)['object']
    http_mock.get(note_id).respond(json=note)

    post = get_resolve_object(None, {'q': note_id}, user_id=1, recursive=True)

    assert isinstance(post, Post)
    assert post.community_id == podcast_community_for(world.podcast).id
    assert post.user_id == world.podcast.id


def test_the_api_resolves_a_podcasts_episode_addressed_to_itself_into_its_community(world, http_mock):
    note_id = f'https://{PEER}/@mypodcast/posts/10'
    note = create(world.podcast, note_id)['object']
    note['cc'] = [world.podcast.ap_profile_id]
    http_mock.get(note_id).respond(json=note)

    post = get_resolve_object(None, {'q': note_id}, user_id=1, recursive=True)

    assert post.community_id == podcast_community_for(world.podcast).id


def test_the_api_keeps_a_third_partys_note_naming_a_podcast_out_of_its_community(world, http_mock):
    note_id = f'https://{PEER}/@alice/posts/11'
    note = create(world.alice, note_id)['object']
    note['cc'] = [world.podcast.ap_profile_id]   # a mention of the podcast, as a person
    http_mock.get(note_id).respond(json=note)

    try:
        get_resolve_object(None, {'q': note_id}, user_id=1, recursive=True)
    except Exception:
        pass

    assert Post.query.filter_by(community_id=podcast_community_for(world.podcast).id).count() == 0


def test_the_api_resolves_a_persons_note_into_microblogs_as_the_inbox_does(world, http_mock):
    note_id = f'https://{PEER}/@alice/posts/12'
    http_mock.get(note_id).respond(json=create(world.alice, note_id)['object'])

    post = get_resolve_object(None, {'q': note_id}, user_id=1, recursive=True)

    assert isinstance(post, Post)
    assert post.community.name == 'microblogs'
    assert post.user_id == world.alice.id


def test_the_api_does_not_put_a_reply_whose_parent_cannot_be_fetched_into_microblogs(world, http_mock):
    note_id = f'https://{PEER}/@alice/posts/13'
    parent = f'https://{PEER}/@alice/posts/gone'
    http_mock.get(note_id).respond(json=create(world.alice, note_id, in_reply_to=parent)['object'])
    http_mock.get(parent).respond(404)

    with pytest.raises(Exception, match='No object found'):
        get_resolve_object(None, {'q': note_id}, user_id=1, recursive=True)

    assert Post.query.count() == 0 and PostReply.query.count() == 0


@pytest.mark.parametrize('object_type', ['Collection', 'OrderedCollection', 'Tombstone', 'Offer', 'Relationship'])
def test_the_api_does_not_file_an_object_the_inbox_would_not_into_microblogs(world, http_mock, object_type):
    note_id = f'https://{PEER}/@alice/collections/1'
    obj = {'id': note_id, 'type': object_type, 'name': 'x', 'content': '<p>x</p>', 'published': '2026-10-28T00:00:00Z',
           'attributedTo': world.alice.ap_profile_id, 'to': [PUBLIC], 'cc': []}
    http_mock.get(note_id).respond(json=obj)

    with pytest.raises(Exception, match='No object found'):
        get_resolve_object(None, {'q': note_id}, user_id=1, recursive=True)

    assert Post.query.count() == 0


@pytest.mark.parametrize('restriction', ['restricted_to_mods', 'private'])
def test_a_podcast_posts_its_episode_into_its_restricted_community(world, restriction):
    setattr(podcast_community_for(world.podcast), restriction, True)
    db.session.commit()

    process_new_content(world.podcast, None, False, create(world.podcast, f'https://{PEER}/n/20'), False)

    assert Post.query.one().community_id == podcast_community_for(world.podcast).id


@pytest.mark.parametrize('restriction', ['restricted_to_mods', 'private'])
def test_someone_else_stays_out_of_a_restricted_podcast_community(world, restriction):
    community = podcast_community_for(world.podcast)
    setattr(community, restriction, True)
    db.session.commit()

    process_new_content(world.alice, community, False, create(world.alice, f'https://{PEER}/n/21'), False)

    assert Post.query.count() == 0


def test_an_update_to_an_episode_keeps_it_in_the_podcast_community(world):
    note_id = f'https://{PEER}/n/22'
    process_new_content(world.podcast, None, False, create(world.podcast, note_id), False)
    update = create(world.podcast, note_id, content='<p>edited episode</p>')
    update['type'], update['id'] = 'Update', f'{note_id}/update'

    process_new_content(world.podcast, None, False, update, False)

    post = Post.query.one()
    assert post.community_id == podcast_community_for(world.podcast).id
    assert 'edited episode' in post.body_html


def test_a_podcast_banned_from_its_own_community_is_refused(world):
    community = podcast_community_for(world.podcast)
    community.restricted_to_mods = True
    db.session.commit()
    ban_user_from_community(world.podcast, community)

    process_new_content(world.podcast, None, False, create(world.podcast, f'https://{PEER}/n/23'), False)

    assert Post.query.count() == 0


def test_a_podcast_banned_from_its_communitys_instance_is_refused(world):
    community = podcast_community_for(world.podcast)
    make_instance_ban(world.podcast, community.instance)

    process_new_content(world.podcast, None, False, create(world.podcast, f'https://{PEER}/n/24'), False)

    assert Post.query.count() == 0
