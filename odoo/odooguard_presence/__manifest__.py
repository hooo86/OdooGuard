# -*- coding: utf-8 -*-
{
    "name": "OdooGuard - présence des utilisateurs",
    "summary": "Enregistre la dernière activité de chaque utilisateur interne pour OdooGuard",
    "description": """
Sonde de présence lue par OdooGuard (carte « Utilisateurs connectés à Odoo »).

Une ligne par utilisateur dans la table odooguard_presence : dernière requête web,
dernier signe de vie de l'onglet (websocket), dernière activité, adresse IP et navigateur.
Au plus une écriture par utilisateur toutes les 30 secondes et par processus, sur une
connexion séparée : une erreur de la sonde n'interrompt jamais la requête de l'utilisateur.
Aucune vue, aucune modification des tables d'Odoo ; la désinstallation supprime la table.

Protégé : depuis l'interface d'Odoo, sa désinstallation (directe ou par celle de « mail ») et
la suppression de sa fiche sont refusées. La désinstallation volontaire se fait sur le serveur
(odoo shell), selon le guide d'OdooGuard.
""",
    "version": "17.0.1.1.0",
    "category": "Hidden/Tools",
    "author": "LNHC",
    "license": "LGPL-3",
    "depends": ["mail"],
    "data": ["security/ir.model.access.csv"],
    "installable": True,
    "application": False,
    "auto_install": False,
}
