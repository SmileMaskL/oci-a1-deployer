"""Read the pinned journal for an existing appointment. No cloud permissions."""
import json,sys,os,time,re,urllib.request,datetime as dt
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent))
from ledger import Ledger,NoRedirect,EMPTY,check,now,stamp,slot,signature

def confirm(log,clock):
    cfg=log.cfg
    target=stamp(cfg['appointment'])
    check(target<=clock<target+dt.timedelta(hours=12) and slot(target))
    marker='push_report_'+slot(target)
    anchor=log.api('/issues/'+str(len(cfg['anchors'])))
    check(signature(anchor)==cfg['anchors'][-1] and marker in cfg['messages'])
    if log.noted(anchor,marker):return
    rows,_=log.inspect()
    row,=[r for r in rows if slot(stamp(r['created_at']))==slot(target)]
    check(row['state']=='closed' and row['body']==EMPTY and
          target <= stamp(row['created_at']) <= stamp(row['closed_at']) <= clock)
    check(log.noted(row,'empty') and log.noted(row,'push_hold'))
    check(not log.noted(anchor,marker))
    return anchor,marker,stamp(row['closed_at'])

def post(t,topic):
    check(re.fullmatch('[a-z2-9]{28}',topic))
    body=dict(topic=topic,title='A1 신청 결과 정정',
              message=f'{t:%H시 %M분 %S초} (한국시간) 용량 부족으로 서버가 생성되지 않았습니다. 결과 안내 중 보류 알림이 발송됐습니다. 자동 재시도 예약은 유지됩니다. 수동 신청은 필요 없습니다.')
    url='https://ntfy.sh/'
    req=urllib.request.Request(url,data=json.dumps(body,ensure_ascii=False).encode(),headers={'Content-Type':'application/json'})
    with urllib.request.build_opener(NoRedirect).open(req,timeout=15) as r:
        reply=json.load(r)
        check(r.status==200 and r.geturl()==url and reply.get('event')=='message' and reply.get('id')
              and reply.get('topic')==topic and reply.get('message')==body['message'])
def deliver(log,publish,clock=now):
    prepared=confirm(log,clock())
    if not prepared:return
    anchor,marker,when=prepared
    publish(when)
    print('Delivery accepted.',flush=True)
    log.note(anchor,marker)
    check(log.noted(anchor,marker))

def main():
    cfg=json.loads(os.environ.pop('PROFILE'))
    check(os.environ['GITHUB_EVENT_NAME']=='workflow_dispatch' and os.environ['GITHUB_RUN_ATTEMPT']=='1'
        and os.environ['GITHUB_ACTOR_ID']==os.environ['GITHUB_REPOSITORY_OWNER_ID']==str(cfg['owner_id'])
        and os.environ['GITHUB_REPOSITORY_ID']==str(cfg['project_id']) and os.environ['REVIEWED']==cfg['release']
        and os.environ['GITHUB_SHA']==os.environ['RECEIPT_PIN'] and os.environ.get('RUNNER_DEBUG')!='1')
    log=Ledger(cfg,os.environ.pop('LEDGER_ACCESS'))
    topic=os.environ.pop('PHONE_TOPIC')
    deliver(log,lambda when:post(when,topic))
if __name__=='__main__':
    try:
        main()
        print('Receipt checked.')
    except Exception:
        print('Receipt requires review.')
        sys.exit(1)
