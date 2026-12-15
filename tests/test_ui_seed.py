"""The browser checks' seed (tests/ui/seed.py): the pages show the same ages whatever day it runs, or the screenshots
go out of date by themselves."""
from datetime import timedelta

import pytest

import app.models
import tests.ui.seed as ui_seed
from app.clock import utcnow
from app.models import Community, Post, PostReply, User


@pytest.mark.parametrize('days_from_now', [0, 400])
def test_ages_do_not_depend_on_the_day(db_session, monkeypatch, days_from_now):
    def clock():
        return utcnow() + timedelta(days=days_from_now)

    monkeypatch.setattr(ui_seed, 'utcnow', clock)
    monkeypatch.setattr(app.models, 'utcnow', clock)
    ui_seed.seed()
    now = clock()
    members = {user.user_name: user for user in User.query.filter(User.user_name.in_(('founder', 'ana', 'ben')))}
    assert {name: bool(user.created_recently()) for name, user in members.items()} == {
        'founder': False, 'ana': False, 'ben': True}
    assert [(now - members[name].created).days for name in ('founder', 'ana', 'ben')] == [45, 45, 3]
    for model, shown in ((Post, 'posted_at'), (PostReply, 'posted_at'), (Community, 'created_at')):
        rows = model.query.all()
        assert rows
        assert {(now - getattr(row, shown)).days for row in rows} == {3}, model.__name__
    assert (now - members['ana'].timeline_seen_at).days == 2   # after every post: the caught-up divider is first
