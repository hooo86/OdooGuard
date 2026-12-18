"""Activité Odoo : comparaison des relevés, envoi aux groupes de destinataires."""

import pytest

from odooguard import odooevents as oe
from odooguard.config import RecipientGroup
from odooguard.history import History
from odooguard.util import OdooGuardError

NOW = 1_765_000_000.0


def snap(**parts):
    return {"now": NOW, "snap": parts, "errors": []}


def inv(state="posted", amount=1190, partner="Client A", name="INV/2026/0001", by="compta"):
    return {"name": name, "type": "out_invoice", "state": state, "amount": amount, "partner": partner,
            "date": "2026-11-02", "by": by, "ts": NOW - 60}


def test_parse_ranges():
    assert oe.parse_ranges("1-3,7,9-10") == {"1", "2", "3", "7", "9", "10"}
    assert oe.parse_ranges("") == set()


def test_first_snapshot_is_reference_only(cfg):
    events, state = oe.diff_db(cfg, "P", snap(invoices={"ids": "1", "rows": {"1": inv()}},
                                              modules={"base": ["installed", "1", "Base", NOW, "admin"]}), None, NOW)
    assert events == [] and state["invoices"]["rows"]["1"]["amount"] == 1190


def test_invoices_reset_modified_deleted(cfg):
    prev = {"invoices": {"rows": {"1": inv(), "2": inv(name="INV/2", amount=500), "3": inv(name="INV/3")}}}
    cur = snap(invoices={"ids": "1-2", "rows": {"1": inv(state="draft"), "2": inv(name="INV/2", amount=650)}})
    events, state = oe.diff_db(cfg, "P", cur, prev, NOW)
    kinds = {e["kind"]: e for e in events}
    assert set(kinds) == {"invoice_reset", "invoice_modified", "invoice_deleted"}
    assert "remise en brouillon" in kinds["invoice_reset"]["detail"] and kinds["invoice_reset"]["actor"] == "compta"
    assert "500,00 → 650,00" in kinds["invoice_modified"]["detail"]
    assert kinds["invoice_deleted"]["record"].startswith("INV/3") and kinds["invoice_deleted"]["level"] == "critical"
    assert set(state["invoices"]["rows"]) == {"1", "2"}
    # relevé suivant identique (marge de recouvrement) : aucun doublon
    events, _ = oe.diff_db(cfg, "P", cur, state, NOW + 300)
    assert events == []


def test_invoice_reset_seen_only_in_tracking_reported_once(cfg):
    prev = {"invoices": {"rows": {"1": inv()}}}
    change = {"id": 1, "ts": NOW - 30, "by": "compta", "old": "Comptabilisé", "new": "Brouillon",
              "name": "INV/2026/0001", "partner": "Client A", "amount": 1190}
    cur = snap(invoices={"ids": "1", "rows": {"1": inv()}}, invoice_state_changes=[change])
    events, state = oe.diff_db(cfg, "P", cur, prev, NOW)
    assert [e["kind"] for e in events] == ["invoice_reset"]  # revalidée depuis : vue dans le suivi
    events, _ = oe.diff_db(cfg, "P", cur, state, NOW + 300)
    assert events == []


def test_payslips_payments_employees(cfg):
    slip = {"name": "SLIP/1", "state": "done", "employee": "Ali", "from": "2026-11-01", "to": "2026-11-30"}
    pay = {"name": "BNK/1", "state": "posted", "amount": 300, "type": "inbound", "partner": "Client A",
           "currency": "DZD", "journal": "Banque", "by": "compta"}
    prev = {"payslips": {"rows": {"1": slip, "2": {**slip, "name": "SLIP/2", "employee": "Nadia"}}},
            "payments": {"rows": {"1": pay}},
            "employees": {"rows": {"1": {"name": "Ali", "active": True}, "2": {"name": "Nadia", "active": True}}}}
    cfg.odoo_events.payment_min_amount = 100
    cur = snap(
        payslips={"ids": "2", "rows": {"2": {**slip, "name": "SLIP/2", "state": "draft", "by": "rh"}}},
        payments={"ids": "2-3", "rows": {"1": {**pay, "state": "cancel"}, "2": {**pay, "name": "BNK/2", "amount": 5000},
                                         "3": {**pay, "name": "BNK/3", "amount": 50}}},
        employees={"ids": "1-3", "rows": {"2": {"name": "Nadia", "active": False, "by": "rh"},
                                          "3": {"name": "Karim", "active": True, "created_by": "rh",
                                                "created": NOW - 10, "department": "Laboratoire"}}})
    events, _ = oe.diff_db(cfg, "P", cur, prev, NOW)
    got = sorted((e["kind"], e["record"]) for e in events)
    assert ("payslip_deleted", "SLIP/1 - Ali (2026-11-01 au 2026-11-30)") in got
    assert ("payslip_reset", "SLIP/2 - Nadia (2026-11-01 au 2026-11-30)") in got
    assert ("payment_received", "BNK/2 - Client A") in got and not any("BNK/3" in r for _, r in got)  # < minimum
    assert ("payment_cancelled", "BNK/1 - Client A") in got
    assert ("employee_archived", "Nadia") in got and ("employee_created", "Karim") in got


