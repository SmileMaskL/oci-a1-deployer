"""Offline policy tests. No cloud credentials or network required."""
import datetime as dt
import os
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
