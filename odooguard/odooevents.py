"""Supervision de l'activité Odoo : ce qui se passe DANS Odoo et mérite d'être su.

Toutes les 5 minutes (avec la surveillance), l'agent de server01 relève en lecture
seule (``odoo-events``, script ``odooguard-odoo``) :

* l'état des modules (installation, désinstallation, mise à jour) ;
* les employés, les contrats (salaire de base, rubriques : tout champ du contrat) ;
* les bulletins de paie validés, les factures numérotées, les paiements validés ;
* les comptes bancaires (partenaires, employés, société) : ajout, changement de numéro,
  de titulaire ou de banque, suppression, et le compte de paie de chaque employé ;
* les modèles supplémentaires choisis dans les réglages (lignes de rubriques...).

Chaque relevé est comparé au précédent (gardé dans l'historique d'OdooGuard) : une
facture validée qui repasse en brouillon, un bulletin validé qui disparaît, un salaire
qui change... deviennent des événements, enregistrés (page « Activité Odoo ») puis
envoyés aux groupes de destinataires abonnés à ce type d'événement, sur leurs canaux.
Rien n'est modifié dans Odoo et aucun état n'est gardé sur server01.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import time

from odooguard.config import Config
from odooguard.util import OdooGuardError

log = logging.getLogger("odooguard")

# type -> (libellé, niveau, famille)
EVENTS: dict[str, tuple[str, str, str]] = {
    "module_installed": ("Module installé", "warning", "modules"),
    "module_uninstalled": ("Module désinstallé", "critical", "modules"),
    "module_upgraded": ("Module mis à jour", "info", "modules"),
    "employee_created": ("Employé ajouté", "info", "rh"),
    "employee_archived": ("Employé archivé", "warning", "rh"),
    "employee_reactivated": ("Employé réactivé", "info", "rh"),
    "employee_deleted": ("Employé supprimé", "critical", "rh"),
    "contract_created": ("Contrat créé", "info", "rh"),
    "contract_wage": ("Salaire de base modifié", "warning", "rh"),
    "contract_changed": ("Contrat modifié (rubriques, dates, état...)", "warning", "rh"),
    "contract_deleted": ("Contrat supprimé", "critical", "rh"),
    "payslip_reset": ("Bulletin de paie validé remis en brouillon ou annulé", "critical", "paie"),
    "payslip_deleted": ("Bulletin de paie validé supprimé", "critical", "paie"),
    "invoice_reset": ("Facture validée remise en brouillon ou annulée", "critical", "compta"),
    "invoice_modified": ("Facture validée modifiée (montant, client, date)", "critical", "compta"),
    "invoice_deleted": ("Facture numérotée supprimée", "critical", "compta"),
    "payment_received": ("Encaissement", "info", "compta"),
    "payment_sent": ("Décaissement", "info", "compta"),
    "payment_cancelled": ("Paiement validé annulé ou supprimé", "warning", "compta"),
    "bank_account_created": ("Compte bancaire ajouté", "warning", "banque"),
    "bank_account_changed": ("Compte bancaire modifié (numéro, titulaire, banque...)", "critical", "banque"),
    "bank_account_deleted": ("Compte bancaire supprimé", "warning", "banque"),
    "employee_bank_changed": ("Compte bancaire de paie d'un employé changé", "critical", "banque"),
    "record_created": ("Modèle surveillé : création", "info", "autres"),
    "record_changed": ("Modèle surveillé : modification", "warning", "autres"),
    "record_deleted": ("Modèle surveillé : suppression", "warning", "autres"),
}
FAMILIES = {"modules": "Modules", "rh": "Employés et contrats", "paie": "Paie",
            "compta": "Factures et paiements", "banque": "Comptes bancaires", "autres": "Modèles surveillés"}
LEVEL_RANK = {"info": 0, "warning": 1, "critical": 2}
# Module Odoo par défaut des modèles relevés (si la base ne l'indique pas)
DEFAULT_MODULES = {"account.move": "account", "account.payment": "account", "hr.payslip": "hr_payroll",
                   "hr.employee": "hr", "hr.contract": "hr_contract", "res.partner.bank": "account"}
KV_SINCE = "odoo_events_since"
NOISE = {"write_date", "write_uid", "create_date", "create_uid", "message_main_attachment_id", "_names",
         "__last_update", "activity_date_deadline", "message_needaction", "message_has_error"}
POSTED = {"posted"}
INVOICE_TYPES = {"out_invoice": "facture client", "out_refund": "avoir client", "in_invoice": "facture fournisseur",
                 "in_refund": "avoir fournisseur"}
# Suivi des modifications d'Odoo (valeurs affichées, selon la langue)
TRACK_POSTED = {"posted", "comptabilisé", "comptabilise", "validé", "valide"}
TRACK_UNPOSTED = {"draft", "brouillon", "cancel", "cancelled", "annulé", "annule"}


def kv_snap(db: str) -> str:
    return f"odoo_events:{db}"


def parse_ranges(text: str | None) -> set[str]:
    """"1-3,7" -> {"1", "2", "3", "7"} (identifiants en texte, comme les clés JSON)."""
    out: set[str] = set()
    for part in (text or "").split(","):
        if not part:
            continue
        a, _, b = part.partition("-")
        if b:
            out.update(str(i) for i in range(int(a), int(b) + 1))
        else:
            out.add(str(int(a)))
    return out


def _epoch(value, default: float) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value:
        try:
            return dt.datetime.fromisoformat(value[:26]).replace(tzinfo=dt.timezone.utc).timestamp()
        except ValueError:
            pass
    return default


def _money(v) -> str:
    try:
        return f"{float(v):,.2f}".replace(",", " ").replace(".", ",")
    except (TypeError, ValueError):
        return str(v)


def _plain(v) -> str:
    """Texte affichable : un champ traduisible d'Odoo 17 arrive en dictionnaire
    ({"fr_FR": ..., "en_US": ...}) ; None / False = vide."""
    if isinstance(v, dict):
        v = v.get("fr_FR") or v.get("en_US") or next(iter(v.values()), "")
    if v is None or v is False:
        return ""
    return str(v)


def _ev(kind: str, db: str, now: float, *, row: dict | None = None, model: str = "", res_id=None,
        record: str = "", detail: str = "", actor: str | None = None, ts: float | None = None) -> dict:
    label, level, family = EVENTS[kind]
    row = row or {}
    return {"ts": ts if ts is not None else _epoch(row.get("ts"), now), "db": db, "kind": kind, "family": family,
            "level": level, "model": model, "res_id": int(res_id) if str(res_id or "").isdigit() else None,
            "record": _plain(record)[:200],
            "actor": _plain(actor if actor is not None else row.get("by"))[:120] or None,
            "detail": _plain(detail)[:1000]}


# ------------------------------------------------------------------ comparaisons
def diff_modules(db, prev, cur, now) -> list[dict]:
    events = []
    for name, (state, ver, desc, written, by) in cur.items():
        old = prev.get(name)
        label = f"{desc or name} ({name})"
        ts = _epoch(written, now)
        if old is None:
            if state == "installed":
                events.append(_ev("module_installed", db, now, model="ir.module.module", record=label,
                                  detail=f"version {ver}", actor=by, ts=ts))
            continue
        ostate, over = old[0], old[1]
        if state == "installed" and ostate != "installed":
            events.append(_ev("module_installed", db, now, model="ir.module.module", record=label,
                              detail=f"version {ver}", actor=by, ts=ts))
        elif ostate == "installed" and state == "uninstalled":
            events.append(_ev("module_uninstalled", db, now, model="ir.module.module", record=label,
                              detail=f"version {over}", actor=by, ts=ts))
        elif state == ostate == "installed" and ver and over and ver != over:
            events.append(_ev("module_upgraded", db, now, model="ir.module.module", record=label,
                              detail=f"{over} → {ver}", actor=by, ts=ts))
    for name, old in prev.items():
        if name not in cur and old[0] == "installed":
            events.append(_ev("module_uninstalled", db, now, model="ir.module.module",
                              record=f"{old[2] or name} ({name})", detail="module retiré", actor="", ts=now))
            events[-1]["module"] = name
    for e in events:  # installation / désinstallation d'un module : rattachée à ce module
        if not e.get("module"):
            m = re.search(r"\(([\w.]+)\)$", e["record"])
            e["module"] = m.group(1) if m else ""
    return events


def _merge(prev: dict, cur: dict) -> tuple[dict, set[str], dict]:
    """(lignes connues, identifiants membres actuels, lignes modifiées depuis le relevé précédent)."""
    return prev.get("rows") or {}, parse_ranges(cur.get("ids")), cur.get("rows") or {}


def _new_rows(prev_rows: dict, ids: set[str], changed: dict) -> dict:
    return {i: changed.get(i) or prev_rows.get(i) or {} for i in ids}


def _inv_label(r: dict) -> str:
    kind = INVOICE_TYPES.get(r.get("type"), "pièce")
    return f"{r.get('name') or '?'} ({kind}, {r.get('partner') or 'sans partenaire'})"


def diff_invoices(db, prev, cur, now, tracked=None) -> list[dict]:
    prev_rows, ids, changed = _merge(prev, cur)
    events, seen = [], set()
    for i, p in prev_rows.items():
        r = changed.get(i)
        if r:
            if p.get("state") in POSTED and r.get("state") not in POSTED:
                what = "annulée" if r.get("state") == "cancel" else "remise en brouillon"
                events.append(_ev("invoice_reset", db, now, row=r, model="account.move", res_id=i,
                                  record=_inv_label(r), detail=f"{what} ; montant {_money(r.get('amount'))}"))
                seen.add(i)
            elif p.get("state") in POSTED and r.get("state") in POSTED:
                ch = []
                if str(p.get("amount")) != str(r.get("amount")):
                    ch.append(f"montant {_money(p.get('amount'))} → {_money(r.get('amount'))}")
                if p.get("partner") != r.get("partner"):
                    ch.append(f"partenaire {p.get('partner')} → {r.get('partner')}")
                if p.get("date") != r.get("date"):
                    ch.append(f"date {p.get('date')} → {r.get('date')}")
                if ch:
                    events.append(_ev("invoice_modified", db, now, row=r, model="account.move", res_id=i,
                                      record=_inv_label(r), detail=" ; ".join(ch)))
                    seen.add(i)
        elif i not in ids:
            events.append(_ev("invoice_deleted", db, now, model="account.move", res_id=i, record=_inv_label(p),
                              detail=f"état {p.get('state')}, montant {_money(p.get('amount'))} "
                                     "(constaté au relevé)", actor="", ts=now))
    # Remise en brouillon puis revalidation entre deux relevés : vue dans le suivi d'Odoo
    for t in tracked or []:
        i = str(t.get("id"))
        if i in seen:
            continue
        if str(t.get("old") or "").lower() in TRACK_POSTED and str(t.get("new") or "").lower() in TRACK_UNPOSTED:
            seen.add(i)
            label = f"{t.get('name') or '?'} ({t.get('partner') or 'sans partenaire'})"
            events.append(_ev("invoice_reset", db, now, model="account.move", res_id=i, record=label,
                              detail=f"{t.get('old')} → {t.get('new')} ; montant {_money(t.get('amount'))}",
                              actor=t.get("by"), ts=_epoch(t.get("ts"), now)))
    return events


def diff_payslips(db, prev, cur, now) -> list[dict]:
    prev_rows, ids, changed = _merge(prev, cur)
    events = []
    for i, p in prev_rows.items():
        label = f"{p.get('name') or '?'} - {p.get('employee') or '?'} ({p.get('from')} au {p.get('to')})"
        r = changed.get(i)
        if r and r.get("state") not in ("done", "paid"):
            events.append(_ev("payslip_reset", db, now, row=r, model="hr.payslip", res_id=i, record=label,
                              detail=f"état {p.get('state')} → {r.get('state')}"))
        elif not r and i not in ids:
            events.append(_ev("payslip_deleted", db, now, model="hr.payslip", res_id=i, record=label,
                              detail=f"état {p.get('state')} (constaté au relevé)", actor="", ts=now))
    return events


def diff_payments(db, prev, cur, now, min_amount: float = 0.0) -> list[dict]:
    prev_rows, ids, changed = _merge(prev, cur)
    events = []
    for i in sorted(ids - set(prev_rows), key=int):
        r = changed.get(i) or {}
        try:
            if float(r.get("amount") or 0) < min_amount:
                continue
        except (TypeError, ValueError):
            pass
        kind = "payment_received" if r.get("type") == "inbound" else "payment_sent"
        events.append(_ev(kind, db, now, row=r, model="account.payment", res_id=i,
                          record=f"{r.get('name') or '?'} - {r.get('partner') or 'sans partenaire'}",
                          detail=f"{_money(r.get('amount'))} {r.get('currency') or ''}"
                                 + (f", journal {r['journal']}" if r.get("journal") else "")))
    for i, p in prev_rows.items():
        if i not in ids:
            r = changed.get(i)
            events.append(_ev("payment_cancelled", db, now, row=r, model="account.payment", res_id=i,
                              record=f"{p.get('name') or '?'} - {p.get('partner') or 'sans partenaire'}",
                              detail=f"{_money(p.get('amount'))} {p.get('currency') or ''}, "
                                     + (f"état {r.get('state')}" if r else "supprimé (constaté au relevé)"),
                              actor=None if r else "", ts=None if r else now))
    return events


def diff_employees(db, prev, cur, now, banks: dict | None = None) -> list[dict]:
    prev_rows, ids, changed = _merge(prev, cur)
    events = []
    for i in sorted(ids - set(prev_rows), key=int):
        r = changed.get(i) or {}
        events.append(_ev("employee_created", db, now, row=r, model="hr.employee", res_id=i,
                          record=r.get("name") or "?", actor=r.get("created_by") or r.get("by"),
                          ts=_epoch(r.get("created"), now),
                          detail=", ".join(x for x in (r.get("job"), r.get("department")) if x)))
    for i, p in prev_rows.items():
        r = changed.get(i)
        if r and p.get("active") and not r.get("active"):
            events.append(_ev("employee_archived", db, now, row=r, model="hr.employee", res_id=i,
                              record=r.get("name") or "?"))
        elif r and not p.get("active") and r.get("active"):
            events.append(_ev("employee_reactivated", db, now, row=r, model="hr.employee", res_id=i,
                              record=r.get("name") or "?"))
        if r and p and "bank_id" in p and "bank_id" in r and p.get("bank_id") != r.get("bank_id"):
            events.append(_ev("employee_bank_changed", db, now, row=r, model="hr.employee", res_id=i,
                              record=r.get("name") or "?",
                              detail=f"{_bank_ref(banks, p.get('bank_id'))} → {_bank_ref(banks, r.get('bank_id'))}"))
        if not r and i not in ids:
            events.append(_ev("employee_deleted", db, now, model="hr.employee", res_id=i,
                              record=p.get("name") or "?", detail="constaté au relevé", actor="", ts=now))
    return events


def _masked(r: dict) -> str:
    return f"…{r.get('last4')}" if r.get("last4") else "vide"


def _bank_label(r: dict) -> str:
    return f"{_masked(r)} - {r.get('partner') or 'sans titulaire'}" + (f" ({r['bank']})" if r.get("bank") else "")


def _bank_ref(banks: dict | None, bid) -> str:
    if not bid:
        return "aucun compte"
    r = (banks or {}).get(str(bid))
    return _bank_label(r) if r else f"compte n° {bid}"


def diff_bank_accounts(db, prev, cur, now) -> list[dict]:
    """Comptes bancaires : le numéro n'est jamais relevé en clair (4 derniers caractères et
    empreinte), un changement de chiffre au milieu du numéro est donc vu aussi."""
    prev_rows, ids, changed = _merge(prev, cur)
    events = []
    for i in sorted(ids - set(prev_rows), key=int):
        r = changed.get(i) or {}
        events.append(_ev("bank_account_created", db, now, row=r, model="res.partner.bank", res_id=i,
                          record=_bank_label(r), actor=r.get("created_by") or r.get("by"),
                          ts=_epoch(r.get("created"), now),
                          detail="paiements sortants autorisés" if r.get("allow_out_payment") else ""))
    for i, p in prev_rows.items():
        r = changed.get(i)
        if r and p:
            ch = []
            if p.get("fp") != r.get("fp"):
                ch.append(f"numéro {_masked(p)} → {_masked(r)}")
            for key, label in (("partner", "partenaire"), ("holder", "titulaire"), ("bank", "banque")):
                if key in p and key in r and (p.get(key) or "") != (r.get(key) or ""):
                    ch.append(f"{label} {p.get(key) or 'vide'} → {r.get(key) or 'vide'}")
            if "active" in p and "active" in r and p.get("active") != r.get("active"):
                ch.append("réactivé" if r.get("active") else "archivé")
            if "allow_out_payment" in p and "allow_out_payment" in r and \
                    bool(p.get("allow_out_payment")) != bool(r.get("allow_out_payment")):
                ch.append("paiements sortants " + ("autorisés" if r.get("allow_out_payment") else "retirés"))
            if ch:
                events.append(_ev("bank_account_changed", db, now, row=r, model="res.partner.bank", res_id=i,
                                  record=_bank_label(r), detail=" ; ".join(ch)))
        elif not r and i not in ids:
            events.append(_ev("bank_account_deleted", db, now, model="res.partner.bank", res_id=i,
                              record=_bank_label(p), detail="constaté au relevé", actor="", ts=now))
    return events


def _value(row: dict, field: str) -> str:
    name = (row.get("_names") or {}).get(field)
    v = row.get(field)
    if name:
        return str(name)
    if isinstance(v, dict):  # champ traduisible
        return str(v.get("fr_FR") or v.get("en_US") or next(iter(v.values()), ""))
    if v is None or v is False:
        return "vide"
    return str(v)[:80]


def _record_label(model: str, row: dict, rid: str) -> str:
    own = next((_value(row, f) for f in ("name", "display_name", "code") if row.get(f)), "")
    # Ligne rattachée à un contrat (rubrique, variable, règle) : « contrat - ligne »
    parent = next((_value(row, f) for f in ("contract_id", "employee_id") if row.get(f)), "")
    if parent and own and parent != own:
        return f"{parent} - {own}"
    return own or parent or f"{model} #{rid}"


# Modèles du contrat qui ne sont pas des rubriques (types, historique)
NOT_RUBRIQUE = {"hr.contract.type", "hr.contract.types", "hr.contract.history"}


def is_rubrique(model: str) -> bool:
    """Lignes du contrat (rubriques, variables, règles de paie) : signalées comme
    modifications du contrat, pour le groupe qui suit les contrats."""
    return model.startswith("hr.contract.") and model not in NOT_RUBRIQUE


def diff_model(db, model, prev, cur, now) -> list[dict]:
    prev_rows, ids, changed = _merge(prev, cur)
    labels = {**(prev.get("labels") or {}), **(cur.get("labels") or {})}
    contract = model == "hr.contract"
    rub = is_rubrique(model)
    events = []
    for i in sorted(ids - set(prev_rows), key=int):
        r = changed.get(i) or {}
        detail = "" if contract else (f"ligne ajoutée ({model}) : " + " ; ".join(
            f"{labels.get(f) or f} = {_value(r, f)}" for f in sorted(r) if f not in NOISE and f != "id"
            and not f.startswith("message_") and r.get(f) not in (None, False, ""))[:600]) if rub else model
        events.append(_ev("contract_created" if contract else "contract_changed" if rub else "record_created", db, now,
                          model=model, res_id=i, record=_record_label(model, r, i),
                          actor=(r.get("_names") or {}).get("create_uid"), ts=_epoch(r.get("create_date"), now),
                          detail=detail))
    for i, p in prev_rows.items():
        r = changed.get(i)
        if r and p:
            fields = sorted(f for f in set(r) | set(p) if f not in NOISE and not f.startswith("message_")
                            and r.get(f) != p.get(f))
            if not fields:
                continue
            parts = [f"{labels.get(f) or f} : {_value(p, f)} → {_value(r, f)}" for f in fields[:12]]
            if len(fields) > 12:
                parts.append(f"et {len(fields) - 12} autre(s) champ(s)")
            kind = ("contract_wage" if "wage" in fields else "contract_changed") if contract else \
                "contract_changed" if rub else "record_changed"
            prefix = "" if contract else f"ligne modifiée ({model}) : " if rub else f"{model} : "
            events.append(_ev(kind, db, now, model=model, res_id=i, record=_record_label(model, r, i),
                              actor=(r.get("_names") or {}).get("write_uid"), ts=_epoch(r.get("write_date"), now),
                              detail=prefix + " ; ".join(parts)))
        elif not r and i not in ids:
            detail = ("" if contract else f"ligne supprimée ({model}), " if rub else f"{model}, ") + "constaté au relevé"
            events.append(_ev("contract_deleted" if contract else "contract_changed" if rub else "record_deleted", db,
                              now, model=model, res_id=i, record=_record_label(model, p, i), actor="", ts=now,
                              detail=detail))
    return events


def diff_db(cfg: Config, db: str, data: dict, prev: dict | None, now: float) -> tuple[list[dict], dict]:
    """Événements d'une base entre deux relevés, et nouvel état à garder."""
    prev = prev or {}
    snap = data.get("snap") or {}
    state: dict = {}
    events: list[dict] = []
    # Suivi d'Odoo relu sur la marge de recouvrement : chaque changement n'est signalé qu'une fois
    changes = snap.get("invoice_state_changes") or []
    keys = [f"{t.get('id')}:{t.get('ts')}" for t in changes]
    done = set(prev.get("_tracked") or [])
    tracked = [t for t, k in zip(changes, keys) if k not in done]
    state["_tracked"] = keys
    mods = snap.get("model_modules") if isinstance(snap.get("model_modules"), dict) else None
    state["model_modules"] = mods or prev.get("model_modules") or {}
    for key, cur in snap.items():
        if key in ("invoice_state_changes", "model_modules"):
            continue
        if key == "modules":
            if key in prev:
                events += diff_modules(db, prev[key], cur, now)
            state[key] = cur
            continue
        if not isinstance(cur, dict) or cur.get("error"):
            if key in prev:
                state[key] = prev[key]  # partie illisible ce coup-ci : état précédent conservé
            continue
        p = prev.get(key)
        ids = parse_ranges(cur.get("ids"))
        new = {"rows": _new_rows((p or {}).get("rows") or {}, ids, cur.get("rows") or {})}
        if cur.get("labels") or (p or {}).get("labels"):
            new["labels"] = cur.get("labels") or p.get("labels")
        state[key] = new
        if p is None or cur.get("truncated"):
            continue  # premier relevé (référence) ou relevé tronqué : pas d'événement
        if key == "invoices":
            events += diff_invoices(db, p, cur, now, tracked)
        elif key == "payslips":
            events += diff_payslips(db, p, cur, now)
        elif key == "payments":
            events += diff_payments(db, p, cur, now, cfg.odoo_events.payment_min_amount)
        elif key == "employees":
            banks = {**((prev.get("bank_accounts") or {}).get("rows") or {}),
                     **(((snap.get("bank_accounts") or {}) if isinstance(snap.get("bank_accounts"), dict)
                         else {}).get("rows") or {})}
            events += diff_employees(db, p, cur, now, banks)
        elif key == "bank_accounts":
            events += diff_bank_accounts(db, p, cur, now)
        elif key.startswith("model:"):
            events += diff_model(db, key[6:], p, cur, now)
    for e in events:
        if not e.get("module"):
            e["module"] = module_of(e.get("model") or "", state["model_modules"])
    events.sort(key=lambda e: e["ts"])
    return events, state


