import json
import os
import re
import time

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from odooguard.history import History  # noqa: E402
from odooguard.web import app as app_mod  # noqa: E402
from odooguard.web import auth  # noqa: E402

PW = "motdepasse-solide"


@pytest.fixture
def mk(cfg, tmp_path, monkeypatch):
    cfg.web.users_file = str(tmp_path / "users")
    cfg.web.secret_file = str(tmp_path / "secret")
    h = auth.hash_password(PW, 1000)
    auth.write_accounts(cfg.web.users_file, {"lea": {"role": "lecteur", "hash": h},
                                             "oscar": {"role": "operateur", "hash": h},
                                             "ada": {"role": "admin", "hash": h}})
    existing = {"testvm": set(), "odoo": {"LNHC_Prod_2025"}}

    class FakeAgent:
        def __init__(self, target):
            self.t = target

        def call_json(self, verb, name):
            assert verb == "db-exists"
            return {"exists": name in existing[self.t.name]}
    import odooguard.pg
    import odooguard.remote
    from odooguard.pg import BackupInfo, StanzaInfo
    monkeypatch.setattr(odooguard.remote, "Agent", FakeAgent)
    old = BackupInfo("L", "full", 1_700_000_000, 1_700_000_100, 1, 1, 1, "", "", False)
    monkeypatch.setattr(odooguard.pg.PgBackRest, "info",
                        lambda self, repo_path=None: StanzaInfo(0, "ok", [old], "1", "2", "15", 1))
    monkeypatch.setattr(app_mod, "_noop", None, raising=False)
    hist = History(cfg.history_db)

    def client(user):
        c = TestClient(app_mod.create_app(cfg, hist), base_url="https://testserver")
        r = c.post("/login", data={"username": user, "password": PW}, follow_redirects=False)
        assert r.status_code == 303
        return c
    return client, hist, existing


def csrf_of(html):
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def form(**kw):
    f = {"db": "LNHC_Prod_2025", "moment": "instant", "when": "2026-11-22T16:00:00",
         "target": "testvm", "mode": "copy", "as_name": "", "with_filestore": "on"}
    f.update(kw)
    return f


def test_reader_cannot_restore(mk):
    client, hist, _ = mk
    c = client("lea")
    assert c.get("/restore").status_code == 403
    assert "Restaurer" not in c.get("/").text
    assert c.get("/restore-tests").status_code == 200


def test_csrf_required(mk):
    client, hist, _ = mk
    c = client("oscar")
    r = c.post("/restore/preview", data=form(csrf="faux"))
    assert "Jeton de formulaire invalide" in r.text


