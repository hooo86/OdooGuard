#!/bin/bash
# Régénère la documentation consultable dans le tableau de bord (menu « Documentation ») :
# docs/html/<document>.html (fragments sans style ni script, conformes à la politique de
# sécurité du tableau de bord), puis la procédure de restauration imprimable (HTML, PDF).
# À lancer après chaque modification d'un document : ./docs/generer-docs.sh
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p html
rm -f html/*.html
for md in *.md; do
    name="${md%.md}"
    pandoc "$md" -f gfm -t html5 --toc --toc-depth=3 --no-highlight \
        --template=gabarit-fragment.html --metadata pagetitle="$name" -o "html/$name.html"
    # Liens entre documents et images : adresses du tableau de bord ; aucun attribut style
    python3 - "html/$name.html" <<'PY'
import re, sys
p = sys.argv[1]
s = open(p, encoding="utf-8").read()
s = re.sub(r'href="(?:docs/)?([a-z0-9-]+)\.md(#[^"]*)?"', lambda m: f'href="/documentation/{m.group(1)}{m.group(2) or ""}"', s)
s = re.sub(r'src="(?:docs/)?img/', 'src="/documentation/img/', s)
s = re.sub(r'\sstyle="[^"]*"', "", s)
open(p, "w", encoding="utf-8").write(s)
PY
    echo "html/$name.html"
done
./generer-restauration.sh
