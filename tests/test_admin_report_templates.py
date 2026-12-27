"""Every `Report.type` renders on `/admin/reports`.

The queue includes `admin/reports/<type_text>_report.html` for each row, so the template's name comes from data. A type
with no template would raise for the whole page and hide every other open report."""
import pytest
from flask import g

from app import db
from app.constants import (REPORT_TYPE_COMMUNITY, REPORT_TYPE_MESSAGE,
                           REPORT_TYPE_POST, REPORT_TYPE_REPLY, REPORT_TYPE_USER)
from app.models import Report, Site
from tests.factories import make_community, make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')

ALL_TYPES = [REPORT_TYPE_USER, REPORT_TYPE_POST, REPORT_TYPE_REPLY,
             REPORT_TYPE_COMMUNITY, REPORT_TYPE_MESSAGE]


@pytest.fixture
def admin_client(app, db_session):
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    local = make_instance('test.piefed.local')
    admin = make_user(local, 'theadmin', local=True)
    assert admin.id == 1
    db.session.commit()
    g.admin_ids = [admin.id]
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['_user_id'] = str(admin.id)
        sess['_fresh'] = True
    return client


def a_report(rtype, **columns):
    report = Report(reasons='REPORTREASON', description='REPORTDESCRIPTION',
                    status=0, type=rtype, reporter_id=1, source_instance_id=1,
                    **columns)
    db.session.add(report)
    db.session.commit()
    return report


class TestEveryTypeRenders:
    @pytest.mark.parametrize('rtype', ALL_TYPES)
    def test_the_queue_opens(self, app, admin_client, rtype):
        a_report(rtype)

        assert admin_client.get('/admin/reports').status_code == 200

    def test_every_type_at_once(self, app, admin_client):
        for rtype in ALL_TYPES:
            a_report(rtype)

        response = admin_client.get('/admin/reports')

        assert response.status_code == 200
        assert response.data.count(b'REPORTREASON') >= len(ALL_TYPES)

    @pytest.mark.parametrize('rtype', ALL_TYPES)
    def test_the_reason_and_description_are_shown(self, app, admin_client, rtype):
        """A template that rendered but showed nothing would still pass the status check above."""
        a_report(rtype)

        body = admin_client.get('/admin/reports').data

        assert b'REPORTREASON' in body
        assert b'REPORTDESCRIPTION' in body


class TestTheCommunityReportRow:
    """`Report` has no relationship to the community, so the row takes its name from `targets`."""

    def test_it_names_the_community(self, app, admin_client):
        community = make_community('reportedcommunity')
        db.session.commit()
        a_report(REPORT_TYPE_COMMUNITY,
                 suspect_community_id=community.id,
                 targets={'gen': '0', 'suspect_community_id': community.id,
                          'suspect_community_name': community.link(),
                          'reporter_id': 1, 'reporter_user_name': 'theadmin'})

        body = admin_client.get('/admin/reports').data

        assert b'reportedcommunity' in body
        assert b'theadmin' in body

    def test_a_real_report_names_the_community(self, app, admin_client):
        """Goes through `/community/<id>/report`, so it fails if the route and the template disagree about the key
        names, which the hand-built `targets` above would hide."""
        from flask import session as flask_session
        from flask_wtf.csrf import generate_csrf

        community = make_community('realreportedcommunity')
        db.session.commit()
        with app.test_request_context():
            token = generate_csrf()
            raw = flask_session['csrf_token']
        with admin_client.session_transaction() as sess:
            sess['csrf_token'] = raw

        posted = admin_client.post(f'/community/community/{community.id}/report',
                                   data={'csrf_token': token, 'reasons': ['1'],
                                         'description': 'REALDESCRIPTION'})
        assert posted.status_code in (200, 302), posted.data[:300]
        assert Report.query.count() == 1, 'the report was not created'

        body = admin_client.get('/admin/reports').data

        assert b'realreportedcommunity' in body
        assert b'REALDESCRIPTION' in body

    def test_a_row_stored_before_the_name_existed_still_renders(self, app,
                                                                admin_client):
        """Older reports have only the id in their targets. The row shows it as text."""
        community = make_community('oldreportedcommunity')
        db.session.commit()
        a_report(REPORT_TYPE_COMMUNITY,
                 suspect_community_id=community.id,
                 targets={'gen': '0', 'suspect_community_id': community.id,
                          'reporter_id': 1})

        response = admin_client.get('/admin/reports')

        assert response.status_code == 200
        assert str(community.id).encode() in response.data

    def test_a_row_with_no_targets_at_all_still_renders(self, app, admin_client):
        """`targets` is nullable, so the template may only read it where None is harmless."""
        a_report(REPORT_TYPE_COMMUNITY)

        response = admin_client.get('/admin/reports')

        assert response.status_code == 200
        assert b'REPORTREASON' in response.data


class TestTheTypeToTemplateMapping:
    """`type_text()` gives the template's name for each type."""

    def test_every_constant_has_a_template(self):
        """A type added without its template fails here rather than on an admin's first visit."""
        import pathlib

        from app.models import Report as ReportModel

        for rtype in ALL_TYPES:
            name = ReportModel(type=rtype).type_text().lower()
            path = pathlib.Path(f'app/templates/admin/reports/{name}_report.html')
            assert path.exists(), (rtype, name, str(path))

    def test_the_message_type_maps_to_the_conversation_template(self):
        """The names differ but the pairing is right: message reports store `suspect_conversation_id`, which that
        template reads."""
        from app.models import Report as ReportModel

        assert ReportModel(type=REPORT_TYPE_MESSAGE).type_text() == 'Conversation'

    def test_a_report_with_no_type_renders_nothing_rather_than_raising(self):
        """An explicit None is needed: the column's default is 0."""
        from app.models import Report as ReportModel

        assert ReportModel(type=None).type_text() == ''
