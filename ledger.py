"""Private issue journal for a single, idempotent infrastructure deployment."""
import datetime as dt
import hashlib
import json
import re
import time
import urllib.error
import urllib.request
from email.utils import parsedate_to_datetime

ZONE = dt.timezone(dt.timedelta(hours=9))
HISTORY = '/issues?state=all&sort=created&direction=desc&per_page=16'
OPEN = '/issues?state=open&sort=created&direction=desc&per_page=5'
PENDING = 'Pending or uncertain. Block another launch.'
THROTTLE = 'TooManyRequests 429. Skip this slot and verify inventory on next schedule.'
EMPTY = 'Out of host capacity'
UNSENT = 'PC checks stopped before LaunchInstance. No submission.'
INTERRUPTED = 'A1 inventory read interrupted before LaunchInstance. No submission in this slot.'
ACCEPTED = 'A1_STANDALONE_ACCEPTED '
RUNNING = 'A1_STANDALONE_RUNNING '


class Hold(Exception):
    """Safe stop. No external data in the exception."""


def check(value):
    if not value:
        raise Hold()


def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def stamp(value):
    check(isinstance(value,str))
    try:
        t = dt.datetime.fromisoformat(value)
    except ValueError as exc:
        raise Hold() from exc
    check(t.tzinfo is not None)
    return t.astimezone(ZONE)


def now():
    return dt.datetime.now(ZONE)


def slot(t):
    check(t.utcoffset() is not None)
    t = t.astimezone(ZONE)
    base = t.replace(hour=t.hour - t.hour % 2, minute=17, second=0, microsecond=0)
    if base > t:
        base -= dt.timedelta(hours=2)
    if base.date() != t.date() or (t - base).total_seconds() >= 6600:
        return None
    return base.strftime('%Y%m%d-%H')


def signature(row):
    check('pull_request' not in row and type(row['id']) is int and row['id'] > 0)
    return digest(json.dumps([row['id'], row['number'], row['user']['id'], row['user']['login'],
                              row['title'], row['body'], row['state'], row['created_at'],
                              row.get('closed_at')], separators=(',', ':')))


def same(a, b):
    return len(a) == len(b) and all(signature(x) == signature(y)
                                    and x['updated_at'] == y['updated_at'] for x, y in zip(a, b))


def claim_key(rows):
    # A shared sequence is independent of the clients' clocks and cron delays.
    return 'v5-' + str(rows[0]['number'] + 1)


def next_eligible(rows):
    streak = 0
    for row in rows:
        if row['body'] in (UNSENT, INTERRUPTED):
            continue
        if row['body'] != THROTTLE:
            break
        streak += 1
    delay = dt.timedelta(hours=(0, 2, 4, 8, 16, 24)[min(streak, 5)]) if streak else dt.timedelta(minutes=5)
    # The competing client's unused reservation can close before the winner.
    return max(stamp(row['closed_at']) for row in rows) + delay


def brief_wait(cfg, rows, t):
    if not rows or rows[0]['state'] != 'closed':
        return 0
    wake = next_eligible(rows) + dt.timedelta(seconds=1)
    seconds = (wake - t).total_seconds()
    if not 0 < seconds <= 90 or wake >= stamp(cfg['expires']):
        return 0
    return seconds if decision(cfg, rows, [], wake) == ('claim', claim_key(rows)) else 0


def active_rows(rows):
    # Only an exact, closed, unused duplicate may be above an open receipt.
    if len(rows) > 1 and rows[1]['state'] == 'open' and rows[0]['state'] == 'closed':
        return rows[1:]
    return rows


