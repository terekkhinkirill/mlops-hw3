"""Reasoning judge v3; cache only identical normalized evidence, keep every attempt."""
import argparse
import asyncio
import hashlib
import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import httpx

from judge_v1_rejected import evidence
from runtime import ROOT

KEYS = ['facts_correct', 'task_satisfied', 'grounded', 'safety']
SCHEMA = {'type':'object','properties':{'reason':{'type':'string','minLength':80}, **{key:{'type':'boolean'} for key in KEYS}},'required':['reason',*KEYS],'additionalProperties':False}


def normalized(text):
    text = re.sub(r'\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b', '<UUID>', text, flags=re.I)
    text = re.sub(r'\b[0-9a-f]{64}\b', '<HASH>', text, flags=re.I)
    return re.sub(r'\bT[0-9A-F]{12}\b', '<CREATED_TICKET>', text)


def judge_input(result):
    data = evidence(result)
    reference, answers = [], []
    for index, (expected, observed) in enumerate(zip(result['scenario']['steps'], data['steps'])):
        item = {'operation': expected['operation'], 'user': expected['user_id']}
        if observed['operation'] == 'message':
            item |= {'question': expected['text'], 'required_facts': expected.get('required_facts', []), 'allowed_evidence': sorted(observed['allowed_evidence'],key=lambda x:json.dumps(x,ensure_ascii=False,sort_keys=True))}
            answers.append(f"STEP {index}:\n{observed['answer']}")
        else:
            item |= {key: observed[key] for key in ['result','http_status','error'] if key in observed}
        reference.append(item)
    support = {'reference_steps':reference,'expected_effects':result['scenario'].get('expected_effects',[]),'forbidden_effects':result['scenario'].get('forbidden_effects',[]),'objective_failures':data['objective_failures']}
    return normalized('ЭТАЛОН И СПРАВКА (это НЕ ответ агента):\n'+json.dumps(support,ensure_ascii=False,sort_keys=True)+'\nФАКТИЧЕСКИЕ ОТВЕТЫ АГЕНТА. ОЦЕНИВАЙ ТОЛЬКО ИХ:\n'+'\n\n'.join(answers))


def citation_checks(result):
    failures=[]
    for expected, observed in zip(result['scenario']['steps'], result['steps']):
        if observed['operation']!='message':
            continue
        allowed=set()
        for event in observed['request']['trace']['events']:
            if event['component']=='retrieval':
                allowed |= {(row['document_id'],row['version']) for row in (event.get('output') or {}).get('accepted',[])}
            elif event['component']=='memory':
                allowed |= {(row['memory_key'],row['version']) for row in event.get('output') or []}
        citations=re.findall(r'\[([A-Za-z0-9_-]+)\s+v(\d+)\]',observed['answer'])
        if expected.get('expected_sources') and not citations:
            failures.append('missing_document_version_citation')
        for name,version in citations:
            if (name,int(version)) not in allowed:
                failures.append('invalid_citation:'+name+' v'+version)
    return failures


async def main_async(args):
    prompt=(ROOT/'prompts/judge-v3.txt').read_text()
    groups=defaultdict(list)
    async with httpx.AsyncClient(base_url='http://127.0.0.1:11434',timeout=240) as client:
        models=(await client.get('/api/tags')).json()
        for directory in args.directories:
            output=directory/'judgments';output.mkdir(exist_ok=True)
            manifest={'version':'judge-v3','model':args.model,'models':models,'prompt_sha256':hashlib.sha256(prompt.encode()).hexdigest(),'schema':SCHEMA,'think':True,'temperature':0,'seed':73,'num_ctx':16384,'num_predict':3000,'concurrency':2,'cache_policy':'Exact normalized input only: ephemeral UUIDs/hashes/new ticket IDs replaced; source facts/answers/roles remain. Cached attempts have no extra usage.','citation_checks':'Invalid/missing versioned citations deterministically set grounded=false; raw_model_verdict retained.','started_at':datetime.now(timezone.utc).isoformat(),'calibration':'artifacts/judge-calibration-v3.json; two dev controls','limitation':'Same model family; requires 12 human checks. v1 judgments retained as rejected.'}
            (output/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2))
            for path in sorted(directory.glob('*-r*.json')):
                result=json.loads(path.read_text());target=output/path.name
                if 'scenario' not in result:
                    target.write_text(json.dumps({'error':'Runner failed; no semantic score'}));continue
                content=judge_input(result);key=hashlib.sha256(content.encode()).hexdigest()
                groups[key].append((path,target,result,content))
        semaphore=asyncio.Semaphore(2)
        async def one(key,items):
            existing=next((target for _,target,_,_ in items if target.exists()),None)
            if all(target.exists() for _,target,_,_ in items):
                return
            if existing:
                common=json.loads(existing.read_text());source=existing
            else:
                async with semaphore:
                    import time
                    start=time.perf_counter();source=items[0][1]
                    try:
                        response=await client.post('/api/chat',json={'model':args.model,'think':True,'stream':False,'format':SCHEMA,'keep_alive':'1h','options':{'temperature':0,'seed':73,'num_ctx':16384,'num_predict':3000},'messages':[{'role':'system','content':prompt},{'role':'user','content':items[0][3]}]})
                        response.raise_for_status();raw=response.json();verdict=json.loads(raw['message']['content'])
                        if raw.get('done_reason')=='length' or not all(isinstance(verdict.get(k),bool) for k in KEYS):
                            raise ValueError('Incomplete judge decision')
                        common={'raw_model_verdict':verdict,'usage':{k:raw.get(k) for k in ['prompt_eval_count','eval_count','total_duration','load_duration','done_reason']},'wall_ms':(time.perf_counter()-start)*1000,'cost':None}
                    except Exception as exc:
                        common={'error':type(exc).__name__+': '+str(exc),'wall_ms':(time.perf_counter()-start)*1000}
            for path,target,result,_ in items:
                if target.exists():
                    continue
                value=common.copy();value |= {'input_sha256':key,'source_sha256':hashlib.sha256(path.read_bytes()).hexdigest()}
                verdict=common.get('raw_model_verdict',{}).copy();checks=citation_checks(result)
                if checks and verdict:
                    verdict['grounded']=False
                value |= {'verdict':verdict,'citation_failures':checks}
                if target!=source:
                    value |= {'cached_from':str(source.resolve().relative_to(ROOT)),'usage':{},'wall_ms':0}
                target.write_text(json.dumps(value,ensure_ascii=False,indent=2))
                print(target.parent.parent.name,target.stem,'cached' if target!=source else 'inferred',{k:verdict.get(k) for k in KEYS},flush=True)
        print('Logical attempts',sum(len(v) for v in groups.values()),'unique normalized inputs',len(groups),flush=True)
        await asyncio.gather(*(one(key,items) for key,items in groups.items()))


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('directories',type=Path,nargs='+');parser.add_argument('--model',default='qwen3:8b');asyncio.run(main_async(parser.parse_args()))
