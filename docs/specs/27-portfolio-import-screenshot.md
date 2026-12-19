# Plan d'implémentation — Import de portefeuille par capture d'écran

## Goal Description

Implémenter la fonctionnalité MVP d'import de portefeuille par **image / capture d'écran** dans `portfolio-tracker` :
1. L'utilisateur envoie une capture (`PNG`, `JPEG`, `WEBP`, ≤ 5 Mo) depuis un bouton **« Importer par capture »** dans la page Portefeuille ([PortfolioPage.tsx](file:///Users/sachamac/Documents/Dev/Antigravity/Sandbox/02-portfolio-tracker/frontend/src/pages/PortfolioPage.tsx)).
2. Le backend extrait les lignes candidates en mémoire via **Gemini Vision** (jamais stockées dans Firestore/GCS), exécute une **normalisation / résolution déterministe** contre l'index de tickers fusionné (`ticker_index.json` + catalogue), puis utilise **Gemini en repli ciblé** pour les lignes ambiguës ou les codes ISIN.
3. L'UI affiche un **écran d'aperçu avec diff obligatoire** (mode **Fusionner** ou **Remplacer tout**), signale les doublons (somme des quantités pré-sélectionnée), exclut par défaut les lignes non résolues (corrigeables via autocomplétion), et bloque la validation au-delà de `MAX_PORTFOLIO_POSITIONS = 200`.
4. À la validation, le snapshot est persisté atomiquement dans Firestore et les **nouvelles positions** non encore présentes/évaluées dans le catalogue déclenchent une **évaluation complète automatique (`yfinance` + Gemini)** résiliente par titre.

---

## User Review Required

> [!IMPORTANT]
> **Transport de l'image : JSON base64 vs `multipart/form-data`**
> `python-multipart` n'est pas installé dans [pyproject.toml](file:///Users/sachamac/Documents/Dev/Antigravity/Sandbox/02-portfolio-tracker/pyproject.toml). Ce plan propose un payload **JSON base64** (`image_base64` + `mime_type`, plafonné à 5 Mo d'octets décodés) afin d'éviter toute nouvelle dépendance backend et de réutiliser le client JSON existant [client.ts](file:///Users/sachamac/Documents/Dev/Antigravity/Sandbox/02-portfolio-tracker/frontend/src/api/client.ts). Signalez si vous préférez ajouter `python-multipart` pour du `multipart/form-data`.

> [!WARNING]
> **Évaluation automatique complète (`yfinance` + Gemini) et timeouts Cloud Run**
> Évaluer séquentiellement 15 à 30 nouvelles lignes dans la même requête HTTP de `commit` peut dépasser les timeouts réseau/Cloud Run. Ce plan propose :
> - de **persister d'abord le `PortfolioSnapshot` atomiquement** (garantissant qu'aucun import n'est perdu) ;
> - d'exécuter ensuite l'évaluation des nouvelles positions **en lot borné avec isolation d'erreur par titre** (seuil synchrone `MAX_SYNC_EVAL_PER_IMPORT = 10`, puis `BackgroundTasks` pour le surplus) ;
> - de retourner un statut explicite par titre : `already_evaluated`, `evaluated`, `pending`, ou `failed` (sans jamais annuler la sauvegarde du snapshot).

---

## Architecture & Flux

```mermaid
sequenceDiagram
    participant UI as PWA (ImportPortfolioModal)
    participant API as FastAPI (web.py)
    participant IMP as portfolio_import.py
    participant GEM as Gemini REST API
    participant YF as yfinance + CatalogStore
    participant DB as PortfolioStore (Firestore)

    UI->>API: POST /api/portfolio/import/preview (image_base64, mime_type, mode)
    API->>API: Auth + Rate limit (5/h/user) + Validation MIME/magic bytes/5 Mo
    API->>IMP: extract_and_match_screenshot(...)
    IMP->>GEM: Vision extraction (responseSchema -> lignes brutes)
    IMP->>IMP: Résolution déterministe (SYMBOL_PATTERN + ticker_index fusionné)
    opt Lignes ambiguës / ISIN non résolus
        IMP->>GEM: Repli ciblé resolution ticker Yahoo Finance
    end
    IMP->>IMP: Déduplication (somme) + calcul du diff vs snapshot actuel
    API-->>UI: ImportPreviewResponse (aucune écriture DB)

    Note over UI: Aperçu, mode merge/replace, correction manuelle,<br/>blocage si total > 200

    UI->>API: POST /api/portfolio/import/commit (mode, positions[])
    API->>API: Validation Pydantic stricte (symbol, shares >= 0, <= 200, unicité)
    API->>DB: Sauvegarde atomique du PortfolioSnapshot
    API->>YF: Évaluation complète des nouvelles positions absentes/non évaluées
    API-->>UI: ImportCommitResponse (snapshot mis à jour + statuts par symbole)
```

