# Étape 23 — Refonte des alertes passives orientées DCA & Cherry Picking

## 1. Objectif
Recentrer le système d'alertes sur les besoins réels d'un petit investisseur pratiquant le **DCA** et un peu de **cherry picking**, qui n'a pas le temps de suivre ses titres tous les jours : l'application doit uniquement répondre à deux questions claires et éviter le bruit inutile.

## 2. Les 2 catégories d'alertes conservées
Suppression des signaux superflus (`NEAR_52W_LOW`, `NEAR_52W_HIGH`, `PRICE_SURGE`, `PRICE_DROP`, `SCORE_SURGE` isolé) qui génèrent de la fatigue.

1. **`REBALANCE` — « Dois-je rééquilibrer une action ? »**
   - Déclenché sur une **position détenue** (`shares > 0`) lorsque :
     - son poids dépasse `max_position_pct` (surpondération par rapport à la règle du profil), **ou**
     - son verdict passe à `VENDRE` (signal fort d'allègement/sortie).
2. **`WATCH` — « Dois-je surveiller une action ? »**
   - Déclenché lorsqu'une **position détenue** se dégrade (`ACHAT` → `CONSERVER`, ou chute significative de score ≥ seuil configuré), **ou**
   - lorsqu'une action en **watchlist** devient attractive (`CONSERVER`/`VENDRE` → `ACHAT`).

## 3. Simplification du modèle & des réglages (`contracts.py` + Frontend)
- Simplifier `AlertSettings` :
  - `enabled: bool = True`
  - `notify_rebalance: bool = True`
  - `notify_watch: bool = True`
  - `score_drop_threshold: int = 10` *(seuil de dégradation de score pour position détenue)*
  - `cooldown_hours: int = 168` *(7 jours par défaut, adapté au rythme DCA)*
- Conserver la rétrocompatibilité lors de la lecture d'anciens profils ayant les anciens champs `AlertSettings` (`extra="ignore"` ou migration douce).

## 4. Restitution dans la PWA (sans Telegram)
- Lors de `POST /jobs/refresh-catalog`, les alertes déclenchées (filtrées par cooldown) sont enregistrées dans Firestore pour le profil concerné (ex. sous-collection ou champ `pending_alerts` / `alert_inbox` limité aux ~20 dernières alertes).
- Dans la PWA :
  - Encart synthétique en haut de **Portefeuille** (uniquement si des alertes non lues existent) regroupant clairement :
    - *À rééquilibrer* (`REBALANCE`)
    - *À surveiller* (`WATCH`)
  - Bouton pour consulter la fiche du titre ou marquer les alertes comme lues (`POST /api/alerts/ack`).

## 5. Critères d'acceptation
- Seuls les 2 types d'alertes (`REBALANCE`, `WATCH`) sont générés lors du rafraîchissement catalogue.
- Les réglages d'alertes dans *Conseils & Alertes* ne présentent plus les seuils superflus (52 semaines, variation prix journalière).
- Les alertes non lues sont visibles dans la PWA et peuvent être acquittées.
- `python3 harness/check.py` et `npm run build` verts.
