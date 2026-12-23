import React, { useEffect, useState } from 'react';
import { Bell, ChevronDown, Gauge, LogOut, Save, Settings, ShieldCheck, UserPlus } from 'lucide-react';
import { ApiError, api } from '../api/client';
import { GoogleSignInButton } from '../components/GoogleSignInButton';
import type { AccountType, AlertSettings, ProfileOut, QuotaStatus } from '../types/api';

interface LoginOnboardingPageProps {
  profile: ProfileOut | null;
  quota: QuotaStatus | null;
  onAuthenticated: (profile: ProfileOut) => void;
  onProfileUpdated: (profile: ProfileOut) => void;
  onLoggedOut: () => void;
}

function formatResetDateFr(isoString: string): string {
  const date = new Date(isoString);
  if (Number.isNaN(date.getTime())) {
    return isoString;
  }
  const formatted = date.toLocaleDateString('fr-FR', {
    day: 'numeric',
    month: 'long',
    year: 'numeric',
    timeZone: 'UTC',
  });
  return formatted.replace(/^1\s/, '1er ');
}

const SW_READY_TIMEOUT_MS = 10_000;
const PUSH_SUBSCRIBE_TIMEOUT_MS = 15_000;

function urlBase64ToUint8Array(base64String: string): Uint8Array<ArrayBuffer> {
  const padding = '='.repeat((4 - (base64String.length % 4)) % 4);
  const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
  const rawData = window.atob(base64);
  const buffer = new ArrayBuffer(rawData.length);
  const outputArray = new Uint8Array(buffer);
  for (let i = 0; i < rawData.length; i += 1) {
    outputArray[i] = rawData.charCodeAt(i);
  }
  return outputArray;
}

function withTimeout<T>(promise: Promise<T>, timeoutMs: number, message: string): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const timerId = window.setTimeout(() => {
      reject(new Error(message));
    }, timeoutMs);
    promise.then(
      (value) => {
        window.clearTimeout(timerId);
        resolve(value);
      },
      (err: unknown) => {
        window.clearTimeout(timerId);
        reject(err);
      },
    );
  });
}

async function getActiveServiceWorkerRegistration(): Promise<ServiceWorkerRegistration> {
  const existing = await navigator.serviceWorker.getRegistration();
  if (existing?.active) {
    return existing;
  }
  return withTimeout(
    navigator.serviceWorker.ready,
    SW_READY_TIMEOUT_MS,
    "Le service de notifications n'est pas encore prêt. Fermez puis rouvrez l'application et réessayez.",
  );
}

function isIosDevice(): boolean {
  return /iphone|ipad|ipod/i.test(window.navigator.userAgent);
}

function isStandaloneMode(): boolean {
  return (
    window.matchMedia('(display-mode: standalone)').matches ||
    (window.navigator as Navigator & { standalone?: boolean }).standalone === true
  );
}

function supportsWebPush(): boolean {
  return (
    typeof window !== 'undefined' &&
    'serviceWorker' in navigator &&
    'PushManager' in window &&
    'Notification' in window
  );
}

interface AuthenticatedProfileSettingsProps {
  profile: ProfileOut;
  quota: QuotaStatus | null;
  onProfileUpdated: (profile: ProfileOut) => void;
}

