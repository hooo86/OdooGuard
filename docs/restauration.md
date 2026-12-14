# Procédure de restauration — Odoo du LNHC

Document à **imprimer** et à ranger avec le pli scellé des secrets. Il doit rester
utilisable quand plus rien ne fonctionne, ni OdooGuard ni le réseau.

| Machine | Adresse | Rôle |
|---|---|---|
| server01 | 192.168.8.80 | Odoo 17 + PostgreSQL 15 (production) |
| OdooGuard | 192.168.8.81 — `https://odooguard.lnhc.dz:8443` | sauvegardes, restaurations |
| VM de test | 192.168.8.82 | copies neutralisées, test de restauration hebdomadaire |
| NAS1 | `//192.168.8.30/odoo`, dossier `odooguard/` | copie horaire des sauvegardes |

Bases : `LNHC_Prod_2025` (production), `LNHC_08_07_26`.

---

## 0. À faire MAINTENANT, avant tout incident

À vérifier une fois, puis après chaque changement d'infrastructure.

- [ ] **Pli scellé** complet, rangé hors de la salle serveur : voir la **section 3**
  (clés et secrets à mettre de côté, et comment les relever). **Sans `restic.pass`,
  aucune sauvegarde n'est lisible, ni par OdooGuard ni par personne.**
- [ ] **Dernier test de restauration réussi** de moins d'une semaine (tableau de bord,
  *Tests de restauration*). C'est la seule preuve que les sauvegardes sont restaurables.
- [ ] **Paquet Odoo sauvegardé** : `ls /srv/odooguard/mirror/_paquets/` sur OdooGuard doit
  montrer `odoo_<version de server01>_all.deb`.
- [ ] **Agent de server01 autorisé à réinstaller les modules.** Sur server01, la ligne
  `IMPORT_PATHS` de `/etc/odooguard-agent.conf` doit contenir les 5 dossiers de modules
  (sinon A6 échoue sur les modules) :

  ```bash
  grep ^IMPORT_PATHS /etc/odooguard-agent.conf
  ```

  Valeur attendue (une seule ligne) :

  ```bash
  IMPORT_PATHS="/etc/odoo:odoo:odoo /usr/lib/python3/dist-packages/odoo/oca_17:root:root /usr/lib/python3/dist-packages/odoo/extra-addons-17:root:root /usr/lib/python3/dist-packages/odoo/ayrade_17:root:root /usr/lib/python3/dist-packages/odoo/ayrade_payroll_17:root:root /usr/lib/python3/dist-packages/odoo/lnhc:root:root /var/lib/odoo/.local/share/Odoo/filestore:odoo:odoo"
  ```

- [ ] **Tout ce qu'il faut est sauvegardé** : sur OdooGuard, `[odoo] file_sources` de
  `/etc/odooguard/odooguard.conf` (ou *Réglages*) contient `/etc/odoo`, le filestore
  (`/var/lib/odoo/.local/share/Odoo/filestore`), les 5 dossiers de modules et
  `/var/lib/odooguard-export` :

  ```bash
  sudo grep -A8 '^file_sources' /etc/odooguard/odooguard.conf
  ```

- [ ] **Règles d'interface orphelines corrigées en production** (voir A8), sinon la
  prochaine mise à jour d'Odoo mettra toutes les pages en erreur.
- [ ] Copie **hors ligne** (disque externe) récente, si elle est pratiquée.

---

## 1. Les bons réflexes en cas d'incident

1. **Noter l'heure** du problème le plus précisément possible (dernière action correcte
   connue). C'est l'instant à viser pour la restauration.
