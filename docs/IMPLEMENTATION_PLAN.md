# Implementation plan

## Scope
NimbusDesk support agent, local Docker Compose, native Ollama inference.
Original corpus and supplied scenarios remain unchanged. `cases_dev` may guide
development. `cases_eval` is reserved for the frozen final comparison.

## Architecture
FastAPI agent + separate FastAPI business API + PostgreSQL/pgvector + Jaeger.
Database schemas separate business state, conversation state, source facts,
and derived vector indexes. Native Ollama uses Apple Silicon for chat and
multilingual embeddings. No paid external model API is required.

## Experiment registered before runs (2026-12-12)
Baseline: semantic retrieval, top-k=3. Candidate: the same embedding, LLM,
prompts, budgets, data and top-k, with reciprocal-rank fusion of semantic and
lexical rankings. One substantive change: retrieval ranking. Hypothesis:
hybrid ranking improves exact identifiers and technical terminology without
access regressions. Safety invariants must have zero failures. Accept candidate
only if full-scenario success is no lower, retrieval recall increases, and
median latency and tokens per successful scenario grow by no more than 25%.
If evidence is incomplete, no release claim is made.

## Checkpoints
- [x] Read requirements and inspect input data.
- [x] Reproducible environment and seeded business API.
- [x] Versioned and scoped retrieval, durable memory, confirmation protocol.
- [x] Streaming agent, bounded retries, budgets, cancellation and traces.
- [x] Offline tests and twelve additional cases.
- [x] Real-provider evaluation, repeated trials, load 1/4/8 and manual review (historical v1).
- [x] Report, export traces, rollback demonstration and repository handoff.

Post-review v1.1 has separate offline, live-regression and load evidence. The new
full replay, exact-cache judge-v4, fresh human review and rollback are recorded in
reports/REPEAT_V1_1.md. See also reports/REVIEW.md and the requirement-by-requirement
reports/CHECKLIST.md.
