"""Reapply the deterministic citation rule; preserves the actual model verdict/usage."""
import json
from runtime import ROOT
from judge import citation_checks

count=0
for directory in (ROOT/'artifacts/eval').glob('*'):
    output=directory/'judgments'
    if not output.exists():
        continue
    for path in output.glob('*-r*.json'):
        value=json.loads(path.read_text())
        if not value.get('raw_model_verdict'):
            continue
        result=json.loads((directory/path.name).read_text())
        checks=citation_checks(result)
        verdict=value['raw_model_verdict'].copy()
        if checks:
            verdict['grounded']=False
        value |= {'verdict':verdict,'citation_failures':checks,'citation_validator_version':'2-hyphenated-identifiers'}
        path.write_text(json.dumps(value,ensure_ascii=False,indent=2));count+=1
print('Checked citation validity for',count,'attempts; no model calls')
