# Spécification 31 — Notifications Web Push (Android & iOS 16.4+)

## 1. Objectif

Ajouter de **vraies notifications système (Web Push / VAPID)** sur Android (Chrome) et iPhone (iOS 16.4+, PWA ajoutée à l'écran d'accueil), **tout en conservant intégralement les alertes in-app existantes** (`GET /api/alerts`, `POST /api/alerts/ack`, affichage dans `PortfolioPage.tsx`).

Coût infrastructure : **0 €** (aucun SDK Firebase Cloud Messaging payant ni compte Play Store/App Store requis).

---

## 2. Principes d'architecture

- **Additif et non bloquant (best-effort)** :
  - Si les clés VAPID ne sont pas configurées, l'API et les alertes in-app continuent de fonctionner normalement (`GET /api/push/public-key` retourne `{"enabled": false, "public_key": null}`).
  - Un échec d'envoi push sur un appareil ne bloque jamais la persistance ni l'acquittement des alertes in-app.
- **Multi-appareils par profil** :
  - Un même profil peut enregistrer plusieurs abonnements (ex. téléphone Android + ordinateur).
  - Les abonnements expirés ou révoqués (`404` / `410 Gone` retournés par le serveur push) sont **supprimés automatiquement**.
- **Service Worker minimal et sûr** :
  - Conservation de `strategies: 'generateSW'` dans `frontend/vite.config.ts` en ajoutant `importScripts: ['/sw-push.js']` sous `workbox`, pour ne prendre aucun risque de régression sur le cache Workbox existant.
