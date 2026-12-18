# Étape 22 — Autocomplétion rapide des symboles et noms (Actions & ETF)

## 1. Objectif
Permettre à l'utilisateur de taper un début de symbole (`"AA"` → `AAPL`) ou un nom d'entreprise/ETF (`"amazon"` → `AMZN`, `"msci world"` → `CW8.PA` / `IWDA.AS`) dans la barre de recherche et d'obtenir des suggestions instantanées (< 10 ms).

## 2. Stratégie de stockage & performance
Pour garantir une réactivité instantanée à chaque frappe sans multiplier les lectures Firestore ni les appels réseau :
- **Index statique léger servi par le backend + mis en cache côté client** :
  - Fichier JSON compact embarqué dans le package/build (ex. `src/portfolio_tracker/data/ticker_index.json` ou généré via `scripts/build_ticker_index.py`), couvrant les principaux indices et ETF :
    - **Actions** : S&P 500, NASDAQ 100, CAC 40, DAX 40, EURO STOXX 50.
    - **ETF** : principaux ETF UCITS / US populaires (MSCI World, S&P 500, NASDAQ, Émergents, Europe, Obligataires).
  - Format minimal par entrée (~50 octets) : `{"s": "AAPL", "n": "Apple Inc.", "e": "NASDAQ", "t": "EQUITY"}` (~1 500 à 2 500 titres = **~100–150 Ko** au total, ~30 Ko gzippé).
- **Endpoint `GET /api/tickers/index`** (authentifié) :
  - Retourne l'index statique fusionné en mémoire avec les titres supplémentaires déjà présents dans le catalogue Firestore (`catalog`), avec en-tête `Cache-Control: private, max-age=3600` (ou `ETag`).
- **Filtrage côté client (React)** :
  - Chargé une seule fois à l'ouverture de l'onglet *Actions & Eval* (ou en tâche de fond après connexion) et conservé en mémoire / `sessionStorage`.
  - Filtrage instantané à chaque frappe sur :
    1. Correspondance exacte / préfixe sur le symbole (`s`),
    2. Correspondance insensible à la casse / accents sur le nom (`n`),
    3. Limitation aux **8–10 meilleurs résultats** dans un menu déroulant sous la barre de recherche.

## 3. Mise à jour de l'index
- **Statique** : un script `scripts/build_ticker_index.py` permet de régénérer périodiquement la liste des constituants (S&P 500, CAC 40, DAX, ETF populaires).
- **Dynamique** : toute nouvelle action ou ETF recherché manuellement via `POST /api/stocks/{symbol}/search` et ajouté au catalogue Firestore enrichit automatiquement la réponse de `GET /api/tickers/index` (mise en cache mémoire côté serveur avec TTL 1h).
- **Fallback libre** : si le titre recherché n'apparaît pas dans les suggestions (ex. small cap), l'utilisateur peut toujours taper le symbole exact et cliquer sur **Rechercher** (`yfinance`).

## 4. Critères d'acceptation
- Taper `"AA"` propose `AAPL` en tête de liste ; taper `"amazon"` propose `AMZN`.
- Aucun appel réseau par frappe clavier (filtrage 100 % local sur l'index chargé).
- Sélectionner une suggestion remplit le champ et lance directement la recherche `yfinance` (`POST /api/stocks/{symbol}/search`).
- `python3 harness/check.py` et `npm run build` verts.
