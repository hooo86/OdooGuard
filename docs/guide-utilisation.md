# Guide d'utilisation du tableau de bord

Ce guide décrit le tableau de bord d'OdooGuard (`https://odooguard.lnhc-dz.com`, ou
`https://192.168.8.81`) page par page :
ce qu'on y voit, ce qu'on peut y faire et qui peut le faire. Les procédures d'urgence
sont dans la **procédure de restauration** ; l'installation, dans les guides des phases 1
à 3.

## 1. Rôles

| Rôle | Peut |
|---|---|
| **lecteur** | tout consulter (état, sauvegardes, historique, tests, alertes, sécurité, activité, audit, réglages) |
| **operateur** | en plus : lancer une sauvegarde ou un test, restaurer une **copie** (sans écraser), neutraliser une copie sur la VM de test, acquitter une alerte |
| **admin** | en plus : remplacer une base (y compris en production), basculer la production, modifier tous les réglages, gérer les comptes, retirer une alerte, supprimer des notifications |

Chaque action est exécutée par le service `odooguard-jobs`, qui revérifie les droits et
les paramètres, puis tracée dans l'**Audit**. Les opérations destructives demandent de
saisir le nom exact de la base visée.

## 2. Menus

| Menu | Contenu |
|---|---|
| **État** | état global, composants (base, WAL, fichiers, copies NAS, vérifications, test de restauration, sauvegarde d'OdooGuard), utilisateurs connectés à Odoo, stockage, services ; perte de données possible en ce moment (RPO) |
| **Sauvegardes** | liste des sauvegardes de la base et des fichiers ; lancer une sauvegarde à la demande |
| **Historique** | toutes les exécutions, filtrables (type, état, période), avec leur journal |
| **Planification** | horaires de chaque sauvegarde, copie, vérification et test ; fuseau horaire |
| **Tests de restauration** | rapports hebdomadaires ; lancer un test ; ignorer un avertissement |
| **Restaurer** | assistant de restauration d'une base à un instant précis |
| **Alertes** | problèmes en cours (acquitter, retirer) et notifications envoyées |
| **Sécurité Odoo** | connexions échouées et réussies, adresses IP, comptes Odoo créés ou supprimés |
| **Activité Odoo** | événements métier : modules, employés, contrats, paie, factures, paiements |
| **Audit** | qui a fait quoi, quand, depuis quelle adresse |
| **Documentation** | ce guide et les autres documents, consultables et imprimables |
| **Réglages** | bases, rétention, VM de test, surveillance, activité Odoo, notifications, reprise, utilisateurs, NAS |

## 3. Alertes

Une alerte est un **problème en cours** (sauvegarde en retard, NAS absent, service
arrêté, relevé impossible...). Elle est envoyée à son apparition, rappelée tant qu'elle
dure (réglage « rappel » des notifications), et un message « retour à la normale » part
quand elle disparaît.

- **Acquitter** (opérateur) : « je m'en occupe ». Plus de rappel tant que le niveau ne
  change pas ; une aggravation, puis la résolution, sont toujours signalées.
  **Désacquitter** reprend les rappels. Une alerte acquittée ne compte plus dans
  l'**état global** du tableau de bord (badge « acquittée ») ; elle y revient si son
  niveau change.
- **Retirer** (corbeille, admin) : efface l'alerte de la liste. **Si le problème
  persiste, elle réapparaît au contrôle suivant (5 min)** : retirer ne corrige rien.

Sous la liste, **Notifications envoyées** : chaque message, ses canaux et leur résultat
(ok / erreur), avec filtres et suppression.

**Barre du haut** (toutes les pages) : le titre de la page et la pastille « N problème(s) en
cours » (lien vers la page Alertes), puis, à droite, le mode clair / sombre, la cloche et le
menu du compte.

- **Cloche** : le nombre de notifications non lues (actualisé chaque minute). Un clic ouvre
  ou ferme le **panneau de notifications ancré à droite** ; il reste ouvert d'une page à
  l'autre (mémorisé dans le navigateur ; sur téléphone, il se superpose et se ferme par Échap
  ou un clic à l'extérieur). Onglets **Toutes** (alertes en cours épinglées en tête, puis
  les dernières notifications), **Non lues** et **Alertes** ; **Acquitter** pour un
  opérateur ou un admin. Ouvrir le panneau ne marque rien comme lu : **Tout marquer comme lu**
  remet le compteur à zéro, pour soi seul (le journal de la page Alertes est conservé).
  « N au total » ouvre la page Alertes.
