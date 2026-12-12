"""Reasoning judge v4; exact evidence and versioned cache, keep every attempt."""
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
    # Keep referential integrity: a made-up UUID must not alias a real proposal.
    return text


def cache_key(content, method):
    payload=json.dumps({'evidence':content,'method':method},ensure_ascii=False,sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def judgment_directory(directory):
    current=directory/'judgments-v4'
    return current if current.exists() else directory/'judgments'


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
    if not re.fullmatch(r'[A-Za-z0-9_.-]+',args.output_name):
        raise ValueError('Output name must be a directory basename')
    async with httpx.AsyncClient(base_url='http://127.0.0.1:11434',timeout=240) as client:
        models=(await client.get('/api/tags')).json()
        model_digest=next((m.get('digest') for m in models.get('models',[]) if m['name'] in {args.model,args.model+':latest'}),None)
        if not model_digest:
            raise RuntimeError('Selected judge model is not installed')
        method={'version':'judge-v4','model':args.model,'digest':model_digest,'prompt_sha256':hashlib.sha256(prompt.encode()).hexdigest(),'schema':SCHEMA,'think':True,'temperature':0,'seed':73,'num_ctx':16384,'num_predict':3000}
        for directory in args.directories:
            output=directory/args.output_name;output.mkdir(exist_ok=True)
            manifest={**method,'models':models,'concurrency':2,'cache_policy':'Exact evidence including all IDs; key binds model digest, prompt, schema and generation settings. Cached attempts have no extra usage.','citation_checks':'Invalid/missing versioned citations deterministically set grounded=false; raw_model_verdict retained.','started_at':datetime.now(timezone.utc).isoformat(),'calibration':'artifacts/judge-calibration-v3.json; rubric unchanged, cache corrected after review','limitation':'Same model family; human review required. Historical v3 is retained separately.'}
            manifest_path=output/'manifest.json'
            if manifest_path.exists():
                previous=json.loads(manifest_path.read_text())
                if any(previous.get(k)!=v for k,v in method.items()):
                    raise ValueError('Judge method changed; choose a fresh --output-name')
            else:
                manifest_path.write_text(json.dumps(manifest,ensure_ascii=False,indent=2))
            for path in sorted(directory.glob('*-r*.json')):
                result=json.loads(path.read_text());target=output/path.name
                if 'scenario' not in result:
                    target.write_text(json.dumps({'error':'Runner failed; no semantic score'}));continue
                content=judge_input(result);key=cache_key(content,method)
                if target.exists():
                    previous=json.loads(target.read_text())
                    if previous.get('input_sha256')!=key or previous.get('source_sha256')!=hashlib.sha256(path.read_bytes()).hexdigest():
                        raise ValueError('Cached judgment does not match input/method: '+str(target))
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
    parser=argparse.ArgumentParser();parser.add_argument('directories',type=Path,nargs='+');parser.add_argument('--model',default='qwen3:8b');parser.add_argument('--output-name',default='judgments-v4');asyncio.run(main_async(parser.parse_args()))
