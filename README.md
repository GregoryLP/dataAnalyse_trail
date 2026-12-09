<<<<<<< HEAD
# dataAnalyse_trail
=======
# Tableau de bord d'entraînement trail (Garmin Personal API)

Tout tourne sur ton ordinateur. La clé ne quitte jamais ta machine et n'est jamais affichée.

## 1. Installation (une fois)

Python 3.12 ou plus récent (exigé par le client officiel de Garmin).

```bash
cd garmin
python3 -m venv .venv
source .venv/bin/activate          # Windows : .venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

## 2. La clé (une fois, puis à chaque expiration)

1. Garmin Connect web → https://connect.garmin.com/app/settings/personalApiToken
2. Supprime l'ancienne clé (celle qui a été collée dans le chat), puis « Create Key ».
3. Copie la clé dans le fichier par défaut du client officiel de Garmin :
   - macOS / Linux : `~/.config/garmin/connect-personal-api-key`
     puis `chmod 600 ~/.config/garmin/connect-personal-api-key`
   - Windows : `%USERPROFILE%\.config\garmin\connect-personal-api-key`
   Le fichier ne contient que la clé. Ne le mets ni dans ce dossier, ni dans git, ni dans un chat.

Garmin t'envoie un e-mail environ une semaine avant l'expiration de la clé.

## 3. Collecte puis tableau de bord

```bash
python garmin_sync.py --data-dir data
python garmin_build.py --data-dir data --plan ../plan_entrainement_trail_2027_v2.xlsx --out tableau_de_bord.html
```

Le premier `sync` récupère tout l'historique : la liste des activités, puis le fichier FIT de
chacune (1 s de pause entre deux appels, donc quelques minutes pour quelques centaines
d'activités), puis les données quotidiennes par tranches de 28 jours. S'il s'arrête (coupure,
quota Garmin), relance la même commande : il reprend là où il en était.
Les suivants ne récupèrent que le nouveau.

Options utiles de `garmin_build.py` : `--hrmax 192` et `--hrrest 48` pour forcer tes valeurs.
Par défaut : la FC max de tes zones Garmin Connect (récupérée par `garmin_sync.py`), sinon la
2e FC max observée (au moins 190) ; la FC de repos médiane de Garmin sur 60 jours.

## Aperçu sans clé

```bash
python demo_data.py --data-dir demo --today 2027-03-07 --weeks 13
python garmin_build.py --data-dir demo --plan ../plan_entrainement_trail_2027_v2.xlsx --out demo.html --today 2027-03-07 --simulated
```

## Ce qui est calculé, et les limites

| Indicateur | Calcul | Limite |
|---|---|---|
| Charge (TRIMP) | Banister, seconde par seconde depuis le FIT : durée × FCr × 0,64 × e^(1,92 × FCr) | Sous-estime le renfo et les efforts courts ; dépend de FC max / repos |
| Forme de fond / fatigue récente | Moyennes mobiles exponentielles du TRIMP sur 42 j / 7 j | Tendance seulement : ne prédit pas la blessure |
| Allure ajustée à la pente | Coût énergétique de Minetti et al. 2002 | Ne tient pas compte du terrain technique ni de la marche |
| Tenue d'allure | Allure ajustée du dernier tiers vs deux premiers (10 premières min exclues) | Dépend du parcours : compare des sorties semblables |
| Dérive cardiaque | Efficacité (vitesse ajustée / FC) 1re vs 2e moitié (Friel) ; > 5 % = dérive notable | Chaleur, déshydratation et capteur poignet la faussent |
| Durabilité | Dérive cardiaque de chaque sortie ≥ 60 min selon sa durée ; « durée tenue » = plus longue sortie des 90 derniers jours avec dérive < 5 % | Sorties de profils différents peu comparables |
| VAM | D+ / temps sur les segments de pente ≥ 5 %, ≥ 2 min et ≥ 25 m ; seulement si ≥ 50 m au total | Mélange course et marche ; dépend de la pente |
| Efficacité en endurance | Allure ajustée quand FC ∈ 70-78 % FC max (zone du plan), ≥ 10 min, échauffement exclu | Chaleur, fatigue, courses officielles la faussent |
| Forme du jour | VFC 7 j vs moyenne 60 j ± 0,5 écart-type (Plews 2013) ; FC repos 7 j vs médiane 60 j (+3 / +5 bpm) ; sommeil 3 nuits < 6 h 30 | Indication : ne remplace ni les sensations ni la douleur |
| Réalisé vs plan | km course, D+ course + rando, plus longue sortie par semaine (lundi → dimanche) | Le plan exclut les courses officielles, pas le réalisé |

Non disponibles dans la Personal API (vérifié le 08/12/2026) : la charge et le statut
d'entraînement calculés par Garmin. Les champs des données quotidiennes (FC repos, VFC,
sommeil, VO2max) sont lus de façon tolérante : si une courbe manque, c'est que le nom du champ
diffère, envoie-moi la sortie de `python garmin_sync.py -v` (elle ne contient pas la clé).

## Fichiers

- `garmin_sync.py` : collecte via le client officiel Garmin (`garmin-connect-personal-api-python`), stockage brut dans `data/raw` et `data/fit`
- `garmin_build.py` : calculs (cache dans `data/garmin.duckdb`) et génération du HTML
- `dashboard_template.html` : mise en page du tableau de bord
- `demo_data.py` : données simulées pour tester
>>>>>>> master
