"""Every documented alpha API route refuses while the API is off, and for all but six the gate is what refuses it. The
Lemmy V3 placeholders are not gated and are left out.

test_api_routes_gate.py sends empty bodies, so schema validation refuses many routes before `enable_api()` runs. This
sweep builds a minimal valid payload from the marshmallow schemas flask-smorest recorded on each route, so the request
gets past validation. A route with no gate is then caught by name.
"""
from datetime import date, datetime

import pytest
from flask import current_app, g
from marshmallow import fields as ma_fields
from marshmallow.validate import Length, OneOf, Range

from app import db
from app.models import Site

GATE = 'alpha api is not enabled'


@pytest.fixture
def env(app, api_baseline):
    """A client, with the API left off."""
    from types import SimpleNamespace

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    return SimpleNamespace(client=app.test_client(), app=app,
                           baseline=api_baseline)


def a_value(field):
    """A value that `field` accepts, by its validators and then its type."""
    validators = getattr(field, 'validate', None) or []
    if not isinstance(validators, (list, tuple, set)):
        validators = [validators]   # a single validator is not a list
    for validator in validators:
        if isinstance(validator, OneOf):
            return list(validator.choices)[0]
        if isinstance(validator, Range) and validator.min is not None:
            return validator.min
        if isinstance(validator, Length) and validator.min:
            return 'x' * validator.min
    if isinstance(field, ma_fields.Boolean):
        return True
    if isinstance(field, ma_fields.Integer):
        return 1
    if isinstance(field, (ma_fields.Float, ma_fields.Decimal)):
        return 1
    if isinstance(field, ma_fields.List):
        return []
    if isinstance(field, ma_fields.Nested):
        return minimal_payload(field.nested if not callable(field.nested)
                               else field.nested())
    if isinstance(field, ma_fields.Date):   # before DateTime, its base class: a date takes no time of day
        return date(2026, 1, 1).isoformat()
    if isinstance(field, ma_fields.DateTime):
        return datetime(2026, 1, 1).isoformat()
    if isinstance(field, ma_fields.Dict):
        return {}
    return 'x'


# Schemas whose `validates_schema` wants one of several optional fields, and the one to send. Without it `{}` is
# refused before the gate is reached.
ONE_OF_OPTIONAL = {'ActivityAlertRequest': 'post_id'}


def minimal_payload(schema, one_of: bool = True):
    """Every required field on `schema` and nothing else, except the optional field ONE_OF_OPTIONAL names for it. Pass
    `one_of=False` when the caller sends one of those itself.
    """
    instance = schema() if isinstance(schema, type) else schema
    payload = {}
    for name, field in instance.fields.items():
        if field.required or (one_of and ONE_OF_OPTIONAL.get(type(instance).__name__) == name):
            payload[field.data_key or name] = a_value(field)
    return payload


def documented_routes(app):
    """Each flask-smorest route under /api/alpha, with the schemas it takes."""
    rows = []
    for rule in app.url_map.iter_rules():
        path = str(rule)
        if not path.startswith('/api/alpha'):
            continue
        if rule.endpoint.split('.')[0] == 'api_alpha':
            continue  # a Lemmy V3 placeholder, deliberately ungated
        if '<' in path:
            continue            # none of the gated routes take a path segment
        view = app.view_functions[rule.endpoint]
        arguments = (getattr(view, '_apidoc', None) or {}).get('arguments', {})
        parameters = arguments.get('parameters') or []
        for method in sorted(rule.methods - {'HEAD', 'OPTIONS'}):
            rows.append((method, path, parameters))
    return rows


def send(client, method, path, parameters):
    """Send the smallest valid request that `documented_routes` says this route takes."""
    query = {}
    body = {}
    for parameter in parameters:
        if not isinstance(parameter, dict) or 'schema' not in parameter:
            continue
        payload = minimal_payload(parameter['schema'])
        if parameter.get('in') == 'query':
            query.update(payload)
        else:
            body.update(payload)
    return client.open(path, method=method, query_string=query, json=body)


