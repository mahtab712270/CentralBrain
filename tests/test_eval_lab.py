"""2.0 Phase 1: evaluation lab (golden questions, metrics, rankers, thresholds)."""

from __future__ import annotations

import json

import pytest
from central_brain.intelligence.eval_lab import (
    check_thresholds,
    delete_question,
    get_run,
    list_questions,
    list_runs,
    parse_thresholds,
    run_eval,
    save_question,
)
from central_brain.models import ValidationError


@pytest.fixture()
def admin(db, admin_token):
    return db.get_user_by_token(admin_token)


def _seed(db, admin, project="EvalP"):
    a = db.save(project=project, category="database", content="Orders are stored in PostgreSQL 16.", user=admin)
    b = db.save(project=project, category="api", content="Orders API paginates with cursor tokens.", user=admin)
    c = db.save(project=project, category="infrastructure", content="Deploys run on Docker via Cloudflare Tunnel.", user=admin)
    return a, b, c


def test_question_crud_and_validation(db, admin):
    a, _, _ = _seed(db, admin)
    q = save_question(db, "EvalP", "Where are orders stored?", expected_memory_ids=[a.id], tags=["db"], user=admin)
    assert q["expected_memory_ids"] == [a.id] and q["tags"] == ["db"]
    q2 = save_question(db, "EvalP", "Where are orders persisted?", expected_memory_ids=[a.id], question_id=q["id"], user=admin)
    assert q2["id"] == q["id"] and q2["question"] == "Where are orders persisted?"
    with pytest.raises(ValidationError):
        save_question(db, "EvalP", "No expectations?", user=admin)
    with pytest.raises(ValidationError):
        save_question(db, "EvalP", "Both?", expected_memory_ids=[a.id], expect_unknown=True, user=admin)
    other = db.save(project="OtherEval", category="api", content="Other project fact.", user=admin)
    with pytest.raises(ValidationError):
        save_question(db, "EvalP", "Cross project?", expected_memory_ids=[other.id], user=admin)
    assert len(list_questions(db, "EvalP", user=admin)) == 1
    delete_question(db, q["id"], user=admin)
    assert list_questions(db, "EvalP", user=admin) == []


def test_run_metrics_and_persistence(db, admin):
    a, b, c = _seed(db, admin)
    save_question(db, "EvalP", "orders stored postgresql", expected_memory_ids=[a.id], user=admin)
    save_question(db, "EvalP", "orders api paginates cursor", expected_memory_ids=[b.id], user=admin)
    save_question(db, "EvalP", "quantum flux capacitor warranty zebra", expect_unknown=True, user=admin)
    out = run_eval(db, "EvalP", ranker="rrf", user=admin)
    m = out["metrics"]
    assert m["questions"] == 3 and m["answerable"] == 2 and m["unknown_questions"] == 1
    assert m["recall@10"] == 1.0
    assert 0 < m["mrr"] <= 1.0
    assert m["citation_coverage"] == 1.0
    assert m["idk_accuracy"] in (0.0, 1.0)
    for key in ("precision@5", "latency_ms_p50", "latency_ms_p95", "duplicate_rate", "contradiction_rate", "stale_rate", "auto_save_precision"):
        assert key in m
    assert {k: out["config"][k] for k in ("ranker", "mode", "k")} == {"ranker": "rrf", "mode": "hybrid", "k": 10}
    assert out["config"]["abstain"]["enabled"] is True
    assert m["idk_accuracy"] == 1.0 and m["false_abstain_rate"] == 0.0
    runs = list_runs(db, "EvalP", user=admin)
    assert runs[0]["id"] == out["run_id"]
    detail = get_run(db, out["run_id"], user=admin)
    assert len(detail["results"]) == 3

    legacy = run_eval(db, "EvalP", ranker="legacy", user=admin)
    assert legacy["config"]["ranker"] == "legacy"
    assert len(list_runs(db, "EvalP", user=admin)) == 2


def test_run_requires_questions_and_valid_ranker(db, admin):
    _seed(db, admin)
    with pytest.raises(ValidationError):
        run_eval(db, "EvalP", user=admin)
    with pytest.raises(ValidationError):
        run_eval(db, "EvalP", ranker="magic", user=admin)


def test_health_rates(db, admin):
    db.save(project="Health", category="api", content="Same fact.", user=admin)
    db.save(project="Health", category="api", content="same   FACT.", user=admin)
    x = db.save(project="Health", category="api", content="Unique fact.", user=admin)
    save_question(db, "Health", "unique fact", expected_memory_ids=[x.id], user=admin)
    m = run_eval(db, "Health", user=admin, persist=False)["metrics"]
    assert m["duplicate_rate"] == pytest.approx(1 / 3, abs=1e-3)


def test_thresholds():
    t = parse_thresholds(["recall5=0.7", "mrr=0.5", "precision@5=0.2"])
    assert t == {"recall@5": 0.7, "mrr": 0.5, "precision@5": 0.2}
    assert check_thresholds({"recall@5": 0.8, "mrr": 0.6, "precision@5": 0.2}, t) == []
    fails = check_thresholds({"recall@5": 0.5, "mrr": 0.6}, t)
    assert len(fails) == 2
    with pytest.raises(ValidationError):
        parse_thresholds(["recall5"])


def test_mcp_eval_tools(db, admin):
    from central_brain.auth import reset_current_user, set_current_user
    from central_brain.server import (
        configure,
        eval_question_delete,
        eval_question_list,
        eval_question_save,
        eval_run,
        eval_run_list,
    )

    a, _, _ = _seed(db, admin, project="McpEval")
    configure(db)
    token = set_current_user(admin)
    try:
        q = json.loads(eval_question_save("McpEval", "orders stored postgresql", expected_memory_ids=[a.id]))
        assert q["id"]
        assert len(json.loads(eval_question_list("McpEval"))["questions"]) == 1
        run = json.loads(eval_run("McpEval"))
        assert run["metrics"]["recall@10"] == 1.0
        assert json.loads(eval_run_list("McpEval"))["runs"][0]["id"] == run["run_id"]
        assert json.loads(eval_question_delete(q["id"]))["deleted"] == q["id"]
        assert "error" in json.loads(eval_run("McpEval"))
    finally:
        reset_current_user(token)