---

## Proposed Changes

### 1. Contrats Pydantic partagés

#### [MODIFY] [contracts.py](file:///Users/sachamac/Documents/Dev/Antigravity/Sandbox/02-portfolio-tracker/src/portfolio_tracker/contracts.py)

Ajouter des modèles immuables (`ConfigDict(frozen=True, allow_inf_nan=False)`) dédiés à l'import, réutilisant `normalize_symbol`, `MAX_POSITION_SHARES`, `MAX_PORTFOLIO_POSITIONS` et `_reject_bool_number` :
- `ImportMode = Literal["merge", "replace"]`
- `ImportRowStatus = Literal["matched", "ambiguous", "not_found"]`
- `ImportDiffAction = Literal["add", "update", "sum_duplicate", "unchanged", "remove", "skip"]`
- `RawExtractedPosition`: `raw_name: str`, `raw_symbol: str | None`, `raw_isin: str | None`, `shares: float` (`ge=0, le=MAX_POSITION_SHARES`).
- `ImportPreviewRow`:
  - `row_id: str`
  - `raw_name: str`
  - `raw_symbol: str | None`
  - `raw_isin: str | None`
  - `status: ImportRowStatus`
  - `matched_symbol: str | None`
  - `matched_name: str | None`
  - `resolution_source: Literal["deterministic", "gemini_fallback", "none"]`
  - `shares: float` (quantité détectée/sommée)
  - `existing_shares: float | None`
  - `resulting_shares: float | None`
  - `duplicate_count: int = 1`
  - `included: bool` (`True` si `matched`, `False` si `ambiguous` / `not_found`)
  - `diff_action: ImportDiffAction`
  - `note: str | None = None`
