"""A scheduled run can reserve at most one host. Manual runs are read-only."""
import contextlib
import json
import logging
import os
import re
import sys
import urllib.request

import oci

from ledger import (Ledger, check, stamp, now, NoRedirect, HISTORY, ACCEPTED, RUNNING,
                    EMPTY, THROTTLE, UNSENT)
from machine import Host

SCHEDULE = '49 1,3,5,7,9,11,13,15,17,19,21,23 * * *'


def allowed(env, cfg):
    event = env['GITHUB_EVENT_NAME']
    check(env['GITHUB_REF'] == 'refs/heads/main' and env['GITHUB_RUN_ATTEMPT'] == '1'
          and env['GITHUB_REPOSITORY_ID'] == str(cfg['project_id'])
          and env['GITHUB_REPOSITORY_OWNER_ID'] == str(cfg['owner_id'])
          and env['GITHUB_ACTOR_ID'] == str(cfg['owner_id'])
          and env['GITHUB_SHA'] == env['REVIEWED'] == cfg['release']
          and re.fullmatch('[a-f0-9]{40}', env['REVIEWED'])
          and env.get('RUNNER_DEBUG') != '1' and env.get('ACTIONS_STEP_DEBUG') != 'true'
          and now() < stamp(cfg['expires']) and cfg['exclusive_free'] is True)
    check(event == 'workflow_dispatch' or (event == 'schedule' and env['SCHEDULE'] == SCHEDULE
          and env['AUTO'] == 'single' and env.get('NOTIFY') in ('private', 'mobile')))
    return event == 'schedule'


def push(kind):
    message = {
        'online': 'A1 서버 가동 확인. 추가 신청을 중단했습니다. 첫 연결 전 서버 지문을 확인하세요.',
        'hold': 'A1 자동 신청이 보류됐습니다. 기존 신청과 계정 상태를 확인하세요. 수동으로 반복하지 마세요.'
    }[kind]
    topic = os.environ['PHONE_TOPIC']
    check(re.fullmatch('[a-z2-9]{28}', topic))
    req = urllib.request.Request('https://ntfy.sh/' + topic, method='POST',
        data=message.encode(), headers={'Title':'A1 monitor','Content-Type':'text/plain; charset=utf-8'})
    with urllib.request.build_opener(NoRedirect).open(req,timeout=12) as res:
        data = json.load(res)
        check(res.status == 200 and data['event']=='message' and data['topic']==topic and data['id'])


def notify(ledger, row, text):
    ledger.note(row, text)
    if text in ('online','hold') and os.environ.get('NOTIFY') == 'mobile':
        marker = 'push_' + text
        if not ledger.noted(row, marker):
            push(text)
            ledger.note(row, marker)
    return 'normal'


def observe(journal, host, row, expected):
    if not host.online(expected):
        return notify(journal, row, 'accepted')
    # An independent owner can acknowledge another owner's receipt only.
    if row['user']['id'] == journal.cfg['owner_id'] and row['body'] == ACCEPTED + expected:
        row = journal.record(row, RUNNING + expected, 'open')
    return notify(journal, row, 'online')


def execute(journal, factory, scheduled):
    rows, (mode, key) = journal.inspect()
    if not scheduled:
        # Verify the complete provisioning plan; never reserve or submit manually.
        check(mode not in ('busy',))
        host = factory()
        if mode in ('done', 'check'):
            host.online(key)
        else:
            sid = host.inventory()
            vm = host.plan(sid)
            host.validate(vm, sid)
            check(host.inventory() == sid)
        return 'normal'
    if mode in ('wait', 'busy'):
        return 'normal'
    if mode == 'done':
        if journal.noted(rows[0], 'push_online'):
            return 'normal'
        check(factory().online(key))
        return notify(journal, rows[0], 'online')
    host = factory()
    if mode == 'check':
        return observe(journal, host, rows[0], key)
    check(mode == 'claim')
    row = journal.reserve(rows, key)
    try:
        sid = host.inventory()
        vm = host.plan(sid)
        host.validate(vm, sid)
        check(host.inventory() == sid)
        journal.validate(row, rows, key)
    except Exception as exc:
        # Only this block knows with certainty that launch has not begun.
        slow = isinstance(exc, oci.exceptions.ServiceError) and exc.status == 429
        temporary = isinstance(exc, oci.exceptions.ServiceError) and exc.status in (500, 502, 503, 504)
        if not (slow or temporary):
            raise
        row = journal.record(row, THROTTLE if slow else UNSENT, 'closed')
        return notify(journal, row, 'slow' if slow else 'unsent')
    try:
        expected = host.submit(vm, key)
    except oci.exceptions.ServiceError as exc:
        if (exc.status, exc.code) == (429, 'TooManyRequests'):
            return notify(journal, journal.record(row, THROTTLE, 'closed'), 'slow')
        if ((exc.status, exc.code) == (500, 'InternalError') and
                str(exc.message).strip().lower().rstrip('.') == 'out of host capacity'):
            return notify(journal, journal.record(row, EMPTY, 'closed'), 'empty')
        raise
    row = journal.record(row, ACCEPTED + expected, 'open')
    return observe(journal, host, row, expected)


def run():
    logging.disable(logging.CRITICAL)
    cfg = json.loads(os.environ.pop('PROFILE'))
    scheduled = allowed(os.environ, cfg)
    journal = Ledger(cfg, os.environ.pop('LEDGER_ACCESS'))
    identity = json.loads(os.environ.pop('PRINCIPAL'))
    signing_key = os.environ.pop('SIGNING_KEY')
    try:
        return execute(journal, lambda: Host(cfg, identity, signing_key), scheduled)
    except Exception:
        if scheduled:
            journal.verify_repo()
            row = journal.api(HISTORY)[0]
            if not journal.noted(row,'push_online'):
                notify(journal, row, 'hold')
        raise


if __name__ == '__main__':
    # No provider responses, exception values, deployment details or credentials in logs.
    with open(os.devnull, 'w') as sink, contextlib.redirect_stderr(sink), contextlib.redirect_stdout(sink):
        try:
            outcome = run()
            failed = False
        except BaseException:
            outcome, failed = 'attention', True
    print('Review required.' if failed else 'Check completed.')
    sys.exit(int(failed))
