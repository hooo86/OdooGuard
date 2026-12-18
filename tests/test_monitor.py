"""Surveillance : stockage, services, sécurité Odoo, fuseau horaire, test par canal."""
import json
import os
import re
import subprocess
import sys
import time

import pytest

from odooguard import monitor, schedule, settings
from odooguard.history import History
from odooguard.util import OdooGuardError

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AGENT = os.path.join(ROOT, "server", "odooguard-agent")


def extract_agent_python():
    """Script Python embarqué dans le verbe « monitor » de l'agent."""
    text = open(AGENT, encoding="utf-8").read()
    start = text.index("<<'PY'\n", text.index("monitor)")) + len("<<'PY'\n")
    return text[start:text.index("\nPY\n", start)]


# ------------------------------------------------------------------ agent
def test_agent_monitor_reads_odoo_log_and_rotation(tmp_path):
    script = tmp_path / "m.py"
    script.write_text(extract_agent_python())
    log = tmp_path / "odoo.log"
    log.write_text(
        "2026-11-25 07:00:01,123 42 INFO P odoo.addons.base.models.res_users: Login successful for db:P login:admin from 192.168.8.10\n"
        "2026-11-25 07:01:02,123 42 INFO P odoo.addons.base.models.res_users: Login failed for db:P login:root from 10.0.0.5\n"
        "2026-11-25 07:01:03,123 42 INFO ? werkzeug: 10.0.0.5 - - \"POST /web/login HTTP/1.1\" 200 -\n")

    def run(cursor):
        r = subprocess.run([sys.executable, "-I", str(script), cursor, str(log), "odoo-inexistant",
                            str(tmp_path), str(tmp_path), "", json.dumps({"P": []})],
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout)

    out = run("-")
    ev = out["auth"]["events"]
    assert [(e["ok"], e["login"], e["ip"]) for e in ev] == [(True, "admin", "192.168.8.10"), (False, "root", "10.0.0.5")]
    assert ev[1]["ts"] == 1795590062.0  # heure du journal d'Odoo lue en UTC
    assert out["disks"] and out["users"] == {"P": []}
    cur = out["auth"]["cursor"]
    assert run(cur)["auth"]["events"] == []          # rien de nouveau
    # rotation : la fin de l'ancien fichier puis le nouveau
    with open(log, "a") as fh:
        fh.write("2026-11-25 07:05:00,1 1 INFO P x: Login failed for db:P login:bob from 1.2.3.4\n")
    os.rename(log, str(log) + ".1")
    log.write_text("2026-11-25 07:06:00,1 1 INFO P x: Login failed for db:P login:eve from 1.2.3.4\n")
    assert [e["login"] for e in run(cur)["auth"]["events"]] == ["bob", "eve"]
    # Comptes passés par fichier (des milliers de comptes dépassent la limite d'un argument)
    big = {"P": [{"id": i, "login": f"user{i}@exemple.dz", "name": "x" * 40} for i in range(5000)]}
    f = tmp_path / "users.json"
    f.write_text(json.dumps(big))
    r = subprocess.run([sys.executable, "-I", str(script), "-", str(log), "odoo-inexistant", str(tmp_path),
                        str(tmp_path), "", str(f)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert len(json.loads(r.stdout)["users"]["P"]) == 5000
    # Utilisateurs connectés : relus du fichier préparé par la requête de l'agent
    pres = tmp_path / "presence.json"
    pres.write_text(json.dumps({"P": {"online": 2, "away": 1, "users": [], "logins_24h": 4}}))
    r = subprocess.run([sys.executable, "-I", str(script), "-", str(log), "odoo-inexistant", str(tmp_path),
                        str(tmp_path), "", str(f), str(pres)], capture_output=True, text=True, timeout=60)
    assert json.loads(r.stdout)["presence"]["P"]["online"] == 2
    assert run("-")["presence"] == {}                # ancien appel sans fichier : pas d'erreur


def test_agent_monitor_verb_validates_cursor():
    text = open(AGENT, encoding="utf-8").read()
    assert 'monitor)' in text and "curseur invalide" in text
    rx = re.search(r'\[\[ "\$cursor" =~ (\S+) \]\]', text).group(1)
    ok = re.compile(rx.replace("{1,20}", "{1,20}"))
    for c in ("-", "f:123:456", "j:1795590062"):
        assert ok.match(c), c
    for c in ("f:1:2;rm", "j:abc", "x"):
        assert not ok.match(c), c


# ------------------------------------------------------------------ comptes Odoo
def test_diff_users():
    before = {"1": {"login": "admin", "active": True, "name": "Admin"},
              "5": {"login": "ali", "active": True, "name": "Ali"},
              "7": {"login": "old", "active": True, "name": "Ancien"}}
    users = [{"id": 1, "login": "admin", "active": True},
             {"id": 5, "login": "ali", "active": False, "written": 100, "written_by": "admin", "name": "Ali"},
             {"id": 9, "login": "new", "active": True, "created": 50, "created_by": "admin", "name": "Nouveau"}]
    ev = monitor.diff_users("P", before, users, now=1000)
    kinds = {(e["kind"], e["login"]) for e in ev}
    assert kinds == {("user_archived", "ali"), ("user_created", "new"), ("user_deleted", "old")}
    assert monitor.diff_users("P", None, users, now=1000) == []   # premier relevé : aucune alerte


def test_collect_with_agent(cfg, monkeypatch):
    hist = History(cfg.history_db)
    calls = []

    class FakeAgent:
        def __init__(self, target):
            pass

        def call_json(self, verb, *args, timeout=None):
            if verb == "odoo-events":
                return {}
            calls.append((verb, args))
            users = [{"id": 2, "login": "admin", "active": True}]
            if len(calls) > 1:
                users.append({"id": 3, "login": "compta", "active": True, "created": time.time(),
                              "created_by": "admin", "name": "Compta"})
            return {"version": 1,
                    "disks": [{"label": "système", "mount": "/", "total": 100, "free": 5, "used": 95}],
                    "services": [{"unit": "odoo.service", "active": "failed", "sub": "failed", "load": "loaded"},
                                 {"unit": "postgresql@15-main.service", "active": "active", "sub": "running"}],
                    "failed_units": ["odoo.service"],
                    "auth": {"cursor": f"f:1:{len(calls)}", "source": "fichier",
                             "events": [{"ts": time.time(), "ok": False, "db": "P", "login": f"x{i}", "ip": "6.6.6.6"}
                                        for i in range(cfg.monitoring.failed_logins_warn)]},
                    "users": {db: users for db in cfg.databases}}
    monkeypatch.setattr("odooguard.remote.Agent", FakeAgent)
    sent = []
    monkeypatch.setattr("odooguard.notify.dispatch", lambda *a, **k: sent.append((a, k)) or {})
    comps, data = monitor.collect(cfg, hist)
    by = {c["name"]: c for c in comps}
    assert calls[0][0] == "monitor" and calls[0][1][0] == "-"
    assert by["stockage:odoo:/"]["level"] == "critical"
    assert by["service:odoo:odoo.service"]["level"] == "critical"
    assert by["service:odoo:postgresql@15-main.service"]["level"] == "ok"
    assert by["securite:odoo"]["level"] == "warning" and "6.6.6.6" in by["securite:odoo"]["message"]
    assert all(c["group"] == "monitor" for c in comps)
    assert hist.kv_get("odoo_auth_cursor") == "f:1:1"
    assert not sent                                   # premier relevé des comptes : pas d'alerte
    comps, data = monitor.collect(cfg, hist)
    assert calls[1][1][0] == "f:1:1"                  # curseur repris
    assert sent and "compta" in sent[0][0][3]         # compte créé => notification
    assert hist.security_events(0, ("user_created",))[0]["login"] == "compta"
    assert data["security"]["failed_24h"] == 2 * cfg.monitoring.failed_logins_warn


def test_collect_agent_too_old(cfg, monkeypatch):
    from odooguard.util import CommandError

    class OldAgent:
        def __init__(self, target):
            pass

        def call_json(self, *a, **k):
            raise CommandError(["ssh"], 1, "odooguard-agent: verbe inconnu : monitor")
    monkeypatch.setattr("odooguard.remote.Agent", OldAgent)
    comps, data = monitor.collect(cfg, History(cfg.history_db))
    c = next(c for c in comps if c["name"] == "surveillance:odoo")
    assert c["level"] == "warning" and "mettre à jour" in c["message"]
    assert any(d["host"] == "odooguard" for d in data["storage"])


def test_disk_levels(cfg):
    assert monitor.disk_level(cfg, 50) == "ok"
    assert monitor.disk_level(cfg, cfg.monitoring.disk_warn_pct) == "warning"
    assert monitor.disk_level(cfg, 99) == "critical"


def test_validate_monitoring():
    base = {"disk_warn_pct": "80", "disk_crit_pct": "90", "services_local": "odooguard-web, odooguard-jobs.service",
            "failed_logins_warn": "10", "failed_logins_window": "15", "keep_days": "180", "security": True}
    v = settings.validate_monitoring(base)
    assert v["services_local"] == ["odooguard-web.service", "odooguard-jobs.service"]
    for bad in ({"disk_warn_pct": "95"}, {"services_local": "a;rm -rf /"}, {"failed_logins_warn": "0"}):
        with pytest.raises(OdooGuardError):
            settings.validate_monitoring({**base, **bad})


def test_monitoring_save_roundtrip(cfg):
    from odooguard import config as config_mod
    settings.job_monitoring_save(cfg, {"disk_warn_pct": "70", "disk_crit_pct": "85",
                                       "services_local": "odooguard-web", "failed_logins_warn": "5",
                                       "failed_logins_window": "10", "keep_days": "30",
                                       "security": True, "notify_accounts": False})
    m = config_mod.load(cfg.path).monitoring
    assert (m.disk_warn_pct, m.disk_crit_pct, m.failed_logins_warn, m.notify_accounts) == (70, 85, 5, False)


# ------------------------------------------------------------------ planification, fuseau
def test_interval_minute_field():
    assert schedule.build_specs({"mode": "interval", "interval": "2h", "interval_minute": "10"}) == ["*-*-* 0/2:10:00"]


def test_validate_timezone():
    assert schedule.validate_timezone("Africa/Algiers") == "Africa/Algiers"
    for bad in ("../etc/passwd", "Africa/Nulle_Part", "", "UTC; rm"):
        with pytest.raises(OdooGuardError):
            schedule.validate_timezone(bad)


# ------------------------------------------------------------------ test d'un seul canal
def test_dispatch_only_one_channel(cfg, monkeypatch):
    from odooguard import notify
    sent = []
    for name, cls in notify.CHANNELS.items():
        monkeypatch.setattr(cls, "send", lambda self, *a, n=name: sent.append(n))
    cfg.alerts.channels = ["journal", "email", "telegram"]
    assert notify.dispatch(cfg, "warning", "t", "b", only="telegram") == {"telegram": "ok"}
    assert sent == ["telegram"]


def test_notify_test_telegram_requires_config(cfg):
    cfg.alerts.telegram_token_file, cfg.alerts.telegram_chat_ids = "", []
    with pytest.raises(OdooGuardError, match="Telegram non configuré"):
        settings.job_notify_test(cfg, None, "telegram")


# ------------------------------------------------------------------ pages web
@pytest.fixture
def web(cfg, tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from odooguard.web import app as app_mod
    from odooguard.web import auth
    cfg.web.secret_file = str(tmp_path / "secret")
    h = auth.hash_password("motdepasse-solide", 1000)
    auth.write_accounts(cfg.web.users_file, {"lea": {"role": "lecteur", "hash": h},
                                             "ada": {"role": "admin", "hash": h}})
    hist = History(cfg.history_db)

    def client(user):
        c = TestClient(app_mod.create_app(cfg, hist), base_url="https://testserver")
        c.post("/login", data={"username": user, "password": "motdepasse-solide"})
        return c
    return client, hist


def test_security_page(web):
    client, hist = web
    now = time.time()
    hist.security_add([{"ts": now - 60, "kind": "login_failed", "db": "P", "login": "root<script>", "ip": "6.6.6.6"},
                       {"ts": now - 30, "kind": "user_deleted", "db": "P", "login": "parti", "detail": "Parti"}])
    hist.kv_put("odoo_users:" + "LNHC_Prod_2025", {"2": {"login": "admin", "active": True, "share": False,
                                                       "created": now, "name": "Admin"}})
    html = client("lea").get("/securite").text
    assert "6.6.6.6" in html and "Compte supprimé" in html and "parti" in html
    assert "root&lt;script&gt;" in html and "<script>" not in html.split("</head>")[1]
    assert 'href="/securite" aria-current="page"' in html


def test_dashboard_widgets(web, cfg):
    client, hist = web
    st = {"generated_at": time.time(), "overall": "ok", "rpo": {}, "components": [
        {"name": "db", "level": "ok", "message": "ok"},
        {"name": "stockage:odoo:/", "level": "warning", "group": "monitor", "message": "x"}],
        "monitor": {"collected_at": time.time(), "thresholds": {"warn": "80", "crit": "90"},
                    "storage": [{"host": "nas", "label": "nas1", "mount": "//192.168.8.30/odoo", "total": 100,
                                 "used": 85, "free": 15, "pct": 85.0, "level": "warning", "odooguard_bytes": 40}],
                    "services": [{"host": "odoo", "unit": "odoo.service", "active": "failed", "level": "critical"}],
                    "failed_units": {}, "security": {"failed_24h": 3, "ok_24h": 9}}}
    with open(cfg.status_file, "w") as fh:
        json.dump(st, fh)
    html = client("lea").get("/").text
    assert "Stockage" in html and "//192.168.8.30/odoo" in html and 'value="85.0"' in html
    assert "disk-warning" in html and '<span class="mono svc-name">odoo</span>' in html
    assert "stockage:odoo:/" not in html                  # pas dans le tableau des sauvegardes
    assert "3</strong> connexion(s) échouée(s)" in html


def test_surveillance_and_timezone_forms(web):
    client, hist = web
    assert client("lea").post("/surveillance/save", data={}).status_code in (400, 403)
    ada = client("ada")
    page = ada.get("/surveillance").text
    tok = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = ada.post("/surveillance/save", data={"csrf": tok, "disk_warn_pct": "75", "disk_crit_pct": "88",
                                              "services_local": "odooguard-web", "failed_logins_warn": "8",
                                              "failed_logins_window": "15", "keep_days": "90",
                                              "security": "on"}, follow_redirects=False)
    assert r.status_code == 303
    job = hist.jobs_recent(1)[0]
    assert job["kind"] == "monitoring-save" and json.loads(job["params"])["disk_warn_pct"] == 75
    plan = ada.get("/planification").text
    assert "Fuseau horaire" in plan and 'value="Africa/Algiers"' in plan
    r = ada.post("/planification/timezone", data={"csrf": tok, "timezone": "Africa/Algiers"}, follow_redirects=False)
    assert r.status_code == 303 and json.loads(hist.jobs_recent(1)[0]["params"]) == {
        "action": "timezone", "timezone": "Africa/Algiers"}
    form = ada.get("/planification/odooguard-copy.timer").text
    assert 'data-schedule-form' in form and "/static/schedule.js" in form and 'name="interval_minute"' in form
    notif = ada.get("/notifications").text
    assert 'name="channel" value="telegram"' in notif


def test_apache2_not_watched():
    svcs = [{"unit": "nginx.service", "active": "active"}, {"unit": "apache2.service", "active": "inactive"},
            {"unit": "odoo.service", "active": "inactive"}]
    assert [s["unit"] for s in monitor.drop_unwatched(svcs)] == ["nginx.service", "odoo.service"]


def test_set_option_keeps_section(cfg):
    from odooguard import config as config_mod
    before = config_mod.load(cfg.path)
    settings.job_databases_save(cfg, {"databases": ["LNHC_Prod_2025"]})
    after = config_mod.load(cfg.path)
    assert after.databases == ["LNHC_Prod_2025"]
    assert after.file_sources == before.file_sources and after.source.host == before.source.host
    with pytest.raises(OdooGuardError):
        settings.validate_databases(["postgres"])
    with pytest.raises(OdooGuardError):
        settings.validate_databases(["x; drop"])


def test_database_list_parses_info(cfg, monkeypatch):
    from odooguard import pg
    from odooguard.util import Result
    data = [{"name": cfg.stanza, "backup": [{"label": "L", "database-ref": [
        {"name": "postgres", "oid": 5}, {"name": "LNHC_Prod_2025", "oid": 16384},
        {"name": "LNHC_08_07_26", "oid": 16385}, {"name": "template1", "oid": 1}]}]}]
    monkeypatch.setattr(pg.PgBackRest, "exec", lambda self, *a, **k: Result(0, json.dumps(data), "", 0))
    assert pg.PgBackRest(cfg).database_list("L") == ["LNHC_08_07_26", "LNHC_Prod_2025"]


def test_bases_page(web, monkeypatch):
    client, hist = web
    from odooguard import pg
    monkeypatch.setattr(pg.PgBackRest, "database_list", lambda self, label=None: ["LNHC_Prod_2025", "Autre"])
    ada = client("ada")
    html = ada.get("/bases").text
    assert 'value="Autre"' in html and "toute l'instance PostgreSQL" in html
    tok = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    r = ada.post("/bases/save", data={"csrf": tok, "db": ["LNHC_Prod_2025", "Autre"], "other": ""},
                 follow_redirects=False)
    assert r.status_code == 303
    job = hist.jobs_recent(1)[0]
    assert job["kind"] == "databases-save" and json.loads(job["params"])["databases"] == ["LNHC_Prod_2025", "Autre"]


def test_bases_page_sizes(web, monkeypatch):
    client, _ = web
    from odooguard import pg
    monkeypatch.setattr(pg.PgBackRest, "database_list", lambda self, label=None: ["LNHC_Prod_2025", "Copie"])
    gib = 1024 ** 3
    monkeypatch.setattr("odooguard.remote.Agent.call_json", lambda self, verb, *a, **k: {
        "total": 85 * gib, "databases": [{"name": "LNHC_Prod_2025", "bytes": 60 * gib},
                                         {"name": "Copie", "bytes": 20 * gib},
                                         {"name": "postgres", "bytes": 8 * 1024 ** 2}]} if verb == "db-sizes" else {})
    html = client("ada").get("/bases").text
    assert '60.0 Gio' in html and '20.0 Gio' in html and '85.0 Gio' in html
    # bases réelles du serveur cochables ; bases système (postgres...) jamais proposées
    assert 'value="Copie"' in html and 'value="postgres"' not in html and "Bases du serveur Odoo" in html


def test_bases_page_sizes_unavailable(web, monkeypatch):
    client, _ = web
    from odooguard import pg
    from odooguard.util import OdooGuardError
    monkeypatch.setattr(pg.PgBackRest, "database_list", lambda self, label=None: ["LNHC_Prod_2025"])
    def boom(self, verb, *a, **k):
        raise OdooGuardError("verbe refusé")
    monkeypatch.setattr("odooguard.remote.Agent.call_json", boom)
    html = client("ada").get("/bases").text
    assert "Tailles des bases indisponibles" in html and 'value="LNHC_Prod_2025"' in html


# ------------------------------------------------------------------ envoi par type de notification
def test_routes_per_category(cfg, monkeypatch):
    from odooguard import notify
    sent = []
    for name, cls in notify.CHANNELS.items():
        monkeypatch.setattr(cls, "send", lambda self, lvl, title, body, n=name: sent.append((n, title)))
    cfg.alerts.channels = ["journal", "email", "telegram"]
    cfg.alerts.routes = {"stockage": ["telegram"], "comptes": []}
    assert set(notify.dispatch(cfg, "critical", "x", "b", category="stockage")) == {"journal", "telegram"}
    assert set(notify.dispatch(cfg, "critical", "x", "b", category="comptes")) == {"journal"}
    assert set(notify.dispatch(cfg, "critical", "x", "b", category="echec")) == {"journal", "email", "telegram"}
    # une catégorie ne peut pas réactiver un canal désactivé globalement
    cfg.alerts.channels = ["journal", "email"]
    cfg.alerts.routes = {"stockage": ["telegram", "email"]}
    assert set(notify.dispatch(cfg, "critical", "x", "b", category="stockage")) == {"journal", "email"}


def test_alerter_one_message_per_category(cfg, monkeypatch):
    from odooguard import notify
    calls = []
    monkeypatch.setattr(notify, "dispatch", lambda c, lvl, title, body, **k: calls.append((k["category"], title)) or {})
    st = {"overall": "critical", "rpo": {}, "components": [
        {"name": "db", "level": "critical", "message": "trop ancienne"},
        {"name": "stockage:odoo:/", "level": "warning", "message": "85 %"},
        {"name": "service:odoo:odoo.service", "level": "critical", "message": "failed"},
        {"name": "securite:odoo", "level": "ok", "message": "0"}]}
    notify.Alerter(cfg, History(cfg.history_db)).process(st)
    assert sorted(c for c, _ in calls) == ["etat", "services", "stockage"]
    assert ("stockage", "1 alerte(s) d'espace disque") in calls


def test_routes_saved_and_loaded(cfg):
    from odooguard import config as config_mod
    p = {"min_level": "warning", "repeat_hours": "4", "routes_present": True,
         "route_stockage_telegram": True, "route_echec_email": True, "route_echec_telegram": True}
    settings.job_notify_save(cfg, p)
    r = config_mod.load(cfg.path).alerts.routes
    assert r["stockage"] == ["telegram"] and r["echec"] == ["email", "telegram"] and r["comptes"] == []


def test_notifications_page_routes(web):
    client, hist = web
    ada = client("ada")
    html = ada.get("/notifications").text
    assert 'name="route_stockage_telegram"' in html and "Quoi envoyer" in html
    tok = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    r = ada.post("/notifications/save", data={"csrf": tok, "min_level": "warning", "repeat_hours": "4", "smtp_security": "starttls",
                                               "routes_present": "1", "route_intrusion_telegram": "on"},
                 follow_redirects=False)
    assert r.status_code == 303, re.findall(r'role="alert">([^<]*)', r.text)
    params = json.loads(hist.jobs_recent(1)[0]["params"])
    assert params["route_intrusion_telegram"] is True and params["route_intrusion_email"] is False


def test_notifications_page_groups_per_type(web, cfg):
    client, hist = web
    settings.write_section(cfg.path, "groupe:compta", {"label": "Comptabilité", "emails": "compta@lnhc.dz",
                                                         "channels": "email", "enabled": "yes"})
    ada = client("ada")
    html = ada.get("/notifications").text
    assert 'name="grp_echec__compta"' in html and "Comptabilité" in html
    assert 'href="/activite/groupe?name=compta&amp;from=notifications"' in html
    form = ada.get("/activite/groupe?name=compta&from=notifications").text
    assert 'name="notify_types" value="echec"' in form and 'href="/notifications">Annuler' in form
    assert 'name="modules" value="hr_payroll"' in form and 'name="modules_extra"' in form
    assert "module" in ada.get("/activite?module=account").text
    tok = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    r = ada.post("/notifications/save", data={"csrf": tok, "min_level": "warning", "repeat_hours": "4",
                                               "smtp_security": "starttls", "routes_present": "1",
                                               "grp_echec__compta": "on"}, follow_redirects=False)
    assert r.status_code == 303, re.findall(r'role="alert">([^<]*)', r.text)
    params = json.loads(hist.jobs_recent(1)[0]["params"])
    assert params["groups_echec"] == ["compta"] and params["groups_stockage"] == []


# ------------------------------------------------------------------ NAS séparés, suspension
def test_nas_categories_and_routes(cfg, monkeypatch):
    from odooguard import config as config_mod
    from odooguard import notify
    from odooguard.config import notify_categories
    cats = notify_categories(cfg)
    assert {"nas-nas1", "nas-nas2"} <= set(cats)
    assert notify.category_of("nas:nas2") == "nas-nas2" and notify.category_of("copy:nas1") == "nas-nas1"
    assert notify.category_of("stockage:nas:nas1") == "stockage"
    p = {"min_level": "warning", "repeat_hours": "4", "routes_present": True,
         "route_nas-nas1_email": True, "route_nas-nas1_telegram": True}
    settings.job_notify_save(cfg, p)
    r = config_mod.load(cfg.path).alerts.routes
    assert r["nas-nas1"] == ["email", "telegram"] and r["nas-nas2"] == []


def test_nas_suspend_resolves_its_alerts(cfg, monkeypatch):
    from odooguard import config as config_mod
    from odooguard import notify
    hist = History(cfg.history_db)
    sent = []
    monkeypatch.setattr(notify, "dispatch", lambda c, lvl, title, body, **k: sent.append((k["category"], title, body)) or {})
    notify.Alerter(cfg, hist).process({"components": [{"name": "nas:nas2", "level": "critical", "message": "absent"},
                                                      {"name": "db", "level": "ok"}]})
    assert sent[-1][0] == "nas-nas2"
    settings.job_nas_enable(cfg, {"name": "nas2", "enabled": False})
    assert config_mod.load(cfg.path).destinations["nas2"].enabled is False
    sent.clear()
    notify.Alerter(cfg, hist, now=time.time() + 60).process({"components": [{"name": "db", "level": "ok"}]})
    assert hist.alerts_active() == []
    assert sent and sent[0][0] == "nas-nas2" and "n'est plus surveillé" in sent[0][2]
    with pytest.raises(OdooGuardError):
        settings.job_nas_enable(cfg, {"name": "inconnu", "enabled": True})


def test_nas_page_suspend_button(web):
    client, hist = web
    ada = client("ada")
    html = ada.get("/nas").text
    assert 'action="/nas/nas2/enable"' in html and ">Suspendre<" in html
    tok = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    r = ada.post("/nas/nas2/enable", data={"csrf": tok, "enabled": "0"}, follow_redirects=False)
    assert r.status_code == 303
    job = hist.jobs_recent(1)[0]
    assert job["kind"] == "nas-enable" and json.loads(job["params"]) == {"name": "nas2", "enabled": False}
    notif = ada.get("/notifications").text
    assert 'name="route_nas-nas2_telegram"' in notif


# ------------------------------------------------------------------ VM de test
TESTVM = {"label": "VM de recette", "host": "192.168.8.90", "odoo_url": "http://192.168.8.90:8069",
          "pg_version": "15", "pg_cluster": "main", "odoo_service": "odoo", "odoo_conf": "/etc/odoo/odoo.conf",
          "filestore_path": "/var/lib/odoo/.local/share/Odoo/filestore"}


def test_testvm_save_and_refuse_production(cfg):
    from odooguard import config as config_mod
    with pytest.raises(OdooGuardError, match="production"):
        settings.validate_testvm(cfg, {**TESTVM, "host": cfg.source.host})
    with pytest.raises(OdooGuardError):
        settings.validate_testvm(cfg, {**TESTVM, "odoo_conf": "/etc/odoo.conf; rm -rf /"})
    res = settings.job_testvm_save(cfg, TESTVM)
    assert "NOUVELLE ADRESSE" in res["message"] and "ssh-keyscan 192.168.8.90" in res["message"]
    t = config_mod.load(cfg.path).targets[cfg.restore_test.target]
    assert (t.label, t.host, t.is_production, t.ssh_key) == ("VM de recette", "192.168.8.90", False,
                                                             cfg.targets[cfg.restore_test.target].ssh_key)


def test_testvm_connection_messages(cfg, monkeypatch):
    from odooguard.util import CommandError
    from odooguard import remote

    def failing(self, verb, *a, **k):
        raise CommandError(["ssh"], 255, "Host key verification failed.")
    monkeypatch.setattr(remote.Agent, "call", failing)
    with pytest.raises(OdooGuardError, match="ssh-keyscan"):
        settings.job_testvm_test(cfg)
    from odooguard.util import Result
    monkeypatch.setattr(remote.Agent, "call", lambda self, verb, *a, **k: Result(0, "active\n", "", 0))
    monkeypatch.setattr(remote.Agent, "call_json", lambda self, verb, *a, **k: {"databases": ["ogtest_1"]})
    assert "Odoo : active" in settings.job_testvm_test(cfg)["message"]


def test_testvm_page(web):
    client, hist = web
    ada = client("ada")
    html = ada.get("/vm-test").text
    assert 'name="host"' in html and "Tester la connexion" in html
    tok = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    r = ada.post("/vm-test/save", data={"csrf": tok, **TESTVM}, follow_redirects=False)
    assert r.status_code == 303 and hist.jobs_recent(1)[0]["kind"] == "testvm-save"
    assert "Tester la connexion" not in client("lea").get("/vm-test").text


def test_age_message_consistent_with_level():
    from odooguard.status import _age_message, _level_for_age
    for age, lvl in ((600, "ok"), (3000, "warning"), (12600, "critical")):
        assert _level_for_age(age, 3600) == lvl
        msg = _age_message("sauvegarde des fichiers", age, 3600)
        assert (msg == "ok") == (lvl == "ok")
    assert _age_message("sauvegarde des fichiers", 12600, 3600) == \
        "EN RETARD : dernière sauvegarde des fichiers il y a 3 h 30 (seuil critique 60 min)"


def test_thresholds_roundtrip(cfg):
    from odooguard import config as config_mod
    settings.job_thresholds_save(cfg, {"wal_max_lag": "10", "db_any_max_age": "2", "db_full_max_age": "8",
                                       "files_max_age": "1", "copy_max_age": "26", "restore_test_max_age": "15"})
    c = config_mod.load(cfg.path)
    assert c.max_age == {"wal": 600, "db_any": 7200, "db_full": 8 * 86400, "files": 3600, "copy": 26 * 3600}
    assert c.restore_test.max_age == 15 * 86400
    with pytest.raises(OdooGuardError):
        settings.validate_thresholds({"wal_max_lag": "0", "db_any_max_age": "2", "db_full_max_age": "8",
                                      "files_max_age": "1", "copy_max_age": "26", "restore_test_max_age": "8"})


def test_thresholds_form(web):
    client, hist = web
    ada = client("ada")
    html = ada.get("/surveillance").text
    assert 'name="copy_max_age"' in html
    tok = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    r = ada.post("/surveillance/seuils", data={"csrf": tok, "wal_max_lag": "10", "db_any_max_age": "2",
                                               "db_full_max_age": "8", "files_max_age": "1", "copy_max_age": "26",
                                               "restore_test_max_age": "8"},
                 follow_redirects=False)
    assert r.status_code == 303 and hist.jobs_recent(1)[0]["kind"] == "thresholds-save"


def test_retention_roundtrip_and_backup_args(cfg, monkeypatch):
    from odooguard import config as config_mod
    from odooguard import pg
    with pytest.raises(OdooGuardError):
        settings.validate_retention({"retention_full": "4", "retention_diff": "7", "keep_hourly": "0",
                                     "keep_daily": "0", "keep_weekly": "0", "keep_monthly": "0"})
    settings.job_retention_save(cfg, {"retention_full": "6", "retention_diff": "10", "keep_hourly": "24",
                                      "keep_daily": "30", "keep_weekly": "8", "keep_monthly": "24"})
    c = config_mod.load(cfg.path)
    assert (c.retention_full, c.retention_diff) == (6, 10)
    assert c.restic_keep == {"hourly": "24", "daily": "30", "weekly": "8", "monthly": "24"}
    assert c.file_sources == cfg.file_sources
    seen = []
    monkeypatch.setattr(pg.PgBackRest, "exec", lambda self, *a, **k: seen.append(a))
    pg.PgBackRest(c).backup("incr")
    assert "--repo1-retention-full=6" in seen[0] and "--repo1-retention-diff=10" in seen[0]
    assert seen[0][-2:] == ("--type=incr", "backup")


def test_retention_page(web):
    client, hist = web
    ada = client("ada")
    html = ada.get("/retention").text
    assert 'name="retention_full"' in html and 'name="keep_monthly"' in html
    tok = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    r = ada.post("/retention/save", data={"csrf": tok, "retention_full": "4", "retention_diff": "7",
                                          "keep_hourly": "48", "keep_daily": "14", "keep_weekly": "8",
                                          "keep_monthly": "12"}, follow_redirects=False)
    assert r.status_code == 303 and hist.jobs_recent(1)[0]["kind"] == "retention-save"


NAS_BASE = {"retention_full": "4", "retention_diff": "7", "keep_hourly": "48", "keep_daily": "14",
            "keep_weekly": "8", "keep_monthly": "12"}


def test_retention_page_shows_nas(web):
    client, hist = web
    ada = client("ada")
    html = ada.get("/retention").text
    assert 'name="nas_keep_monthly"' in html and 'name="nas_db_months"' in html
    tok = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    r = ada.post("/retention/save", data={"csrf": tok, **NAS_BASE, "nas_keep_daily": "2"}, follow_redirects=False)
    assert r.status_code == 200 and "au moins autant" in r.text
    r = ada.post("/retention/save", data={"csrf": tok, **NAS_BASE, "nas_keep_monthly": "36", "nas_db_months": "24"},
                 follow_redirects=False)
    assert r.status_code == 303
    assert hist.jobs_recent(1)[0]["kind"] == "retention-save"


def test_externals_toggle(cfg, web):
    from odooguard import config as config_mod
    settings.job_externals_save(cfg, {"enabled": ["veeam"]})
    ext = config_mod.load(cfg.path).externals
    assert ext["veeam"].enabled and not ext["offline"].enabled
    with pytest.raises(OdooGuardError):
        settings.job_externals_save(cfg, {"enabled": ["inconnu"]})
    client, hist = web
    ada = client("ada")
    html = ada.get("/surveillance").text
    assert 'value="offline"' in html
    tok = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    r = ada.post("/surveillance/externes", data={"csrf": tok, "ext": ["veeam"]}, follow_redirects=False)
    assert r.status_code == 303 and json.loads(hist.jobs_recent(1)[0]["params"]) == {"enabled": ["veeam"]}


JOURNAL = """odooguard : PWD=/ ; USER=root ; COMMAND=/usr/local/sbin/odooguard-schedule-helper set odooguard-copy.timer '*-*-* *:15:00'
pam_unix(sudo:session): session opened for user root(uid=0) by (uid=999)
pam_unix(sudo:session): session closed for user root
2026-11-25 14:41:42,559 INFO Copie vers les NAS : planification enregistrée (*-*-* *:15:00)
{"ts": "2026-11-25T14:41:42+0100", "actor": "web:admin", "action": "set"}
2026-11-25 14:43:21,722 INFO NAS nas2 retiré (les sauvegardes déjà présentes sur le NAS sont conservées)
2026-11-25 14:50:01,100 ERROR échec : rsync en erreur (23)
Stopping odooguard-jobs.service - OdooGuard - exécution des travaux de l'assistant web...
odooguard-jobs.service: Main process exited, code=exited, status=2/n/a
odooguard-jobs.service: Failed with result 'exit-code'.
odooguard-jobs.service: Triggering OnFailure= dependencies.
odooguard-jobs.service: Consumed 3.163s CPU time, 54.8M memory peak, 0B memory swap peak.
"""


def test_summarize_unit_journal():
    from odooguard.cli import summarize_unit_journal
    cause, lines = summarize_unit_journal(JOURNAL)
    assert cause == "14:50:01 ERROR échec : rsync en erreur (23)"
    assert lines == ["14:41:42 Copie vers les NAS : planification enregistrée (*-*-* *:15:00)",
                     "14:43:21 NAS nas2 retiré (les sauvegardes déjà présentes sur le NAS sont conservées)",
                     "14:50:01 ERROR échec : rsync en erreur (23)"]


def test_sigterm_exits_cleanly(monkeypatch):
    import signal
    from odooguard import cli
    def boom(ctx):
        cli._sigterm(signal.SIGTERM, None)
    monkeypatch.setattr(cli, "Ctx", lambda args: None)
    parser = cli.build_parser()
    args = parser.parse_args(["status"])
    args.func = boom
    monkeypatch.setattr(cli, "build_parser", lambda: type("P", (), {"parse_args": lambda self, a: args})())
    cli._STOPPED_BY_SYSTEMD[0] = False
    assert cli.main([]) == 0
    cli._STOPPED_BY_SYSTEMD[0] = False


def test_failure_mail_is_short():
    from odooguard.cli import failure_body, what_fr
    from odooguard.util import CommandError
    exc = CommandError(["rsync", "-a"], 23, "rsync: [Receiver] write error: Broken pipe (32)\n\nNumber of files: 0\n"
                       "Number of created files: 0\nTotal file size: 0 bytes\nLiteral data: 0 bytes\n"
                       "sent 52 bytes  received 10 bytes  124.00 bytes/sec\ntotal size is 0  speedup is 0.00")
    body = failure_body(exc, "command")
    assert "Broken pipe" in body and "Number of" not in body and "speedup" not in body
    assert what_fr("db", "incr") == "sauvegarde incrémentale de la base"
    assert what_fr("copy:nas1", "copy") == "copie vers nas1"


def test_restore_test_threshold_without_section_key(cfg):
    from odooguard import config as config_mod
    text = open(cfg.path).read()
    i = text.index("[restore_test]")
    j = text.index("max_age", i)
    k = text.index("\n", j)
    open(cfg.path, "w").write(text[:j] + "# (retiré)" + text[k:])
    settings.job_thresholds_save(cfg, {"wal_max_lag": "10", "db_any_max_age": "2", "db_full_max_age": "8",
                                       "files_max_age": "1", "copy_max_age": "26", "restore_test_max_age": "10"})
    assert config_mod.load(cfg.path).restore_test.max_age == 10 * 86400


def test_summary_of_copy_failure_without_noise_or_duplicates():
    from odooguard.cli import summarize_unit_journal
    journal = """copie vers nas1 OK
Failed to start odooguard-copy.service - OdooGuard - copie des dépôts vers les NAS (vérifiée).
2026-11-25 16:59:50,100 INFO copy:nas1 (copy) terminé en 8288 s
2026-11-25 16:59:50,200 ERROR OdooGuard : échec copy:nas2 (copy) [mount] destination nas2 : /mnt/nas-backups n'est pas monté
[CRITIQUE] OdooGuard : échec copy:nas2 (copy) [mount] | destination nas2 : /mnt/nas-backups n'est pas monté
copie vers nas2 ÉCHEC : destination nas2 : /mnt/nas-backups n'est pas monté
copie vers nas1 OK
"""
    cause, lines = summarize_unit_journal(journal)
    assert cause == "copie vers nas2 ÉCHEC : destination nas2 : /mnt/nas-backups n'est pas monté"
    assert lines.count("copie vers nas1 OK") == 1
    assert not any(l.startswith(("[CRITIQUE]", "Failed to start")) for l in lines)


def test_copy_skips_nas_removed_during_run(cfg, monkeypatch, capsys):
    from odooguard import cli, dest as dest_mod
    calls = []
    monkeypatch.setattr(dest_mod, "preflight", lambda d: calls.append(d.name) or {})
    monkeypatch.setattr(cli, "tracked", lambda ctx, comp, kind, job, **k: calls.append(comp) or {})
    settings.job_nas_enable(cfg, {"name": "nas2", "enabled": False})   # suspendu après le démarrage
    import types
    ctx = types.SimpleNamespace(cfg=cfg, args=types.SimpleNamespace(what="copy", dest=None, wait=0), history=None)
    cfg.destinations["nas2"].enabled = True   # la copie en cours croit encore nas2 actif
    try:
        cli.cmd_backup(ctx)
    except Exception:
        pass
    assert "copy:nas2" not in calls and "copy:nas1" in calls


def test_copy_holds_db_lock_only_for_final_pass(cfg, monkeypatch):
    import types
    from odooguard import cli, dest as dest_mod, util
    events = []
    held = set()
    real_lock = util.file_lock

    from contextlib import contextmanager

    @contextmanager
    def fake_lock(lock_dir, name, wait=0, holder=""):
        held.add(name); events.append(("lock", name))
        try:
            yield
        finally:
            held.discard(name)
    monkeypatch.setattr(cli, "file_lock", fake_lock)
    monkeypatch.setattr(dest_mod, "preflight", lambda d: {})
    monkeypatch.setattr(dest_mod, "copy_pgbackrest",
                        lambda c, d, progress=None, verify=True: events.append(("pg", verify, "db" in held)) or {"label": "L"})
    monkeypatch.setattr(dest_mod, "copy_restic", lambda c, d: events.append(("restic", "files" in held)) or {"snapshots": 1})
    monkeypatch.setattr(dest_mod, "write_manifest", lambda c, d, l, n: events.append(("man", set(held))) or {"total_bytes": 1})
    monkeypatch.setattr(cli, "tracked", lambda ctx, comp, kind, job, **k: job())
    ctx = types.SimpleNamespace(cfg=cfg, args=types.SimpleNamespace(what="copy", dest="nas1", wait=0), history=None)
    cli.cmd_backup(ctx)
    assert ("pg", False, False) in events          # passe principale sans verrou
    assert ("pg", True, True) in events            # passe finale vérifiée sous le verrou db
    assert ("restic", True) in events and ("man", set()) in events


def test_copy_pgbackrest_ignores_nas_dates(cfg, tmp_path, monkeypatch):
    """NAS qui ne garde pas les dates : rien n'est renvoyé, mais les index modifiés le sont."""
    import shutil
    from odooguard import dest as dest_mod
    from odooguard.config import Destination
    repo = tmp_path / "repo"
    (repo / "backup/lnhc/F1").mkdir(parents=True)
    (repo / "archive/lnhc").mkdir(parents=True)
    (repo / "backup/lnhc/F1/data.zst").write_bytes(b"x" * 5000)
    (repo / "backup/lnhc/backup.info").write_text("AAAA")
    (repo / "archive/lnhc/archive.info").write_text("v1")
    cfg.repo_path = str(repo)
    d = Destination(name="nas1", path=str(tmp_path / "nas"))
    calls = []
    real_run, real_stream = dest_mod.run, dest_mod.run_streaming
    monkeypatch.setattr(dest_mod, "run", lambda cmd, **k: calls.append(cmd) or real_run(cmd, **k))
    dest_mod.copy_pgbackrest(cfg, d, verify=False)
    target = tmp_path / "nas/pgbackrest"
    assert (target / "backup/lnhc/F1/data.zst").stat().st_size == 5000
    assert (target / "backup/lnhc/backup.info").read_text() == "AAAA"
    # Le NAS « change » toutes les dates ; un index est réécrit à taille égale
    for f in target.rglob("*"):
        if f.is_file():
            os.utime(f, (1, 1))
    (repo / "backup/lnhc/backup.info").write_text("BBBB")
    out = []
    monkeypatch.setattr(dest_mod, "run_streaming",
                        lambda cmd, cb, **k: out.append(real_stream(cmd, cb, **k)) or out[-1])
    dest_mod.copy_pgbackrest(cfg, d, verify=False)
    assert "Number of regular files transferred: 0" in out[-1].stdout   # données non renvoyées
    assert (target / "backup/lnhc/backup.info").read_text() == "BBBB"   # index recopié


def test_lock_names_holder_and_redundant_backup_skipped(cfg, tmp_path, monkeypatch):
    import types
    from odooguard import cli
    from odooguard.util import LockBusy, file_lock
    with file_lock(str(tmp_path), "db", holder="sauvegarde diff de la base"):
        with pytest.raises(LockBusy) as e:
            with file_lock(str(tmp_path), "db", wait=0):
                pass
        assert "sauvegarde diff de la base" in str(e.value) and e.value.holder["pid"]
    cfg.lock_dir = str(tmp_path)
    ran = []
    monkeypatch.setattr(cli, "tracked", lambda *a, **k: ran.append(a[1:3]) or {"label": "L", "added": 0})

    def backup(kind):
        ctx = types.SimpleNamespace(cfg=cfg, args=types.SimpleNamespace(what="db", type=kind, wait=0), history=None)
        return cli.cmd_backup(ctx)
    with file_lock(str(tmp_path), "db", holder="sauvegarde diff de la base"):
        assert backup("incr") == 0                    # redondante : ignorée, sans erreur
        with pytest.raises(LockBusy):
            backup("full")                            # plus complète : vraie erreur
    with file_lock(str(tmp_path), "db", holder="copie vers nas1 (passe finale)"):
        with pytest.raises(LockBusy, match="copie vers nas1"):
            backup("incr")
    assert ran == []


def test_dashboard_data_sizes(web, cfg):
    client, hist = web
    G = 1024 ** 3
    st = {"generated_at": time.time(), "overall": "ok", "rpo": {}, "components": [
        {"name": "db", "level": "ok", "size": int(74.7 * G)}, {"name": "files", "level": "ok", "size": int(102.9 * G)}],
        "monitor": {"collected_at": time.time(), "storage": [], "services": [], "failed_units": {},
                    "db_sizes": {"LNHC_Prod_2025": {"db": 80 * G, "filestore": 95 * G},
                                 "LNHC_08_07_26": {"db": 5 * G, "filestore": None}, "_filestore_measured_at": 1}}}
    with open(cfg.status_file, "w") as fh:
        json.dump(st, fh)
    html = client("lea").get("/").text
    assert "Données Odoo" in html and "Base LNHC_Prod_2025" in html and "80.0 Gio" in html
    assert "95.0 Gio" in html and "en cours de mesure" in html and "102.9 Gio" in html


def test_queued_backup_shows_waiting_card(cfg, tmp_path, monkeypatch):
    """Sauvegarde mise en file d'attente : carte visible pendant l'attente, puis exécutée."""
    import threading
    import types
    from odooguard import cli, progress
    from odooguard.util import file_lock
    cfg.lock_dir = str(tmp_path / "locks")
    ran = []
    monkeypatch.setattr(cli, "tracked", lambda *a, **k: ran.append(a[2]) or {"label": "L", "added": 0})
    seen = []
    release = threading.Event()

    def holder():
        with file_lock(cfg.lock_dir, "db", holder="copie vers nas1 (passe finale)"):
            release.wait(10)
    t = threading.Thread(target=holder)
    t.start()
    time.sleep(0.2)

    def watch():
        for _ in range(50):
            seen.extend(p["phase"] for p in progress.read_all(cfg.state_dir))
            if seen:
                break
            time.sleep(0.1)
        release.set()
    w = threading.Thread(target=watch)
    w.start()
    ctx = types.SimpleNamespace(cfg=cfg, args=types.SimpleNamespace(what="db", type="incr", wait=30), history=None)
    assert cli.cmd_backup(ctx) == 0
    t.join(); w.join()
    assert ran == ["incr"]
    assert any("en attente : copie vers nas1 (passe finale)" in p for p in seen)
    assert progress.read_all(cfg.state_dir) == []        # carte d'attente retirée


# ------------------------------------------------------------------ performances NAS
def test_nas_benchmark_local(tmp_path):
    from odooguard import nas
    from odooguard.config import Destination
    d = Destination(name="nas1", path=str(tmp_path))
    b = nas.benchmark(d, size_mb=4, small_files=10)
    assert b["write_mbps"] > 0 and b["read_mbps"] > 0 and b["files_per_s"] > 0
    assert b["dates_kept"] is True and b["notes"] == []
    assert list(tmp_path.iterdir()) == []                # dossier de mesure supprimé


def test_copy_rate_drop_warns(cfg, monkeypatch):
    from odooguard import status as status_mod
    hist = History(cfg.history_db)
    now = time.time()
    for i, rate in enumerate([30e6, 32e6, 29e6, 31e6, 30e6, 5e6]):
        hist.metric("nas_rate:nas1", rate, now - (6 - i) * 3600)
    rid = hist.start("copy:nas1", "copy")
    hist.finish(rid, "success")
    monkeypatch.setattr(status_mod, "wal_state", lambda c, query_source=True: {"ok": True, "lag_seconds": 1})
    monkeypatch.setattr("odooguard.monitor.collect", lambda *a, **k: ([], {}))
    st = status_mod.compute(cfg, hist, query_source=False)
    d = next(c for c in st["components"] if c["name"] == "debit:nas1")
    assert d["level"] == "warning" and "débit de la dernière copie" in d["message"]
    c = next(c for c in st["components"] if c["name"] == "copy:nas1")
    assert "débit" not in c["message"]  # la copie elle-même n'est plus concernée
    from odooguard import notify
    assert notify.category_of("debit:nas1") == "debit" and notify.category_of("copy:nas1") == "nas-nas1"


def test_nas_page_shows_perf(web):
    client, hist = web
    hist.kv_put("nas_bench:nas1", {"measured_at": time.time(), "size_mb": 128, "write_mbps": 31.5,
                                   "read_mbps": 88.0, "files_per_s": 5.2, "ms_per_file": 192,
                                   "dates_kept": False, "notes": ["dates non conservées : la copie compare les fichiers sur leur taille (déjà géré)"]})
    rid = hist.start("copy:nas1", "copy")
    hist.finish(rid, "success", details={"transfer": {"bytes": 140 * 2**20, "files": 32, "seconds": 20,
                                                      "rate_bps": 7 * 2**20}})
    html = client("lea").get("/nas").text
    assert "31.5 Mo/s" in html and "192 ms" in html and "non conservées" in html
    assert "140.0 Mio" in html and "7.0 Mio/s" in html


def test_dashboard_nas_speed_widget(web, cfg):
    client, hist = web
    now = time.time()
    hist.metric("nas_rate:nas1", 30 * 2**20, now - 7200)
    hist.metric("nas_rate:nas1", 7 * 2**20, now - 3600)
    hist.kv_put("nas_bench:nas1", {"write_mbps": 31.5, "read_mbps": 88.0, "ms_per_file": 192, "measured_at": now})
    html = client("lea").get("/").text
    assert "Vitesse des NAS" in html and "dernière copie 7.0 Mio/s" in html and "▼" in html
    assert html.index("Données Odoo") < html.index("Vitesse des NAS")
    assert "31.5 Mo/s" in html and "88.0 Mo/s" in html and "192 ms" in html
    assert 'hx-post="/nas/nas1/test"' not in html                       # lecteur : pas de bouton
    assert 'hx-post="/nas/nas1/test"' in client("ada").get("/").text
    assert "Vitesse des NAS" in client("lea").get("/partials/status").text


def test_nas_test_button_htmx(web):
    client, hist = web
    ada = client("ada")
    html = ada.get("/").text
    tok = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    r = ada.post("/nas/nas1/test", data={"csrf": tok}, headers={"HX-Request": "true"})
    assert r.status_code == 200 and "test en cours" in r.text
    r2 = ada.post("/nas/nas1/test", data={"csrf": tok}, headers={"HX-Request": "true"})
    assert len([j for j in hist.jobs_recent(10) if j["kind"] == "nas-test"]) == 1   # pas de doublon
    assert "test en cours" in ada.get("/partials/status").text
    assert "pas encore de copie" not in ada.get("/").text


def test_warning_threshold_configurable(cfg):
    from odooguard import config as config_mod
    from odooguard import status as status_mod
    base = {"wal_max_lag": "10", "db_any_max_age": "2", "db_full_max_age": "8", "files_max_age": "2",
            "copy_max_age": "26", "restore_test_max_age": "8"}
    settings.job_thresholds_save(cfg, {**base, "files_warn": "1.5", "copy_warn": "0"})
    c = config_mod.load(cfg.path)
    assert c.warn_age["files"] == 5400 and c.warn_age["copy"] == 0 and c.warn_age["db_any"] is None
    # sauvegarde toutes les heures, dernière il y a 49 min : plus d'avertissement
    w = status_mod.warn_age(c, "files", c.max_age["files"])
    assert status_mod._level_for_age(49 * 60, c.max_age["files"], w) == "ok"
    assert status_mod._level_for_age(100 * 60, c.max_age["files"], w) == "warning"
    assert status_mod._level_for_age(25 * 3600, c.max_age["copy"],
                                      status_mod.warn_age(c, "copy", c.max_age["copy"])) == "ok"   # 0 = aucun
    assert status_mod.warn_age(c, "db_any", 7200) == 7200 * 0.8                                   # défaut 80 %
    for bad in ({"files_warn": "3"}, {"files_warn": "-1"}):
        with pytest.raises(OdooGuardError):
            settings.validate_thresholds({**base, **bad})


def test_warning_column_in_form(web):
    client, hist = web
    html = client("ada").get("/surveillance").text
    assert 'name="files_warn"' in html and "Avertissement" in html and 'placeholder="0.8"' in html and '<span class="unit">heures</span>' in html


def test_testvm_prepare_job_secrets_not_stored(web):
    import json as _json
    client, hist = web
    ada = client("ada")
    html = ada.get("/vm-test").text
    assert "Préparer la VM" in html and 'name="root_password"' in html
    tok = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    r = ada.post("/vm-test/prepare", data={"csrf": tok, "vm": "testvm", "ssh_user": "hbadi", "ssh_password": "S3cret!",
                                           "root_password": "R00t!"}, follow_redirects=False)
    assert r.status_code == 303
    job = hist.jobs_recent(1)[0]
    params = _json.loads(job["params"]) if isinstance(job["params"], str) else job["params"]
    assert job["kind"] == "testvm-prepare" and params["ssh_user"] == "hbadi"
    assert "S3cret!" not in _json.dumps(params) and "R00t!" not in _json.dumps(params)
    assert len(params["password_token"]) == 32 and len(params["root_password_token"]) == 32
    # un compte sans mot de passe est refusé ; sans compte, préparation par l'agent
    r = ada.post("/vm-test/prepare", data={"csrf": tok, "vm": "testvm", "ssh_user": "hbadi"}, follow_redirects=False)
    assert r.status_code == 200 and "mot de passe" in r.text
    r = ada.post("/vm-test/prepare", data={"csrf": tok, "vm": "testvm"}, follow_redirects=False)
    assert r.status_code == 303 and json.loads(hist.jobs_recent(1)[0]["params"])["vm"] == "testvm"
    assert client("lea").post("/vm-test/prepare", data={"csrf": tok}, follow_redirects=False).status_code in (303, 403) \
        and hist.jobs_recent(1)[0]["user"] == "ada"


def test_history_page_filters_and_pagination(web):
    client, hist = web
    for i in range(60):
        rid = hist.start("files" if i % 2 else "copy:nas1", "snapshot")
        hist.finish(rid, "failed" if i % 10 == 0 else "success", message=f"exécution {i}")
    lea = client("lea")
    html = lea.get("/history?size=25").text
    assert "1–25 sur 60 exécutions" in html and 'aria-current="page">1<' in html and "Suivante →</a>" in html
    assert "Copie vers nas1" in html and "Fichiers (restic)" in html
    p3 = lea.get("/history?size=25&page_no=3").text
    assert "51–60 sur 60" in p3 and "Suivante →</span>" in p3
    f = lea.get("/history?component=copy%3A&status=failed").text
    assert "1–6 sur 6 exécutions" in f
    assert "Toutes : Copie vers" in f
    assert "Aucune exécution ne correspond" in lea.get("/history?q=introuvable-xyz").text
    assert "date invalide" in lea.get("/history?date_from=31-12-2026").text
    # page au-delà de la fin : ramenée à la dernière
    assert "51–60 sur 60" in lea.get("/history?size=25&page_no=99").text


def test_reprise_page(web, cfg):
    import json as _json
    from odooguard import recovery
    client, hist = web
    assert client("lea").get("/reprise").status_code == 403
    ada = client("ada")
    html = ada.get("/reprise").text
    assert "Rechercher les disques" in html and "Sauvegarde d'OdooGuard lui-même" in html
    hist.kv_put(recovery.KV_SCAN, {"ts": 1, "disks": [{"name": "sdb", "model": "Expansion", "tran": "usb", "partitions": [
        {"name": "sdb1", "size": 10**12, "fstype": "ntfs", "label": "ODOOGUARD-A", "mountpoint": "", "mountable": True,
         "ours": False}]}], "backups": [{"base": "/mnt/odooguard-reprise/sdb1/OdooGuard", "kind": "disque hors ligne",
                                         "stanzas": ["lnhc"], "restic": "/x", "manifest": None}]})
    hist.kv_put(recovery.KV_ANALYSE, {"location": "/mnt/odooguard-reprise/sdb1/OdooGuard", "ts": 2, "restic_ok": True,
                                      "files_snapshots": 3, "info": {"stanzas": ["lnhc"]}, "self": []})
    html = ada.get("/reprise").text
    assert "Monter (lecture seule)" in html and "ODOOGUARD-A" in html and "Analyser" in html
    assert 'value="full" disabled' in html and 'value="repos" checked' in html  # pas de sauvegarde d'OdooGuard
    tok = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    loc = "/mnt/odooguard-reprise/sdb1/OdooGuard"
    r = ada.post("/reprise/start", data={"csrf": tok, "location": loc, "mode": "repos", "confirm": "non"},
                 follow_redirects=False)
    assert r.status_code == 200 and "REPRENDRE" in r.text
    r = ada.post("/reprise/start", data={"csrf": tok, "location": loc, "mode": "repos", "confirm": "REPRENDRE",
                                         "restic_pass": "R3st!c", "cipher_pass": "Ph@se"}, follow_redirects=False)
    assert r.status_code == 303
    job = hist.jobs_recent(1)[0]
    p = _json.loads(job["params"]) if isinstance(job["params"], str) else job["params"]
    assert job["kind"] == "recovery-start" and p["mode"] == "repos"
    assert "R3st!c" not in _json.dumps(p) and "Ph@se" not in _json.dumps(p)
    r = ada.post("/reprise/mount", data={"csrf": tok, "name": "sdb1"}, follow_redirects=False)
    assert r.status_code == 303 and hist.jobs_recent(1)[0]["kind"] == "recovery-mount"
    # bandeau « nouvelle installation » sur l'état
    assert "Nouvelle installation" in ada.get("/").text


def test_stop_buttons(web, cfg):
    from odooguard.progress import Progress
    client, hist = web
    with Progress(cfg.state_dir, "copy:nas1", "Copie vers nas1") as p:
        p.update(phase="1/2 copie", force=True)
        ada = client("ada")
        html = ada.get("/partials/progress").text
        assert "Arrêter" in html and 'name="pid" value="%d"' % os.getpid() in html and "hx-confirm" in html
        assert "Arrêter" not in client("lea").get("/partials/progress").text  # lecteur : pas de bouton
        tok = re.search(r'name="csrf" value="([^"]+)"', ada.get("/").text).group(1)
        r = ada.post("/tasks/stop", data={"csrf": tok, "pid": str(os.getpid()), "label": "Copie vers nas1"},
                     follow_redirects=False)
        assert r.status_code == 303 and hist.jobs_recent(1)[0]["kind"] == "task-stop"
        r = ada.post("/tasks/stop", data={"csrf": tok, "pid": "1"}, headers={"HX-Request": "true"})
        assert r.headers.get("HX-Redirect", "").startswith("/jobs/")
    jid = hist.job_create("ada", "admin", "restore-test", {})
    page_html = ada.get(f"/jobs/{jid}").text
    assert "Annuler ce travail" in page_html
    assert client("lea").post(f"/jobs/{jid}/cancel", data={"csrf": tok}, follow_redirects=False).status_code in (403, 200)
    r = ada.post(f"/jobs/{jid}/cancel", data={"csrf": tok}, follow_redirects=False)
    assert r.status_code == 303 and hist.job_get(jid)["status"] == "cancelled"
    assert "■ arrêté" in ada.get(f"/jobs/{jid}").text


def test_audit_page_filters_and_pagination(web):
    client, hist = web
    for i in range(70):
        hist.audit("essai-b" if i % 2 else "essai-a", f"LNHC_Prod_2025 #{i}" if i % 7 == 0 else f"cible {i}",
                   "succes-essai" if i % 5 else "refus-essai", {"ip": "192.168.3.15"})
    lea = client("lea")
    base = "/audit?q=essai&size=25"
    html = lea.get(base).text
    assert "1–25 sur 70 entrées" in html and 'aria-current="page">1<' in html and "Suivante →</a>" in html
    assert "51–70 sur 70" in lea.get(base + "&page_no=3").text
    assert "51–70 sur 70" in lea.get(base + "&page_no=99").text  # au-delà de la fin : dernière page
    assert "1–14 sur 14" in lea.get("/audit?outcome=refus-essai").text
    assert "1–25 sur 35" in lea.get("/audit?action=essai-a").text  # 25 par page : choix mémorisé
    assert "1–35 sur 35" in lea.get("/audit?action=essai-a&size=50").text
    assert "1–10 sur 10" in lea.get("/audit?q=LNHC_Prod").text
    assert "Aucune entrée" in lea.get("/audit?period=24h&q=introuvable").text
    assert "date invalide" in lea.get("/audit?date_to=2026/12/01").text
    p = lea.get("/audit?action=essai-b&size=25").text
    assert 'href="/audit?action=essai-b&amp;size=25&amp;page_no=2"' in p
    assert '<option value="essai-a"' in p  # listes de filtres tirées du journal


def test_alerts_page_filters_and_pagination(web):
    client, hist = web
    for i in range(60):
        chans = {} if i % 6 == 0 else ({"email": "ok", "telegram": "erreur : délai dépassé"} if i % 4 == 0
                                       else {"email": "ok", "telegram": "ok"})
        hist.notification_log(f"files:{i}", "critical" if i % 3 == 0 else "warning",
                              f"échec : copie vers NAS{1 + i % 2}" if i % 5 == 0 else f"alerte {i}", chans, f"détail {i}")
    lea = client("lea")
    html = lea.get("/alerts?size=25").text
    assert "1–25 sur 60 notifications" in html and 'aria-current="page">1<' in html
    assert 'href="/alerts?size=25&amp;page_no=2#notifications"' in html
    assert "51–60 sur 60" in lea.get("/alerts?size=25&page_no=3").text
    assert "1–20 sur 20" in lea.get("/alerts?level=critical").text
    assert "1–10 sur 10" in lea.get("/alerts?delivery=none").text and "journal seulement" in lea.get("/alerts?delivery=none").text
    errors = lea.get("/alerts?delivery=error").text  # i % 4 == 0 et pas i % 6 == 0
    assert "1–10 sur 10" in errors
    assert "1–25 sur 40" in lea.get("/alerts?delivery=ok").text  # 25 par page : choix mémorisé
    r = lea.get("/alerts?delivery=ok&size=50")
    assert "1–40 sur 40" in r.text and "pp_alerts=50" in r.headers.get("set-cookie", "")
    assert "1–12 sur 12" in lea.get("/alerts?q=copie%20vers").text
    assert "date invalide" in lea.get("/alerts?date_from=hier").text
    assert "Problèmes en cours" in html


def test_run_detail_and_row_icons(web, cfg):
    from odooguard.progress import Progress
    client, hist = web
    done = hist.start("copy:nas1", "copy")
    hist.finish(done, "success", message="copie terminée\nligne 2", details={"transfer": {"bytes": 1024, "files": 3}},
                size=10**9)
    run = hist.start("restore", "db")  # en cours, même processus que la carte
    ada, lea = client("ada"), client("lea")
    html = ada.get("/history").text
    assert f'href="/history/{done}"' in html and 'aria-label="Arrêter cette exécution"' in html
    assert ">Arrêter</button>" not in html  # icône seule dans la liste
    assert 'aria-label="Arrêter cette exécution"' not in lea.get("/history").text  # lecteur : pas d'arrêt
    d = lea.get(f"/history/{done}").text
    assert "Copie vers nas1" in d and "copie terminée" in d and "&#34;files&#34;: 3" in d.replace('"', "&#34;")
    with Progress(cfg.state_dir, "restore:COPIE", "Restauration de LNHC_Prod_2025 → COPIE (testvm)") as p:
        p.data["expected_s"] = 1800
        p.update(phase="2/4 transfert de la base vers testvm", percent=42.0, eta_s=900, force=True)
        live = ada.get(f"/history/{run}").text
        assert "42.0 %" in live and "durée estimée ≈ 30 min" in live and 'hx-get="/partials/run/' in live
        assert live.count("Arrêter</button>") == 1  # un seul bouton (sur la carte)
    assert ada.get("/history/999999").status_code == 404


def test_vm_test_copies_section(web):
    from odooguard.testvm import kv_copies
    client, hist = web
    hist.kv_put(kv_copies("testvm"), {"ts": 1, "databases": [
        {"name": "LNHC_Prod_2025_copie_X", "kind": "copie (assistant)", "size": 2 * 10**9, "filestore": 3 * 10**9,
         "neutralized": True, "closed": False}], "orphans": [{"name": "VIEUX", "filestore": 10**9}]})
    ada = client("ada")
    html = ada.get("/vm-test").text
    assert "Bases sur la VM de test" in html and "LNHC_Prod_2025_copie_X" in html and "orphelines" in html
    assert "Supprimer la sélection" in html and "hx-confirm" in html
    tok = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    assert "cocher au moins" in ada.post("/vm-test/drop", data={"csrf": tok}).text
    r = ada.post("/vm-test/drop", data={"csrf": tok, "vm": "testvm", "names": ["LNHC_Prod_2025_copie_X", "VIEUX"]},
                 follow_redirects=False)
    job = hist.jobs_recent(1)[0]
    assert r.status_code == 303 and job["kind"] == "testvm-drop"
    assert json.loads(job["params"])["names"] == ["LNHC_Prod_2025_copie_X", "VIEUX"]
    assert "Supprimer la sélection" not in client("lea").get("/vm-test").text  # lecteur


def test_security_page_pagination(web):
    client, hist = web
    now = time.time()
    events = [{"ts": now - i * 60, "kind": "login_failed", "db": "LNHC_Prod_2025",
               "login": "admin" if i % 3 == 0 else f"user{i}", "ip": "6.6.6.6" if i % 2 else "10.0.0.9"}
              for i in range(70)]
    events += [{"ts": now - i * 120, "kind": "user_created" if i % 2 else "user_archived", "db": "LNHC_Prod_2025",
                "login": f"compte{i}", "actor": "admin"} for i in range(30)]
    hist.security_add(events)
    lea = client("lea")
    html = lea.get("/securite").text
    assert "1–25 sur 70" in html and "1–25 sur 30" in html and html.count('aria-current="page">1<') == 2
    assert 'href="/securite?ip=6.6.6.6#echecs"' in html  # adresse cliquable
    assert "1–25 sur 35" in lea.get("/securite?ip=6.6.6.6").text
    assert "1–24 sur 24" in lea.get("/securite?q=admin").text
    p3 = lea.get("/securite?fp=3&ap=2").text
    assert "51–70 sur 70" in p3 and "26–30 sur 30" in p3
    assert 'href="/securite?fp=2&amp;ap=2#echecs"' in p3  # une pagination garde la page de l'autre
    assert "1–15 sur 15" in lea.get("/securite?kind=user_created").text
    assert "Aucune tentative échouée pour ces filtres" in lea.get("/securite?ip=1.2.3.4").text


def test_multiple_test_vms(web, cfg):
    from odooguard import settings
    client, hist = web
    ada = client("ada")
    html = ada.get("/vm-test").text
    assert "par défaut" in html and "+ Ajouter une VM de test" in html
    tok = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    new = ada.get("/vm-test?vm=new").text
    assert 'name="new" value="1"' in new and 'name="name"' in new
    bad = ada.post("/vm-test/save", data={"csrf": tok, "new": "1", "name": "testvm", **TESTVM})
    assert "existe déjà" in bad.text
    same_host = ada.post("/vm-test/save", data={"csrf": tok, "new": "1", "name": "vm2",
                                                **{**TESTVM, "host": cfg.targets["testvm"].host}})
    assert "déjà celle de" in same_host.text
    r = ada.post("/vm-test/save", data={"csrf": tok, "new": "1", "name": "vm2", **TESTVM}, follow_redirects=False)
    assert r.status_code == 303 and hist.jobs_recent(1)[0]["kind"] == "testvm-save"
    res = settings.job_testvm_save(cfg, json.loads(hist.jobs_recent(1)[0]["params"]))
    assert "NOUVELLE VM" in res["message"]
    html = ada.get("/vm-test?vm=vm2").text
    assert "VM de recette" in html and "Définir comme VM par défaut" in html and "Retirer cette VM" in html
    from odooguard import config as config_mod
    c = config_mod.load(cfg.path)
    assert settings.test_vms(c) == ["testvm", "vm2"]
    with pytest.raises(OdooGuardError, match="par défaut"):
        settings.job_testvm_delete(c, {"vm": "testvm"})
    settings.job_testvm_default(c, {"vm": "vm2"})
    c = config_mod.load(cfg.path)
    assert c.restore_test.target == "vm2" and settings.test_vms(c)[0] == "vm2"
    settings.job_testvm_delete(c, {"vm": "testvm"})
    assert settings.test_vms(config_mod.load(cfg.path)) == ["vm2"]
    # actions sur une VM inconnue refusées
    assert "inconnue" in ada.post("/vm-test/test", data={"csrf": tok, "vm": "fantome"}).text


def test_vm_test_single_row_delete_form(web):
    from odooguard.testvm import kv_copies
    client, hist = web
    hist.kv_put(kv_copies("testvm"), {"ts": 1, "databases": [
        {"name": "COPIE_A", "kind": "copie (assistant)", "size": 1, "filestore": 1, "neutralized": True, "closed": False},
        {"name": "COPIE_B", "kind": "copie (assistant)", "size": 1, "filestore": 1, "neutralized": True, "closed": False}],
        "orphans": []})
    html = client("ada").get("/vm-test").text
    # chaque ligne a son formulaire, qui ne contient QUE sa base (rien d'autre coché n'est envoyé)
    m = re.search(r'<form id="drop-db-2"[^>]*>(.*?)</form>', html, re.S)
    assert m and 'name="names" value="COPIE_B"' in m.group(1) and "COPIE_A" not in m.group(1)
    assert 'form="drop-db-1"' in html and "hx-confirm" in m.group(0)


def test_alerts_page_ack_clear_delete(web):
    client, hist = web
    hist.alert_put("copy:nas1", level="warning", message="copie en retard", last_sent=1, sent_count=1, first_seen=1)
    for i in range(3):
        hist.notification_log("k", "warning", f"note {i}", {"email": "ok"}, "b")
    ada, lea = client("ada"), client("lea")
    html = ada.get("/alerts").text
    tok = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    assert ">Acquitter</button>" in html and "Supprimer la sélection" in html and 'form="del-note-' in html
    assert ">Acquitter</button>" not in lea.get("/alerts").text  # lecteur : pas de bouton
    ada.post("/alerts/ack", data={"csrf": tok, "key": "copy:nas1"})
    assert hist.alert_get("copy:nas1")["ack_by"] == "ada"
    assert "acquittée par ada" in ada.get("/alerts").text and ">Désacquitter</button>" in ada.get("/alerts").text
    assert lea.post("/alerts/ack", data={"csrf": tok, "key": "copy:nas1"}).status_code == 403
    ids = [str(n["id"]) for n in hist.notifications(10)]
    ada.post("/alerts/delete", data={"csrf": tok, "ids": ids[:2]})
    assert len(hist.notifications(10)) == 1
    ada.post("/alerts/clear", data={"csrf": tok, "key": "copy:nas1"})
    assert not hist.alerts_active()
    assert any(a["action"] == "web-alert-ack" for a in hist.audit_recent(20))


def test_vm_test_neutralize_and_switch_pages(web):
    from odooguard.testvm import kv_copies
    client, hist = web
    hist.kv_put(kv_copies("testvm"), {"ts": 1, "databases": [
        {"name": "LNHC_Prod_2025_copie_X", "kind": "copie (assistant)", "size": 1, "filestore": 1,
         "neutralized": True, "reversible": True, "closed": False},
        {"name": "BRUTE", "kind": "autre", "size": 1, "filestore": 1, "neutralized": False, "closed": False}],
        "orphans": []})
    ada, lea = client("ada"), client("lea")
    html = ada.get("/vm-test").text
    m = re.search(r'<form id="neut-db-2"[^>]*>(.*?)</form>', html, re.S)
    assert m and 'value="BRUTE"' in m.group(1) and 'id="neut-db-1"' not in html  # déjà neutralisée : pas de bouton
    assert "réversible" in html and "/vm-test/switch?vm=testvm&amp;db=LNHC_Prod_2025_copie_X" in html
    tok = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    r = ada.post("/vm-test/neutralize", data={"csrf": tok, "vm": "testvm", "db": "BRUTE"})
    job = hist.jobs_recent(1)[0]
    assert job["kind"] == "testvm-neutralize" and json.loads(job["params"])["db"] == "BRUTE"
    # bascule : admin seulement, confirmation par le nom de la base
    assert lea.get("/vm-test/switch?vm=testvm&db=LNHC_Prod_2025_copie_X").status_code == 403
    page_ = ada.get("/vm-test/switch?vm=testvm&db=LNHC_Prod_2025_copie_X").text
    assert 'value="LNHC_Prod_2025" checked' in page_ and "Arrêter Odoo sur server01" in page_
    bad = ada.post("/vm-test/switch", data={"csrf": tok, "vm": "testvm", "db": "LNHC_Prod_2025_copie_X",
                                             "confirm": "oui", "rename_to": "LNHC_Prod_2025", "stop_source": "1"})
    assert "saisir exactement le nom" in bad.text
    ada.post("/vm-test/switch", data={"csrf": tok, "vm": "testvm", "db": "LNHC_Prod_2025_copie_X",
                                      "confirm": "LNHC_Prod_2025_copie_X", "rename_to": "LNHC_Prod_2025",
                                      "stop_source": "1"})
    job = hist.jobs_recent(1)[0]
    p = json.loads(job["params"])
    assert job["kind"] == "testvm-switchover" and p["rename_to"] == "LNHC_Prod_2025" and p["stop_source"] is True
    # bandeau après la bascule, retiré par un admin
    hist.kv_put("switchover", {"active": True, "vm": "testvm", "vm_label": "VM de test", "host": "192.168.8.82",
                               "db": "LNHC_Prod_2025", "at": 1, "by": "ada", "source_host": "192.168.8.80",
                               "steps": ["Odoo arrêté sur 192.168.8.80"]})
    assert "Production basculée" in lea.get("/").text
    done = ada.get("/vm-test/switch/done").text
    assert "systemctl disable --now odoo" in done and "Odoo arrêté sur 192.168.8.80" in done
    ada.post("/vm-test/switch/clear", data={"csrf": tok})
    assert hist.kv_get("switchover")["active"] is False and "Production basculée" not in lea.get("/").text


def test_activite_page_filters_and_settings(web):
    from odooguard import odooevents as oe
    client, hist = web
    now = time.time()
    hist.odoo_events_add([
        {**oe._ev("invoice_reset", "LNHC_Prod_2025", now, record="INV/2026/0001 (facture client, Client A)",
                  detail="remise en brouillon", actor="compta"), "notified": "Comptabilité"},
        oe._ev("contract_wage", "LNHC_Prod_2025", now, record="CDI Ali", detail="Salaire : 80000 → 95000", actor="rh"),
        oe._ev("module_installed", "LNHC_Prod_2025", now - 10 * 86400, record="Site web (website)")])
    ada, lea = client("ada"), client("lea")
    html = lea.get("/activite").text
    assert "INV/2026/0001" in html and "CDI Ali" in html and "Site web" not in html  # 7 jours par défaut
    assert "Réglages et destinataires" not in html  # lecteur
    html = lea.get("/activite?family=rh&period=").text
    assert "CDI Ali" in html and "INV/2026/0001" not in html
    assert "Site web" in lea.get("/activite?period=&q=website").text
    assert lea.get("/activite/reglages").status_code == 403
    page_ = ada.get("/activite/reglages").text
    assert "Nouveau groupe" in page_ and 'value="contract_wage" checked' in page_
    tok = re.search(r'name="csrf" value="([^"]+)"', page_).group(1)
    bad = ada.post("/activite/groupe", data={"csrf": tok, "new": "1", "name": "rh", "label": "RH",
                                              "channels": "email", "emails": "pas-une-adresse"})
    assert "adresse e-mail invalide" in bad.text
    ada.post("/activite/groupe", data={"csrf": tok, "new": "1", "name": "rh", "label": "RH", "enabled": "1",
                                       "channels": ["email", "telegram"], "emails": "drh@lnhc.dz",
                                       "telegram_chat_ids": "-1001", "events": ["contract_wage", "payslip_deleted"]})
    job = hist.jobs_recent(1)[0]
    p = json.loads(job["params"])
    assert job["kind"] == "group-save" and p["events"] == ["contract_wage", "payslip_deleted"]
    assert p["channels"] == ["email", "telegram"]
    ada.post("/activite/reglages", data={"csrf": tok, "enabled": "1", "models": "hr.contract.line",
                                         "payment_min_amount": "10000", "events": ["invoice_reset"]})
    job = hist.jobs_recent(1)[0]
    assert job["kind"] == "odooevents-save" and json.loads(job["params"])["models"] == "hr.contract.line"


def test_odoo_events_and_group_settings_roundtrip(cfg):
    from odooguard import config as config_mod
    cfg.alerts.mail_to = ["admin@lnhc.dz"]
    res = settings.job_odoo_events_save(cfg, {"enabled": True, "models": "hr.contract.line", "notify_default": True,
                                              "payment_min_amount": "5 000", "events": ["invoice_reset", "x"]})
    fresh = config_mod.load(cfg.path)
    assert fresh.odoo_events.models == ["hr.contract.line"] and fresh.odoo_events.payment_min_amount == 5000
    assert fresh.odoo_events.events == ["invoice_reset"] and "activée" in res["message"]
    with pytest.raises(OdooGuardError, match="nom technique"):
        settings.validate_odoo_events({"models": "Contrat Ligne"})
    settings.job_group_save(fresh, {"name": "rh", "new": True, "label": "Ressources humaines", "channels": ["email"],
                                    "emails": "", "events": ["contract_wage"], "enabled": True})
    fresh = config_mod.load(cfg.path)
    g = fresh.odoo_events.groups["rh"]
    assert g.label == "Ressources humaines" and g.events == ["contract_wage"] and g.emails == []
    with pytest.raises(OdooGuardError, match="existe déjà"):
        settings.validate_group(fresh, {"name": "rh", "new": True, "channels": ["email"], "events": ["contract_wage"]})
    with pytest.raises(OdooGuardError, match="Telegram choisi sans conversation"):
        settings.validate_group(fresh, {"name": "x", "channels": ["telegram"], "events": ["contract_wage"]})
    settings.job_group_delete(fresh, {"name": "rh"})
    assert "rh" not in config_mod.load(cfg.path).odoo_events.groups


def test_documentation_pages(web):
    client, hist = web
    lea = client("ada")
    html = lea.get("/documentation").text
    assert 'href="/documentation/guide-utilisation"' in html and "restauration.pdf" in html
    doc = lea.get("/documentation/guide-utilisation")
    assert doc.status_code == 200 and "Groupes de destinataires" in doc.text and "doc-toc" in doc.text
    assert "<script" not in doc.text.split('class="card doc"')[1].split("</article>")[0]
    assert lea.get("/documentation/restauration.pdf").headers["content-type"] == "application/pdf"
    assert lea.get("/documentation/img/tableau-de-bord.png").status_code == 200
    assert lea.get("/documentation/..%2Fconf").status_code == 404
    assert lea.get("/documentation/img/..%2F..%2FREADME.md").status_code == 404


# ------------------------------------------------------------------ suppression d'une base inutile
def _drop_setup(monkeypatch, calls, backup_dbs=("LNHC_Prod_2025", "Copie")):
    from odooguard import pg
    gib = 1024 ** 3
    monkeypatch.setattr(pg.PgBackRest, "database_list", lambda self, label=None: list(backup_dbs))
    monkeypatch.setattr(pg.PgBackRest, "info", lambda self: type("I", (), {"last": lambda s: type(
        "B", (), {"label": "20261212-010000F", "stop": 1765500000})()})())
    def call_json(self, verb, *a, **k):
        calls.append((verb, a))
        if verb == "db-sizes":
            return {"total": 80 * gib, "databases": [{"name": "LNHC_Prod_2025", "bytes": 60 * gib},
                                                     {"name": "Copie", "bytes": 20 * gib}]}
        if verb == "db-drop-unused":
            return {"dropped": a[0], "filestore": True}
        return {}
    monkeypatch.setattr("odooguard.remote.Agent.call_json", call_json)


def test_drop_unused_page_and_job(web, cfg, monkeypatch):
    client, hist = web
    calls = []
    _drop_setup(monkeypatch, calls)
    ada = client("ada")
    html = ada.get("/bases").text
    assert "Bases inutiles sur server01" in html and 'value="Copie"' in html
    # la base suivie n'a pas de bouton Supprimer
    assert "Supprimer LNHC_Prod_2025" not in html and "Supprimer Copie" in html
    tok = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    bad = ada.post("/bases/supprimer", data={"csrf": tok, "db": "Copie", "confirm": "copie"})
    assert "il fallait retaper exactement" in bad.text and not hist.jobs_recent(1)
    followed = ada.post("/bases/supprimer", data={"csrf": tok, "db": "LNHC_Prod_2025", "confirm": "LNHC_Prod_2025"})
    assert "base suivie" in followed.text and not hist.jobs_recent(1)
    r = ada.post("/bases/supprimer", data={"csrf": tok, "db": "Copie", "confirm": "Copie"}, follow_redirects=False)
    assert r.status_code in (200, 303)
    job = hist.jobs_recent(1)[0]
    assert job["kind"] == "db-drop-unused" and json.loads(job["params"]) == {"db": "Copie", "confirm": "Copie"}
    from odooguard import dbadmin
    res = dbadmin.drop_unused(cfg, "Copie", "Copie")
    assert ("db-drop-unused", ("Copie",)) in calls
    assert "20.0 Gio" in res["message"] and "20261212-010000F" in res["message"]


def test_drop_unused_refusals(cfg, monkeypatch):
    from odooguard import dbadmin
    from odooguard.util import OdooGuardError
    calls = []
    _drop_setup(monkeypatch, calls, backup_dbs=("LNHC_Prod_2025",))
    with pytest.raises(OdooGuardError, match="retaper"):
        dbadmin.drop_unused(cfg, "Copie", "")
    with pytest.raises(OdooGuardError, match="dernière sauvegarde"):
        dbadmin.drop_unused(cfg, "Copie", "Copie")
    with pytest.raises(OdooGuardError, match="système"):
        dbadmin.drop_unused(cfg, "postgres", "postgres")
    cfg.databases = ["Copie"]
    with pytest.raises(OdooGuardError, match="base suivie"):
        dbadmin.drop_unused(cfg, "Copie", "Copie")
    assert not [c for c in calls if c[0] == "db-drop-unused"]


def test_drop_unused_reader_forbidden(web, monkeypatch):
    client, hist = web
    _drop_setup(monkeypatch, [])
    lea = client("lea")
    html = lea.get("/bases").text
    assert "Bases inutiles sur server01" in html and "Supprimer Copie" not in html
    tok = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    lea.post("/bases/supprimer", data={"csrf": tok, "db": "Copie", "confirm": "Copie"})
    assert not hist.jobs_recent(1)


def test_bases_list_follows_server(web, monkeypatch):
    """Une base supprimée du serveur ne figure plus dans la liste, même si la dernière
    sauvegarde la contient encore ; elle est signalée comme restaurable."""
    client, _ = web
    from odooguard import pg
    monkeypatch.setattr(pg.PgBackRest, "database_list",
                        lambda self, label=None: ["LNHC_Prod_2025", "Ancienne", "Copie"])
    gib = 1024 ** 3
    monkeypatch.setattr("odooguard.remote.Agent.call_json", lambda self, verb, *a, **k: {
        "total": 40 * gib, "databases": [{"name": "LNHC_Prod_2025", "bytes": 10 * gib},
                                         {"name": "Copie", "bytes": 27 * gib},
                                         {"name": "postgres", "bytes": 7 * 1024 ** 2}]})
    html = client("ada").get("/bases").text
    assert "Bases du serveur Odoo" in html
    assert 'value="Copie"' in html and 'value="Ancienne"' not in html and 'value="postgres"' not in html
    assert "encore dans la dernière sauvegarde" in html and ">Ancienne<" in html


def test_presence_widget(cfg, monkeypatch, web):
    """Utilisateurs connectés à Odoo : relevé de l'agent, pic du jour, carte du tableau de bord."""
    from odooguard import monitor
    client, hist = web
    now = time.time()
    pres = {"P": {"online": 2, "away": 1, "logins_24h": 6, "source": "module",
                  "users": [{"login": "admin", "name": "Administrateur", "status": "online", "ip": "192.168.8.10"},
                            {"login": "nadia", "name": "Nadia <RH>", "status": "online"},
                            {"login": "ali", "name": "Ali", "status": "away"}]},
            "Q": None}
    s = monitor.presence_summary(hist, pres, now)
    assert (s["connected"], s["online"], s["away"], s["logins_24h"], s["peak"]) == (3, 2, 1, 6, 3)
    assert s["databases"] == ["P"] and s["users"][0]["db"] == "P" and s["source"] == "module"
    assert monitor.presence_summary(hist, {"P": {"online": 1}}, now)["source"] == "bus"  # ancien agent
    assert monitor.presence_summary(hist, {"P": {"online": 1, "away": 0}}, now + 60)["peak"] == 3  # pic gardé
    assert monitor.presence_summary(hist, {}, now) == {}
    st = {"generated_at": now, "overall": "ok", "components": [], "rpo": {},
          "monitor": {"collected_at": now, "storage": [], "services": [], "failed_units": {}, "presence": s}}
    with open(cfg.status_file, "w", encoding="utf-8") as fh:
        json.dump(st, fh)
    html = client("lea").get("/partials/status").text
    assert "Utilisateurs connectés à Odoo" in html and "Nadia &lt;RH&gt;" in html
    assert 'class="presence-away"' in html and "2 en ligne · 1 absent" in html
    assert "admin · 192.168.8.10" in html and "sonde OdooGuard installée" in html
    st["monitor"]["presence"] = {}
    with open(cfg.status_file, "w", encoding="utf-8") as fh:
        json.dump(st, fh)
    assert "mise à jour de l'agent" in client("lea").get("/partials/status").text


def test_presence_every_minute(cfg, monkeypatch, web):
    """Relevé léger toutes les 30 s : verbe « presence », valeur la plus récente sur la carte."""
    from odooguard import remote
    client, hist = web
    calls = []

    def fake(self, verb, *args, **kw):
        calls.append((verb, args))
        return {"version": 1, "presence": {"P": {"source": "module", "online": 4, "away": 0, "logins_24h": 9,
                                                 "users": [{"login": "nadia", "name": "Nadia", "status": "online",
                                                            "ip": "10.1.2.3"}]}}}
    monkeypatch.setattr(remote.Agent, "call_json", fake)
    s = monitor.refresh_presence(cfg, hist)
    assert calls[0][0] == "presence" and list(calls[0][1]) == list(cfg.databases)
    assert s["connected"] == 4 and hist.kv_get(monitor.PRESENCE_KV)["connected"] == 4
    old = {**s, "connected": 1, "measured_at": s["measured_at"] - 240}
    assert monitor.live_presence(hist, old)["connected"] == 4         # relevé de la minute, plus récent
    newer = {**s, "connected": 2, "measured_at": s["measured_at"] + 10}
    assert monitor.live_presence(hist, newer)["connected"] == 2       # contrôle d'état plus récent
    st = {"generated_at": time.time(), "overall": "ok", "components": [], "rpo": {},
          "monitor": {"collected_at": time.time(), "storage": [], "services": [], "failed_units": {},
                      "presence": old}}
    with open(cfg.status_file, "w", encoding="utf-8") as fh:
        json.dump(st, fh)
    html = client("lea").get("/partials/status").text
    assert "nadia · 10.1.2.3" in html and "dans les 2 dernières minutes" in html and "toutes les 30 secondes" in html
    assert 'hx-get="/partials/presence" hx-trigger="every 30s"' in html
    card = client("lea").get("/partials/presence").text                # carte seule, rechargée à part
    assert card.lstrip().startswith("{#") is False and 'id="presence-card"' in card and "nadia · 10.1.2.3" in card
    assert 'id="status"' not in card
    # agent trop ancien : message clair, code 0 (le contrôle d'état prend le relais)
    monkeypatch.setattr(remote.Agent, "call_json",
                        lambda self, verb, *a, **k: (_ for _ in ()).throw(OdooGuardError("verbe inconnu : presence")))
    from odooguard import cli
    import types
    ctx = types.SimpleNamespace(cfg=cfg, history=hist, args=types.SimpleNamespace(json=False))
    assert cli.cmd_presence(ctx) == 0


def test_agent_presence_verb():
    text = open(AGENT, encoding="utf-8").read()
    assert "\npresence)\n" in text and 'presence_of_db "$db"' in text
    assert text.index("presence_of_db() {") < text.index('case "$verb" in')
    assert "interval '2 minutes'" in text                                  # sonde : fenêtre de 2 min
    assert "where name = 'odooguard_presence'" in text and text.count("'probe', :'probe'") == 2
    assert text.count("'files', :'files'") == 2 and 'odooguard_presence/__manifest__.py' in text
    timer = open(os.path.join(os.path.dirname(AGENT), "..", "deploy", "systemd", "odooguard-presence.timer")).read()
    assert "OnCalendar=*-*-* *:*:00/30" in timer
    inst = open(os.path.join(os.path.dirname(AGENT), "..", "install", "install-phase3.sh")).read()
    assert 'install -m 644 "$SRC/deploy/systemd/odooguard-presence.timer"' in inst
    assert "restart odooguard-presence.timer" in inst


def test_probe_module_watched(cfg, monkeypatch, web):
    """Le module odooguard_presence est surveillé : composant par base, badge sur la carte."""
    comps = monitor.probe_components({"P": {"probe": "installed"}, "Q": {"probe": "uninstalled"},
                                      "R": {"probe": "absent"}, "S": {"probe": "to install"},
                                      "T": {"online": 1}, "U": None})
    by = {c["name"]: c for c in comps}
    assert set(by) == {"surveillance:sonde:P", "surveillance:sonde:Q", "surveillance:sonde:R", "surveillance:sonde:S"}
    assert by["surveillance:sonde:P"]["level"] == "ok"
    assert by["surveillance:sonde:Q"]["level"] == "warning" and "Activer" in by["surveillance:sonde:Q"]["message"]
    assert "liste des applications" in by["surveillance:sonde:R"]["message"]
    assert "inachevée" in by["surveillance:sonde:S"]["message"] and "to install" in by["surveillance:sonde:S"]["message"]
    from odooguard import notify
    assert notify.category_of("surveillance:sonde:P") == "services"
    gone = monitor.probe_components({"P": {"probe": "installed", "files": "absent"}})[0]
    assert gone["level"] == "critical" and "fichiers supprimés" in gone["message"]
    assert monitor.probe_components({"P": {"probe": "installed", "files": "present"}})[0]["level"] == "ok"
    client, hist = web
    s = monitor.presence_summary(hist, {"P": {"online": 1, "away": 0, "source": "bus", "probe": "uninstalled",
                                              "users": []}}, time.time())
    assert s["probe"] == {"P": "uninstalled"}
    st = {"generated_at": time.time(), "overall": "ok", "components": [], "rpo": {},
          "monitor": {"collected_at": time.time(), "storage": [], "services": [], "failed_units": {}, "presence": s}}
    with open(cfg.status_file, "w", encoding="utf-8") as fh:
        json.dump(st, fh)
    html = client("lea").get("/partials/presence").text
    assert "Module odooguard_presence" in html and "badge-warning" in html and "présent, pas installé" in html
    s2 = monitor.presence_summary(hist, {"P": {"online": 0, "away": 0, "probe": "installed", "files": "absent"}},
                                  time.time())
    assert s2["probe"] == {"P": "files-missing"}
