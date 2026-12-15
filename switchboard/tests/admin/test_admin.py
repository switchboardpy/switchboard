"""
switchboard.tests.admin.test_admin
~~~~~~~~~~~~~~~

:copyright: (c) 2015 Kyle Adams.
:license: Apache License 2.0, see LICENSE for more details.
"""

import io
import json
import sys
from unittest.mock import patch
from urllib.parse import urlencode

import pytest

import switchboard.builtins  # noqa: F401 registers the builtin condition sets
from switchboard.admin import app
from switchboard.helpers import MockCollection
from switchboard.models import Switch, DISABLED
from switchboard.settings import settings

XHR = {'X-Requested-With': 'XMLHttpRequest'}


def call(method, path, headers=None, form=None, host='switchboard.example.com'):
    body = urlencode(form or {}).encode()
    environ = {
        'REQUEST_METHOD': method,
        'PATH_INFO': path,
        'QUERY_STRING': '',
        'SERVER_NAME': 'localhost',
        'SERVER_PORT': '80',
        'HTTP_HOST': host,
        'CONTENT_TYPE': 'application/x-www-form-urlencoded',
        'CONTENT_LENGTH': str(len(body)),
        'wsgi.input': io.BytesIO(body),
        'wsgi.errors': sys.stderr,
        'wsgi.url_scheme': 'https',
    }
    for name, value in (headers or {}).items():
        environ['HTTP_' + name.upper().replace('-', '_')] = value
    captured = {}

    def start_response(status, response_headers, exc_info=None):
        captured['status'] = int(status.split()[0])
        captured['headers'] = dict(response_headers)

    captured['body'] = b''.join(app(environ, start_response)).decode()
    return captured


@pytest.fixture(autouse=True)
def switches():
    with patch.object(Switch, 'c', MockCollection()):
        Switch.create(key='foo', status=DISABLED)
        yield


def status_post(headers):
    return call('POST', '/status', headers=headers, form={'key': 'foo', 'status': '3'})


def assert_allowed(resp):
    assert resp['status'] == 200
    assert json.loads(resp['body'])['success'] is True


@pytest.mark.parametrize('headers', [
    {'Sec-Fetch-Site': 'same-origin'},
    {'Sec-Fetch-Site': 'none'},
    {'Origin': 'https://switchboard.example.com'},
    {},
])
def test_post_allowed(headers):
    assert_allowed(status_post({**XHR, **headers}))
    assert Switch.get(key='foo').status == 3


@pytest.mark.parametrize('headers', [
    {'Sec-Fetch-Site': 'cross-site', 'Origin': 'https://evil.example.org'},
    {'Sec-Fetch-Site': 'same-site', 'Origin': 'https://other.example.com'},
    {'Origin': 'https://evil.example.org'},
    {'Origin': 'null'},
])
def test_post_cross_origin_blocked(headers):
    resp = status_post({**XHR, **headers})
    assert resp['status'] == 403
    assert Switch.get(key='foo').status == DISABLED


def test_post_without_xhr_header_blocked():
    resp = status_post({'Sec-Fetch-Site': 'same-origin'})
    assert resp['status'] == 403
    assert Switch.get(key='foo').status == DISABLED


@pytest.mark.parametrize('trusted', [
    ['https://admin.example.net'],
    'https://admin.example.net/, https://other.example.net',
])
def test_post_trusted_origin_allowed(trusted):
    with patch.object(settings, 'SWITCHBOARD_ADMIN_TRUSTED_ORIGINS', trusted, create=True):
        resp = status_post({**XHR, 'Sec-Fetch-Site': 'cross-site', 'Origin': 'https://admin.example.net'})
    assert_allowed(resp)


def test_get_not_checked():
    resp = call('GET', '/', headers={'Sec-Fetch-Site': 'cross-site'})
    assert resp['status'] == 200


@pytest.mark.parametrize('method, path, headers', [
    ('GET', '/', {}),
    ('POST', '/status', {'Origin': 'https://evil.example.org'}),
])
def test_security_headers(method, path, headers):
    resp = call(method, path, headers=headers)
    assert resp['headers']['X-Frame-Options'] == 'DENY'
    assert resp['headers']['Content-Security-Policy'] == "frame-ancestors 'none'"
    assert resp['headers']['X-Content-Type-Options'] == 'nosniff'


