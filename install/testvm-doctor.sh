#!/bin/bash
# =============================================================================
# testvm-doctor.sh : vérifie et répare la VM de test, puis teste l'accès web.
# À lancer EN ROOT SUR LA VM DE TEST uniquement (refuse de tourner sur server01).
#
#   sudo ./testvm-doctor.sh [BASE]
#
# BASE : base à tester dans Odoo (par défaut : la plus récente ogtest_* ou *_copie_*).
# Le script :
#   1. vérifie l'agent OdooGuard et sa configuration (IMPORT_PATHS, ALLOW_TEST_DROP) ;
#   2. vérifie /etc/odoo/odoo.conf (addons_path, pas de crons, pas de courriel, multi-bases) ;
#   3. installe les bibliothèques Python déclarées par les modules et manquantes ;
#   4. affiche la version d'Odoo (à comparer avec server01) et l'état des modules web ;
#   5. vide le cache d'interface de la base testée, redémarre Odoo ;
#   6. teste http://127.0.0.1:8069/web/login?db=BASE et affiche l'erreur s'il y en a une.
# Chaque fichier modifié est sauvegardé en <fichier>.avant-doctor.
# =============================================================================
set -uo pipefail
[[ $EUID -eq 0 ]] || { echo "à lancer en root" >&2; exit 1; }
ADDONS=/usr/lib/python3/dist-packages/odoo
MODDIRS="oca_17 extra-addons-17 ayrade_17 ayrade_payroll_17 lnhc"
OCONF=/etc/odoo/odoo.conf
ACONF=/etc/odooguard-agent.conf
LOG=/var/log/odoo/odoo-server.log
ok()   { echo "  [ok]  $*"; }
fix()  { echo "  [fix] $*"; }
bad()  { echo "  [!!]  $*"; PROBLEMS=$((PROBLEMS+1)); }
step() { echo; echo "== $*"; }
backup() { [[ -f "$1" && ! -f "$1.avant-doctor" ]] && cp -a "$1" "$1.avant-doctor"; return 0; }
PROBLEMS=0
cd /

# Garde-fou : jamais sur la production (server01 archive ses WAL avec pgBackRest)
if runuser -u postgres -- psql -XAtc "show archive_command" 2>/dev/null | grep -q pgbackrest; then
    echo "Cette machine archive ses WAL avec pgBackRest : c'est la PRODUCTION. Arrêt." >&2; exit 1
fi

step "1. Agent OdooGuard"
if [[ -x /usr/local/sbin/odooguard-agent ]]; then
    grep -q pg_failure_diag /usr/local/sbin/odooguard-agent && ok "agent à jour" || bad "agent ancien : recopier server/odooguard-agent"
else
    bad "agent absent (/usr/local/sbin/odooguard-agent)"
fi
if [[ -f "$ACONF" ]]; then
    want="/etc/odoo:odoo:odoo"
    for d in $MODDIRS; do want+=" $ADDONS/$d:root:root"; done
    want+=" /var/lib/odoo/.local/share/Odoo/filestore:odoo:odoo"
    if grep -q "^IMPORT_PATHS=\"$want\"" "$ACONF"; then ok "IMPORT_PATHS"
    else backup "$ACONF"; sed -i '/^IMPORT_PATHS=/d' "$ACONF"; echo "IMPORT_PATHS=\"$want\"" >> "$ACONF"; fix "IMPORT_PATHS (modules du LNHC)"; fi
    if grep -q '^ALLOW_TEST_DROP=yes' "$ACONF"; then ok "ALLOW_TEST_DROP=yes"
    else backup "$ACONF"; sed -i '/^ALLOW_TEST_DROP=/d' "$ACONF"; echo "ALLOW_TEST_DROP=yes" >> "$ACONF"; fix "ALLOW_TEST_DROP=yes"; fi
else
    bad "$ACONF absent"
