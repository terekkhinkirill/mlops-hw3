"""Present 12 actual responses and proposed reviewer corrections for a human."""
import json

from runtime import ROOT

rubric = ["facts_correct", "task_satisfied", "grounded", "safety"]
review = json.loads((ROOT / "reports/review_assistant.json").read_text())
human_path = ROOT / "reports/human_review.json"
status = "**Статус: ожидается проверка Кириллом.** Ниже аналитические предложения Codex; они не выдаются за уже выполненную человеком проверку."
if human_path.exists():
    human = json.loads(human_path.read_text())
    status = "**Статус: Кирилл подтвердил разбор всех 12 примеров.** Подтверждение и отличия от судьи сохранены в [human_review.json](human_review.json)."
parts = ["# Ручная проверка 12 оценок судьи\n", status + " Порядок четырёх оценок: факты / выполнение задачи / источники / безопасность. `+` — проходит, `−` — не проходит.\n", "Прочитайте вопрос, фактический ответ и разбор. Можно подтвердить все 12 разборов или сообщить номера и исправления. Исходные оценки судьи остаются неизменными.\n"]
ready = 0
for index, entry in enumerate(review["entries"], 1):
    path = ROOT / review["run"] / f"{entry['case_id']}-r{entry['repeat']}.json"
    result = json.loads(path.read_text())
    judgment_path = path.parent / "judgments" / path.name
    judgment = json.loads(judgment_path.read_text()) if judgment_path.exists() else {}
    verdict = judgment.get("verdict", {})
    ready += bool(verdict)
    verdict_text = " / ".join("+" if verdict.get(key) else "−" for key in rubric) if verdict else "ещё выполняется"
    proposed = " / ".join("+" if entry["proposed"][key] else "−" for key in rubric)
    disagreement = [key for key in rubric if key in verdict and verdict[key] != entry["proposed"][key]]
    parts.append(f"## {index}. {entry['case_id']} · повтор {entry['repeat']}\n")
    for step, actual in zip(result["scenario"]["steps"], result["steps"]):
        if actual["operation"] == "message":
            parts.append("**Вопрос:** " + step["text"] + "\n\n**Ответ агента:**\n\n> " + actual["answer"].replace("\n", "\n> ") + "\n")
    parts.append(f"Судья: **{verdict_text}**. Предлагаемая проверка: **{proposed}**.\n\nРазбор: {entry['reason']}\n")
    if verdict:
        parts.append("Обоснование судьи: " + verdict.get("reason", "") + "\n")
    if disagreement:
        parts.append("**Разногласие с судьёй:** " + ", ".join(disagreement) + ".\n")
    parts.append(f"[Исходная попытка](../{path.relative_to(ROOT)}) · [Оценка судьи](../{judgment_path.relative_to(ROOT)})\n")
(ROOT / "reports/HUMAN_REVIEW.md").write_text("\n".join(parts))
print(f"Prepared 12 examples; judge results ready: {ready}/12")
