import datetime as dt
import json
import os

import pytest

from odooguard import jobs, restoretest
from odooguard.history import History
from odooguard.util import OdooGuardError

UTC = dt.timezone.utc
WHEN = dt.datetime(2026, 11, 22, 16, 0, tzinfo=UTC)


# ------------------------------------------------------------------ restoretest
def test_test_db_name():
    n = restoretest.test_db_name("LNHC_Prod_2025", WHEN)
    assert n.startswith("ogtest_LNHC_Prod_2025_20261122_") and len(n) <= 63


@pytest.mark.parametrize("line,level", [
    ("LOG:  recovery stopping before commit of transaction 733, time 2026-11-22 16:00:05.1+00", "ok"),
    ("LOG:  recovery stopping before commit of transaction 733, time 2026-11-22 15:40:00+00", "critical"),
    ("LOG:  last completed transaction was at log time 2026-11-22 15:59:58.3+00", "ok"),
    ("LOG:  last completed transaction was at log time 2026-11-22 16:30:00+00", "critical"),
    ("", "warning"),
])
def test_stop_point(line, level):
    assert restoretest.check_stop_point(line, WHEN).level == level


def test_compare_controls():
    prod = {"partners": 1000, "users": 50, "account_moves": 20000, "attachments": 5000}
    ok = {"partners": 990, "users": 50, "account_moves": 19900, "attachments": 4990}
    assert restoretest.compare_controls(ok, prod, 0.10).level == "ok"
    old = {**ok, "account_moves": 12000}
    c = restoretest.compare_controls(old, prod, 0.10)
    assert c.level == "warning" and "account_moves" in c.detail
    assert restoretest.compare_controls({"partners": 0, "users": 1}, prod, 0.1).level == "critical"
    assert restoretest.compare_controls(ok, None, 0.1).level == "warning"


def test_format_report():
    rep = {"started_at": 0, "ended_at": 120, "point": WHEN.isoformat(), "target": "testvm (1.2.3.4)",
           "level": "ok", "databases": [{"db": "A", "test_db": "ogtest_A", "level": "ok",
                                         "checks": [{"name": "Restauration", "level": "ok", "detail": "x"}],
                                         "durations": {"total_s": 100}}]}
    txt = restoretest.format_report(rep)
    assert "ogtest_A" in txt and "Restauration" in txt


class FakeAgent:
    calls = []
    report = {}
    prod = {}

    def __init__(self, target):
        self.target = target

    def call(self, verb, *a, **k):
        FakeAgent.calls.append((self.target.name, verb, *a))

    def call_json(self, verb, *a, **k):
        FakeAgent.calls.append((self.target.name, verb, *a))
        if verb == "db-report":
            return FakeAgent.prod
        if verb == "db-list-test":
            return {"databases": ["ogtest_A_20261101_1600", "ogtest_A_20261108_1600", "ogtest_A_20261122_1600"]}
        return {}


def _tester(cfg, monkeypatch, control, http_level="ok"):
    from odooguard.audit import Auditor
    FakeAgent.calls = []
    FakeAgent.prod = {"partners": 100, "users": 5, "attachments": 10}

    class FakeRestorer:
        def __init__(self, *a):
            pass

        def restore_db(self, **kw):
            assert kw["neutralize"] is True and kw["target_name"] == "testvm"
            return {"pg_restore_s": 30, "transfer_s": 20, "control": control,
                    "recovery_point": "LOG:  last completed transaction was at log time 2026-11-22 15:59:00+00"}
    monkeypatch.setattr(restoretest, "Agent", FakeAgent)
    monkeypatch.setattr(restoretest, "Restorer", FakeRestorer)
    monkeypatch.setattr(restoretest, "http_check",
                        lambda url, db, t: restoretest.Check("Odoo démarre, /web/login répond", http_level, url))
    cfg.targets["testvm"].odoo_url = "http://vm:8069"
    from odooguard import testvm
    monkeypatch.setattr(testvm, "prepare", lambda c, a, **k: {"message": "VM de test prête", "warnings": 0})
    h = History(cfg.history_db)
    return restoretest.RestoreTester(cfg, Auditor(h, cfg.audit_log), h)


GOOD = {"partners": 99, "users": 5, "attachments": 10, "attachments_sampled": 10, "attachments_missing": 0,
        "neutralized": "True", "last_activity": "2026-11-22T15:30:00"}


