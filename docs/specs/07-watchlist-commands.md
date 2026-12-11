# Étape 8 — Gestion de la watchlist via Telegram (`watch`, `remove` et évolution de `sell`)

## 1. Objectif
Permettre de gérer intégralement la watchlist depuis Telegram sans éditer `preferences.json` manuellement, tout en conservant le modèle unifié dans `PortfolioSnapshot.positions` :
- `shares > 0` : position détenue en portefeuille.
- `shares == 0` : action suivie en **watchlist** (évaluée lors de `eval` et du job mensuel `/jobs/monthly-run`).

Le cycle de vie d'un titre devient explicite et sûr :
1. **`watch <SYMBOL>`** ajoute un titre en watchlist (`shares = 0`, équivalent d'un `buy <SYMBOL> 0`).
2. **`buy <SYMBOL> <QTY>`** achète des actions (fait passer un titre de la watchlist vers le portefeuille détenu, ou renforce une position existante).
3. **`sell <SYMBOL> <QTY>`** vend tout ou partie d'une position ; une vente totale (ex. `sell NVDA 5` sur 5 actions détenues) **conserve le titre en watchlist** (`shares = 0`) au lieu de le supprimer.
4. **`remove <SYMBOL>`** retire explicitement un titre de la watchlist (sortie du suivi).

## 2. Spécification des commandes

### `watch <SYMBOL>`
- **Usage** : `watch NVDA` ou `watch mc.pa`
- **Validation** :
  - Exactement **1 argument** attendu ; sinon renvoyer : `Syntaxe attendue : watch <SYMBOL> (ex. watch NVDA)`.
  - `<SYMBOL>` normalisé et validé via `normalize_symbol` ; sinon renvoyer `INVALID_SYMBOL_MESSAGE`.
- **Comportement** :
  1. Charge le snapshot courant du profil.
  2. Si `<SYMBOL>` est **absent** du snapshot :
     - Ajoute `PortfolioPosition(symbol=symbol, shares=0.0)`.
     - Met à jour `updated_at` et sauvegarde via `PortfolioStore` (avec `version_token`).
     - Répond : `👀 <SYMBOL> ajouté à la watchlist.`
  3. Si `<SYMBOL>` est **déjà en watchlist** (`shares == 0`) :
     - Ne modifie pas le stockage.
     - Répond : `ℹ️ <SYMBOL> est déjà dans votre watchlist.`
  4. Si `<SYMBOL>` est **déjà détenu** (`shares > 0`) :
     - Ne modifie ni la quantité ni le stockage.
     - Répond : `ℹ️ <SYMBOL> est déjà en portefeuille (<QTY> actions) et suivi automatiquement.`

### `remove <SYMBOL>`
- **Usage** : `remove NVDA`
- **Validation** :
  - Exactement **1 argument** attendu ; sinon renvoyer : `Syntaxe attendue : remove <SYMBOL> (ex. remove NVDA)`.
  - `<SYMBOL>` normalisé et validé via `normalize_symbol` ; sinon renvoyer `INVALID_SYMBOL_MESSAGE`.
- **Comportement** :
  1. Charge le snapshot courant du profil.
  2. Si `<SYMBOL>` est **absent** du snapshot :
     - Ne modifie pas le stockage.
     - Répond : `Impossible de retirer <SYMBOL> : absent du portefeuille et de la watchlist.`
  3. Si `<SYMBOL>` est **encore détenu** (`shares > 0`, soit `>= ZERO_SHARES_EPSILON`) :
     - **Refuse la suppression** (garde-fou anti-perte de position) sans modifier le stockage.
     - Répond : `Impossible de retirer <SYMBOL> : vous détenez encore <QTY> actions. Vendez d'abord avec : sell <SYMBOL> <QTY>`
  4. Si `<SYMBOL>` est **en watchlist** (`shares == 0`) :
     - Supprime l'entrée de `snapshot.positions`.
     - Met à jour `updated_at` et sauvegarde via `PortfolioStore` (avec `version_token`).
     - Répond : `🗑️ <SYMBOL> retiré de la watchlist.`

### `sell <SYMBOL> <QTY>` (évolution)
- **Validation** :
  - Mêmes règles qu'actuellement (`2` arguments, `<SYMBOL>` valide, `<QTY>` fini strictement positif, position présente dans le snapshot).
  - Si la position existe mais `shares == 0` (titre uniquement en watchlist) :
    - Ne modifie pas le stockage.
    - Répond : `Impossible de vendre <SYMBOL> : aucune action détenue (en watchlist). Utilisez remove <SYMBOL> pour le retirer.`
  - Si `QTY > existing.shares` : erreur explicite inchangée (`Quantité insuffisante...`).
- **Comportement** :
  - **Vente partielle** (`remaining >= ZERO_SHARES_EPSILON`) : inchangé (`shares = remaining`, `avg_cost` conservé).
  - **Vente totale** (`remaining < ZERO_SHARES_EPSILON`, ex. `sell NVDA 5` alors qu'on détient `5` actions) :
    - **Conserve la position dans `snapshot.positions`** avec `shares = 0.0` et `avg_cost = None` (le PRU de l'ancienne position soldée est remis à zéro).
    - Sauvegarde via `PortfolioStore` (avec `version_token`).
    - Répond : `✅ Vente enregistrée : -<QTY> <SYMBOL> (position soldée, conservée en watchlist — remove <SYMBOL> pour la retirer).`

### `buy <SYMBOL> <QTY>` (inchangé)
- Continue d'exiger `<QTY> > 0`.
- Si `<SYMBOL>` était déjà en watchlist (`shares == 0`), l'achat met à jour l'entrée existante à `shares = <QTY>` sans créer de doublon.

### `display` et `help`
- **`help`** : ajoute les deux lignes d'aide :
  - `• watch <SYMBOL> — Ajouter une action à la watchlist (ex. watch NVDA)`
  - `• remove <SYMBOL> — Retirer une action de la watchlist (ex. remove NVDA)`
- **`display`** (`format_portfolio_snapshot`) :
  - Sépare clairement les positions détenues (`shares > 0`) et une sous-section `👀 Watchlist :` pour les titres à `shares == 0` afin d'améliorer la lisibilité sur mobile (tout en conservant un affichage propre si le portefeuille n'a que de la watchlist ou que des liquidités).

## 3. Impact technique
- **`src/portfolio_tracker/telegram_bot.py`** :
  - Routage des commandes `watch` et `remove` dans `TelegramCommandHandler.handle_message`.
  - Ajout de `_handle_watch` et `_handle_remove`.
  - Mise à jour de `_handle_sell`, `_handle_help` et `format_portfolio_snapshot`.
  - Mise à jour du message d'erreur `_format_valuation_error` : si un symbole en erreur a `shares == 0`, suggérer `remove <SYMBOL>` au lieu de `sell <SYMBOL> 0`.
- **Aucun changement requis sur `contracts.py`, `gcs_store.py`, `json_store.py` ou `web.py`** : le modèle `PortfolioPosition(shares >= 0)` et le transport webhook/polling supportent déjà ces évolutions nativement.

## 4. Critères d'acceptation
- Tests unitaires dans `tests/test_telegram_bot.py` couvrant :
  - `watch <SYMBOL>` : ajout nominal (`shares=0`), idempotence si déjà en watchlist, conservation intacte si déjà détenu (`shares > 0`), validation syntaxe/symbole.
  - `remove <SYMBOL>` : suppression nominale d'un titre à `shares=0`, refus si `shares > 0` (avec suggestion `sell`), erreur si symbole absent, validation syntaxe/symbole.
  - `sell <SYMBOL> <QTY>` : vente partielle inchangée, vente totale conservant `shares=0` et `avg_cost=None` en watchlist, refus sur un titre uniquement en watchlist (`shares=0`).
  - `buy <SYMBOL> <QTY>` sur un titre déjà en watchlist (`shares=0` → `shares=QTY` sans doublon).
  - `display` et `help` incluant la section watchlist et les nouvelles commandes.
  - `_format_valuation_error` proposant `remove <SYMBOL>` pour un ticker introuvable à `shares=0`.
- `python3 harness/check.py` (`ruff`, `mypy`, `pytest`) entièrement vert.
