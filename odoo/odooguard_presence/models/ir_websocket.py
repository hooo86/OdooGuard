# -*- coding: utf-8 -*-
import logging

from odoo import models

from .odooguard_presence import record_ws

_logger = logging.getLogger(__name__)


class IrWebsocket(models.AbstractModel):
    _inherit = "ir.websocket"

    def _update_bus_presence(self, *args, **kwargs):
        # Signe de vie de l'onglet Odoo (environ toutes les minutes) : noté AVANT le code
        # d'Odoo, pour qu'une erreur de la présence d'Odoo n'empêche pas le relevé.
        try:
            inactivity = args[0] if args else kwargs.get("inactivity_period")
            if self.env.uid and not self.env.user._is_public():
                record_ws(self.env.registry, self.env.cr.dbname, self.env.uid, inactivity)
        except Exception:
            _logger.debug("odooguard_presence : signe de vie ignoré", exc_info=True)
        return super()._update_bus_presence(*args, **kwargs)