def test_restore_test_success_and_cleanup(cfg, monkeypatch):
    t = _tester(cfg, monkeypatch, GOOD)
    t.settings.keep_last = 1
    r = t.test_one("A", WHEN)
    assert r["level"] == "ok", r["checks"]
    drops = [c for c in FakeAgent.calls if c[1] == "db-drop-test"]
    # 1 suppression préalable du nom courant + 2 anciennes bases (keep_last=1)
    assert {c[2] for c in drops} >= {"ogtest_A_20261101_1600", "ogtest_A_20261108_1600"}
    assert ("odoo", "db-report", "A") in FakeAgent.calls  # comparaison en lecture sur la production


@pytest.mark.parametrize("change,check", [
    ({"attachments_missing": 3}, "Pièces jointes lisibles"),
    ({"neutralized": None}, "Copie neutralisée"),
    ({"last_activity": "2026-11-22T17:00:00"}, "Fraîcheur des données"),
    ({"partners": 0}, "Comptages de contrôle"),
])
def test_restore_test_critical_cases(cfg, monkeypatch, change, check):
    r = _tester(cfg, monkeypatch, {**GOOD, **change}).test_one("A", WHEN)
    assert r["level"] == "critical"
    assert any(c["name"] == check and c["level"] == "critical" for c in r["checks"])


def test_restore_test_http_failure(cfg, monkeypatch):
    r = _tester(cfg, monkeypatch, GOOD, http_level="critical").test_one("A", WHEN)
    assert r["level"] == "critical"


def test_restore_test_never_on_production(cfg, monkeypatch):
    t = _tester(cfg, monkeypatch, GOOD)
    t.settings.target = "odoo"
    with pytest.raises(OdooGuardError, match="production"):
        t.run()


def test_run_saves_and_sends(cfg, monkeypatch):
    sent = []
    monkeypatch.setattr(restoretest.notify, "dispatch", lambda *a, **k: sent.append((a, k)))
    t = _tester(cfg, monkeypatch, GOOD)
    rep = t.run(databases=["A"], point="2026-11-22 16:00")
    assert rep["level"] == "ok" and json.load(open(rep["file"]))["databases"][0]["db"] == "A"
    assert sent and sent[0][1]["force_all"] is True and "RÉUSSI" in sent[0][0][2]


# ------------------------------------------------------------------ jobs
def base(**kw):
    p = {"db": "LNHC_Prod_2025", "as_name": "COPIE_1", "target": "testvm", "when": None,
         "replace": False, "neutralize": "auto", "with_filestore": True, "confirm": None}
    p.update(kw)
    return p


def test_validate_roles(cfg):
    with pytest.raises(OdooGuardError, match="opérateur"):
        jobs.validate_restore_params(cfg, "lecteur", base())
    assert jobs.validate_restore_params(cfg, "operateur", base())["as_name"] == "COPIE_1"
    with pytest.raises(OdooGuardError, match="admin"):
        jobs.validate_restore_params(cfg, "operateur", base(replace=True, confirm="COPIE_1"))
    with pytest.raises(OdooGuardError, match="retaper"):
        jobs.validate_restore_params(cfg, "admin", base(replace=True, confirm="COPIE"))
    v = jobs.validate_restore_params(cfg, "admin", base(replace=True, confirm="COPIE_1"))
    assert v["replace"]


def test_validate_rules(cfg):
    with pytest.raises(OdooGuardError, match="inconnue"):
        jobs.validate_restore_params(cfg, "admin", base(db="AUTRE"))
    with pytest.raises(OdooGuardError, match="futur"):
        jobs.validate_restore_params(cfg, "admin", base(when="2099-01-01T00:00:00+00:00"))
    with pytest.raises(OdooGuardError, match="même nom en production"):
        jobs.validate_restore_params(cfg, "admin", base(target="odoo", as_name="LNHC_Prod_2025"))
    with pytest.raises(OdooGuardError, match="neutralisée"):
        jobs.validate_restore_params(cfg, "admin", base(neutralize="no"))
    with pytest.raises(OdooGuardError):
        jobs.validate_restore_params(cfg, "admin", base(as_name="x;drop"))