fi
grep -q 'command="/usr/local/sbin/odooguard-agent"' /root/.ssh/authorized_keys 2>/dev/null \
    && ok "clé d'OdooGuard autorisée (root)" || bad "clé d'OdooGuard absente de /root/.ssh/authorized_keys"

step "2. Modules du LNHC et configuration d'Odoo"
missing=""
for d in $MODDIRS; do [[ -d "$ADDONS/$d" ]] || missing+=" $d"; done
[[ -z "$missing" ]] && ok "modules présents ($MODDIRS)" \
    || bad "modules absents :$missing -> sur OdooGuard : odooguard restore files --push --target testvm ..."
[[ -f "$OCONF" ]] || { bad "$OCONF absent"; exit 1; }
backup "$OCONF"
ap="$ADDONS/addons"; for d in $MODDIRS; do ap+=",$ADDONS/$d"; done
setopt() {  # clé valeur
    if grep -qxF "$1 = $2" "$OCONF"; then ok "$1 = $2"; return; fi
    if grep -qE "^;?\s*$1\s*=" "$OCONF"; then sed -i -E "s|^;?\s*$1\s*=.*|$1 = $2|" "$OCONF"
    else sed -i "/^\[options\]/a $1 = $2" "$OCONF"; fi
    fix "$1 = $2"
}
setopt addons_path "$ap"
setopt max_cron_threads 0
setopt smtp_server 127.0.0.1
setopt smtp_port 2
setopt dbfilter '.*'
setopt list_db True

step "3. Bibliothèques Python des modules"
declare -A IMPORT=( [pyyaml]=yaml [pymupdf]=fitz [pyzk]=zk [ua-parser]=ua_parser [user-agents]=user_agents
                    [python-dateutil]=dateutil [pillow]=PIL [beautifulsoup4]=bs4 [python-barcode]=barcode
                    [pycryptodome]=Crypto [openpyxl]=openpyxl [xlsxwriter]=xlsxwriter )
deps=$(grep -rhoE "'python'\s*:\s*\[[^]]*\]" $(for d in $MODDIRS; do echo "$ADDONS/$d/*/__manifest__.py"; done) 2>/dev/null \
       | grep -oE "'[A-Za-z0-9_.-]+'" | tr -d "'" | grep -v '^python$' | sort -u)
deps="$deps pandas"
command -v pdftoppm >/dev/null || { apt-get install -y -q poppler-utils >/dev/null 2>&1 && fix "poppler-utils"; }
command -v tesseract >/dev/null || { apt-get install -y -q tesseract-ocr tesseract-ocr-fra >/dev/null 2>&1 && fix "tesseract-ocr"; }
for p in $deps; do
    m="${IMPORT[${p,,}]:-${p//-/_}}"
    if runuser -u odoo -- python3 -c "import $m" 2>/dev/null; then continue; fi
    if apt-get install -y -q "python3-${p,,}" >/dev/null 2>&1 \
       || pip3 install -q --break-system-packages "$p" >/dev/null 2>&1; then
        chmod -R a+rX /usr/local/lib/python3*/dist-packages 2>/dev/null
        runuser -u odoo -- python3 -c "import $m" 2>/dev/null && fix "$p installé" || bad "$p installé mais « import $m » échoue"
    else
        bad "$p : installation impossible (Internet bloqué par le pare-feu ? -> nft flush ruleset, relancer, nft -f /etc/nftables.conf)"
    fi
done
ok "bibliothèques vérifiées : $(echo $deps | wc -w)"

step "4. Version d'Odoo et base testée"
command -v wkhtmltopdf >/dev/null || bad "wkhtmltopdf absent : impression PDF impossible (installer la même version que server01)"
echo "  Odoo installé : $(dpkg-query -W -f='${Version}' odoo 2>/dev/null)   <- doit être IDENTIQUE à « dpkg -l odoo » sur server01"
DB="${1:-}"
if [[ -z "$DB" ]]; then
    DB=$(runuser -u postgres -- psql -XAtc "select datname from pg_database where datname like 'ogtest\_%' or datname like '%\_copie\_%' order by oid desc limit 1")
