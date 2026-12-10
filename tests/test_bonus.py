import base64
from fastapi.testclient import TestClient
from app.main import app

client = TestClient(app)


def test_bonus_a():
    resp = client.get("/embed.js?business_id=test-biz-a")
    assert resp.status_code == 200
    assert "/api/widget/chat" in resp.text


def test_bonus_b():
    resp = client.post("/api/knowledge/weekly-check", json={"business_id": "test-biz-b"})
    assert resp.status_code == 200
    data = resp.json()
    assert "checked_count" in data and "owner_email" in data


def test_bonus_c():
    resp = client.post(
        "/api/support/escalate-ticket",
        json={"business_id": "test-biz-c", "message": "Contact me at test@example.com or +919876543210"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert str(data.get("ticket_number") or "").startswith("TKT-")
    assert "test@example.com" not in str(data)


def test_bonus_d():
    tiny_png = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii")
    ingest_resp = client.post(
        "/api/knowledge/ingest-screenshots",
        json={
            "business_id": "test-biz-d",
            "screenshot_texts": ["Refund policy: 30-day full refund on unopened items."],
            "screenshots": [{"filename": "policy.png", "image_base64": tiny_png}],
        },
    )
    assert ingest_resp.status_code == 200
    qa_resp = client.post(
        "/api/knowledge/screenshot-qa",
        json={"business_id": "test-biz-d", "question": "What is the refund policy?"},
    )
    assert qa_resp.status_code == 200
    assert qa_resp.json().get("answer")


def test_bonus_e():
    client.post(
        "/api/settings/cost-limit",
        json={"business_id": "test-biz-e", "monthly_limit_usd": 0.05, "current_spend_usd": 0.05},
    )
    chat_resp = client.post(
        "/api/support/cost-guarded-chat",
        json={"business_id": "test-biz-e", "message": "Need help with my order"},
    )
    assert chat_resp.status_code == 200
    assert chat_resp.json().get("routed_to") == "human"