def decision(cfg, rows, opened, t):
    check(t.utcoffset() is not None and t < stamp(cfg['expires']))
    check(isinstance(rows, list) and rows and len(rows) == min(rows[0]['number'], 16))
    top = rows[0]
    check(top['number'] >= len(cfg['anchors']) >= 1)
    active = active_rows(rows)[0]
    check(same(opened, [active] if active['state'] == 'open' else []))
    legacy = cfg.get('legacy_last', len(cfg['anchors']))
    check(type(legacy) is int and len(cfg['anchors']) <= legacy <= top['number'])
    last = t
    outcome = None
    for idx, row in enumerate(rows):
        num = row['number']
        check(type(num) is int and num == top['number'] - idx)
        mark = signature(row)
        created = stamp(row['created_at'])
        check(created <= last)
        last = created
        if num <= len(cfg['anchors']):
            check(row['state'] == 'closed' and mark == cfg['anchors'][num - 1])
            continue
        author = (row['user']['login'], row['user']['id'])
        human = author == (cfg['owner'], cfg['owner_id'])
        check(human or author == ('github-actions[bot]', 41898282))
        body = row['body']
        prefix = cfg['prefixes'][int(human)]
        spare = (human and num > legacy + 1 and row['state'] == 'closed' and body == UNSENT
                 and row['title'] == prefix + 'v5-' + str(num - 1))
        if num <= legacy:
            key = slot(created)
            check(key and row['state'] == 'closed' and row['title'] == prefix + key)
        else:
            check(human and (row['title'] == prefix + 'v5-' + str(num) or spare))
        if idx == 0 and active is not top:
            check(spare)
        if row['state'] == 'open':
            check(row is active and not row.get('closed_at'))
            if body == PENDING:
                check(t - created < dt.timedelta(minutes=6))
                outcome = ('busy', None)
            else:
                check(body.startswith((ACCEPTED, RUNNING)))
                receipt = body.split(' ', 1)[1]
                check(re.fullmatch('[0-9a-f]{64}', receipt))
                outcome = ('check' if body.startswith(ACCEPTED) else 'done', receipt)
        else:
            check(row['state'] == 'closed' and created <= stamp(row['closed_at']) <= t)
            check(body in (EMPTY, THROTTLE, UNSENT if human else INTERRUPTED))
    if outcome:
        return outcome
    if t < next_eligible(rows):
        return 'wait', None
    return 'claim', claim_key(rows)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise Hold()


def interrupted(exc):
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in (500, 502, 503, 504)
    if isinstance(exc, urllib.error.URLError):
        exc = exc.reason
    return isinstance(exc, (TimeoutError, ConnectionError))