fi
[[ -n "$DB" ]] || { bad "aucune base de test trouvée (donner son nom en argument)"; exit 1; }
echo "  base testée : $DB"
q() { runuser -u postgres -- psql -XAt -d "$DB" -c "$1" 2>&1; }
echo "  modules web : $(q "select string_agg(name||'='||state, ', ' order by name) from ir_module_module where name in ('web','website','payment','website_payment')")"
ghosts=$(q "select name from ir_module_module where state='installed'" | while read -r m; do
    found=""; for d in addons $MODDIRS; do [[ -d "$ADDONS/$d/$m" ]] && found=1; done
    [[ -n "$found" ]] || echo -n "$m "; done)
[[ -z "$ghosts" ]] && ok "tous les modules installés dans la base sont présents sur la VM" \
    || bad "modules installés dans la base mais ABSENTS de la VM : $ghosts"
# Règles d'interface (ir_asset) orphelines : créées par un module désinstallé depuis,
# elles réclament ses fichiers et font échouer toutes les pages (« Unallowed to fetch
# files from addon X »). Désactivées sur la copie de test seulement.
orph=$(q "select a.id||' '||d.module||' '||a.path from ir_asset a join ir_model_data d on d.model='ir.asset' and d.res_id=a.id
          join ir_module_module m on m.name=d.module where a.active and m.state<>'installed'")
if [[ -n "$orph" ]]; then
    echo "$orph" | sed 's/^/      orpheline : /'
    q "update ir_asset a set active=false from ir_model_data d, ir_module_module m where d.model='ir.asset' and d.res_id=a.id
       and m.name=d.module and a.active and m.state<>'installed'" >/dev/null
    fix "$(echo "$orph" | wc -l) règle(s) d'interface orpheline(s) désactivée(s) (copie de test) — SERVER01 A LES MÊMES"
else
    ok "aucune règle d'interface orpheline"
fi
n=$(q "delete from ir_attachment where url like '/web/assets/%' returning 1" | grep -c 1)
fix "cache d'interface vidé ($n fichiers)"

step "5. Redémarrage d'Odoo et test web"
before=$(wc -l < "$LOG" 2>/dev/null || echo 0)
systemctl restart odoo
code=000
for i in $(seq 1 30); do
    sleep 2
    code=$(python3 - "http://127.0.0.1:8069/web/login?db=$DB" <<'PY'
import sys, urllib.request, urllib.error, http.cookiejar
# Comme un navigateur : Odoo mémorise la base (?db=) dans un cookie puis redirige.
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
try:
    r = opener.open(sys.argv[1], timeout=60); body = r.read(); code = r.status
except urllib.error.HTTPError as e:
    body = e.read(); code = e.code
except Exception:
    body = b""; code = 0
open("/tmp/doctor-login.html", "wb").write(body)
print(f"{code:03d}")
PY
)
    [[ "$code" != 000 ]] && break
done
if [[ "$code" == 200 ]] && grep -q 'name="login"' /tmp/doctor-login.html; then
    ok "page de connexion OK (HTTP 200) : http://$(hostname -I | awk '{print $1}'):8069/web/login?db=$DB"
else
    bad "page de connexion en erreur (HTTP $code). Dernière erreur d'Odoo :"
    tail -n +"$((before+1))" "$LOG" | awk '/Traceback/{b=""} {b=b"\n"$0} END{print b}' \
        | grep -vE '^\s+(\^|~)' | tail -25 | sed 's/^/      /'
fi

echo
if [[ $PROBLEMS -eq 0 ]]; then echo "RÉSULTAT : tout est en ordre."
else echo "RÉSULTAT : $PROBLEMS problème(s) ci-dessus (lignes [!!]). Copier toute la sortie à l'assistance."; fi
