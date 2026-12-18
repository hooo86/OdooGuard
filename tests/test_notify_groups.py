"""Types de notification d'OdooGuard envoyés à des groupes de destinataires."""
import pytest

from odooguard import config as config_mod
from odooguard import notify, settings
from odooguard.util import OdooGuardError


def _groups(cfg):
    settings.write_section(cfg.path, "groupe:info", {"label": "Informatique", "emails": "it@lnhc.dz",
                                                       "channels": "email, telegram",
                                                       "telegram_chat_ids": "-1001", "enabled": "yes"})
    settings.write_section(cfg.path, "groupe:compta", {"label": "Comptabilité", "emails": "compta@lnhc.dz",
                                                         "channels": "email", "enabled": "yes"})
    return config_mod.load(cfg.path)


def test_save_groups_per_type_and_delete(cfg):
    c = _groups(cfg)
    p = {"min_level": "warning", "repeat_hours": "4", "routes_present": True,
         "route_echec_email": True, "groups_echec": ["info"], "groups_stockage": ["info", "compta"]}
    settings.job_notify_save(c, p)
    c = config_mod.load(cfg.path)
    assert c.alerts.route_groups == {"echec": ["info"], "stockage": ["info", "compta"]}
    with pytest.raises(OdooGuardError, match="inconnu"):
        settings.job_notify_save(c, {**p, "groups_echec": ["fantome"]})
    # Formulaire sans le tableau : réglage par type conservé
    settings.job_notify_save(c, {"min_level": "warning", "repeat_hours": "4"})
    c = config_mod.load(cfg.path)
    assert c.alerts.route_groups["stockage"] == ["info", "compta"]
    # Groupe supprimé : retiré des types
    settings.job_group_delete(c, {"name": "compta"})
    c = config_mod.load(cfg.path)
    assert c.alerts.route_groups == {"echec": ["info"], "stockage": ["info"]}


def test_dispatch_to_groups_without_duplicates(cfg, monkeypatch):
    c = _groups(cfg)
    c.alerts.channels = ["journal", "email"]
    c.alerts.mail_to = ["it@lnhc.dz"]  # même adresse que le groupe « info »
    c.alerts.route_groups = {"echec": ["info", "compta"]}
    sent = []

    class E(notify.Channel):
        name = "email"

        def send(self, level, title, body):
            sent.append(("email", tuple(self.to)))

    class T(notify.Channel):
        name = "telegram"

        def send(self, level, title, body):
            sent.append(("telegram", tuple(self.chats)))

    class J(notify.Channel):
        name = "journal"

        def send(self, level, title, body):
            pass
    monkeypatch.setitem(notify.CHANNELS, "email", E)
    monkeypatch.setitem(notify.CHANNELS, "telegram", T)
    monkeypatch.setitem(notify.CHANNELS, "journal", J)
    res = notify.dispatch(c, "critical", "sauvegarde en échec", "x", category="echec")
    assert sent == [("email", ("it@lnhc.dz",)), ("telegram", ("-1001",)), ("email", ("compta@lnhc.dz",))]
    assert res["email (Comptabilité)"] == "ok" and "telegram (Informatique)" in res
    # Autre type : pas de groupe
    sent.clear()
    notify.dispatch(c, "critical", "disque", "x", category="stockage")
    assert sent == [("email", ("it@lnhc.dz",))]
    # Sous le niveau minimal : groupes non plus
    sent.clear()
    c.alerts.min_level = "critical"
    notify.dispatch(c, "warning", "retard", "x", category="echec")
    assert sent == []


def test_group_form_sets_notify_types(cfg):
    c = _groups(cfg)
    base = {"name": "direction", "new": True, "label": "Direction", "emails": "dg@lnhc.dz",
            "channels": ["email"], "events": [], "enabled": True}
    with pytest.raises(OdooGuardError, match="au moins"):
        settings.job_group_save(c, {**base, "notify_types": []})
    with pytest.raises(OdooGuardError, match="inconnu"):
        settings.job_group_save(c, {**base, "notify_types": ["fantome"]})
    r = settings.job_group_save(c, {**base, "notify_types": ["test", "intrusion"]})
    assert "2 type(s) de notification" in r["message"]
    c = config_mod.load(cfg.path)
    assert c.alerts.route_groups == {"intrusion": ["direction"], "test": ["direction"]}
    assert c.odoo_events.groups["direction"].events == []
    # Modification : retiré de « test », ajouté à « echec » ; les autres groupes conservés
    c.alerts.route_groups["echec"] = ["info"]
    settings.set_option(cfg.path, "alerts", "groups_echec", "info")
    settings.job_group_save(c, {**base, "new": False, "notify_types": ["intrusion", "echec"]})
    c = config_mod.load(cfg.path)
    assert c.alerts.route_groups == {"echec": ["info", "direction"], "intrusion": ["direction"]}
