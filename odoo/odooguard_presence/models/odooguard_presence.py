# -*- coding: utf-8 -*-
"""Présence des utilisateurs internes, lue par l'agent OdooGuard (en SQL, lecture seule)."""
import logging
import time

from odoo import fields, models

_logger = logging.getLogger(__name__)

THROTTLE = 30  # secondes entre deux écritures pour un même utilisateur, par processus
_last_write = {}  # (base, uid, source) -> instant de la dernière écriture (propre au processus)

_SQL_HTTP = """
INSERT INTO odooguard_presence (user_id, last_http, last_activity, ip, user_agent)
VALUES (%s, now() at time zone 'utc', now() at time zone 'utc', %s, %s)
ON CONFLICT (user_id) DO UPDATE
   SET last_http = EXCLUDED.last_http, last_activity = EXCLUDED.last_activity,
       ip = COALESCE(EXCLUDED.ip, odooguard_presence.ip),
       user_agent = COALESCE(EXCLUDED.user_agent, odooguard_presence.user_agent)
"""

_SQL_WS = """
INSERT INTO odooguard_presence (user_id, last_ws, last_activity)
VALUES (%s, now() at time zone 'utc', (now() at time zone 'utc') - make_interval(secs => %s))
ON CONFLICT (user_id) DO UPDATE
   SET last_ws = EXCLUDED.last_ws,
       last_activity = GREATEST(odooguard_presence.last_activity, EXCLUDED.last_activity)
"""


def _due(dbname, uid, source, now=None):
    """Vrai si l'écriture est due (sinon : déjà faite il y a moins de THROTTLE secondes)."""
    now = time.monotonic() if now is None else now
    key = (dbname, uid, source)
    if now - _last_write.get(key, -THROTTLE) < THROTTLE:
        return False
    _last_write[key] = now
    if len(_last_write) > 5000:  # garde-fou : on oublie tout plutôt que de grossir sans fin
        _last_write.clear()
        _last_write[key] = now
    return True


def _write(registry, sql, params):
    """Écrit sur une connexion séparée, avec des délais courts : jamais bloquant."""
    with registry.cursor() as cr:
        cr.execute("SET LOCAL lock_timeout = '2s'")
        cr.execute("SET LOCAL statement_timeout = '5s'")
        cr.execute(sql, params)


def record_http(registry, dbname, uid, ip=None, user_agent=None):
    try:
        if uid and _due(dbname, uid, "http"):
            _write(registry, _SQL_HTTP, (uid, (ip or None) and ip[:64], (user_agent or None) and user_agent[:255]))
    except Exception:  # la sonde ne doit jamais gêner Odoo
        _logger.debug("odooguard_presence : écriture web ignorée", exc_info=True)


def record_ws(registry, dbname, uid, inactivity_ms):
    try:
        if uid and _due(dbname, uid, "ws"):
            try:
                idle = max(0.0, float(inactivity_ms or 0) / 1000.0)
            except (TypeError, ValueError):
                idle = 0.0
            _write(registry, _SQL_WS, (uid, min(idle, 86400.0 * 30)))
    except Exception:
        _logger.debug("odooguard_presence : écriture websocket ignorée", exc_info=True)


class OdooguardPresence(models.Model):
    _name = "odooguard.presence"
    _description = "Présence des utilisateurs (OdooGuard)"
    _log_access = False
    _order = "last_activity desc"

    user_id = fields.Many2one("res.users", required=True, ondelete="cascade", index=True)
    last_http = fields.Datetime("Dernière requête web")
    last_ws = fields.Datetime("Dernier signe de vie (websocket)")
    last_activity = fields.Datetime("Dernière activité")
    ip = fields.Char("Adresse IP")
    user_agent = fields.Char("Navigateur")

    _sql_constraints = [("user_unique", "unique(user_id)", "Une seule ligne par utilisateur.")]
