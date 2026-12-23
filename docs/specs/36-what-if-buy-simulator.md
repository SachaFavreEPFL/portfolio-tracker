# Spécification 36 — Simulateur « Et si j'achète X €… ? »

## 1. Objectif

Permettre à l'utilisateur de tester l'impact d'un achat envisagé **avant de passer un ordre** (ou de consommer un appel `advise` IA) directement depuis la fiche d'une action (`StockDetailPage.tsx`).

**Zéro coût IA, zéro appel réseau supplémentaire** (repose uniquement sur les valorisations, taux de change effectifs, secteurs/pays et scores déjà chargés dans la PWA).

---

## 2. Emplacement & UX (`frontend/src/pages/StockDetailPage.tsx`)

- **Panneau dépliable** (fermé par défaut pour garder la fiche légère) : *« Simuler un achat »*.
- Disponible pour **tout titre disposant d'un cours valide**, qu'il soit :
  - déjà détenu en portefeuille,
  - dans la watchlist,
  - ou nouvellement recherché.
- **Champ de saisie** :
  - Montant envisagé dans la **devise de base du profil** (ex. `EUR` ou `USD`).
  - Raccourcis rapides discrets (ex. `500`, `1 000`, `2 500`, `5 000`).
  - Validation : nombre fini strictement positif (`0 < montant <= 1_000_000_000`).

---

## 3. Calculs (module pur `frontend/src/utils/whatIfSimulator.ts`)

Soit $V_0$ la valeur totale actuelle du portefeuille (actions détenues + cash, dans `base_currency`), $A$ le montant simulé (dans `base_currency`), et $V_1 = V_0 + A$.
*(Hypothèse simple : apport de nouveau capital, donc $V_1 = V_0 + A$.)*

### 3.1 Avant / Après calculés
1. **Poids du titre** :
   - Avant : $w_0 = \frac{v_0}{V_0} \times 100$ (`0 %` si non détenu ou $V_0 = 0$).
   - Après : $w_1 = \frac{v_0 + A}{V_1} \times 100$.
   - **Alerte concentration** : mise en avant claire si $w_1 > \text{max\_position\_pct}$ du profil (ex. *« Dépasse votre plafond de 25 % »*).
2. **Exposition secteur** (si `sector` connu) :
   - Part du secteur dans le portefeuille avant → après.
3. **Exposition pays** (si `country` connu) :
   - Part du pays dans le portefeuille avant → après.
4. **Score de santé global estimé** (cohérent avec la Spec 34) :
   - Si le titre simulé dispose d'un `evaluation.score`, recalculer la moyenne pondérée des positions évaluées en incluant $+A$ au poids du titre.
   - Sinon, afficher le score inchangé avec une mention discrète *« Titre non évalué — score global non recalculé »*.
5. **Quantité indicative** (si devise identique ou taux FX disponible) :
   - Nombre estimé d'actions (`montant / prix_converti`, affiché à titre purement indicatif).

### 3.2 Composant dédié (`frontend/src/components/WhatIfSimulator.tsx`)
- Composant autonome et réutilisable, sans état global.
- Affichage épuré : 3–4 lignes `Avant → Après` avec `tabular-nums`, badge d'alerte si dépassement de `max_position_pct`.
- Respecte la palette et les conventions visuelles existantes de la PWA.

---

## 4. Non-objectifs

- Pas de simulation multi-titres dans cette itération (1 titre à la fois depuis sa fiche).
- Pas de persistance en base (calcul purement éphémère côté client).
- Pas de passage d'ordre réel ni de modification du snapshot.
- Pas d'appel Gemini ni `yfinance` supplémentaire.
