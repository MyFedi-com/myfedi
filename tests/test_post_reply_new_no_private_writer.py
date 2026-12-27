"""`new_reply()` no longer writes `PostReply.private`, the old followers-only marker; it stores the object's visibility
instead (tests/test_models_post_reply_new.py). The column itself remains.
"""
import inspect

from app.models import PostReply
from app.shared.new_content import new_reply


def test_new_no_longer_writes_private():
    source = inspect.getsource(new_reply)
    assert 'private=private' not in source
    assert "endswith('/followers')" not in source
