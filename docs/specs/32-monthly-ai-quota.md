# Spécification 32 — Quota mensuel d'actions analysables par IA

## 1. Objectif

Préparer le passage en beta (et la future monétisation à l'usage) en introduisant une **limite mensuelle consultable sur le nombre d'actions analysables par IA par utilisateur**.

Contrairement à une limitation purement technique des appels Gemini, ce quota reflète la **valeur consommée par l'utilisateur** : chaque symbole unique consulté/évalué dans le mois consomme **1 crédit**, qu'il soit déjà présent dans le catalogue partagé (cache) ou non.

---

## 2. Règles métier

- **Unité de comptage** : **1 crédit = 1 symbole boursier unique par mois calendaire (UTC)** pour un profil donné (`YYYY-MM`).
  - Un même symbole consulté, réévalué ou présent en portefeuille plusieurs fois dans le même mois n'est décompté qu'**une seule fois**.
  - Le **cache partagé** (`CatalogEntry` frais) **est inclus** dans le décompte : un `cache hit` consomme un crédit si le symbole n'a pas encore été attribué à cet utilisateur pour le mois courant.
- **Périmètre inclus** :
  - Positions détenues du portefeuille (`shares > 0`).
  - Titres en watchlist (`shares == 0`).
  - Analyses standalone demandées via `POST /api/eval/{symbol}`.
- **Périmètre exclu** :
  - Les fonctionnalités **Conseils** (`POST /api/suggest`, `POST /api/advise`) restent hors de ce quota.
  - Les recherches de données de marché simples (`POST /api/stocks/{symbol}/search` sans analyse IA) et l'autocomplétion ne consomment pas de crédit.
- **Attribution des crédits** :
  - **Portefeuille & watchlist** : attribution automatique des symboles lors du chargement/évaluation (`GET /api/portfolio` ou job de rafraîchissement), dans la limite du quota disponible pour le mois courant.
  - **Analyse standalone (`POST /api/eval/{symbol}`)** : attribution à la demande au moment de la requête.
  - Si un utilisateur possède plus de positions que son quota mensuel (ex. quota de `20` et `25` positions), les `20` premiers symboles (ordre déterministe : positions détenues triées par valeur décroissante ou ordre stable, puis watchlist) sont attribués ; les suivants restent visibles avec leurs cours/valorisation mais **sans analyse IA**.
- **Réinitialisation** : automatique au changement de mois calendaire UTC (`1er` du mois suivant à `00:00 UTC`).
- **Comportement au plafond** :
  - `POST /api/eval/{symbol}` sur un **nouveau** symbole retourne **`HTTP 429 Too Many Requests`** avec un message en français indiquant la limite atteinte et la date de réinitialisation (et une payload structurée si utile).
  - Un symbole **déjà décompté** dans le mois reste consultable/réévaluable (soumis uniquement au cooldown technique existant).
  - L'**achat**, la **vente**, l'**import** et le **suivi des cours** restent toujours autorisés même si le quota est épuisé.

---

## 3. Configuration & surcharge par profil

- **Variable d'environnement** : `DEFAULT_MONTHLY_AI_QUOTA` (entier positif, défaut beta recommandé : `20`).
- **Surcharge par profil (optionnelle)** : champ `monthly_ai_quota_limit: int | None = None` sur `PortfolioProfile` (stocké dans Firestore).
  - Si `None`, la limite effective est `DEFAULT_MONTHLY_AI_QUOTA`.
  - Permet d'ajuster facilement le quota d'un testeur beta ou d'un futur palier payant sans redéploiement.

---

## 4. Contrats et stockage

### 4.1 Modèles Pydantic (`src/portfolio_tracker/contracts.py`)
```python
class MonthlyAiQuotaUsage(BaseModel):
    """Consommation mensuelle de symboles analysés par IA pour un profil."""

    model_config = ConfigDict(frozen=True)

    month: str                          # Format "YYYY-MM" (UTC)
    symbols: list[str]                  # Symboles uniques normalisés, triés
    updated_at: datetime


class QuotaStatus(BaseModel):
    """Vue exposée à l'API et à la PWA pour l'affichage du quota."""

    model_config = ConfigDict(frozen=True)

    month: str                          # Format "YYYY-MM" (UTC)
    limit: int                          # Limite effective (>= 0)
    used: int                           # len(symbols)
    remaining: int                      # max(0, limit - used)
    reset_at: datetime                  # 1er du mois suivant à 00:00 UTC
    symbols: list[str]                  # Symboles déjà décomptés ce mois-ci
```

### 4.2 Store (`MonthlyQuotaStore`)
- `InMemoryMonthlyQuotaStore` (tests unitaires / fallback local).
- `FirestoreMonthlyQuotaStore` (sous-collection par profil : `profiles/{profile_id}/ai_quota/{YYYY-MM}`).
- Méthodes :
  - `get_usage(profile_id: str, month: str) -> MonthlyAiQuotaUsage | None`
  - `try_claim_symbols(profile_id: str, month: str, symbols: Sequence[str], *, limit: int, now: datetime) -> MonthlyAiQuotaUsage`
    - Opération atomique (transaction Firestore / verrou en mémoire) :
      - Conserve tous les symboles déjà présents dans le document du mois.
      - Ajoute les nouveaux symboles tant que `len(symbols) < limit`.
      - Idempotente si le symbole est déjà présent.
  - Helper `get_quota_status(profile_id: str, *, limit: int, now: datetime) -> QuotaStatus`.

---

## 5. Intégration Backend (`src/portfolio_tracker/web.py`)

### 5.1 Endpoints
- **`GET /api/quota`** (authentifié) : retourne le `QuotaStatus` courant du profil.
- **`GET /api/me`** : inclure optionnellement `quota: QuotaStatus` (ou laisser le front appeler `GET /api/quota`) pour éviter un aller-retour supplémentaire au chargement du profil.
- **`POST /api/eval/{symbol}`** :
  1. Normaliser `symbol`.
  2. Vérifier si `symbol` est déjà décompté ce mois-ci ; sinon tenter `try_claim_symbols(..., limit=effective_limit)`.
  3. Si `symbol` n'a pas pu être attribué (plafond atteint) → lever **`HTTP 429`** :
     - `detail`: `"Quota mensuel d'analyses IA atteint ({used}/{limit}). Réinitialisation le {JJ/MM/AAAA}."`
     - Ne pas appeler Gemini et ne pas renvoyer l'évaluation en cache pour ce nouveau symbole.
  4. Sinon, conserver le comportement existant (retour cache si frais, sinon `yfinance` + Gemini + mise en cache catalogue).
  5. En cas d'erreur technique définitive avant obtention d'une évaluation valide (`404`, `502`, `503`), ne pas bloquer l'utilisateur (prévoir un libération best-effort ou n'enregistrer définitivement le symbole qu'une fois l'évaluation disponible / retournée — tout en empêchant le dépassement concurrent via une réservation atomique).