def test_worker_runs_job_with_actor(cfg, monkeypatch):
    seen = {}

    class FakeRestorer:
        def __init__(self, cfg, auditor):
            pass

        def restore_db(self, **kw):
            import os
            seen.update(kw, actor=os.environ.get("ODOOGUARD_ACTOR"))
            return {"control": {"partners": 1}}
    monkeypatch.setattr(jobs, "Restorer", FakeRestorer)
    h = History(cfg.history_db)
    jid = h.job_create("alice", "operateur", "restore-db", base(when="2026-11-22T16:00:00+01:00"))
    bad = h.job_create("bob", "lecteur", "restore-db", base())
    jobs.worker(cfg, h, once=True)
    j = h.job_get(jid)
    assert j["status"] == "success" and seen["actor"] == "alice" and seen["as_name"] == "COPIE_1"
    assert "travail terminé" in open(j["log_path"]).read()
    b = h.job_get(bad)
    assert b["status"] == "failed" and "opérateur" in b["error"]


def test_stale_jobs_failed(cfg):
    h = History(cfg.history_db)
    jid = h.job_create("a", "admin", "restore-test", {})
    h.job_claim()
    assert h.jobs_fail_stale() == 1 and h.job_get(jid)["status"] == "failed"


# ------------------------------------------------------------------ état
def test_status_restore_test_component(cfg, monkeypatch):
    from odooguard import status as status_mod
    from tests.test_history_status import _patch
    cfg.destinations.clear()
    _patch(monkeypatch, wal_lag=2, backup_age=3600, snap_age=600)
    h = History(cfg.history_db)
    comp = lambda: next(c for c in status_mod.compute(cfg, h)["components"] if c["name"] == "restore-test")  # noqa: E731
    assert comp()["level"] == "critical"  # jamais testé
    rid = h.start("restore-test", "hebdo")
    h.finish(rid, "success", message="test ok")
    assert comp()["level"] == "ok"
    rid = h.start("restore-test", "hebdo")
    h.finish(rid, "failed", message="pièces jointes manquantes")
    assert comp()["level"] == "critical"


# ------------------------------------------------------------------ phase 3 bis : manifeste NAS
def test_write_manifest(cfg, tmp_path):
    import hashlib
    import os

    from odooguard import dest as dest_mod
    d = cfg.destinations["nas1"]
    d.path = str(tmp_path / "nas")
    for rel, data in (("pgbackrest/backup/lnhc/backup.info", b"x" * 10),
                      ("restic/data/ab/abcd", b"y" * 100), ("restic/locks/l1", b"z"),
                      ("restic/index/i.tmp", b"t")):
        p = os.path.join(d.path, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "wb").write(data)
    r = dest_mod.write_manifest(cfg, d, "20261123-010000F", 12)
    assert r == {"file_count": 2, "total_bytes": 110}
    tsv = open(os.path.join(d.path, "MANIFEST.files.tsv"), "rb").read()
    assert tsv == b"pgbackrest/backup/lnhc/backup.info\t10\nrestic/data/ab/abcd\t100\n"
    head = json.load(open(os.path.join(d.path, "MANIFEST.json")))
    assert head["files_sha256"] == hashlib.sha256(tsv).hexdigest()
    assert head["pgbackrest_last_backup"] == "20261123-010000F" and head["file_count"] == 2


def test_restore_test_prepare_failure_is_warning(cfg, monkeypatch):
    from odooguard import testvm
    t = _tester(cfg, monkeypatch, GOOD)
    monkeypatch.setattr(restoretest.notify, "dispatch", lambda *a, **k: None)

    def boom(*a, **k):
        raise OdooGuardError("agent ancien", "usage")
    monkeypatch.setattr(testvm, "prepare", boom)
    rep = t.run(databases=["A"], point="2026-11-22 16:00")
    first = rep["databases"][0]["checks"][0]
    assert first["name"] == "Préparation de la VM de test" and first["level"] == "warning"
    assert rep["level"] == "warning"


def test_restore_test_orphan_assets_warning(cfg, monkeypatch):
    t = _tester(cfg, monkeypatch, GOOD)
    orig = restoretest.Restorer.restore_db

    def with_orphans(self, **kw):
        return {**orig(self, **kw), "orphan_assets": ["website_payment:website_payment/static/x.js"]}
    monkeypatch.setattr(restoretest.Restorer, "restore_db", with_orphans)
    r = t.test_one("A", WHEN)
    c = next(c for c in r["checks"] if c["name"] == "Règles d'interface orphelines")
    assert c["level"] == "warning" and "production" in c["detail"]


