"""2.2.0 Phase 9: search honesty ("no confident match") and the weekly eval job."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from central_brain.intelligence import abstention
from central_brain.intelligence.eval_lab import save_question
from central_brain.models import Memory
from central_brain.runtime import eval_schedule, metrics
from starlette.testclient import TestClient

NEG = "quantum flux capacitor warranty zebra"


def _mem(mid: int, *, sim: float | None = None, kw: int | None = None) -> Memory:
    m = Memory(id=mid, project="P", category="api", content="x", importance=3, confidence=0.8,
               source="ai_inferred", status="active",
               created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z")
    m.why = {"keyword_rank": kw, "semantic_similarity": sim}
    return m


CFG = abstention.AbstainSettings()


def test_decide_rules():
    assert not abstention.decide([], [], CFG).confident
    assert abstention.decide([_mem(1, sim=0.1, kw=1)], ["kafka", "stripe"], CFG).confident
    low = abstention.decide([_mem(1, sim=0.50)], [], CFG)
    assert not low.confident and "below 0.55" in low.reason
    assert abstention.decide([_mem(1, sim=0.66)], [], CFG).confident
    two = abstention.decide([_mem(1, sim=0.90)], ["helm", "kubernet"], CFG)
    assert not two.confident and "helm" in two.reason
    one_low = abstention.decide([_mem(1, sim=0.715)], ["io"], CFG)
    assert not one_low.confident
    one_high = abstention.decide([_mem(1, sim=0.76)], ["authent"], CFG)
    assert one_high.confident and one_high.status == "answered"
    assert abstention.decide([_mem(1, sim=0.6), _mem(2, sim=0.8)], ["x"], CFG).top_similarity == 0.8
    # one plain lowercase unknown word ("straight") is just wording: not enough to abstain
    assert abstention.decide([_mem(1, sim=0.60)], ["straight"], CFG, named_unknown=[]).confident
    assert not abstention.decide([_mem(1, sim=0.68)], ["mongodb"], CFG, named_unknown=["mongodb"]).confident


def test_named_tokens():
    assert abstention.is_named_token("iOS", 3) and abstention.is_named_token("MongoDB", 0)
    assert abstention.is_named_token("Kafka", 5) and abstention.is_named_token("2022", 2)
    assert not abstention.is_named_token("Terraform", 0) and not abstention.is_named_token("straight", 4)
    toks = [("How", "how"), ("does", "doe"), ("Acme", "acme"), ("use", "use"), ("Kafka", "kafka"),
            ("straight", "straight")]
    assert abstention.named_terms(toks, ["kafka", "straight"]) == ["kafka"]


def test_query_lexeme_tokens(db):
    toks = db.query_lexeme_tokens("Is the iOS app on MongoDB?")
    assert ("iOS", "io") in toks and ("MongoDB", "mongodb") in toks


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("CENTRALBRAIN_ABSTAIN_MIN_SIM", "0.7")
    monkeypatch.setenv("CENTRALBRAIN_ABSTAIN_STRICT_SIM", "0.9")
    monkeypatch.setenv("CENTRALBRAIN_ABSTAIN_MAX_UNKNOWN_TERMS", "3")
    monkeypatch.setenv("CENTRALBRAIN_ABSTAIN_SHOW_LOW", "off")
    cfg = abstention.settings()
    assert (cfg.min_sim, cfg.strict_sim, cfg.max_unknown, cfg.show_low) == (0.7, 0.9, 3, False)
    assert not abstention.decide([_mem(1, sim=0.66)], [], cfg).confident
    conf = abstention.decide([_mem(1, sim=0.1)], [], cfg)
    answers, low = abstention.split_results([_mem(1, sim=0.1)], conf, cfg)
    assert answers == [] and low == []
    monkeypatch.setenv("CENTRALBRAIN_ABSTAIN", "off")
    off = abstention.settings()
    answers, low = abstention.split_results([_mem(1, sim=0.1)], conf, off)
    assert len(answers) == 1 and low == []


def test_unknown_query_terms_scoped(db, admin_user):
    db.save(project="HonestA", category="api", content="Orders API paginates with cursor tokens.", user=admin_user)
    db.save(project="HonestB", category="api", content="Kafka topics carry order events.", user=admin_user)
    assert db.unknown_query_terms("orders kafka", project="HonestA", user=admin_user) == ["kafka"]
    assert db.unknown_query_terms("orders kafka", project="HonestB", user=admin_user) == []
    assert db.unknown_query_terms("", project="HonestA") == []


def test_semantic_mode_reports_similarity(db, admin_user):
    db.save(project="HonestS", category="api", content="Orders API paginates with cursor tokens.", user=admin_user)
    hits = db.search("orders api", project="HonestS", mode="semantic", user=admin_user)
    assert hits and hits[0].why.get("semantic_similarity") is not None


def test_mcp_search_abstains_and_flags_low_hits(db, admin_user):
    from central_brain.auth import reset_current_user, set_current_user
    from central_brain.server import configure, memory_search

    db.save(project="HonestM", category="api", content="Orders API paginates with cursor tokens.", user=admin_user)
    configure(db)
    token = set_current_user(admin_user)
    try:
        out = json.loads(memory_search(NEG, project="HonestM"))
        assert out["answer_status"] == "no_confident_match"
        assert out["memories"] == []
        assert "I don't know" in out["message"]
        assert all(h["low_confidence"] is True for h in out["low_confidence_hits"])
        assert out["confidence"]["unknown_terms"]
        ok = json.loads(memory_search("orders api paginates", project="HonestM"))
        assert ok["answer_status"] == "answered" and ok["memories"]
        assert "low_confidence_hits" not in ok
    finally:
        reset_current_user(token)
    logged = db.search_stats(days=7, project="HonestM")
    assert logged["total_searches"] == 2 and logged["zero_hit_count"] == 1


def test_api_search_abstains(db, admin_user, admin_token):
    from central_brain.server import create_app

    db.save(project="HonestH", category="api", content="Orders API paginates with cursor tokens.", user=admin_user)
    headers = {"Authorization": f"Bearer {admin_token}"}
    with TestClient(create_app(db=db)) as client:
        r = client.get("/api/search", params={"q": NEG, "project": "HonestH"}, headers=headers)
        assert r.status_code == 200
        body = r.json()
        assert body["answer_status"] == "no_confident_match" and body["memories"] == []
        r2 = client.get("/api/search", params={"q": "orders cursor", "project": "HonestH"}, headers=headers)
        assert r2.json()["answer_status"] == "answered" and r2.json()["memories"]
        page = client.get("/search", params={"q": NEG, "project": "HonestH"}, headers=headers)
        assert page.status_code == 200 and "No confident match" in page.text


def test_schedule_math():
    assert eval_schedule.parse_schedule("mon 03:00") == (0, 3, 0)
    assert eval_schedule.parse_schedule("Friday 23:30") == (4, 23, 30)
    assert eval_schedule.parse_schedule("off") is None
    with pytest.raises(eval_schedule.ScheduleError):
        eval_schedule.parse_schedule("someday 3pm")
    dhaka = eval_schedule.parse_tz("Asia/Dhaka")
    fixed = eval_schedule.parse_tz("+06:00")
    now = datetime(2026, 11, 23, 9, 0, tzinfo=timezone.utc)  # Mon 15:00 Dhaka
    for tz in (dhaka, fixed):
        slot = eval_schedule.last_slot(now, (0, 3, 0), tz)
        assert slot == datetime(2026, 11, 22, 21, 0, tzinfo=timezone.utc)  # Mon 03:00 Dhaka
        assert eval_schedule.next_slot(now, (0, 3, 0), tz) == slot + timedelta(days=7)
    early = datetime(2026, 11, 22, 20, 0, tzinfo=timezone.utc)  # Mon 02:00 Dhaka
    assert eval_schedule.last_slot(early, (0, 3, 0), fixed) == datetime(2026, 11, 15, 21, 0, tzinfo=timezone.utc)


def test_regressions_and_baseline():
    base = eval_schedule.parse_baseline("recall5=0.727,mrr=0.69,idk_accuracy=0.9")
    assert base == {"recall@5": 0.727, "mrr": 0.69, "idk_accuracy": 0.9}
    assert eval_schedule.regressions({"recall@5": 0.7273, "mrr": 0.6903, "idk_accuracy": 1.0}, base) == []
    fails = eval_schedule.regressions({"recall@5": 0.6364, "mrr": 0.69, "idk_accuracy": None}, base)
    assert len(fails) == 1 and fails[0].startswith("recall@5")


@pytest.fixture(autouse=True)
def _clean_eval_meta(db):
    with db.connect() as conn:
        conn.execute("DELETE FROM system_meta WHERE key = %s", (eval_schedule.META_KEY,))
        conn.commit()
    yield


def _seed_eval(db, admin_user, project):
    a = db.save(project=project, category="database", content="Orders are stored in PostgreSQL 16.", user=admin_user)
    save_question(db, project, "orders stored postgresql", expected_memory_ids=[a.id], user=admin_user)
    save_question(db, project, NEG, expect_unknown=True, user=admin_user)


def test_weekly_scheduler_runs_once_and_exports(db, admin_user, monkeypatch):
    _seed_eval(db, admin_user, "WeeklyOk")
    monkeypatch.setenv("CENTRALBRAIN_EVAL_SCHEDULE", "mon 03:00")
    monkeypatch.setenv("CENTRALBRAIN_EVAL_TZ", "+06:00")
    monkeypatch.setenv("CENTRALBRAIN_EVAL_PROJECTS", "WeeklyOk")
    monkeypatch.setenv("CENTRALBRAIN_EVAL_BASELINE", "recall@10=1.0,idk_accuracy=1.0")
    sched = eval_schedule.WeeklyEvalScheduler(db)
    now = datetime(2026, 11, 22, 21, 5, tzinfo=timezone.utc)  # 5 min after Mon 03:00 Dhaka
    state = sched.tick(now)
    assert state is not None
    res = state["results"]["WeeklyOk"]
    assert res["regression"] is False and res["run_id"]
    assert sched.tick(now) is None  # same slot: not again
    assert sched.tick(now + timedelta(days=2)) is None  # outside catch-up window
    run = db.get_eval_run(res["run_id"])
    assert run["config"]["trigger"] == "weekly"
    text = metrics.render_prometheus()
    assert 'centralbrain_eval_regression{project="WeeklyOk"} 0.0' in text
    assert 'centralbrain_eval_metric{metric="idk_accuracy",project="WeeklyOk"} 1.0' in text
    st = eval_schedule.status(db, now)
    assert st["schedule"] == "mon 03:00" and st["next_run"].startswith("2026-11-30T03:00")


def test_weekly_regression_alert(db, admin_user, monkeypatch, caplog):
    _seed_eval(db, admin_user, "WeeklyBad")
    monkeypatch.setenv("CENTRALBRAIN_EVAL_PROJECTS", "WeeklyBad")
    monkeypatch.setenv("CENTRALBRAIN_EVAL_BASELINE", "recall@10=1.0,mrr=1.01")
    with caplog.at_level("WARNING", logger="central_brain.eval_schedule"):
        state = eval_schedule.run_weekly(db, trigger="cli")
    res = state["results"]["WeeklyBad"]
    assert res["regression"] is True and any("mrr" in f for f in res["failures"])
    assert any("ALERT eval_regression" in r.getMessage() for r in caplog.records)
    audit = db.list_audit(action="eval.regression")
    assert audit and audit[0]["project"] == "WeeklyBad"
    assert 'centralbrain_eval_regression{project="WeeklyBad"} 1.0' in metrics.render_prometheus()
    assert "last_slot" not in state or state.get("last_trigger") == "cli"


def test_eval_page_shows_weekly_card(db, admin_user, admin_token, monkeypatch):
    from central_brain.server import create_app

    _seed_eval(db, admin_user, "WeeklyUi")
    monkeypatch.setenv("CENTRALBRAIN_EVAL_SCHEDULE", "mon 03:00")
    with TestClient(create_app(db=db)) as client:
        page = client.get("/eval", params={"project": "WeeklyUi"},
                          headers={"Authorization": f"Bearer {admin_token}"})
        assert page.status_code == 200
        assert "Weekly eval" in page.text and "mon 03:00" in page.text


def test_cli_add_unknown_is_idempotent(db, admin_user, monkeypatch, capsys):
    from central_brain import admin

    db.save(project="CliNeg", category="api", content="Some fact.", user=admin_user)
    monkeypatch.setattr(admin, "_db", lambda: db)
    assert admin.main(["eval", "add-unknown", "CliNeg", "Who won the 2022 FIFA World Cup?"]) == 0
    assert admin.main(["eval", "add-unknown", "CliNeg", "who won the 2022 FIFA world cup?"]) == 0
    qs = db.list_eval_questions("CliNeg")
    assert len(qs) == 1 and qs[0]["expect_unknown"] and "negative" in qs[0]["tags"]
    assert "already present" in capsys.readouterr().out


def test_compose_app_env_has_phase9_settings():
    from pathlib import Path

    import yaml

    data = yaml.safe_load((Path(__file__).resolve().parents[1] / "docker-compose.yml").read_text())
    env = data["services"]["app"]["environment"]
    for key in (
        "CENTRALBRAIN_ABSTAIN", "CENTRALBRAIN_ABSTAIN_MIN_SIM", "CENTRALBRAIN_ABSTAIN_STRICT_SIM",
        "CENTRALBRAIN_ABSTAIN_MAX_UNKNOWN_TERMS", "CENTRALBRAIN_EVAL_SCHEDULE", "CENTRALBRAIN_EVAL_TZ",
        "CENTRALBRAIN_EVAL_BASELINE",
    ):
        assert key in env
    assert "mon 03:00" in env["CENTRALBRAIN_EVAL_SCHEDULE"]
    assert "0.72" in env["CENTRALBRAIN_ABSTAIN_STRICT_SIM"]
