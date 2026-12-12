# Étape 8 — Calibration du scoring Gemini et correction du Top 5 priorités

## 1. Objectif
Corriger les biais identifiés lors de l'audit des résultats d'évaluation et de priorisation sur le portefeuille réel :
1. **Biais du Top 5 priorités** : la formule linéaire `score × (1 - weight_pct / max_pct)` avantage excessivement les petites lignes à conviction modérée (*ACHAT opportuniste*, 70-74) au détriment des plus fortes convictions (`≥ 80`) pourtant loin du plafond d'exposition.
2. **Calibration hétérogène des Big Tech à fort CapEx IA** : écart excessif (~20 points) entre des profils aux risques similaires (ex. CapEx IA comprimant le FCF + procédures antitrust), faisant basculer certains dossiers en `CONSERVER sous surveillance` (`40-54`) tandis que des pairs comparables restent en `ACHAT` (`70-74`).
3. **Gestion des multiples atypiques et écarts de `PER fwd`** : encadrer l'interprétation des `forward_pe` anormalement bas ou en décalage avec l'actualité récente.

---

## 2. Correction du classement Top 5 priorités (`src/portfolio_tracker/telegram_bot.py`)

### Problème constaté
Dans `format_portfolio_evaluation`, la priorité d'achat est calculée par :
```python
margin = max(0.0, 1.0 - (weight_pct / max_pct))
priority = evaluation.score * margin
```
Avec `max_pct = 15.0%`, une ligne à `72/100` pesant `3.5%` obtient `55.20`, alors qu'une ligne à `81/100` pesant `6.1%` tombe à `48.06`, et une ligne à `80/100` pesant `7.7%` tombe à `38.93`.

### Spécification cible
Remplacer la pondération par marge linéaire par une **règle de rééquilibrage sur poids cible** portée par deux fonctions pures et testables dans `src/portfolio_tracker/telegram_bot.py` :

1. **`compute_target_weight_pct`** — calcul du poids cible d'équipondération plafonné :
   - `target_pct = min(100.0 / N, max_position_pct)` où `N` est le nombre de positions réellement détenues (`shares > 0`).
   - Si `max_position_pct <= 0`, retourner `0.0`.
   - Si `N == 0` (aucune position détenue), se replier sur `max_position_pct`.

2. **`select_buy_priorities`** — sélection et tri déterministe des priorités d'achat :
   - **Sélection primaire (rééquilibrage)** : retenir les actions au verdict `ACHAT` non surpondérées (`not exceeds_max_weight`) vérifiant `weight_pct < target_pct`, triées par `(-score, weight_pct, symbol)`.
   - **Repli propre (*fallback*)** : si aucune action `ACHAT` n'est sous `target_pct`, retenir les actions `ACHAT` non surpondérées (`not exceeds_max_weight`) vérifiant `weight_pct < max_position_pct`, triées par `(-score, weight_pct, symbol)`.

- **Propriétés garanties** :
  - Priorise d'abord les plus fortes convictions (`score` décroissant) parmi les lignes sous-pondérées par rapport au poids cible `target_pct`.
  - À score égal, favorise la position la moins pondérée (`weight_pct` croissant), puis l'ordre alphabétique (`symbol`) pour un classement 100 % déterministe.
  - Exclut systématiquement les titres surpondérés (`exceeds_max_weight`) ou au plafond (`weight_pct >= max_position_pct`).
  - Garantit une restitution utile même lorsqu'aucun titre `ACHAT` ne se trouve sous `target_pct`, grâce au repli sous `max_position_pct`.

- **Format d'affichage Telegram** :
  - **Cas nominal** (sélection primaire sous `target_pct`) :
    - En-tête : `🏆 Top 5 priorités (rééquilibrage < {target_pct:.1f}%) :`
    - Ligne : `{rank}. {symbol} — {score}/100 | poids {w:.1f}% / cible {target_pct:.1f}%`
  - **Cas repli** (aucune `ACHAT` sous `target_pct`, sélection sous `max_position_pct`) :
    - En-tête : `🏆 Top 5 priorités (sous limite {max_pct:.1f}%) :`
    - Ligne : `{rank}. {symbol} — {score}/100 | poids {w:.1f}% / {max_pct:.1f}%`
  - **Cas vide** (aucune `ACHAT` non surpondérée sous `max_position_pct`) :
    - En-tête : `🏆 Top 5 priorités :`
    - Contenu : `Aucune priorité d'achat sous la limite d'exposition.`

