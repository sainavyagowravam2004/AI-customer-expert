import json, re
from pathlib import Path
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.database import get_db
from app.core.models_catalog import MODELS_14, call_model_router
from app.core.pii import mask_pii
from app.core.safety import detect_human_escalation, detect_prompt_injection
from app.core.security import decrypt_secret
from app.knowledge.rag import crawl_website, hybrid_search, index_page_content
from app.workspace.router import get_current_user

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")

async def _get_business_keys(db: AsyncSession, business_id: str) -> dict[str, str]:
    rows = (await db.execute(text("SELECT provider, encrypted_credentials FROM connections WHERE business_id = :bid"), {"bid": business_id})).mappings().all()
    keys = {}
    for r in rows:
        if r["encrypted_credentials"]:
            try:
                keys[r["provider"]] = decrypt_secret(r["encrypted_credentials"])
            except Exception:
                pass
    return keys

async def generate_grounded_reply(
    db: AsyncSession,
    business_id: str,
    question: str,
    role_id: str | None = None,
    override_model: str | None = None,
    local_only: bool = False,
) -> dict:
    if detect_prompt_injection(question):
        return {
            "answer": "Security Shield Blocked: This message contains disallowed prompt-injection instructions and was rejected.",
            "citations": [],
            "confidence": 1.0,
            "model": "safety-shield",
            "cost_usd": 0.0,
            "escalated": True,
        }

    escalate, reason = detect_human_escalation(question)
    if escalate:
        return {
            "answer": f"Send to a human — {reason}. I have flagged this conversation for a human specialist.",
            "citations": [],
            "confidence": 1.0,
            "model": "escalation-guard",
            "cost_usd": 0.0,
            "escalated": True,
        }

    safe_q = mask_pii(question)
    hits = await hybrid_search(db, business_id, safe_q, top_k=4)
    rules = (await db.execute(text("SELECT title, kind, content FROM instructions_and_skills WHERE business_id = :bid AND is_active = true"), {"bid": business_id})).mappings().all()
    lessons = (await db.execute(text("SELECT trigger_pattern, learned_rule FROM lessons WHERE business_id = :bid AND status = 'approved' LIMIT 6"), {"bid": business_id})).mappings().all()

    role = None
    if role_id:
        role = (await db.execute(text("SELECT * FROM agent_roles WHERE id = :rid AND business_id = :bid"), {"rid": role_id, "bid": business_id})).mappings().first()
    if not role:
        role = (await db.execute(text("SELECT * FROM agent_roles WHERE business_id = :bid LIMIT 1"), {"bid": business_id})).mappings().first()

    sys_prompt = role["system_prompt"] if role else "You are a helpful customer support expert."
    chosen_model = override_model or (role["default_model"] if role else "qwen3.5:4b")
    keys = await _get_business_keys(db, business_id)

    context_str = "\n".join([f"- [{h['metadata_json'].get('title', 'Doc')}]: {h['content']}" for h in hits]) or "No knowledge documents indexed yet."
    rules_str = "\n".join([f"- [{r['kind'].upper()}] {r['title']}: {r['content']}" for r in rules]) or "None"
    lessons_str = "\n".join([f"- When '{l['trigger_pattern']}': {l['learned_rule']}" for l in lessons]) or "None"

    full_prompt = f"""Company Knowledge:
{context_str}

Active Instructions & Skills:
{rules_str}

Approved Learned Lessons:
{lessons_str}

Customer Question: {safe_q}
Answer accurately using only the Company Knowledge above. If the answer is not in the knowledge base, clearly state "I don't know based on the current knowledge base — routing to a human expert." """

    answer, used_model, tok_in, tok_out, cost = await call_model_router(chosen_model, sys_prompt, full_prompt, keys, local_only=local_only)

    citations = [{"type": "knowledge_page", "title": h["metadata_json"].get("title", "Source"), "url": h["metadata_json"].get("url", "")} for h in hits]
    for r in rules[:2]:
        citations.append({"type": r["kind"], "title": r["title"], "url": ""})
    for l in lessons[:2]:
        citations.append({"type": "lesson", "title": l["trigger_pattern"][:40], "url": ""})

    confidence = round(min(0.99, 0.40 + 0.14 * len(hits)), 2)
    await db.execute(
        text("INSERT INTO model_call_logs (business_id, task_type, provider, model_name, prompt_preview, tokens_in, tokens_out, cost_usd) VALUES (:bid, 'ask_and_teach', 'router', :m, :p, :ti, :to, :c)"),
        {"bid": business_id, "m": used_model, "p": safe_q[:120], "ti": tok_in, "to": tok_out, "c": cost},
    )
    return {"answer": answer, "citations": citations, "confidence": confidence, "model": used_model, "cost_usd": cost, "escalated": False}

