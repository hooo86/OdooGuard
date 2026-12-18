# -*- coding: utf-8 -*-
import logging

from odoo import models
from odoo.http import request

from .odooguard_presence import record_http

_logger = logging.getLogger(__name__)


class IrHttp(models.AbstractModel):
    _inherit = "ir.http"

    @classmethod
    def _pre_dispatch(cls, rule, args):
        # Appelé après l'authentification de chaque requête web : on note l'activité de
        # l'utilisateur connecté (au plus toutes les 30 s), puis Odoo poursuit normalement.
        try:
            uid = request.session.uid
            if uid and request.db and request.env is not None:
                hr = request.httprequest
                record_http(request.env.registry, request.db, uid,
                            hr.remote_addr, hr.headers.get("User-Agent"))
        except Exception:
            _logger.debug("odooguard_presence : requête ignorée", exc_info=True)
        return super()._pre_dispatch(rule, args)