2. **Arrêter les dégâts** : si des données sont détruites ou corrompues, arrêter Odoo
   (tableau de bord d'OdooGuard ou `sudo systemctl stop odoo` sur server01). Chaque
   minute d'utilisation ajoute des données à ressaisir après restauration.
3. **Ne rien supprimer**, ne pas réinstaller dans la précipitation. OdooGuard ne supprime
   jamais rien : ce qu'il remplace est renommé `…_avant_restauration_AAAAMMJJ-HHMMSS`.
4. **Commencer par une copie** (A1) quand c'est possible : on vérifie sur la copie avant
   de toucher à la production.
5. Tenir la **fiche de suivi** (annexe 3) : heures, commandes, résultats.

---

## 2. Quelle procédure ?

| Situation | Procédure | Depuis l'interface ? | Perte max. | Durée indicative |
|---|---|---|---|---|
| Quelques enregistrements supprimés ou modifiés par erreur (facture, contact…) | **A1** copie à côté, récupération à la main | **oui : G1** | aucune | 30-60 min |
| Une base entière abîmée (mauvaise manipulation massive, import raté) | **A2** remettre la base à un instant | **oui : G2** (admin) | depuis l'instant choisi | 30-60 min |
| PostgreSQL corrompu, toutes les bases touchées | **A3** remettre l'instance | non | depuis l'instant choisi | 1-2 h |
| Un fichier de configuration, un module ou une pièce jointe perdus | **A4** fichiers | non (pièces jointes d'une base : G1/G2) | dernière sauvegarde des fichiers (≤ 1 h) | 10-30 min |
| Mise à jour d'Odoo ou d'un module qui casse tout | **A5** retour arrière | en partie (base : G2) | depuis la mise à jour | 30-90 min |
| server01 détruit (disque, VM perdue, ESXi) | **A6** reprise sur un Debian neuf | en partie (préparation : G4) | quelques secondes (WAL) | 2-4 h |
| Rançongiciel, intrusion sur server01 | **A7** reprise sur machine saine | non | depuis l'instant avant l'attaque | 3-5 h |
| Copie restaurée : « Internal Server Error », `Unallowed to fetch files…` | **A8** | non | — | 10 min |
| Une restauration a été faite par erreur | **A9** annuler | non | — | 15 min |
| Vérifier que les sauvegardes sont restaurables | test de restauration | **oui : G3** | — | 30-60 min |
| La commande `odooguard` est en panne, la VM OdooGuard fonctionne | **B1** | non | comme A2/A3 | 1-2 h |
| La VM OdooGuard est perdue | **B2** depuis le NAS, puis **B5** | **oui : G5** (OdooGuard neuf) | ≤ 1 h (copie horaire) | 3-5 h |
| OdooGuard et NAS perdus | **B5** OdooGuard neuf + disque hors ligne, ou **B4** sans OdooGuard, ou **B6** Veeam | **oui : G5** | date de la copie | 3-6 h |
| Réinstaller OdooGuard et reprendre l'historique (configuration, comptes, clés comprises) | **B5** | **oui : G5** | — | 1-3 h (recopie des dépôts) |

Formats d'heure acceptés par OdooGuard (heure **locale**) : `"2026-11-22 14:30"`,
`"hier 14:30"`, `"-2h"`. Sans `--time` : l'état le plus récent possible.

Avant toute restauration, voir ce qui est disponible :

```bash
sudo odooguard list
```

La dernière ligne donne la **fenêtre de restauration** : de la plus ancienne sauvegarde
complète conservée (environ 4 semaines) jusqu'au dernier WAL reçu (quelques secondes).

Règles communes à toutes les procédures A :
- toute opération qui remplace des données exige `--force` puis la saisie du nom exact
  (ou `--confirm <nom>`), et elle est journalisée (`/var/log/odooguard/audit.log`,
  page *Audit*) ;
- rien n'est supprimé : l'ancien est renommé `…_avant_restauration_AAAAMMJJ-HHMMSS`, à
  supprimer à la main **après validation** (partie C) ;
- les copies (autre nom, VM de test) sont **neutralisées** : aucun courriel, aucune tâche
  planifiée ; la bande rouge « Base de données neutralisée » l'indique dans Odoo.

---

## 3. Clés et secrets à mettre de côté

Deux exemplaires : une **feuille imprimée sous pli scellé** (coffre, hors de la salle
serveur) et, si possible, une **clé USB chiffrée** rangée dans un autre bâtiment.
**Jamais** sur le NAS ni sur le disque de copie : qui vole la sauvegarde ne doit pas
trouver la clé avec.

| Secret | Où il est | Indispensable pour | Si on le perd |
|---|---|---|---|
| **`restic.pass`** (clé maîtresse) | OdooGuard : `/etc/odooguard/restic.pass` | lire les fichiers ET la sauvegarde d'OdooGuard ; toute reprise (G5, B5), restauration sans OdooGuard (B2, B4) | **sauvegardes de fichiers et d'OdooGuard définitivement illisibles** |
| **`pgbackrest-cipher.pass`** (phrase des bases) | OdooGuard : `/etc/odooguard/pgbackrest-cipher.pass` | restaurer les bases **sans** OdooGuard (B2, B4) ; reprise « dépôts seulement » (G5) | sans elle et sans la sauvegarde d'OdooGuard : **bases illisibles** (elle est aussi dans la sauvegarde d'OdooGuard, donc récupérable avec `restic.pass`) |
| Compte et mot de passe du **NAS** (`//192.168.8.30/odoo`) | gestionnaire du NAS | lire les copies (B2, G5 depuis le NAS) | réinitialisation par l'administrateur du NAS |
| Comptes **admin du tableau de bord** d'OdooGuard | — | utiliser l'interface (après une reprise complète : ce sont les comptes de l'ancienne installation) | `sudo odooguard web-user add <nom>` en ligne de commande |
| Mots de passe **root** (ou sudo) de server01, d'OdooGuard, de la VM de test | systèmes | commandes de ce document, *Préparer la VM* (G4), reconstruction d'un serveur | réinitialisation par la console de l'ESXi |
| Accès à l'**ESXi** (et à Veeam s'il est utilisé) | — | brancher un disque USB sur une VM, recréer une VM, B6 | — |

**Inutile de les mettre de côté** (sauvegardés et chiffrés dans la sauvegarde d'OdooGuard,
récupérés avec `restic.pass`) : clés SSH d'OdooGuard, mot de passe de réplication
(`pgpass`), mots de passe SMTP, Telegram et NAS enregistrés dans OdooGuard, certificat
HTTPS (les comptes du tableau de bord sont aussi repris, mais il faut connaître leur mot
de passe pour se reconnecter : d'où la ligne du tableau). La configuration d'Odoo (`/etc/odoo/odoo.conf`, mot
de passe maître d'Odoo compris) est dans la sauvegarde des fichiers.

**Relever les deux secrets** (sur OdooGuard), pour les recopier sur la feuille :

```bash
sudo sh -c 'echo "restic.pass            : $(cat /etc/odooguard/restic.pass)"; echo "pgbackrest-cipher.pass : $(cat /etc/odooguard/pgbackrest-cipher.pass)"'
```

Les recopier **à l'identique** (64 caractères environ ; attention aux `0`/`O`, `l`/`1`,
`+`, `/`). Vérifier la feuille : un autre administrateur retape le secret dans un
fichier temporaire et compare (la commande doit afficher `IDENTIQUE`) :

```bash
read -rsp "restic.pass recopié : " x; echo; [ "$x" = "$(sudo cat /etc/odooguard/restic.pass)" ] && echo IDENTIQUE || echo DIFFÉRENT
```

À refaire si un secret change (réinstallation sans reprise). Les deux secrets ne changent
jamais d'eux-mêmes.

---

## Partie G — Depuis le tableau de bord (interface graphique)

`https://odooguard.lnhc.dz:8443` (ou `https://192.168.8.81:8443`). Chaque action est
exécutée par le service `odooguard-jobs` : on suit son avancement sur une page
« Travail n° … » qui se met à jour toute seule (elle peut être fermée sans interrompre
le travail). Tout est tracé dans *Audit*. Rôles : **opérateur** pour les copies et les
tests, **admin** pour remplacer une base, préparer la VM et la reprise.

### G1. Récupérer des données dans une copie (sans toucher à la production)

1. Bouton **Restaurer** (en haut de la page *État*) ou menu **Restaurer**.
2. **Base à restaurer** : `LNHC_Prod_2025`.
3. **Instant** : *État le plus récent* ou **Instant précis** (date et heure, à la seconde).
   La fenêtre possible est indiquée sous le champ ; les dates hors fenêtre sont grisées
   dans le calendrier. Elle commence à la plus ancienne sauvegarde complète présente :
   juste après l'installation, elle est courte et s'allonge d'une semaine chaque vendredi
   jusqu'à la rétention choisie. Plus ancien : historique du NAS (section A10).
4. **Destination** : *VM de test* ; laisser **Copie sous un nouveau nom, neutralisée** ;
   nom proposé automatiquement (`LNHC_Prod_2025_copie_AAAAMMJJ_HHMM`) ou à saisir.
5. **Pièces jointes** : laisser coché pour avoir aussi les fichiers joints.
6. **Étape suivante : vérifier** : relire le récapitulatif (base, instant, destination,
   neutralisation : *oui*), puis **Lancer la restauration**.
7. À la fin, la page du travail affiche le contrôle de la base (comptages, pièces
   jointes). Ouvrir `http://192.168.8.82:8069/web/login?db=<nom de la copie>` et
   récupérer les données (la bande rouge « Base de données neutralisée » est normale).

### G2. Remettre une base de production à un instant donné (admin)

Deux façons, dans **Restaurer** → base `LNHC_Prod_2025` → **Instant précis** (juste avant
l'incident) → **Destination** : *server01 - PRODUCTION* :

**a) Restaurer puis mettre en production** (recommandé : coupure minimale, contrôle avant bascule)

1. Choisir **Restaurer puis mettre en production** ; pièces jointes cochées.
2. **Étape suivante : vérifier** : le récapitulatif décrit le déroulement ; retaper
   `LNHC_Prod_2025`, puis **Restaurer et mettre en production**.
3. OdooGuard restaure la base **à côté** de la production, sous un nom temporaire
   (`LNHC_Prod_2025_restauree_<date>`), **fermée à Odoo** (aucune tâche planifiée ne peut
   y tourner) : **Odoo continue de fonctionner** pendant toute la restauration.
4. Contrôles automatiques (comptes, sociétés, pièces jointes lisibles). En cas
   d'anomalie : **arrêt, la production n'est pas touchée**, la base restaurée reste à côté
   pour examen.
5. Bascule automatique : Odoo arrêté, la production actuelle renommée
   `LNHC_Prod_2025_avant_restauration_<date>` (base et pièces jointes), la base restaurée
   prend le nom `LNHC_Prod_2025`, Odoo redémarré. La page du travail l'indique.
6. Contrôles de la partie C ; données saisies après l'instant choisi à ressaisir.

**b) Remplacer la base existante du même nom, sur place** (Odoo à arrêter avant, la base
est indisponible pendant toute la restauration) :

1. **Arrêter Odoo** sur server01 (pas de bouton dans l'interface, volontairement) :

   ```bash
   sudo -u odooguard ssh -i /etc/odooguard/ssh/id_agent root@192.168.8.80 odoo-stop
   ```

2. Choisir **Remplacer la base existante du même nom** ; vérifier ; retaper
   `LNHC_Prod_2025` ; **Lancer la restauration**.
3. À la fin, redémarrer Odoo, puis contrôles de la partie C :

   ```bash
   sudo -u odooguard ssh -i /etc/odooguard/ssh/id_agent root@192.168.8.80 odoo-start
   ```

**Écraser ou non** : pour une copie (G1), la case **Écraser la base de destination si
elle existe déjà** décide : décochée, une base du même nom n'est jamais touchée (la
restauration est refusée) ; cochée, l'existante est renommée
`…_avant_restauration_<date>` puis remplacée (VM de test : opérateur ; serveur de
production : admin et nom à retaper).

Dans tous les cas, l'ancienne base est intacte sous `…_avant_restauration_…` : pour
revenir en arrière, A9.

En ligne de commande, équivalent de a) :

