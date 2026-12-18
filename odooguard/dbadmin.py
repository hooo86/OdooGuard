"""Bases du serveur Odoo : tailles et suppression des bases devenues inutiles.

pgBackRest sauvegarde toute l'instance PostgreSQL : les copies et bases d'essai oubliées
sur server01 alourdissent chaque sauvegarde complète. La suppression est réservée au rôle
admin, demande de retaper le nom exact et n'est possible que pour une base :
  - non suivie par OdooGuard (ni restaurée, ni testée, ni surveillée) ;
  - présente dans la dernière sauvegarde (elle reste donc restaurable tant que cette
    sauvegarde est conservée).
L'agent refuse en plus les bases système, le db_name d'odoo.conf et PROTECTED_DBS.
"""
from __future__ import annotations

import logging
import time

from odooguard.config import Config
from odooguard.restore import validate_db_name
from odooguard.util import OdooGuardError, fmt_size

log = logging.getLogger(__name__)

SYSTEM_DBS = ("postgres", "template0", "template1")


def sizes(cfg: Config) -> dict:
    """Taille de chaque base du serveur Odoo (verbe db-sizes) ; {"error"} si l'agent ne répond pas."""
    from odooguard.remote import Agent
    try:
        res = Agent(cfg.source).call_json("db-sizes", timeout=60)
        found = {d["name"]: int(d["bytes"]) for d in res.get("databases") or [] if d.get("name")}
        return {"sizes": found, "total": int(res.get("total") or 0)}
    except Exception as exc:  # noqa: BLE001
        return {"sizes": {}, "total": 0, "error": str(exc)[:200]}


def check_droppable(cfg: Config, name: str) -> None:
    """Refus côté OdooGuard (sans appel réseau)."""
    validate_db_name(name)
    if name in SYSTEM_DBS:
        raise OdooGuardError(f"{name} : base système, suppression refusée", "usage")
    if name in cfg.databases:
        raise OdooGuardError(f"{name} est une base suivie : la décocher d'abord dans les bases suivies", "usage")


def drop_unused(cfg: Config, name: str, confirm: str) -> dict:
    if (confirm or "").strip() != name:
        raise OdooGuardError(f"confirmation absente : retaper exactement « {name} »", "usage")
    check_droppable(cfg, name)
    from odooguard.pg import PgBackRest
    from odooguard.remote import Agent
    pgb = PgBackRest(cfg)
    last = pgb.info().last()
    if not last or name not in pgb.database_list(last.label):
        raise OdooGuardError(f"{name} ne figure pas dans la dernière sauvegarde : suppression refusée "
                             "(lancer d'abord une sauvegarde de la base)", "usage")
    size = sizes(cfg)["sizes"].get(name)
    res = Agent(cfg.source).call_json("db-drop-unused", name, timeout=1800)
    when = time.strftime("%d/%m/%Y %H:%M", time.localtime(last.stop))
    msg = (f"{name} supprimée du serveur Odoo" + (f" ({fmt_size(size)})" if size else "")
           + (" avec ses pièces jointes" if res.get("filestore") else "")
           + f" ; restaurable depuis la sauvegarde {last.label} du {when} tant qu'elle est conservée")
    log.info("%s", msg)
    return {"message": msg, "db": name, "bytes": size, "filestore": bool(res.get("filestore")),
            "backup": last.label}