- **Menu du compte** (initiales, nom, rôle) : **Mon profil** (identifiant, rôle et
  changement de son propre mot de passe : mot de passe actuel, puis le nouveau deux fois,
  12 caractères minimum ; appliqué par odooguard-jobs et tracé dans l'audit), puis, pour un
  admin, **Préférences d'alerte** (page Notifications) et **Utilisateurs et accès**, et
  **Déconnexion**.
- Bas de la barre latérale : **Surveillance active** (point vert) tant que l'état est
  régénéré, **Surveillance interrompue** (point rouge) s'il ne l'a pas été depuis plus de
  15 minutes (vérifier odooguard-status.timer).

## 4. Tests de restauration

Chaque samedi, la base de production est restaurée sur la VM de test à « hier 16:00 »,
neutralisée, Odoo est démarré et la copie est contrôlée (voir la phase 3 pour le détail
des contrôles). Le rapport part par e-mail / Telegram et reste consultable.

**Ignorer à l'avenir** (admin), sur un contrôle en avertissement : il est affiché
« ignoré » et ne compte plus dans le résultat, **y compris dans les rapports déjà
enregistrés**. **Ne plus ignorer** le rétablit partout. Un échec (critique) n'est jamais
ignoré.

« Arrêt au bon instant » en avertissement : le journal de PostgreSQL ne contenait pas la
fin du rejeu ; le détail montre alors les lignes du journal sur le rejeu, à examiner
avant de l'ignorer.

## 5. VM de test

**Réglages → VM de test** : une ou plusieurs VM (nom, adresse, VM par défaut), test de
connexion, préparation automatique (même version d'Odoo et mêmes modules que server01),
liste des bases présentes sur chaque VM.

### 5.1 Neutraliser une copie

Bouton **bouclier** sur une base de la VM (opérateur). La neutralisation est celle
d'Odoo (tâches planifiées, serveurs de courrier, paiements, etc. désactivés, bandeau
rouge « base de test »), complétée par OdooGuard. Elle est **réversible** : OdooGuard
garde un instantané de ce qu'il a changé (table `odooguard_neutralization` de la copie).

### 5.2 Basculer la production sur la VM de test

À n'utiliser que si server01 est durablement indisponible. Bouton **globe** sur une base
de la VM (admin), puis page de confirmation (saisir le nom exact de la base).

Étapes exécutées :

1. Odoo est arrêté sur server01 (si joignable et si demandé), pour éviter deux
   productions ;
2. la neutralisation est **annulée** : tâches planifiées, serveurs de courrier et
   paiements réactivés à l'identique, bandeau rouge supprimé, adresse du site
   (`web.base.url`) mise à jour ;
3. la base est renommée (nom de production par défaut) et ouverte aux connexions ;
4. la VM passe en rôle « production » : elle n'accepte plus de suppression de base ;
5. OdooGuard la traite comme la production (surveillance, notifications) et un bandeau
   « Production basculée » apparaît en haut de toutes les pages.

La page **Bascule effectuée** liste ce qu'il reste à faire à la main (redirection des
utilisateurs, DNS, sauvegardes de la nouvelle production, retour sur server01).
Procédure complète : *restauration*, section G6.

## 6. Activité Odoo

Relevé toutes les 5 minutes, **en lecture seule**, de chaque base suivie : installation,
désinstallation et mise à jour de modules ; employés ajoutés, archivés, supprimés ;
contrats créés, supprimés, salaire de base et rubriques modifiés ; bulletins de paie
validés remis en brouillon ou supprimés ; factures validées modifiées, remises en
brouillon, supprimées ; encaissements et décaissements ; **comptes bancaires** ;
modèles supplémentaires choisis.

**Comptes bancaires** (famille « Comptes bancaires », module `account`) : tous les comptes
d'Odoo (fournisseurs, clients, employés, société) sont suivis.

| Événement | Niveau |
|---|---|
| Compte bancaire ajouté (indique si les paiements sortants sont autorisés) | avertissement |
| Compte bancaire modifié : numéro, titulaire, partenaire, banque, archivé / réactivé, paiements sortants autorisés / retirés | critique |
| Compte bancaire supprimé | avertissement |
| Compte bancaire de paie d'un employé changé (fiche employé, ancien → nouveau compte) | critique |

Le numéro n'est jamais transmis ni conservé en clair : seuls ses 4 derniers caractères
(« …7890 ») et une empreinte quittent server01. Un chiffre changé au milieu du numéro est
donc détecté, même si la fin est identique (« numéro …7890 → …7890 »). Pour être prévenu,
cocher ces types dans un groupe (par exemple la comptabilité et la direction), ou le module
`account` ; sinon ils partent aux destinataires par défaut (type « metier »).

