"""Rebuild the final report solely from already saved measurements."""
import subprocess
import sys

from runtime import ROOT

paths=[]
for config in ['baseline','candidate']:
    for split,count in [('eval',48),('own',24),('extra',2)]:
        candidates=sorted((ROOT/'artifacts/eval').glob(f'*-{config}-{split}'))
        if not candidates:
            raise SystemExit('Missing measurement run: '+config+' '+split)
        directory=candidates[-1]
        attempts=list(directory.glob('*-r*.json'))
        if len(attempts)!=count or not all((directory/'judgments'/path.name).exists() for path in attempts):
            raise SystemExit('Run or judging incomplete: '+str(directory))
        paths.append(str(directory))
for command in [
    ['tools/recheck_citations.py'],
    ['tools/summarize.py',*paths],
    ['tools/prepare_review.py'],
    ['tools/render_report.py'],
    ['tools/check_artifacts.py'],
]:
    subprocess.run([sys.executable,*command],cwd=ROOT,check=True)
print('Report rebuilt from saved evidence; no LLM calls')