def test_contract_wage_and_custom_model(cfg):
    row = {"name": "CDI Ali", "wage": 80000, "state": "open", "employee_id": 1,
           "_names": {"employee_id": "Ali", "write_uid": "rh"}, "write_date": "2026-12-01T10:00:00"}
    line = {"name": "Prime de panier", "amount": 1500, "contract_id": 1, "_names": {"contract_id": "CDI Ali"}}
    prev = {"model:hr.contract": {"rows": {"1": row}, "labels": {"wage": "Salaire", "state": "État"}},
            "model:hr.contract.line": {"rows": {"5": line, "7": {**line, "name": "Prime de transport"}}},
            "model:fleet.vehicle": {"rows": {"1": {"name": "Ambulance 1", "state": "ok"}}}}
    cur = snap(**{"model:hr.contract": {"ids": "1", "rows": {"1": {**row, "wage": 95000,
                                                                   "write_date": "2026-12-09T08:00:00"}}},
                  "model:hr.contract.line": {"ids": "5-6", "rows": {
                      "5": {**line, "amount": 2000, "_names": {"contract_id": "CDI Ali", "write_uid": "rh"}},
                      "6": {"name": "Prime de nuit", "amount": 900, "contract_id": 1,
                            "_names": {"contract_id": "CDI Ali", "create_uid": "rh"}}},
                      "labels": {"amount": "Montant"}},
                  "model:fleet.vehicle": {"ids": "1-2", "rows": {"1": {"name": "Ambulance 1", "state": "panne"},
                                                                 "2": {"name": "Ambulance 2"}}}})
    events, _ = oe.diff_db(cfg, "P", cur, prev, NOW)
    wage = next(e for e in events if e["kind"] == "contract_wage")
    assert wage["detail"] == "Salaire : 80000 → 95000" and wage["actor"] == "rh" and wage["record"] == "Ali - CDI Ali"
    # Rubriques (hr.contract.line) : signalées comme modifications du contrat
    rub = {e["record"]: e for e in events if e["model"] == "hr.contract.line"}
    assert {e["kind"] for e in rub.values()} == {"contract_changed"}
    assert rub["CDI Ali - Prime de panier"]["detail"] == "ligne modifiée (hr.contract.line) : Montant : 1500 → 2000"
    assert rub["CDI Ali - Prime de nuit"]["detail"].startswith("ligne ajoutée (hr.contract.line) : Montant = 900")
    assert "ligne supprimée" in rub["CDI Ali - Prime de transport"]["detail"]
    other = {e["kind"] for e in events if e["model"] == "fleet.vehicle"}
    assert other == {"record_changed", "record_created"}
    assert oe.is_rubrique("hr.contract.regle") and not oe.is_rubrique("hr.contract.type")


def test_modules(cfg):
    prev = {"modules": {"base": ["installed", "17.0.1", "Base", NOW, "admin"],
                        "website": ["uninstalled", "", "Site web", NOW, "admin"],
                        "lnhc_paie": ["installed", "17.0.1.0", "Paie LNHC", NOW, "admin"]}}
    cur = snap(modules={"base": ["installed", "17.0.2", "Base", NOW, "admin"],
                        "website": ["installed", "17.0.1", "Site web", NOW, "admin"],
                        "lnhc_paie": ["uninstalled", "", "Paie LNHC", NOW, "admin"]})
    events, _ = oe.diff_db(cfg, "P", cur, prev, NOW)
    assert sorted(e["kind"] for e in events) == ["module_installed", "module_uninstalled", "module_upgraded"]