def test_copy_flow_creates_job(mk):
    client, hist, _ = mk
    c = client("oscar")
    tok = csrf_of(c.get("/restore").text)
    r = c.post("/restore/preview", data=form(csrf=tok))
    assert r.status_code == 200 and "LNHC_Prod_2025_copie_20261122_1600" in r.text
    assert "neutralisés" in r.text or "oui : courriels" in r.text
    params = re.search(r'name="params" value="([^"]+)"', r.text).group(1).replace("&#34;", '"')
    r = c.post("/restore/submit", data={"csrf": tok, "params": params}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/jobs/")
    job = hist.jobs_recent(1)[0]
    p = json.loads(job["params"])
    assert job["user"] == "oscar" and job["status"] == "queued"
    assert p["as_name"] == "LNHC_Prod_2025_copie_20261122_1600" and p["replace"] is False
    page = c.get(r.headers["location"]).text
    assert "en attente" in page
    assert any(a["action"] == "web-restore-request" for a in hist.audit_recent(10))


def test_existing_name_refused_without_replace(mk):
    client, hist, existing = mk
    existing["testvm"].add("DEJA")
    c = client("oscar")
    tok = csrf_of(c.get("/restore").text)
    r = c.post("/restore/preview", data=form(csrf=tok, as_name="DEJA"))
    assert "existe déjà" in r.text


def test_operator_cannot_replace_production(mk):
    client, hist, _ = mk
    c = client("oscar")
    tok = csrf_of(c.get("/restore").text)
    r = c.post("/restore/preview", data=form(csrf=tok, target="odoo", mode="replace"))
    assert "admin" in r.text and not hist.jobs_recent(1)


def test_admin_replace_requires_typed_name(mk):
    client, hist, _ = mk
    c = client("ada")
    tok = csrf_of(c.get("/restore").text)
    r = c.post("/restore/preview", data=form(csrf=tok, target="odoo", mode="replace"))
    assert "PRODUCTION" in r.text and "arrêter Odoo" in r.text and "existe déjà" in r.text
    params = re.search(r'name="params" value="([^"]+)"', r.text).group(1).replace("&#34;", '"')
    bad = c.post("/restore/submit", data={"csrf": tok, "params": params, "confirm": "LNHC"})
    assert "retaper" in bad.text and not hist.jobs_recent(1)
    ok = c.post("/restore/submit", data={"csrf": tok, "params": params, "confirm": "LNHC_Prod_2025"},
                follow_redirects=False)
    assert ok.status_code == 303 and json.loads(hist.jobs_recent(1)[0]["params"])["replace"] is True


def test_tampered_params_revalidated(mk):
    client, hist, _ = mk
    c = client("oscar")
    tok = csrf_of(c.get("/restore").text)
    forged = json.dumps({"db": "LNHC_Prod_2025", "as_name": "LNHC_Prod_2025", "target": "odoo",
                         "when": None, "replace": True, "neutralize": "auto", "with_filestore": True})
    r = c.post("/restore/submit", data={"csrf": tok, "params": forged, "confirm": "LNHC_Prod_2025"})
    assert "admin" in r.text and not hist.jobs_recent(1)


def test_restore_test_button_and_reports(mk, cfg):
    client, hist, _ = mk
    c = client("oscar")
    tok = csrf_of(c.get("/restore-tests").text)
    r = c.post("/restore-tests/run", data={"csrf": tok}, follow_redirects=False)
    assert r.status_code == 303 and hist.jobs_recent(1)[0]["kind"] == "restore-test"
    os.makedirs(os.path.join(cfg.state_dir, "reports"), exist_ok=True)
    rep = {"started_at": time.time() - 600, "ended_at": time.time(), "point": "2026-11-22T16:00:00+01:00",
           "target": "testvm", "level": "warning",
           "databases": [{"db": "LNHC_Prod_2025", "test_db": "ogtest_X", "level": "warning",
                          "checks": [{"name": "Comptages de contrôle", "level": "warning", "detail": "écart"}],
                          "control": {"partners": 10}, "control_production": {"partners": 12},
                          "durations": {"total_s": 500}}]}
    with open(os.path.join(cfg.state_dir, "reports", "restore-test-20261123-063000.json"), "w") as fh:
        json.dump(rep, fh)
    lst = c.get("/restore-tests").text
    assert "/restore-tests/20261123-063000" in lst
    det = c.get("/restore-tests/20261123-063000").text
    assert "ogtest_X" in det and "Comptages de contrôle" in det and ">12<" in det


def test_overwrite_copy_on_testvm_by_operator(mk):
    client, hist, existing = mk
    existing["testvm"].add("LNHC_TEST")
    c = client("oscar")
    tok = csrf_of(c.get("/restore").text)
    assert "Écraser la base de destination" in c.get("/restore").text
    r = c.post("/restore/preview", data=form(csrf=tok, as_name="LNHC_TEST"))
    assert "cocher « Écraser" in r.text
    r = c.post("/restore/preview", data=form(csrf=tok, as_name="LNHC_TEST", overwrite="on"))
    assert "existe déjà : elle sera renommée" in r.text and 'name="confirm"' not in r.text
    params = re.search(r'name="params" value="([^"]+)"', r.text).group(1).replace("&#34;", '"')
    ok = c.post("/restore/submit", data={"csrf": tok, "params": params}, follow_redirects=False)
    p = json.loads(hist.jobs_recent(1)[0]["params"])
    assert ok.status_code == 303 and p["overwrite"] is True and p["mode"] == "copy"


def test_overwrite_on_production_needs_admin(mk):
    client, hist, existing = mk
    existing["odoo"].add("COPIE_PROD")
    c = client("oscar")
    tok = csrf_of(c.get("/restore").text)
    r = c.post("/restore/preview", data=form(csrf=tok, target="odoo", as_name="COPIE_PROD", overwrite="on"))
    assert "rôle admin" in r.text


def test_promote_flow(mk):
    client, hist, _ = mk
    c = client("ada")
    tok = csrf_of(c.get("/restore").text)
    assert "Restaurer puis mettre en production" in c.get("/restore").text
    bad = c.post("/restore/preview", data=form(csrf=tok, mode="promote"))  # cible : VM de test
    assert "ne vise que le serveur de production" in bad.text
    r = c.post("/restore/preview", data=form(csrf=tok, target="odoo", mode="promote"))
    assert "MISE EN PRODUCTION" in r.text and "la production n'est pas touchée" in r.text
    assert "Restaurer et mettre en production" in r.text and "Neutralisation" in r.text
    params = re.search(r'name="params" value="([^"]+)"', r.text).group(1).replace("&#34;", '"')
    assert "retaper" in c.post("/restore/submit", data={"csrf": tok, "params": params, "confirm": "x"}).text
    ok = c.post("/restore/submit", data={"csrf": tok, "params": params, "confirm": "LNHC_Prod_2025"},
                follow_redirects=False)
    p = json.loads(hist.jobs_recent(1)[0]["params"])
    assert ok.status_code == 303 and p["mode"] == "promote"
    oscar = client("oscar")
    t2 = csrf_of(oscar.get("/restore").text)
    assert "admin" in oscar.post("/restore/preview", data=form(csrf=t2, target="odoo", mode="promote")).text


def test_restore_tests_page_pagination(mk, cfg):
    client, hist, _ = mk
    d = os.path.join(cfg.state_dir, "reports")
    os.makedirs(d, exist_ok=True)
    t0 = time.time() - 60 * 86400
    for i in range(40):
        ts = t0 + i * 86400
        level = "critical" if i % 10 == 0 else ("warning" if i % 4 == 0 else "ok")
        rep = {"started_at": ts, "ended_at": ts + 1800, "point": "2026-11-22T16:00:00", "level": level,
               "databases": [{"db": "LNHC_Prod_2025" if i % 2 else "LNHC_08_07_26", "level": level}]}
        name = time.strftime("restore-test-%Y%m%d-%H%M%S.json", time.localtime(ts))
        with open(os.path.join(d, name), "w") as fh:
            json.dump(rep, fh)
    c = client("lea")
    html = c.get("/restore-tests?size=25").text
    assert "1–25 sur 40 tests" in html and 'aria-current="page">1<' in html and "Tous (40)" in html
    assert "En échec (4)" in html and '<option value="LNHC_08_07_26"' in html
    assert "26–40 sur 40" in c.get("/restore-tests?size=25&page_no=2").text
    assert "1–4 sur 4" in c.get("/restore-tests?level=critical").text
    assert "1–20 sur 20" in c.get("/restore-tests?db=LNHC_08_07_26").text
    recent = c.get("/restore-tests?period=30j").text  # rapports simulés : de -60 j à -21 j
    assert "sur 9 tests" in recent or "sur 10 tests" in recent
    assert "Aucun test ne correspond" in c.get("/restore-tests?period=7j").text
    assert "date invalide" in c.get("/restore-tests?date_from=x").text


def test_restore_test_choose_vm_and_wizard_default(mk, cfg):
    from odooguard import settings
    settings.write_section(cfg.path, "target:vm2", {"label": "VM 2", "host": "192.168.8.91", "is_production": "no"})
    client, hist, _ = mk
    c = client("oscar")
    html = c.get("/restore-tests").text
    assert '<option value="testvm" selected>' in html and '<option value="vm2"' in html
    tok = csrf_of(html)
    r = c.post("/restore-tests/run", data={"csrf": tok, "target": "vm2"}, follow_redirects=False)
    assert r.status_code == 303 and json.loads(hist.jobs_recent(1)[0]["params"])["target"] == "vm2"
    assert "inconnue" in c.post("/restore-tests/run", data={"csrf": tok, "target": "odoo"}).text
    wiz = c.get("/restore").text
    first = re.search(r'<select name="target" required>\s*<option value="([^"]+)" selected', wiz)
    assert first and first.group(1) == "testvm" and "VM de test par défaut" in wiz


def test_restore_test_detail_navigation_and_ignore(mk, cfg):
    client, hist, _ = mk
    d = os.path.join(cfg.state_dir, "reports")
    os.makedirs(d, exist_ok=True)
    for i, day in enumerate((2, 3, 4)):
        rep = {"started_at": time.time() - (5 - day) * 86400, "ended_at": time.time(), "point": "2026-12-0%dT16:00:00" % day,
               "level": "warning", "target": "testvm (192.168.8.82)",
               "databases": [{"db": "LNHC_Prod_2025", "test_db": f"ogtest_{day}", "level": "warning", "checks": [
                   {"name": "Arrêt au bon instant", "level": "warning", "detail": "instant de fin de rejeu non trouvé"},
                   {"name": "Restauration", "level": "ok", "detail": "ok"}]}]}
        with open(os.path.join(d, f"restore-test-2026120{day}-170000.json"), "w") as fh:
            json.dump(rep, fh)
    ada = client("ada")
    html = ada.get("/restore-tests/20261203-170000").text
    assert "2 / 3" in html and 'href="/restore-tests/20261202-170000"' in html and 'href="/restore-tests/20261204-170000"' in html
    assert "Ignorer à l'avenir" in html
    tok = csrf_of(html)
    r = ada.post("/restore-tests/ignore", data={"csrf": tok, "check": "Arrêt au bon instant"}, follow_redirects=False)
    job = hist.jobs_recent(1)[0]
    assert r.status_code == 303 and job["kind"] == "restoretest-ignore"
    assert "inconnu" in ada.post("/restore-tests/ignore", data={"csrf": tok, "check": "Restauration"}).text
    lst = ada.get("/restore-tests").text
    assert 'href="/restore-tests/20261204-170000" title="Voir le détail"' in lst and 'aria-label="Détail du test' in lst
    oscar = client("oscar")
    assert "Ignorer à l'avenir" not in oscar.get("/restore-tests/20261203-170000").text  # admin seulement