def module_of(model: str, model_modules: dict) -> str:
    """Module Odoo d'un modèle : celui indiqué par la base, sinon le préfixe du modèle
    (hr.contract.line -> hr_contract)."""
    if model_modules.get(model):
        return model_modules[model]
    if model in DEFAULT_MODULES:
        return DEFAULT_MODULES[model]
    parts = model.split(".")
    return "_".join(parts[:2]) if len(parts) > 2 else model.replace(".", "_")


def known_modules(history, databases: list[str]) -> dict[str, str]:
    """Modules Odoo proposés aux groupes : ceux des modèles relevés et ceux installés
    (nom technique -> libellé), d'après le dernier relevé de chaque base."""
    owners: set[str] = set(DEFAULT_MODULES.values())
    labels: dict[str, str] = {}
    installed: dict[str, str] = {}
    for db in databases:
        st = history.kv_get(kv_snap(db)) or {}
        owners.update(v for v in (st.get("model_modules") or {}).values() if v)
        for name, row in (st.get("modules") or {}).items():
            if row and row[0] == "installed":
                desc = row[2]
                if isinstance(desc, dict):
                    desc = desc.get("fr_FR") or desc.get("en_US") or ""
                installed[name] = desc or name
    for m in sorted(owners):
        labels[m] = installed.get(m, m)
    return labels