---

## 3. Calibration du prompt d'évaluation Gemini (`src/portfolio_tracker/evaluator.py`)

Ajouter dans `_build_evaluation_prompt` trois règles d'arbitrage explicites :

1. **CapEx d'infrastructure et FCF** :
   - Distinguer un FCF temporairement comprimé ou négatif par des investissements de capacité volontaires et financés par une forte génération de trésorerie opérationnelle (sans dégradation du bilan) d'une détérioration structurelle du modèle économique.
   - Ne réserver la tranche `40-54 (CONSERVER sous surveillance)` qu'aux dossiers présentant un risque critique non maîtrisé (gouvernance/contrôle interne, litige existentiel, perte d'avantage concurrentiel ou tension bilancielle), et appliquer un barème homogène entre pairs comparables exposés aux mêmes cycles CapEx ou procédures antitrust.
2. **Multiples `PER fwd` atypiques** :
   - Si le `forward_pe` issu des données fournies paraît anormalement bas au regard de la croissance ou des marges historiques (ex. `< 10x` sur une valeur de forte croissance) ou diverge sensiblement des données récentes issues de la recherche Google, privilégier le multiple prospectif cohérent avec l'actualité récente et mentionner l'anomalie de consensus dans `risks`.
3. **Cohérence des arguments `ACHAT` opportuniste (`70-74`)** :
   - Rappeler qu'un verdict `ACHAT` (même `70-74`) suppose une asymétrie rendement/risque positive : si les risques à court terme (ex. repli attendu du BNPA, dette élevée et rallye récent) dominent la thèse, privilégier `CONSERVER (55-69)`.

---

## 4. Impact technique
- **`src/portfolio_tracker/telegram_bot.py`** :
  - Ajout des fonctions pures `compute_target_weight_pct` et `select_buy_priorities` et utilisation dans `format_portfolio_evaluation` (avec formatage dédié pour les cas nominal, repli et vide).
- **`src/portfolio_tracker/evaluator.py`** :
  - Mise à jour de `_build_evaluation_prompt` avec les règles de calibration ci-dessus.
- Aucune modification des contrats Pydantic (`contracts.py`), du stockage (`json_store.py` / `gcs_store.py`), ni des commandes Telegram existantes.

---

## 5. Critères d'acceptation
- **`tests/test_telegram_bot.py`** :
  - Vérifier `compute_target_weight_pct` : calcul `min(100.0 / N, max_position_pct)` pour `N > 0`, repli à `max_position_pct` si `N == 0`, et retour `0.0` si `max_position_pct <= 0`.
  - Vérifier `select_buy_priorities` :
    - sélection primaire des actions `ACHAT` non surpondérées (`not exceeds_max_weight`) avec `weight_pct < target_pct`, triées par `(-score, weight_pct, symbol)` ;
    - repli propre sur les `ACHAT` non surpondérées avec `weight_pct < max_position_pct` (même ordre de tri) lorsqu'aucune ne passe sous `target_pct` ;
    - exclusion des lignes non `ACHAT`, surpondérées ou à `weight_pct >= max_position_pct`.
  - Vérifier l'affichage Telegram dans `format_portfolio_evaluation` pour les trois cas : nominal (`rééquilibrage < ...` et `cible ...%`), repli (`sous limite ...`), et vide (`Aucune priorité d'achat sous la limite d'exposition.`).
- **`tests/test_evaluator.py`** :
  - Vérifier que le prompt généré par `_build_evaluation_prompt` contient les consignes sur la distinction CapEx/FCF structurel vs cyclique et le signalement des `PER fwd` atypiques.
- `python3 harness/check.py` (`ruff`, `mypy`, `pytest`) entièrement vert.