def test_worker_testvm_prepare_uses_and_erases_secrets(cfg, monkeypatch):
    from odooguard import settings, testvm
    seen = {}
    monkeypatch.setattr(testvm, "bootstrap", lambda c, u, pw, rpw="", **k: seen.update(user=u, pw=pw, rpw=rpw))
    monkeypatch.setattr(testvm, "prepare", lambda c, a, **k: {"message": "VM de test prête", **k})
    tok = settings.stash_secret(cfg, "S3cret!")
    h = History(cfg.history_db)
    jid = h.job_create("ada", "admin", "testvm-prepare", {"ssh_user": "hbadi", "password_token": tok})
    denied = h.job_create("op", "operateur", "testvm-prepare", {})
    jobs.worker(cfg, h, once=True)
    jobs.worker(cfg, h, once=True)
    assert h.job_get(jid)["status"] == "success", h.job_get(jid)["error"]
    assert seen == {"user": "hbadi", "pw": "S3cret!", "rpw": ""}
    assert not os.listdir(settings._secrets_dir(cfg))  # secret effacé après usage
    assert "S3cret!" not in open(h.job_get(jid)["log_path"]).read()
    assert h.job_get(denied)["status"] == "failed"


def _promote_restorer(cfg, monkeypatch, control):
    from odooguard import restore
    from odooguard.audit import Auditor
    calls = []

    class Agent:
        def __init__(self, t):
            self.t = t

        def call_json(self, verb, *a, **k):
            calls.append((verb, *a))
            if verb == "db-exists":
                return {"exists": a[0] == "LNHC_Prod_2025"}
            if verb == "db-report":
                return control
            if verb == "db-promote":
                return {"promoted": a[1], "previous": "LNHC_Prod_2025_avant_restauration_X"}
            return {}

        def stream_in(self, *a, source=None):
            calls.append(("stream", *a))

    class Staging:
        def __init__(self, *a):
            pass

        restore = start = stop = lambda self, *a: None
        recovery_point = lambda self: "ok"  # noqa: E731
        dump_cmd = lambda self, db: ["true"]  # noqa: E731
    monkeypatch.setattr(restore, "Agent", Agent)
    monkeypatch.setattr(restore, "StagingCluster", Staging)
    monkeypatch.setattr(restore, "check_free_space", lambda *a: None)
    monkeypatch.setattr(restore.Restorer, "_restore_filestore", lambda self, *a: {"files": 10})
    h = History(cfg.history_db)
    return restore.Restorer(cfg, Auditor(h, cfg.audit_log)), calls


def test_restore_promote_runs_beside_then_switches(cfg, monkeypatch):
    r, calls = _promote_restorer(cfg, monkeypatch, {"users": 12, "companies": 1, "attachments_missing": 0})
    rep = r.restore_db(db="LNHC_Prod_2025", as_name="LNHC_Prod_2025", when=None, target_name="odoo",
                       neutralize=None, with_filestore=True, force=True, confirm="LNHC_Prod_2025", promote=True)
    imp = next(c for c in calls if c[0] == "stream")
    assert imp[1] == "db-import" and imp[2].startswith("LNHC_Prod_2025_restauree_") and "--private" in imp
    assert not any(c[0] == "neutralize" for c in calls)  # elle devient la production
    promote = next(c for c in calls if c[0] == "db-promote")
    assert promote[1] == imp[2] and promote[2] == "LNHC_Prod_2025"
    assert rep["promoted"] == "LNHC_Prod_2025" and rep["previous"].endswith("avant_restauration_X")


def test_restore_promote_refused_when_checks_fail(cfg, monkeypatch):
    r, calls = _promote_restorer(cfg, monkeypatch, {"users": 0, "companies": 1, "attachments_missing": 3})
    with pytest.raises(OdooGuardError, match="production n'a pas été touchée"):
        r.restore_db(db="LNHC_Prod_2025", as_name="LNHC_Prod_2025", when=None, target_name="odoo",
                     neutralize=None, with_filestore=True, force=True, confirm="LNHC_Prod_2025", promote=True)
    assert not any(c[0] == "db-promote" for c in calls)


