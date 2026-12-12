"""Frozen v1.1 replay. Keep previous measurements and every failed attempt."""
import hashlib
import json
import os
import platform
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from runtime import ROOT,load_env
sys.path.insert(0,str(ROOT))
from nimbus.config import configuration


def main():
    load_env()
    directory=ROOT/'artifacts/repeat-v1.1'
    manifest_path=directory/'manifest.json'
    if manifest_path.exists():
        raise SystemExit('A frozen replay already exists; choose a fresh scope rather than overwrite it')
    directory.mkdir(parents=True,exist_ok=True)
    files=sorted({*list((ROOT/'nimbus').glob('*.py')),*list((ROOT/'configs').glob('*.json')),*list((ROOT/'prompts').glob('*.txt')),*list((ROOT/'data').glob('*.jsonl')),ROOT/'data/service_state.json',ROOT/'nimbus/schema.sql',ROOT/'requirements.lock',ROOT/'tools/evaluate.py',ROOT/'tools/judge.py',ROOT/'tools/summarize.py',ROOT/'tools/demonstrate.py',Path(__file__).resolve()})
    manifest={'frozen_at':datetime.now(timezone.utc).isoformat(),'status':'running','code_commit':subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip(),'baseline':configuration('baseline'),'candidate':configuration('candidate'),'files':{str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in files},'protocol':'Same 24 eval + 12 own + 1 extra, twice/config; sequential baseline then candidate. Judge-v4 exact IDs, same judge-v3 rubric. No agent tuning during run. New human review required.','host':{'system':platform.system(),'machine':platform.machine(),'python':platform.python_version()},'steps':[],'runs':[],'human_review':'reports/repeat-v1.1/human_review.json'}
    def save():manifest_path.write_text(json.dumps(manifest,ensure_ascii=False,indent=2))
    def command(args):
        for name,expected in manifest['files'].items():
            if hashlib.sha256((ROOT/name).read_bytes()).hexdigest()!=expected:
                raise RuntimeError('Frozen input changed: '+name)
        row={'command':args,'started_at':datetime.now(timezone.utc).isoformat()};manifest['steps'].append(row);save()
        result=subprocess.run([sys.executable,*args],cwd=ROOT)
        row.update(exit_code=result.returncode,finished_at=datetime.now(timezone.utc).isoformat());save()
        return result.returncode
    save()
    try:
        for config in ['baseline','candidate']:
            for split in ['eval','own','extra']:
                before=set((ROOT/'artifacts/eval').glob(f'*-{config}-{split}'))
                command(['tools/evaluate.py','--config',config,'--split',split,'--repeats','2'])
                added=set((ROOT/'artifacts/eval').glob(f'*-{config}-{split}'))-before
                if len(added)!=1:raise RuntimeError('Could not bind exactly one scenario run')
                manifest['runs'].append(str(added.pop().relative_to(ROOT)));save()
        command(['tools/demonstrate.py','--output','artifacts/repeat-v1.1/demo.json'])
        command(['tools/judge.py',*manifest['runs']])
        command(['tools/summarize.py','--judgment-name','judgments-v4','--human-review',manifest['human_review'],'--output','artifacts/repeat-v1.1/quality-summary.json',*manifest['runs']])
        manifest['status']='measurements_completed';save()
    except BaseException as exc:
        manifest.update(status='interrupted',error=type(exc).__name__+': '+str(exc));save();raise
    print('Replay measurements saved:',manifest_path,flush=True)


if __name__=='__main__':main()