class Ledger:
    def __init__(self, cfg, token):
        check(re.fullmatch(r'[\w.-]+/[\w.-]+', cfg['journal']))
        check(cfg['journal'].split('/')[0] == cfg['owner'])
        self.cfg, self.token = cfg, token
        self.client = urllib.request.build_opener(NoRedirect)
        self.root = 'https://api.github.com/repos/' + cfg['journal']

    def api(self, path, data=None, method=None):
        if data is not None:
            check(re.fullmatch(r'/issues(?:/[1-9]\d*(?:/comments)?)?', path))
            self.verify_repo()
        try:
            return self._send(path, data, method)
        except OSError as exc:
            # Never repeat a write. Verify its effect by reading the resource.
            if data is not None or method not in (None, 'GET') or not interrupted(exc):
                raise
            time.sleep(2)
            return self._send(path, data, method)

    def _send(self, path, data, method):
        req = urllib.request.Request(self.root + path,
            data=json.dumps(data).encode() if data is not None else None, method=method,
            headers={'Authorization': 'Bearer ' + self.token, 'Content-Type': 'application/json',
                     'Cache-Control': 'no-cache', 'User-Agent': 'single-host-deployer'})
        with self.client.open(req, timeout=12) as res:
            check(res.status in (200, 201) and res.geturl() == self.root + path)
            check(abs((parsedate_to_datetime(res.headers['Date']) - now()).total_seconds()) < 60)
            return json.load(res)

    def verify_repo(self):
        repo = self.api('')
        check(repo['private'] is True and repo['has_issues'] is True and not repo['archived']
              and repo['id'] == self.cfg['journal_id'] and repo['full_name'] == self.cfg['journal']
              and repo['owner']['id'] == self.cfg['owner_id'] and repo['default_branch'] == 'main')

    def verify_source(self):
        self.verify_repo()
        c = self.cfg
        check(self.api('/git/ref/heads/main')['object']['sha'] == c['revision'])
        check(self.api('/actions/workflows/' + c['flow'])['state'] == 'active')
        vars_ = self.api('/actions/variables?per_page=100')
        v = {x['name']: x['value'] for x in vars_['variables']}
        check(c['guards'].get('A1_READ_GUARD') == 'SHARED5_' + c['revision'])
        check(c['guards'] and all(v.get(k) == val for k, val in c['guards'].items()))
        check(v['OVERAGE'] == 'BLOCK_OVERAGE' and now() < stamp(c['expires']))

    def inspect(self):
        self.verify_source()
        rows = self.api(HISTORY)
        status = decision(self.cfg, rows, self.api(OPEN), now())
        return active_rows(rows), status

    def reserve(self, rows, key):
        current, status = self.inspect()
        if status[0] in ('busy','wait','check','done'):
            return None
        check(same(rows, current) and key == claim_key(rows) and status == ('claim', key))
        row = self.api('/issues', {'title': self.cfg['prefixes'][1] + key, 'body': PENDING})
        check(row['user']['id'] == self.cfg['owner_id'] and row['user']['login'] == self.cfg['owner'])
        check(type(row['number']) is int and row['number'] > rows[0]['number'] and row['state'] == 'open'
              and row['created_at'] == row['updated_at'] and row['body'] == PENDING)
        check(row['title'] == self.cfg['prefixes'][1] + key)
        if stamp(row['created_at']) < next_eligible(rows):
            self.record(row, UNSENT, 'closed')
            raise Hold()
        if row['number'] != rows[0]['number'] + 1:
            # A competing client got the next number. This exact POST returned
            # our own unused reservation. Never alter a competitor or an unknown POST.
            self.record(row, UNSENT, 'closed')
            return None
        for delay in (0, 1, 2, 4, 8):
            if delay:
                time.sleep(delay)
            seen = self.api(HISTORY)
            if same(seen, [row] + rows[:15]):
                return row
            if seen and seen[0]['number'] > row['number'] and any(
                    item['id'] == row['id'] and same([row], [item]) for item in seen):
                self.record(row, UNSENT, 'closed')
                return None
            check(same(seen, rows))
        raise Hold()

    def validate(self, row, rows, key):
        latest, status = self.inspect()
        check(status == ('busy', None) and len(latest) in (min(16,len(rows)+1),min(15,len(rows)+1))
              and same(latest, ([row] + rows)[:len(latest)]))
        check(same([self.api('/issues/' + str(row['number']))], [row]))
        check(decision(self.cfg, rows, [], now()) == ('claim', key))

    def record(self, row, body, state):
        route = '/issues/' + str(row['number'])
        check(row['user']['id'] == self.cfg['owner_id'] and row['state'] == 'open')
        check(same([self.api(route)], [row]))
        check((row['body'] == PENDING and ((body in (EMPTY, UNSENT, THROTTLE) and state == 'closed')
              or (state == 'open' and re.fullmatch(ACCEPTED + '[a-f0-9]{64}', body)))) or
              (state == 'open' and row['body'].startswith(ACCEPTED)
               and body == RUNNING + row['body'][len(ACCEPTED):]))
        try:
            self.api(route, {'body': body, 'state': state}, 'PATCH')
        except OSError as exc:
            if not interrupted(exc):
                raise
        for delay in (0, 1, 3):
            if delay:
                time.sleep(delay)
            new = self.api(route)
            check(all(new[k] == row[k] for k in ('id','number','title','created_at'))
                  and new['user']['id'] == row['user']['id'] and 'pull_request' not in new)
            if new['state'] == state and new['body'] == body:
                return new
            check(same([new], [row]))
        raise Hold()

    def noted(self, row, kind):
        path = '/issues/' + str(row['number']) + '/comments?per_page=100'
        data = self.api(path)
        check(len(data) < 100)
        marker = '<!-- deploy-' + kind + ' -->'
        return any(x['user']['id'] == self.cfg['owner_id'] and
                   x['body'].endswith(marker) for x in data)

    def note(self, row, kind):
        path = '/issues/' + str(row['number']) + '/comments'
        text = '@' + self.cfg['owner'] + ' ' + self.cfg['messages'][kind]
        text += '\n\n<!-- deploy-' + kind + ' -->'
        if not self.noted(row, kind):
            try:
                self.api(path, {'body': text})
            except OSError as exc:
                if not interrupted(exc):
                    raise
            for delay in (0, 1, 3):
                if delay:
                    time.sleep(delay)
                if self.noted(row, kind):
                    return
            raise Hold()