- `ImportPreviewRequest`: `image_base64: str`, `mime_type: Literal["image/png", "image/jpeg", "image/webp"]`, `mode: ImportMode = "merge"`.
- `ImportPreviewResponse`: `mode: ImportMode`, `rows: list[ImportPreviewRow]`, `existing_count: int`, `projected_count: int`, `exceeds_max_positions: bool`, `max_positions: int`, `removed_symbols: list[str]` (non vide en mode `replace`).
- `ImportCommitItem`: `symbol: str`, `shares: float` (`ge=0, le=MAX_POSITION_SHARES`).
- `ImportCommitRequest`: `mode: ImportMode`, `positions: list[ImportCommitItem]` (validateur d'unicité des symboles).
- `ImportEvaluationStatus = Literal["already_evaluated", "evaluated", "pending", "failed"]`
- `ImportSymbolResult`: `symbol: str`, `status: ImportEvaluationStatus`, `error: str | None = None`.
- `ImportCommitResponse`: `status: Literal["ok"]`, `mode: ImportMode`, `applied_count: int`, `total_positions: int`, `results: list[ImportSymbolResult]`, `updated_at: datetime`.

---

### 2. Service métier d'import & résolution

#### [NEW] `src/portfolio_tracker/portfolio_import.py`

Module autonome, testable en isolation sans FastAPI ni Firestore ni réseau :
- Constantes :
  - `MAX_IMPORT_IMAGE_BYTES = 5 * 1024 * 1024` (5 Mo)
  - `MAX_IMPORT_BASE64_LENGTH = ((MAX_IMPORT_IMAGE_BYTES + 2) // 3) * 4 + 16`
  - `ALLOWED_IMPORT_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/webp"})`
  - `MAX_EXTRACTED_ROWS = 200`
- `validate_and_decode_image(image_base64: str, mime_type: str) -> bytes` :
  - rejette les types MIME non autorisés ;
  - vérifie la taille base64 avant décodage (`ValueError` explicite) ;
  - décode strictement (`base64.b64decode(..., validate=True)`) ;
  - vérifie la taille décodée `<= MAX_IMPORT_IMAGE_BYTES` ;
  - vérifie les **magic bytes** :
    - PNG : `\x89PNG\r\n\x1a\n`
    - JPEG : `\xff\xd8\xff`
    - WEBP : `RIFF....WEBP`
- `resolve_ticker_deterministic(raw_symbol: str | None, raw_name: str, index_entries: Sequence[Mapping[str, str]]) -> tuple[str | None, str | None, ImportRowStatus]` :
  - 1. Si `raw_symbol` normalisé correspond à une entrée exacte de l'index → `matched`.
  - 2. Si `raw_symbol` est valide au sens `SYMBOL_PATTERN` (sans être un ISIN `^[A-Z]{2}[A-Z0-9]{9}[0-9]$`) et qu'aucun conflit de nom → proposé en `ambiguous`.
  - 3. Recherche normalisée (minuscules, suppression accents/ponctuation juridique `SA`, `INC`, `SE`, `AG`, `NV`, `ETF`, `UCITS`) sur le nom dans `index_entries` :
     - 1 match exact ou unique fort → `matched` ;
     - plusieurs candidats → `ambiguous` ;
     - 0 match → `not_found`.
- `class PortfolioScreenshotExtractor(Protocol)` & `GeminiScreenshotExtractor` :
  - Réutilise `portfolio_tracker._http.request_json` et `DEFAULT_GEMINI_API_BASE_URL` / `DEFAULT_GEMINI_MODEL` (pattern identique à [evaluator.py](file:///Users/sachamac/Documents/Dev/Antigravity/Sandbox/02-portfolio-tracker/src/portfolio_tracker/evaluator.py)) :
    - `extract_positions(image_bytes: bytes, mime_type: str) -> list[RawExtractedPosition]` via `inlineData` (`mimeType`, `data`) + `responseSchema` JSON strict.
    - `resolve_ambiguous_symbols(candidates: Sequence[RawExtractedPosition]) -> dict[str, str | None]` (appel texte JSON structuré unique pour les lignes `ambiguous`/`not_found` afin de mapper noms/ISIN → ticker Yahoo Finance).
- `build_import_preview(...) -> ImportPreviewResponse` :
  - déduplique les lignes résolues intra-capture en **sommant `shares`** (`duplicate_count`), en ajoutant une `note` lisible ;
  - calcule le diff vs `current_snapshot` selon `mode` (`merge` : somme des quantités si déjà présent ; `replace` : liste `removed_symbols` pour tout symbole existant absent de la capture) ;
  - calcule `projected_count` et `exceeds_max_positions = projected_count > MAX_PORTFOLIO_POSITIONS` ;
  - exclut par défaut (`included=False`) toute ligne `ambiguous` ou `not_found`.
- `apply_import_commit(current_snapshot: PortfolioSnapshot, items: Sequence[ImportCommitItem], mode: ImportMode, *, now: datetime) -> tuple[PortfolioSnapshot, list[str]]` :
  - applique `merge` ou `replace`, préserve `avg_cost` existant si `merge` sur un symbole déjà détenu, préserve `cash` existant ;
  - retourne `(new_snapshot, new_symbols)` où `new_symbols` liste les symboles nouvellement ajoutés (absents de l'ancien snapshot) à évaluer ;
  - lève `ValueError` si `len(positions) > MAX_PORTFOLIO_POSITIONS`.

---

### 3. Sécurité & Rate Limiting

#### [MODIFY] [_web_security.py](file:///Users/sachamac/Documents/Dev/Antigravity/Sandbox/02-portfolio-tracker/src/portfolio_tracker/_web_security.py)

Ajouter la configuration du rate limiter dédié à l'import, calqué sur `resolve_search_rate_limit_*` :
- `IMPORT_RATE_LIMIT_MAX_ENV_VAR = "PORTFOLIO_IMPORT_RATE_LIMIT_MAX"` (défaut : `5`)
- `IMPORT_RATE_LIMIT_WINDOW_SECONDS_ENV_VAR = "PORTFOLIO_IMPORT_RATE_LIMIT_WINDOW_SECONDS"` (défaut : `3600.0` — 1 heure)
- Fonctions `resolve_import_rate_limit_max()` et `resolve_import_rate_limit_window_seconds()`.

---

### 4. Endpoints FastAPI

#### [MODIFY] [web.py](file:///Users/sachamac/Documents/Dev/Antigravity/Sandbox/02-portfolio-tracker/src/portfolio_tracker/web.py)

Instancier un `_SlidingWindowRateLimiter` dédié (`import_rate_limiter`) et un `PortfolioScreenshotExtractor` injectable (pour les tests unitaires isolés), puis exposer deux endpoints authentifiés :

1. `POST /api/portfolio/import/preview`
   - Protégé par session utilisateur + `import_rate_limiter` (clé `profile.id`, HTTP `429` avec `Retry-After` au-delà de 5/h).
   - Valide et décode l'image **strictement en mémoire** (`validate_and_decode_image`), jamais écrite sur disque ni stockée dans Firestore/GCS.
   - Ne journalise jamais le contenu base64 de l'image ni de secrets API (réutilise `sanitize_error_message`).
   - Appelle `extractor.extract_positions(...)`, résout avec `_get_merged_ticker_index()`, puis appelle `extractor.resolve_ambiguous_symbols(...)` uniquement s'il reste des lignes `ambiguous`/`not_found` (en vérifiant chaque ticker renvoyé avec `normalize_symbol` + existence dans l'index ou marquage `ambiguous` si hors index).
   - Retourne `ImportPreviewResponse`.

2. `POST /api/portfolio/import/commit`
   - Protégé par session utilisateur.
   - Charge les préférences courantes, applique `apply_import_commit(...)` et persiste le `PortfolioSnapshot` atomiquement via le `PortfolioStore` (rejet HTTP `400` si `> 200` positions ou symbole invalide).
   - Pour chaque symbole dans `new_symbols` :
     - vérifie `catalog_store.get_entry(symbol)` ;
     - si déjà évalué → `already_evaluated` ;
     - sinon exécute `market_data_provider.get(symbol)` + `evaluator.evaluate(stock)` + `catalog_store.save_entry(...)` (avec capture d'exception par titre → `failed` + message court sanitisé, sans annuler la sauvegarde du portefeuille) ;
     - si le nombre de titres à évaluer dépasse `MAX_SYNC_EVAL_PER_IMPORT = 10`, les suivants passent en `BackgroundTasks` et retournent `pending`.
   - Enregistre les compteurs d'usage API (`yfinance` / `gemini`) selon le mécanisme existant dans `web.py`.
   - Retourne `ImportCommitResponse`.

---

### 5. Frontend PWA (React / TypeScript / Tailwind)

#### [MODIFY] [api.ts](file:///Users/sachamac/Documents/Dev/Antigravity/Sandbox/02-portfolio-tracker/frontend/src/types/api.ts)
Ajouter les types TypeScript miroirs : `ImportMode`, `ImportRowStatus`, `ImportDiffAction`, `ImportPreviewRequest`, `ImportPreviewRow`, `ImportPreviewResponse`, `ImportCommitItem`, `ImportCommitRequest`, `ImportEvaluationStatus`, `ImportSymbolResult`, `ImportCommitResponse`.

#### [MODIFY] [client.ts](file:///Users/sachamac/Documents/Dev/Antigravity/Sandbox/02-portfolio-tracker/frontend/src/api/client.ts)
Ajouter :
- `previewPortfolioImport(payload: ImportPreviewRequest): Promise<ImportPreviewResponse>`
- `commitPortfolioImport(payload: ImportCommitRequest): Promise<ImportCommitResponse>`

#### [NEW] `frontend/src/components/ImportPortfolioModal.tsx`
Modale / tiroir **mobile-first** (plein écran ou bottom-sheet sur mobile, modale centrée sur desktop) en 4 étapes fluides :
1. **Sélection de l'image** : `<input type="file" accept="image/png,image/jpeg,image/webp" />` (accès galerie/photo natif sur mobile), validation locale taille ≤ 5 Mo et type MIME, aperçu miniature + sélecteur de mode (**Fusionner** / **Remplacer tout**).
2. **Analyse en cours** : indicateur de chargement clair (*« Lecture de la capture et résolution des tickers… »*).
3. **Aperçu avec diff obligatoire** :
   - résumé chiffré : lignes détectées, ajouts, mises à jour, doublons sommés, non résolues, supprimées (si `replace`), total projeté `X / 200` ;
   - bannière d'alerte bloquante si `total > 200` (bouton Valider désactivé) ;
   - pour chaque ligne : case d'inclusion (`included`), badge de statut (`Résolu`, `Ambigu`, `Introuvable`, `Doublon ×N`), édition rapide de la quantité, et **recherche autocomplétée** réutilisant `api.getTickerIndex()` pour corriger une ligne ambiguë/introuvable (elle passe alors en `Résolu` et s'active automatiquement).
4. **Résultat de l'import** : récapitulatif des statuts par nouveau titre (`Évalué`, `Déjà en catalogue`, `En cours`, `Échec`), bouton *« Terminer »* qui rafraîchit le portefeuille (`onImported`).

#### [MODIFY] [PortfolioPage.tsx](file:///Users/sachamac/Documents/Dev/Antigravity/Sandbox/02-portfolio-tracker/frontend/src/pages/PortfolioPage.tsx)
Ajouter un bouton secondaire **« Importer »** (icône `Upload` / `Camera` de `lucide-react`) à côté du bouton de rafraîchissement dans l'en-tête, qui ouvre `ImportPortfolioModal` et appelle `onRefresh()` à la fin de l'import.

---

## Verification Plan

### Automated Tests

#### [NEW] `tests/test_portfolio_import.py`
Tests unitaires isolés (mocks complets, aucun appel réseau réel) couvrant :
- Validation et décodage image : PNG/JPEG/WEBP valides, MIME refusé (`application/pdf`, `image/gif`), magic bytes incohérents, taille > 5 Mo, base64 invalide.
- Résolution déterministe : match exact par ticker, match par nom normalisé (insensible à la casse/accents/suffixes légaux), ambiguïté multi-candidats, titre introuvable.
- Déduplication & diff : doublons intra-capture sommés (`duplicate_count`), mode `merge` (somme avec existant), mode `replace` (`removed_symbols`), lignes `ambiguous`/`not_found` exclues par défaut (`included=False`).
- Application commit : préservation de `cash` et `avg_cost` en mode `merge`, blocage strict si `> MAX_PORTFOLIO_POSITIONS (200)`, rejet de doublons et symboles invalides.
- Gemini extractor : construction correcte du payload `inlineData` + `responseSchema`, parsing de la réponse, repli uniquement sur les lignes non résolues, sanitisation des erreurs.

#### [NEW] `tests/test_web_import.py`
Tests d'intégration FastAPI (`TestClient`, store + extractor + market_data + evaluator mockés) :
- `POST /api/portfolio/import/preview` : 401 non authentifié, 400 image invalide/trop lourde, 429 après 5 appels/h, 200 sans mutation DB.
- `POST /api/portfolio/import/commit` : 200 mode `merge` et `replace`, blocage 400 si > 200 positions, sauvegarde persistée même si l'évaluation d'un ticker échoue (`status: "failed"`), `already_evaluated` quand déjà présent au catalogue, `pending` au-delà du seuil synchrone.

Commandes de vérification :
```zsh
python3 harness/check.py
cd frontend && npm run build
```

### Manual Verification
1. Sur desktop et mobile (viewport responsive) : ouvrir **Portefeuille → Importer**, envoyer une capture d'écran PNG/JPEG de courtier.
2. Vérifier la détection des lignes, l'alerte de doublon, la correction d'une ligne ambiguë via l'autocomplétion, et le basculement **Fusionner / Remplacer tout**.
3. Valider l'import et vérifier que les nouvelles positions apparaissent dans le portefeuille avec leur statut d'évaluation (`yfinance` + Gemini).
4. Tester l'envoi d'une image > 5 Mo ou d'un fichier non image pour confirmer le rejet immédiat avec message clair.
