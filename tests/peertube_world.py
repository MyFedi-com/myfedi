"""A world for PeerTube API tests: a local person with the local client's token, a video's author, a readable video in a
community, and a client to call with that token."""
import uuid

from app import db
from app.constants import POST_TYPE_VIDEO
from app.oauth_server import tokens
from app.shared.media import with_media
from tests.factories import make_community, make_post, make_user


def a_video(app, community, author, title='A video'):
    """A local video post whose media is ready to serve."""
    server = app.config['SERVER_URL']
    post = make_post(community, author, ap_id=f'{server}/post/ptw{uuid.uuid4().hex[:8]}', title=title)
    post.type = POST_TYPE_VIDEO
    post.url = f'{server}/static/media/posts/ab/cd/abcd{uuid.uuid4().hex[:11]}.mp4'
    with_media(post, status='ready', uuid=str(uuid.uuid4()), mime='video/mp4', bytes=1, duration_s=3, width=640,
               height=360, fps=30, codec='h264')
    db.session.commit()
    return post


def token_for(person) -> dict:
    local, _secret = tokens.local_client()
    access, _refresh = tokens.issue_token(local, person, tokens.LOCAL_CLIENT_SCOPE)
    return {'Authorization': f'Bearer {access}'}


def build(app, prefix: str) -> dict:
    """The world; `prefix` keeps its names apart from another's."""
    person = make_user(None, f'{prefix}me', local=True, with_keys=True)
    author = make_user(None, f'{prefix}author', local=True, with_keys=True)
    community = make_community(prefix)
    community.show_all = True
    db.session.commit()
    post = a_video(app, community, author)
    return {'person': person, 'author': author, 'community': community, 'post': post, 'client': app.test_client(),
            'headers': token_for(person)}


def call(world, method, path, headers=True, **kwargs):
    """A request with the person's token, or with `headers` instead (None: signed out)."""
    chosen = world['headers'] if headers is True else (headers or {})
    return getattr(world['client'], method)(path, headers=chosen, **kwargs)