```bash
sudo odooguard restore db --db LNHC_Prod_2025 --time "2026-11-22 14:30" --promote --force
```

### G3. Tester la restauration (preuve que les sauvegardes sont bonnes)

**Tests de restauration** → choisir la **VM de test** (la VM par défaut est présélectionnée)
→ **Lancer un test maintenant**. OdooGuard prépare la VM de
test (même version d'Odoo, modules, bibliothèques), restaure la base à « hier 16:00 »
avec ses pièces jointes, la neutralise, contrôle les comptages, les pièces jointes et la
page de connexion, puis envoie le rapport. Le test planifié fait la même chose chaque
semaine (page *Planification*).

### G4. Préparer une VM (de test, ou serveur neuf) à l'image de server01

**Plusieurs VM de test** peuvent être déclarées : **Réglages → VM de test** affiche une
carte par VM (la VM **par défaut** est marquée), et **+ Ajouter une VM de test**. La VM
par défaut reçoit le test planifié et est proposée en premier pour la préparation, les
tests à la main et les restaurations ; **Définir comme VM par défaut** en change ;
**Retirer cette VM** l'enlève d'OdooGuard (rien n'est touché sur la VM). Chaque VM se
prépare, se teste et se nettoie (bases de test) séparément : choisir sa carte d'abord.

Sur la carte de la VM : adresse et URL d'Odoo, **Enregistrer**, puis **Préparer la
VM automatiquement** : utilisateur SSH, son mot de passe et, si le compte n'a pas
`sudo`, le mot de passe root (utilisés une fois, jamais enregistrés). OdooGuard installe
PostgreSQL, **Odoo à la version exacte de server01** (paquet sauvegardé), les
bibliothèques Python, wkhtmltopdf et les modules, puis vérifie qu'Odoo répond.
Pour un serveur de production neuf : voir les précautions de A6, point 5.

### G5. Reprendre les sauvegardes sur une installation OdooGuard neuve (disque externe ou NAS)

Prérequis : OdooGuard installé (`install-odooguard.sh`, phases 2 et 3), un compte admin
du tableau de bord, et **`restic.pass`** (pli scellé). Sur la page *État*, un bandeau
« Nouvelle installation ? » mène à la page.

1. **Réglages → Reprise et sauvegarde d'OdooGuard**.
2. **Disque externe** : le brancher sur la VM OdooGuard (ESXi : *Modifier les paramètres
   → Ajouter un périphérique USB*), cliquer **Rechercher les disques et les
   sauvegardes**, puis **Monter (lecture seule)** sur la partition du disque (NTFS,
   exFAT, ext4…). Le disque système n'est jamais proposé ; rien n'est écrit sur le disque.
   **NAS** : le déclarer et le monter depuis la page *NAS*, puis **Rechercher**.
3. **Sauvegardes reconnues** : sur la ligne de l'emplacement (`…/OdooGuard` ou
   `…/odooguard`), saisir **restic.pass** et cliquer **Analyser**. Le résultat indique
   les bases trouvées, le nombre d'instantanés de fichiers et la date de la dernière
   sauvegarde d'OdooGuard (un message clair si `restic.pass` ne correspond pas).
4. **Type de reprise** :
   - **Complète** (si une sauvegarde d'OdooGuard est trouvée, recommandée) :
     configuration, secrets, comptes du tableau de bord, clés SSH, historique,
     planification, puis recopie des dépôts. server01 et la VM de test reconnaissent
     la nouvelle installation sans rien réautoriser si elle a **la même adresse IP** ;
   - **Dépôts seulement** (disque copié avant l'autosauvegarde) : saisir aussi la
     **phrase pgBackRest**.
5. Ressaisir **restic.pass**, taper **REPRENDRE**, cliquer **Lancer la reprise**.
   L'avancement s'affiche sur la page. Pendant la reprise, le tableau de bord s'arrête
   quelques instants : recharger la page. La recopie des dépôts peut durer plusieurs
   heures.
6. À la fin (« terminée ») : **se reconnecter** (après une reprise complète, avec les
   comptes de l'ancienne installation), vérifier *Sauvegardes* et *Historique*, lancer
   **Sauvegardes → Base : sauvegarde complète**, puis **Démonter** le disque (page
   *Reprise*) avant de le débrancher.

En cas d'échec, le journal s'affiche sur la page ; la configuration remplacée est
conservée dans `/etc/odooguard.avant-reprise-<date>`.

### G6. Bascule sur la VM de test (server01 en panne)

Plan de secours le plus rapide quand server01 est hors service : la VM de test devient la
production, avec une copie récente de la base.

1. **Restaurer** la base la plus récente sur la VM : *Restaurer* → instant « le plus récent »,
   destination la VM de test, copie neutralisée (par défaut). La neutralisation est
   **réversible** : ce qu'elle change est noté dans la base.
2. *VM de test* → *Actualiser la liste* → bouton 🌐 de la copie → *Basculer la
   production*. Choisir le nom de production (ex. `LNHC_Prod_2025`), l'adresse publique,
   puis saisir le nom de la base pour confirmer.
3. OdooGuard, automatiquement : arrête Odoo sur server01 s'il répond, met fin à la
   neutralisation (tâches planifiées, serveurs de messagerie, paiements comme en production,
   bandeau rouge retiré), renomme la base, protège la VM (plus aucune suppression de base),
   la déclare comme cible de production, envoie une notification critique.
4. Ensuite (page *Bascule de la production*, lien du bandeau) : rediriger les utilisateurs
   (DNS, pare-feu, proxy), vérifier les serveurs de messagerie dans Odoo, empêcher Odoo de
   redémarrer sur server01 (`systemctl disable --now odoo`), et reconfigurer les sauvegardes
   sur la VM (agent `install-server01.sh`, `[odoo] host`, `install-phase2.sh`).

Une copie neutralisée par une ancienne version d'OdooGuard (sans instantané) ne peut être
rétablie que de façon générique (toutes les tâches planifiées réactivées) : préférer une
nouvelle restauration.

### Ce qui reste en ligne de commande

Instance PostgreSQL entière (A3), réinstallation de fichiers, modules ou configuration
sur server01 (A4), reprise complète d'un serveur détruit (A6, A7), annulation (A9),
restauration sans OdooGuard (partie B) : opérations rares et lourdes, gardées en ligne
de commande avec confirmation explicite.

---

## Partie A — Avec OdooGuard

Toutes les commandes `odooguard` se lancent **sur la VM OdooGuard** (192.168.8.81). Les
restaurations A1 et A2 se font aussi depuis le tableau de bord : voir **G1** et **G2**
(même code, même journal).

### A1. Récupérer des données sans toucher à la production

Cas : une facture supprimée, un contact modifié, un paramétrage écrasé. On restaure une
**copie neutralisée** à côté de la production, de préférence sur la VM de test.

Tableau de bord : **Restaurer** → base `LNHC_Prod_2025` → instant → destination
*VM de test* → nouveau nom. Ou en ligne de commande :

```bash
sudo odooguard restore db --db LNHC_Prod_2025 --as LNHC_hier_1430 --time "hier 14:30" --target testvm
```

OdooGuard :
1. restaure l'instance sur sa zone de travail en ne gardant que cette base, rejoue les
   WAL jusqu'à l'heure demandée ;
2. transfère la base vers la VM de test ;
3. réinstalle le filestore de l'instantané le plus proche (au plus tard à cette heure) ;
4. neutralise la copie (courriels et tâches planifiées désactivés) ;
5. affiche un rapport : instant réellement atteint, comptages, pièces jointes lisibles.

Ouvrir `http://192.168.8.82:8069/web/login?db=LNHC_hier_1430`, retrouver les données,
puis les ressaisir ou les exporter (CSV) et les importer en production.

Sans VM de test, une copie sur server01 sous **un autre nom** est possible
(`--target odoo --as LNHC_hier_1430`) : elle est neutralisée de la même façon.

### A2. Remettre UNE base de production à un instant donné

Cas : la base est abîmée dans son ensemble. Tout ce qui a été saisi **après** l'instant
choisi est perdu (le noter, pour ressaisie).

1. **Arrêter Odoo** sur server01 (sinon les utilisateurs écrivent dans la base remplacée) :

   ```bash
   sudo -u odooguard ssh -i /etc/odooguard/ssh/id_agent root@192.168.8.80 odoo-stop
   ```

2. Restaurer, sans neutralisation (c'est la production) :

   ```bash
   sudo odooguard restore db --db LNHC_Prod_2025 --time "2026-11-22 14:30" --neutralize no --force
   ```

   Retaper `LNHC_Prod_2025` à la demande. L'ancienne base devient
   `LNHC_Prod_2025_avant_restauration_<date>`, l'ancien filestore aussi.

3. Redémarrer Odoo et contrôler (partie C) :

   ```bash
   sudo -u odooguard ssh -i /etc/odooguard/ssh/id_agent root@192.168.8.80 odoo-start
   ```

La clé d'OdooGuard n'ouvre aucun shell sur server01 : l'agent n'accepte que les verbes
autorisés (`odoo-stop`, `odoo-start`, `odoo-status`, …).

### A3. Remettre TOUTE l'instance PostgreSQL à un instant donné

Cas : corruption générale, PostgreSQL ne démarre plus. **Toutes les bases** de server01
reviennent à cet instant.

```bash
sudo odooguard restore cluster --target odoo --time "2026-11-22 14:30" --force
```

Odoo et PostgreSQL sont arrêtés ; l'ancien répertoire de données est renommé (il faut
l'espace disque d'une seconde copie) ; l'instance est restaurée et promue. OdooGuard
recrée le slot de réplication et lance une sauvegarde complète (nouvelle ligne
temporelle). Puis :

```bash
sudo -u odooguard ssh -i /etc/odooguard/ssh/id_agent root@192.168.8.80 odoo-start
```

Sans `--time` : dernier état connu (dernier WAL reçu).

### A4. Récupérer des fichiers : configuration, module, pièces jointes

**Extraction locale, sans risque** (sur OdooGuard, rien n'est modifié sur server01) :

```bash
sudo odooguard restore files --path /etc/odoo --time "hier 18:00" --out /srv/odooguard/staging/extraction
```

On récupère ensuite le fichier voulu dans `/srv/odooguard/staging/extraction`.

**Réinstallation sur server01** (l'existant est renommé, pas supprimé) :

| Quoi | `--path` |
|---|---|
| Configuration d'Odoo | `/etc/odoo` |
| Un dossier de modules | `/usr/lib/python3/dist-packages/odoo/lnhc` (ou `oca_17`, `extra-addons-17`, `ayrade_17`, `ayrade_payroll_17`) |
| Toutes les pièces jointes | `/var/lib/odoo/.local/share/Odoo/filestore` |

```bash
sudo odooguard restore files --path /usr/lib/python3/dist-packages/odoo/lnhc --time "hier 18:00" --push --target odoo --force
```

Puis redémarrer Odoo (`odoo-start`, voir A2). Pour **une seule** pièce jointe :
extraction locale du filestore de la base, puis copie du fichier voulu (son chemin est
donné par `ir_attachment.store_fname`) avec un compte administrateur.

### A5. Retour arrière après une mise à jour ratée (Odoo ou modules)

Cas : après une mise à jour du paquet Odoo, d'un module ou un `-u`, Odoo ne démarre
plus ou se comporte mal.

1. Noter l'heure **juste avant** la mise à jour. Arrêter Odoo (`odoo-stop`, voir A2).
2. **Paquet Odoo** (si Odoo a été mis à jour) : les 3 dernières versions installées sur
   server01 sont sauvegardées sur OdooGuard dans `/srv/odooguard/mirror/_paquets/`. Copier
   la version précédente sur server01 (compte administrateur), puis sur server01 :

   ```bash
   sudo apt-get install -y --allow-downgrades ./odoo_<version précédente>_all.deb && sudo apt-mark hold odoo
   ```

3. **Modules** (si des modules ont été mis à jour) : A4 avec `--time "<avant la mise à jour>"`
   pour chaque dossier concerné.
4. **Base** : si la mise à jour a modifié la base (mise à jour de modules, `-u`), la
   remettre à l'instant d'avant (A2). Sinon, ne pas y toucher.
5. Redémarrer Odoo et contrôler (partie C).

Conseil : essayer d'abord la mise à jour sur la VM de test (copie neutralisée) avant de
la faire en production.

### A6. Reprise complète sur un Debian neuf (server01 détruit)

1. **Figer les dernières secondes de WAL** (seulement si server01 est vraiment perdu) :

   ```bash
   sudo systemctl stop odooguard-walreceiver odooguard-walingest
   ```
   ```bash
   sudo odooguard wal-ingest --finalize-partial --force
   ```

2. **Installer Debian** de la même version que l'ancien server01 (voir
   `/srv/odooguard/mirror/var/lib/odooguard-export/system.txt`), avec la même adresse
   192.168.8.80 si possible.

3. **PostgreSQL 15** (dépôt pgdg) :

   ```bash
   sudo apt-get install -y postgresql-common
   ```
   ```bash
   sudo /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y
   ```
   ```bash
   sudo apt-get install -y postgresql-15
   ```

4. **Odoo, exactement à la version de l'ancien server01** : paquet sauvegardé par
   OdooGuard, `/srv/odooguard/mirror/_paquets/odoo_<version>_all.deb` (les anciennes
   versions ne sont plus téléchargeables chez Odoo). Le copier sur le nouveau serveur :

   ```bash
   sudo apt-get install -y ./odoo_17.0.*_all.deb && sudo apt-mark hold odoo && sudo systemctl stop odoo
   ```

5. **Bibliothèques Python** des modules, wkhtmltopdf : installer ce qui manque par
   rapport à l'ancien serveur. La liste est sur OdooGuard :
   `/srv/odooguard/mirror/var/lib/odooguard-export/pip-freeze-system.txt` (pip) et
   `dpkg-packages.tsv` (paquets `python3-*`, `wkhtmltox`). Après la restauration (point 7),
   le journal d'Odoo (`/var/log/odoo/odoo-server.log`) signale toute bibliothèque
   manquante (`ModuleNotFoundError: No module named 'xxx'`) : l'installer avec
   `sudo apt-get install python3-xxx`, sinon `sudo pip install --break-system-packages xxx==<version de la liste>`.

   Variante automatique : préparer le Debian neuf **comme une VM de test** (*Réglages →
   VM de test*, adresse provisoirement remplacée par celle du serveur neuf, puis
   *Préparer la VM*) : Odoo, Python et wkhtmltopdf y sont installés à l'identique. **Puis,
   impérativement**, avant de le mettre en production :
   - sur le serveur neuf : `sudo sed -i 's/^ALLOW_TEST_DROP=.*/ALLOW_TEST_DROP=no/' /etc/odooguard-agent.conf` ;
   - remettre l'adresse de la VM de test dans *Réglages → VM de test* ;
   - le point 7 remplace `/etc/odoo` par celui de la production (tâches planifiées et
     courriels réactivés) : vérifier ensuite que `max_cron_threads` n'est plus à `0` dans
     `/etc/odoo/odoo.conf`.

6. **Préparer le serveur pour OdooGuard** avec `install/install-server01.sh` (comme à
   l'installation), avec `IMPORT_PATHS` du point 0. Mettre à jour les `known_hosts` des
   deux côtés (la clé d'hôte a changé) :

   ```bash
   sudo -u odooguard ssh-keygen -R 192.168.8.80 && sudo -u odooguard sh -c 'ssh-keyscan 192.168.8.80 >> ~/.ssh/known_hosts'
   ```

7. **Restaurer** (instance PostgreSQL, puis `/etc/odoo`, modules et filestore, puis
   démarrage d'Odoo) :

   ```bash
   sudo odooguard restore full --target odoo --force
   ```

8. **Relancer la chaîne de sauvegarde** :

   ```bash
   sudo systemctl start odooguard-walreceiver.service && sudo systemctl start odooguard-backup-db@full.service
   ```

9. Contrôles (partie C).

### A7. Rançongiciel ou intrusion sur server01

1. **Isoler** server01 du réseau (débrancher la carte dans l'ESXi), **ne pas l'éteindre**
   si une analyse est prévue. Ne rien restaurer sur la machine compromise.
2. Les sauvegardes sont à l'abri : server01 n'a **aucun droit** d'écriture ni de
   suppression sur OdooGuard ni sur le NAS (modèle « pull »). Le vérifier quand même :

   ```bash
   sudo odooguard verify --level full
   ```

3. **Dater l'attaque** : premières anomalies (journal d'Odoo, page *Sécurité Odoo*
   d'OdooGuard : connexions échouées, comptes créés). Choisir un instant **antérieur**.
4. **Machine neuve** : suivre A6 avec `--time` :

   ```bash
   sudo odooguard restore full --target odoo --time "2026-11-22 03:00" --force
   ```

5. **Changer tous les secrets** : mots de passe Odoo (administrateur et utilisateurs),
   mot de passe maître d'Odoo (`admin_passwd`), mots de passe système, clés SSH.
6. Vérifier les comptes Odoo restaurés (page *Sécurité Odoo*, comptes créés avant
   l'instant choisi) avant de rouvrir l'accès.

### A8. Copie restaurée : « Internal Server Error » / « Unallowed to fetch files from addon »

Toutes les pages d'Odoo, connexion comprise, répondent « Internal Server Error » ; le
journal d'Odoo montre `Unallowed to fetch files from addon website_payment … not installed`.
Cause : des **règles d'interface** (table `ir_asset`) laissées actives par un module
désinstallé depuis ; les versions récentes d'Odoo 17 refusent alors de construire
l'interface.

- **Copies** : OdooGuard les désactive à la neutralisation ; le rapport du test le
  signale (« Règles d'interface orphelines »).
- **Production** : elle a les mêmes règles et tombera en panne à la prochaine mise à jour
  d'Odoo. Les désactiver (sauvegarde récente vérifiée, hors heures de travail), sur
  server01. Lister :

  ```bash
  cd / && sudo runuser -u postgres -- psql -d LNHC_Prod_2025 -c "SELECT a.id, d.module, a.path FROM ir_asset a JOIN ir_model_data d ON d.model='ir.asset' AND d.res_id=a.id JOIN ir_module_module m ON m.name=d.module WHERE a.active AND m.state<>'installed';"
  ```

  Après vérification de la liste, désactiver :

  ```bash
  cd / && sudo runuser -u postgres -- psql -d LNHC_Prod_2025 -c "UPDATE ir_asset a SET active=false FROM ir_model_data d, ir_module_module m WHERE d.model='ir.asset' AND d.res_id=a.id AND m.name=d.module AND a.active AND m.state<>'installed';"
  ```

### A9. Annuler une restauration faite par erreur

L'état d'avant est intact, sous le suffixe `_avant_restauration_AAAAMMJJ-HHMMSS`. Sur
server01, en root, Odoo arrêté :

```bash
sudo systemctl stop odoo
```

Base (remplacer la date) :

```bash
cd / && sudo runuser -u postgres -- psql -c 'ALTER DATABASE "LNHC_Prod_2025" RENAME TO "LNHC_Prod_2025_annulee"' -c 'ALTER DATABASE "LNHC_Prod_2025_avant_restauration_20261122-150000" RENAME TO "LNHC_Prod_2025"'
```

Filestore :

```bash
cd /var/lib/odoo/.local/share/Odoo/filestore && sudo mv LNHC_Prod_2025 LNHC_Prod_2025_annulee && sudo mv LNHC_Prod_2025_avant_restauration_20261122-150000 LNHC_Prod_2025
```

Dossier de fichiers (configuration, modules) : même principe avec `mv`. Instance entière
(A3) : `…/15/main.avant_restauration_<date>` à remettre à la place de `…/15/main`,
PostgreSQL arrêté. Puis :

```bash
sudo systemctl start odoo
```

### A10. Revenir à une date plus ancienne que la rétention d'OdooGuard (historique du NAS)

Si la page *Rétention* garde un historique long de la base sur le NAS (« un par semaine /
un par mois »), le NAS conserve des états complets du dépôt de la base au-delà des
semaines gardées sur OdooGuard. Chaque état permet de revenir à n'importe quel instant
des semaines qui précèdent sa date. Sur OdooGuard, en root :

```bash
sudo odooguard nas-history --dest nas1
```

Choisir l'état dont la date suit juste l'instant voulu, puis l'extraire (remplacer
`1a2b3c4d`). La commande affiche les sauvegardes qu'il contient et la commande de restauration :

```bash
sudo odooguard nas-history --dest nas1 --extract 1a2b3c4d
```

La restauration se fait **sur la VM de test**, jamais directement sur server01, avec
`--repo1-path` sur le répertoire extrait (sous `/srv/odooguard/staging`), comme en B2.
Supprimer le répertoire extrait ensuite.

---

## Partie B — SANS OdooGuard

OdooGuard n'est qu'un chef d'orchestre : pgBackRest et restic sont des outils standard,
et chaque copie NAS est un dépôt complet et autonome. Il faut les **deux secrets du pli
scellé**.

### B1. La VM OdooGuard fonctionne, mais la commande `odooguard` est en panne

Inventaire, sur OdooGuard :

```bash
sudo -u odooguard pgbackrest --stanza=lnhc info
```
```bash
sudo -u odooguard env RESTIC_PASSWORD_FILE=/etc/odooguard/restic.pass restic -r /srv/odooguard/restic snapshots
```

Restauration de l'instance, à lancer **sur server01** (sa configuration pgBackRest
pointe déjà vers OdooGuard, en lecture seule) :

```bash
sudo systemctl stop odoo postgresql@15-main
```
```bash
sudo mv /var/lib/postgresql/15/main /var/lib/postgresql/15/main.avant_restauration
```
```bash
sudo install -d -o postgres -g postgres -m 700 /var/lib/postgresql/15/main
```
```bash
sudo -u postgres pgbackrest --stanza=lnhc --type=time --target="2026-11-22 14:30:00+01" --target-action=promote restore
```
```bash
sudo systemctl start postgresql@15-main
```

Attendre que `select pg_is_in_recovery()` renvoie `f`, puis :

```bash
sudo systemctl start odoo
```

Filestore d'une base, restauré sur OdooGuard puis copié sur server01 :

```bash
sudo -u odooguard env RESTIC_PASSWORD_FILE=/etc/odooguard/restic.pass restic -r /srv/odooguard/restic restore latest --target /srv/odooguard/staging/fs --include /srv/odooguard/mirror/var/lib/odoo/.local/share/Odoo/filestore/LNHC_Prod_2025
```
```bash
sudo rsync -a /srv/odooguard/staging/fs/srv/odooguard/mirror/var/lib/odoo/.local/share/Odoo/filestore/LNHC_Prod_2025/ root@192.168.8.80:/var/lib/odoo/.local/share/Odoo/filestore/LNHC_Prod_2025/
```

(la clé de l'agent n'autorise pas ce `rsync` : utiliser un compte administrateur), puis
sur server01 :

```bash
sudo chown -R odoo:odoo /var/lib/odoo/.local/share/Odoo/filestore/LNHC_Prod_2025
```

### B2. La VM OdooGuard est perdue : restauration depuis le NAS

Perte de données maximale : **1 h** (copie horaire). Sur le serveur Odoo à reconstruire
(Debian, PostgreSQL 15, Odoo installés, voir A6 points 2 à 5 ; le paquet Odoo est dans
l'instantané restic, voir plus bas) :

```bash
sudo apt-get install -y cifs-utils restic pgbackrest
```
```bash
sudo mkdir -p /mnt/nas && sudo mount -t cifs //192.168.8.30/odoo /mnt/nas -o username=<compte>,ro,vers=3.0
```

Copier le dépôt en local (recommandé : le NAS est lent) :

```bash
sudo rsync -a /mnt/nas/odooguard/pgbackrest/ /var/lib/pgbackrest-repo/
```

Configuration pgBackRest temporaire. **Phrase de chiffrement : pli scellé.**

```bash
sudo tee /etc/pgbackrest/pgbackrest.conf >/dev/null <<'EOF'
[global]
repo1-path=/var/lib/pgbackrest-repo
repo1-cipher-type=aes-256-cbc
repo1-cipher-pass=<pgbackrest-cipher.pass>
[lnhc]
pg1-path=/var/lib/postgresql/15/main
EOF
```
```bash
sudo chown -R postgres:postgres /var/lib/pgbackrest-repo && sudo chmod 640 /etc/pgbackrest/pgbackrest.conf
```
```bash
sudo -u postgres pgbackrest --stanza=lnhc info
```
```bash
sudo systemctl stop postgresql@15-main
```
```bash
sudo -u postgres pgbackrest --stanza=lnhc --delta --type=default restore
```

Pour un instant précis, ajouter : `--type=time --target="AAAA-MM-JJ HH:MM:SS+01" --target-action=promote`.

```bash
sudo systemctl start postgresql@15-main
```

Fichiers (filestore, `/etc/odoo`, modules, paquet Odoo). **Mot de passe restic : pli scellé.**

```bash
sudo restic -r /mnt/nas/odooguard/restic snapshots
```
```bash
sudo restic -r /mnt/nas/odooguard/restic restore latest --target /tmp/restore
```

Le paquet Odoo exact est dans `/tmp/restore/srv/odooguard/mirror/_paquets/`. Puis :

```bash
sudo rsync -a /tmp/restore/srv/odooguard/mirror/var/lib/odoo/.local/share/Odoo/filestore/ /var/lib/odoo/.local/share/Odoo/filestore/
```
```bash
sudo rsync -a /tmp/restore/srv/odooguard/mirror/etc/odoo/ /etc/odoo/
```
```bash
sudo rsync -a /tmp/restore/srv/odooguard/mirror/usr/lib/python3/dist-packages/odoo/ /usr/lib/python3/dist-packages/odoo/
```
```bash
sudo chown -R odoo:odoo /var/lib/odoo /etc/odoo && sudo systemctl start odoo
```

Ensuite : réinstaller OdooGuard (B5) pour retrouver les sauvegardes.

### B3. Ancien format (transition)

Tant que `odoo_backup.sh` tourne en parallèle, `odoo_restore.sh --db-only --db X --as Y --force`
reste utilisable sur ses propres archives.

### B4. Depuis le disque hors ligne (tout le reste est perdu)

Le disque contient, sous `OdooGuard\`, la même arborescence qu'un NAS (`pgbackrest\`,
`restic\`, `MANIFEST.*`). Perte de données : jusqu'à la date de la copie
(`OdooGuard\DERNIERE_COPIE.txt`).

1. Brancher le disque sur le futur serveur Odoo (ou tout Linux), repérer la partition
   (`lsblk`), la monter en lecture seule :

   ```bash
   sudo mkdir -p /mnt/g && sudo mount -t ntfs3 -o ro /dev/sdX1 /mnt/g
   ```

2. Vérifier que la copie est complète (ne doit rien afficher) :

   ```bash
   cd /mnt/g/OdooGuard && while IFS=$'\t' read -r f n; do [ "$(stat -c %s "$f" 2>/dev/null)" = "$n" ] || echo "ABSENT/DIFFÉRENT : $f"; done < MANIFEST.files.tsv
   ```

3. Copier le dépôt pgBackRest en local, puis suivre B2 à partir de « Configuration
   pgBackRest temporaire », avec restic sur `-r /mnt/g/OdooGuard/restic` :

   ```bash
   sudo rsync -a /mnt/g/OdooGuard/pgbackrest/ /var/lib/pgbackrest-repo/
   ```

Sans Linux : partager `G:\OdooGuard` en lecture seule depuis un poste Windows et le
monter en CIFS sur le serveur à reconstruire.

**Plus simple, si une VM OdooGuard neuve peut être installée** : brancher le disque sur
elle et suivre **B5** par le tableau de bord (*Réglages → Reprise*) : tout est repris,
y compris la possibilité de restaurer ensuite avec OdooGuard (partie A).

### B5. Réinstaller OdooGuard et reprendre les sauvegardes existantes

OdooGuard se sauvegarde lui-même chaque nuit (02:47, page *Planification*,
« OdooGuard lui-même ») : configuration, phrase pgBackRest, mots de passe (SMTP,
Telegram, NAS, réplication), comptes du tableau de bord, certificat, **clés SSH**,
historique, planification. Cette sauvegarde est chiffrée par `restic.pass` et
recopiée sur le NAS avec les autres. Une installation neuve reprend donc **tout**,
avec **un seul secret** : `restic.pass` (pli scellé). Les clés SSH étant reprises,
server01 et la VM de test reconnaissent la nouvelle installation sans rien
réautoriser (si elle a la **même adresse IP** : la clé n'est acceptée que depuis elle).

1. Ubuntu 24.04, même adresse (192.168.8.81) et même nom que l'ancienne VM, disque d'au
   moins 1 To pour `/srv/odooguard`, sources d'OdooGuard dans `/root/odooguard-src`.

2. **Avant l'installation**, remettre `restic.pass` (sinon l'installation en crée un
   nouveau, incapable de lire les anciennes sauvegardes) :

   ```bash
   sudo install -d -m 700 /etc/odooguard && sudo sh -c 'umask 077; printf "%s" "<restic.pass du pli scellé>" > /etc/odooguard/restic.pass'
   ```

3. Installer OdooGuard normalement (`install/install-odooguard.sh`, puis phases 2 et 3).

4. **Reprendre depuis le tableau de bord** : *Réglages → Reprise et sauvegarde
   d'OdooGuard* (un bandeau « Nouvelle installation ? » y mène aussi depuis l'État).
   1. brancher le **disque externe** sur la VM (ESXi : *Ajouter un périphérique USB*) puis
      **Rechercher les disques et les sauvegardes** ; **Monter (lecture seule)** la
      partition (NTFS, exFAT, ext4…). Un NAS se monte depuis la page *NAS* ;
   2. dans *Sauvegardes reconnues*, saisir `restic.pass` (pli scellé) et **Analyser** :
      bases, nombre d'instantanés, date de la dernière sauvegarde d'OdooGuard ;
   3. choisir **Complète** (configuration, comptes, clés, historique, puis dépôts) ou
      **Dépôts seulement** (disque sans sauvegarde d'OdooGuard : saisir alors aussi la
      phrase pgBackRest), taper `REPRENDRE`, **Lancer la reprise** ; l'avancement
      s'affiche sur la page (le tableau de bord s'arrête quelques instants pendant la
      reprise ; après une reprise complète, se reconnecter avec les comptes de
      l'ancienne installation) ;
   4. **Démonter** le disque à la fin.

   **Ou en ligne de commande** : OdooGuard reconnaît la sauvegarde, montre ce qu'il a trouvé et demande
   de taper `REPRENDRE`. Depuis le NAS (monté en lecture seule le temps de la reprise) :

   ```bash
   sudo odooguard recover --from //192.168.8.30/odoo --smb-user <compte du NAS>
   ```

   Depuis un disque USB ou un NAS déjà monté, sans `--from` : recherche automatique
   dans `/mnt`, `/media` et `/srv/odooguard`, la sauvegarde la plus récente est retenue :

   ```bash
   sudo odooguard recover
   ```

   `--dry-run` : reconnaître seulement, sans rien changer.

   La reprise restaure la configuration (l'ancienne est gardée en
   `/etc/odooguard.avant-reprise-<date>`), réinjecte la phrase pgBackRest, restaure
   l'historique, les empreintes SSH et la planification, **recopie les dépôts** (bases
   et fichiers, avec tout leur historique : long), puis relance les services.

5. Contrôler :

   ```bash
   sudo odooguard list all && sudo odooguard status
   ```

   Puis lancer une sauvegarde complète (page *Sauvegardes*).

Sans autosauvegarde (installation antérieure à cette fonction) : remettre aussi
`pgbackrest-cipher.pass` au point 2, recopier les dépôts à la main
(`/mnt/odooguard/nas1/odooguard/{pgbackrest,restic}/` vers `/srv/odooguard/`), puis
réautoriser la nouvelle clé SSH sur server01 (`install/install-server01.sh`) et sur la
VM de test (*Préparer la VM* avec un compte et son mot de passe).

### B6. Dernier recours : restauration Veeam de la VM entière

Si Veeam sauvegarde les VM : restaurer la VM server01 (ou OdooGuard) entière depuis
Veeam, puis, une fois démarrée, ramener la base au plus près de l'incident avec A2 ou
A3 (les WAL d'OdooGuard sont plus récents que l'image Veeam).

---

## Partie C — Après toute restauration

**Contrôles** (cocher) :

- [ ] `http://192.168.8.80:8069/web/login` répond ;
- [ ] un utilisateur se connecte ; les dernières factures attendues sont présentes ;
- [ ] une **pièce jointe** s'ouvre (filestore) ;
- [ ] l'impression **PDF** d'une facture fonctionne (wkhtmltopdf) ;
- [ ] les courriels partent (en production seulement : la base n'est **pas** neutralisée) ;
- [ ] OdooGuard : `sudo odooguard status`, puis tableau de bord au vert dans l'heure ;
- [ ] une **sauvegarde complète** a été lancée (automatique après A3 ; sinon page
  *Sauvegardes* → « Base : sauvegarde complète »).

**Nettoyage** (une fois la production validée par les utilisateurs, quelques jours
après) : supprimer les `…_avant_restauration_…` sur server01 (bases, filestore,
dossiers) et les copies inutiles sur la VM de test.

**Compte rendu** : fiche de suivi complétée, cause de l'incident, données à ressaisir,
amélioration à apporter. Le journal d'audit d'OdooGuard garde la trace de chaque
opération.

---

## Annexe 1 — Où sont les sauvegardes

| Quoi | Sur OdooGuard | Sur le NAS (`//192.168.8.30/odoo`) |
|---|---|---|
| Bases (pgBackRest, chiffré) | `/srv/odooguard/pgbackrest` | `odooguard/pgbackrest` |
| Fichiers (restic, chiffré) | `/srv/odooguard/restic` | `odooguard/restic` |
| Miroir clair des fichiers | `/srv/odooguard/mirror` | (dans restic) |
| Paquet Odoo exact | `/srv/odooguard/mirror/_paquets` | (dans restic) |
| Inventaire de server01 (versions, pip, paquets) | `/srv/odooguard/mirror/var/lib/odooguard-export` | (dans restic) |
| Historique long des bases (si activé) | — | dans `odooguard/restic`, étiquette `odooguard-pgarchive` |
| Sauvegarde d'OdooGuard lui-même (configuration, secrets sauf `restic.pass`, historique, clés) | instantanés restic marqués `odooguard-self` | (dans restic) |
| Secret maître | `/etc/odooguard/restic.pass` | **jamais** : pli scellé |
| Journal d'audit | `/var/log/odooguard/audit.log` | — |

Rétention (page *Rétention*), différente sur OdooGuard et sur le NAS :
* OdooGuard : bases, 4 semaines (restauration à la seconde près sur toute la période) ;
  fichiers, 48 instantanés horaires, 14 quotidiens, 8 hebdomadaires, 12 mensuels ;
* NAS : la copie des bases suit OdooGuard, et l'historique long (A10) garde en plus un
  état par semaine / par mois ; fichiers, au moins autant d'instantanés qu'OdooGuard
  (valeurs propres au NAS).

## Annexe 2 — Commandes utiles

```bash
sudo odooguard status
```
```bash
sudo odooguard list all
```
```bash
sudo odooguard verify --level quick
```
```bash
sudo odooguard restore-test
```
```bash
sudo -u odooguard ssh -i /etc/odooguard/ssh/id_agent root@192.168.8.80 odoo-status
```

## Annexe 3 — Fiche de suivi d'incident

| | |
|---|---|
| Date et heure de détection | |
| Constaté par | |
| Description | |
| Dernière heure où tout était correct | |
| Procédure suivie (A1…B6) | |
| Instant restauré (`--time`) | |
| Heure de début / de fin | |
| Données à ressaisir (après l'instant restauré) | |
| Contrôles de la partie C faits par | |
| Copies `_avant_restauration_` supprimées le | |
