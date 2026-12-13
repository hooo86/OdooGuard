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
#     https://OG_DOMAIN:8443 ;
#   - un jeton API Cloudflare limité à « Zone - DNS - Modifier » sur la zone du domaine.
#     Il est demandé au clavier (rien dans l'historique) et rangé dans
#     /etc/letsencrypt/odooguard-web-cloudflare.ini (root, 600). Le même jeton que
#     celui de server01 convient.
#   - accès HTTPS sortant vers acme-v02.api.letsencrypt.org et api.cloudflare.com
#     (variable https_proxy respectée si le réseau impose un proxy).
#
# Ce que fait le script :
#   1. installe certbot et python3-certbot-dns-cloudflare (dépôts Debian) ;
#   2. demande le certificat (enregistrement _acme-challenge temporaire chez Cloudflare) ;
#   3. installe un crochet de déploiement : à chaque renouvellement (certbot.timer,
#      deux fois par jour), le certificat est copié dans /etc/odooguard/web et
#      odooguard-web redémarre ;
#   4. conserve le certificat autosigné précédent (<fichier>.autosigne).
#
# Relançable sans risque. Variables : OG_DOMAIN (obligatoire), OG_EMAIL (facultatif :
# avertissements d'expiration de Let's Encrypt), OG_STAGING=1 (essai sur l'autorité
# de test de Let's Encrypt, certificat non reconnu par les navigateurs).
# =============================================================================
set -euo pipefail
OG_DOMAIN="${OG_DOMAIN:-}"
OG_EMAIL="${OG_EMAIL:-}"
ETC=/etc/odooguard
CRT="$ETC/web/odooguard.crt"
KEY="$ETC/web/odooguard.key"
CREDS=/etc/letsencrypt/odooguard-web-cloudflare.ini
HOOK=/etc/letsencrypt/renewal-hooks/deploy/odooguard-web

die() { echo "erreur : $*" >&2; exit 1; }
[[ $EUID -eq 0 ]] || die "à lancer en root (sudo)"
[[ "$OG_DOMAIN" =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$ ]] \
    || die "OG_DOMAIN manquant ou invalide (exemple : OG_DOMAIN=odooguard.lnhc-dz.com)"

# 1. paquets
if ! command -v certbot >/dev/null || ! dpkg -s python3-certbot-dns-cloudflare >/dev/null 2>&1; then
    echo "installation de certbot et du module DNS Cloudflare..."
    DEBIAN_FRONTEND=noninteractive apt-get install -y certbot python3-certbot-dns-cloudflare >/dev/null
fi

# 2. jeton Cloudflare (jamais en argument ni dans l'historique)
install -d -m 700 /etc/letsencrypt
if [[ -s "$CREDS" ]]; then
    echo "jeton Cloudflare existant réutilisé : $CREDS"
else
    read -rsp "Jeton API Cloudflare (Zone - DNS - Modifier) : " token; echo
    [[ "$token" =~ ^[A-Za-z0-9_-]{20,}$ ]] || die "jeton vide ou mal formé"
    umask 077
    printf 'dns_cloudflare_api_token = %s\n' "$token" > "$CREDS"
    unset token
fi
chmod 600 "$CREDS"

# 3. crochet de déploiement (renouvellements automatiques)
install -d -m 755 "$(dirname "$HOOK")"
cat > "$HOOK" <<EOF
#!/bin/sh
# Installé par OdooGuard (web-cert-letsencrypt.sh) : copie le certificat renouvelé
# de $OG_DOMAIN pour le tableau de bord et redémarre odooguard-web.
[ "\$RENEWED_LINEAGE" = "/etc/letsencrypt/live/$OG_DOMAIN" ] || exit 0
install -o odooguard -g odooguard -m 644 "\$RENEWED_LINEAGE/fullchain.pem" "$CRT.new"
install -o odooguard -g odooguard -m 600 "\$RENEWED_LINEAGE/privkey.pem" "$KEY.new"
mv "$KEY.new" "$KEY"
mv "$CRT.new" "$CRT"
systemctl restart odooguard-web.service
logger -t odooguard "certificat du tableau de bord ($OG_DOMAIN) installé"
EOF
chmod 755 "$HOOK"

# 4. demande du certificat
args=(certonly --non-interactive --agree-tos --dns-cloudflare
      --dns-cloudflare-credentials "$CREDS" --dns-cloudflare-propagation-seconds 30
      --cert-name "$OG_DOMAIN" -d "$OG_DOMAIN" --keep-until-expiring)
if [[ -n "$OG_EMAIL" ]]; then args+=(-m "$OG_EMAIL"); else args+=(--register-unsafely-without-email); fi
[[ "${OG_STAGING:-}" == "1" ]] && args+=(--test-cert)
certbot "${args[@]}"

# 5. installation immédiate (le crochet ne s'exécute seul qu'aux renouvellements)
if [[ -f "$CRT" && ! -f "$CRT.autosigne" ]] && ! openssl x509 -in "$CRT" -noout -issuer | grep -qi "let's encrypt"; then
    cp -p "$CRT" "$CRT.autosigne"; cp -p "$KEY" "$KEY.autosigne"
    echo "certificat autosigné conservé : $CRT.autosigne"
fi
RENEWED_LINEAGE="/etc/letsencrypt/live/$OG_DOMAIN" "$HOOK"
systemctl enable --now certbot.timer >/dev/null 2>&1 || true

echo
echo "Certificat installé pour : $OG_DOMAIN (expire le $(openssl x509 -in "$CRT" -noout -enddate | cut -d= -f2))"
echo "Tableau de bord : https://$OG_DOMAIN:8443"
echo "Renouvellement automatique : certbot.timer ($(systemctl is-active certbot.timer 2>/dev/null || echo inconnu))"
echo
echo "Scripts Windows (Veeam, copie hors ligne) : passer -Server https://$OG_DOMAIN:8443"
echo "et RETIRER -CertThumbprint : l'empreinte change à chaque renouvellement (tous les 60 jours),"
echo "alors que la chaîne Let's Encrypt est reconnue nativement par Windows."
