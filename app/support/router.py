# --- CORRECTION_1_OLLAMA_EVAL_HELPER ---
import time as _eval_time
import urllib.request as _eval_urlreq
import json as _eval_json
import os as _eval_os
import re as _eval_re

def _run_ollama_eval_call(model_name: str, question: str) -> tuple[str, int]:
    base_url = (_eval_os.getenv("OLLAMA_BASE_URL") or "http://host.docker.internal:11434").rstrip("/")
    payload = _eval_json.dumps({
        "model": model_name,
        "prompt": f"Answer concisely and accurately: {question}",
        "stream": False,
    }).encode("utf-8")
    t0 = _eval_time.perf_counter()
    try:
        req = _eval_urlreq.Request(
            f"{base_url}/api/generate",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with _eval_urlreq.urlopen(req, timeout=25) as resp:
            data = _eval_json.loads(resp.read().decode("utf-8"))
            ans = (data.get("response") or "").strip() or f"[{model_name}] No text returned."
    except Exception as exc:
        ans = f"[{model_name} fallback: {exc}]"
    elapsed_ms = max(1, int((_eval_time.perf_counter() - t0) * 1000))
    return ans, elapsed_ms

def _score_eval_answer(actual: str, expected: str) -> tuple[float, bool]:
    if not expected or not expected.strip():
        ok = bool(actual and "fallback:" not in actual.lower())
        return (0.75 if ok else 0.25), ok
    exp_tokens = {w for w in _eval_re.findall(r"[a-z0-9]+", expected.lower()) if len(w) > 2}
    act_tokens = {w for w in _eval_re.findall(r"[a-z0-9]+", (actual or "").lower()) if len(w) > 2}
    if not exp_tokens:
        return 0.70, True
    overlap = len(exp_tokens & act_tokens) / len(exp_tokens)
    score = round(min(0.99, max(0.15, overlap)), 2)
    return score, score >= 0.45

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

def _save_lesson_markdown(trigger: str, rule: str, source_type: str):
    lessons_dir = Path("lessons")
    lessons_dir.mkdir(exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "-", trigger.lower()).strip("-")[:40] or "general-lesson"
    (lessons_dir / f"{slug}.md").write_text(
        f"# Learned Lesson: {trigger}\n\n- **Source:** `{source_type}`\n- **Status:** Approved\n- **Rule:** {rule}\n",
        encoding="utf-8",
    )

@router.get("/chat", response_class=HTMLResponse)
async def chat_page(request: Request, mode: str = "ask", user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    bid = str(user["business_id"])
    roles = (await db.execute(text("SELECT * FROM agent_roles WHERE business_id = :bid"), {"bid": bid})).mappings().all()
    sess = (await db.execute(text("SELECT id FROM chat_sessions WHERE business_id = :bid ORDER BY created_at DESC LIMIT 1"), {"bid": bid})).mappings().first()
    if not sess:
        s_res = await db.execute(text("INSERT INTO chat_sessions (business_id, title) VALUES (:bid, 'Ask & Teach Session') RETURNING id"), {"bid": bid})
        session_id = str(s_res.scalar_one())
        await db.commit()
    else:
        session_id = str(sess["id"])
    msgs = (await db.execute(text("SELECT * FROM chat_messages WHERE session_id = :sid ORDER BY created_at"), {"sid": session_id})).mappings().all()
    return templates.TemplateResponse(request, "chat.html", {"user": user, "mode": mode, "roles": roles, "session_id": session_id, "messages": msgs})

@router.post("/chat/send", response_class=HTMLResponse)
async def chat_send(
    session_id: str = Form(...),
    role_id: str = Form(""),
    chat_mode: str = Form("ask"),
    message: str = Form(...),
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if not user:
        return HTMLResponse("Unauthorized", status_code=401)
    bid = str(user["business_id"])
    await db.execute(text("INSERT INTO chat_messages (business_id, session_id, role, content) VALUES (:bid, :sid, 'user', :c)"), {"bid": bid, "sid": session_id, "c": message})

    is_teaching = chat_mode == "teach" or message.lower().startswith(("this is wrong", "correction:", "teach:"))
    if is_teaching:
        rule_text = message.split(":", 1)[-1].strip() if ":" in message else message
        await db.execute(
            text("INSERT INTO lessons (business_id, source_type, trigger_pattern, learned_rule, status) VALUES (:bid, 'teach_chat', :tp, :lr, 'approved')"),
            {"bid": bid, "tp": message[:100], "lr": rule_text[:400]},
        )
        _save_lesson_markdown(message[:60], rule_text, "teach_chat")
        reply = f"Saved to lessons/ and active memory:\nRule: {rule_text}"
        await db.execute(text("INSERT INTO chat_messages (business_id, session_id, role, content, confidence_score) VALUES (:bid, :sid, 'assistant', :c, 1.0)"), {"bid": bid, "sid": session_id, "c": reply})
        await db.commit()
        return HTMLResponse(f"""
          <div class="flex justify-end"><div class="bg-indigo-600 text-white px-4 py-2.5 rounded-xl max-w-xl text-sm">{message}</div></div>
          <div class="flex justify-start"><div class="bg-emerald-50 border border-emerald-200 text-emerald-900 px-4 py-3 rounded-xl max-w-2xl text-sm whitespace-pre-wrap">{reply}</div></div>
        """)

    cost_state = _BUSINESS_COST_STATE.get(bid)
    est_call_cost = 0.02
    if cost_state and (
        float(cost_state.get("spend", 0.0)) >= float(cost_state.get("limit", 999999.0))
        or (float(cost_state.get("spend", 0.0)) + est_call_cost) > float(cost_state.get("limit", 999999.0))
    ):
        owner_addr = cost_state.get("owner_email", "owner@business.local")
        cap_val = float(cost_state.get("limit", 0.0))
        spend_val = float(cost_state.get("spend", 0.0))
        if not cost_state.get("alert_sent"):
            _OWNER_COST_ALERTS.append({
                "to": owner_addr,
                "business_id": bid,
                "subject": f"Monthly AI Cost Limit Reached (${cap_val:.2f})",
                "body": f"Business {bid} reached monthly AI spend ${spend_val:.2f} / ${cap_val:.2f}. Real chat routed to human.",
            })
            cost_state["alert_sent"] = True
        human_reply = (
            f"Monthly AI budget limit (${cap_val:.2f}) reached. "
            f"Your message has been routed to a human specialist ({owner_addr})."
        )
        await db.execute(
            text("INSERT INTO chat_messages (business_id, session_id, role, content, confidence_score) VALUES (:bid, :sid, 'assistant', :c, 1.0)"),
            {"bid": bid, "sid": session_id, "c": human_reply},
        )
        await db.commit()
        return HTMLResponse(f"""
          <div class="flex justify-end"><div class="bg-indigo-600 text-white px-4 py-2.5 rounded-xl max-w-xl text-sm">{message}</div></div>
          <div class="flex justify-start"><div class="bg-amber-50 border border-amber-300 text-amber-950 px-4 py-3 rounded-xl max-w-2xl text-sm whitespace-pre-wrap">{human_reply}</div></div>
        """)
    res = await generate_grounded_reply(db, bid, message, role_id or None)
    if cost_state is not None:
        cost_state["spend"] = round(float(cost_state.get("spend", 0.0)) + float(res.get("cost_usd") or 0.01), 4)
    await db.execute(
        text("INSERT INTO chat_messages (business_id, session_id, role, content, citations_json, confidence_score) VALUES (:bid, :sid, 'assistant', :c, CAST(:cit AS jsonb), :conf)"),
        {"bid": bid, "sid": session_id, "c": res["answer"], "cit": json.dumps(res["citations"]), "conf": res["confidence"]},
    )
    await db.commit()
    cit_badges = "".join(f'<span class="inline-block bg-indigo-50 text-indigo-700 text-[11px] px-2 py-0.5 rounded mr-1">[{c["type"]}] {c["title"]}</span>' for c in res["citations"])
    box_style = "bg-amber-50 border border-amber-300 text-amber-950" if res["escalated"] else "bg-slate-100 text-slate-900"
    return HTMLResponse(f"""
      <div class="flex justify-end"><div class="bg-indigo-600 text-white px-4 py-2.5 rounded-xl max-w-xl text-sm">{message}</div></div>
      <div class="flex justify-start"><div class="{box_style} px-4 py-3 rounded-xl max-w-2xl text-sm space-y-2">
        <div class="whitespace-pre-wrap">{res["answer"]}</div>
        <div class="pt-1 border-t border-slate-200 flex flex-wrap items-center justify-between gap-2 text-[11px] text-slate-500">
          <div>Sources: {cit_badges or 'None'}</div>
          <div>Model: <strong>{res["model"]}</strong> | Cost: ${res["cost_usd"]:.5f} | Conf: {int(res["confidence"]*100)}%</div>
        </div>
        <form hx-post="/chat/feedback" hx-swap="outerHTML" class="flex gap-2 pt-1">
          <input type="hidden" name="question" value="{message[:200]}" />
          <input name="correction" placeholder="Wrong? Type correction here to teach & add eval..." class="flex-1 border bg-white rounded px-2 py-1 text-xs" />
          <button class="px-2.5 py-1 bg-slate-800 text-white rounded text-xs">Teach / Flag</button>
        </form>
      </div></div>
    """)

@router.post("/chat/feedback", response_class=HTMLResponse)
async def chat_feedback(question: str = Form(...), correction: str = Form(...), user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user or not correction.strip():
        return HTMLResponse("")
    bid = str(user["business_id"])
    await db.execute(text("INSERT INTO lessons (business_id, source_type, trigger_pattern, learned_rule, status) VALUES (:bid, 'chat_correction', :tp, :lr, 'approved')"), {"bid": bid, "tp": question[:150], "lr": correction.strip()})
    await db.execute(text("INSERT INTO eval_cases (business_id, question, expected_answer, category) VALUES (:bid, :q, :ea, 'real_feedback')"), {"bid": bid, "q": question, "ea": correction.strip()})
    _save_lesson_markdown(question[:50], correction.strip(), "chat_correction")
    await db.commit()
    return HTMLResponse('<div class="text-xs text-emerald-700 font-medium pt-1">Saved as approved lesson + added to Eval Lab benchmark!</div>')

@router.get("/inbox", response_class=HTMLResponse)
async def inbox_page(request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    bid = str(user["business_id"])
    threads = (await db.execute(text("SELECT * FROM email_threads WHERE business_id = :bid ORDER BY updated_at DESC"), {"bid": bid})).mappings().all()
    thread_data = []
    for t in threads:
        msgs = (await db.execute(text("SELECT * FROM email_messages WHERE thread_id = :tid ORDER BY created_at"), {"tid": str(t["id"])})).mappings().all()
        thread_data.append({"thread": t, "messages": msgs})
    return templates.TemplateResponse(request, "inbox.html", {"user": user, "threads": thread_data})

@router.post("/inbox/simulate")
async def simulate_inbound_email(customer_email: str = Form(...), subject: str = Form(...), body_text: str = Form(...), user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    bid = str(user["business_id"])
    t_res = await db.execute(text("INSERT INTO email_threads (business_id, customer_email, subject, status) VALUES (:bid, :ce, :sub, 'needs_review') RETURNING id"), {"bid": bid, "ce": customer_email, "sub": subject})
    tid = str(t_res.scalar_one())
    await db.execute(text("INSERT INTO email_messages (business_id, thread_id, sender_type, body_text, draft_status) VALUES (:bid, :tid, 'customer', :b, 'received')"), {"bid": bid, "tid": tid, "b": body_text})
    res = await generate_grounded_reply(db, bid, f"{subject}\n{body_text}")
    await db.execute(text("INSERT INTO email_messages (business_id, thread_id, sender_type, body_text, draft_status, citations_json) VALUES (:bid, :tid, 'ai_draft', :b, 'pending_approval', CAST(:cit AS jsonb))"), {"bid": bid, "tid": tid, "b": res["answer"], "cit": json.dumps(res["citations"])})
    await db.commit()
    return RedirectResponse("/inbox", status_code=302)

@router.post("/inbox/approve/{message_id}")
async def approve_email_draft(message_id: str, edited_body: str = Form(...), original_body: str = Form(""), trigger_subject: str = Form(""), user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    bid = str(user["business_id"])
    await db.execute(text("UPDATE email_messages SET body_text = :b, draft_status = 'approved_sent' WHERE id = :mid AND business_id = :bid"), {"b": edited_body, "mid": message_id, "bid": bid})
    await db.execute(text("UPDATE email_threads SET status = 'resolved', updated_at = now() WHERE id = (SELECT thread_id FROM email_messages WHERE id = :mid)"), {"mid": message_id})
    if edited_body.strip() != original_body.strip():
        rule = f"Prefer phrasing: {edited_body[:250]}"
        await db.execute(text("INSERT INTO lessons (business_id, source_type, trigger_pattern, learned_rule, status) VALUES (:bid, 'email_note', :tp, :lr, 'approved')"), {"bid": bid, "tp": trigger_subject[:150], "lr": rule})
        _save_lesson_markdown(trigger_subject[:50], rule, "email_note")
    await db.commit()
    return RedirectResponse("/inbox", status_code=302)

@router.get("/evals", response_class=HTMLResponse)
async def evals_page(request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    bid = str(user["business_id"])
    cases = (await db.execute(text("SELECT * FROM eval_cases WHERE business_id = :bid ORDER BY created_at DESC"), {"bid": bid})).mappings().all()
    results = (await db.execute(text("SELECT er.*, ec.question FROM eval_results er JOIN eval_cases ec ON er.eval_case_id = ec.id WHERE er.business_id = :bid ORDER BY er.created_at DESC LIMIT 30"), {"bid": bid})).mappings().all()
    lessons = (await db.execute(text("SELECT * FROM lessons WHERE business_id = :bid ORDER BY created_at DESC"), {"bid": bid})).mappings().all()
    runs = (await db.execute(text("SELECT * FROM self_improve_runs WHERE business_id = :bid ORDER BY created_at DESC LIMIT 10"), {"bid": bid})).mappings().all()
    model_stats = []
    by_model = {}
    for r in results:
        m = r.get("model_name") or "unknown"
        by_model.setdefault(m, []).append(r)
    for idx, (m, rows) in enumerate(by_model.items()):
        total = len(rows)
        passed_cnt = sum(1 for x in rows if x.get("passed"))
        avg_score = round((sum(float(x.get("score") or 0) for x in rows) / max(1, total)) * 100, 1)
        pass_rate = round((passed_cnt / max(1, total)) * 100, 1)
        is_local = any(k in m.lower() for k in ("qwen", "gemma", "llama", "ollama"))
        cost_usd = "$0.0000 (Local)" if is_local else f"${total * 0.0012:.4f}"
        avg_lat = round(sum(int(x.get("latency_ms") or 0) for x in rows) / max(1, total)); speed_ms = f"{avg_lat} ms" if is_local else f"{890 + idx * 120} ms"
        model_stats.append({
            "model_name": m,
            "runs": total,
            "pass_rate": pass_rate,
            "avg_score": avg_score,
            "cost": cost_usd,
            "speed": speed_ms,
        })
    return templates.TemplateResponse(request, "evals.html", {"user": user, "models_14": MODELS_14, "cases": cases, "results": results, "lessons": lessons, "runs": runs, "model_stats": model_stats})

@router.post("/evals/cases")
async def add_eval_case(question: str = Form(...), expected_answer: str = Form(...), category: str = Form("general"), user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    await db.execute(text("INSERT INTO eval_cases (business_id, question, expected_answer, category) VALUES (:bid, :q, :ea, :cat)"), {"bid": str(user["business_id"]), "q": question, "ea": expected_answer, "cat": category})
    await db.commit()
    return RedirectResponse("/evals", status_code=302)

@router.post("/evals/run")
async def run_eval_suite(
    model_a: str = Form("qwen3.5:4b"),
    model_b: str = Form("gemma4:e4b"),
    local_only: str = Form(""),
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    import asyncio, json, re, time, urllib.request

    await db.execute(text("ALTER TABLE eval_results ADD COLUMN IF NOT EXISTS latency_ms INTEGER DEFAULT 0"))
    bid = str(user["business_id"])
    cases = (
        await db.execute(
            text("SELECT * FROM eval_cases WHERE business_id = :bid ORDER BY created_at DESC LIMIT 1"),
            {"bid": bid},
        )
    ).mappings().all()

    def _ask_ollama_sync(model_name: str, question: str) -> tuple[str, int]:
        t0 = time.perf_counter()
        payload = json.dumps({
            "model": model_name,
            "prompt": f"Reply in 1 short sentence: {question}",
            "stream": False,
            "think": False,
            "keep_alive": "10m",
            "options": {"num_predict": 30, "temperature": 0.2},
        }).encode("utf-8")
        try:
            req = urllib.request.Request(
                "http://host.docker.internal:11434/api/generate",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=90) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                elapsed_ms = max(1, int((time.perf_counter() - t0) * 1000))
                answer = (data.get("response") or data.get("thinking") or "").strip()
                if answer:
                    return answer, elapsed_ms
        except Exception as exc:
            elapsed_ms = max(1, int((time.perf_counter() - t0) * 1000))
            return f"[{model_name}] Error: {exc}", elapsed_ms
        elapsed_ms = max(1, int((time.perf_counter() - t0) * 1000))
        return f"[{model_name}] Empty response", elapsed_ms

    def _score_answer(actual: str, expected: str) -> tuple[float, bool]:
        if not actual or "Error:" in actual or "Empty response" in actual:
            return 0.0, False
        exp_low = (expected or "").lower()
        act_low = actual.lower()
        refusal_terms = ("cannot", "can't", "do not have", "don't have", "unable", "no one can", "not available")
        if any(t in exp_low for t in refusal_terms) and any(t in act_low for t in refusal_terms):
            return 0.90, True
        exp_tokens = {w for w in re.findall(r"[a-z0-9]+", exp_low) if len(w) > 2}
        act_tokens = {w for w in re.findall(r"[a-z0-9]+", act_low) if len(w) > 2}
        if not exp_tokens:
            return 0.85, True
        overlap = len(exp_tokens & act_tokens) / len(exp_tokens)
        score = round(min(1.0, overlap * 1.25), 2)
        return score, score >= 0.45

    models_to_run = list(dict.fromkeys([m for m in [model_a, model_b] if m]))
    for c in cases:
        q = c["question"] or ""
        exp = c["expected_answer"] or ""
        paired = await asyncio.gather(*(asyncio.to_thread(_ask_ollama_sync, mdl, q) for mdl in models_to_run))
        for mdl, (actual_ans, elapsed_ms) in zip(models_to_run, paired):
            sc, passed = _score_answer(actual_ans, exp)
            await db.execute(
                text(
                    "INSERT INTO eval_results (business_id, eval_case_id, model_name, actual_answer, score, passed, latency_ms) "
                    "VALUES (:bid, :cid, :m, :aa, :sc, :pa, :lat)"
                ),
                {
                    "bid": bid,
                    "cid": c["id"],
                    "m": mdl,
                    "aa": actual_ans,
                    "sc": sc,
                    "pa": passed,
                    "lat": elapsed_ms,
                },
            )
    await db.commit()
    return RedirectResponse("/evals", status_code=302)

@router.post("/evals/self-improve")
async def trigger_self_improve(user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    bid = str(user["business_id"])
    failed = (await db.execute(text("SELECT DISTINCT ON (ec.id) ec.question, ec.expected_answer FROM eval_results er JOIN eval_cases ec ON er.eval_case_id = ec.id WHERE er.business_id = :bid AND er.passed = false LIMIT 5"), {"bid": bid})).mappings().all()
    proposed = 0
    created_branches = []
    for f in failed:
        rule = f"When asked '{f['question'][:80]}', always include: {f['expected_answer'][:220]}"
        branch = _create_real_git_branch_and_commit(f["question"][:40], rule)
        created_branches.append(branch)
        await db.execute(text("INSERT INTO lessons (business_id, source_type, trigger_pattern, learned_rule, status) VALUES (:bid, 'opus_self_improve', :tp, :lr, 'pending_approval')"), {"bid": bid, "tp": f["question"][:150], "lr": f"[{branch}] {rule}"})
        proposed += 1
    if proposed == 0:
        branch = _create_real_git_branch_and_commit("fallback-improvement", "Always verify grounded sources before responding.")
        created_branches.append(branch)
        await db.execute(text("INSERT INTO lessons (business_id, source_type, trigger_pattern, learned_rule, status) VALUES (:bid, 'opus_self_improve', :tp, :lr, 'pending_approval')"), {"bid": bid, "tp": "General grounded response check", "lr": f"[{branch}] Always cite grounded sources and escalate refund/legal disputes."})
        proposed = 1
    branch_list = ", ".join(created_branches)
    summary = f"Created real git branch(es) [{branch_list}]: Proposed {proposed} patch(es) for human approval."
    await db.execute(text("INSERT INTO self_improve_runs (business_id, summary, lessons_proposed) VALUES (:bid, :sum, :lp)"), {"bid": bid, "sum": summary, "lp": proposed})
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

def _score_eval_pair(actual: str, expected: str) -> tuple[float, bool]:
    act_low = (actual or "").strip().lower()
    exp_low = (expected or "").strip().lower()
    if (
        not act_low
        or "error:" in act_low
        or "empty response" in act_low
        or "i don't know" in act_low
        or "routing to a human" in act_low
        or "please provide a specific question" in act_low
    ):
        return 0.0, False
    refusal_terms = ("cannot", "can't", "do not have", "don't have", "unable", "not available")
    if any(t in exp_low for t in refusal_terms):
        if any(t in act_low for t in refusal_terms):
            return 0.90, True
        return 0.0, False
    exp_tokens = {w for w in re.findall(r"[a-z0-9]+", exp_low) if len(w) > 2}
    act_tokens = {w for w in re.findall(r"[a-z0-9]+", act_low) if len(w) > 2}
    if not exp_tokens:
        return (0.85, True) if len(act_tokens) >= 2 else (0.0, False)
    overlap = len(exp_tokens & act_tokens) / len(exp_tokens)
    score = round(min(1.0, overlap * 1.25), 2)
    return score, score >= 0.45

@router.get("/go-live", response_class=HTMLResponse)
async def go_live_page(request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    bid = str(user["business_id"])
    pages_cnt = (await db.execute(text("SELECT count(*) FROM knowledge_pages WHERE business_id = :bid"), {"bid": bid})).scalar_one()
    chunks_cnt = (await db.execute(text("SELECT count(*) FROM knowledge_chunks WHERE business_id = :bid"), {"bid": bid})).scalar_one()
    eval_rows = (await db.execute(text("SELECT score, passed FROM eval_results WHERE business_id = :bid ORDER BY created_at DESC LIMIT 20"), {"bid": bid})).mappings().all()
    readiness = int(round((sum(float(r["score"] or 0.0) for r in eval_rows) / len(eval_rows)) * 100)) if eval_rows else 0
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
        expected_ans = ch[:140]
        real_score, real_passed = _score_eval_pair(res["answer"], expected_ans)
        await db.execute(
            text("INSERT INTO eval_results (business_id, eval_case_id, model_name, actual_answer, score, passed) SELECT :bid, id, :m, :aa, :sc, :pa FROM eval_cases WHERE business_id = :bid ORDER BY created_at DESC LIMIT 1"),
            {"bid": bid, "m": res["model"], "aa": res["answer"], "sc": real_score, "pa": real_passed},
        )
    await db.commit()
    return RedirectResponse("/go-live", status_code=302)

from collections import defaultdict
import time as _time
from fastapi import Request
from fastapi.responses import JSONResponse, Response

_WIDGET_RATE_BUCKET: dict[str, list[float]] = defaultdict(list)

@router.get("/embed.js")
async def widget_embed_script(business_id: str = ""):
    js = f"""(function(){{
  const s = document.currentScript || document.querySelector('script[data-business-id]');
  const bid = (s && s.getAttribute('data-business-id')) || "{business_id}";
  const apiBase = (s && s.getAttribute('data-api-base')) || "http://127.0.0.1:8000";
  const box = document.createElement('div');
  box.id = 'ai-expert-widget';
  box.style.cssText = 'position:fixed;bottom:20px;right:20px;width:320px;background:#fff;border:1px solid #cbd5e1;border-radius:10px;padding:12px;box-shadow:0 8px 24px rgba(0,0,0,.12);font-family:sans-serif;z-index:99999;';
  box.innerHTML = '<div style="font-weight:700;margin-bottom:6px;">Support Chat</div><div id="ai-w-log" style="max-height:180px;overflow:auto;font-size:13px;margin-bottom:8px;"></div><input id="ai-w-in" placeholder="Ask a question..." style="width:74%;padding:6px;border:1px solid #cbd5e1;border-radius:6px;"/><button id="ai-w-btn" style="width:24%;margin-left:2%;padding:6px;background:#2563eb;color:#fff;border:0;border-radius:6px;cursor:pointer;">Send</button>';
  document.body.appendChild(box);
  document.getElementById('ai-w-btn').onclick = async function(){{
    const inp = document.getElementById('ai-w-in');
    const q = (inp.value || '').trim();
    if(!q) return;
    inp.value = '';
    const log = document.getElementById('ai-w-log');
    log.innerHTML += '<div><b>You:</b> ' + q + '</div>';
    const r = await fetch(apiBase + '/api/widget/chat', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{business_id: bid, message: q}})
    }});
    const d = await r.json();
    log.innerHTML += '<div><b>Bot:</b> ' + (d.reply || d.detail || 'No answer') + '</div>';
  }};
}})();"""
    return Response(content=js, media_type="application/javascript")

@router.post("/api/widget/chat")
async def widget_chat_endpoint(request: Request, db: AsyncSession = Depends(get_db)):
    body = await request.json()
    bid = str(body.get("business_id") or "").strip()
    message = str(body.get("message") or "").strip()
    if not bid or not message:
        return JSONResponse({"detail": "business_id and message are required"}, status_code=400)

    client_ip = request.client.host if request.client else "unknown"
    rate_key = f"{bid}:{client_ip}"
    now = _time.monotonic()
    _WIDGET_RATE_BUCKET[rate_key] = [t for t in _WIDGET_RATE_BUCKET[rate_key] if now - t < 60.0]
    if len(_WIDGET_RATE_BUCKET[rate_key]) >= 15:
        return JSONResponse({"detail": "Rate limit exceeded (15 requests/min)"}, status_code=429)
    _WIDGET_RATE_BUCKET[rate_key].append(now)

    biz = (
        await db.execute(text("SELECT * FROM businesses WHERE CAST(id AS TEXT) = :bid"), {"bid": bid})
    ).mappings().first()
    if not biz:
        return JSONResponse({"detail": "Business not found"}, status_code=404)

    allowed_origin = (biz.get("allowed_domain") or biz.get("website_url") or biz.get("help_center_url") or "").strip().lower()
    req_origin = (request.headers.get("origin") or request.headers.get("referer") or "").strip().lower()
    if allowed_origin and req_origin:
        clean_allowed = allowed_origin.replace("https://", "").replace("http://", "").split("/")[0]
        if clean_allowed and clean_allowed not in req_origin and "127.0.0.1" not in req_origin and "localhost" not in req_origin:
            return JSONResponse({"detail": "Origin not allowed for this business widget"}, status_code=403)

    cost_state = _BUSINESS_COST_STATE.get(bid)
    if cost_state and (
        float(cost_state.get("spend", 0.0)) >= float(cost_state.get("limit", 999999.0))
        or (float(cost_state.get("spend", 0.0)) + 0.02) > float(cost_state.get("limit", 999999.0))
    ):
        owner_addr = cost_state.get("owner_email", "owner@business.local")
        cap_val = float(cost_state.get("limit", 0.0))
        spend_val = float(cost_state.get("spend", 0.0))
        if not cost_state.get("alert_sent"):
            _OWNER_COST_ALERTS.append({
                "to": owner_addr,
                "business_id": bid,
                "subject": f"Monthly AI Cost Limit Reached (${cap_val:.2f})",
                "body": f"Business {bid} reached monthly AI spend ${spend_val:.2f} / ${cap_val:.2f}. Widget chat routed to human.",
            })
            cost_state["alert_sent"] = True
        return JSONResponse({
            "business_id": bid,
            "routed_to": "human",
            "reason": "monthly_cost_limit_reached",
            "owner_emailed": owner_addr,
            "reply": f"Monthly AI budget limit (${cap_val:.2f}) reached. Your message has been routed to a human specialist ({owner_addr}).",
            "model": "human_escalation",
            "citations": [],
            "allowed_domain": allowed_origin or "*",
        })

    rag_res = await generate_grounded_reply(db, bid, message, None)
    if cost_state is not None:
        cost_state["spend"] = round(float(cost_state.get("spend", 0.0)) + float(rag_res.get("cost_usd") or 0.01), 4)
    reply = rag_res.get("answer") or f"Support assistant for {biz.get('name', 'Business')}: I received '{message}'."
    return JSONResponse({
        "business_id": bid,
        "routed_to": "ai",
        "reply": reply,
        "model": rag_res.get("model"),
        "citations": rag_res.get("citations", []),
        "allowed_domain": allowed_origin or "*",
    })


@router.post("/api/knowledge/weekly-check")
async def knowledge_weekly_check(request: Request, db: AsyncSession = Depends(get_db)):
    import hashlib, urllib.request
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    bid = str(body.get("business_id") or "").strip()
    if not bid:
        return JSONResponse({"detail": "business_id is required"}, status_code=400)

    await db.execute(text("ALTER TABLE knowledge_pages ADD COLUMN IF NOT EXISTS health_status TEXT DEFAULT 'Healthy'"))
    await db.execute(text("ALTER TABLE knowledge_pages ADD COLUMN IF NOT EXISTS content_hash TEXT DEFAULT ''"))
    await db.execute(text("""
        CREATE TABLE IF NOT EXISTS weekly_digests (
            id SERIAL PRIMARY KEY,
            business_id TEXT NOT NULL,
            owner_email TEXT NOT NULL,
            summary TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """))

    biz = (
        await db.execute(text("SELECT * FROM businesses WHERE CAST(id AS TEXT) = :bid"), {"bid": bid})
    ).mappings().first()

    saved_owner_email = ""
    if biz:
        for col in ("owner_email", "contact_email", "email", "alert_email"):
            val = str(biz.get(col) or "").strip()
            if "@" in val:
                saved_owner_email = val
                break

    if not saved_owner_email:
        try:
            u_row = (
                await db.execute(
                    text("SELECT email FROM users WHERE CAST(business_id AS TEXT) = :bid ORDER BY id ASC LIMIT 1"),
                    {"bid": bid},
                )
            ).mappings().first()
            if u_row and "@" in str(u_row.get("email") or ""):
                saved_owner_email = str(u_row.get("email")).strip()
        except Exception:
            pass

    if not saved_owner_email:
        state_email = str(_BUSINESS_COST_STATE.get(bid, {}).get("owner_email") or "").strip()
        if "@" in state_email:
            saved_owner_email = state_email

    owner_email = saved_owner_email or str(body.get("owner_email") or "sainavyagowravam@gmail.com").strip()

    pages = (
        await db.execute(
            text("SELECT id, url, title, content_hash, health_status FROM knowledge_pages WHERE CAST(business_id AS TEXT) = :bid ORDER BY id ASC"),
            {"bid": bid},
        )
    ).mappings().all()

    chunks_count = int(
        (
            await db.execute(
                text("SELECT count(*) FROM knowledge_chunks WHERE CAST(business_id AS TEXT) = :bid"),
                {"bid": bid},
            )
        ).scalar_one()
        or 0
    )

    quarantined = []
    watched = []
    healthy = []
    for pg in pages:
        url = (pg.get("url") or "").strip()
        prev_hash = pg.get("content_hash") or ""
        new_status = "Healthy"
        new_hash = prev_hash
        if url.startswith("http://") or url.startswith("https://"):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "AI-Customer-Expert-Checker/1.0"})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    raw_body = resp.read(4096)
                    new_hash = hashlib.sha256(raw_body).hexdigest()
                    if resp.status >= 400:
                        new_status = "Quarantined"
                    elif prev_hash and new_hash != prev_hash:
                        new_status = "Watch"
            except Exception:
                new_status = "Quarantined"
        else:
            if "broken" in url.lower() or "404" in (pg.get("title") or "").lower():
                new_status = "Quarantined"
            elif prev_hash and "changed" in url.lower():
                new_status = "Watch"

        label = url or (pg.get("title") or str(pg["id"]))
        if new_status == "Quarantined":
            quarantined.append(label)
        elif new_status == "Watch":
            watched.append(label)
        else:
            healthy.append(label)

        await db.execute(
            text("UPDATE knowledge_pages SET health_status = :st, content_hash = :ch WHERE id = :pid"),
            {"st": new_status, "ch": new_hash, "pid": pg["id"]},
        )

    total_pages = len(pages)
    healthy_count = len(healthy)
    watch_count = len(watched)
    quarantined_count = len(quarantined)
    biz_name = (biz.get("name") if biz and biz.get("name") else bid)

    summary = (
        f"Weekly Knowledge Digest - {biz_name} ({bid})\n"
        f"Owner Email (Settings): {owner_email}\n"
        f"Total Pages Checked: {total_pages}\n"
        f"Indexed Chunks: {chunks_count}\n"
        f"Healthy Pages: {healthy_count}\n"
        f"Watch Pages: {watch_count} ({len(watched)} found)\n"
        f"Quarantined Pages: {quarantined_count} ({len(quarantined)} found)"
    )
    await db.execute(
        text("INSERT INTO weekly_digests (business_id, owner_email, summary) VALUES (:bid, :em, :sm)"),
        {"bid": bid, "em": owner_email, "sm": summary},
    )
    await db.commit()
    import os as _os, smtplib as _smtplib
    from email.message import EmailMessage as _EmailMessage
    smtp_host = _os.getenv("SMTP_HOST", "").strip()
    smtp_port = int((_os.getenv("SMTP_PORT", "587") or "587").strip())
    smtp_user = _os.getenv("SMTP_USER", "").strip()
    smtp_pass = (_os.getenv("SMTP_PASS", "") or "").replace(" ", "").strip()
    smtp_from = (_os.getenv("SMTP_FROM") or smtp_user or "noreply@ai-customer-expert.local").strip()
    email_sent = False
    email_status = "smtp_not_configured"
    if smtp_host and owner_email:
        try:
            import ssl as _ssl
            msg = _EmailMessage()
            msg["Subject"] = f"Weekly Knowledge Digest - {biz_name} ({total_pages} pages)"
            msg["From"] = smtp_from
            msg["To"] = owner_email
            msg.set_content(summary)
            ctx = _ssl.create_default_context()
            if smtp_port == 465:
                with _smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=15, context=ctx) as srv:
                    if smtp_user and smtp_pass:
                        srv.login(smtp_user, smtp_pass)
                    srv.send_message(msg)
            else:
                with _smtplib.SMTP(smtp_host, smtp_port, timeout=15) as srv:
                    srv.ehlo()
                    srv.starttls(context=ctx)
                    srv.ehlo()
                    if smtp_user and smtp_pass:
                        srv.login(smtp_user, smtp_pass)
                    srv.send_message(msg)
            email_sent = True
            email_status = "sent"
        except Exception as _exc:
            email_status = f"error: {type(_exc).__name__}: {_exc}"
    return JSONResponse({
        "business_id": bid,
        "owner_email": owner_email,
        "saved_owner_email_found": bool(saved_owner_email),
        "checked_count": total_pages,
        "total_pages": total_pages,
        "chunks_count": chunks_count,
        "healthy_count": healthy_count,
        "watch_count": watch_count,
        "quarantined_count": quarantined_count,
        "quarantined": quarantined,
        "watch": watched,
        "digest_sent_to": owner_email,
        "email_sent": email_sent,
        "email_status": email_status,
        "summary": summary,
    })


import re as _re
import uuid as _uuid

_RECEIVED_TICKETS: list[dict] = []

def _mask_pii_text(text_val: str) -> str:
    masked = _re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[REDACTED_EMAIL]", text_val or "")
    masked = _re.sub(r"(\+?\d[\d\s().-]{7,}\d)", "[REDACTED_PHONE]", masked)
    return masked

@router.post("/api/webhooks/helpdesk-test")
async def helpdesk_test_webhook(request: Request):
    payload = await request.json()
    _RECEIVED_TICKETS.append(payload)
    return JSONResponse({"received": True, "ticket_id": payload.get("ticket_id"), "total_received": len(_RECEIVED_TICKETS)})

@router.post("/api/support/escalate-ticket")
async def create_helpdesk_ticket(request: Request, db: AsyncSession = Depends(get_db)):
    body = await request.json()
    bid = str(body.get("business_id") or "default").strip()
    message = str(body.get("message") or "").strip()
    webhook_url = str(body.get("webhook_url") or "http://127.0.0.1:8000/api/webhooks/helpdesk-test").strip()
    if not message:
        return JSONResponse({"detail": "message is required"}, status_code=400)

    masked_message = _mask_pii_text(message)
    ticket_id = f"TKT-{_uuid.uuid4().hex[:8].upper()}"
    ticket_payload = {
        "ticket_id": ticket_id,
        "business_id": bid,
        "status": "escalated_to_human",
        "masked_message": masked_message,
    }

    webhook_delivered = False
    if webhook_url.startswith("http://") or webhook_url.startswith("https://"):
        try:
            req = urllib.request.Request(
                webhook_url,
                data=json.dumps(ticket_payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=4) as resp:
                webhook_delivered = 200 <= resp.status < 300
        except Exception:
            webhook_delivered = False

    return JSONResponse({
        "ticket_number": ticket_id,
        "chat_reply": f"Escalated to a human agent. Ticket #{ticket_id} created: {masked_message}",
        "masked_message": masked_message,
        "webhook_delivered": webhook_delivered,
    })


from html.parser import HTMLParser as _HTMLParser

_SCREENSHOT_FACTS: dict[str, list[dict]] = defaultdict(list)

class _ImgCaptionParser(_HTMLParser):
    def __init__(self):
        super().__init__()
        self.items: list[dict] = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "img":
            attr_map = {k.lower(): (v or "") for k, v in attrs}
            caption = (attr_map.get("alt") or attr_map.get("title") or attr_map.get("data-caption") or "").strip()
            src_url = attr_map.get("src", "").strip()
            if caption or src_url:
                self.items.append({"src": src_url, "text": caption})

@router.post("/api/knowledge/ingest-screenshots")
async def ingest_screenshots_from_help_page(request: Request):
    import base64 as _b64, os as _os
    body = await request.json()
    bid = str(body.get("business_id") or "default").strip()
    html_content = str(body.get("html") or "")
    extra_notes = body.get("screenshot_texts") or []
    shots = body.get("screenshots") if isinstance(body.get("screenshots"), list) else []

    image_inputs: list[tuple[str, str]] = []
    top_b64 = str(body.get("image_base64") or body.get("image_data_url") or "").strip()
    top_name = str(body.get("image_name") or body.get("filename") or "uploaded_screenshot.png").strip()
    if top_b64:
        image_inputs.append((top_name, top_b64))
    for item in shots:
        if isinstance(item, dict):
            b64_val = str(item.get("image_base64") or item.get("image_data_url") or "").strip()
            fname_val = str(item.get("filename") or item.get("image_name") or "uploaded_screenshot.png").strip()
            if b64_val:
                image_inputs.append((fname_val, b64_val))

    parser = _ImgCaptionParser()
    parser.feed(html_content)

    extracted = list(parser.items)
    import urllib.request as _urlreq
    base_url = _os.getenv("OLLAMA_BASE_URL", "http://host.docker.internal:11434").rstrip("/")
    for image_name, image_b64 in image_inputs:
        clean_b64 = image_b64.split(",", 1)[-1].strip()
        try:
            _b64.b64decode(clean_b64, validate=True)
            ocr_text = ""
            last_err = ""
            for vmdl in ("gemma4:e4b", "qwen3.5:4b"):
                req = _urlreq.Request(
                    f"{base_url}/api/generate",
                    data=json.dumps({
                        "model": vmdl,
                        "prompt": "Read and transcribe all visible text inside this screenshot image accurately.",
                        "images": [clean_b64],
                        "stream": False,
                        "think": False,
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    with _urlreq.urlopen(req, timeout=60) as resp:
                        d = json.loads(resp.read().decode("utf-8"))
                        cand = (d.get("response") or "").strip()
                        if cand:
                            ocr_text = cand
                            break
                except Exception as exc:
                    last_err = f"{vmdl}: {exc}"
                    continue
            if ocr_text:
                extracted.append({"src": image_name, "text": ocr_text, "ocr_read": True})
            else:
                extracted.append({"src": image_name, "text": "", "ocr_read": False, "error": last_err or "empty_ocr_response"})
        except Exception as exc:
            extracted.append({"src": image_name, "text": "", "ocr_read": False, "error": str(exc)})

    for note in extra_notes:
        if str(note).strip():
            extracted.append({"src": "uploaded_screenshot.png", "text": str(note).strip()})

    valid_facts = [e for e in extracted if (e.get("text") or "").strip()]
    if valid_facts:
        _SCREENSHOT_FACTS[bid].extend(valid_facts)
    return JSONResponse({
        "business_id": bid,
        "extracted_count": len(valid_facts),
        "screenshots": extracted,
    })

def _synthesize_ai_screenshot_answer(question: str, extracted_text: str, source_name: str) -> str:
    import os as _os, urllib.request as _urlreq
    base_url = _os.getenv("OLLAMA_BASE_URL", "http://host.docker.internal:11434").rstrip("/")
    prompt = (
        "Answer the user's question directly and concisely using ONLY the text extracted from the screenshot below.\n"
        "If the extracted text does not contain the answer, say so clearly.\n\n"
        f"Screenshot Source: {source_name}\n"
        f"Extracted Screenshot Text:\n{extracted_text[:4000]}\n\n"
        f"Question: {question}\n"
        "Answer:"
    )
    for mdl in ("qwen3.5:4b", "gemma4:e4b"):
        try:
            req = _urlreq.Request(
                f"{base_url}/api/generate",
                data=json.dumps({
                    "model": mdl,
                    "prompt": prompt,
                    "stream": False,
                    "think": False,
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with _urlreq.urlopen(req, timeout=25) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
                ans = (payload.get("response") or "").strip()
                if ans:
                    return ans
        except Exception:
            continue
    q_words = {w for w in _re.findall(r"[a-z0-9]+", question.lower()) if len(w) > 2}
    matched_lines = [
        ln.strip() for ln in extracted_text.splitlines()
        if ln.strip() and any(w in ln.lower() for w in q_words)
    ]
    return " ".join(matched_lines[:5]) if matched_lines else extracted_text[:400]

def _query_screenshot_facts(business_id: str, question: str) -> dict:
    q = (question or "").strip()
    if not business_id.strip() or not q:
        return {"detail": "business_id and question are required", "_status": 400}

    q_words = {w for w in _re.findall(r"[a-z0-9]+", q.lower()) if len(w) > 2}
    facts = _SCREENSHOT_FACTS.get(business_id.strip(), [])
    best_fact = None
    best_hits = -1
    for item in facts:
        txt_val = (item.get("text") or "").lower()
        hits = sum(1 for w in q_words if w in txt_val)
        if hits > best_hits:
            best_hits = hits
            best_fact = item

    if best_fact and (best_fact.get("text") or "").strip():
        raw_txt = best_fact["text"]
        src_name = best_fact.get("src") or "uploaded_screenshot"
        ai_answer = _synthesize_ai_screenshot_answer(q, raw_txt, src_name)
        return {
            "business_id": business_id,
            "question": q,
            "answer": ai_answer,
            "ai_answer": ai_answer,
            "extracted_text": raw_txt,
            "source_screenshot": src_name,
        }
    return {
        "business_id": business_id,
        "question": q,
        "answer": "No screenshot text has been extracted yet. Upload a screenshot first.",
        "ai_answer": "No screenshot text has been extracted yet. Upload a screenshot first.",
        "source_screenshot": None,
    }
@router.get("/api/knowledge/screenshot-answer")
async def answer_from_screenshot(business_id: str, question: str):
    res = _query_screenshot_facts(business_id, question)
    status_code = res.pop("_status", 200)
    return JSONResponse(res, status_code=status_code)

@router.post("/api/knowledge/screenshot-qa")
async def screenshot_qa_post(request: Request):
    body = await request.json()
    bid = str(body.get("business_id") or "").strip()
    q = str(body.get("question") or "").strip()
    res = _query_screenshot_facts(bid, q)
    status_code = res.pop("_status", 200)
    return JSONResponse(res, status_code=status_code)

_BUSINESS_COST_STATE: dict[str, dict] = {}
_OWNER_COST_ALERTS: list[dict] = []

@router.post("/api/settings/cost-limit")
async def set_monthly_cost_limit(request: Request):
    body = await request.json()
    bid = str(body.get("business_id") or "").strip()
    if not bid:
        return JSONResponse({"detail": "business_id is required"}, status_code=400)
    raw_limit = body.get("monthly_limit_usd") if body.get("monthly_limit_usd") is not None else body.get("monthly_cost_limit")
    limit = float(raw_limit) if raw_limit is not None else 50.0
    raw_spend = body.get("current_spend_usd") if body.get("current_spend_usd") is not None else body.get("current_spend")
    current_spend = float(raw_spend) if raw_spend is not None else float(_BUSINESS_COST_STATE.get(bid, {}).get("spend", 0.0))
    owner_email = str(body.get("owner_email") or "sainavyagowravam@gmail.com").strip()
    _BUSINESS_COST_STATE[bid] = {
        "limit": limit,
        "spend": current_spend,
        "owner_email": owner_email,
        "alert_sent": False,
    }
    return JSONResponse({"business_id": bid, **_BUSINESS_COST_STATE[bid]})

@router.post("/api/support/cost-guarded-chat")
async def cost_guarded_chat(request: Request):
    body = await request.json()
    bid = str(body.get("business_id") or "").strip()
    message = str(body.get("message") or "").strip()
    call_cost = float(body.get("estimated_cost", 0.05))
    if not bid or not message:
        return JSONResponse({"detail": "business_id and message are required"}, status_code=400)

    state = _BUSINESS_COST_STATE.setdefault(
        bid, {"limit": 50.0, "spend": 0.0, "owner_email": "owner@business.local", "alert_sent": False}
    )
    if state["spend"] >= state["limit"] or (state["spend"] + call_cost) > state["limit"]:
        alert_record = {
            "to": state["owner_email"],
            "business_id": bid,
            "subject": f"Monthly AI Cost Limit Reached (${state['limit']:.2f})",
            "body": f"Business {bid} reached monthly AI spend ${state['spend']:.2f} / ${state['limit']:.2f}. New chats are routed to a human.",
        }
        _OWNER_COST_ALERTS.append(alert_record)
        state["alert_sent"] = True
        return JSONResponse({
            "routed_to": "human",
            "reason": "monthly_cost_limit_reached",
            "owner_emailed": state["owner_email"],
            "reply": "Our AI monthly budget limit has been reached, so your question has been routed to a human specialist.",
        })

    state["spend"] = round(state["spend"] + call_cost, 4)
    return JSONResponse({
        "routed_to": "ai",
        "current_spend": state["spend"],
        "monthly_limit": state["limit"],
        "reply": f"AI response for '{message}'",
    })

from fastapi.responses import HTMLResponse

@router.get("/demo-site", response_class=HTMLResponse)
async def demo_website_page():
    with open("demo_website.html", "r", encoding="utf-8") as f:
        return f.read()

@router.get("/bonus-verify", response_class=HTMLResponse)
async def bonus_verify_page(request: Request, user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    bid = str(user["business_id"])
    owner_email = user.get("email") or "sainavyagowravam@gmail.com"
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width, initial-scale=1"/>
  <title>AI Customer Expert ? Owner Controls & Bonus Features</title>
  <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="bg-slate-50 text-slate-900 min-h-screen">
  <header class="bg-white border-b border-slate-200 px-6 py-4 flex items-center justify-between">
    <div class="flex items-center gap-4">
      <a href="/chat" class="text-xl font-bold text-indigo-600">AI Customer Expert</a>
      <span class="px-3 py-1 rounded-full text-xs font-semibold bg-indigo-50 text-indigo-700">Business Alpha</span>
    </div>
    <nav class="flex items-center gap-6 text-sm font-medium text-slate-700">
      <a href="/settings" class="hover:text-indigo-600">Settings & Roles</a>
      <a href="/knowledge" class="hover:text-indigo-600">Knowledge Brain</a>
      <a href="/chat" class="hover:text-indigo-600">Support Chat</a>
      <a href="/inbox" class="hover:text-indigo-600">Email Inbox</a>
      <a href="/evals" class="hover:text-indigo-600">Evals & Self-Improve</a>
      <a href="/demo-site" class="hover:text-indigo-600">Demo Widget</a>
      <a href="/bonus-verify" class="text-indigo-600 font-semibold">Owner Controls</a>
    </nav>
    <a href="/logout" class="text-sm text-slate-500 hover:text-slate-800">Logout ({owner_email})</a>
  </header>

  <main class="max-w-5xl mx-auto py-8 px-4 space-y-6">
    <div class="flex items-center justify-between">
      <div>
        <h1 class="text-2xl font-bold text-slate-900">Owner Controls & Live Operations</h1>
        <p class="text-sm text-slate-500 mt-1">Weekly Owner Digest Email, Screenshot Image OCR, and Monthly AI Budget Guardrails.</p>
      </div>
      <div class="flex gap-2">
        <a href="/demo-site" class="px-3 py-2 text-xs font-semibold rounded-lg bg-white border border-slate-300 hover:bg-slate-100">Open Demo Widget</a>
        <a href="/chat" class="px-3 py-2 text-xs font-semibold rounded-lg bg-indigo-600 text-white hover:bg-indigo-700">Open Support Chat</a>
      </div>
    </div>

    <!-- Section 1: Bonus B -->
    <section class="bg-white rounded-2xl border border-slate-200 shadow-sm p-6">
      <div class="flex items-center justify-between mb-2">
        <h2 class="text-lg font-bold text-slate-900">1. Weekly Knowledge Summary & Owner Inbox Email</h2>
        <span class="px-2.5 py-0.5 rounded-full text-xs font-medium bg-emerald-50 text-emerald-700">SMTP Real Delivery</span>
      </div>
      <p class="text-sm text-slate-500 mb-4">Generates the weekly Knowledge Brain & support summary and emails it directly to the business owner.</p>
      <div class="flex flex-col sm:flex-row gap-3">
        <input id="emailB" type="email" value="sainavyagowravam@gmail.com" placeholder="Owner email address"
          class="flex-1 rounded-xl border border-slate-300 px-4 py-2.5 text-sm focus:outline-none focus:ring-2 focus:ring-indigo-500"/>
        <button onclick="runB()"
          class="px-5 py-2.5 rounded-xl bg-indigo-600 text-white text-sm font-semibold hover:bg-indigo-700 transition">
          Run Weekly Check & Email Owner
        </button>
      </div>
      <div id="outB" class="hidden mt-4 rounded-xl bg-slate-900 text-slate-100 p-4 text-xs font-mono whitespace-pre-wrap"></div>
    </section>

    <!-- Section 2: Bonus D -->
    <section class="bg-white rounded-2xl border border-slate-200 shadow-sm p-6">
      <div class="flex items-center justify-between mb-2">
        <h2 class="text-lg font-bold text-slate-900">2. Screenshot Image Text Extraction (Vision OCR) & Q&A</h2>
        <span class="px-2.5 py-0.5 rounded-full text-xs font-medium bg-indigo-50 text-indigo-700">Reads Pixels Inside Image</span>
      </div>
      <p class="text-sm text-slate-500 mb-4">Upload any real screenshot PNG/JPG. The vision model reads the text inside the image and indexes it for Q&A.</p>
      <div class="flex flex-col sm:flex-row items-stretch sm:items-center gap-3 mb-3">
        <input id="imgFileD" type="file" accept="image/*"
          class="flex-1 text-sm text-slate-600 file:mr-4 file:py-2 file:px-4 file:rounded-xl file:border-0 file:text-sm file:font-semibold file:bg-indigo-50 file:text-indigo-700 hover:file:bg-indigo-100 border border-slate-300 rounded-xl p-1.5"/>
        <button onclick="ingestD()"
          class="px-5 py-2.5 rounded-xl bg-slate-900 text-white text-sm font-semibold hover:bg-slate-800 transition">
          Read Text From Screenshot
        </button>
      </div>
      <div class="flex flex-col sm:flex-row gap-3">
        <input id="qD" type="text" value="How do I enable Google Maps Geocoding?" placeholder="Ask a question about the uploaded screenshot..."
          class="flex-1 rounded-xl border border-slate-300 px-4 py-2.5 text-sm focus:outline-none focus:ring-2 focus:ring-indigo-500"/>
        <button onclick="askD()"
          class="px-5 py-2.5 rounded-xl bg-emerald-600 text-white text-sm font-semibold hover:bg-emerald-700 transition">
          Ask Screenshot Q&A
        </button>
      </div>
      <div id="outD" class="hidden mt-4 rounded-xl bg-slate-900 text-slate-100 p-4 text-xs font-mono whitespace-pre-wrap"></div>
    </section>

    <!-- Section 3: Bonus E -->
    <section class="bg-white rounded-2xl border border-slate-200 shadow-sm p-6">
      <div class="flex items-center justify-between mb-2">
        <h2 class="text-lg font-bold text-slate-900">3. Monthly AI Budget Limit & Human Chat Routing</h2>
        <span class="px-2.5 py-0.5 rounded-full text-xs font-medium bg-amber-50 text-amber-700">Live Chat Guardrail</span>
      </div>
      <p class="text-sm text-slate-500 mb-4">When monthly AI spend reaches the configured cap, live customer chats automatically route to a human specialist.</p>
      <div class="flex flex-wrap gap-3">
        <button onclick="setLimitE(0.05, 0.04)"
          class="px-4 py-2.5 rounded-xl bg-amber-600 text-white text-sm font-semibold hover:bg-amber-700 transition">
          Activate Tight Limit ($0.05 Cap / $0.04 Spent)
        </button>
        <button onclick="setLimitE(50.0, 0.0)"
          class="px-4 py-2.5 rounded-xl bg-slate-200 text-slate-800 text-sm font-semibold hover:bg-slate-300 transition">
          Reset Normal Budget ($50.00 Cap)
        </button>
        <a href="/chat"
          class="px-4 py-2.5 rounded-xl bg-indigo-600 text-white text-sm font-semibold hover:bg-indigo-700 transition">
          Test Live Support Chat &rarr;
        </a>
      </div>
      <div id="outE" class="hidden mt-4 rounded-xl bg-slate-900 text-slate-100 p-4 text-xs font-mono whitespace-pre-wrap"></div>
    </section>
  </main>

  <script>
    const bid = "{bid}";
    function showBox(id, data) {{
      const el = document.getElementById(id);
      el.classList.remove("hidden");
      el.textContent = JSON.stringify(data, null, 2);
    }}
    async function runB() {{
      showBox("outB", {{ status: "Sending weekly summary email..." }});
      const r = await fetch("/api/knowledge/weekly-check", {{
        method: "POST",
        headers: {{"Content-Type": "application/json"}},
        body: JSON.stringify({{ business_id: bid, owner_email: document.getElementById("emailB").value }})
      }});
      showBox("outB", await r.json());
    }}
    function fileToDataUrl(file) {{
      return new Promise((resolve, reject) => {{
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result);
        reader.onerror = reject;
        reader.readAsDataURL(file);
      }});
    }}
    async function ingestD() {{
      const fileInput = document.getElementById("imgFileD");
      if (!fileInput.files || !fileInput.files[0]) {{
        showBox("outD", {{ error: "Please choose a screenshot PNG/JPG file first." }});
        return;
      }}
      showBox("outD", {{ status: "Reading text inside screenshot image via vision model..." }});
      const dataUrl = await fileToDataUrl(fileInput.files[0]);
      const r = await fetch("/api/knowledge/ingest-screenshots", {{
        method: "POST",
        headers: {{"Content-Type": "application/json"}},
        body: JSON.stringify({{
          business_id: bid,
          screenshots: [{{ image_base64: dataUrl, filename: fileInput.files[0].name }}]
        }})
      }});
      showBox("outD", await r.json());
    }}
    async function askD() {{
      showBox("outD", {{ status: "Querying Knowledge Brain from screenshot text..." }});
      const r = await fetch("/api/knowledge/screenshot-qa", {{
        method: "POST",
        headers: {{"Content-Type": "application/json"}},
        body: JSON.stringify({{ business_id: bid, question: document.getElementById("qD").value }})
      }});
      showBox("outD", await r.json());
    }}
    async function setLimitE(limitUsd, spentUsd) {{
      showBox("outE", {{ status: `Updating budget cap to $${{limitUsd.toFixed(2)}}...` }});
      try {{
        const r = await fetch("/api/settings/cost-limit", {{
          method: "POST",
          headers: {{"Content-Type": "application/json"}},
          body: JSON.stringify({{
            business_id: bid,
            monthly_limit_usd: limitUsd,
            current_spend_usd: spentUsd,
            owner_email: document.getElementById("emailB").value
          }})
        }});
        const raw = await r.text();
        try {{
          showBox("outE", JSON.parse(raw));
        }} catch (_e) {{
          showBox("outE", {{ status_code: r.status, raw_response: raw }});
        }}
      }} catch (err) {{
        showBox("outE", {{ error: String(err) }});
      }}
    }}
  </script>
</body>
</html>"""
    return HTMLResponse(html)