def test_restore_promote_only_production(cfg, monkeypatch):
    r, calls = _promote_restorer(cfg, monkeypatch, {})
    with pytest.raises(OdooGuardError, match="production"):
        r.restore_db(db="LNHC_Prod_2025", as_name="X", when=None, target_name="testvm", neutralize=None,
                     with_filestore=False, force=True, confirm="X", promote=True)


def test_validate_overwrite_and_promote_rules(cfg):
    v = jobs.validate_restore_params(cfg, "operateur", base(as_name="LNHC_TEST", overwrite=True))
    assert v["overwrite"] and not v["needs_confirm"] and v["confirm"] == "LNHC_TEST"
    with pytest.raises(OdooGuardError, match="admin"):
        jobs.validate_restore_params(cfg, "operateur", base(target="odoo", as_name="AUTRE", overwrite=True))
    with pytest.raises(OdooGuardError, match="admin"):
        jobs.validate_restore_params(cfg, "operateur", base(target="odoo", mode="promote"))
    with pytest.raises(OdooGuardError, match="retaper"):
        jobs.validate_restore_params(cfg, "admin", base(target="odoo", mode="promote", confirm="non"))
    v = jobs.validate_restore_params(cfg, "admin", base(target="odoo", mode="promote", confirm="LNHC_Prod_2025"))
    assert v["promote"] and v["as_name"] == "LNHC_Prod_2025" and v["neutralize"] is False and v["overwrite"]


def test_restore_progress_and_reference(cfg, monkeypatch):
    """Transfert compté en octets ; durées enregistrées ; la restauration suivante est estimée."""
    import json as _json
    import glob as _glob
    from odooguard import restore
    r, calls = _promote_restorer(cfg, monkeypatch, {"users": 3, "companies": 1})
    seen = []

    class Staging:
        def __init__(self, *a):
            pass
        restore = start = stop = lambda self, *a: None
        recovery_point = lambda self: "ok"  # noqa: E731
        dump_cmd = lambda self, db: ["head", "-c", "3000000", "/dev/zero"]  # noqa: E731
    monkeypatch.setattr(restore, "StagingCluster", Staging)
    orig_agent = restore.Agent

    class Agent(orig_agent):
        def stream_in(self, *a, source=None):
            n = len(source.read())
            cards = [_json.load(open(f)) for f in _glob.glob(f"{cfg.state_dir}/progress/restore*.json")]
            seen.append((n, cards))
    monkeypatch.setattr(restore, "Agent", Agent)
    kw = dict(db="LNHC_Prod_2025", as_name="COPIE", when=None, target_name="testvm", neutralize=True,
              with_filestore=True, force=False, confirm=None)
    rep = r.restore_db(**kw)
    assert seen[0][0] == 3000000 and rep["transfer_bytes"] == 3000000
    assert seen[0][1][0]["label"].startswith("Restauration de LNHC_Prod_2025") and "expected_s" not in seen[0][1][0]
    ref = History(cfg.history_db).kv_get("restore_timings:LNHC_Prod_2025")
    assert ref["transfer_bytes"] == 3000000 and {"instance_s", "transfer_s", "filestore_s", "finish_s"} <= set(ref)
    assert not _glob.glob(f"{cfg.state_dir}/progress/restore*.json")  # carte retirée à la fin
    rep2 = r.restore_db(**{**kw, "as_name": "COPIE2"})
    card = seen[1][1][0]
    assert "expected_s" in card and card["phase"].startswith("2/4 transfert")
    assert rep2["timings"]["transfer_bytes"] == 3000000


def test_restore_test_on_chosen_vm(cfg, monkeypatch):
    from odooguard import settings, testvm
    settings.write_section(cfg.path, "target:vm2", {"label": "VM 2", "host": "192.168.8.91", "is_production": "no",
                                                    "odoo_url": "http://192.168.8.91:8069"})
    from odooguard import config as config_mod
    c = config_mod.load(cfg.path)
    t = _tester(c, monkeypatch, GOOD)
    seen = {}
    monkeypatch.setattr(testvm, "prepare", lambda cc, a, **k: seen.update(prep=k.get("target_name")) or
                        {"message": "ok", "warnings": 0})
    orig = restoretest.Restorer.restore_db

    def spy(self, **kw):
        seen["restore"] = kw["target_name"]
        return orig(self, **{**kw, "target_name": "testvm"})  # le faux restaurateur attend testvm
    monkeypatch.setattr(restoretest.Restorer, "restore_db", spy)
    monkeypatch.setattr(restoretest.notify, "dispatch", lambda *a, **k: None)
    rep = t.run(databases=["A"], point="2026-11-22 16:00", target="vm2")
    assert seen == {"prep": "vm2", "restore": "vm2"} and "192.168.8.91" in rep["target"]
    with pytest.raises(OdooGuardError, match="inconnue"):
        t.run(target="fantome")


