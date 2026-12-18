# -*- coding: utf-8 -*-
"""Protection de la sonde : pas de désinstallation ni de suppression depuis l'interface d'Odoo.

Depuis le navigateur (toute requête web, administrateur compris), la désinstallation du module
odooguard_presence est refusée, y compris par cascade (désinstallation de « mail », dont il
dépend), de même que la suppression de sa fiche dans la liste des applications.
Depuis le serveur (odoo shell, ligne de commande : aucune requête web), elle reste possible :
c'est la voie prévue pour une désinstallation volontaire (voir le guide d'OdooGuard).
"""
import logging

from odoo import _, models
from odoo.exceptions import UserError
from odoo.http import request

_logger = logging.getLogger(__name__)

PROTECTED = "odooguard_presence"
ACTIVE_STATES = ("installed", "to upgrade")


def _from_browser():
    try:
        return bool(request)
    except Exception:  # hors requête : pas de proxy lié
        return False


class IrModuleModule(models.Model):
    _inherit = "ir.module.module"

    def _odooguard_guard(self, action):
        protected = self.filtered(lambda m: m.name == PROTECTED and m.state in ACTIVE_STATES)
        if protected and _from_browser():
            login = self.env.user.login if self.env.uid else "?"
            _logger.warning("odooguard_presence : %s refusée (utilisateur %s)", action, login)
            raise UserError(_(
                "Le module « OdooGuard - présence des utilisateurs » est protégé : sa %s est refusée "
                "depuis l'interface d'Odoo. Il sert à la surveillance par OdooGuard ; s'il doit "
                "vraiment être retiré, la procédure se fait sur le serveur (guide d'OdooGuard).") % action)

    def button_uninstall(self):
        # Les modules qui dépendent de ceux qu'on désinstalle partent avec eux : on regarde tout
        (self | self.downstream_dependencies())._odooguard_guard("désinstallation")
        return super().button_uninstall()

    def module_uninstall(self):
        self._odooguard_guard("désinstallation")
        return super().module_uninstall()

    def unlink(self):
        self._odooguard_guard("suppression")
        return super().unlink()

    def write(self, vals):
        if vals.get("state") in ("to remove", "uninstalled", "uninstallable"):
            self._odooguard_guard("désinstallation")
        return super().write(vals)