Chaque événement indique la base, l'enregistrement, l'auteur (compte Odoo), le détail du
changement, le **module Odoo** concerné et les groupes prévenus. La page **Activité Odoo**
filtre par famille, type, module, niveau, base, période et texte.

**Réglages → Activité Odoo** :

- activer ou suspendre le relevé ;
- types d'événements notifiés (aucun coché = tous) ;
- montant minimal des encaissements / décaissements notifiés ;
- **modèles supplémentaires** (noms techniques, ex. `hr.contract.line`,
  `hr.contract.var`, `hr.contract.regle`) : leurs créations, modifications et suppressions
  sont suivies. Les lignes du contrat (`hr.contract.*`) sont signalées comme
  modifications du contrat (« rubrique ») ;
- envoi aux destinataires par défaut des événements qu'aucun groupe ne reçoit.

## 7. Notifications et groupes de destinataires

### 7.1 Canaux et types

**Réglages → Notifications** (admin) : serveur SMTP, bot Telegram, niveau minimal
(avertissement ou critique), rappel, message « résolu », boutons de test.

Tableau **Quoi envoyer, et par quel canal** : une ligne par type de notification d'OdooGuard
(échec de sauvegarde, service OdooGuard en échec, état des sauvegardes, espace disque,
service arrêté, connexions Odoo échouées, connexions échouées sur 24 h, débit des NAS, comptes Odoo, activité Odoo
sans groupe, rapport du test de restauration, une ligne par NAS) :

- **E-mail / Telegram** : envoi aux destinataires généraux ; décocher les deux = journal
  système seulement ;
- **Groupes de destinataires** : les groupes cochés reçoivent **aussi** ce type, sur leurs
  propres canaux et adresses. Pour réserver un type à un groupe : décocher E-mail et
  Telegram, cocher le groupe.

Un destinataire présent dans les réglages généraux et dans un groupe ne reçoit le message
qu'une fois. Le niveau minimal s'applique aussi aux groupes.

### 7.2 Groupes

Créés depuis **Réglages → Notifications → Nouveau groupe** (ou Activité Odoo → Réglages).
Un groupe a :

| Champ | Rôle |
|---|---|
| Identifiant, nom affiché, actif | `info` / « Informatique » ; un groupe suspendu ne reçoit rien |
| Canaux, adresses e-mail, conversations Telegram | vides = adresses générales |
| **Notifications d'OdooGuard reçues** | types de la section 7.1 (même réglage que la colonne « Groupes ») |
| **Modules Odoo** | le groupe reçoit **tous** les événements d'activité de ces modules (factures, bulletins, contrats, rubriques..., et l'installation / désinstallation du module) ; champ libre pour d'autres noms techniques |
| Événements de l'activité Odoo | types reçus quel que soit le module |
| Bases | aucune = toutes |

Exemple :

| Groupe | Notifications d'OdooGuard | Modules Odoo |
|---|---|---|
| Informatique | échecs, services, espace disque, NAS, test de restauration | — (types « module installé / désinstallé ») |
| Paie | — | `hr_payroll` et le module de paie spécifique |
| Comptabilité | — | `account` |
| RH | — | `hr`, `hr_contract` |
| Direction | connexions échouées, comptes Odoo | — (types « facture validée modifiée », « bulletin validé supprimé ») |

Bouton **Envoyer un message de test** sur la fiche du groupe. Un groupe supprimé est
retiré de tous les types.

## 8. Rétention

**Réglages → Rétention** (admin). Quatre rubriques : la base et les fichiers, sur OdooGuard
et sur les NAS. Une restauration complète d'Odoo demande la base **et** le filestore
(pièces jointes, images) du même moment : les durées doivent donc être harmonisées.

**Sur OdooGuard**
- **base de données** : nombre de sauvegardes complètes (une par semaine, le vendredi à
  01:00) et différentielles conservées. Le journal des transactions (WAL) est copié en
  continu : restauration **à la seconde près** depuis la plus ancienne complète. Avec
  N complètes, la fenêtre va de N−1 à N semaines (une complète n'est supprimée qu'après
  la réussite de la suivante) ;
- **fichiers** (filestore, modules, configuration) : instantanés horaires, journaliers,
  hebdomadaires, mensuels. « 48 / 15 / 0 / 0 » = un par heure sur 2 jours, puis un par
  jour sur 15 jours, rien au-delà. 0 = ligne désactivée. Chaque ligne compte à partir
  d'aujourd'hui, indépendamment des autres (12 mensuels = 12 mois en arrière).