class TestEveryRouteRefusesWhenTheApiIsOff:
    """The sweep, with the API off and then on."""
    def test_each_one_says_so_by_name(self, env):
        """A route that validation refuses is counted, not ignored: this sweep says nothing about it."""
        refused, unreached, answered = [], [], []
        for method, path, parameters in documented_routes(env.app):
            response = send(env.client, method, path, parameters)
            body = response.get_json(silent=True) or {}
            if response.status_code < 400:
                answered.append(f'{method} {path} -> {response.status_code}')
            elif body.get('message') == GATE:
                refused.append(f'{method} {path}')
            else:
                unreached.append(f'{method} {path} -> {response.status_code}')
        assert answered == []
        assert len(refused) > 110, f'only {len(refused)} reached the gate'
        # Six are refused before the gate: the three uploads, which want a multipart file; two GETs whose made-up id
        # has to name a row; and POST /post/scheduled, whose made-up date is not in the future.
        assert len(unreached) == 6, unreached

    # Left out with the API on. It is swept with the API off above, and has its own tests in test_api_post_list2.py.
    NOISY = {'/api/alpha/post/list2'}

    def test_and_none_of_them_says_so_when_it_is_on(self, env, monkeypatch):
        monkeypatch.setitem(current_app.config, 'ENABLE_ALPHA_API', 'true')
        still_refusing = []
        for method, path, parameters in documented_routes(env.app):
            if path in self.NOISY:
                continue
            response = send(env.client, method, path, parameters)
            body = response.get_json(silent=True) or {}
            if body.get('message') == GATE:
                still_refusing.append(f'{method} {path}')
        assert still_refusing == []


class TestTheSweepItself:
    """The payload builder: a wrong payload would leave the sweep with routes it never reaches."""
    def test_it_covers_more_than_ninety_routes(self, env):
        assert len(documented_routes(env.app)) > 90

    def test_a_payload_is_built_for_the_fields_that_need_one(self, env):
        from app.api.alpha.schema import FollowCommunityRequest
        payload = minimal_payload(FollowCommunityRequest)
        assert payload
        assert all(value is not None for value in payload.values())

    def test_a_schema_with_no_required_fields_builds_nothing(self, env):
        from marshmallow import Schema

        class Nothing(Schema):
            optional = ma_fields.String()

        assert minimal_payload(Nothing) == {}

    def test_each_kind_of_field_gets_something_it_accepts(self, env):
        assert a_value(ma_fields.Integer()) == 1
        assert a_value(ma_fields.Boolean()) is True
        assert a_value(ma_fields.List(ma_fields.Integer())) == []
        assert a_value(ma_fields.Dict()) == {}
        assert a_value(ma_fields.String()) == 'x'
        assert a_value(ma_fields.Float()) == 1
        assert 'T' in a_value(ma_fields.DateTime())
        assert a_value(ma_fields.Date()) == '2026-01-01'   # a Date is a DateTime subclass, and refuses a time

    def test_a_schema_that_wants_one_of_several_optional_fields_gets_one(self, env):
        from app.api.alpha.schema import ActivityAlertRequest
        payload = minimal_payload(ActivityAlertRequest)
        assert payload == {'post_id': 1}
        assert ActivityAlertRequest().validate(payload) == {}

    def test_the_filter_schemas_payload_passes_validation(self, env):
        from app.api.alpha.schema import AddFilterRequest
        assert AddFilterRequest().validate(minimal_payload(AddFilterRequest)) == {}

    def test_a_field_that_only_accepts_certain_values(self, env):
        field = ma_fields.String(validate=OneOf(['New', 'Old']))
        assert a_value(field) == 'New'

    def test_a_field_with_a_minimum(self, env):
        assert a_value(ma_fields.Integer(validate=Range(min=5))) == 5
        assert a_value(ma_fields.String(validate=Length(min=3))) == 'xxx'