def test_index_escapes_switch_fields():
    Switch.create(key='k"<x>', label='<b>L</b> & co', description='say "hi" <img src=x onerror=alert(1)>')
    body = call('GET', '/')['body']
    assert '<img src=x' not in body
    assert '<b>L</b>' not in body
    assert 'data-switch-key="k&#34;&lt;x&gt;"' in body
    assert 'data-switch-description="say &#34;hi&#34; &lt;img src=x onerror=alert(1)&gt;"' in body
    assert '&lt;b&gt;L&lt;/b&gt; &amp; co <small class="command micro">(k&#34;&lt;x&gt;)</small>' in body


def test_index_keeps_condition_field_markup():
    body = call('GET', '/')['body']
    assert '<input type="text"' in body


QS_SET = 'switchboard.builtins.QueryStringConditionSet'


def api_post(path, **form):
    resp = call('POST', path, headers={**XHR, 'Sec-Fetch-Site': 'same-origin'}, form=form)
    assert resp['status'] == 200
    return json.loads(resp['body'])


def api_error(path, **form):
    data = api_post(path, **form)
    assert data['success'] is False
    return data['data']


@pytest.mark.parametrize('path, form', [
    ('/update', {'curkey': 'nope', 'key': 'nope'}),
    ('/status', {'key': 'nope', 'status': '3'}),
    ('/delete', {'key': 'nope'}),
    ('/add_condition', {'key': 'nope', 'id': QS_SET, 'field': 'regex', 'regex': 'a'}),
    ('/remove_condition', {'key': 'nope', 'id': QS_SET, 'field': 'regex', 'value': 'a'}),
])
def test_missing_switch(path, form):
    assert api_error(path, **form) == 'Switch with key nope cannot be found'
    assert Switch.get(key='nope') is None


def test_history_missing_switch():
    resp = call('GET', '/history')
    assert json.loads(resp['body']) == {'success': False, 'data': 'Switch with key  cannot be found'}


def test_update_empty_key():
    assert api_error('/update', curkey='foo', key='') == 'Key cannot be empty'


def test_update_rename_onto_existing_key():
    Switch.create(key='bar')
    assert api_error('/update', curkey='foo', key='bar') == 'Switch with key bar already exists'
    assert len(Switch.find(key='bar')) == 1
    assert Switch.get(key='foo')


def test_update_rename():
    assert api_post('/update', curkey='foo', key='baz', label='Baz')['success'] is True
    assert Switch.get(key='foo') is None
    assert Switch.get(key='baz').label == 'Baz'


@pytest.mark.parametrize('form, error', [
    ({'id': 'nope', 'field': 'regex', 'regex': 'a'}, 'Unknown condition set nope'),
    ({'id': QS_SET, 'field': 'nope', 'regex': 'a'}, f'Unknown condition {QS_SET}.nope'),
    ({'id': QS_SET, 'field': 'regex', 'regex': 'a', 'exclude': 'x'}, 'Exclude must be 0 or 1'),
    ({'id': QS_SET, 'field': 'regex', 'regex': ''}, 'Condition value cannot be empty'),
])
def test_add_condition_invalid(form, error):
    assert api_error('/add_condition', key='foo', **form) == error


def test_add_condition_invalid_regex():
    error = api_error('/add_condition', key='foo', id=QS_SET, field='regex', regex='foo(')
    assert error.startswith('Invalid regular expression')
    assert Switch.get(key='foo').value == {}


def test_add_and_remove_condition():
    data = api_post('/add_condition', key='foo', id=QS_SET, field='regex', regex='^a')
    assert data['success'] is True
    assert Switch.get(key='foo').value == {'querystring': {'regex': [['i', '^a']]}}
    data = api_post('/remove_condition', key='foo', id=QS_SET, field='regex', value='^a')
    assert data['success'] is True
    assert Switch.get(key='foo').value == {}
