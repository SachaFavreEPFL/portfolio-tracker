# Étape 21 — Suivi et télémétrie des appels `yfinance` et `Gemini`

## 1. Objectif
Tracer chaque appel externe réel vers `yfinance` et `Gemini` dans Firestore afin d'observer la consommation de quotas, diagnostiquer les erreurs et identifier qui déclenche les appels (utilisateur ou job planifié).

## 2. Modèle de données Firestore (`api_usage_logs/{log_id}`)
Chaque appel externe crée un document avec :
- `timestamp: timestamp` (UTC)
- `provider: "yfinance" | "gemini"`
- `operation: string` (`"search"`, `"quote"`, `"evaluate"`, `"suggest"`, `"advise"`, `"catalog_refresh"`, `"monthly_run"`)
- `actor_type: "user" | "job"`
- `actor_id: string` (`profile.id` pour un utilisateur PWA, ou `"job:refresh-catalog"` / `"job:monthly-run"`)
- `symbols: list[string]` (liste des symboles concernés ou mis à jour ; vide si non applicable)
- `status: "success" | "error"`
- `error_type: string | null` (ex. `"TimeoutError"`, `"EvaluationError"`)
- `error_message: string | null` (message sanitisé, **sans jamais stocker de clé API ni secret**)
- `duration_ms: int` (temps d'exécution de l'appel en millisecondes)
- `expire_at: timestamp` (TTL Firestore automatique à +30 ou +90 jours pour rester dans le Free Tier)

## 3. Architecture (`src/portfolio_tracker/`)
- Définir un modèle Pydantic `ApiUsageLog` (`frozen=True`) et un `Protocol` `ApiUsageStore` dans `contracts.py` (`record_call(log: ApiUsageLog) -> None`).
- Implémenter `FirestoreApiUsageStore` (écriture *best-effort* : une erreur d'écriture de télémétrie est journalisée côté serveur mais ne doit jamais faire échouer l'opération métier) et un store mémoire/JSON pour les tests.
- Injecter un contexte d'acteur (`actor_type`, `actor_id`) ou un wrapper autour de `MarketDataProvider` et `GeminiStockEvaluator` dans `web.py` afin de tracer automatiquement :
  - les appels réels `yfinance` (hors hits de cache local/catalogue),
  - les appels réels `Gemini` (`evaluate`, `suggest_diversification`, `advise_portfolio`, hors hits de cache catalogue).

## 4. Exploitation & Rétention
- Activation d'une **TTL Policy Firestore** sur le champ `expire_at` pour purger automatiquement les logs anciens sans coût de maintenance.
- Optionnel : route `GET /api/usage/me` (ou vue dédiée) si l'on souhaite consulter les statistiques récentes depuis l'interface, ou consultation directe dans la console Firebase/Firestore.

## 5. Critères d'acceptation
- Chaque appel réel `yfinance` et `Gemini` (succès ou erreur) enregistre un log avec acteur, symboles, fournisseur, statut et durée.
- Les hits de cache catalogue ne génèrent pas de faux appels externes.
- Aucun secret ou clé API n'apparaît dans `error_message`.
- `python3 harness/check.py` entièrement vert.
