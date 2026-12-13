"""Connexions échouées sur 24 h (Odoo + tableau de bord OdooGuard) : type de notification « connexions »."""
import time

from odooguard import monitor, notify, settings
from odooguard.history import History


def _odoo_failures(hist, now, n, ip="6.6.6.6", age=3600):
    hist.security_add([{"ts": now - age - i, "kind": "login_failed", "db": "P", "login": f"u{i}", "ip": ip}
                       for i in range(n)])


def test_logins_component_counts_odoo_and_odooguard(cfg):
    hist = History(cfg.history_db)
    now = time.time()
    _odoo_failures(hist, now, 6)
    _odoo_failures(hist, now, 50, ip="9.9.9.9", age=2 * 86400)  # hors des 24 h
    for _ in range(4):
        hist.audit("web-login", "admin", "failed", {"ip": "10.0.0.5"})
    hist.audit("web-login", "ada", "success", {"ip": "10.0.0.6"})
    c = monitor.logins_component(cfg, hist, now)
    assert c["name"] == "connexions:24h" and c["level"] == "warning"
    assert c["failed_odoo"] == 6 and c["failed_web"] == 4
    assert "6.6.6.6 ×6" in c["message"] and "10.0.0.5 ×4" in c["message"] and "9.9.9.9" not in c["message"]
    cfg.monitoring.failed_logins_day = 11
    assert monitor.logins_component(cfg, hist, now)["level"] == "ok"


def test_logins_category_and_telegram(cfg, monkeypatch):
    assert notify.category_of("connexions:24h") == "connexions"
    assert "connexions" in notify.CATEGORY_TITLE
    sent = []
    for name, cls in notify.CHANNELS.items():
        monkeypatch.setattr(cls, "send", lambda self, lvl, title, body, n=name: sent.append((n, title)))
    cfg.alerts.channels = ["journal", "telegram"]
    st = {"overall": "warning", "rpo": {}, "components": [
        {"name": "connexions:24h", "level": "warning", "message": "12 connexion(s) échouée(s) en 24 h"}]}
    notify.Alerter(cfg, History(cfg.history_db)).process(st)
    assert any(n == "telegram" and "connexions échouées" in t for n, t in sent)


def test_logins_disabled_and_setting(cfg):
    cfg.monitoring.failed_logins_day = 0
    comps, _ = monitor.collect(cfg, History(cfg.history_db), query_source=False)
    assert not [c for c in comps if c["name"] == "connexions:24h"]
    base = {"disk_warn_pct": "80", "disk_crit_pct": "90", "services_local": "odooguard-web.service",
            "failed_logins_warn": "10", "failed_logins_window": "15", "keep_days": "180"}
    assert settings.validate_monitoring({**base, "failed_logins_day": "25"})["failed_logins_day"] == 25
    assert settings.validate_monitoring({**base, "failed_logins_day": "0"})["failed_logins_day"] == 0
