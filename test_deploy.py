"""Offline policy tests. No cloud credentials or network required."""
import datetime as dt
import io
import json
import os
import urllib.error
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest import TestCase
from unittest.mock import Mock, patch
import oci
import deploy as d
import ledger as j
import machine as m

T = dt.datetime(2026, 2, 10, 0, 49, tzinfo=j.ZONE)
H = dt.timedelta(hours=1)


def row(n, t, body=j.EMPTY, state='closed', owner=True):
    actor = dict(login='example',id=7) if owner else dict(login='github-actions[bot]',id=41898282)
    return dict(number=n,id=900+n,user=actor,body=body,state=state,
                created_at=t.isoformat(),updated_at=t.isoformat(),
                closed_at=t.isoformat() if state=='closed' else None,
                title=('owner ' if owner else 'bot ')+j.slot(t))


class Offline(TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket.connect',side_effect=AssertionError('offline')))
        self.enterContext(patch('urllib.request.build_opener')).return_value.open.side_effect=AssertionError('offline')
        self.sleep=self.enterContext(patch('time.sleep'))
        self.clock=self.enterContext(patch.object(d,'now',return_value=T))
        self.enterContext(patch.dict(os.environ,{'NOTIFY':'mobile'},clear=True))
        self.base=row(1,T-4*H)
        self.cfg=dict(owner='example',owner_id=7,project_id=8,release='c'*40,exclusive_free=True,
                      prefixes=['bot ','owner '],expires='2099-01-01T00:00:00+09:00',
                      anchors=[j.signature(self.base)])
        self.env=dict(GITHUB_EVENT_NAME='schedule',GITHUB_REF='refs/heads/main',GITHUB_RUN_ATTEMPT='1',
                      GITHUB_REPOSITORY_ID='8',GITHUB_ACTOR_ID='7',GITHUB_REPOSITORY_OWNER_ID='7',
                      GITHUB_SHA='c'*40,REVIEWED='c'*40,SCHEDULE=d.SCHEDULE,AUTO='single',NOTIFY='mobile')
        self.start = [self.base]
        self.journal=Mock(cfg=self.cfg)
        self.entry=row(2,T,j.PENDING,'open')
        self.journal.inspect.return_value=self.start, ('claim',j.slot(T))
        self.journal.reserve.return_value=self.entry
        self.journal.record.side_effect=lambda x,b,s:dict(x,body=b,state=s)
        self.notes=set()
        self.journal.note.side_effect=lambda x,k:self.notes.add(k)
        self.journal.noted.side_effect=lambda x,k:k in self.notes
        self.host=Mock()
        self.host.submit.return_value='d'*64
        self.host.online.return_value=True
        self.push=self.enterContext(patch.object(d,'push'))

    def call(self,scheduled=True):
        return d.execute(self.journal,lambda:self.host,scheduled)

    def test_release(self):
        self.assertTrue(d.allowed(self.env,self.cfg))
        for field,value in self.env.items():
            with self.subTest(field=field), self.assertRaises(j.Hold):
                d.allowed(dict(self.env,**{field:'other'}),self.cfg)
        for field in ('RUNNER_DEBUG','ACTIONS_STEP_DEBUG'):
            with self.assertRaises(j.Hold):
                d.allowed(dict(self.env,**{field:'1' if field=='RUNNER_DEBUG' else 'true'}),self.cfg)
        self.assertFalse(d.allowed(dict(self.env,GITHUB_EVENT_NAME='workflow_dispatch'),self.cfg))

    def test_manual_never_launches(self):
        self.call(False)
        self.journal.reserve.assert_not_called()
        self.host.submit.assert_not_called()
        self.assertEqual(self.host.inventory.call_count,2)

    def reserved(self):
        self.cfg.update(appointment=T.isoformat())
        self.journal.api.return_value=self.base
        return dict(self.env,GITHUB_EVENT_NAME='workflow_dispatch',GITHUB_JOB='timed',
                    SCHEDULE='',PURPOSE='appointment')

    def test_timer_preflight_is_read_only(self):
        env=self.reserved()
        self.clock.return_value=T-H
        self.call(d.allowed(dict(env,GITHUB_JOB='inspect'),self.cfg))
        self.host.submit.assert_not_called()
        self.journal.reserve.assert_not_called()
        self.push.assert_not_called()
        for k,v in dict(GITHUB_RUN_ATTEMPT='2',GITHUB_ACTOR_ID='0',AUTO='off',NOTIFY='private',
                        GITHUB_JOB='timer',PURPOSE='validate',SCHEDULE=d.SCHEDULE).items():
            with self.subTest(k=k),self.assertRaises(j.Hold):
                d.allowed(dict(env,**{k:v}),self.cfg)
        self.assertTrue(d.allowed(env,self.cfg))
        self.assertTrue(d.allowed(dict(self.env,GITHUB_JOB='timed'),self.cfg))
        with self.assertRaises(j.Hold):
            d.allowed(dict(self.env,GITHUB_JOB='timed',SCHEDULE=d.FOLLOW_UP),self.cfg)

    def test_timer_does_not_skip_ahead_or_roll_forward(self):
        self.reserved()
        self.clock.return_value=T-H
        with self.assertRaises(j.Hold):d.ready_at(T)
        self.clock.side_effect=[T-dt.timedelta(seconds=80),T]
        self.assertTrue(d.ready_at(T))
        self.sleep.assert_called_once_with(80)
        self.clock.side_effect=None
        self.clock.return_value=T+H/2
        self.assertFalse(d.ready_at(T))
        d.execute(self.journal,lambda:self.host,True,target=T)
        self.journal.reserve.assert_not_called()
        self.host.submit.assert_not_called()
        for target in (T+H,T+dt.timedelta(minutes=5),T.replace(second=1)):
            with self.assertRaises(j.Hold):d.appointment(dict(self.cfg,appointment=target.isoformat()))

    def test_timer_claims_only_matching_window(self):
        self.reserved()
        d.execute(self.journal,lambda:self.host,True,target=T)
        self.host.submit.assert_called_once()
        self.push.assert_called_once_with('online')
        self.journal.inspect.return_value=([dict(self.entry,body=j.RUNNING+'d'*64),self.base],('done','d'*64))
        d.report_window(self.journal,reserved=True)
        self.push.assert_called_once_with('online')
        self.assertIn('push_report_'+j.slot(T),self.notes)

    def test_timer_observes_a_competing_client_and_reports_once(self):
        self.reserved()
        for owner in (False,True):
            self.notes.clear()
            self.push.reset_mock()
            rows=[row(2,T-dt.timedelta(seconds=10),owner=owner)]+self.start
            self.journal.inspect.return_value=rows,j.decision(self.cfg,rows,[],T)
            d.execute(self.journal,lambda:self.host,True,target=T)
            d.report_window(self.journal,reserved=True)
            d.report_window(self.journal)
            self.push.assert_called_once()
            self.assertIn('용량 부족',self.push.call_args.kwargs['detail'])
            self.assertIn('00:48:50',self.push.call_args.kwargs['detail'])
        self.host.submit.assert_not_called()
        self.journal.reserve.assert_not_called()

    def test_timer_reads_busy_until_settled(self):
        self.reserved()
        pending=([self.entry,self.base],('busy',None))
        final=([row(2,T,j.THROTTLE),self.base],('wait',None))
        self.journal.inspect.side_effect=[pending,pending,final]
        d.report_window(self.journal,reserved=True)
        self.assertEqual(self.sleep.call_count,2)
        self.assertIn('속도 제한',self.push.call_args.kwargs['detail'])
        self.host.submit.assert_not_called()

    def test_timer_no_false_success_on_missing_receipt(self):
        self.reserved()
        self.clock.return_value=T-H
        d.report_window(self.journal,reserved=True)
        self.clock.return_value=T
        d.report_window(self.journal)
        self.push.assert_not_called()
        d.report_window(self.journal,reserved=True)
        self.assertIn('기록이 없습니다',self.push.call_args.kwargs['detail'])
        self.journal.reserve.assert_not_called()

    def test_timer_only_confirms_push_after_acceptance(self):
        self.reserved()
        self.journal.inspect.return_value=([row(2,T,j.UNSENT),self.base],('wait',None))
        self.push.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):d.report_window(self.journal,reserved=True)
        self.assertFalse(self.notes)
        self.push.side_effect=None
        d.report_window(self.journal)
        self.assertIn('push_report_'+j.slot(T),self.notes)
        self.assertNotIn('push_online',self.notes)
        self.assertEqual(self.push.call_count,2)

    def test_appointment_uses_only_safe_messages(self):
        self.reserved()
        for code,state,part in [(j.ACCEPTED+'c'*64,'open','생성 접수'),(j.PENDING,'open','미확인'),
                                (j.INTERRUPTED,'closed','조회 중단'),(j.UNSENT,'closed','신청하지')]:
            self.notes.clear()
            self.journal.inspect.return_value=([row(2,T,code,state),self.base],('wait',None))
            d.report_window(self.journal,reserved=True)
            detail=self.push.call_args.kwargs['detail']
            self.assertIn(part,detail)
            self.assertNotIn(code,detail)
            self.assertNotIn('example',detail)
        self.host.submit.assert_not_called()

    def test_timer_end_to_end_capacity_response(self):
        env=self.reserved()
        self.host.submit.side_effect=oci.exceptions.ServiceError(500,'InternalError',{},'Out of host capacity')
        self.journal.inspect.side_effect=[(self.start,('claim',j.slot(T))),
                                         ([row(2,T),self.base],('wait',None))]
        with patch.dict(os.environ,dict(env,PROFILE=json.dumps(self.cfg),SIGNING_KEY='placeholder',
                        PRINCIPAL='{}',PHONE_TOPIC='e'*28,LEDGER_ACCESS='test')),\
                patch.object(d,'Host',return_value=self.host),patch.object(d,'Ledger',return_value=self.journal):
            self.assertEqual(d.run(),'normal')
        self.host.submit.assert_called_once()
        self.journal.validate.assert_called_once()
        self.journal.record.assert_called_once_with(self.entry,j.EMPTY,'closed')
        self.assertIn('용량 부족',self.push.call_args.kwargs['detail'])

    def test_follow_up_schedule_and_permissions(self):
        flow=(Path(__file__).parent/'.github/workflows/deploy.yml').read_text(encoding='utf8')
        self.assertEqual([s.strip() for s in flow.splitlines() if '- cron:' in s],
                         ["- cron: '"+cron+"'" for cron in (d.SCHEDULE,d.FOLLOW_UP,d.LATE_CHECK,*d.RECHECKS)])
        self.assertIn('group: single-host',flow)
        self.assertIn('cancel-in-progress: false',flow)
        self.assertIn('runs-on: ubuntu-24.04',flow)
        env=dict(self.env,SCHEDULE=d.FOLLOW_UP)
        self.assertTrue(d.allowed(env,self.cfg))
        for field,value in dict(GITHUB_RUN_ATTEMPT='2',AUTO='validate',GITHUB_ACTOR_ID='8',
                                REVIEWED='e'*40,SCHEDULE='19 * * * *').items():
            with self.subTest(field=field),self.assertRaises(j.Hold):
                d.allowed(dict(env,**{field:value}),self.cfg)
        self.assertFalse(d.allowed(dict(env,GITHUB_EVENT_NAME='workflow_dispatch'),self.cfg))

    def test_all_follow_ups_share_the_original_window(self):
        def hours(cron):
            minute,utc,rest=cron.split(' ',2)
            self.assertEqual(rest,'* * *')
            return sorted(((int(h)+9)%24,int(minute)) for h in utc.split(','))
        self.assertEqual(hours(d.SCHEDULE),[(h,49) for h in range(0,24,2)])
        self.assertEqual(hours(d.FOLLOW_UP),[(h,19) for h in range(1,24,2)])
        self.assertEqual(hours(d.LATE_CHECK),[(h,47) for h in range(1,24,2)])
        rows=self.start
        for i in range(12):
            t=T+2*i*H
            backup=t+H/2
            self.assertTrue(d.follow_up_due(backup.astimezone(dt.timezone.utc),j.slot(t)))
            self.assertEqual(j.decision(self.cfg,rows,[],t),('claim',j.slot(t)))
            rows=[row(i+2,t,owner=i%2==0)]+rows
            self.assertEqual(j.decision(self.cfg,rows,[],backup),('wait',None))
        self.assertEqual(len(rows)-1,12)

    def test_late_check_all_slots_and_no_timer(self):
        self.assertTrue(d.allowed(dict(self.env,SCHEDULE=d.LATE_CHECK),self.cfg))
        with self.assertRaises(j.Hold):
            d.allowed(dict(self.env,GITHUB_JOB='timed',SCHEDULE=d.LATE_CHECK),self.cfg)
        for i in range(12):
            t=T+2*i*H
            for minutes, expected in [(0,False),(30,False),(57,False),(58,True),(70,True),(78,False),(120,False)]:
                moment=(t+dt.timedelta(minutes=minutes)).astimezone(dt.timezone.utc)
                self.assertEqual(d.follow_up_due(moment,j.slot(moment),d.LATE_CHECK),expected)

    def test_late_check_respects_cooldown_and_claims_only_missing_slot(self):
        os.environ['SCHEDULE']=d.LATE_CHECK
        at=T+2*H+dt.timedelta(minutes=58)
        self.clock.return_value=at
        rows=[row(2,T+H/2)]+self.start
        self.journal.inspect.return_value=rows,j.decision(self.cfg,rows,[],at)
        self.journal.reserve.return_value=row(3,at,j.PENDING,'open')
        self.call()
        self.journal.reserve.assert_called_once_with(rows,j.slot(at))
        self.host.submit.assert_called_once()
        self.push.assert_called_once_with('online')

    def test_late_check_does_not_duplicate_or_shorten_backoff(self):
        os.environ['SCHEDULE']=d.LATE_CHECK
        at=T+2*H+dt.timedelta(minutes=58)
        self.clock.return_value=at
        for owner in (True,False):
            for rows in ([row(2,T+2*H,owner=owner)]+self.start,
                         [row(3,T,j.THROTTLE,owner=owner),row(2,T-2*H,j.THROTTLE)]+self.start):
                self.journal.inspect.return_value=rows,j.decision(self.cfg,rows,[],at)
                self.call()
        self.journal.reserve.assert_not_called()
        self.host.submit.assert_not_called()
        self.push.assert_not_called()

    def test_missed_primary_falls_back_once(self):
        os.environ['SCHEDULE']=d.FOLLOW_UP
        self.clock.return_value=T+H/2
        self.journal.inspect.return_value=self.start,j.decision(self.cfg,self.start,[],T+H/2)
        self.journal.reserve.return_value=row(2,T+H/2,j.PENDING,'open')
        self.call()
        self.journal.reserve.assert_called_once_with(self.start,j.slot(T))
        self.host.submit.assert_called_once()
        self.push.assert_called_once_with('online')

    def test_follow_up_never_repeats_a_client_claim(self):
        os.environ['SCHEDULE']=d.FOLLOW_UP
        self.clock.return_value=T+H/2
        for owner in (True,False):
            for body in (j.EMPTY,j.THROTTLE):
                rows=[row(2,T,body,owner=owner)]+self.start
                self.journal.inspect.return_value=rows,j.decision(self.cfg,rows,[],T+H/2)
                self.call()
        self.journal.reserve.assert_not_called()
        self.host.submit.assert_not_called()
        self.push.assert_not_called()

    def test_delayed_follow_up_cannot_preempt_next_primary(self):
        os.environ['SCHEDULE']=d.FOLLOW_UP
        for t in (T,T+H/2-dt.timedelta(seconds=1),T+2*H-dt.timedelta(minutes=32),T+2*H):
            self.clock.return_value=t
            self.journal.inspect.return_value=self.start,('claim',j.slot(t))
            self.call()
        self.journal.reserve.assert_not_called()
        self.host.submit.assert_not_called()
        self.assertFalse(d.follow_up_due(T.replace(hour=0,minute=0),None))
        self.assertFalse(d.follow_up_due(T+H/2,j.slot(T+2*H)))

    def test_cadence_including_local_midnight(self):
        moments=[]
        for expr in (d.SCHEDULE,d.FOLLOW_UP,d.LATE_CHECK,*d.RECHECKS):
            mins,hours,rest=expr.split(' ',2)
            self.assertEqual(rest,'* * *')
            for h in (range(24) if hours=='*' else map(int,hours.split(','))):
                moments.extend(((h+9)%24)*60+m for m in map(int,mins.split(',')))
        self.assertEqual(len(moments),96)
        moments.sort()
        gaps=[b-a for a,b in zip(moments,moments[1:]+[moments[0]+1440])]
        self.assertEqual((min(gaps),max(gaps)),(13,17))
        rows=self.start
        sent=[]
        for m in moments:
            t=T.replace(minute=0)+dt.timedelta(minutes=m)
            if j.decision(self.cfg,rows,[],t)[0]=='claim':
                sent.append(t)
                rows=[dict(row(len(rows)+1,t,owner=m%2==1),
                           closed_at=(t+dt.timedelta(seconds=20)).isoformat())]+rows[:15]
        self.assertTrue(0<len(sent)<=12)
        self.assertTrue(all(y-x>=2*H+dt.timedelta(seconds=20) for x,y in zip(sent,sent[1:])))

    def test_rechecks_cannot_release_timers_or_replace_approval(self):
        for schedule in d.RECHECKS:
            env=dict(self.env,SCHEDULE=schedule)
            self.assertTrue(d.allowed(env,self.cfg))
            for kv in [dict(GITHUB_JOB='timed'),dict(GITHUB_ACTOR_ID='19'),dict(AUTO='off'),
                       dict(GITHUB_RUN_ATTEMPT='2'),dict(REVIEWED='d'*40)]:
                with self.assertRaises(j.Hold):
                    d.allowed(dict(env,**kv),self.cfg)

    def test_cooldown_and_busy_rechecks_do_not_contact_cloud(self):
        factory=Mock()
        for schedule in d.RECHECKS:
            os.environ['SCHEDULE']=schedule
            for owner in (True,False):
                at=T+H/2
                for prev in [row(2,T,owner=owner),row(2,at,j.PENDING,'open',owner)]:
                    rows=[prev]+self.start
                    self.journal.inspect.return_value=rows,j.decision(self.cfg,rows,[prev] if prev['state']=='open' else [],at)
                    self.clock.return_value=at
                    d.execute(self.journal,factory,True)
        self.journal.reserve.assert_not_called()
        factory.assert_not_called()

    def test_recheck_recovers_partial_hour_but_skips_boundary(self):
        os.environ['SCHEDULE']=d.INTERVAL
        for t in (T.replace(minute=0), T+dt.timedelta(minutes=77),T+2*H):
            self.clock.return_value=t
            self.call()
        self.host.submit.assert_not_called()
        t=T+dt.timedelta(minutes=15)
        self.clock.return_value=t
        self.journal.reserve.return_value=row(2,t,j.PENDING,'open')
        self.call()
        self.journal.reserve.assert_called_once_with(self.start,j.slot(t))
        self.host.submit.assert_called_once()

    def test_two_hours_start_at_confirmation_not_first_contact(self):
        primary=T+14*H
        close=primary-dt.timedelta(seconds=15)
        rows=[dict(row(2,close-dt.timedelta(seconds=21)),closed_at=close.isoformat())]+self.start
        for t in (primary,primary+H/2,close+2*H-dt.timedelta(seconds=1)):
            self.assertEqual(j.decision(self.cfg,rows,[],t),('wait',None))
        for t in (close+2*H,primary+2*H):
            self.assertEqual(j.decision(self.cfg,rows,[],t),('claim',j.slot(primary+2*H)))

    def test_shared_day(self):
        rows=self.start
        for i in range(12):
            t=T+2*H*i
            self.assertEqual(j.decision(self.cfg,rows,[],t)[0],'claim')
            rows=[row(i+2,t,owner=i%2==0)]+rows
            self.assertEqual(j.decision(self.cfg,rows,[],t+dt.timedelta(minutes=1))[0],'wait')
        self.assertEqual(j.decision(self.cfg,rows,[],T+23*H)[0],'wait')

    def test_end_of_slot_and_midnight(self):
        self.assertIsNone(j.slot(T.replace(hour=0,minute=15)))
        self.assertIsNone(j.slot(T.replace(hour=2,minute=8)))
        self.assertIsNotNone(j.slot(T.replace(hour=2,minute=17)))

    def test_backoff(self):
        rows=self.start
        t=T
        for i,hours in enumerate((2,4,8,16,24,24)):
            rows=[row(i+2,t,j.THROTTLE)]+rows
            t+=hours*H
            self.assertEqual(j.decision(self.cfg,rows,[],t-dt.timedelta(seconds=1))[0],'wait')
            self.assertEqual(j.decision(self.cfg,rows,[],t)[0],'claim')

    def test_close_time(self):
        item=row(2,T)
        item['closed_at']=(T+dt.timedelta(seconds=40)).isoformat()
        self.assertEqual(j.decision(self.cfg,[item,self.base],[],T+2*H)[0],'wait')

    def test_stale_or_missing(self):
        for vals in (dict(user={'id':0,'login':'example'}),dict(number=6),dict(pull_request={}),
                     dict(title='bad'),dict(closed_at=None),dict(body='unknown')):
            with self.assertRaises(j.Hold):
                j.decision(self.cfg,[row(2,T)|vals,self.base],[],T+3*H)
        with self.assertRaises(j.Hold):
            j.decision(self.cfg,[self.base|dict(body='changed')],[],T)

    def test_unknown_receipt_is_a_lock(self):
        rows=[self.entry,self.base]
        self.assertEqual(j.decision(self.cfg,rows,rows[:1],T)[0],'busy')
        with self.assertRaises(j.Hold):
            j.decision(self.cfg,rows,rows[:1],T+H)
        with self.assertRaises(j.Hold):
            j.decision(self.cfg,rows,[],T)

    def test_race(self):
        self.journal.validate.side_effect=j.Hold()
        with self.assertRaises(j.Hold):self.call()
        self.host.submit.assert_not_called()

    def test_race_before_post(self):
        book=j.Ledger(dict(self.cfg,journal='example/private'),'dummy')
        book.inspect=Mock(return_value=([self.entry]+self.start,('busy',None)))
        book.api=Mock()
        self.assertIsNone(book.reserve(self.start,j.slot(T)))
        book.api.assert_not_called()
        self.journal.reserve.return_value=None
        self.call()
        self.host.submit.assert_not_called()
        self.push.assert_not_called()

    def test_post_loses_race_retires_only_our_unused_claim(self):
        book=j.Ledger(dict(self.cfg,journal='example/private'),'dummy')
        book.inspect=Mock(return_value=(self.start,('claim',j.slot(T))))
        ours=row(3,T,j.PENDING,'open')
        book.api=Mock(return_value=ours)
        book.record=Mock()
        self.assertIsNone(book.reserve(self.start,j.slot(T)))
        book.record.assert_called_once_with(ours,j.UNSENT,'closed')

    def test_competing_claim_seen_before_launch(self):
        book=j.Ledger(dict(self.cfg,journal='example/private'),'dummy')
        book.inspect=Mock(return_value=(self.start,('claim',j.slot(T))))
        later=row(3,T,j.PENDING,'open',False)
        book.api=Mock(side_effect=[self.entry,[later,self.entry]+self.start])
        book.record=Mock()
        self.assertIsNone(book.reserve(self.start,j.slot(T)))
        book.record.assert_called_once_with(self.entry,j.UNSENT,'closed')

    def test_ambiguous_post_never_unlocked_or_retried(self):
        book=j.Ledger(dict(self.cfg,journal='example/private'),'dummy')
        book.inspect=Mock(return_value=(self.start,('claim',j.slot(T))))
        book.api=Mock(side_effect=TimeoutError())
        book.record=Mock()
        with self.assertRaises(TimeoutError):book.reserve(self.start,j.slot(T))
        book.api.assert_called_once()
        book.record.assert_not_called()

    def test_drift(self):
        self.host.inventory.side_effect=['one','two']
        with self.assertRaises(j.Hold):self.call()
        self.host.submit.assert_not_called()

    def test_active_or_wait(self):
        for action in ('wait','busy'):
            self.journal.inspect.return_value=self.start,(action,None)
            self.call()
        self.host.submit.assert_not_called()
        self.push.assert_not_called()

    def test_no_resubmit_after_success(self):
        self.call()
        self.assertEqual(self.host.submit.call_count,1)
        self.journal.inspect.return_value=[self.entry],('done','d'*64)
        self.call()
        self.host.submit.assert_called_once()
        self.push.assert_called_once_with('online')

    def test_acceptance_not_running(self):
        self.host.online.return_value=False
        self.call()
        self.assertIn('accepted',self.notes)
        self.push.assert_not_called()
        self.journal.inspect.return_value=[self.entry],('check','d'*64)
        self.host.online.return_value=True
        self.call()
        self.push.assert_called_once_with('online')
        self.host.submit.assert_called_once()

    def test_ambiguous(self):
        for error in (TimeoutError(),oci.exceptions.ServiceError(500,'InternalError',{},'unknown')):
            self.host.submit.side_effect=error
            with self.assertRaises(type(error)):self.call()
            self.journal.record.assert_not_called()

    def test_short_wait_then_recheck(self):
        rows=[row(2,T)]+self.start
        t=T+2*H-dt.timedelta(seconds=22)
        self.clock.return_value=t
        self.journal.inspect.side_effect=[(rows, ('wait',None)), (rows, ('claim',j.slot(t)))]
        self.call()
        self.sleep.assert_called_once_with(23)
        self.assertEqual(self.journal.inspect.call_count,2)
        self.host.submit.assert_called_once()

    def test_other_client_won_while_waiting(self):
        rows=[row(2,T)]+self.start
        self.clock.return_value=T+2*H-dt.timedelta(seconds=22)
        self.journal.inspect.side_effect=[(rows,('wait',None)),([row(3,T+2*H)]+rows,('wait',None))]
        self.call()
        self.sleep.assert_called_once_with(23)
        self.host.submit.assert_not_called()
        self.journal.reserve.assert_not_called()

    def test_no_wait_beyond_limits(self):
        rows=[row(2,T)]+self.start
        self.assertEqual(j.brief_wait(self.cfg,rows,T+H),0)
        self.assertEqual(j.brief_wait(self.cfg,rows,T+2*H-dt.timedelta(seconds=90)),0)
        cfg=dict(self.cfg,expires=(T+2*H).isoformat())
        self.assertEqual(j.brief_wait(cfg,rows,T+2*H-dt.timedelta(seconds=20)),0)
        self.assertEqual(j.brief_wait(self.cfg,[self.entry]+self.start,T+2*H),0)

    def test_wait_obeys_repeated_throttle(self):
        rows=[row(3,T+2*H,j.THROTTLE),row(2,T,j.THROTTLE)]+self.start
        self.assertEqual(j.brief_wait(self.cfg,rows,T+4*H-dt.timedelta(seconds=30)),0)
        self.assertEqual(j.brief_wait(self.cfg,rows,T+6*H-dt.timedelta(seconds=30)),31)

    def test_running_after_delayed_boot(self):
        self.host.online.side_effect=[False,False,False,True]
        self.call()
        self.assertEqual(self.host.online.call_count,4)
        self.assertEqual(self.sleep.call_count,3)
        self.host.submit.assert_called_once()
        self.push.assert_called_once_with('online')
        self.assertIn('push_online',self.notes)

    def test_poll_timeout_does_not_release_host(self):
        self.host.online.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError): self.call()
        self.journal.record.assert_called_once_with(self.entry,j.ACCEPTED+'d'*64,'open')
        self.host.submit.assert_called_once()
        self.push.assert_not_called()

    def test_accepted_but_stalled(self):
        receipt=dict(self.entry,body=j.ACCEPTED+'d'*64)
        self.journal.inspect.return_value=([receipt],('check','d'*64))
        self.host.online.return_value=False
        self.call()
        self.push.assert_not_called()
        self.clock.return_value=T+2*H
        self.call()
        self.call()
        self.push.assert_called_once_with('hold')
        self.host.submit.assert_not_called()
        self.journal.record.assert_not_called()

    def test_preflight_early_timeout_is_verified_unsent(self):
        self.host.inventory.side_effect=TimeoutError()
        self.call()
        self.journal.validate.assert_called_once()
        self.journal.record.assert_called_once_with(self.entry,j.UNSENT,'closed')
        self.host.submit.assert_not_called()
        self.push.assert_not_called()

    def test_failure_to_revalidate_cannot_unlock(self):
        self.host.inventory.side_effect=TimeoutError()
        self.journal.validate.side_effect=j.Hold()
        with self.assertRaises(j.Hold):self.call()
        self.journal.record.assert_not_called()
        self.host.submit.assert_not_called()

    def test_permission_denied_cannot_unlock(self):
        self.host.inventory.side_effect=oci.exceptions.ServiceError(403,'Forbidden',{},'')
        with self.assertRaises(oci.exceptions.ServiceError):self.call()
        self.journal.record.assert_not_called()
        self.host.submit.assert_not_called()

    def test_retry_only_reads(self):
        book=j.Ledger(dict(self.cfg,journal='example/private'),'dummy')
        book.verify_repo=Mock()
        book._send=Mock(side_effect=[TimeoutError(),{'ok':True}])
        self.assertEqual(book.api('/issues/2'),{'ok':True})
        for exc in [TimeoutError(),urllib.error.HTTPError('',503,'',{},None)]:
            book._send=Mock(side_effect=exc)
            with self.assertRaises(OSError):book.api('/issues',{'body':j.PENDING})
            book._send.assert_called_once()
        for code in (401,403,404,429):
            book._send=Mock(side_effect=urllib.error.HTTPError('',code,'',{},None))
            with self.assertRaises(OSError):book.api('')
            book._send.assert_called_once()

    def test_lost_patch_ack_only_reads_receipt(self):
        book=j.Ledger(dict(self.cfg,journal='example/private'),'dummy')
        receipt=dict(self.entry,body=j.ACCEPTED+'e'*64)
        book.api=Mock(side_effect=[self.entry,TimeoutError(),self.entry,receipt])
        self.assertEqual(book.record(self.entry,receipt['body'],'open'),receipt)
        self.assertEqual(sum(len(c.args)>1 for c in book.api.call_args_list),1)

    def test_unknown_patch_result_blocks(self):
        book=j.Ledger(dict(self.cfg,journal='example/private'),'dummy')
        book.api=Mock(side_effect=[self.entry,TimeoutError(),dict(self.entry,number=99)])
        with self.assertRaises(j.Hold):book.record(self.entry,j.EMPTY,'closed')
        self.assertEqual(sum(len(c.args)>1 for c in book.api.call_args_list),1)

    def test_reminder_only_while_needed(self):
        self.cfg.update(review_after=T.isoformat(),expires=(T+30*24*H).isoformat())
        self.journal.api.return_value=self.base
        d.maintenance(self.journal,T-H)
        self.push.assert_not_called()
        for _ in range(2):d.maintenance(self.journal,T)
        self.push.assert_called_once_with('schedule')
        for _ in range(2):d.maintenance(self.journal,T+24*24*H)
        self.assertEqual([x.args[0] for x in self.push.call_args_list],['schedule','expiry'])
        self.journal.api.return_value=dict(self.base,body='tampered')
        with self.assertRaises(j.Hold):d.maintenance(self.journal,T)

    def test_no_private_token_in_outage_check(self):
        env=dict(self.env,GITHUB_REPOSITORY='example/public',GITHUB_RUN_ID='12')
        for prev in ('success','failure'):
            data={'workflow_runs':[{'id':12},dict(head_sha=self.cfg['release'],event='schedule',
                        status='completed',conclusion=prev)]}
            res=io.BytesIO(json.dumps(data).encode())
            res.status=200
            with patch('urllib.request.build_opener') as client:
                client.return_value.open.return_value=res
                res.geturl=lambda:client.return_value.open.call_args.args[0]
                d.alert_on_loss_of_journal(self.cfg,env)
                self.assertEqual(client.return_value.open.call_args.args,
                    ('https://api.github.com/repos/example/public/actions/workflows/deploy.yml/runs?branch=main&event=schedule&per_page=10',))
        self.push.assert_called_once_with('hold')

    def test_disabled_mode_and_invalid_topic(self):
        with patch.dict(os.environ,dict(self.env,PROFILE=json.dumps(self.cfg),PHONE_TOPIC='invalid')):
            with self.assertRaises(j.Hold):d.run()
        with self.assertRaises(j.Hold):d.allowed(dict(self.env,AUTO='off'),self.cfg)
        self.push.assert_not_called()

    def test_scheduled_provision_with_no_private_runner(self):
        # The private side provides API metadata and issues only. No runner
        # capacity, private jobs, PC service, or workflow dispatch is available.
        cfg=dict(self.cfg,journal='example/private',journal_id=11,revision='a'*40,
                 flow='owner.yml',guards={'OVERAGE':'BLOCK_OVERAGE'},
                 messages={'online':'up','push_online':'confirmed'})
        book=j.Ledger(cfg,'dummy')
        details={'private':True,'has_issues':True,'archived':False,'id':11,
                 'full_name':cfg['journal'],'owner':{'id':7},'default_branch':'main'}
        rows=[self.base]
        comments=[]
        def api(path,data=None,method=None):
            if path=='':return details
            if path=='/git/ref/heads/main':return {'object':{'sha':cfg['revision']}}
            if path=='/actions/workflows/owner.yml':return {'state':'active'}
            if path=='/actions/variables?per_page=100':
                return {'variables':[{'name':'OVERAGE','value':'BLOCK_OVERAGE'}]}
            if path==j.HISTORY:return list(rows)
            if path==j.OPEN:return [x for x in rows if x['state']=='open']
            if path=='/issues':
                self.assertEqual(len(rows),1)
                self.assertEqual(data,dict(title=self.entry['title'],body=j.PENDING))
                rows.insert(0,self.entry)
                return rows[0]
            if path=='/issues/2':
                if data is not None:
                    self.assertEqual(method,'PATCH')
                    rows[0]=rows[0]|data
                return rows[0]
            if path=='/issues/2/comments?per_page=100':return comments
            if path=='/issues/2/comments':
                comments.append(dict(user=dict(id=7),body=data['body']))
                return comments[-1]
            self.fail('unexpected endpoint')
        book.api=api
        with patch.object(j,'now',return_value=T):
            for _ in range(2):
                d.execute(book,lambda:self.host,d.allowed(self.env,self.cfg))
        self.assertEqual(rows[0]['body'],j.RUNNING+'d'*64)
        self.assertEqual(len(rows),2)
        self.host.submit.assert_called_once()
        self.push.assert_called_once_with('online')
        self.assertEqual(len(comments),2)

    def test_no_attempt_on_billing_or_workflow_stop(self):
        cfg=dict(self.cfg,journal='example/private',revision='a'*40,
                 flow='owner.yml',guards={'OVERAGE':'BLOCK_OVERAGE'})
        book=j.Ledger(cfg,'dummy')
        book.verify_repo=Mock()
        for flow,guard in [('disabled_manually','BLOCK_OVERAGE'),('active','')]:
            book.api=Mock(side_effect=[{'object':{'sha':cfg['revision']}},{'state':flow},
                                {'variables':[{'name':'OVERAGE','value':guard}]}])
            with self.assertRaises(j.Hold):d.execute(book,lambda:self.host,True)
        self.host.submit.assert_not_called()

    def test_expected_errors_do_not_push(self):
        for status,code,msg,expected in [(500,'InternalError','Out of host capacity.',j.EMPTY),
                                        (429,'TooManyRequests','retry',j.THROTTLE)]:
            self.host.submit.side_effect=oci.exceptions.ServiceError(status,code,{},msg)
            self.call()
            self.journal.record.assert_called_with(self.entry,expected,'closed')
        self.push.assert_not_called()

    def test_halt_dedup(self):
        for _ in range(3):d.notify(self.journal,self.entry,'hold')
        self.push.assert_called_once_with('hold')

    def test_404_owner_declaration(self):
        host=m.Host.__new__(m.Host)
        host.c={'exclusive_free':True,'allow_unavailable_plan':True}
        host.root='test'
        host.billing=Mock()
        host.billing.list_subscriptions.side_effect=oci.exceptions.ServiceError(404,'NotAuthorizedOrNotFound',{},'')
        host.budget()
        host.c['exclusive_free']=False
        with self.assertRaises(j.Hold):host.budget()

    def test_paid_or_unknown_plan(self):
        host=m.Host.__new__(m.Host)
        host.root='test'
        host.billing=Mock()
        for value in ('PAID','',None):
            host.billing.list_subscriptions.return_value=Obj(has_next_page=False,
                        data=Obj(items=[Obj(plan_type=value,upgrade_state=None)]))
            with self.assertRaises(j.Hold):host.budget()

    def test_existing_disk_or_vm(self):
        host=m.Host.__new__(m.Host)
        host.budget=Mock()
        host.root='test'
        host.ad='primary'
        host.c={'min_scopes':1}
        host.identity,host.vm,host.storage=Mock(),Mock(),Mock()
        for i in (1,2,3):
            with patch.object(m,'pages',side_effect=[[]]*i+[[Obj(lifecycle_state='ACTIVE')]]):
                with self.assertRaises(j.Hold):host.inventory()

    def test_limit_and_idempotency(self):
        host=m.Host.__new__(m.Host)
        host.root='test'
        host.ad='a'
        host.no_retry=oci.retry.NoneRetryStrategy()
        host.c=dict(ssh='test',ssh_digest=j.digest('test'),init='a',init_digest=j.digest('a'),
                    name='demo',ip='192.0.2.3',journal='demo/private')
        host.vm=Mock()
        image=Obj(compartment_id=None,lifecycle_state='AVAILABLE',display_name='Canonical-Ubuntu-24.04-aarch64',id='image')
        with patch.object(m,'pages',return_value=[image]):
            vm=host.plan('network')
        host.validate(vm,'network')
        host.vm.launch_instance.return_value=Obj(data=Obj(shape=m.SHAPE,id='machine',compartment_id='test'))
        host.submit(vm,j.slot(T))
        self.assertEqual(host.vm.launch_instance.call_args.kwargs['opc_retry_token'],
                         j.digest('demo/private-a1-'+j.slot(T)))
        self.assertIsInstance(host.vm.launch_instance.call_args.kwargs['retry_strategy'],oci.retry.NoneRetryStrategy)
        for k,a,val in ((vm.shape_config,'memory_in_gbs',12),(vm.shape_config,'ocpus',2),
                        (vm.source_details,'boot_volume_size_in_gbs',100),(vm.create_vnic_details,'assign_ipv6_ip',True)):
            original=getattr(k,a)
            setattr(k,a,val)
            with self.assertRaises(j.Hold):host.validate(vm,'network')
            setattr(k,a,original)