**Sur les NAS**
- **base de données** : la copie sur le NAS est un **miroir** du dépôt d'OdooGuard (même
  rétention, restaurable directement). Pour remonter plus loin, un état de cette copie
  est enregistré **une fois par jour** et conservé « un par semaine pendant N semaines »
  et « un par mois pendant M mois ». Chaque état contient lui-même la fenêtre d'OdooGuard :
  la couverture est d'environ **N semaines + la fenêtre d'OdooGuard** (ou M mois + la
  fenêtre), à la seconde, sans trou. 0 et 0 = pas d'historique long ;
- **fichiers** : instantanés conservés sur le NAS, **au moins autant** qu'OdooGuard pour
  chaque ligne (sinon la copie horaire y remettrait ceux supprimés ; la page le refuse).

**Règles d'harmonisation**
1. Fichiers sur OdooGuard ≥ fenêtre de la base sur OdooGuard : 5 complètes ≈ 5 semaines
   → au moins **35 journaliers**. Sinon, au-delà, les pièces jointes ne sont plus que sur
   le NAS (et perdues si le NAS l'est).
2. Fichiers sur le NAS ≈ couverture de la base sur le NAS. Sinon, au-delà, la base est
   restaurable mais sans ses pièces jointes.

Réglage recommandé « 5 semaines sur OdooGuard, 3 mois sur le NAS » :

| Rubrique | Valeurs | Couverture |
|---|---|---|
| OdooGuard, base | 5 complètes / 7 différentielles | 4 à 5 semaines, à la seconde |
| OdooGuard, fichiers | 48 / 35 / 0 / 0 | 2 jours à l'heure, puis 5 semaines au jour |
| NAS, base | 8 semaines / 0 mois | 8 + 5 = 13 semaines (≈ 3 mois), à la seconde |
| NAS, fichiers | 48 / 92 / 0 / 0 | 92 jours (≈ 3 mois) au jour |

Ce qui est alors restaurable, selon l'ancienneté :

| Ancienneté | Base | Fichiers | Source |
|---|---|---|---|
| 0 à 2 jours | à la seconde | à l'heure | OdooGuard |
| 2 jours à 5 semaines | à la seconde | au jour | OdooGuard (ou NAS) |
| 5 semaines à 3 mois | à la seconde | au jour | NAS |

Variante « un an d'archive sur le NAS » (OdooGuard inchangé) :

| Rubrique | Valeurs | Couverture |
|---|---|---|
| NAS, base | 12 semaines / 12 mois | ≈ 13 mois, à la seconde |
| NAS, fichiers | 48 / 92 / 26 / 12 | 3 mois au jour, 6 mois à la semaine, 12 mois au mois |

Au-delà de 3 mois, le filestore restauré est alors celui de la semaine ou du mois le plus
proche de l'instant choisi. Place à prévoir sur le NAS : à peu près une sauvegarde
complète de la base par mois conservé, plus les pièces jointes ajoutées dans l'année.

**Montée en charge après l'installation** (ou un nouveau dépôt) : les durées ci-dessus sont
des **maximums**, atteints au fil des semaines. Le calendrier de **Restaurer → Instant
précis** commence à la plus ancienne complète présente (les dates antérieures sont grisées) ;
il gagne une semaine chaque vendredi, jusqu'à la (N+1)e complète, qui fait supprimer la
première : la fenêtre glisse ensuite entre N−1 et N semaines. Il en va de même pour les
instantanés de fichiers et l'historique du NAS.

Les fichiers de sauvegarde ne changent jamais une fois écrits et sont dédupliqués : un
état ou un instantané ne coûte que ce qui a changé. Une rétention réduite supprime
définitivement les sauvegardes au-delà (à la prochaine sauvegarde, copie ou maintenance
hebdomadaire).

Historique de la base sur le NAS, en ligne de commande sur OdooGuard :

```bash
sudo odooguard nas-history --dest nas1
```

```bash
sudo odooguard nas-history --dest nas1 --extract 1a2b3c4d
```

La seconde commande extrait un état et affiche la commande de restauration
(procédure de restauration, section A10).

## 9. Surveillance, sécurité, stockage

**Réglages → Surveillance** : seuils d'espace disque (OdooGuard, serveur Odoo, NAS),
services surveillés, seuil de connexions Odoo échouées, alerte sur les changements de
comptes Odoo. **Connexions échouées sur 24 h** : le seuil (10 par défaut, 0 = jamais)
s'applique **à chaque adresse IP**, en additionnant ses échecs de connexion à Odoo et au
tableau de bord OdooGuard. Chaque adresse au-delà du seuil a **sa propre alerte et son propre
message** (type « Connexions échouées », envoyé par défaut sur tous les canaux, Telegram
compris) : « connexions échouées répétées depuis 192.168.100.73 (24 h) », avec son nombre
d'échecs (Odoo / OdooGuard), les comptes visés et l'heure du dernier échec. Les autres
adresses n'y figurent pas. Quand l'adresse repasse sous le seuil (échecs plus vieux que
24 h), son alerte se clôt (« retour sous le seuil »). On peut acquitter l'alerte d'une
adresse sans toucher aux autres. Le menu **Sécurité Odoo** montre les connexions et les comptes ; les
alertes correspondantes ont leurs propres types de notification.

**Utilisateurs connectés à Odoo** (carte de la page État, relevée **toutes les 30 secondes**
par le minuteur `odooguard-presence.timer`, en lecture seule, en plus du contrôle d'état toutes
les 5 minutes ; la carte se recharge seule toutes les 30 secondes, sans recharger la page) : nombre d'utilisateurs internes connectés, c'est-à-dire actifs ou dont un onglet
Odoo a donné signe de vie dans les **2 dernières minutes** avec la sonde (5 minutes sans
elle ; un utilisateur qui vient de fermer Odoo reste donc compté jusqu'à 2 min, et la carte
peut avoir jusqu'à une minute de retard), **en ligne** (actif) ou **absents** (sans
activité depuis 30 min), avec leurs noms (et leur adresse IP au survol) ; pic de la journée
et nombre de comptes ayant ouvert une session dans les dernières 24 h. Les comptes portail
(clients, fournisseurs) ne sont pas comptés. Si server01 ne répond pas, le dernier relevé
reste affiché, marqué « ancien ».

Deux sources possibles, indiquées sous la carte :

- **la sonde OdooGuard** (module Odoo `odooguard_presence`, recommandé) : une table à elle,
  `odooguard_presence`, tenue à jour à chaque requête web et à chaque signe de vie de l'onglet
  (au plus une écriture par utilisateur toutes les 30 s, sur une connexion séparée : une
  erreur de la sonde n'interrompt jamais la requête). Elle est notée avant le code de présence
  d'Odoo, donc fiable même quand celui-ci est en erreur ;
- **la présence d'Odoo** (`bus_presence`), utilisée tant que le module n'est pas installé.
  Elle devient irrégulière quand le websocket d'Odoo a des erreurs (traces
  `_update_bus_presence` dans le journal d'Odoo) : le compteur peut alors tomber à zéro
  alors que des utilisateurs travaillent.

Le journal des connexions (`res_users_log`) donne les comptes connectés en 24 h dans les deux cas.

**Installer la sonde** (d'abord sur une VM de test, puis sur server01, de préférence hors
des heures de travail) :

1. copier le module dans un dossier de modules d'Odoo (sur server01 :
   `/usr/lib/python3/dist-packages/odoo/lnhc`) et rendre ses fichiers non modifiables
   (`chattr +i` : même root ne peut plus les supprimer sans lever ce verrou). La même
   commande sert pour une mise à jour du module :

   ```bash
   cd /root/odooguard-src && sudo git pull && D=/usr/lib/python3/dist-packages/odoo/lnhc/odooguard_presence && { [ -d $D ] && sudo chattr -R -i $D; true; } && sudo cp -r odoo/odooguard_presence /usr/lib/python3/dist-packages/odoo/lnhc/ && sudo chmod -R a+rX $D && sudo chattr -R +i $D && lsattr -d $D
   ```

   Après une mise à jour : dans Odoo, **Applications**, ouvrir le module, **Mettre à jour**.

2. dans Odoo, en administrateur, mode développeur activé : **Applications → Mettre à jour
   la liste des applications**, retirer le filtre « Applications », chercher
   « OdooGuard - présence » et **Activer**. Le module n'ajoute aucun menu ni aucune vue ;
3. vérifier, quelques minutes plus tard, que la table se remplit :

   ```bash
   sudo -u postgres psql -d LNHC_Prod_2025 -c "select user_id, last_http, last_ws, last_activity, ip from odooguard_presence order by last_activity desc limit 10"
   ```

   Au relevé suivant, la carte indique « Source : sonde OdooGuard installée dans Odoo ».

**Protection du module** :

- **dans Odoo** : depuis l'interface, sa désinstallation est refusée (message « Le module …
  est protégé »), qu'elle soit demandée directement ou entraînée par celle de « mail » dont il
  dépend, de même que la suppression de sa fiche dans la liste des applications ; chaque
  tentative est notée dans le journal d'Odoo (« odooguard_presence : désinstallation refusée
  (utilisateur …) »). Sa mise à jour reste permise ;
