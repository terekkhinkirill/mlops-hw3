"""Record an explicit human confirmation; never run before receiving it."""
import argparse
import hashlib
import json
from datetime import datetime, timezone

from runtime import ROOT

parser=argparse.ArgumentParser()
parser.add_argument('--confirmed',action='store_true',required=True)
args=parser.parse_args()
review=json.loads((ROOT/'reports/review_assistant.json').read_text())
records=[]
for entry in review['entries']:
    path=ROOT/review['run']/f"{entry['case_id']}-r{entry['repeat']}.json"
    judgment_path=path.parent/'judgments'/path.name
    judgment=json.loads(judgment_path.read_text())
    actual=judgment['verdict']
    disagreement=[key for key,value in entry['proposed'].items() if actual[key]!=value]
    records.append(entry|{'source_sha256':hashlib.sha256(path.read_bytes()).hexdigest(),'judge_verdict':actual,'disagreement':disagreement,'human_verdict':entry['proposed']})
output={'reviewer':'Кирилл Терехин','confirmed_at':datetime.now(timezone.utc).isoformat(),'status':'human_confirmed','confirmation_source':'Explicit user confirmation in Codex chat after viewing reports/HUMAN_REVIEW.md','scope':'Twelve examples only; not a claim of human review of all scenario attempts','entries':records,'disagreement_cases':sum(bool(row['disagreement']) for row in records),'human_full_successes':sum(all(row['human_verdict'].values()) for row in records),'judge_full_successes':sum(all(row['judge_verdict'][key] for key in row['human_verdict']) for row in records)}
(ROOT/'reports/human_review.json').write_text(json.dumps(output,ensure_ascii=False,indent=2))
print('Recorded twelve human-confirmed reviews; disagreements',output['disagreement_cases'])
