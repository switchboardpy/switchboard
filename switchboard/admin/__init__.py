"""
switchboard.admin
~~~~~~~~~~~~~~~~~~~~~

:copyright: (c) 2015 Kyle Adams.
:license: Apache License 2.0, see LICENSE for more details.
"""

import logging
from operator import attrgetter
from urllib.parse import urlsplit

from bottle import Bottle, request, response, abort, mako_view as view
from webob.exc import HTTPNotFound

from .. import operator, signals
from ..helpers import MockCollection, utcnow
from ..models import Switch
from .utils import (
    json_api,
    SwitchboardException,
    valid_sort_orders
)
from ..settings import settings

log = logging.getLogger(__name__)


app = Bottle()
# Template poke-jiggery; will hopefully give way to config options soon.
import bottle
import os
dir_name = os.path.dirname(os.path.realpath(__file__))
bottle.TEMPLATE_PATH.append(dir_name)

SAFE_METHODS = ('GET', 'HEAD', 'OPTIONS')


def trusted_origins():
    origins = getattr(settings, 'SWITCHBOARD_ADMIN_TRUSTED_ORIGINS', None) or []
    if isinstance(origins, str):
        origins = origins.replace(',', ' ').split()
    return {o.rstrip('/').lower() for o in origins}


def is_cross_origin(req):
    """
    Modern browsers send Sec-Fetch-Site; older ones fall back to comparing Origin with Host.
    Requests with neither header are not from a browser, so can't be a CSRF.
    """
    sec_fetch_site = req.get_header('Sec-Fetch-Site')
    if sec_fetch_site in ('same-origin', 'none'):
        return False
    origin = req.get_header('Origin')
    if origin and origin.rstrip('/').lower() in trusted_origins():
        return False
    if sec_fetch_site:
        return True
    if not origin:
        return False
    return urlsplit(origin).netloc.lower() != req.urlparts.netloc.lower()


@app.hook('before_request')
def csrf_protect():
    if request.method in SAFE_METHODS:
        return
    if request.get_header('X-Requested-With') != 'XMLHttpRequest':
        abort(403, 'Missing X-Requested-With header')
    if is_cross_origin(request):
        abort(403, 'Cross-origin request blocked')


@app.hook('after_request')
def security_headers():
    defaults = {
        'X-Frame-Options': 'DENY',
        'Content-Security-Policy': "frame-ancestors 'none'",
        'X-Content-Type-Options': 'nosniff',
    }
    for name, value in defaults.items():
        if name not in response.headers:
            response.set_header(name, value)


def get_switch(key):
    switch = Switch.get(key=key)
    if not switch:
        raise SwitchboardException("Switch with key %s cannot be found" % key)
    return switch


def get_condition_set(condition_set_id):
    try:
        return operator.get_condition_set_by_id(condition_set_id)
    except KeyError:
        raise SwitchboardException("Unknown condition set %s" % condition_set_id)


def get_condition_field(condition_set_id, field_name):
    try:
        return get_condition_set(condition_set_id).fields[field_name]
    except KeyError:
        raise SwitchboardException("Unknown condition %s.%s" % (condition_set_id, field_name))


@app.get('/')
@view('index')
def index():
    by = request.query.by or '-date_modified'
    if by not in valid_sort_orders():
        raise HTTPNotFound('Invalid sort order.')

    reverse = by.find('-') == 0
    sort_by = by.lstrip('-')

    switches = Switch.all()
    switches.sort(key=attrgetter(sort_by), reverse=reverse)

    messages = []
    if isinstance(Switch.c, MockCollection):
        m = dict(status='warning',
                 message='The datastore is in test mode, possibly due \
                         to an error with the real datastore.')
        messages.append(m)

    return dict(
        switches=[s.to_dict(operator) for s in switches],
        all_conditions=list(operator.get_all_conditions()),
        sorted_by=by,
        messages=messages,
        settings=settings,
    )