- **sur le disque** : les fichiers sont verrouillés par `chattr +i` (étape 1) ;
- **par OdooGuard** : s'il est désinstallé malgré tout, le composant « Sonde de présence Odoo »
  passe en avertissement ; si ses fichiers disparaissent du serveur alors qu'Odoo le connaît,
  il passe en **critique** (badge rouge « fichiers supprimés du serveur »). La page Activité
  signale aussi toute désinstallation de module (critique).

**Désinstallation volontaire** (sur server01 seulement, en root) : lever le verrou des
fichiers, puis désinstaller depuis `odoo shell`, sans passer par le navigateur :

```bash
sudo -u odoo odoo shell -c /etc/odoo/odoo.conf -d LNHC_Prod_2025 --no-http <<'PY'
env['ir.module.module'].search([('name', '=', 'odooguard_presence')]).button_immediate_uninstall()
env.cr.commit()
PY
```

puis, si on veut retirer aussi les fichiers :
`sudo chattr -R -i /usr/lib/python3/dist-packages/odoo/lnhc/odooguard_presence && sudo rm -r /usr/lib/python3/dist-packages/odoo/lnhc/odooguard_presence`.
La désinstallation supprime la table ; OdooGuard revient alors de lui-même à la présence d'Odoo.

**Surveillance du module** : à chaque contrôle d'état (5 min), OdooGuard lit l'état du module
dans Odoo (`ir_module_module`) pour chaque base suivie. La carte l'affiche sous la liste
(« installé », « présent, pas installé », « absent de la liste des applications »,
« installation en cours »...). Tant qu'il n'est pas installé, ou s'il est désinstallé, le
composant « Sonde de présence Odoo (base) » passe en **avertissement** et une alerte part
(catégorie « services ») avec la marche à suivre ; elle se clôt d'elle-même une fois le
module installé.

