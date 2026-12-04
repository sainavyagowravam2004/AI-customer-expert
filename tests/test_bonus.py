
from fastapi.testclient import TestClient
from app.main import app

client = TestClient(app)

def test_bonus_a_embed_script_and_validation():
    res = client.get("/embed.js?business_id=demo-biz")
    assert res.status_code == 200
    assert "/api/widget/chat" in res.text

    bad = client.post("/api/widget/chat", json={"business_id": "", "message": ""})
    assert bad.status_code == 400


def test_bonus_b_weekly_check_validation():
    res = client.post("/api/knowledge/weekly-check", json={"business_id": ""})
    assert res.status_code == 400


def test_bonus_c_helpdesk_ticket_masks_pii():
    res = client.post(
        "/api/support/escalate-ticket",
        json={
            "business_id": "demo-biz",
            "message": "Call me at +91 98765 43210 or email user@example.com for help.",
            "webhook_url": "",
        },
    )
    assert res.status_code == 200
    data = res.json()
    assert data["ticket_number"].startswith("TKT-")
    assert "user@example.com" not in data["masked_message"]
    assert "98765" not in data["masked_message"]
    assert data["ticket_number"] in data["chat_reply"]


def test_bonus_d_screenshot_ingestion_and_answer():
    html_page = '<p>Help doc</p><img src="2fa-code.png" alt="Backup recovery code is 849201 inside screenshot">'
    ing = client.post(
        "/api/knowledge/ingest-screenshots",
        json={"business_id": "demo-biz", "html": html_page},
    )
    assert ing.status_code == 200
    assert ing.json()["extracted_count"] == 1

    ans = client.get(
        "/api/knowledge/screenshot-answer",
        params={"business_id": "demo-biz", "question": "What is the backup recovery code shown in the screenshot?"},
    )
    assert ans.status_code == 200
    assert "849201" in ans.json()["answer"]


def test_bonus_e_monthly_cost_limit_routes_to_human_and_emails_owner():
    cfg = client.post(
        "/api/settings/cost-limit",
        json={
            "business_id": "budget-biz",
            "monthly_cost_limit": 10.0,
            "current_spend": 10.0,
            "owner_email": "founder@budget-biz.com",
        },
    )
    assert cfg.status_code == 200

    res = client.post(
        "/api/support/cost-guarded-chat",
        json={"business_id": "budget-biz", "message": "Need help with billing"},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["routed_to"] == "human"
    assert data["owner_emailed"] == "founder@budget-biz.com"
