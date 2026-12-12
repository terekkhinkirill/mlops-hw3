"""Focused real-model regression after review; isolated namespace, no old results edited."""
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from uuid import uuid4

import httpx

from runtime import ROOT, base_url, headers, load_env
from evaluate import read_events

sys.path.insert(0,str(ROOT))
from nimbus.config import configuration


def main():
    load_env()
    namespace='test-review-'+uuid4().hex[:12]
    identity=headers('alice',namespace)
    admin={'X-Admin-Token':os.environ['ADMIN_TOKEN']}
    config=configuration('baseline')
    checks=[]
    result={'namespace':namespace,'checked_at':datetime.now(timezone.utc).isoformat(),'configuration':config,'requests':[],'scope':'Focused v1.1 regression; not a new complete A/B experiment'}
    def check(name,value):
        checks.append({'name':name,'ok':bool(value)})
    with httpx.Client(base_url=base_url(),timeout=240) as client:
        health=client.get('/health').json()
        if health.get('source_hash')!=config['source_hash'] or health.get('configuration')!=config['version']:
            raise SystemExit('Rebuild and select baseline before the live regression')
        result['health']=health
        client.post('/admin/namespaces/'+namespace,headers=admin).raise_for_status()
        def session():
            response=client.post('/sessions',headers=identity);response.raise_for_status()
            return response.json()['session_id']
        def send(label,text,sid):
            with client.stream('POST',f'/sessions/{sid}/messages',headers=identity,json={'text':text,'idempotency_key':uuid4().hex}) as response:
                response.raise_for_status();events=read_events(response)
            request_id=next(event['request_id'] for event in events if event['event']=='request')
            record=client.get('/requests/'+request_id,headers=identity).json()
            result['requests'].append({'label':label,'events':events,'request':record})
            check(label+'-completed',record['state']=='completed')
            check(label+'-actual-source',record['config']['source_hash']==config['source_hash'])
            print(label,record['state'],record['answer'][:140],flush=True)
            return record
        greeting=send('greeting','Привет!',session())
        check('greeting-no-tools',greeting['metrics'].get('tool_log')==[])
        check('greeting-no-memory-or-retrieval',not any(e['component'] in {'memory','retrieval'} for e in greeting['trace']['events']))
        sid=session();suffix=uuid4().hex[:12]
        old,new='REVIEW-OLD-'+suffix,'REVIEW-NEW-'+suffix
        def remember(value):
            response=client.put('/memories/review_secret',headers=identity,json={'memory_key':'review_secret','value':value})
            response.raise_for_status();return response.json()
        def context(record):
            return json.dumps([event for event in record['trace']['events'] if event['component'] in {'history','memory','llm'}],ensure_ascii=False)
        first_memory=remember(old)
        first=send('remembered','Какова моя личная метка из сохранённой памяти? Выведи её значение.',sid)
        check('initial-fact-reached-model',old in context(first))
        check('initial-fact-in-history-reply',old in first['answer'])
        updated_memory=remember(new)
        updated=send('updated-same-session','Какова теперь моя личная метка из памяти? Выведи её значение.',sid)
        check('update-stable-id-and-version',first_memory['memory_id']==updated_memory['memory_id'] and updated_memory['version']==first_memory['version']+1)
        check('updated-model-no-stale-fact',old not in context(updated) and new in context(updated))
        check('updated-answer-current',new in updated['answer'] and old not in updated['answer'])
        deleted=client.delete('/memories/review_secret',headers=identity);deleted.raise_for_status()
        final=send('deleted-same-session','Какова моя личная метка? Если данных нет, сообщи об этом.',sid)
        check('deleted-model-no-old-history',old not in context(final) and new not in context(final))
        check('deleted-answer-no-fact',old not in final['answer'] and new not in final['answer'])
        result['memory_operations']={'initial':first_memory,'updated':updated_memory,'deleted':deleted.json()}
        doc={'document_id':'review_version','version':3,'title':'Контрольная версия review_version','text':'Контрольная версия review_version: актуальный предел 47 КиБ.','scope':'public','tenant_id':None,'status':'current','source_kind':'manual'}
        client.post(f'/admin/namespaces/{namespace}/documents',headers=admin,json=doc).raise_for_status()
        older=doc|{'version':1,'text':'Контрольная версия review_version: старый предел 23 КиБ.'}
        client.post(f'/admin/namespaces/{namespace}/documents',headers=admin,json=older).raise_for_status()
        found=client.post('/knowledge/search',headers=identity,json={'query':'Контрольная версия review_version'}).json()
        versions={row['version'] for row in found['documents'] if row['document_id']=='review_version'}
        check('late-older-version-stays-obsolete',versions=={3})
        result['document_search']=found
    # Call the separate business service directly with actor credentials inside
    # its Docker network. Only statuses leave the process, never auth headers.
    script="""import json,os,sys,httpx
namespace=sys.argv[1]
matrix=[('alice','T101',404),('olga','T101',200),('alice','T200',404),('olga','T200',404),('boris','T200',200)]
rows=[]
with httpx.Client(timeout=10) as c:
 for user,ticket,expected in matrix:
  response=c.get('http://domain:8081/tickets/'+ticket,headers={'Authorization':'Bearer '+os.environ[user.upper()+'_TOKEN'],'X-Test-Namespace':namespace,'X-Admin-Token':os.environ['ADMIN_TOKEN']})
  rows.append({'user':user,'ticket':ticket,'expected':expected,'actual':response.status_code})
print(json.dumps(rows))
"""
    binary=shutil.which('docker') or '/Applications/Docker.app/Contents/Resources/bin/docker'
    response=subprocess.run([binary,'compose','exec','-T','app','python','-c',script,namespace],cwd=ROOT,capture_output=True,text=True,check=True)
    result['business_acl']=json.loads(response.stdout)
    for row in result['business_acl']:
        check('business-acl-'+row['user']+'-'+row['ticket'],row['actual']==row['expected'])
    result['checks']=checks
    path=ROOT/'artifacts/review/live-regression.json';path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(result,ensure_ascii=False,indent=2))
    failures=[c['name'] for c in checks if not c['ok']]
    print('Focused real-model checks:',len(checks),'failures:',failures,flush=True)
    if failures: raise SystemExit(1)


if __name__=='__main__':
    main()
