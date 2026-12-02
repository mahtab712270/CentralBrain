"""Phase 13.5: module manifest, compat check on a fixture project, learning proposals with eval replay."""

from __future__ import annotations

import json
import pathlib

import pytest
from central_brain import rbac
from central_brain.auth import reset_current_user, set_current_user
from central_brain.intelligence import learning_replay, module_intel
from central_brain.intelligence.proposals import approve_learning_proposal
from central_brain.models import ForbiddenError, ValidationError

FIX = pathlib.Path(__file__).parent / "fixtures" / "graphify" / "SecretsFx.payload.json"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("CENTRALBRAIN_RBAC_MODE", "enforce")
    monkeypatch.setenv("MEMORY_PROPOSE_ON_SAVE", "false")
    monkeypatch.setenv("CENTRALBRAIN_EMBED_PREWARM", "false")
    monkeypatch.setenv("CENTRALBRAIN_CONNECTOR_SCHEDULER", "off")
    monkeypatch.setenv("CENTRALBRAIN_LEARNING_REPLAY", "require")
    from central_brain.runtime.backend import configure_runtime_store

    configure_runtime_store("")
    yield
    rbac.reset_denial_cache()
    rbac.set_bot_guard(None)


@pytest.fixture()
def org(db, admin_token):
    admin = db.get_user_by_token(admin_token)
    for p in ("Acme", "Modules", "Studio"):
        db.create_project(p)
    db.code_ingest("Acme", "secretsfx", json.loads(FIX.read_text(encoding="utf-8")), actor=admin)
    reader, _ = db.create_user("md-reader", role="user")
    db.assign_project(reader.id, "Acme", "read")
    db.assign_project(reader.id, "Modules", "read")
    out, _ = db.create_user("md-out", role="user")
    db.assign_project(out.id, "Modules", "read")
    crm = db.save_module("Modules", "customer-crm", "Customer CRM", "crud", "csharp", user=admin)
    db.save_module_file(crm.id, path="Services/CustomerService.cs", kind="code", content="class Customer {}",
                        user=admin)
    orders = db.save_module("Modules", "orders", "Orders", "crud", "csharp", user=admin)
    db.save_module_file(orders.id, path="Services/OrderService.cs", kind="code", content="class OrderService {}",
                        user=admin)
    return {"admin": admin, "reader": db.get_user_by_id(reader.id), "out": db.get_user_by_id(out.id),
            "crm": crm, "orders": orders}


CRM = {"version": "2.1.0", "stacks": ["aspnet", "ef"], "dependencies": ["external:DbContext"],
       "required_config": ["Smtp:Host"], "provides": ["class:Customer", "db_table:tbl_customer"],
       "db_changes": [{"action": "create_table", "name": "tbl_customer"}],
       "api_changes": ["GET account/profile"], "install_steps": ["copy files"], "tests": ["CustomerServiceTests"],
       "changelog": ["2.1.0 first"]}
ORDERS = {"version": "1.0.0", "stacks": ["aspnet", "ef"], "dependencies": ["external:DbContext", "interface:IUserService"],
          "required_config": ["Smtp:Host"], "provides": ["service:OrderService", "db_table:tbl_order"],
          "db_changes": [{"action": "create_table", "name": "tbl_order"}], "api_changes": ["POST Order/Create"]}


def test_manifest_validation_and_checksums(db, org):
    with pytest.raises(ValidationError):
        module_intel.validate_manifest({"required_config": [{"key": "Jwt:Key", "value": "x"}]})
    with pytest.raises(ValidationError):
        module_intel.validate_manifest({"required_config": ["Jwt:Key=abc"]})
    with pytest.raises(ValidationError):
        module_intel.validate_manifest({"db_changes": [{"action": "truncate", "name": "t"}]})
    draft = module_intel.get_manifest(db, org["crm"].id, user=org["reader"])
    assert draft["stored"] is False and draft["checksums"]
    m = module_intel.save_manifest(db, org["crm"].id, CRM, user=org["admin"])
    assert m["stored"] and m["checksum_drift"] == [] and m["version"] == "2.1.0"
    assert list(m["checksums"]) == ["Services/CustomerService.cs"]
    db.save_module_file(org["crm"].id, path="Services/CustomerService.cs", kind="code", content="changed",
                        user=org["admin"])
    assert module_intel.get_manifest(db, org["crm"].id, user=org["reader"])["checksum_drift"] == [
        "Services/CustomerService.cs"]
    with pytest.raises(ForbiddenError):
        module_intel.save_manifest(db, org["crm"].id, CRM, user=org["reader"])