const AuthenticatedProfileSettings: React.FC<AuthenticatedProfileSettingsProps> = ({
  profile,
  quota,
  onProfileUpdated,
}) => {
  const [showQuotaSymbols, setShowQuotaSymbols] = useState(false);
  // AlertSettings
  const [alerts, setAlerts] = useState<AlertSettings>(profile.alerts);
  const [scoreDropInput, setScoreDropInput] = useState(String(profile.alerts.score_drop_threshold));
  const [alertsSaving, setAlertsSaving] = useState(false);
  const [alertsTesting, setAlertsTesting] = useState(false);
  const [pushLoading, setPushLoading] = useState(false);
  const [pushSubscribed, setPushSubscribed] = useState(false);
  const [pushAvailable, setPushAvailable] = useState<boolean | null>(null);
  const [pushPublicKey, setPushPublicKey] = useState<string | null>(null);
  const [alertsMsg, setAlertsMsg] = useState<{ type: 'ok' | 'error'; text: string } | null>(null);

  // Profile / Strategy
  const [name, setName] = useState(profile.name);
  const [strategy, setStrategy] = useState(profile.strategy);
  const [maxPosPct, setMaxPosPct] = useState(String(profile.max_position_pct));
  const [baseCurrency, setBaseCurrency] = useState(profile.base_currency ?? 'EUR');
  const [accountType, setAccountType] = useState<AccountType>(profile.account_type ?? 'CTO_PEA');
  const [includeEtfs, setIncludeEtfs] = useState(profile.include_etfs ?? true);
  const [profileSaving, setProfileSaving] = useState(false);
  const [profileMsg, setProfileMsg] = useState<{ type: 'ok' | 'error'; text: string } | null>(null);

  useEffect(() => {
    setAlerts(profile.alerts);
    setScoreDropInput(String(profile.alerts.score_drop_threshold));
  }, [profile.alerts]);

  useEffect(() => {
    let cancelled = false;
    const initPushStatus = async () => {
      if (!supportsWebPush()) {
        if (!cancelled) {
          setPushAvailable(false);
          setPushSubscribed(false);
        }
        return;
      }
      try {
        const keyInfo = await api.getPushPublicKey();
        if (cancelled) return;
        setPushAvailable(keyInfo.enabled);
        setPushPublicKey(keyInfo.enabled ? keyInfo.public_key : null);
        if (keyInfo.enabled) {
          try {
            const registration = await getActiveServiceWorkerRegistration();
            const existing = await registration.pushManager.getSubscription();
            if (!cancelled) setPushSubscribed(existing !== null);
          } catch {
            // Laisse le bouton actif pour permettre une nouvelle tentative si le SW est lent à s'initialiser.
          }
        }
      } catch {
        if (!cancelled) setPushAvailable(false);
      }
    };
    void initPushStatus();
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    setName(profile.name);
    setStrategy(profile.strategy);
    setMaxPosPct(String(profile.max_position_pct));
    setBaseCurrency(profile.base_currency ?? 'EUR');
    setAccountType(profile.account_type ?? 'CTO_PEA');
    setIncludeEtfs(profile.include_etfs ?? true);
  }, [
    profile.name,
    profile.strategy,
    profile.max_position_pct,
    profile.base_currency,
    profile.account_type,
    profile.include_etfs,
  ]);

  const handleSaveAlerts = async (e: React.FormEvent) => {
    e.preventDefault();
    setAlertsMsg(null);
    const parsedScoreDrop = Number(scoreDropInput);
    if (
      scoreDropInput.trim() === '' ||
      !Number.isFinite(parsedScoreDrop) ||
      parsedScoreDrop < 1 ||
      parsedScoreDrop > 100
    ) {
      setAlertsMsg({
        type: 'error',
        text: 'La chute de score minimale doit être comprise entre 1 et 100.',
      });
      return;
    }
    setAlertsSaving(true);
    try {
      const updated = await api.updateAlerts({
        ...alerts,
        score_drop_threshold: Math.round(parsedScoreDrop),
      });
      setAlerts(updated);
      setScoreDropInput(String(updated.score_drop_threshold));
      onProfileUpdated({ ...profile, alerts: updated });
      setAlertsMsg({ type: 'ok', text: 'Paramètres d’alertes enregistrés.' });
    } catch (err) {
      setAlertsMsg({
        type: 'error',
        text: err instanceof ApiError ? err.message : 'Erreur lors de la sauvegarde.',
      });
    } finally {
      setAlertsSaving(false);
    }
  };

  const handleSendTestAlert = async () => {
    setAlertsMsg(null);
    setAlertsTesting(true);
    try {
      const res = await api.sendTestAlert();
      const pushSuffix = res.push.enabled
        ? res.push.sent > 0
          ? ` Notification push envoyée sur ${res.push.sent} appareil${res.push.sent > 1 ? 's' : ''}.`
          : ' Aucun appareil abonné au push pour ce profil.'
        : '';
      setAlertsMsg({
        type: 'ok',
        text: `Alerte de test envoyée dans l’onglet Portefeuille.${pushSuffix}`,
      });
    } catch (err) {
      setAlertsMsg({
        type: 'error',
        text: err instanceof ApiError ? err.message : 'Erreur lors de l’envoi du test.',
      });
    } finally {
      setAlertsTesting(false);
    }
  };

  const handleTogglePush = async () => {
    setAlertsMsg(null);
    if (!supportsWebPush()) {
      setAlertsMsg({
        type: 'error',
        text: isIosDevice() && !isStandaloneMode()
          ? 'Sur iPhone, ajoutez d’abord l’app à l’écran d’accueil (Partager → Sur l’écran d’accueil), puis ouvrez-la depuis l’icône.'
          : 'Les notifications push ne sont pas supportées sur ce navigateur.',
      });
      return;
    }
    setPushLoading(true);
    try {
      if (pushSubscribed) {
        const registration = await getActiveServiceWorkerRegistration();
        const existing = await registration.pushManager.getSubscription();
        let backendError: unknown = null;
        if (existing) {
          try {
            await api.unsubscribePush(existing.endpoint);
          } catch (err) {
            backendError = err;
          } finally {
            await existing.unsubscribe().catch(() => undefined);
          }
        }
        setPushSubscribed(false);
        if (backendError) {
          setAlertsMsg({
            type: 'error',
            text: 'Notifications désactivées sur cet appareil, mais la synchronisation serveur a échoué.',
          });
        } else {
          setAlertsMsg({ type: 'ok', text: 'Notifications push désactivées sur cet appareil.' });
        }
        return;
      }

      // Demander la permission immédiatement dans le geste utilisateur (requis sur iOS Safari).
      const permission = await Notification.requestPermission();
      if (permission !== 'granted') {
        setAlertsMsg({
          type: 'error',
          text: 'Permission de notification refusée dans le navigateur.',
        });
        return;
      }

      let activePublicKey = pushPublicKey;
      if (!activePublicKey) {
        const keyInfo = await api.getPushPublicKey();
        if (!keyInfo.enabled || !keyInfo.public_key) {
          setPushAvailable(false);
          setAlertsMsg({
            type: 'error',
            text: 'Les notifications push ne sont pas encore configurées côté serveur.',
          });
          return;
        }
        activePublicKey = keyInfo.public_key;
        setPushPublicKey(activePublicKey);
      }

      const registration = await getActiveServiceWorkerRegistration();
      const subscription = await withTimeout(
        registration.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey: urlBase64ToUint8Array(activePublicKey),
        }),
        PUSH_SUBSCRIBE_TIMEOUT_MS,
        "L'abonnement aux notifications a expiré. Vérifiez votre connexion puis réessayez.",
      );
      try {
        const json = subscription.toJSON();
        const p256dh = json.keys?.p256dh;
        const auth = json.keys?.auth;
        if (!json.endpoint || !p256dh || !auth) {
          throw new Error('Abonnement push incomplet retourné par le navigateur.');
        }
        await api.subscribePush({
          endpoint: json.endpoint,
          keys: { p256dh, auth },
        });
      } catch (err) {
        await subscription.unsubscribe().catch(() => undefined);
        throw err;
      }
      setPushSubscribed(true);
      setAlertsMsg({ type: 'ok', text: 'Notifications push activées sur cet appareil.' });
    } catch (err) {
      setAlertsMsg({
        type: 'error',
        text: err instanceof ApiError
          ? err.message
          : err instanceof Error
            ? err.message
            : 'Erreur lors de la configuration des notifications push.',
      });
    } finally {
      setPushLoading(false);
    }
  };

  const handleSaveProfile = async (e: React.FormEvent) => {
    e.preventDefault();
    setProfileMsg(null);
    const trimmedName = name.trim();
    const trimmedStrategy = strategy.trim();
    const parsedMaxPos = Number(maxPosPct);
    if (!trimmedName || !trimmedStrategy) {
      setProfileMsg({
        type: 'error',
        text: 'Le nom et la stratégie ne peuvent pas être vides.',
      });
      return;
    }
    if (
      maxPosPct.trim() === '' ||
      !Number.isFinite(parsedMaxPos) ||
      parsedMaxPos < 1 ||
      parsedMaxPos > 100
    ) {
      setProfileMsg({
        type: 'error',
        text: 'L’exposition maximale par ligne doit être comprise entre 1 % et 100 %.',
      });
      return;
    }
    setProfileSaving(true);
    try {
      const updated = await api.updateProfile({
        name: trimmedName,
        strategy: trimmedStrategy,
        max_position_pct: parsedMaxPos,
        base_currency: baseCurrency.trim() || null,
        account_type: accountType,
        include_etfs: includeEtfs,
      });
      onProfileUpdated(updated);
      setProfileMsg({ type: 'ok', text: 'Profil et stratégie mis à jour.' });
    } catch (err) {
      setProfileMsg({
        type: 'error',
        text: err instanceof ApiError ? err.message : 'Erreur lors de la mise à jour.',
      });
    } finally {
      setProfileSaving(false);
    }
  };

  const quotaPct =
    quota && quota.limit > 0
      ? Math.min(100, Math.round((quota.used / quota.limit) * 100))
      : quota && quota.used >= quota.limit
        ? 100
        : 0;
  const quotaTone =
    quota && (quota.remaining === 0 || quota.used >= quota.limit)
      ? {
          bar: 'bg-[#EF4444]',
          badge: 'bg-[#EF4444]/15 text-[#EF4444]',
        }
      : quotaPct >= 80
        ? {
            bar: 'bg-[#F59E0B]',
            badge: 'bg-[#F59E0B]/15 text-[#F59E0B]',
          }
        : {
            bar: 'bg-[#6366F1]',
            badge: 'bg-[#6366F1]/15 text-[#6366F1]',
          };

  return (
    <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
      {quota && (
        <section className="card-surface p-5 space-y-4 lg:col-span-2">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-2">
              <Gauge className="w-4 h-4 text-[#6366F1]" />
              <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
                Quota mensuel d&apos;analyses IA
              </h2>
            </div>
            <span
              className={`inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-bold tabular-nums ${quotaTone.badge}`}
            >
              {quota.used} / {quota.limit}
            </span>
          </div>

          <div className="space-y-2">
            <div
              role="progressbar"
              aria-valuenow={quota.used}
              aria-valuemin={0}
              aria-valuemax={quota.limit}
              aria-label="Utilisation du quota mensuel d'analyses IA"
              className="h-2.5 w-full rounded-full bg-slate-200 dark:bg-white/[0.08] overflow-hidden"
            >
              <div
                className={`h-full rounded-full transition-all duration-300 ${quotaTone.bar}`}
                style={{ width: `${quotaPct}%` }}
              />
            </div>

            <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-slate-500 dark:text-[#94A3B8]">
              <p>
                Inclut les titres de votre portefeuille, votre watchlist et vos recherches
                individuelles (cache inclus).
              </p>
              <span className="font-medium text-slate-700 dark:text-[#CBD5E1] shrink-0">
                Réinitialisation le {formatResetDateFr(quota.reset_at)}
              </span>
            </div>
          </div>

          {quota.advisory && (() => {
            const adv = quota.advisory;
            const advPct =
              adv.limit > 0
                ? Math.min(100, Math.round((adv.used / adv.limit) * 100))
                : adv.used > 0
                  ? 100
                  : 0;
            const advTone =
              adv.used >= adv.limit
                ? {
                    bar: 'bg-[#EF4444]',
                    badge: 'bg-[#EF4444]/15 text-[#EF4444]',
                  }
                : advPct >= 80
                  ? {
                      bar: 'bg-amber-500',
                      badge: 'bg-amber-500/15 text-amber-600 dark:text-amber-400',
                    }
                  : {
                      bar: 'bg-[#6366F1]',
                      badge: 'bg-[#6366F1]/15 text-[#6366F1]',
                    };
            return (
              <div className="pt-3 border-t border-slate-200 dark:border-white/[0.08] space-y-2">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
                    Appels lourds IA (suggest, advise, import OCR)
                  </span>
                  <span
                    className={`inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-bold tabular-nums ${advTone.badge}`}
                  >
                    {adv.used} / {adv.limit}
                  </span>
                </div>
                <div
                  role="progressbar"
                  aria-valuenow={adv.used}
                  aria-valuemin={0}
                  aria-valuemax={adv.limit}
                  aria-label="Utilisation du quota mensuel d'appels lourds IA"
                  className="h-2 w-full rounded-full bg-slate-200 dark:bg-white/[0.08] overflow-hidden"
                >
                  <div
                    className={`h-full rounded-full transition-all duration-300 ${advTone.bar}`}
                    style={{ width: `${advPct}%` }}
                  />
                </div>
                <p className="text-xs text-slate-500 dark:text-[#94A3B8]">
                  Partagé entre les idées de diversification, le diagnostic portefeuille et les
                  imports par capture d&apos;écran.
                </p>
              </div>
            );
          })()}

          <div className="pt-1 border-t border-slate-200 dark:border-white/[0.08]">
            <button
              type="button"
              aria-expanded={showQuotaSymbols}
              onClick={() => setShowQuotaSymbols((prev) => !prev)}
              className="inline-flex items-center gap-1.5 text-xs font-semibold text-slate-600 dark:text-[#CBD5E1] hover:text-slate-900 dark:hover:text-[#F8FAFC] transition-colors"
            >
              <ChevronDown
                className={`w-4 h-4 transition-transform ${showQuotaSymbols ? 'rotate-180' : ''}`}
              />
              Symboles décomptés ce mois-ci ({quota.symbols.length})
            </button>
            {showQuotaSymbols && (
              <div className="mt-2.5">
                {quota.symbols.length > 0 ? (
                  <ul className="flex flex-wrap gap-1.5">
                    {quota.symbols.map((sym) => (
                      <li
                        key={sym}
                        className="px-2.5 py-0.5 rounded-lg bg-slate-100 dark:bg-white/[0.06] border border-slate-200 dark:border-white/[0.08] text-xs font-semibold text-slate-700 dark:text-[#F8FAFC] tabular-nums"
                      >
                        {sym}
                      </li>
                    ))}
                  </ul>
                ) : (
                  <p className="text-xs text-slate-500 dark:text-[#94A3B8]">
                    Aucun symbole décompté pour ce mois.
                  </p>
                )}
              </div>
            )}
          </div>
        </section>
      )}

      <form onSubmit={handleSaveAlerts} className="card-surface p-5 space-y-4">
        <div className="flex items-center gap-2">
          <Bell className="w-4 h-4 text-[#10B981]" />
          <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
            Alertes passives
          </h2>
        </div>

        <label className="flex items-center justify-between text-sm">
          <span>Activer les alertes</span>
          <input
            type="checkbox"
            checked={alerts.enabled}
            onChange={(e) => setAlerts({ ...alerts, enabled: e.target.checked })}
            className="h-4 w-4 accent-[#6366F1]"
          />
        </label>

        <label className="flex items-center justify-between text-sm">
          <span>À rééquilibrer (surpondération ou verdict VENDRE)</span>
          <input
            type="checkbox"
            checked={alerts.notify_rebalance}
            onChange={(e) =>
              setAlerts({ ...alerts, notify_rebalance: e.target.checked })
            }
            className="h-4 w-4 accent-[#6366F1]"
          />
        </label>

        <label className="flex items-center justify-between text-sm">
          <span>À surveiller (dégradation ou opportunité watchlist)</span>
          <input
            type="checkbox"
            checked={alerts.notify_watch}
            onChange={(e) =>
              setAlerts({ ...alerts, notify_watch: e.target.checked })
            }
            className="h-4 w-4 accent-[#6366F1]"
          />
        </label>

        <label className="flex items-center justify-between text-sm">
          <span>Digest hebdomadaire (lundi 8h)</span>
          <input
            type="checkbox"
            checked={alerts.weekly_digest_enabled ?? true}
            onChange={(e) =>
              setAlerts({ ...alerts, weekly_digest_enabled: e.target.checked })
            }
            className="h-4 w-4 accent-[#6366F1]"
          />
        </label>

        <div>
          <label className="block text-xs text-slate-500 dark:text-[#94A3B8] mb-1">
            Chute de score min. (/100)
          </label>
          <input
            type="number"
            required
            min={1}
            max={100}
            value={scoreDropInput}
            onChange={(e) => setScoreDropInput(e.target.value)}
            className="input-surface w-full px-3 py-2 text-sm tabular-nums"
          />
        </div>

        {alertsMsg && (
          <p
            className={`text-xs ${
              alertsMsg.type === 'error' ? 'text-[#EF4444]' : 'text-[#10B981]'
            }`}
          >
            {alertsMsg.text}
          </p>
        )}

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="submit"
            disabled={alertsSaving || alertsTesting || pushLoading}
            className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl bg-[#6366F1] hover:bg-[#4F46E5] text-white text-xs font-semibold transition-colors disabled:opacity-50"
          >
            <Save className="w-3.5 h-3.5" />
            {alertsSaving ? 'Enregistrement…' : 'Enregistrer les alertes'}
          </button>
          <button
            type="button"
            onClick={handleTogglePush}
            disabled={alertsSaving || alertsTesting || pushLoading || pushAvailable === false}
            className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl border border-slate-300 dark:border-slate-700 hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-200 text-xs font-semibold transition-colors disabled:opacity-50"
          >
            <Bell className="w-3.5 h-3.5" />
            {pushLoading
              ? 'Configuration…'
              : pushSubscribed
                ? 'Désactiver le push'
                : 'Activer le push'}
          </button>
          <button
            type="button"
            onClick={handleSendTestAlert}
            disabled={alertsSaving || alertsTesting || pushLoading}
            className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl border border-slate-300 dark:border-slate-700 hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-200 text-xs font-semibold transition-colors disabled:opacity-50"
          >
            <Bell className="w-3.5 h-3.5" />
            {alertsTesting ? 'Envoi…' : 'Tester une alerte'}
          </button>
        </div>
        {isIosDevice() && !isStandaloneMode() && (
          <p className="text-[11px] text-slate-500 dark:text-[#94A3B8]">
            Sur iPhone, ajoutez d&apos;abord l&apos;app à l&apos;écran d&apos;accueil
            (Partager → Sur l&apos;écran d&apos;accueil), puis ouvrez-la depuis l&apos;icône
            pour activer les notifications push.
          </p>
        )}
      </form>

      <form onSubmit={handleSaveProfile} className="card-surface p-5 space-y-4">
        <div className="flex items-center gap-2">
          <Settings className="w-4 h-4 text-[#6366F1]" />
          <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
            Stratégie &amp; Profil
          </h2>
        </div>

        <div>
          <label className="block text-xs text-slate-500 dark:text-[#94A3B8] mb-1">
            Nom
          </label>
          <input
            type="text"
            required
            value={name}
            onChange={(e) => setName(e.target.value)}
            className="input-surface w-full px-3 py-2 text-sm"
          />
        </div>

        <div>
          <label className="block text-xs text-slate-500 dark:text-[#94A3B8] mb-1">
            Stratégie
          </label>
          <textarea
            rows={5}
            required
            value={strategy}
            onChange={(e) => setStrategy(e.target.value)}
            className="input-surface w-full px-3 py-2 text-sm resize-y"
          />
        </div>

        <div className="grid grid-cols-2 gap-3">
          <div>
            <label className="block text-xs text-slate-500 dark:text-[#94A3B8] mb-1">
              Exposition max (%)
            </label>
            <input
              type="number"
              required
              min={1}
              max={100}
              step="0.5"
              value={maxPosPct}
              onChange={(e) => setMaxPosPct(e.target.value)}
              className="input-surface w-full px-3 py-2 text-sm tabular-nums"
            />
          </div>
          <div>
            <label className="block text-xs text-slate-500 dark:text-[#94A3B8] mb-1">
              Devise
            </label>
            <select
              value={baseCurrency}
              onChange={(e) => setBaseCurrency(e.target.value)}
              className="input-surface w-full px-3 py-2 text-sm"
            >
              <option value="EUR">EUR</option>
              <option value="USD">USD</option>
              <option value="GBP">GBP</option>
              <option value="CHF">CHF</option>
            </select>
          </div>
        </div>

        <div>
          <label className="block text-xs text-slate-500 dark:text-[#94A3B8] mb-1">
            Type de compte
          </label>
          <select
            value={accountType}
            onChange={(e) => setAccountType(e.target.value as AccountType)}
            className="input-surface w-full px-3 py-2 text-sm"
          >
            <option value="CTO_PEA">CTO &amp; PEA (Les deux)</option>
            <option value="PEA">PEA uniquement</option>
            <option value="CTO">CTO uniquement</option>
          </select>
        </div>

        <label className="flex items-center justify-between gap-3 text-sm cursor-pointer">
          <span>Inclure des propositions d&apos;ETF (diversification)</span>
          <input
            type="checkbox"
            checked={includeEtfs}
            onChange={(e) => setIncludeEtfs(e.target.checked)}
            className="h-4 w-4 shrink-0 accent-[#6366F1]"
          />
        </label>

        {profileMsg && (
          <p
            className={`text-xs ${
              profileMsg.type === 'error' ? 'text-[#EF4444]' : 'text-[#10B981]'
            }`}
          >
            {profileMsg.text}
          </p>
        )}

        <button
          type="submit"
          disabled={profileSaving}
          className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl bg-[#6366F1] hover:bg-[#4F46E5] text-white text-xs font-semibold transition-colors disabled:opacity-50"
        >
          <Save className="w-3.5 h-3.5" />
          {profileSaving ? 'Mise à jour…' : 'Mettre à jour le profil'}
        </button>
      </form>
    </div>
  );
};

export const LoginOnboardingPage: React.FC<LoginOnboardingPageProps> = ({
  profile,
  quota,
  onAuthenticated,
  onProfileUpdated,
  onLoggedOut,
}) => {
  const [pendingToken, setPendingToken] = useState<string | null>(null);
  const [pendingEmail, setPendingEmail] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Formulaire d'inscription
  const [name, setName] = useState('');
  const [strategy, setStrategy] = useState('Croissance long terme et qualité');
  const [maxPositionPct, setMaxPositionPct] = useState('25');
  const [baseCurrency, setBaseCurrency] = useState('EUR');
  const [accountType, setAccountType] = useState<AccountType>('CTO_PEA');
  const [includeEtfs, setIncludeEtfs] = useState(true);
  const [inviteCode, setInviteCode] = useState('');

  const handleGoogleCredential = async (idToken: string) => {
    setError(null);
    setLoading(true);
    try {
      const res = await api.loginWithGoogle(idToken);
      if (res.status === 'authenticated' && res.profile) {
        setPendingToken(null);
        setPendingEmail(null);
        onAuthenticated(res.profile);
      } else if (res.status === 'needs_registration') {
        setPendingToken(idToken);
        setPendingEmail(res.email ?? null);
      }
    } catch (err) {
      setError(
        err instanceof ApiError
          ? err.message
          : 'Échec de la connexion Google.',
      );
    } finally {
      setLoading(false);
    }
  };

  const handleRegister = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!pendingToken) return;
    setError(null);
    setLoading(true);
    try {
      const parsedPct = Number(maxPositionPct);
      const res = await api.register({
        id_token: pendingToken,
        name: name.trim(),
        strategy: strategy.trim(),
        max_position_pct: Number.isFinite(parsedPct) ? parsedPct : 25,
        base_currency: baseCurrency.trim() || null,
        account_type: accountType,
        include_etfs: includeEtfs,
        invite_code: inviteCode.trim() || null,
      });
      if (res.profile) {
        setPendingToken(null);
        setPendingEmail(null);
        onAuthenticated(res.profile);
      }
    } catch (err) {
      setError(
        err instanceof ApiError
          ? err.message
          : "Impossible de créer le compte.",
      );
    } finally {
      setLoading(false);
    }
  };

  const handleLogout = async () => {
    setError(null);
    setLoading(true);
    try {
      await api.logout();
    } catch (err) {
      setError(
        err instanceof ApiError ? err.message : 'Erreur lors de la déconnexion.',
      );
    } finally {
      setLoading(false);
      onLoggedOut();
    }
  };

  if (profile) {
    return (
      <div className="space-y-6">
        <div className="card-surface p-6 space-y-4">
          <div className="flex items-start justify-between gap-4">
            <div>
              <span className="inline-flex items-center gap-1.5 text-xs font-medium text-[#10B981] mb-1">
                <ShieldCheck className="w-4 h-4" />
                Session active
              </span>
              <h1 className="text-xl font-bold tracking-tight">{profile.name}</h1>
              {profile.email && (
                <p className="text-sm text-slate-500 dark:text-[#94A3B8]">{profile.email}</p>
              )}
            </div>
            <button
              type="button"
              onClick={handleLogout}
              disabled={loading}
              className="inline-flex items-center gap-2 px-4 py-2 rounded-xl text-sm font-medium bg-[#EF4444]/15 text-[#EF4444] border border-[#EF4444]/30 hover:bg-[#EF4444]/25 transition-colors disabled:opacity-50"
            >
              <LogOut className="w-4 h-4" />
              Déconnexion
            </button>
          </div>

          {error && (
            <div className="rounded-xl bg-[#EF4444]/15 border border-[#EF4444]/30 px-3 py-2 text-xs text-[#EF4444]">
              {error}
            </div>
          )}
        </div>

        <AuthenticatedProfileSettings
          profile={profile}
          quota={quota}
          onProfileUpdated={onProfileUpdated}
        />
      </div>
    );
  }

  return (
    <div className="max-w-md mx-auto py-6 space-y-6">
      <div className="card-surface p-6 space-y-5 text-center">
        <div className="space-y-1.5">
          <h1 className="text-2xl font-bold tracking-tight">Portfolio Tracker</h1>
          <p className="text-sm text-slate-500 dark:text-[#94A3B8]">
            Suivi de portefeuille, évaluations fondamentales et alertes intelligentes.
          </p>
        </div>

        {error && (
          <div
            role="alert"
            className="rounded-xl border border-[#EF4444]/30 bg-[#EF4444]/10 px-4 py-3 text-sm text-[#EF4444] text-left"
          >
            {error}
          </div>
        )}

        {!pendingToken ? (
          <div className="space-y-3 pt-2">
            <GoogleSignInButton onCredential={handleGoogleCredential} disabled={loading} />
            {loading && (
              <p className="text-xs text-slate-500 dark:text-[#94A3B8]">
                Vérification du jeton Google…
              </p>
            )}
          </div>
        ) : (
          <form onSubmit={handleRegister} className="space-y-4 text-left pt-2">
            <div className="flex items-center gap-2 text-sm font-semibold text-[#6366F1]">
              <UserPlus className="w-4 h-4" />
              <span>Créer votre compte</span>
            </div>
            {pendingEmail && (
              <p className="text-xs text-slate-500 dark:text-[#94A3B8]">
                Adresse vérifiée : <strong className="text-slate-900 dark:text-[#F8FAFC]">{pendingEmail}</strong>
              </p>
            )}

            <div>
              <label className="block text-xs font-medium text-slate-600 dark:text-[#94A3B8] mb-1">
                Nom / Pseudo
              </label>
              <input
                type="text"
                required
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder="Ex. Sacha"
                className="input-surface w-full px-3.5 py-2.5 text-sm"
              />
            </div>

            <div>
              <label className="block text-xs font-medium text-slate-600 dark:text-[#94A3B8] mb-1">
                Stratégie d&apos;investissement
              </label>
              <textarea
                required
                rows={4}
                value={strategy}
                onChange={(e) => setStrategy(e.target.value)}
                className="input-surface w-full px-3.5 py-2.5 text-sm resize-y"
              />
            </div>

            <div className="grid grid-cols-2 gap-3">
              <div>
                <label className="block text-xs font-medium text-slate-600 dark:text-[#94A3B8] mb-1">
                  Exposition max (%)
                </label>
                <input
                  type="number"
                  min={1}
                  max={100}
                  step="0.5"
                  required
                  value={maxPositionPct}
                  onChange={(e) => setMaxPositionPct(e.target.value)}
                  className="input-surface w-full px-3.5 py-2.5 text-sm tabular-nums"
                />
              </div>
              <div>
                <label className="block text-xs font-medium text-slate-600 dark:text-[#94A3B8] mb-1">
                  Devise
                </label>
                <select
                  value={baseCurrency}
                  onChange={(e) => setBaseCurrency(e.target.value)}
                  className="input-surface w-full px-3.5 py-2.5 text-sm"
                >
                  <option value="EUR">EUR</option>
                  <option value="USD">USD</option>
                  <option value="GBP">GBP</option>
                  <option value="CHF">CHF</option>
                </select>
              </div>
            </div>

            <div>
              <label className="block text-xs font-medium text-slate-600 dark:text-[#94A3B8] mb-1">
                Type de compte
              </label>
              <select
                value={accountType}
                onChange={(e) => setAccountType(e.target.value as AccountType)}
                className="input-surface w-full px-3.5 py-2.5 text-sm"
              >
                <option value="CTO_PEA">CTO &amp; PEA (Les deux)</option>
                <option value="PEA">PEA uniquement</option>
                <option value="CTO">CTO uniquement</option>
              </select>
            </div>

            <label className="flex items-center justify-between gap-3 rounded-xl border border-slate-200 dark:border-white/[0.08] bg-slate-50/70 dark:bg-white/[0.02] px-3.5 py-2.5 text-sm cursor-pointer">
              <span className="text-slate-700 dark:text-[#F8FAFC]">
                Inclure des propositions d&apos;ETF (diversification)
              </span>
              <input
                type="checkbox"
                checked={includeEtfs}
                onChange={(e) => setIncludeEtfs(e.target.checked)}
                className="h-4 w-4 shrink-0 accent-[#6366F1]"
              />
            </label>

            <div>
              <label className="block text-xs font-medium text-slate-600 dark:text-[#94A3B8] mb-1">
                Code d&apos;invitation
              </label>
              <input
                type="text"
                value={inviteCode}
                onChange={(e) => setInviteCode(e.target.value)}
                placeholder="Optionnel selon configuration"
                className="input-surface w-full px-3.5 py-2.5 text-sm"
              />
            </div>

            <div className="flex items-center gap-2 pt-1">
              <button
                type="submit"
                disabled={loading}
                className="flex-1 py-2.5 px-4 rounded-xl bg-[#6366F1] hover:bg-[#4F46E5] text-white text-sm font-semibold transition-colors disabled:opacity-50"
              >
                {loading ? 'Création…' : 'Finaliser l’inscription'}
              </button>
              <button
                type="button"
                onClick={() => {
                  setPendingToken(null);
                  setPendingEmail(null);
                }}
                className="py-2.5 px-3 rounded-xl border border-slate-300 dark:border-white/[0.1] text-sm text-slate-600 dark:text-[#94A3B8]"
              >
                Annuler
              </button>
            </div>
          </form>
        )}
      </div>
    </div>
  );
};
