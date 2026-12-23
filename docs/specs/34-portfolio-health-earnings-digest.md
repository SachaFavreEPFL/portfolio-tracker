# Spécification 34 — Score de santé global, Agenda Earnings & Digest hebdomadaire

## 1. Objectif

Sans dépendre du prix de revient unitaire (PRU), l'application doit offrir un fil rouge hebdomadaire actionnable qui ne redouble pas ce que font déjà les courtiers :
1. **Météo globale (score de santé pondéré)** du portefeuille, affichée sur `PortfolioPage.tsx` avec un delta hebdomadaire (`+2 pts`, `-3 pts`).
2. **Agenda des prochains résultats (`earnings_date`)** sur 30 jours (détenues + watchlist), avec badge `J-7` et mention claire de la réévaluation automatique après publication.
3. **Digest hebdomadaire** envoyé par **Web Push** chaque **lundi à 08h00 (`Europe/Paris`)** via Cloud Scheduler, avec un toggle ON/OFF par profil dans les réglages d'alertes.

**Zéro coût IA supplémentaire** : tout repose sur les scores Gemini déjà en cache et les données `yfinance` déjà extraites (`earnings_date`).

---

## 2. Score de santé global (`portfolio_math.py`)

### 2.1 Règle de calcul
- Portée : **positions détenues uniquement** (`shares > 0`) disposant d'une évaluation IA valide (`evaluation.score` dans `[0, 100]`) et d'une valorisation convertie dans `base_currency`.
- Formule : moyenne pondérée par la valeur convertie (les lignes non évaluées ou sans cours sont exclues du dénominateur pondéré ; on retourne aussi `evaluated_weight_pct` pour transparence si la couverture `< 100 %`).
  $$\text{health\_score} = \frac{\sum_{i \in \text{évaluées}} w_i \cdot s_i}{\sum_{i \in \text{évaluées}} w_i}$$
  arrondi à l'entier le plus proche (`round`).
- Retourne `None` si aucune position détenue évaluée n'est valorisable.
- Répartition associée : compteurs `buy_count`, `hold_count`, `sell_count` (verdicts `ACHAT`, `CONSERVER`, `VENDRE` sur les positions détenues évaluées).
- Modèle Pydantic immuable (`ConfigDict(frozen=True)`) : `PortfolioHealthSummary` dans `contracts.py` (exposé dans la réponse `/api/portfolio`).

### 2.2 Delta hebdomadaire
- Stocker dans `alert_states` (ou un champ dédié rétrocompatible sur l'état d'alertes du profil) :
  - `last_weekly_score: int | None = None`
  - `last_weekly_score_at: datetime | None = None`
- À chaque exécution réussie du job digest hebdomadaire, calculer `delta = current_score - last_weekly_score` (si les deux existent), puis persister la nouvelle valeur.
- L'API `/api/portfolio` expose `health: PortfolioHealthSummary | None` incluant `weekly_delta: int | None` (calculé par rapport à `last_weekly_score`, ou `None` avant le premier digest).

---

## 3. Agenda des prochains résultats (Earnings — 0 coût réseau)

### 3.1 Source et fiabilité
- Réutilise `CatalogEntry.stock.earnings_date`, déjà extrait best-effort depuis `yfinance` `ticker.info` (`earningsTimestamp` / `earningsTimestampStart`) par `_extract_earnings_date` (`market_data.py`).
- Filtrage : `now_utc <= earnings_utc <= now_utc + timedelta(days=30)`.
  - Les titres sans `earnings_date` (ETF, certains titres européens) ou avec une date déjà passée sont simplement ignorés.
- Portée : **positions détenues + watchlist** du profil.
- Tri : date croissante (`days_until` croissant, puis symbole alphabétique).
- **Lien explicite avec la réévaluation automatique après résultats** :
  - Aucun nouveau job n'est nécessaire : `should_refresh_gemini` (`web.py`) renvoie déjà `(True, "earnings_passed")` dès que `eval_ts_utc < earnings_utc <= now_utc` (y compris pendant le cooldown de 24 h), aussi bien dans `/jobs/refresh-catalog` que dans `POST /api/eval/{symbol}`.
  - L'UI affiche une mention discrète : *« Réévaluation IA auto après publication »*.