def test_route_and_notify_by_group(cfg, monkeypatch):
    cfg.odoo_events.groups = {
        "rh": RecipientGroup("rh", "RH", emails=["rh@lnhc.dz"], channels=["email"],
                             events=["contract_wage", "payslip_deleted"]),
        "compta": RecipientGroup("compta", "Comptabilité", telegram_chat_ids=["-100"], channels=["telegram"],
                                 events=["invoice_reset"], databases=["AUTRE"]),
    }
    events = [oe._ev("contract_wage", "P", NOW, record="CDI Ali", detail="Salaire : 1 → 2", actor="rh"),
              oe._ev("invoice_reset", "P", NOW, record="INV/1"),  # base hors du groupe compta
              oe._ev("module_installed", "P", NOW, record="website")]
    by, orphans = oe.route(cfg, events)
    assert list(by) == ["rh"] and [e["kind"] for e in orphans] == ["invoice_reset", "module_installed"]
    cfg.odoo_events.events = ["contract_wage"]  # seuls ces types sont notifiés
    by, orphans = oe.route(cfg, events)
    assert list(by) == ["rh"] and orphans == []
    cfg.odoo_events.events = []
    sent = []
    from odooguard import notify
    monkeypatch.setattr(notify, "send_to", lambda c, lv, t, b, **k: sent.append(("group", lv, t, k)))
    monkeypatch.setattr(notify, "dispatch", lambda c, lv, t, b, **k: sent.append(("default", lv, t, k)))
    oe.notify_events(cfg, History(cfg.history_db), events)
    grp = next(s for s in sent if s[0] == "group")
    assert grp[2].startswith("[RH] Salaire de base modifié") and grp[3]["emails"] == ["rh@lnhc.dz"]
    assert grp[3]["channels"] == ["email"] and events[0]["notified"] == "RH"
    dflt = next(s for s in sent if s[0] == "default")
    assert dflt[1] == "critical" and dflt[3]["category"] == "metier"


def test_send_to_uses_group_recipients(cfg, monkeypatch):
    from odooguard import notify
    seen = {}

    class FakeEmail(notify.Channel):
        name = "email"

        def send(self, level, title, body):
            seen["to"] = self.to

    monkeypatch.setitem(notify.CHANNELS, "email", FakeEmail)
    monkeypatch.setitem(notify.CHANNELS, "journal", type("J", (notify.Channel,), {"send": lambda *a: None}))
    res = notify.send_to(cfg, "info", "t", "b", channels=["email"], emails=["paie@lnhc.dz"])
    assert res == {"journal": "ok", "email": "ok"} and seen["to"] == ["paie@lnhc.dz"]


def test_collect_end_to_end(cfg, monkeypatch):
    h = History(cfg.history_db)
    db = cfg.databases[0]
    replies = [
        {db: snap(invoices={"ids": "1", "rows": {"1": inv()}})},
        {db: snap(invoices={"ids": "1", "rows": {"1": inv(state="draft")}})},
    ]
    calls = []

    class FakeAgent:
        def call_json(self, verb, *args, **k):
            calls.append((verb, args))
            return replies[len(calls) - 1]
    monkeypatch.setattr("odooguard.notify.dispatch", lambda *a, **k: {})
    assert oe.collect(cfg, h, NOW, agent=FakeAgent()) == {"events": 0, "errors": []}
    assert calls[0][1][0] == f"{db}=-"
    res = oe.collect(cfg, h, NOW + 300, agent=FakeAgent())
    assert res["events"] == 1 and calls[1][1][0] == f"{db}={NOW - 120}"
    rows, total = h.odoo_events_search(0)
    assert total == 1 and rows[0]["kind"] == "invoice_reset"


def test_collect_old_agent(cfg):
    from odooguard.util import CommandError

    class Old:
        def call_json(self, *a, **k):
            raise CommandError(["ssh"], 1, "odooguard-agent: verbe inconnu : odoo-events")
    with pytest.raises(Exception, match="install-server01.sh"):
        oe.collect(cfg, History(cfg.history_db), NOW, agent=Old())


def test_translated_values_do_not_break_events():
    """Odoo 17 : champ traduisible = dictionnaire ; ne doit pas faire échouer le relevé."""
    e = oe._ev("module_installed", "P", NOW, record={"fr_FR": "Paie", "en_US": "Payroll"},
               detail={"en_US": "x"}, actor={"en_US": "admin"})
    assert e["record"] == "Paie" and e["detail"] == "x" and e["actor"] == "admin"
    assert oe._ev("module_installed", "P", NOW, record=None)["record"] == ""