### 9.1 Certificat HTTPS d'Odoo

Page **Réglages → Certificat HTTPS** (carte « Certificat HTTPS » sur le tableau de bord :
jours restants, émetteur, mode de renouvellement, port HTTP).

**Un seul domaine supervisé**, par exemple `odoo.lnhc-dz.com` (champ « Domaine supervisé »).
À chaque relevé (5 min), OdooGuard se connecte **au serveur Odoo** sous ce nom, comme un
navigateur, quel que soit le DNS public (Cloudflare peut faire pointer le nom ailleurs).
Le domaine prime sur l'adresse saisie : même si celle-ci est une IP (`https://192.168.8.80/`),
la connexion se fait sous le nom du domaine, pour que nginx présente le bon certificat.
Les autres certificats du serveur ne sont ni surveillés ni renouvelés. Contrôles :

- **expiration** : avertissement à 21 jours, critique à 7 jours (réglables) ;
- **nom** : le domaine doit figurer dans le certificat ;
- **chaîne de confiance**, si « Vérifier la chaîne » est coché ;
- **port 8069** : il doit rediriger vers HTTPS ou être fermé ;
- **côté serveur Odoo** (agent) : fichier du certificat, mode de validation certbot,
  minuteur certbot. Alerte si la validation est **manuelle** (aucun renouvellement
  automatique possible) ou si un certificat renouvelé sur le disque n'est pas encore servi
  par nginx.

