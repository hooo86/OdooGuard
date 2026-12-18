#!/bin/bash
# Régénère docs/restauration.html (et restauration.pdf si Playwright est disponible)
# depuis docs/restauration.md, après chaque modification de la procédure.
#   ./docs/generer-restauration.sh
set -euo pipefail
cd "$(dirname "$0")"
tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT
# Titre et introduction : dans l'en-tête du gabarit
python3 - "$tmp" <<'PY'
import sys
body = open("restauration.md", encoding="utf-8").read().split("\n", 1)[1].lstrip("\n")
if body.startswith("Document à **imprimer**"):
    body = body.split("\n\n", 1)[1]
open(sys.argv[1], "w", encoding="utf-8").write(body)
PY
pandoc "$tmp" -f gfm -t html5 -s --toc --toc-depth=3 --template=gabarit-restauration.html \
    -V date="$(date +%d/%m/%Y)" --metadata title="Procédure de restauration" -o restauration.html
echo "restauration.html régénéré"
if node -e "require('playwright')" 2>/dev/null; then
    node -e "
const {chromium}=require('playwright');(async()=>{const b=await chromium.launch();const p=await b.newPage();
await p.goto('file://'+process.cwd()+'/restauration.html');
await p.pdf({path:'restauration.pdf',format:'A4',printBackground:true,displayHeaderFooter:true,headerTemplate:'<div></div>',
footerTemplate:'<div style=\"font-size:7pt;width:100%;text-align:center;color:#777\">Procédure de restauration — LNHC · page <span class=pageNumber></span> / <span class=totalPages></span></div>',
margin:{top:'14mm',bottom:'16mm',left:'13mm',right:'13mm'}});await b.close();})()"
    echo "restauration.pdf régénéré"
fi