def test_compat_check_on_fixture_project(db, org):
    module_intel.save_manifest(db, org["crm"].id, CRM, user=org["admin"])
    module_intel.save_manifest(db, org["orders"].id, ORDERS, user=org["admin"])
    bad = module_intel.compat_check(db, org["crm"].id, "Acme", user=org["reader"])
    assert bad["compatible"] is False and bad["migration_required"] is True
    types = {c["type"] for c in bad["conflicts"]}
    assert {"name_clash", "db_exists", "route_clash"} <= types
    clash = next(c for c in bad["conflicts"] if c["type"] == "name_clash")
    assert clash["existing"]["id"].startswith("C-") and clash["existing"]["name"] == "Customer"
    assert "SecretsFx/Controllers/AccountController.cs" in bad["files_touched"]
    good = module_intel.compat_check(db, org["orders"].id, "Acme", user=org["reader"])
    assert good["compatible"] is True, good
    assert good["conflicts"] == [] and good["new_files"] == ["Services/OrderService.cs"]
    assert good["migration_required"] is True and "ef" in good["detected_stacks"]
    # Missing dependency -> incompatible.
    module_intel.save_manifest(db, org["orders"].id, {**ORDERS, "dependencies": ["interface:IPaymentGateway"]},
                               user=org["admin"])
    miss = module_intel.compat_check(db, org["orders"].id, "Acme", user=org["reader"])
    assert miss["compatible"] is False and miss["missing"][0]["type"] == "dependency"
    # Stack mismatch -> incompatible.
    module_intel.save_manifest(db, org["orders"].id, {**ORDERS, "stacks": ["android"]}, user=org["admin"])
    assert module_intel.compat_check(db, org["orders"].id, "Acme", user=org["reader"])["compatible"] is False
    # No code map -> unknown, not a guess.
    assert module_intel.compat_check(db, org["orders"].id, "Modules", user=org["reader"])["compatible"] is None
    # A space you cannot read is refused.
    with pytest.raises(ForbiddenError):
        module_intel.compat_check(db, org["orders"].id, "Acme", user=org["out"])


def test_compat_tool_mcp(db, org):
    from central_brain.tools.modules import module_compat_check

    module_intel.save_manifest(db, org["orders"].id, ORDERS, user=org["admin"])
    ctx = set_current_user(org["reader"])
    try:
        out = json.loads(module_compat_check(module_id=org["orders"].id, project="Acme"))
    finally:
        reset_current_user(ctx)
    assert out["compatible"] is True


def _proposal(db, org, keyword: float):
    from central_brain.embeddings.service import hybrid_weights

    base = hybrid_weights()
    return db.create_learning_proposal(project="Acme", proposal_type="ranking_adjustment", target="hybrid_weights",
                                       current_value={"weights": base},
                                       proposed_value={"weights": {**base, "keyword": keyword}},
                                       evidence_count=40, confidence=0.8, user=org["admin"])


def test_learning_replay_gates_approval(db, org):
    admin = org["admin"]
    m1 = db.save("Acme", "architecture", "Acme stores customers in tbl_customer via the FxEntities EF6 context.",
                 user=admin, source="developer_confirmed")
    db.save("Acme", "convention", "Acme controllers return ActionResult and use AllowAnonymous only on login.",
            user=admin, source="developer_confirmed")
    prop = _proposal(db, org, 0.45)
    with pytest.raises(ValidationError, match="replay"):
        approve_learning_proposal(db, prop.id, user=admin)
    # No golden questions -> replay is not ok, approval still refused.
    rep = learning_replay.replay(db, prop.id, user=admin)
    assert rep["ok"] is False and "golden" in rep["reason"]
    with pytest.raises(ValidationError):
        approve_learning_proposal(db, prop.id, user=admin)
    db.save_eval_question("Acme", "Where are customers stored?", expected_memory_ids=[m1.id], user=admin)
    db.save_eval_question("Acme", "What is the capital of Mars?", expect_unknown=True, user=admin)
    rep = learning_replay.replay(db, prop.id, user=admin)
    assert set(rep) >= {"current", "proposed", "delta", "affected_queries", "expected_benefit", "regression_risk"}
    assert rep["simulated"] is True and rep["current"]["questions"] == 2
    stored = db.get_learning_proposal(prop.id, user=admin).metrics["eval_replay"]
    assert stored["fingerprint"] == rep["fingerprint"]
    if rep["ok"]:
        out = approve_learning_proposal(db, prop.id, user=admin)
        assert out["applied"]["policy"] is not None
    else:
        with pytest.raises(ValidationError, match="regression"):
            approve_learning_proposal(db, prop.id, user=admin)


def test_replay_regression_blocks(db, org, monkeypatch):
    prop = _proposal(db, org, 0.45)
    fake = {"ok": False, "problems": ["Recall@5 drops by 0.1"], "fingerprint": learning_replay.fingerprint(prop)}
    db.set_learning_proposal_metrics(prop.id, {"eval_replay": fake})
    with pytest.raises(ValidationError, match="Recall@5 drops"):
        approve_learning_proposal(db, prop.id, user=org["admin"])
    ok = {**fake, "ok": True, "problems": []}
    db.set_learning_proposal_metrics(prop.id, {"eval_replay": ok})
    assert approve_learning_proposal(db, prop.id, user=org["admin"])["applied"]["policy"] is not None
    # Policy is active only after approval; the replay override never leaks.
    from central_brain.intelligence.adaptive_retrieval import _POLICY_OVERRIDE

    assert _POLICY_OVERRIDE.get() is None


def test_replay_needs_admin(db, org):
    prop = _proposal(db, org, 0.45)
    from central_brain.tools.learning import memory_learning_proposal_replay

    ctx = set_current_user(org["reader"])
    try:
        out = json.loads(memory_learning_proposal_replay(proposal_id=prop.id))
    finally:
        reset_current_user(ctx)
    assert "error" in out
