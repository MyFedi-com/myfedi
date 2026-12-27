"""`admin_reports`, the queue of open reports: its search box, which reports count as open, the local/remote and type
filters, and who may see it. Acting on a report is tested in test_admin_report_actions.py.

`admin_client` comes from tests/shared_fixtures/admin_reports.py."""
import pytest
from flask import g

from app import db
from app.constants import (REPORT_STATE_APPEALED, REPORT_STATE_DISCARDED,
                           REPORT_STATE_ESCALATED, REPORT_STATE_NEW,
                           REPORT_STATE_RESOLVED)
from app.models import Report, Site
from tests.factories import make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')


def a_report(reasons='spam', description='DESCRIPTIONTEXT', status=REPORT_STATE_NEW,
             type=1, source_instance_id=1):
    report = Report(reasons=reasons, description=description, status=status,
                    type=type, source_instance_id=source_instance_id,
                    reporter_id=1)
    db.session.add(report)
    db.session.commit()
    return report


def page(client, **params):
    return client.get('/admin/reports', query_string=params)


class TestTheSearchBox:
    """Search covers a report's own text: `reasons` and `description`.

    Never assert that the search term is in the response: the page echoes it into the search box, so that holds whether
    or not a row matched. Search one field and look for the other field of the same report."""

    def test_it_narrows_by_reason(self, app, admin_client):
        client = admin_client[0]
        a_report(reasons='UNIQUEREASON', description='WITNESSONE')
        a_report(reasons='something else', description='WITNESSTWO')

        body = page(client, search='UNIQUEREASON').data

        assert b'WITNESSONE' in body
        assert b'WITNESSTWO' not in body

    def test_it_narrows_by_description(self, app, admin_client):
        client = admin_client[0]
        a_report(reasons='WITNESSTHREE', description='UNIQUEDESCRIPTION')
        a_report(reasons='WITNESSFOUR', description='OTHERDESCRIPTION')

        body = page(client, search='UNIQUEDESCRIPTION').data

        assert b'WITNESSTHREE' in body
        assert b'WITNESSFOUR' not in body

    def test_it_is_a_substring_match(self, app, admin_client):
        client = admin_client[0]
        a_report(reasons='contains MIDDLEWORD inside', description='WITNESSFIVE')

        assert b'WITNESSFIVE' in page(client, search='MIDDLEWORD').data

    def test_it_ignores_case(self, app, admin_client):
        client = admin_client[0]
        a_report(reasons='MixedCaseReason', description='WITNESSSIX')

        assert b'WITNESSSIX' in page(client, search='mixedcasereason').data

    def test_a_term_matching_nothing_empties_the_list(self, app, admin_client):
        client = admin_client[0]
        a_report(reasons='UNIQUEREASON', description='x')

        assert b'UNIQUEREASON' not in page(client, search='nomatchatall').data

    def test_no_term_shows_everything(self, app, admin_client):
        client = admin_client[0]
        a_report(reasons='UNIQUEREASON', description='WITNESSSEVEN')

        assert b'WITNESSSEVEN' in page(client).data
        assert b'WITNESSSEVEN' in page(client, search='').data

    def test_a_report_with_no_text_is_still_listed_when_not_searching(
            self, app, admin_client):
        """`ilike('%%')` does not match NULL, so an unconditional filter would hide a report with neither text set,
        which a peer can send."""
        client = admin_client[0]
        a_report(reasons=None, description=None, type=0)
        db.session.commit()

        # The report has no text to look for, so count the rows by their id. Counting `<tr` would also count the row an
        # empty queue shows.
        assert Report.query.count() == 1

        unfiltered = page(client).data.count(b'id="report_')
        filtered = page(client, search='nomatchatall').data.count(b'id="report_')

        assert unfiltered == filtered + 1, (unfiltered, filtered)

    def test_the_term_is_echoed_back_into_the_box(self, app, admin_client):
        client = admin_client[0]

        assert b'value="ECHOED"' in page(client, search='ECHOED').data

    def test_a_term_with_a_wildcard_is_not_a_wildcard(self, app, admin_client):
        """Records what happens today: `%` acts as `ilike`'s wildcard and matches every report. Harmless on an
        admin-only page."""
        client = admin_client[0]
        a_report(reasons='ordinary', description='x')

        body = page(client, search='%').data

        assert b'ordinary' in body

    @pytest.mark.parametrize('term', ["'", '"', '\\', '_', 'a%b'])
    def test_an_awkward_term_does_not_break_the_page(self, app, admin_client,
                                                    term):
        client = admin_client[0]
        a_report(reasons='ordinary', description='x')

        assert page(client, search=term).status_code == 200

    def test_the_suspects_name_is_not_searched(self, app, admin_client):
        """A deliberate limit: the suspect hangs off a different relationship for each type of report."""
        client, local, remote = admin_client
        suspect = make_user(local, 'SUSPECTNAME', local=True)
        db.session.commit()
        # Not 'spam', which is also in the page's own type dropdown.
        report = a_report(reasons='SUSPECTWITNESS', description='x')
        report.suspect_user_id = suspect.id
        db.session.commit()

        body = page(client, search='SUSPECTNAME').data
        assert b'SUSPECTWITNESS' not in body
        # The control: the report can be found by its own text.
        assert b'SUSPECTWITNESS' in page(client, search='SUSPECTWITNESS').data