**Renouvellement automatique** : à partir de 30 jours restants, au plus une tentative
toutes les 20 heures, notifiée (type **certificat**) et auditée. Bouton **Renouveler
maintenant** (admin, « Forcer » pour une échéance lointaine) et, pour Let's Encrypt,
**Essai à blanc** (`certbot renew --dry-run`, rien n'est changé) pour vérifier que le
renouvellement fonctionnera.

| Certificat | Ce que fait l'agent |
|---|---|
| Let's Encrypt (certbot) | `certbot renew` pour ce certificat, puis rechargement de nginx ; crochet certbot installé pour que nginx soit aussi rechargé après un renouvellement fait par le minuteur de certbot |
| Autosigné | nouveau certificat, même clé et mêmes noms ; ancien gardé ; `nginx -t` avant rechargement |
| Origine Cloudflare | renouvelé par OdooGuard (9.3) |
| Autre autorité | alerte seulement |

### 9.2 Let's Encrypt validé par le DNS Cloudflare (configuration du LNHC)

Les certificats `odoo.lnhc.dz` et `odoo.lnhc-dz.com` sont émis par **Let's Encrypt**
(autorité gratuite reconnue par tous les navigateurs, gérée par l'ISRG) :

1. certbot et son greffon Cloudflare sont installés sur server01 depuis les dépôts Debian
   (`certbot` 2.1, `python3-certbot-dns-cloudflare` 2.0) ;
2. certbot demande un certificat par nom ;
3. **validation DNS** : certbot crée l'enregistrement temporaire `_acme-challenge.odoo…`
   dans Cloudflare avec le jeton d'API, Let's Encrypt le vérifie, certbot le supprime.
   Odoo n'a donc pas besoin d'être joignable depuis Internet ;
4. la clé privée est générée sur server01 et n'en sort jamais : seule la demande de
   certificat (sans la clé) part chez Let's Encrypt.

Le minuteur de certbot (`certbot.timer`) renouvelle seul, environ 30 jours avant
l'échéance. OdooGuard ajoute :

- la **surveillance** de `odoo.lnhc-dz.com` tel que nginx le sert (jours restants, nom,
  redirection du port 8069) ;
- l'affichage, sur la page, du **mode de validation** (« DNS Cloudflare, par l'API ») et du
  **fichier d'identifiants** utilisé par certbot avec ses droits : alerte s'il est absent
  ou lisible par d'autres comptes que root (`chmod 600`) ;
- un **essai à blanc automatique chaque semaine** (`certbot renew --dry-run` sur le serveur
  de test de Let's Encrypt, rien n'est changé) : un jeton Cloudflare expiré, révoqué ou
  privé de ses droits est ainsi signalé tout de suite, et non quelques jours avant
  l'expiration. Réglable (« Essai à blanc automatique tous les … jours ») ;
- le **rechargement de nginx** après un renouvellement (crochet certbot
  `/etc/letsencrypt/renewal-hooks/deploy/odooguard-reload-web`, installé par l'agent), et
  une alerte si un certificat renouvelé sur le disque n'est pas encore servi ;
- un **relais** : si le certificat servi descend sous 30 jours, OdooGuard lance lui-même
  `certbot renew` pour ce certificat, puis recharge nginx.

Si un jour un certificat était obtenu avec une validation **manuelle** (enregistrement DNS
ajouté à la main), la page proposerait la carte « Let's Encrypt validé par le DNS
Cloudflare » pour repasser à la validation par l'API (jeton enregistré sur server01 dans
`/etc/letsencrypt/odooguard-cloudflare.ini`).

### 9.3 Certificat d'origine Cloudflare (Origin CA)

Ne concerne pas le LNHC : section affichée seulement si le certificat est émis par
« CloudFlare Origin ».
Deux méthodes ; la nouvelle clé privée est créée sur le serveur Odoo et n'en sort pas,
l'ancien certificat et l'ancienne clé sont gardés (`…_avant_renouvellement_<date>`),
`nginx -t` avant rechargement, retour arrière s'il échoue.

- **Par l'API Cloudflare** : jeton avec le droit `Zone → SSL and Certificates → Edit`,
  stocké sur OdooGuard (root seul) ; « Renouveler maintenant » et le renouvellement
  automatique demandent alors le certificat à Cloudflare.
- **À la main** : « Générer la demande (CSR) », la coller dans Cloudflare
  (*SSL/TLS → Serveur d'origine → Créer un certificat*, « Utiliser ma clé privée et ma CSR »),
  puis coller le certificat obtenu et « Installer ». Si Cloudflare a généré la clé, la
  coller aussi : elle transite sans être enregistrée.

### 9.4 Certificat du tableau de bord OdooGuard

Bas de la page **Réglages → Certificat HTTPS** : état du certificat d'OdooGuard lui-même
(expiration, émetteur, noms, empreinte SHA-1), surveillé comme celui d'Odoo (mêmes seuils,
type de notification « certificat »).

Pour remplacer le certificat autosigné par un certificat **Let's Encrypt reconnu par tous
les navigateurs** (plus rien à installer sur les postes), validé par le DNS Cloudflare
comme celui d'Odoo :

1. chez Cloudflare, zone `lnhc-dz.com` : enregistrement **A** `odooguard` → `192.168.8.81`,
   **DNS seulement** (nuage gris) ;
2. un jeton API Cloudflare `Zone → DNS → Modifier` sur cette zone (celui de server01 convient) ;
3. sur la page, **Obtenir le certificat** (nom + jeton ; certbot doit être installé sur la VM :
   `apt install certbot python3-certbot-dns-cloudflare`), ou en ligne de commande sur la VM
   OdooGuard, qui installe aussi certbot (le jeton est demandé au clavier) :

```bash
cd /root/odooguard-src && sudo OG_DOMAIN=odooguard.lnhc-dz.com ./install/web-cert-letsencrypt.sh
```

Le tableau de bord s'ouvre ensuite par `https://odooguard.lnhc-dz.com` (port 443, redirigé
vers le port 8443 du service, qui reste joignable). Ensuite, depuis
la même carte (admin) :