- **Sécurité** :
  - Validation stricte des `endpoint` (HTTPS uniquement, longueur bornée, pas d'URL locale/privée).
  - Clé privée `VAPID_PRIVATE_KEY` stockée exclusivement côté serveur (Secret Manager / variable d'env Cloud Run), jamais exposée ni journalisée.
  - Plafond raisonnable d'abonnements par profil (ex. `10` appareils max).

---

## 3. Contrats et stockage

### 3.1 Modèles Pydantic (`src/portfolio_tracker/contracts.py`)
```python
class PushSubscriptionKeys(BaseModel):
    model_config = ConfigDict(frozen=True)
    p256dh: str
    auth: str

class PushSubscriptionRecord(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str                  # hash SHA-256 tronqué de endpoint (idempotent)
    endpoint: str            # HTTPS uniquement
    keys: PushSubscriptionKeys
    created_at: datetime
    updated_at: datetime
```

### 3.2 Store (`PushSubscriptionStore`)
- `InMemoryPushSubscriptionStore` (tests unitaires / fallback local).
- `FirestorePushSubscriptionStore` (collection `push_subscriptions` ou sous-collection par profil `profiles/{profile_id}/push_subscriptions`).
- Méthodes :
  - `list_for_profile(profile_id: str) -> list[PushSubscriptionRecord]`
  - `upsert(profile_id: str, record: PushSubscriptionRecord) -> PushSubscriptionRecord`
  - `delete(profile_id: str, subscription_id: str) -> bool`
  - `delete_by_endpoint(profile_id: str, endpoint: str) -> bool`

---

## 4. Service d'envoi Web Push (`src/portfolio_tracker/web_push.py`)

### 4.1 Dépendance
- Ajouter `pywebpush>=2.0.0` dans `pyproject.toml` (et régénérer `requirements.lock` si nécessaire).

### 4.2 Variables d'environnement
| Variable | Obligatoire | Description |
| :--- | :--- | :--- |
| `VAPID_PUBLIC_KEY` | Oui pour activer push | Clé publique VAPID (Base64 URL-safe) exposée au frontend |
| `VAPID_PRIVATE_KEY` | Oui pour activer push | Clé privée VAPID (Secret Manager / env Cloud Run) |
| `VAPID_SUBJECT` | Oui pour activer push | Contact émetteur (ex. `mailto:ton-email@exemple.com`) |

### 4.3 Comportement d'envoi
- `send_push_to_profile(profile_id, title, body, url="/", tag=None) -> tuple[int, int]` (retourne `(sent_count, removed_count)`).
- Payload JSON transmis au Service Worker :
  ```json
  {
    "title": "Alerte de test",
    "body": "Ceci est une notification de test pour vérifier vos alertes.",
    "url": "/",
    "tag": "portfolio-tracker-test"
  }
  ```
- Si `WebPushException` avec statut HTTP `404` ou `410` : supprimer l'abonnement obsolète en base.
- Si autre erreur (ex. timeout, `5xx`) : log sanitizé (sans clés ni tokens), continuer avec les autres appareils.

---

## 5. API Backend (`src/portfolio_tracker/web.py`)

| Endpoint | Méthode | Auth | Rôle |
| :--- | :--- | :--- | :--- |
| `/api/push/public-key` | `GET` | Session | Retourne `{ "enabled": bool, "public_key": str \| null }` |
| `/api/push/subscribe` | `POST` | Session | Valide et enregistre/met à jour un abonnement push pour le profil |
| `/api/push/unsubscribe` | `POST` | Session | Supprime l'abonnement correspondant à l'`endpoint` fourni |

### Déclencheurs d'envoi push (en complément des alertes in-app)
1. **`POST /api/alerts/test`** :
   - Crée l'alerte in-app `TEST` (comportement existant conservé).
   - Envoie **en plus** une notification Web Push aux appareils abonnés du profil.
   - Ajoute `push: { "enabled": bool, "sent": int, "removed": int }` dans la réponse.
2. **`POST /jobs/monthly-run`** :
   - Après `resolved_inbox_store.append_alerts(...)`, envoie une notification push par alerte déclenchée (ou un résumé si > 1 alerte sur un même profil).
3. *(Optionnel, phase 2)* : envoi d'une notification push lors d'un krach `>= 15 %` détecté dans `/jobs/refresh-catalog?include_gemini=true`.

---

## 6. Frontend PWA

### 6.1 Service Worker (`frontend/public/sw-push.js`)
- Écoute `push` :
  - Parse `event.data.json()` avec valeurs par défaut sûres.
  - Appelle `self.registration.showNotification(title, { body, icon: '/pwa-192x192.png', badge: '/pwa-192x192.png', tag, data: { url } })`.
- Écoute `notificationclick` :
  - Ferme la notification.
  - Focus une fenêtre ouverte de la PWA si présente, sinon ouvre `clients.openWindow(url)`.

### 6.2 Config Vite (`frontend/vite.config.ts`)
- Sous `workbox`, ajouter :
  ```ts
  importScripts: ['/sw-push.js'],
  ```
- Conserver `strategies: 'generateSW'` et tout le `runtimeCaching` existant.

### 6.3 UI Réglages (`frontend/src/pages/AdvisorySettingsPage.tsx`)
Dans la carte **Alertes**, à côté des paramètres existants :
- Bouton **« Activer les notifications push »** / **« Désactiver sur cet appareil »** :
  1. Vérifie le support navigateur (`'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window`).
  2. Récupère `VAPID_PUBLIC_KEY` via `GET /api/push/public-key`.
  3. Demande `Notification.requestPermission()`.
  4. Appelle `registration.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey })`.
  5. Envoie l'abonnement à `POST /api/push/subscribe`.
- Si **iOS hors mode standalone** (onglet Safari classique) :
  - Afficher un message clair : *« Sur iPhone, ajoutez d'abord l'app à l'écran d'accueil (Partager → Sur l'écran d'accueil), puis ouvrez-la depuis l'icône pour activer les notifications. »*
- Le bouton existant **« Tester une alerte »** :
  - Crée toujours l'alerte in-app dans l'onglet Portefeuille.
  - Envoie aussi une vraie notification push sur les appareils abonnés et affiche le résultat (`push.sent`).

---

## 7. Tests unitaires et vérification

- Backend (`tests/test_web_push.py` et `tests/test_web_api.py`) :
  - Validation `endpoint` (rejet HTTP non sécurisé, URL vide, payload trop grand).
  - Cycle `subscribe` → `unsubscribe`, idempotence sur le même `endpoint`.
  - Mock de `pywebpush.webpush` : envoi nominal, nettoyage auto sur `404` / `410`, tolérance sur erreur réseau/`500`.
  - `GET /api/push/public-key` retourne `enabled: false` sans clés VAPID.
  - `POST /api/alerts/test` crée l'alerte in-app **et** déclenche l'envoi push sans échouer si le push est désactivé.
- Boucle de vérification obligatoire :
  ```zsh
  python3 harness/check.py
  ```

---

## 8. Actions manuelles (à faire de ton côté)

> [!IMPORTANT]
> Ces étapes ne doivent pas être automatisées dans le code/Git (car elles manipulent une clé privée).

### 8.1 Générer la paire de clés VAPID (une seule fois)
Après installation de `pywebpush` (ou via `npx web-push`), exécute :
```zsh
npx web-push generate-vapid-keys
```
Tu obtiendras deux chaînes :
- **Public Key** → `VAPID_PUBLIC_KEY`
- **Private Key** → `VAPID_PRIVATE_KEY`

*(Alternative Python si `pywebpush` est installé : `python3 -m pywebpush --gen` ou via le module `py_vapid`.)*

### 8.2 Configurer les variables sur Cloud Run
Ajoute les 3 variables dans ton service Cloud Run (de préférence `VAPID_PRIVATE_KEY` via **Secret Manager**) :
- `VAPID_PUBLIC_KEY` = `<ta clé publique>`
- `VAPID_PRIVATE_KEY` = `<ta clé privée>` *(secret)*
- `VAPID_SUBJECT` = `mailto:<ton-adresse-email>`

Ne **jamais** commiter `VAPID_PRIVATE_KEY` dans le dépôt Git.

### 8.3 Déployer et tester sur téléphone
1. Redéployer Cloud Run avec le nouveau code et les 3 variables VAPID.
2. **Sur Android (Chrome)** :
   - Ouvrir la PWA (ou l'installer sur l'écran d'accueil).
   - Aller dans **Réglages → Alertes**.
   - Cliquer sur **« Activer les notifications push »** puis autoriser les notifications.
   - Cliquer sur **« Tester une alerte »** (tu peux verrouiller l'écran ou quitter l'app : la notification Android doit arriver, et l'alerte in-app doit aussi être visible dans l'onglet Portefeuille).
3. **Sur iPhone (iOS 16.4+)** :
   - Ouvrir l'app dans Safari → **Partager → Sur l'écran d'accueil**.
   - Ouvrir **depuis l'icône installée** (important !).
   - Aller dans **Réglages → Alertes** → **« Activer les notifications push »** → autoriser.
   - Cliquer sur **« Tester une alerte »** pour vérifier la notification iOS + l'alerte in-app.

---

## 9. Hors périmètre (phase 1)

- Notifications push sur krach `>= 15 %` dans `/jobs/refresh-catalog` (pourra être activé facilement en réutilisant `send_push_to_profile`).
- Préférences de notifications push distinctes par appareil (tous les appareils abonnés d'un profil reçoivent les alertes du profil).
