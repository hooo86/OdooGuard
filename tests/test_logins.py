"""Connexions échouées sur 24 h par adresse IP (Odoo + tableau de bord OdooGuard) : type « connexions »."""
import time

from odooguard import monitor, notify, settings
from odooguard.history import History


def _odoo_failures(hist, now, n, ip="6.6.6.6", age=3600):
    hist.security_add([{"ts": now - age - i, "kind": "login_failed", "db": "P", "login": f"u{i}", "ip": ip}
                       for i in range(n)])


def test_logins_one_alert_per_ip(cfg):
    """Seuil par adresse IP : seules les adresses fautives sont signalées, chacune à part."""
    hist = History(cfg.history_db)
    now = time.time()
    _odoo_failures(hist, now, 8)                                      # 6.6.6.6 : 8 sur Odoo
    _odoo_failures(hist, now, 3, ip="7.7.7.7")                        # sous le seuil
    _odoo_failures(hist, now, 50, ip="9.9.9.9", age=2 * 86400)        # hors des 24 h
    for _ in range(4):
        hist.audit("web-login", "admin", "failed", {"ip": "6.6.6.6"})  # + 4 sur OdooGuard
    for _ in range(9):
        hist.audit("web-login", "root", "blocked", {"ip": "10.0.0.5"})
    hist.audit("web-login", "ada", "success", {"ip": "10.0.0.6"})
    cfg.monitoring.failed_logins_day = 9
    comps = {c["name"]: c for c in monitor.logins_components(cfg, hist, now)}
    assert set(comps) == {"connexions:ip:6.6.6.6", "connexions:ip:10.0.0.5"}
    c = comps["connexions:ip:6.6.6.6"]
    assert c["level"] == "warning" and (c["failed_odoo"], c["failed_web"]) == (8, 4)
    assert c["message"].startswith("6.6.6.6 : 12 connexion(s) échouée(s) en 24 h (Odoo 8, OdooGuard 4 ; seuil 9")
    assert "admin (OdooGuard) ×4" in c["message"] and "u0 ×1" in c["message"]
    for other in ("7.7.7.7", "9.9.9.9", "10.0.0.5"):
        assert other not in c["message"]                              # seulement l'adresse en cause
    assert "root (OdooGuard) ×9" in comps["connexions:ip:10.0.0.5"]["message"]
    # Alerte enregistrée puis adresse repassée sous le seuil : composant « ok » (résolution)
    hist.alert_put("connexions:ip:6.6.6.6", level="warning", message="x", sent_count=1)
    cfg.monitoring.failed_logins_day = 13
    comps = {c["name"]: c for c in monitor.logins_components(cfg, hist, now)}
    assert comps == {"connexions:ip:6.6.6.6": comps["connexions:ip:6.6.6.6"]}
    assert comps["connexions:ip:6.6.6.6"]["level"] == "ok"


def test_old_global_alert_closed(cfg):
    hist = History(cfg.history_db)
    hist.alert_put("connexions:24h", level="warning", message="x", sent_count=1)
    comps = monitor.logins_components(cfg, hist, time.time())
    assert [(c["name"], c["level"]) for c in comps] == [("connexions:24h", "ok")]


def test_logins_category_and_telegram(cfg, monkeypatch):
    assert notify.category_of("connexions:ip:6.6.6.6") == "connexions"
    assert "connexions" in notify.CATEGORY_TITLE
    sent = []
    for name, cls in notify.CHANNELS.items():
        monkeypatch.setattr(cls, "send", lambda self, lvl, title, body, n=name: sent.append((n, title)))
    cfg.alerts.channels = ["journal", "telegram"]
    st = {"overall": "warning", "rpo": {}, "components": [
        {"name": "connexions:ip:6.6.6.6", "level": "warning", "message": "6.6.6.6 : 12 connexion(s) échouée(s)"}]}
    notify.Alerter(cfg, History(cfg.history_db)).process(st)
    assert any(n == "telegram" and "connexions échouées répétées depuis 6.6.6.6" in t for n, t in sent)


def test_logins_disabled_and_setting(cfg):
    cfg.monitoring.failed_logins_day = 0
    comps, _ = monitor.collect(cfg, History(cfg.history_db), query_source=False)
    assert not [c for c in comps if c["name"].startswith("connexions:")]
    base = {"disk_warn_pct": "80", "disk_crit_pct": "90", "services_local": "odooguard-web.service",
            "failed_logins_warn": "10", "failed_logins_window": "15", "keep_days": "180"}
    assert settings.validate_monitoring({**base, "failed_logins_day": "25"})["failed_logins_day"] == 25
    assert settings.validate_monitoring({**base, "failed_logins_day": "0"})["failed_logins_day"] == 0


def test_one_message_per_ip(cfg, monkeypatch):
    """Deux adresses fautives : deux messages, chacun ne cite que son adresse."""
    sent = []
    for name, cls in notify.CHANNELS.items():
        monkeypatch.setattr(cls, "send", lambda self, lvl, title, body, n=name: sent.append((n, title, body)))
    cfg.alerts.channels = ["telegram"]
    hist = History(cfg.history_db)
    st = {"overall": "warning", "rpo": {}, "components": [
        {"name": "connexions:ip:6.6.6.6", "level": "warning", "message": "6.6.6.6 : 12 connexion(s) échouée(s)"},
        {"name": "connexions:ip:10.0.0.5", "level": "warning", "message": "10.0.0.5 : 30 connexion(s) échouée(s)"}]}
    notify.Alerter(cfg, hist).process(st)
    tg = [(t, b) for n, t, b in sent if n == "telegram"]
    assert len(tg) == 2
    for ip, other in (("6.6.6.6", "10.0.0.5"), ("10.0.0.5", "6.6.6.6")):
        t, b = next(x for x in tg if ip in x[0])
        assert t.endswith(f"connexions échouées répétées depuis {ip} (24 h)") and other not in b
    # résolution d'une seule adresse : un message « retour sous le seuil » pour elle seule
    sent.clear()
    st["components"][0]["level"] = "ok"
    notify.Alerter(cfg, hist, now=time.time() + 60).process(st)
    tg = [t for n, t, b in sent if n == "telegram"]
    assert len(tg) == 1 and "6.6.6.6 : retour sous le seuil" in tg[0]