- **`GET /api/portfolio`** :
  1. Calculer la valorisation et l'allocation de toutes les positions/watchlist normalement.
  2. Appeler `try_claim_symbols` sur les symboles présents (détenus puis watchlist, dans la limite effective).
  3. Ne joindre `evaluation` qu'aux positions dont le symbole figure dans le `MonthlyAiQuotaUsage.symbols` du mois courant. Les autres positions gardent leurs données de marché (`price`, `market_value`, `weight_pct`) avec `evaluation: null` (et éventuellement un indicateur `quota_exceeded: true` si le quota est épuisé).
- **Vérification Conseils (`_ensure_portfolio_evaluated_for_advisory`)** :
  - Ne pas bloquer `suggest` / `advise` sur les positions exclues pour cause de quota atteint, afin que le diagnostic reste utilisable.

### 5.2 Garde-fous sécurité & cohérence
- L'opération `try_claim_symbols` doit être transactionnelle dans Firestore pour éviter les courses entre deux requêtes parallèles qui dépasseraient le quota.
- Ne jamais exposer le quota d'un autre profil.
- Validation stricte de `month` (`YYYY-MM`) et normalisation des symboles (`normalize_symbol`).

---

## 6. Intégration Frontend (PWA)

### 6.1 Onglet Profil / Connexion (`frontend/src/pages/LoginOnboardingPage.tsx`)
- Ajouter une **carte dédiée « Quota mensuel d'analyses IA »** dans `AuthenticatedProfileSettings` :
  - Jauge de progression `X / N` (changement de couleur : indigo en normal, ambre ≥ 80 %, rouge à 100 %).
  - Texte explicatif sobre : *« Inclut les titres de votre portefeuille, votre watchlist et vos recherches individuelles (cache inclus). »*
  - Date de réinitialisation formatée en français (`Réinitialisation le 1er ...`).
  - **Liste dépliable** (`<button aria-expanded>`) affichant les badges des symboles déjà décomptés ce mois-ci.

### 6.2 Onglet Actions & Eval (`frontend/src/pages/StockDetailPage.tsx`)
- Près du bouton **« Analyser (IA) »**, afficher un **rappel compact** uniquement lorsque :
  - le quota est presque atteint (ex. `remaining <= 3` et `remaining > 0`) → message discret ambre (`X analyse(s) restante(s) ce mois-ci`),
  - ou épuisé (`remaining === 0` et symbole non déjà décompté) → badge/message rouge clair avec lien ou mention vers l'onglet Profil et la date de réinitialisation.
- Si `POST /api/eval/{symbol}` répond `429`, rafraîchir l'état du quota et afficher le message serveur.

### 6.3 Types & client API (`frontend/src/types/api.ts`, `frontend/src/api/client.ts`)
- Ajouter `QuotaStatus` et `api.getQuota()`.
- Rafraîchir le quota après `POST /api/eval/{symbol}` et après changement/actualisation du portefeuille.

---

## 7. Tests unitaires à prévoir

- `tests/test_monthly_quota.py` :
  - `InMemoryMonthlyQuotaStore` : idempotence, déduplication, respect strict de `limit`, séparation par mois et par profil, calcul de `reset_at`.
  - `web.py` :
    - `cache hit` consomme 1 crédit sur un nouveau symbole.
    - Même symbole rappelé 2 fois dans le même mois = 1 seul crédit.
    - Quota atteint → `POST /api/eval/{new_symbol}` renvoie `429`, mais un symbole déjà décompté renvoie `200`.
    - `GET /api/portfolio` avec plus de positions que le quota : retourne toutes les valorisations, n'attache `evaluation` qu'aux symboles dans le quota.
    - Surcharge `monthly_ai_quota_limit` sur le profil prioritaire sur `DEFAULT_MONTHLY_AI_QUOTA`.
    - `POST /api/positions/buy` et `POST /api/positions/watch` restent autorisés au plafond.
    - `suggest` / `advise` non bloqués par les positions non évaluées pour cause de quota.