def test_apply_ignored_warnings_never_critical():
    res = [{"level": "warning", "checks": [
        {"name": "Arrêt au bon instant", "level": "warning", "detail": "non trouvé"},
        {"name": "Règles d'interface orphelines", "level": "warning", "detail": "2 règles"},
        {"name": "Restauration", "level": "ok", "detail": "ok"}]},
        {"level": "critical", "checks": [{"name": "Arrêt au bon instant", "level": "critical", "detail": "trop tôt"}]}]
    restoretest.apply_ignored(res, ["Arrêt au bon instant", "Règles d'interface orphelines"])
    assert res[0]["level"] == "ok" and res[0]["checks"][0]["ignored"] and "ignoré" in res[0]["checks"][0]["detail"]
    assert res[1]["level"] == "critical" and not res[1]["checks"][0].get("ignored")  # un échec n'est jamais ignoré


def test_reapply_ignored_on_saved_reports():
    """« Ignorer à l'avenir » vaut aussi pour les rapports déjà enregistrés (et inversement)."""
    rep = {"level": "warning", "databases": [{"level": "warning", "checks": [
        {"name": "Règles d'interface orphelines", "level": "warning", "detail": "2 règles"},
        {"name": "Restauration", "level": "ok", "detail": "ok"}]}]}
    restoretest.reapply_ignored(rep, ["Règles d'interface orphelines"])
    c = rep["databases"][0]["checks"][0]
    assert c["ignored"] and c["level"] == "ok" and rep["level"] == "ok" and rep["databases"][0]["level"] == "ok"
    restoretest.reapply_ignored(rep, ["Règles d'interface orphelines"])  # idempotent
    assert c["detail"] == "(avertissement ignoré) 2 règles"
    restoretest.reapply_ignored(rep, [])  # « Ne plus ignorer »
    assert not c["ignored"] and c["level"] == "warning" and c["detail"] == "2 règles" and rep["level"] == "warning"


def test_restoretest_ignore_setting(cfg):
    from odooguard import settings
    from odooguard import config as config_mod
    settings.job_restoretest_ignore(cfg, {"check": "Odoo démarre, /web/login répond"})
    settings.job_restoretest_ignore(config_mod.load(cfg.path), {"check": "Arrêt au bon instant"})
    c = config_mod.load(cfg.path)
    assert c.restore_test.ignore_warnings == ["Odoo démarre, /web/login répond", "Arrêt au bon instant"]
    settings.job_restoretest_ignore(c, {"check": "Odoo démarre, /web/login répond", "action": "restore"})
    assert config_mod.load(cfg.path).restore_test.ignore_warnings == ["Arrêt au bon instant"]
    with pytest.raises(OdooGuardError, match="inconnu"):
        settings.job_restoretest_ignore(c, {"check": "Restauration"})


def test_staging_logs_in_english(cfg, monkeypatch, tmp_path):
    """Instance temporaire : journal en anglais (fin de rejeu cherchée en anglais)."""
    from odooguard import restore
    monkeypatch.setattr(restore.PgBackRest, "exec", lambda self, *a, **k: None)
    st = restore.StagingCluster(cfg, str(tmp_path / "st"))
    st.restore("LNHC_Prod_2025", None)
    assert "lc_messages = 'C'" in open(os.path.join(st.pgdata, "postgresql.conf")).read()


def test_stop_point_diagnostic_when_not_found():
    import datetime as dt
    when = dt.datetime(2026, 12, 4, 16, 0, tzinfo=dt.timezone.utc)
    c = restoretest.check_stop_point("? LOG:  redo done at 0/5000060 | LOG:  selected new timeline ID: 2", when)
    assert c.level == "warning" and "redo done" in c.detail
    assert "vide" in restoretest.check_stop_point("", when).detail
