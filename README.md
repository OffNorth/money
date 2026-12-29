# money — surebets d'avant-match Polymarket × Stake

Scanner qui compare les cotes des matchs **à venir** sur Polymarket et Stake, et signale quand couvrir toutes les issues d'un match coûte moins que ce que ça rapporte.

- **Par défaut, tout est sur le papier** : aucun ordre, aucun argent.
- Avec `--live-poly`, le bot envoie de **vrais ordres Polymarket**. Le pari Stake reste **toujours un clic humain**.

> ⚠️ **Aucun gain n'est garanti.** Une cote peut bouger entre les deux paris, et les deux sites peuvent régler différemment un abandon, un report ou un match nul. Vérifie aussi que tu as le droit d'utiliser les deux sites dans ton pays et que leurs conditions l'autorisent. Ne joue que ce que tu peux perdre.

## Installation

Il faut Python 3.11 ou plus (le mode papier n'a aucune dépendance), Chrome et Tampermonkey.

1. Installe `stake_prematch.user.js` dans Tampermonkey. **La version 0.14 ou plus est obligatoire** : le scanner refuse les anciennes.
2. Ouvre https://stake.bet et laisse l'onglet ouvert.
3. Lance le scanner :

```
python scan.py
```

Sous Windows avec plusieurs versions de Python : `py -3.12 scan.py`.

### Windows : laisser tourner en continu

Double-clique sur `lancer.bat`. Il démarre le bot **en mode papier**, le relance s'il plante et empêche le PC de se mettre en veille. `Ctrl+C` ou fermer la fenêtre l'arrête.

- Garde stake.bet ouvert dans une fenêtre visible : le lanceur n'ouvre pas Chrome.
- Sur un portable, fermer l'écran peut quand même le mettre en veille.
- Des options peuvent être ajoutées depuis un terminal : `lancer.bat --days 2`.
- Le mode réel est refusé : après un ordre au résultat inconnu, c'est à toi de vérifier avant de relancer.

## Comment ça marche

```
stake.bet (ton navigateur) ── userscript, toutes les 6 s ──► scan.py ◄── API publiques Polymarket (carnets toutes les 3 s)
                                                               │
                         appariement des matchs → calcul de marge → alerte Discord → papier ou ordre Polymarket réel
```

1. **Appariement** : même sport, mêmes équipes, début à moins de 2 h d'écart. Un match ambigu est refusé.
2. **Marge** : meilleure couverture en 2 paris, frais Polymarket compris (lus sur chaque marché).
3. **Seuils** : au-dessus de 0,1 % le surebet est signalé une fois ; au-dessus de 0,3 % il est « pris », avec `@everyone`.
4. **Simulation** : 3 s après, le bot rejoue l'achat Polymarket, puis attend une cote Stake **lue après l'ordre**. La bankroll papier suit ce résultat : ordre non rempli = position annulée, cote baissée = perte de revente.

## Options utiles

| Option | Défaut | Rôle |
| --- | --- | --- |
| `--min-margin` | `0.001` | marge à partir de laquelle un surebet est signalé |
| `--take-margin` | `0.003` | marge à partir de laquelle il est pris |
| `--bankroll` | `5000` | capital papier |
| `--per-match` | `100` | mise papier maximale par match, les deux paris compris |
| `--reentry-step` | `0.005` | marge en plus exigée pour remiser sur un même match |
| `--sim-delay` | `3` | délai de la simulation, `0` pour la désactiver |
| `--days` | `3` | horizon des matchs, en jours |
| `--once` | | un seul tour, puis arrêt |
| `--reset-bankroll` | | remet la bankroll papier à zéro |

Liste complète : `python scan.py --help`.

## Discord (facultatif)

Une adresse de webhook par fichier, à côté de `scan.py` :

| Fichier | Contenu |
| --- | --- |
| `discord_webhook.txt` | alertes de surebets |
| `discord_logs_webhook.txt` | copie du journal |
| `discord_live_webhook.txt` | paris Stake à placer en argent réel |
| `discord_live_logs_webhook.txt` | journal de l'argent réel |

Une adresse de webhook est un secret. Ces fichiers sont ignorés par git.

## Mode réel

**Commence par le papier** et regarde la ligne « séquence +3 s » : elle donne la part de surebets réellement jouables.

### Préparer

```
pip install -r requirements-live.txt
cp .env.example .env                       # puis remplis-le ; Windows : copy .env.example .env
python poly_sdk.py sign                    # signe un ordre de test SANS l'envoyer
python real_bankroll.py --stake 50         # ton solde Stake actuel, en $
```

`requirements-live.txt` convient aux comptes récents (`POLY_SIGNATURE_TYPE=3`). Pour les types 0, 1 et 2, installe `py-clob-client`. `poly_account.py`, qui vérifie le compte et le solde en lecture seule, en a aussi besoin.

`poly_sdk.py sign` et `quote` se servent du dernier surebet trouvé : laisse d'abord tourner le scanner. Pour un premier achat minimal (5 parts, donc 5 $ au plus), avec confirmation : `python poly_sdk.py quote`, puis `python poly_sdk.py buy <n> --live`.

### Lancer

Mets `POLY_LIVE=YES` dans `.env`, puis :

```
python scan.py --live-poly --live-pct 0.06
```

`--live-pct` est un **maximum** : au plus cette part de ta bankroll réelle par pari, les deux jambes comprises (0.10 par défaut). `--live-time-tiers` autorise plus près du match : 20 % à moins de 3 h, 30 % à moins de 1 h.

### Déroulé d'un pari

1. Ordre Polymarket « tout ou rien » au prix détecté. Non rempli : rien n'est joué.
2. Rempli : le bot attend une cote Stake lue **après** l'ordre (12 s au plus).
3. Selon la cote :

| Cote Stake | Ce que fait le bot |
| --- | --- |
| égale ou meilleure | alerte « À JOUER SUR STAKE MAINTENANT » |
| plus basse | alerte « COUVRE TA JAMBE » avec le pire résultat, ou simple alerte avec `--on-stake-drop alert` |
| pas relue à temps | alerte « COTE STAKE INCONNUE », à toi de décider |

4. Quand il y a un pari à placer, la page Stake s'ouvre et le ticket est prérempli. **Tu vérifies et tu cliques.** La mise n'est saisie que si le ticket est clairement en dollars ; sinon un bandeau te donne le montant.

Le bot ne revend jamais automatiquement une position.

### Sécurités

- **Arrêt d'urgence** : crée un fichier `STOP` dans le dossier du bot, plus aucun ordre ne part.
- **Ordre au résultat inconnu** (coupure réseau, réponse trop lente) : alerte `@everyone` et ordres réels suspendus jusqu'au redémarrage. Vérifie d'abord tes positions sur Polymarket.
- **Pas d'ordre réel** si le sport n'est pas confirmé des deux côtés, pour les jeunes, réserves et amateurs, pour un mélange féminin/masculin, ou si la marge dépasse 15 % (`--live-max-margin`).
- **Résultat annoncé** : le pire des deux cas, frais compris, avec un avertissement si ton solde Stake ne suffit pas à couvrir.
- **Récepteur local** : il écoute seulement sur `127.0.0.1` et refuse les requêtes des pages web.

### Limites connues

- Le solde Stake n'est pas lu : il est diminué à chaque alerte, même si tu ne joues pas. Corrige-le avec `real_bankroll.py --stake <montant>`.
- Le plafond par match est oublié au redémarrage.
- Un surebet dont l'ordre réel a échoué n'est pas retenté.
- Un seul ordre réel à la fois : un surebet qui arrive pendant une séquence est ignoré.

## Fichiers produits (`data/`)

| Fichier | Contenu |
| --- | --- |
| `arbs_DATE.jsonl` | chaque surebet à son apparition |
| `sim_sequence.jsonl` | résultat de chaque séquence simulée |
| `lifetimes.jsonl` | durée de vie et cause de disparition (bilan : `python lifetimes_causes.py`) |
| `scan_log_DATE.jsonl` | résumé chaque minute |
| `matching_report.json` | appariements douteux et presque appariés |
| `bankroll.json` | bankroll papier |
| `real_balances.json` | solde Stake enregistré |

Une équipe a un nom différent sur les deux sites ? Cherche-la dans `matching_report.json` et ajoute-la à `aliases.json` (`"nom Stake": "nom Polymarket"`).

## Dépannage

| Message | Solution |
| --- | --- |
| « aucune cote Stake reçue » | ouvre stake.bet et vérifie que le userscript est actif |
| « requêtes refusées sur le port Stake » | réinstalle `stake_prematch.user.js` |
| « onglet Stake ralenti » | garde la fenêtre Stake visible |
| « mise NON saisie » dans le bandeau | affiche Stake en dollars, ou saisis l'équivalent à la main |

Dans la console de l'onglet Stake, `__stakePrematch` montre l'état du script (`counts`, `err`, `postStatus`).

## Code et tests

| Fichier | Rôle |
| --- | --- |
| `scan.py` | boucle principale, appariement, alertes, simulation |
| `lancer.bat`, `lancer.py` | lancement en continu, mode papier |
| `arb.py` | calcul des surebets |
| `pm_prematch.py` | matchs et carnets Polymarket |
| `stake_feed.py` | récepteur local des cotes Stake |
| `live_sequence.py` | séquence réelle |
| `poly_sdk.py`, `poly_orders.py` | ordres Polymarket (SDK récent, ancien SDK) |
| `bankroll.py`, `real_bankroll.py` | bankroll papier, bankroll réelle |

```
pip install pytest
python -m pytest
```

Les tests n'envoient aucun ordre et n'utilisent que de faux comptes.

## Secrets

`.env`, `discord_*.txt` et `data/` sont dans `.gitignore`. **Ne les publie jamais**, surtout si le dépôt est public. Si une clé privée fuite, déplace tes fonds tout de suite.
