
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
