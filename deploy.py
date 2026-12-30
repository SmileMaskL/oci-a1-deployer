"""One host, a shared journal, and an optional single time-bound deployment."""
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
                    EMPTY, THROTTLE, UNSENT, INTERRUPTED, PENDING, brief_wait, signature)
from machine import Host

SCHEDULE = '49 1,3,5,7,9,11,13,15,17,19,21,23 * * *'
FOLLOW_UP = '19 0,2,4,6,8,10,12,14,16,18,20,22 * * *'
LATE_CHECK = '47 0,2,4,6,8,10,12,14,16,18,20,22 * * *'
INTERVAL = '4,34 * * * *'
OPEN_CHECK = '19 1,3,5,7,9,11,13,15,17,19,21,23 * * *'
RECHECKS = (INTERVAL, OPEN_CHECK)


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
    job = env.get('GITHUB_JOB','inspect')
    check(job in ('inspect','timed'))
    if event == 'workflow_dispatch':
        purpose = env.get('PURPOSE') or 'validate'
        check(purpose in ('validate','appointment'))
        if job == 'inspect':
            if purpose == 'appointment':
                check(now() < appointment(cfg) and env['AUTO']=='single' and env.get('NOTIFY')=='mobile')
            return False
        check(purpose == 'appointment' and env.get('NOTIFY') == 'mobile' and not env.get('SCHEDULE'))
    else:
        check(event == 'schedule' and env['SCHEDULE'] in (SCHEDULE, FOLLOW_UP, LATE_CHECK, *RECHECKS))
        check(job == 'inspect' or env['SCHEDULE'] == SCHEDULE)
    check(env['AUTO'] == 'single' and env.get('NOTIFY') in ('private', 'mobile'))
    return True


def appointment(cfg):
    t = stamp(cfg['appointment'])
    check(t.hour % 2 == 0 and (t.minute, t.second, t.microsecond) == (49, 0, 0)
          and slot(t) and t < stamp(cfg['expires']))
    return t


def ready_at(t):
    """The environment timer handles the long wait. Round off only a short lead."""
    early = (t-now()).total_seconds()
    check(early <= 300)
    if early > 0:
        time.sleep(early)
    current = now()
    return t <= current < t + dt.timedelta(minutes=30) and slot(t) == slot(current)


def follow_up_due(t, key, schedule=FOLLOW_UP):
    """A late follow-up cannot claim the beginning of another window."""
    local = t.astimezone(ZONE)
    start = local.replace(hour=local.hour - local.hour % 2, minute=49, second=0, microsecond=0)
    if start > local:
        start -= dt.timedelta(hours=2)
    after = {FOLLOW_UP: 30, LATE_CHECK: 58}[schedule]
    return bool(key and slot(start) == slot(local) == key and local >= start + dt.timedelta(minutes=after))


def push(kind, *, detail=''):
    message = {
        'online': 'A1 서버 가동 확인. 추가 신청을 중단했습니다. 첫 연결 전 서버 지문을 확인하세요.',
        'schedule': 'A1 예약이 장기 미활동으로 중지될 수 있습니다. GitHub에서 예약 상태를 확인하세요.',
        'expiry': 'A1 자동 신청 권한 만료까지 7일 이내입니다. 계속 사용하려면 인증과 무료 조건을 확인하세요.',
        'hold': 'A1 자동 신청이 보류됐습니다. 기존 신청과 계정 상태를 확인하세요. 수동으로 반복하지 마세요.',
        'report': detail
    }[kind]
    check(message)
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


def report_window(journal, *, reserved=False):
    """Reconcile a single appointment, including receipts from a different client."""
    c = journal.cfg
    if 'appointment' not in c or os.environ.get('NOTIFY') != 'mobile':
        return
    target = appointment(c)
    if not target <= now() < target + dt.timedelta(hours=12):
        return
    key = slot(target)
    marker = 'push_report_' + key
    anchor = journal.api('/issues/' + str(len(c['anchors'])))
    check(signature(anchor) == c['anchors'][-1])
    if journal.noted(anchor, marker):
        return
    for delay in (0, 5, 10, 15, 20, 30):
        if delay:
            time.sleep(delay)
        rows, _ = journal.inspect()
        matches = [r for r in rows if slot(stamp(r['created_at'])) == key]
        if not any(r['body'] == PENDING for r in matches):
            break
    sent = [r for r in matches if r['body'] not in (UNSENT, INTERRUPTED)]
    check(len(sent) <= 1)
    prefix = 'A1 ' + target.strftime('%H:%M') + ' 회차 · '
    if not matches:
        if not reserved and now() < target + dt.timedelta(minutes=30):
            return
        detail = '해당 회차 신청 기록이 없습니다. 제한 또는 작업 지연을 확인하세요.'
    else:
        row = (sent or matches)[0]
        code = row['body']
        prefix += stamp(row.get('closed_at') or row['created_at']).strftime('%H:%M:%S KST') + ' · '
        if code.startswith((ACCEPTED, RUNNING)) and journal.noted(row, 'push_online'):
            # The verified online notice already reports this exact result.
            journal.note(anchor, marker)
            return
        if code.startswith(RUNNING):
            detail = '서버 가동 기록 확인. 추가 신청 중지. 최초 연결 전 지문 확인이 필요합니다.'
        elif code.startswith(ACCEPTED):
            detail = '생성 접수. 가동 여부 확인 중이며 추가 신청은 차단됐습니다.'
        else:
            detail = {EMPTY:'Oracle 용량 부족. 무료 조건에서 자동 재시도합니다.',
                      THROTTLE:'요청 속도 제한. 대기 후 다시 확인합니다.',
                      UNSENT:'생성 전 확인이 중단돼 신청하지 않았습니다.',
                      INTERRUPTED:'조회 중단으로 신청하지 않았습니다.',
                      PENDING:'접수 결과 미확인. 수동 신청하지 마세요.'}[code]
    if not journal.noted(anchor, marker):
        push('report', detail=prefix + detail)
        journal.note(anchor, marker)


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


def execute(journal, factory, scheduled, *, target=None):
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
    if mode == 'claim' and target is not None:
        current = now()
        if not (target <= current < target + dt.timedelta(minutes=30) and key == slot(target) == slot(current)):
            return 'normal'
    schedule = os.environ.get('SCHEDULE')
    if mode == 'claim' and schedule in RECHECKS:
        # A delayed check uses only the currently open journal window. Never
        # reserve near the cutoff, or replay a missed period from yesterday.
        instant = now()
        if not key or key != slot(instant) or slot(instant + dt.timedelta(seconds=90)) != key:
            return 'normal'
    if mode == 'claim' and schedule in (FOLLOW_UP, LATE_CHECK) and not follow_up_due(now(), key, schedule):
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
        reserved = scheduled and os.environ['GITHUB_EVENT_NAME'] == 'workflow_dispatch'
        target = appointment(cfg) if reserved else None
        if reserved and not ready_at(target):
            report_window(journal, reserved=True)
            return 'normal'
        result = execute(journal, lambda: Host(cfg, identity, signing_key), scheduled, target=target)
        if scheduled:
            report_window(journal, reserved=reserved)
        return result
    except Exception:
        if scheduled:
            try:
                journal.verify_repo()
                row = journal.api(HISTORY)[0]
            except Exception:
                if os.environ['GITHUB_EVENT_NAME'] == 'workflow_dispatch':
                    push('hold')
                else:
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