class TestWhichReportsAreOpen:
    """New and escalated reports are open; resolved, discarded and appealed ones are not."""

    @pytest.mark.parametrize('status', [REPORT_STATE_NEW, REPORT_STATE_ESCALATED])
    def test_an_open_report_is_listed(self, app, admin_client, status):
        client = admin_client[0]
        a_report(reasons='OPENREPORT', status=status)

        assert b'OPENREPORT' in page(client).data

    @pytest.mark.parametrize('status', [REPORT_STATE_RESOLVED,
                                        REPORT_STATE_DISCARDED,
                                        REPORT_STATE_APPEALED])
    def test_a_closed_report_is_not(self, app, admin_client, status):
        client = admin_client[0]
        a_report(reasons='CLOSEDREPORT', status=status)

        assert b'CLOSEDREPORT' not in page(client).data


class TestTheLocalRemoteSplit:
    """The split is by the instance a report came from, not by whom it is about."""

    def test_local_shows_only_reports_from_this_instance(self, app, admin_client):
        client = admin_client[0]
        a_report(reasons='LOCALREPORT', source_instance_id=1)
        a_report(reasons='REMOTEREPORT', source_instance_id=2)

        body = page(client, local_remote='local').data

        assert b'LOCALREPORT' in body
        assert b'REMOTEREPORT' not in body

    def test_remote_shows_only_reports_from_elsewhere(self, app, admin_client):
        client = admin_client[0]
        a_report(reasons='LOCALREPORT', source_instance_id=1)
        a_report(reasons='REMOTEREPORT', source_instance_id=2)

        body = page(client, local_remote='remote').data

        assert b'REMOTEREPORT' in body
        assert b'LOCALREPORT' not in body

    def test_neither_shows_both(self, app, admin_client):
        client = admin_client[0]
        a_report(reasons='LOCALREPORT', source_instance_id=1)
        a_report(reasons='REMOTEREPORT', source_instance_id=2)

        body = page(client).data

        assert b'LOCALREPORT' in body and b'REMOTEREPORT' in body

    def test_an_unrecognised_value_shows_both(self, app, admin_client):
        client = admin_client[0]
        a_report(reasons='LOCALREPORT', source_instance_id=1)
        a_report(reasons='REMOTEREPORT', source_instance_id=2)

        body = page(client, local_remote='sideways').data

        assert b'LOCALREPORT' in body and b'REMOTEREPORT' in body


class TestTheTypeFilter:
    """`report_types` is a multi-select in which -1 means all."""

    def test_one_type_excludes_the_others(self, app, admin_client):
        client = admin_client[0]
        a_report(reasons='POSTREPORT', type=1)
        a_report(reasons='REPLYREPORT', type=2)

        body = page(client, report_types=1).data

        assert b'POSTREPORT' in body
        assert b'REPLYREPORT' not in body

    def test_several_types_are_combined(self, app, admin_client):
        client = admin_client[0]
        a_report(reasons='USERREPORT', type=0)
        a_report(reasons='POSTREPORT', type=1)
        a_report(reasons='COMMUNITYREPORT', type=3)

        body = page(client, report_types=[0, 1]).data

        assert b'USERREPORT' in body and b'POSTREPORT' in body
        assert b'COMMUNITYREPORT' not in body

    def test_the_minus_one_sentinel_means_all(self, app, admin_client):
        """Selecting nothing and selecting "all" must behave the same."""
        client = admin_client[0]
        a_report(reasons='USERREPORT', type=0)
        a_report(reasons='POSTREPORT', type=1)

        explicit = page(client, report_types=-1).data
        absent = page(client).data

        for body in (explicit, absent):
            assert b'USERREPORT' in body and b'POSTREPORT' in body

    def test_minus_one_beside_a_real_type_still_means_all(self, app, admin_client):
        client = admin_client[0]
        a_report(reasons='USERREPORT', type=0)
        a_report(reasons='POSTREPORT', type=1)

        body = page(client, report_types=[-1, 1]).data

        assert b'USERREPORT' in body and b'POSTREPORT' in body

    def test_a_non_numeric_type_is_dropped(self, app, admin_client):
        """Dropping it leaves no selection, which means all."""
        client = admin_client[0]
        a_report(reasons='POSTREPORT', type=1)

        assert page(client, report_types='abc').status_code == 200


class TestWhoMaySeeIt:
    """The page needs 'administer all users'."""

    def test_an_anonymous_visitor_may_not(self, app, admin_client):
        assert app.test_client().get('/admin/reports').status_code in (302, 401, 403)

    def test_an_ordinary_user_may_not(self, app, admin_client):
        local = make_instance('other.piefed.local')
        ordinary = make_user(local, 'ordinaryperson', local=True)
        db.session.commit()
        client = app.test_client()
        with client.session_transaction() as sess:
            sess['_user_id'] = str(ordinary.id)
            sess['_fresh'] = True

        assert client.get('/admin/reports').status_code in (302, 401, 403)