### 3.2 Affichage (`PortfolioPage.tsx`)
- Bloc compact **« Prochains résultats (30j) »** (masqué s'il n'y a aucune échéance) :
  - Symbole, statut (`Détenue` / `Suivie`), date courte locale (`fr-FR`), compte à rebours (`Aujourd'hui`, `J-3`, `J-12`).
  - Clic sur une ligne → ouvre `StockDetailPage` sur le symbole.
- **Badge discret sur la ligne** du tableau portefeuille/watchlist lorsque `0 <= days_until <= 7` (ex. `Résultats J-3`).

---

## 4. Digest hebdomadaire (Web Push)

### 4.1 Réglage profil (`contracts.py` & UI)
- Ajouter sur `AlertSettings` (`contracts.py`) :
  - `weekly_digest_enabled: bool = True` (rétrocompatible avec les profils existants via la valeur par défaut).
- Ajouter un toggle ON/OFF **« Digest hebdomadaire (lundi 8h) »** dans les réglages d'alertes du profil (`LoginOnboardingPage.tsx`).

### 4.2 Contenu de la notification
- Envoyé via l'infrastructure Web Push existante (`web_push.py`).
- **Toujours envoyé** pour les profils avec `weekly_digest_enabled=True` et au moins un abonnement push actif (même en semaine calme, pour confirmer que la veille fonctionne).
- Structure courte (lisible en 10 s sur mobile) :
  - **Titre** : `Bilan hebdo · Santé 74/100 (+2)` (ou sans delta si premier envoi ; ou `Bilan hebdo` si portefeuille vide/non évalué).
  - **Corps** :
    1. **À surveiller cette semaine** : tickers détenus/watchlist dont `earnings_date` tombe dans les **7 prochains jours** (ex. `Résultats : AAPL (J-2), MSFT (J-5)`).
    2. **Changements notables** : alertes `rebalance` / `watch` déclenchées sur les 7 derniers jours (changement de verdict ou franchissement de surpondération), résumées de manière compacte.
    3. **CTA court** : `Voir les X points à vérifier` s'il y a au moins une alerte ou échéance ; sinon `Tout est calme cette semaine.`.
  - **Exclu explicitement** : aucun rappel de quota IA dans le digest.
- URL de destination au clic : `/`.

### 4.3 Endpoint & Cloud Scheduler
- Nouvel endpoint `POST /jobs/weekly-digest` dans `web.py` :
  - Authentification OIDC identique aux autres jobs (`/jobs/refresh-catalog`, `/jobs/monthly-run`).
  - Verrou anti-concurrence non bloquant (`weekly_digest_lock`).
  - Lit les profils, calcule la santé globale + delta, collecte les earnings 7j et les alertes des 7 derniers jours depuis `alert_states`, envoie la push Web Push et met à jour `last_weekly_score` / `last_weekly_score_at`.
  - Planification Cloud Scheduler recommandée : `0 8 * * 1` avec fuseau `Europe/Paris`.

---

## 5. Tests attendus

- `tests/test_portfolio_domain.py` : calcul de `PortfolioHealthSummary` (pondération, couverture partielle, exclusions, répartition Achat/Conserver/Vendre, `None` si vide).
- `tests/test_alerts.py` : génération du payload de digest (semaine active avec earnings + alertes, semaine calme « Tout est calme cette semaine », aucun rappel quota, respect de `weekly_digest_enabled=False`, calcul et persistance de `last_weekly_score`).
- `tests/test_web_api.py` : endpoint `/jobs/weekly-digest` (auth OIDC, verrou, envoi Web Push mocké) et exposition de `health` + `upcoming_earnings` dans `/api/portfolio`.

---

## 6. Non-objectifs

- Pas d'envoi e-mail (Web Push uniquement).
- Pas de suivi de performance en € / P&L historique (pas de dépendance au PRU).
- Pas de rappel de quota IA dans le digest.
- Aucun appel Gemini ou `yfinance` supplémentaire déclenché par `/jobs/weekly-digest`.
