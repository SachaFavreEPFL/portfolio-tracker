# Étape 4 — Bot Telegram bidirectionnel (Local / V1)

## 1. Objectif
Permettre de recevoir les analyses du portefeuille sur Telegram et de mettre à jour les quantités d'actions directement depuis le téléphone via des commandes simples. En V1, le bot tourne en local en mode **polling (`getUpdates`)** ; les handlers seront réutilisés tels quels en mode *webhook* à l'étape 5.

## 2. Sécurité & Routage
- `TELEGRAM_BOT_TOKEN` lu depuis l'environnement ou `.env` (jamais journalisé ni affiché dans les exceptions).
- Tout message entrant est filtré par `chat_id` :
  - On associe `str(message.chat.id)` à un `PortfolioProfile` dans `preferences.json`.
  - Si le `chat_id` est inconnu : **ignorer ou répondre « Accès non autorisé »** sans exposer aucune donnée ni modifier de snapshot.

## 3. Commandes V1

### `display`
- **Usage** : `display`
- **Comportement** :
  1. Charge le `PortfolioSnapshot` du profil correspondant au `chat_id` (aucun appel `yfinance` ni calcul de valorisation).
  2. Renvoie un message lisible contenant :
     - Nom du profil et date de mise à jour
     - Pour chaque position : `SYMBOL — <qty> actions` (et `PRU` si renseigné)
     - Liquidités (`cash`) si > 0
     - Message clair si le portefeuille est vide.

### `buy <SYMBOL> <QTY>`
- **Usage** : `buy NVDA 3` ou `buy aapl 1.5`
- **Validation** :
  - Exactement 2 arguments attendus ; sinon renvoyer l'aide de syntaxe.
  - `<SYMBOL>` normalisé en majuscules (`strip().upper()`).
  - `<QTY>` doit être un nombre fini strictement positif (`> 0`, virgule `,` acceptée et convertie en `.`).
- **Comportement** :
  1. Charge le snapshot courant.
  2. Si `<SYMBOL>` existe déjà, additionne `<QTY>` à `shares` ; sinon ajoute une nouvelle `PortfolioPosition`.
  3. Sauvegarde le snapshot via `PortfolioStore`.
  4. Répond avec confirmation : `✅ Achat enregistré : +<QTY> <SYMBOL> (nouveau total : <TOTAL> actions)`.

### `sell <SYMBOL> <QTY>`
- **Usage** : `sell NVDA 2`
- **Validation** :
  - Mêmes règles de syntaxe et `QTY > 0`.
  - Vérifie que `<SYMBOL>` est présent dans le snapshot et que `QTY <= shares` détenues. Sinon, retourne une erreur explicite sans modifier le fichier.
- **Comportement** :
  1. Déduit `<QTY>` de `shares`.
  2. Si le solde restant est `0` (ou `< 1e-9`), supprime la position du snapshot.
  3. Sauvegarde le snapshot via `PortfolioStore`.
  4. Répond avec confirmation : `✅ Vente enregistrée : -<QTY> <SYMBOL> (restant : <TOTAL> actions)`.

### `eval [SYMBOL]`
- **Usage** : `eval` (évalue les positions + la watchlist du profil) ou `eval NVDA` (évalue une action précise avec le contexte du portefeuille).
- **Comportement** :
  1. Valorise le snapshot via `MarketDataProvider` (`portfolio_math.py`, en s'appuyant sur le cache local 24h de `yfinance`).
  2. Pour chaque symbole ciblé, construit le contexte portefeuille (stratégie, poids actuel, `max_position_pct`) et appelle `GeminiStockEvaluator`.
  3. Renvoie le bilan complet (valorisation + répartition + verdicts/scores/commentaires Gemini), découpé automatiquement si le message dépasse 4096 caractères.

### `help` (ou `start`)
- Affiche la liste concise des commandes disponibles (`display`, `buy`, `sell`, `eval`, `help`). Un `/` initial reste toléré (notamment `/start` envoyé par Telegram).

## 4. Sortie proactive (envoi des bilans)
- Méthode `send_portfolio_report(chat_id, valuation, evaluations)` :
  - Formate le résumé de répartition + les verdicts/scores/commentaires Gemini de la watchlist et des positions.
  - Découpe automatiquement si le texte dépasse la limite Telegram (4096 caractères).

## 5. Architecture technique (`src/portfolio_tracker/telegram_bot.py`)
- **Séparer le routeur de commandes (`TelegramCommandHandler`) du transport HTTP** :
  - `handle_update(update: dict[str, Any]) -> str | None` : pur, synchrone, 100 % testable unitairement sans réseau.
  - `TelegramClient` : appels `sendMessage` et `getUpdates` via `urllib.request` (réutilisant les helpers HTTP sécurisés du projet).
- Lanceur local : `scripts/run_bot.py` (boucle polling avec gestion propre de `Ctrl+C`).

## 6. Évolutions prévues en V2 (hors périmètre V1)
- Boutons inline (`InlineKeyboardMarkup`) sous les alertes mensuelles pour confirmer un achat en 1 tap.
- Prix d'achat unitaire optionnel dans `/buy NVDA 3 @140` pour suivre le PRU (`avg_cost`).
- Gestion du `cash` (`/deposit`, `/withdraw`).
