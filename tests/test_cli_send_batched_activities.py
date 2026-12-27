"""`flask send-batched-activities` (app/cli.py), which sends the queued `ActivityBatch` rows of each (instance,
community) pair as Announces of a list of objects.
"""
from app import cli, db
from app.models import ActivityBatch
from tests.factories import make_community, make_instance
from tests.test_actor_profiles import seed_actors


def test_a_flush_sends_at_most_100_objects_per_announce(app, db_session, monkeypatch):
    """The inbound side processes at most 100 objects of an announced list, so a peer would drop the rest."""
    seed_actors()
    peer = make_instance('batch-peer.example', 'piefed')
    peer.inbox = 'https://batch-peer.example/inbox'
    community = make_community(name='books', host='test.piefed.local')
    community.ap_followers_url = 'https://test.piefed.local/c/books/followers'
    db.session.commit()
    for n in range(101):
        db.session.add(ActivityBatch(instance_id=peer.id, community_id=community.id,
                                     payload={'id': f'https://test.piefed.local/activities/like/{n}'}))
    db.session.commit()
    sent = []
    monkeypatch.setattr('app.cli.send_post_request', lambda inbox, body, *args, **kwargs: sent.append((inbox, body)))

    cli.register(app)  # pyfedi.py registers the commands; the test app has none
    result = app.test_cli_runner().invoke(args=['send-batched-activities'])

    assert result.exception is None
    assert [len(body['object']) for inbox, body in sent] == [100, 1]
    assert {inbox for inbox, body in sent} == {'https://batch-peer.example/inbox'}
    assert sent[0][1]['id'] != sent[1][1]['id']
    assert sent[0][1]['object'][0]['id'].endswith('/like/0')
    assert sent[1][1]['object'][0]['id'].endswith('/like/100')
    assert ActivityBatch.query.count() == 0


def test_each_community_of_one_instance_gets_its_own_announce(app, db_session, monkeypatch):
    seed_actors()
    peer = make_instance('batch-peer.example', 'piefed')
    peer.inbox = 'https://batch-peer.example/inbox'
    books, films = make_community(name='books'), make_community(name='films')
    db.session.commit()
    for community in (books, films):
        db.session.add(ActivityBatch(instance_id=peer.id, community_id=community.id,
                                     payload={'id': f'https://test.piefed.local/activities/like/{community.name}'}))
    db.session.commit()
    sent = []
    monkeypatch.setattr('app.cli.send_post_request', lambda inbox, body, *args, **kwargs: sent.append((inbox, body)))

    cli.register(app)
    result = app.test_cli_runner().invoke(args=['send-batched-activities'])

    assert result.exception is None
    assert sorted((inbox, body['actor'], body['object'][0]['id'].rsplit('/', 1)[1]) for inbox, body in sent) == [
        ('https://batch-peer.example/inbox', books.public_url(), 'books'),
        ('https://batch-peer.example/inbox', films.public_url(), 'films')]
    assert ActivityBatch.query.count() == 0
