"""Setting an emoji reaction on a post or comment that has none yet, with no emoji in the form. `emoji_reactions` is a
JSON column that is None until the first reaction, so the partial must not loop over it blindly; it answers empty and
keeps its id for htmx to swap into.
"""
import pytest


pytestmark = pytest.mark.usefixtures('site')


def test_a_post_with_no_reactions_answers_its_empty_reactions(voter):
    client, post, _reply = voter
    response = client.post(f'/post/{post.id}/emoji_set')
    assert response.status_code == 200 and f'id="reactions_{post.id}"' in response.get_data(as_text=True)


def test_a_comment_with_no_reactions_answers_its_empty_reactions(voter):
    client, _post, reply = voter
    response = client.post(f'/comment/{reply.id}/emoji_set')
    assert response.status_code == 200 and f'id="reactions_{reply.id}"' in response.get_data(as_text=True)
