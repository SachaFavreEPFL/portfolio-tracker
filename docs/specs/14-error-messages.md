# Étape 15 — Messages d'erreur explicites et sûrs (Gemini & réseau)

## 1. Objectif
Améliorer la clarté des messages d'erreur renvoyés sur Telegram (`eval`, `suggest`, `advise`) et dans les bilans/jobs (`/jobs/monthly-run`, `/jobs/refresh-catalog`) lorsque l'API Gemini ou le réseau rencontre un incident, **sans jamais exposer de secret, d'URL, de stacktrace ni de détail technique brut**.

### Constat en production
Lors de pics de charge sur `gemini-4-hydrogen`, les logs Cloud Run ont montré des `HTTP 503` (*"This model is currently experiencing high demand..."*) et des `Délai d'attente dépassé (60s).`.
Or, dans `src/portfolio_tracker/_evaluation.py`, `format_safe_symbol_error(exc)` :
1. Ne reconnaît pas les erreurs `503` / surcharge (`high demand`, `unavailable`, `overloaded`) → retombe sur `"évaluation Gemini indisponible"`.
2. Cherche `"timeout"`, `"timed out"` ou `"expiré"` mais pas `"délai d'attente"` (le message levé par `_http.py` est `"Délai d'attente dépassé (60s)."`) → retombe également sur `"évaluation Gemini indisponible"`.

Résultat : l'utilisateur ne sait pas s'il s'agit d'une saturation temporaire (où il suffit de réessayer plus tard) ou d'un problème de configuration.

## 2. Règles de sécurité (invariants stricts)
- **Liste blanche de messages fixes** : `format_safe_symbol_error` ne doit jamais interpoler `str(exc)`, d'URL, de nom d'exception interne, ni de corps de réponse HTTP brut dans le texte envoyé à l'utilisateur.
- **Zéro fuite de secret** : aucune clé API (`GEMINI_API_KEY`, `TELEGRAM_BOT_TOKEN`), aucun en-tête d'authentification ni chemin système n'est exposé.
- **Logs serveur inchangés** : les détails techniques (code HTTP, type d'exception, message sanitisé) restent journalisés côté serveur via `logger.warning` / `logger.error`.

## 3. Mapping cible dans `format_safe_symbol_error` (`src/portfolio_tracker/_evaluation.py`)

Pour une `EvaluationError`, classer `str(exc).lower()` dans l'ordre suivant :

1. **Authentification** (`is_gemini_auth_error(exc)`) :
   → `"clé API Gemini invalide ou non autorisée (vérifie GEMINI_API_KEY)"` *(inchangé)*
2. **Quota dépassé** (`"http 429"`, `"resource_exhausted"`, `"quota"`) :
   → `"quota API Gemini dépassé, réessayez plus tard"` *(inchangé)*
3. **Surcharge / indisponibilité temporaire** (`"http 503"`, `"http 502"`, `"http 504"`, `"high demand"`, `"overloaded"`, `"unavailable"`, `"service unavailable"`) :
   → `"modèle Gemini temporairement surchargé, réessayez dans quelques instants"`
4. **Délai d'attente dépassé** (`"timeout"`, `"timed out"`, `"expiré"`, `"délai d'attente"`) :
   → `"délai d'attente Gemini dépassé, réessayez plus tard"`
5. **Modèle introuvable** (`"http 404"`, `"is not found"`) :
   → `"modèle Gemini introuvable (vérifie GEMINI_MODEL)"` *(inchangé)*
6. **Erreur réseau / transport** (`"erreur réseau"`, `"erreur protocole http"`, `"erreur d'entrée/sortie"`) :
   → `"erreur réseau lors de l'appel Gemini, réessayez plus tard"`
7. **Réponse Gemini bloquée ou invalide** (`"blockreason"`, `"finishreason"`, `"json invalide"`, `"évaluation invalide"`, `"suggestions de diversification invalides"`, `"conseil portefeuille invalide"`) :
   → `"réponse Gemini invalide ou incomplète, réessayez"`
8. **Repli générique** :
   → `"évaluation Gemini indisponible"` *(inchangé)*

Les cas `StockNotFoundError` (`"symbole introuvable sur Yahoo Finance (vérifie le ticker)"`) et `MarketDataError` (`"données marché indisponibles"`) restent inchangés.

## 4. Cohérence d'affichage dans `telegram_bot.py`
- `_handle_suggest` et `_handle_advise` utilisent déjà `format_safe_symbol_error(exc)`.
- Ajuster le préfixe pour éviter la redondance avec `"réessayez ..."` :
  - `suggest` : `"❌ Impossible de générer des suggestions : {motif}."`
  - `advise` : `"❌ Impossible de générer des conseils : {motif}."`
- `_handle_eval` et `/jobs/monthly-run` continuent d'afficher `• <SYMBOL> — <motif>` via `format_safe_symbol_error(exc)`.

## 5. Critères d'acceptation
- Tests unitaires isolés vérifiant chaque motif de `format_safe_symbol_error` :
  - `HTTP 503` (`"This model is currently experiencing high demand..."`) → message de surcharge temporaire.
  - `"Délai d'attente dépassé (60s)."` → message de délai d'attente dépassé.
  - `HTTP 429`, `HTTP 404`, `HTTP 401/403`, erreur réseau, réponse bloquée/JSON invalide, et cas inconnu → messages attendus.
  - Vérification explicite qu'une chaîne sensible (ex. fausse clé API ou URL) présente dans une exception brute n'apparaît jamais dans le retour de `format_safe_symbol_error`.
- Tests dans `tests/test_telegram_bot.py` vérifiant la réponse Telegram sur `suggest` et `advise` lors d'un `503` ou d'un timeout simulé.
- `python3 harness/check.py` (`ruff`, `mypy`, `pytest`) entièrement vert.
