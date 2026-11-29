# AI Tool Usage Log (AI_LOG.md)

## Tool Used
- **Single AI Coding Tool:** Cursor (end-to-end across architecture, PostgreSQL RLS migrations, FastAPI routes, HTMX templates, and test suites).

## 5 Most Useful Prompts Used
1. *"Design a PostgreSQL 18 schema with pgvector halfvec(768), GIN full-text search, and FORCE ROW LEVEL SECURITY filtered by app.current_business_id so tenant isolation is enforced at the database layer."*
2. *"Implement hybrid Reciprocal Rank Fusion search in app/knowledge/rag.py that combines halfvec cosine distance with PostgreSQL ts_rank_cd and excludes quarantined or archived URLs."*
3. *"Build deterministic safety guards in app/core/safety.py and app/core/pii.py that mask phone/card/SSN data before logging and escalate angry, refund, or legal customer messages to a human."*
4. *"Create an async model router in app/core/models_catalog.py covering all 14 required Claude, Gemini, OpenRouter, and local Ollama models with token estimation, fallback lists, and per-business cost logging."*
5. *"Write pytest integration tests verifying non-superuser app_user RLS isolation across two businesses, PII redaction, prompt-injection blocking, and human escalation triggers."*

## Example Where I Rejected the AI's Suggestion & Why
- **Rejected Suggestion:** The AI initially proposed verifying multi-tenant isolation in `pytest` using the default `postgres` database superuser connection.
- **Why Rejected & Fixed:** In PostgreSQL, superusers bypass Row-Level Security even when `FORCE ROW LEVEL SECURITY` is enabled, which would create a false-positive security test. I rejected that approach and configured a dedicated non-superuser `app_user` role in `docker/postgres/init/01-vector.sql` and `tests/test_capstone_requirements.py` so RLS isolation is genuinely enforced and verified.