# ------------------------------------------------------------------ envoi
def route(cfg: Config, events: list[dict]) -> tuple[dict[str, list[dict]], list[dict]]:
    """(événements par groupe abonné, événements sans groupe) ; types non notifiés exclus."""
    oe = cfg.odoo_events
    wanted = [e for e in events if not oe.events or e["kind"] in oe.events]
    by_group: dict[str, list[dict]] = {}
    orphans = []
    for e in wanted:
        hit = False
        for g in oe.groups.values():
            subscribed = e["kind"] in g.events or (e.get("module") and e["module"] in g.modules)
            if g.enabled and subscribed and (not g.databases or e["db"] in g.databases):
                by_group.setdefault(g.name, []).append(e)
                hit = True
        if not hit:
            orphans.append(e)
    return by_group, orphans


def fmt_event(e: dict) -> str:
    when = dt.datetime.fromtimestamp(e["ts"]).strftime("%d/%m %H:%M")
    who = f" par {e['actor']}" if e.get("actor") else ""
    detail = f" - {e['detail']}" if e.get("detail") else ""
    mod = f", module {e['module']}" if e.get("module") else ""
    return f"- [{when}] {EVENTS[e['kind']][0]} : {e.get('record') or '?'} (base {e['db']}{mod}{who}){detail}"


