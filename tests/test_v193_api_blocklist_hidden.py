"""v1.9.3's blocklists in the alpha API on a site with a local-only domain. Asked for by `name@domain` from another
domain, a list owned by an onion account answers as one nobody holds.
"""
import pytest

from tests.test_blocklist_hidden_owner import lists  # noqa: F401 (a fixture)
from tests.test_onion_hidden_on_clearnet import api
from tests.test_per_domain_ap_routes import onion_proxy  # noqa: F401 (an autouse fixture)
from tests.two_domains import FIRST

pytestmark = pytest.mark.usefixtures('site')


def test_an_onion_accounts_blocklist_by_name_answers_as_a_name_nobody_holds(app, lists, monkeypatch):  # noqa: F811
    monkeypatch.setitem(app.config, 'ENABLE_ALPHA_API', 'true')
    found = api(app, f'/api/alpha/blocklist?name=onionlist@{FIRST}', lists.first_bob)
    absent = api(app, f'/api/alpha/blocklist?name=nosuchlist@{FIRST}', lists.first_bob)
    assert (found.status_code, found.get_json()) == (absent.status_code, absent.get_json())
    assert found.get_json()['message'] == 'blocklist_not_found'
    shown = api(app, f'/api/alpha/blocklist?name=%25firstlist@{FIRST}', lists.first_bob)
    assert shown.status_code == 200, shown.get_data(as_text=True)
    assert shown.get_json()['id'] == lists.first_list.id
