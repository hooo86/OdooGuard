#!/bin/bash
# =============================================================================
# web-cert-letsencrypt.sh : certificat Let's Encrypt du tableau de bord OdooGuard,
#                           validé par le DNS Cloudflare (comme celui d'Odoo)
#
#   sudo OG_DOMAIN=odooguard.lnhc-dz.com ./install/web-cert-letsencrypt.sh
#
# Prérequis :
#   - un enregistrement DNS OG_DOMAIN -> 192.168.8.81 (Cloudflare, « DNS seulement »,
#     nuage gris ; ou DNS interne) : le tableau de bord s'ouvre alors par
#     https://OG_DOMAIN (port 443 redirigé vers 8443 par install-phase3.sh) ;
#   - un jeton API Cloudflare limité à « Zone - DNS - Modifier » sur la zone du domaine.
#     Il est demandé au clavier (rien dans l'historique) et rangé dans
#     /etc/letsencrypt/odooguard-web-cloudflare.ini (root, 600). Le même jeton que
#     celui de server01 convient.
#   - accès HTTPS sortant vers acme-v02.api.letsencrypt.org et api.cloudflare.com
#     (variable https_proxy respectée si le réseau impose un proxy).
#
# Ce que fait le script :
#   1. installe certbot et python3-certbot-dns-cloudflare (dépôts Debian) ;
#   2. confie le reste à odooguard-webcert-helper (le même programme que les boutons
#      de la page Certificat HTTPS) : demande du certificat (enregistrement
#      _acme-challenge temporaire chez Cloudflare), crochet de déploiement (à chaque
#      renouvellement, copie dans /etc/odooguard/web et redémarrage d'odooguard-web),
#      certificat autosigné précédent conservé (<fichier>.autosigne).
#
# Relançable sans risque. Ensuite, tout se fait depuis le tableau de bord :
# Réglages → Certificat HTTPS → « Tableau de bord OdooGuard » (renouveler, essai à
# blanc, nouveau jeton). Les étapes 1 et 2 peuvent aussi se faire depuis cette page
# une fois certbot installé.
# =============================================================================
set -euo pipefail
OG_DOMAIN="${OG_DOMAIN:-}"
SRC="$(cd "$(dirname "$0")/.." && pwd)"
HELPER=/usr/local/sbin/odooguard-webcert-helper

die() { echo "erreur : $*" >&2; exit 1; }
[[ $EUID -eq 0 ]] || die "à lancer en root (sudo)"
[[ "$OG_DOMAIN" =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$ ]] \
    || die "OG_DOMAIN manquant ou invalide (exemple : OG_DOMAIN=odooguard.lnhc-dz.com)"

# 1. paquets et programme d'assistance
if ! command -v certbot >/dev/null || ! dpkg -s python3-certbot-dns-cloudflare >/dev/null 2>&1; then
    echo "installation de certbot et du module DNS Cloudflare..."
    DEBIAN_FRONTEND=noninteractive apt-get install -y certbot python3-certbot-dns-cloudflare >/dev/null
fi
install -m 755 "$SRC/server/odooguard-webcert-helper" "$HELPER"

# 2. jeton Cloudflare (jamais en argument ni dans l'historique) et certificat
token=""
if [[ -s /etc/letsencrypt/odooguard-web-cloudflare.ini ]]; then
    echo "jeton Cloudflare existant réutilisé"
else
    read -rsp "Jeton API Cloudflare (Zone - DNS - Modifier) : " token; echo
fi
echo "demande du certificat (environ une minute : propagation DNS)..."
res=$(printf '%s' "$token" | "$HELPER" obtain "$OG_DOMAIN") || { echo "$res" >&2; die "échec de l'obtention du certificat"; }
unset token
echo "$res"

echo
echo "Tableau de bord : https://$OG_DOMAIN (ou https://$OG_DOMAIN:8443)"
echo "Renouvellement automatique : certbot.timer ($(systemctl is-active certbot.timer 2>/dev/null || echo inconnu))"
echo
echo "Scripts Windows (Veeam, copie hors ligne) : passer -Server https://$OG_DOMAIN:8443"
echo "et RETIRER -CertThumbprint : l'empreinte change à chaque renouvellement (tous les 60 jours),"
echo "alors que la chaîne Let's Encrypt est reconnue nativement par Windows."