def message(events: list[dict]) -> tuple[str, str, str]:
    level = max((e["level"] for e in events), key=lambda lv: LEVEL_RANK.get(lv, 0))
    kinds = {e["kind"] for e in events}
    first = EVENTS[events[0]["kind"]][0] if len(kinds) == 1 else "activité Odoo"
    title = f"{first} ({len(events)})" if len(events) > 1 else f"{first} : {events[0].get('record') or '?'}"
    body = "\n".join(fmt_event(e) for e in events[:60])
    if len(events) > 60:
        body += f"\n... et {len(events) - 60} autre(s)"
    return level, title, body + "\n\nDétail : tableau de bord, page « Activité Odoo »."


def notify_events(cfg: Config, history, events: list[dict]) -> None:
    from odooguard import notify
    by_group, orphans = route(cfg, events)
    for name, evs in by_group.items():
        g = cfg.odoo_events.groups[name]
        level, title, body = message(evs)
        notify.send_to(cfg, level, f"[{g.label}] {title}", body, channels=g.channels, emails=g.emails,
                       chat_ids=g.telegram_chat_ids, history=history, key=f"odoo-events:{name}")
        for e in evs:
            e["notified"] = ", ".join(x for x in (e.get("notified"), g.label) if x)
    if orphans and cfg.odoo_events.notify_default:
        level, title, body = message(orphans)
        notify.dispatch(cfg, "ok" if level == "info" else level, title, body, key="odoo-events",
                        history=history, category="metier")


