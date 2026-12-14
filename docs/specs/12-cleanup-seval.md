# Étape 13 — Suppression de la commande temporaire `seval` *(Basse priorité)*

## 1. Objectif
Supprimer la commande Telegram temporaire `seval [SYMBOL]` introduite à l'étape 7 ([`06-gcs-shared-cache.md`](06-gcs-shared-cache.md)) pour comparer l'évaluation directe avec le catalogue partagé GCS.

Maintenant que le job périodique de rafraîchissement du catalogue (`POST /jobs/refresh-catalog`) et le mode catalogue sur `eval` sont en place et validés, `seval` n'a plus d'utilité et alourdit inutilement l'aide et le routeur Telegram.

## 2. Périmètre des modifications
1. **`src/portfolio_tracker/telegram_bot.py`** :
   - Retirer le routage de `command == "seval"` dans `handle_update` et `get_ack_message` (`if command not in {"eval", "seval"}` → `if command != "eval"`).
   - Retirer la mention `• seval [SYMBOL] — ...` de l'aide (`help`).
   - Simplifier `_handle_direct_eval` si le paramètre `command_name` n'est plus nécessaire (ou le conserver uniquement si réutilisé en interne pour le repli cache miss de `eval`).
2. **`tests/test_telegram_bot.py`** :
   - Supprimer les tests dédiés à `seval` (notamment `test_handler_seval_bypasses_catalog_uses_portfolio_context_and_returns_ack` et les assertions associées dans `help`).
   - Vérifier que `eval` sur cache miss conserve bien son comportement de repli si `_handle_direct_eval` est simplifié.

## 3. Critères d'acceptation
- `seval` / `/seval` n'est plus reconnue (retourne le message de commande inconnue standard) et n'apparaît plus dans `help`.
- Aucune régression sur `eval` (cache hit, cache miss, `eval <SYMBOL>`).
- `python3 harness/check.py` (`ruff`, `mypy`, `pytest`) entièrement vert.