@app.post('/add')
@json_api
def add():
    key = request.forms['key']
    label = request.forms.get('label', '')
    description = request.forms.get('description')

    if not key:
        raise SwitchboardException("Key cannot be empty")

    if len(key) > 1000:
        raise SwitchboardException("Key must be less than or equal to 1000"
                                   + " characters in length")

    if len(label) > 1000:
        raise SwitchboardException("Name must be less than or equal to 1000"
                                   + " characters in length")

    if Switch.get(key=key):
        raise SwitchboardException("Switch with key %s already exists"
                                   % key)

    switch = Switch.create(key=key, label=label or None,
                           description=description)

    log.info('Switch %r added (%%s)' % switch.key,
             ', '.join(f'{k}={getattr(switch, k)!r}' for k in
                       sorted(('key', 'label', 'description', ))))

    signals.switch_added.send(switch)
    return switch.to_dict(operator)


@app.post('/update')
@json_api
def update():
    curkey = request.forms['curkey']
    key = request.forms['key']
    label = request.forms.get('label', '')
    description = request.forms.get('description')

    switch = get_switch(curkey)

    if not key:
        raise SwitchboardException("Key cannot be empty")

    if key != curkey and Switch.get(key=key):
        raise SwitchboardException("Switch with key %s already exists"
                                   % key)

    if len(key) > 1000:
        raise SwitchboardException("Key must be less than or equal to 1000"
                                   + " characters in length")

    if len(label) > 1000:
        raise SwitchboardException("Name must be less than or equal to 1000"
                                   + " characters in length")

    values = dict(
        label=label,
        key=key,
        description=description,
    )

    changes = {}
    for k, v in values.items():
        old_value = getattr(switch, k)
        if old_value != v:
            changes[k] = (v, old_value)

    if changes:
        if switch.key != key:
            switch.delete()
            switch.key = key

        switch.label = label
        switch.description = description
        switch.date_modified = utcnow()
        switch.save()

        log.info('Switch %r updated %%s' % switch.key,
                 ', '.join(f'{k}={v[0]!r}->{v[1]!r}' for k, v in
                           sorted(changes.items())))

        signals.switch_updated.send(switch)

    return switch.to_dict(operator)


@app.post('/status')
@json_api  # XXX Not needed?
def status():
    key = request.forms['key']
    status = request.forms['status']
    switch = get_switch(key)

    try:
        status = int(status)
    except ValueError:
        raise SwitchboardException("Status must be integer")

    old_status_label = switch.get_status_display()

    if switch.status != status:
        switch.status = status
        switch.date_modified = utcnow()
        switch.save()

        log.info('Switch %r updated (status=%%s->%%s)' % switch.key,
                 old_status_label, switch.get_status_display())

        signals.switch_status_updated.send(switch)

    return switch.to_dict(operator)


@app.post('/delete')
@json_api
def delete():
    key = request.forms['key']
    get_switch(key)
    switch = Switch.remove(key=key)
    log.info('Switch %r removed' % key)
    signals.switch_deleted.send(switch)
    return {}


@app.post('/add_condition')
@json_api
def add_condition():
    post = request.POST
    key = post.get("key")
    condition_set_id = post.get("id")
    field_name = post.get("field")
    try:
        exclude = int(post.get("exclude") or 0)
    except ValueError:
        raise SwitchboardException("Exclude must be 0 or 1")

    if not all([key, condition_set_id, field_name]):
        raise SwitchboardException("Fields cannot be empty")

    field = get_condition_field(condition_set_id, field_name)
    value = field.validate(post)
    if not value:
        raise SwitchboardException("Condition value cannot be empty")

    get_switch(key)
    switch = operator[key]
    switch.add_condition(condition_set_id, field_name, value,
                         exclude=exclude)

    log.info('Condition added to %r (%r, %s=%r, exclude=%r)',
             switch.key, condition_set_id, field_name, value,
             bool(exclude))

    signals.switch_condition_added.send(switch)

    return switch.to_dict(operator)


@app.post('/remove_condition')
@json_api
def remove_condition():
    post = request.POST
    key = post.get("key")
    condition_set_id = post.get("id")
    field_name = post.get("field")
    value = post.get("value")

    if not all([key, condition_set_id, field_name, value]):
        raise SwitchboardException("Fields cannot be empty")

    get_condition_set(condition_set_id)
    get_switch(key)
    switch = operator[key]
    switch.remove_condition(condition_set_id, field_name, value)

    log.info('Condition removed from {!r} ({!r}, {}={!r})'.format(switch.key,
             condition_set_id, field_name, value))

    signals.switch_condition_removed.send(switch)

    return switch.to_dict(operator)


@app.get('/history')
@json_api
def history():
    key = request.query.key
    return get_switch(key).list_versions()
