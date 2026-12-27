"""v1.9.3's blocklist form on a multi-domain site. A blocklist is named on the primary domain, so the url rules in
app/blocklist/util.py look for a namesake there. The form also refuses a name that a local feed holds on any domain.
"""
import pytest

from app.blocklist.forms import AddCopyBlocklistForm
from app.blocklist.util import apply_blocklist_url_rules
from tests.factories import make_local_feed
from tests.two_domains import request_on

pytestmark = pytest.mark.usefixtures('site')


class _Field:
    """The parts of a WTForms field that the url rules use."""

    def __init__(self, data):
        self.data, self.errors = data, []


def test_a_sister_domains_feed_name_passes_the_rules_but_not_the_form(app, sites, monkeypatch):
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', False)
    make_local_feed('shopfeed', domain=sites.shop)
    with request_on(app, sites.first):
        assert apply_blocklist_url_rules(_Field('shopfeed')) is True
    with app.test_request_context(method='POST', data={'title': 'T', 'url': 'shopfeed'}):
        form = AddCopyBlocklistForm()
        assert form.validate() is False
        assert [str(e) for e in form.url.errors] == ['This name is in use already.']
    with app.test_request_context(method='POST', data={'title': 'T', 'url': 'freename'}):
        assert AddCopyBlocklistForm().validate() is True
