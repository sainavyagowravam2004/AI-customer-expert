# System Design & Architecture (DESIGN.md)

## 1. End-to-End Architecture Diagram (Matches Code)
+---------------------------------------------------------------------------+
| Browser UI (Jinja2 + HTMX + Tailwind)                                     |
| /login | /go-live | /settings | /knowledge | /chat | /inbox | /evals      |
+-------------------------------------+-------------------------------------+
| HTTP + Session Cookie
v
+---------------------------------------------------------------------------+
| FastAPI Async Application (Python 3.14)                                   |
|  +-- Tenant Context Middleware (SET LOCAL app.current_business_id)        |
|  +-- Safety & PII Layer (app/core/pii.py, app/core/safety.py)             |
|  +-- Knowledge Brain API (app/knowledge/rag.py, app/knowledge/router.py)  |
|  +-- Ask & Teach Router (app/support/router.py)                           |
|  +-- Model Router & Cost Logger (app/core/models_catalog.py)              |
+------------------+----------------------------------+---------------------+
| SQLAlchemy 2.0 / AsyncPG         | HTTPS / Local HTTP
v                                  v
+-----------------------------------+  +------------------------------------+
| PostgreSQL 18 + pgvector 0.8.7    |  | Model Providers                    |
| - FORCE ROW LEVEL SECURITY        |  | - Claude (Opus/Sonnet/Haiku 5.5)   |
| - halfvec(768) HNSW + GIN FTS     |  | - Gemini (3.8/3 Flash, 2.5 Lite)   |
| - Postgres Background Job Queue   |  | - OpenRouter (Nemotron/Gemma/Qwen) |
+-----------------------------------+  | - Ollama Local (gemma4:e4b, qwen)  |
+------------------------------------+

## 2. Model Routing Choices (Proven by Eval Lab)
- **Job Tagging & Routing (`qwen3.5:4b` local / `Qwen 3.7 Flash`):** Classifies incoming queries (`{task_type, complexity}`) at $0.00–$0.03 per 1M tokens with <180ms latency.
- **Fact Retrieval (`qwen3.5:4b` / `Gemini 2.5 Flash-Lite`):** Extracts grounded snippets from hybrid RRF chunks without hallucinating.
- **Customer & Consultant Replies (`gemma4:e4b` local / `Gemini 3 Flash` / `Claude Sonnet 5.5`):** Delivers role-tailored answers (`Support Engineer`, `Support Executive`, `AI Consultant`) using cached system + instruction + skill prefixes.
- **Screenshot Reading (`gemma4:e4b` local / `Nemotron 3.5 Super VL`):** Extracts UI steps from help-center images at $0.00 per image.
- **Lesson Synthesis & Eval Judge (`Claude Opus 5.5`):** Reserved exclusively for turning human corrections into structured lessons/skills and judging complex answers.

## 3. How the 4 Planned Feature Ideas Fit In
1. **Visual Screenshot Step Annotator (`features/visual-screenshot-annotator.md`):** Hooks into `app/knowledge/rag.py` during sitemap crawling to index `<img>` tags via `gemma4:e4b` / `Nemotron 3.5 Super VL` into `page_images`.
2. **Proactive Knowledge Drift & Weekly Digest (`features/proactive-knowledge-drift-digest.md`):** Extends `app/worker.py` scheduled re-crawls (`Watch`/`Quarantined` URL states) to email weekly accuracy and cost reports.
3. **Live Embeddable Customer Support Widget (`features/live-embeddable-support-widget.md`):** Exposes a public token-scoped endpoint backed by `generate_grounded_reply` once `/go-live` Readiness Score >= 80.
4. **Automated CRM & Helpdesk Ticket Sync (`features/automated-crm-ticket-sync.md`):** Triggers outbound webhooks with masked PII whenever `detect_human_escalation()` flags angry, refund, or legal chats.

## 4. Failure Modes, Mitigations & What Comes Next
- **Database Outage:** PostgreSQL is the single source of truth; protected via Docker healthchecks, transactional rollbacks, and retry queues in `app/worker.py`.
- **Provider Rate Limits / Outages:** Free OpenRouter models fall back automatically across 2–3 backup models, and Local-Only mode (`gemma4:e4b` + `qwen3.5:4b`) keeps the entire app operational offline.
- **Prompt Injection & High-Risk Queries:** Deterministic regex + intent shields block 10/10 injection attacks and route all refund/legal/angry threads to human agents before LLM execution.
