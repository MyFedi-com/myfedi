"""`flask populate_community_search` (app/cli.py), run by entrypoint.sh at each start: it turns lemmyverse's community
list into the two lists the add-communities screens offer (the communities with enough posts and active users that no
filter refuses, and the SFW ones among them) and saves the disposable-email domain list.

The lists are written under `app/static/tmp` of the working directory, which the `search` fixture moves to a
scratch one.
"""
import json
from unittest.mock import Mock

import pytest

from app import cli, db
from app.models import BannedInstances


def entry(name, host, *, posts=500, active=40, nsfw=False):
    """One community, with the fields the command reads from data.lemmyverse.net's community.full.json."""
    return {'baseurl': host, 'url': f'https://{host}/c/{name}', 'name': name, 'nsfw': nsfw,
            'counts': {'posts': posts, 'users_active_week': active}}


@pytest.fixture
def search(app, db_session, monkeypatch, tmp_path):
    """(serve, out): `serve` sets the two answers the command will fetch, and `out` is the directory it writes to."""
    monkeypatch.chdir(tmp_path)  # the command writes under the working directory
    fetched = []

    def serve(communities, domains=Mock(status_code=200, content=b'mailinator.example\ntrash.example\n')):
        answers = [Mock(status_code=200, json=Mock(return_value=communities)), domains]

        def get_request(url, **kwargs):
            fetched.append(url)
            return answers.pop(0)
        monkeypatch.setattr('app.cli.get_request', get_request)
    cli.register(app)
    return serve, tmp_path / 'app' / 'static' / 'tmp'


def run(app):
    result = app.test_cli_runner().invoke(args=['populate_community_search'])
    assert result.exception is None, result.exception
    return result


def test_active_communities_are_listed_and_sfw_ones_listed_twice(app, search):
    serve, out = search
    db.session.add(BannedInstances(domain='banned.example'))
    db.session.commit()
    serve([
        entry('technology', 'lemmy.example'),
        entry('art', 'nsfw.example', nsfw=True),
        entry('quiet', 'lemmy.example', posts=49),  # under 50 posts
        entry('sleepy', 'lemmy.example', active=9),  # under 10 active users this week
        entry('banned', 'banned.example'),
        entry('edge', 'lemmy.example', posts=50, active=10),  # exactly at both limits: kept
    ])

    run(app)

    assert json.loads((out / 'all_communities.json').read_text()) == \
        {'all_communities': ['technology@lemmy.example', 'art@nsfw.example', 'edge@lemmy.example']}
    assert json.loads((out / 'all_sfw_communities.json').read_text()) == \
        {'all_sfw_communities': ['technology@lemmy.example', 'edge@lemmy.example']}
    assert (out / 'disposable_domains.txt').read_text() == 'mailinator.example\ntrash.example\n'


def test_a_community_with_a_bad_name_is_left_out(app, search, monkeypatch):
    serve, out = search
    monkeypatch.setattr('app.cli.is_bad_name', lambda name: name == 'slurs')
    serve([entry('slurs', 'lemmy.example'), entry('fine', 'lemmy.example')])

    run(app)

    assert json.loads((out / 'all_communities.json').read_text())['all_communities'] == ['fine@lemmy.example']


def test_a_failed_disposable_domains_fetch_keeps_the_old_list(app, search):
    serve, out = search
    out.mkdir(parents=True)
    (out / 'disposable_domains.txt').write_text('old.example\n')
    serve([], domains=Mock(status_code=503))

    run(app)

    assert (out / 'disposable_domains.txt').read_text() == 'old.example\n'
    assert json.loads((out / 'all_communities.json').read_text()) == {'all_communities': []}


def test_a_list_that_cannot_be_fetched_leaves_the_old_files_and_the_other_list_is_still_got(app, search, monkeypatch):
    _serve, out = search
    out.mkdir(parents=True)
    (out / 'all_communities.json').write_text('old')
    (out / 'disposable_domains.txt').write_text('old.example\n')
    tried = []

    def unreachable(url, **kwargs):
        tried.append(url)
        raise OSError('no route')
    monkeypatch.setattr('app.cli.get_request', unreachable)

    result = run(app)

    assert len(tried) == 2
    assert 'Could not get lemmyverse data: no route' in result.output
    assert 'Could not get disposable email domain list: no route' in result.output
    assert (out / 'all_communities.json').read_text() == 'old'
    assert (out / 'disposable_domains.txt').read_text() == 'old.example\n'
