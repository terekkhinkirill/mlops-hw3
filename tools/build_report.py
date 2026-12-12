"""Rebuild the final report solely from already saved measurements."""
import subprocess
import sys
import json

from runtime import ROOT
from judge import judgment_directory

paths=[]
freeze=json.loads((ROOT/'artifacts/experiment-freeze.json').read_text())
for config in ['baseline','candidate']:
    for split,count in [('eval',48),('own',24),('extra',2)]:
        candidates=sorted(path for path in (ROOT/'artifacts/eval').glob(f'*-{config}-{split}') if json.loads((path/'manifest.json').read_text())['config']['config_hash']==freeze[config]['config_hash'])
        if not candidates:
            raise SystemExit('Missing measurement run: '+config+' '+split)
        directory=candidates[-1]
        attempts=list(directory.glob('*-r*.json'))
        if len(attempts)!=count or not all((directory/'judgments'/path.name).exists() for path in attempts):
            raise SystemExit('Run or judging incomplete: '+str(directory))
        paths.append(str(directory))
for command in [
    ['tools/recheck_citations.py'],
    ['tools/summarize.py','--judgment-name','judgments',*paths],
    ['tools/prepare_review.py'],
    ['tools/render_report.py'],
    ['tools/check_artifacts.py'],
]:
    subprocess.run([sys.executable,*command],cwd=ROOT,check=True)
print('Report rebuilt from saved evidence; no LLM calls')