def collect(cfg: Config, history, now: float | None = None, agent=None) -> dict:
    """Relevé de l'activité Odoo, comparaison, enregistrement et envoi. Retourne un résumé."""
    from odooguard.remote import Agent
    now = now or time.time()
    since = history.kv_get(KV_SINCE) or {}
    args = [f"{db}={since.get(db, '-')}" for db in cfg.databases]
    args += [f"--model={m}" for m in cfg.odoo_events.models]
    try:
        data = (agent or Agent(cfg.source)).call_json("odoo-events", *args, timeout=300)
    except OdooGuardError as exc:
        text = str(exc)
        if "verbe inconnu" in text or "odooguard-odoo absent" in text:
            raise OdooGuardError("agent de server01 trop ancien pour l'activité Odoo : relancer "
                                 "install/install-server01.sh sur server01", "command") from None
        raise
    all_events, errors = [], []
    for db, d in (data or {}).items():
        if not isinstance(d, dict) or db not in cfg.databases:
            continue
        if d.get("error"):
            errors.append(f"{db} : {d['error']}")
            continue
        try:
            events, state = diff_db(cfg, db, d, history.kv_get(kv_snap(db)), now)
        except Exception as exc:  # noqa: BLE001 - une base illisible n'empêche pas les autres
            log.exception("activité Odoo : comparaison impossible pour %s", db)
            errors.append(f"{db} : comparaison impossible ({type(exc).__name__} : {exc})")
            continue
        errors += [f"{db} : {e}" for e in d.get("errors") or []]
        history.kv_put(kv_snap(db), state)
        # Marge de 2 min : une transaction longue validée après le relevé reste vue au suivant
        since[db] = round(float(d.get("now") or now) - 120, 3)
        all_events += events
    history.kv_put(KV_SINCE, since)
    if all_events:
        try:
            notify_events(cfg, history, all_events)
        except Exception as exc:  # noqa: BLE001 - l'enregistrement passe avant l'envoi
            log.error("activité Odoo : envoi impossible : %s", exc)
        history.odoo_events_add(all_events)
    history.odoo_events_purge(now - cfg.monitoring.keep_days * 86400)
    return {"events": len(all_events), "errors": errors}