- **Renouveler maintenant** (« Forcer » pour renouveler avant l'échéance) : OdooGuard
  redémarre son serveur web, la page se recharge après quelques secondes ;
- **Essai à blanc** : vérifie jeton, DNS et Let's Encrypt sans rien changer ; fait aussi
  automatiquement tous les 7 jours (réglage « essai à blanc » du certificat d'Odoo) ;
- **Remplacer le jeton Cloudflare** s'il a expiré ou été révoqué (vérifié aussitôt par un
  essai à blanc).

Le renouvellement courant reste automatique (`certbot.timer`, 30 jours avant l'échéance).
**Secours** : si le certificat atteint le seuil « renouveler à » du certificat d'Odoo sans avoir
été renouvelé (minuteur arrêté, échec), OdooGuard relance lui-même le renouvellement, au plus
une fois toutes les 20 h. OdooGuard alerte (type « certificat ») si l'expiration approche, si
le minuteur s'arrête, si l'essai à blanc ou le renouvellement échoue.

**Tableau de bord** : carte « Certificat d'OdooGuard » (expiration, émetteur, renouvellement,
dernier essai à blanc) avec un bouton **Renouveler** (admin, confirmation ; renouvellement
forcé), à côté de la carte « Certificat d'Odoo ». **Scripts Windows** (Veeam, copie hors ligne) : passer
`-Server https://odooguard.lnhc-dz.com:8443` et retirer `-CertThumbprint`, car l'empreinte
change à chaque renouvellement (environ tous les 60 jours). La VM doit joindre
`acme-v02.api.letsencrypt.org` et `api.cloudflare.com` en HTTPS.

**Site inaccessible** : vérifier, dans l'ordre,
1. le nom : `nslookup odooguard.lnhc-dz.com` doit répondre `192.168.8.81` (sinon :
   enregistrement Cloudflare absent, ou DNS local qui refuse les adresses privées dans un
   nom public → ajouter le nom au DNS interne) ;
2. la redirection du port 443, sur la VM : `systemctl status odooguard-https443` et
   `nft list table inet odooguard_https` ;
3. le service : `systemctl status odooguard-web` et `curl -kI https://localhost/` ;
4. un pare-feu entre le poste et la VM (ports 443 et 8443 à autoriser).

## 10. Autres réglages

| Page | Contenu |
|---|---|
| **Bases Odoo** | bases sauvegardées, restaurables, testées et surveillées ; taille de chaque base et de toute l'instance PostgreSQL (= volume d'une sauvegarde complète) ; **suppression des bases inutiles** de server01 (admin, nom à retaper, base non suivie et présente dans la dernière sauvegarde ; la base de production d'odoo.conf et `PROTECTED_DBS` sont toujours refusées) |
| **NAS** | destinations des copies : partage, identifiants, test d'accès, suspension |
| **Planification** | horaires, suspension, retour à la planification d'origine |
| **Reprise et sauvegarde d'OdooGuard** | sauvegarde quotidienne d'OdooGuard lui-même ; reprise d'une installation neuve depuis un NAS ou un disque |
| **Utilisateurs** | comptes du tableau de bord et rôles |

Toute modification est vérifiée après écriture : si la configuration devient illisible,
l'ancienne est rétablie (copie `odooguard.conf.avant-tableau-de-bord`). Les secrets ne
sont jamais réaffichés.

## 11. Mettre OdooGuard à jour

Sur la VM OdooGuard :

```bash
cd /root/odooguard-src && sudo git pull && sudo ./install/install-phase3.sh
```

Sur server01, quand une version touche l'agent ou le script de relevé (supervision,
activité Odoo, neutralisation) :

```bash
cd /root/odooguard-src && sudo git pull && sudo install -m 755 server/odooguard-agent server/odooguard-odoo /usr/local/sbin/
```

L'agent de la VM de test est mis à jour automatiquement par OdooGuard lors de la
préparation de la VM (**Réglages → VM de test → Préparer la VM**) et, si nécessaire,
avant une neutralisation ou une bascule.