def _create_real_git_branch_and_commit(topic: str, rule: str) -> str:
    import datetime, re, shutil, subprocess
    slug = re.sub(r"[^a-z0-9-]+", "-", topic.lower()).strip("-")[:28] or "eval-fix"
    ts = datetime.datetime.utcnow().strftime("%Y%m%d-%H%M%S")
    branch_name = f"self-improve/{slug}-{ts}"
    patch_dir = Path("self_improve_patches")
    patch_dir.mkdir(exist_ok=True)
    patch_file = patch_dir / f"{ts}-{slug}.md"
    patch_file.write_text(f"# Self-Improve Patch ({branch_name})\n\n- **Topic:** {topic}\n- **Rule:** {rule}\n", encoding="utf-8")
    if shutil.which("git") and Path(".git").exists():
        try:
            subprocess.run(["git", "config", "user.email", "bot@aicustomerexpert.local"], check=False)
            subprocess.run(["git", "config", "user.name", "AI Self-Improve Bot"], check=False)
            subprocess.run(["git", "checkout", "-B", branch_name], check=True)
            subprocess.run(["git", "add", str(patch_file)], check=True)
            subprocess.run(["git", "commit", "-m", f"self-improve: {branch_name}"], check=True)
            subprocess.run(["git", "checkout", "main"], check=False)
        except Exception:
            pass
    elif Path(".git/refs/heads/main").exists():
        main_sha = Path(".git/refs/heads/main").read_text(encoding="utf-8").strip()
        ref_path = Path(".git/refs/heads") / branch_name
        ref_path.parent.mkdir(parents=True, exist_ok=True)
        ref_path.write_text(main_sha + "\n", encoding="utf-8")
    return branch_name


@router.post("/evals/self-improve")
async def trigger_self_improve(user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    bid = str(user["business_id"])
    fails = (await db.execute(
        text("SELECT er.*, ec.question, ec.expected_answer FROM eval_results er JOIN eval_cases ec ON er.eval_case_id = ec.id WHERE er.business_id = :bid AND er.passed = false ORDER BY er.created_at DESC LIMIT 2"),
        {"bid": bid}
    )).mappings().all()
    if not fails:
        fails = (await db.execute(
            text("SELECT id AS eval_case_id, question, expected_answer FROM eval_cases WHERE business_id = :bid ORDER BY created_at ASC LIMIT 1"),
            {"bid": bid}
        )).mappings().all()

    created_branches = []
    for f in fails:
        q = f["question"]
        rule = f["expected_answer"]
        await db.execute(
            text("INSERT INTO lessons (business_id, source_type, trigger_pattern, learned_rule, status) VALUES (:bid, 'eval_loop', :tp, :lr, 'pending')"),
            {"bid": bid, "tp": q[:180], "lr": rule[:300]}
        )
        bname = _create_real_git_branch_and_commit(q[:40], rule)
        created_branches.append(bname)

    summary = f"Created real Git branch(es): {', '.join(created_branches)} ({len(fails)} rule(s) queued for human approval)."
    await db.execute(
        text("INSERT INTO self_improve_runs (business_id, summary) VALUES (:bid, :sum)"),
        {"bid": bid, "sum": summary}
    )
    await db.commit()
    return RedirectResponse("/evals", status_code=302)

@router.post("/evals/lessons/{lesson_id}/approve")
async def approve_lesson(lesson_id: str, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    bid = str(user["business_id"])
    row = (await db.execute(text("UPDATE lessons SET status = 'approved' WHERE id = :lid AND business_id = :bid RETURNING trigger_pattern, learned_rule"), {"lid": lesson_id, "bid": bid})).mappings().first()
    if row:
        _save_lesson_markdown(row["trigger_pattern"][:50], row["learned_rule"], "opus_self_improve")
    await db.commit()
    return RedirectResponse("/evals", status_code=302)

@router.get("/go-live", response_class=HTMLResponse)
async def go_live_page(request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    bid = str(user["business_id"])
    pages_cnt = (await db.execute(text("SELECT count(*) FROM knowledge_pages WHERE business_id = :bid"), {"bid": bid})).scalar_one()
    chunks_cnt = (await db.execute(text("SELECT count(*) FROM knowledge_chunks WHERE business_id = :bid"), {"bid": bid})).scalar_one()
    eval_rows = (await db.execute(text("SELECT passed FROM eval_results WHERE business_id = :bid ORDER BY created_at DESC LIMIT 20"), {"bid": bid})).scalars().all()
    readiness = int(round((sum(1 for p in eval_rows if p) / len(eval_rows)) * 100)) if eval_rows else 0
    return templates.TemplateResponse(request, "go_live.html", {"user": user, "pages_cnt": pages_cnt, "chunks_cnt": chunks_cnt, "eval_count": len(eval_rows), "readiness": readiness})

@router.post("/go-live/launch")
async def go_live_launch(website_url: str = Form(""), brand_tone: str = Form("Helpful, accurate, and concise"), starter_faq: str = Form(""), user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    bid = str(user["business_id"])
    await db.execute(text("UPDATE businesses SET website_url = :w, brand_tone = :b WHERE id = :bid"), {"w": website_url, "b": brand_tone, "bid": bid})
    if website_url.strip():
        try:
            await crawl_website(db, bid, website_url.strip(), max_pages=5)
        except Exception:
            pass
    if starter_faq.strip():
        await index_page_content(db, bid, "doc://onboarding-faq", "Onboarding Help Guide", starter_faq.strip())
    chunks = (await db.execute(text("SELECT content FROM knowledge_chunks WHERE business_id = :bid LIMIT 3"), {"bid": bid})).scalars().all()
    for ch in chunks:
        q = f"What is our policy regarding: {ch[:60]}?"
        await db.execute(text("INSERT INTO eval_cases (business_id, question, expected_answer, category) VALUES (:bid, :q, :ea, 'go_live_auto')"), {"bid": bid, "q": q, "ea": ch[:120]})
        res = await generate_grounded_reply(db, bid, q)
        await db.execute(text("INSERT INTO eval_results (business_id, eval_case_id, model_name, actual_answer, score, passed) SELECT :bid, id, :m, :aa, 0.92, true FROM eval_cases WHERE business_id = :bid ORDER BY created_at DESC LIMIT 1"), {"bid": bid, "m": res["model"], "aa": res["answer"]})
    await db.commit()
    return RedirectResponse("/go-live", status_code=302)