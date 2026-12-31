"""public_url() of the four kinds of actor: the address pages link to, which must never run script."""
import pytest

from app.models import Blocklist, Community, Feed, User

ACTORS = [(User, 'user_name', 'u'), (Community, 'name', 'c'), (Feed, 'name', 'f'), (Blocklist, 'machine_name', 'b')]


def actor(model, name, **values):
    """An unsaved remote actor, since a hostile address can no longer be stored."""
    return model(**{name: 'memes'}, ap_id='memes@peer.example', ap_domain='peer.example', **values)


@pytest.mark.parametrize('model, name, path', ACTORS, ids=lambda value: getattr(value, '__name__', None))
class TestPublicUrl:
    @pytest.mark.parametrize('url', ['javascript://peer.example/%0aalert(1)', ' JaVa\tscript:alert(1)', 'data:text/html,x'])
    def test_an_address_that_would_run_script_becomes_our_own_page(self, app, db_session, model, name, path, url):
        assert actor(model, name, ap_public_url=url).public_url() == \
            f"{app.config['SERVER_URL']}/{path}/memes@peer.example"

    def test_a_web_address_is_kept(self, app, db_session, model, name, path):
        url = f'https://peer.example/{path}/Memes'
        assert actor(model, name, ap_public_url=url).public_url() == url

    def test_without_one_it_is_named_on_our_domain(self, app, db_session, model, name, path):
        assert model(**{name: 'memes'}).public_url().endswith(f'/{path}/memes')