def test_events_carry_odoo_module_and_route_by_module(cfg):
    prev = {"modules": {"hr_payroll": ["uninstalled", "", "Paie", None, None]},
            "model_modules": {"hr.contract.line": "lnhc_paie"}}
    data = {"snap": {"modules": {"hr_payroll": ["installed", "17.0.1", {"fr_FR": "Paie"}, None, "admin"]}}}
    events, state = oe.diff_db(cfg, "P", data, prev, NOW)
    assert events[0]["kind"] == "module_installed" and events[0]["module"] == "hr_payroll"
    assert state["model_modules"] == {"hr.contract.line": "lnhc_paie"}  # gardé d'un relevé à l'autre
    assert oe.module_of("hr.contract.line", state["model_modules"]) == "lnhc_paie"
    assert oe.module_of("hr.payslip", {}) == "hr_payroll" and oe.module_of("hr.contract.var", {}) == "hr_contract"
    cfg.odoo_events.groups = {
        "paie": RecipientGroup("paie", "Paie", channels=["email"], modules=["hr_payroll", "lnhc_paie"]),
        "compta": RecipientGroup("compta", "Comptabilité", channels=["email"], modules=["account"]),
    }
    evs = [{**oe._ev("payslip_deleted", "P", NOW, model="hr.payslip"), "module": "hr_payroll"},
           {**oe._ev("contract_changed", "P", NOW, model="hr.contract.line"), "module": "lnhc_paie"},
           {**oe._ev("invoice_reset", "P", NOW, model="account.move"), "module": "account"},
           {**oe._ev("employee_created", "P", NOW, model="hr.employee"), "module": "hr"}]
    by, orphans = oe.route(cfg, evs)
    assert [e["kind"] for e in by["paie"]] == ["payslip_deleted", "contract_changed"]
    assert [e["kind"] for e in by["compta"]] == ["invoice_reset"]
    assert [e["kind"] for e in orphans] == ["employee_created"]


def test_group_modules_validation(cfg):
    from odooguard import settings
    base = {"name": "paie", "new": True, "label": "Paie", "channels": ["email"], "enabled": True}
    cfg.alerts.mail_to = ["it@lnhc.dz"]
    v = settings.validate_group(cfg, {**base, "modules": ["hr_payroll"], "modules_extra": "lnhc_paie, hr_payroll"})
    assert v["modules"] == ["hr_payroll", "lnhc_paie"]
    with pytest.raises(OdooGuardError, match="module"):
        settings.validate_group(cfg, {**base, "modules_extra": "Bad Name"})


def bank(last4="7890", fp="a1", partner="Fournisseur B", **kw):
    return {"last4": last4, "fp": fp, "partner": partner, "holder": None, "bank": "BEA", "active": True,
            "allow_out_payment": False, "by": "compta", "ts": NOW - 60, **kw}


def test_bank_accounts(cfg):
    prev = {"bank_accounts": {"rows": {"1": bank(), "2": bank(last4="1111", fp="b2")}},
            "employees": {"rows": {"1": {"name": "Ali", "active": True}}}}        # relevé d'avant la mise à jour
    cur = snap(bank_accounts={"ids": "1-2", "rows": {
                   "1": bank(holder="SARL X", allow_out_payment=True),
                   "2": bank(last4="1111", fp="b2", active=False)}},
               employees={"ids": "1", "rows": {"1": {"name": "Ali", "active": True, "bank_id": 2}}})
    events, state = oe.diff_db(cfg, "P", cur, prev, NOW)
    got = {e["res_id"]: e for e in events}
    assert set(got) == {1, 2} and all(e["kind"] == "bank_account_changed" for e in events)  # pas de faux « employé »
    assert got[1]["detail"] == "titulaire vide → SARL X ; paiements sortants autorisés"
    assert got[2]["detail"] == "archivé" and got[1]["record"] == "…7890 - Fournisseur B (BEA)"
    assert oe.FAMILIES[oe.EVENTS["bank_account_changed"][2]] == "Comptes bancaires"
    assert {e["module"] for e in events} == {"account"}
    # numéro modifié, compte de paie changé ; relevé suivant identique : aucun doublon
    cur = snap(bank_accounts={"ids": "1-2", "rows": {"1": bank(fp="zz", holder="SARL X", allow_out_payment=True)}},
               employees={"ids": "1", "rows": {"1": {"name": "Ali", "active": True, "bank_id": 1, "by": "rh"}}})
    events, state = oe.diff_db(cfg, "P", cur, state, NOW + 300)
    got = {e["kind"]: e for e in events}
    assert got["bank_account_changed"]["detail"] == "numéro …7890 → …7890"
    assert got["employee_bank_changed"]["detail"] == "…1111 - Fournisseur B (BEA) → …7890 - Fournisseur B (BEA)"
    assert got["employee_bank_changed"]["level"] == "critical"
    assert oe.diff_db(cfg, "P", cur, state, NOW + 600)[0] == []


def test_bank_accounts_first_snapshot_is_reference(cfg):
    events, state = oe.diff_db(cfg, "P", snap(bank_accounts={"ids": "1", "rows": {"1": bank()}}), {}, NOW)
    assert events == [] and state["bank_accounts"]["rows"]["1"]["last4"] == "7890"
