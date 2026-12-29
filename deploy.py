"""A scheduled run can reserve at most one host. Manual runs are read-only."""
import contextlib
import datetime as dt
import json
import logging
import os
import re
import sys
import time
import urllib.request

import oci

from ledger import (Ledger, check, stamp, now, slot, ZONE, NoRedirect, HISTORY, ACCEPTED, RUNNING,
                    EMPTY, THROTTLE, UNSENT, brief_wait, signature)
from machine import Host

SCHEDULE = '49 1,3,5,7,9,11,13,15,17,19,21,23 * * *'
FOLLOW_UP = '19 0,2,4,6,8,10,12,14,16,18,20,22 * * *'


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
    check(event == 'workflow_dispatch' or (event == 'schedule' and env['SCHEDULE'] in (SCHEDULE, FOLLOW_UP)
          and env['AUTO'] == 'single' and env.get('NOTIFY') in ('private', 'mobile')))
    return event == 'schedule'


def follow_up_due(t, key):
    """A late follow-up cannot claim the beginning of another window."""
    local = t.astimezone(ZONE)
    start = local.replace(hour=local.hour - local.hour % 2, minute=49, second=0, microsecond=0)
    if start > local:
        start -= dt.timedelta(hours=2)
    return bool(key and slot(start) == slot(local) == key and local >= start + dt.timedelta(minutes=30))


def push(kind):
    message = {
        'online': 'A1 서버 가동 확인. 추가 신청을 중단했습니다. 첫 연결 전 서버 지문을 확인하세요.',
        'schedule': 'A1 예약이 장기 미활동으로 중지될 수 있습니다. GitHub에서 예약 상태를 확인하세요.',
        'expiry': 'A1 자동 신청 권한 만료까지 7일 이내입니다. 계속 사용하려면 인증과 무료 조건을 확인하세요.',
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
    if text in ('online','hold','schedule','expiry') and os.environ.get('NOTIFY') == 'mobile':
        marker = 'push_' + text
        if not ledger.noted(row, marker):
            push(text)
            ledger.note(row, marker)
    return 'normal'


def maintenance(journal, t):
    cfg = journal.cfg
    if 'review_after' not in cfg:
        return
    if t >= stamp(cfg['expires']) - dt.timedelta(days=7):
        kind = 'expiry'
    elif t >= stamp(cfg['review_after']):
        kind = 'schedule'
    else:
        return
    # A stable private thread keeps reminders unique across changing attempts.
    anchor = journal.api('/issues/' + str(len(cfg['anchors'])))
    check(signature(anchor) == cfg['anchors'][-1])
    notify(journal, anchor, kind)


def observe(journal, host, row, expected, *, fresh=False):
    for delay in ((0, 10, 10, 10, 15, 15) if fresh else (0,)):
        if delay:
            time.sleep(delay)
        if host.online(expected):
            break
    else:
        if not fresh and now() - stamp(row['created_at']) >= dt.timedelta(minutes=30):
            return notify(journal, row, 'hold')
        return notify(journal, row, 'accepted')
    # An independent owner can acknowledge another owner's receipt only.
    if row['user']['id'] == journal.cfg['owner_id'] and row['body'] == ACCEPTED + expected:
        row = journal.record(row, RUNNING + expected, 'open')
    return notify(journal, row, 'online')


def read_timeout(exc):
    # Only for GETs before the single launch call, never for a submission.
    if isinstance(exc, oci.exceptions.RequestException) and exc.args:
        exc = exc.args[0]
    return isinstance(exc, (TimeoutError, oci.base_client.requests.exceptions.Timeout))


def execute(journal, factory, scheduled):
    rows, (mode, key) = journal.inspect()
    if not scheduled:
        # Verify the complete provisioning plan; never reserve or submit manually.
        check(mode not in ('busy',))
        host = factory()
        if mode in ('done', 'check'):
            online = host.online(key)
            check(mode == 'check' or online)
        else:
            sid = host.inventory()
            vm = host.plan(sid)
            host.validate(vm, sid)
            check(host.inventory() == sid)
        return 'normal'
    if mode == 'wait':
        pause = brief_wait(journal.cfg, rows, now())
        if pause:
            time.sleep(pause)
            rows, (mode, key) = journal.inspect()
    if mode in ('wait','claim'):
        maintenance(journal, now())
    if mode in ('wait', 'busy'):
        return 'normal'
    if mode == 'claim' and os.environ.get('SCHEDULE') == FOLLOW_UP and not follow_up_due(now(), key):
        return 'normal'
    if mode in ('done', 'check') and journal.noted(rows[0], 'push_online'):
        return 'normal'
    if mode == 'done':
        check(factory().online(key))
        return notify(journal, rows[0], 'online')
    host = factory()
    if mode == 'check':
        return observe(journal, host, rows[0], key)
    check(mode == 'claim')
    row = journal.reserve(rows, key)
    if row is None:
        return 'normal'
    try:
        sid = host.inventory()
        vm = host.plan(sid)
        host.validate(vm, sid)
        check(host.inventory() == sid)
    except Exception as exc:
        # Only this block knows with certainty that launch has not begun.
        slow = isinstance(exc, oci.exceptions.ServiceError) and exc.status == 429
        temporary = isinstance(exc, oci.exceptions.ServiceError) and exc.status in (500, 502, 503, 504)
        if not (slow or temporary or read_timeout(exc)):
            raise
        journal.validate(row, rows, key)
        row = journal.record(row, THROTTLE if slow else UNSENT, 'closed')
        return notify(journal, row, 'slow' if slow else 'unsent')
    journal.validate(row, rows, key)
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
    return observe(journal, host, row, expected, fresh=True)


def alert_on_loss_of_journal(cfg, env):
    """The private token may be unusable. No private data goes to the public API."""
    if env.get('NOTIFY') != 'mobile':
        return
    try:
        repo = env['GITHUB_REPOSITORY']
        check(re.fullmatch(r'[\w.-]+/[\w.-]+', repo) and repo.split('/')[0] == cfg['owner'])
        url = ('https://api.github.com/repos/' + repo +
               '/actions/workflows/deploy.yml/runs?branch=main&event=schedule&per_page=10')
        with urllib.request.build_opener(NoRedirect).open(url,timeout=8) as response:
            check(response.status == 200 and response.geturl() == url)
            runs = json.load(response)['workflow_runs']
        check(runs and str(runs[0]['id']) == env['GITHUB_RUN_ID'])
        prior = [r for r in runs[1:] if r['head_sha'] == cfg['release'] and
                 r['event'] == 'schedule' and r['status'] == 'completed']
        if prior and prior[0]['conclusion'] == 'failure':
            return
    except Exception:
        # Bound fallback noise if both the private and public APIs are down.
        if now().hour != 10:
            return
    push('hold')


def run():
    logging.disable(logging.CRITICAL)
    cfg = json.loads(os.environ.pop('PROFILE'))
    scheduled = allowed(os.environ, cfg)
    if os.environ.get('NOTIFY') == 'mobile':
        check(re.fullmatch('[a-z2-9]{28}', os.environ.get('PHONE_TOPIC','')))
    journal = Ledger(cfg, os.environ.pop('LEDGER_ACCESS'))
    identity = json.loads(os.environ.pop('PRINCIPAL'))
    signing_key = os.environ.pop('SIGNING_KEY')
    try:
        return execute(journal, lambda: Host(cfg, identity, signing_key), scheduled)
    except Exception:
        if scheduled:
            try:
                journal.verify_repo()
                row = journal.api(HISTORY)[0]
            except Exception:
                alert_on_loss_of_journal(cfg, os.environ)
                raise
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
