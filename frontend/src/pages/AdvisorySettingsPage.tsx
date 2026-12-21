import React, { useEffect, useState } from 'react';
import { Bell, Compass, Lightbulb, LogOut, Save, Settings, ShoppingCart, TrendingDown } from 'lucide-react';
import { ApiError, api } from '../api/client';
import type {
  AccountType,
  AlertSettings,
  DiversificationSuggestions,
  PortfolioAdvice,
  PortfolioAdviceItem,
  PortfolioEvalSummary,
  PortfolioResponse,
  ProfileOut,
} from '../types/api';

interface AdvisorySettingsPageProps {
  profile: ProfileOut;
  portfolio: PortfolioResponse | null;
  suggestions: DiversificationSuggestions | null;
  advice: PortfolioAdvice | null;
  budgetInput: string;
  onBudgetInputChange: (value: string) => void;
  suggestLoading: boolean;
  suggestError: string | null;
  onRunSuggest: () => void;
  adviseLoading: boolean;
  adviseError: string | null;
  onRunAdvise: () => void;
  onProfileUpdated: (profile: ProfileOut) => void;
  onSelectSymbol: (symbol: string, options?: { intent?: 'buy' }) => void;
  onLoggedOut: () => void;
}

const CRITICAL_SELL_SCORE_MAX = 39;
const SW_READY_TIMEOUT_MS = 10_000;
const PUSH_SUBSCRIBE_TIMEOUT_MS = 15_000;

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

const ACTION_BADGE: Record<string, string> = {
  RENFORCER: 'bg-[#10B981]/15 text-[#10B981]',
  INITIER: 'bg-[#10B981]/15 text-[#10B981]',
  DIVERSIFIER: 'bg-[#6366F1]/15 text-[#6366F1]',
  CONSERVER: 'bg-[#F59E0B]/15 text-[#F59E0B]',
};

// Le rouge reste réservé aux alertes critiques (verdict VENDRE ou score <= 39) ;
// un allègement ou une vente d'arbitrage sur un titre encore viable s'affiche en ambre.
function isCriticalSell(
  action: PortfolioAdviceItem['action'],
  evaluation: PortfolioEvalSummary | null | undefined,
): boolean {
  if (action !== 'ALLEGER' && action !== 'VENDRE') {
    return false;
  }
  if (!evaluation) {
    return false;
  }
  return evaluation.verdict === 'VENDRE' || evaluation.score <= CRITICAL_SELL_SCORE_MAX;
}

function getActionBadgeClass(
  action: PortfolioAdviceItem['action'],
  evaluation: PortfolioEvalSummary | null | undefined,
): string {
  if (action === 'ALLEGER' || action === 'VENDRE') {
    return isCriticalSell(action, evaluation)
      ? 'bg-[#EF4444]/15 text-[#EF4444]'
      : 'bg-[#F59E0B]/15 text-[#F59E0B]';
  }
  return ACTION_BADGE[action] ?? 'bg-slate-200 dark:bg-white/10';
}

function formatPctFr(value: number): string {
  return new Intl.NumberFormat('fr-FR', {
    minimumFractionDigits: 0,
    maximumFractionDigits: 1,
  }).format(value);
}

function formatAmountDelta(amount: number, currency: string | null | undefined): string {
  const sign = amount > 0 ? '+' : '';
  const code = currency?.trim() || 'EUR';
  try {
    const formatted = new Intl.NumberFormat('fr-FR', {
      style: 'currency',
      currency: code,
      maximumFractionDigits: 0,
    }).format(amount);
    return `≈ ${sign}${formatted}`;
  } catch {
    const formatted = new Intl.NumberFormat('fr-FR', {
      maximumFractionDigits: 0,
    }).format(amount);
    return `≈ ${sign}${formatted} ${code}`;
  }
}

function formatAdviceTarget(
  rec: PortfolioAdviceItem,
  fallbackCurrency: string | null | undefined,
): string | null {
  const deltaText =
    rec.estimated_amount_delta != null &&
    Number.isFinite(rec.estimated_amount_delta) &&
    rec.estimated_amount_delta !== 0
      ? formatAmountDelta(rec.estimated_amount_delta, rec.currency ?? fallbackCurrency)
      : null;

  if (rec.allocation_pct != null && Number.isFinite(rec.allocation_pct)) {
    const base = `${formatPctFr(rec.allocation_pct)}\u00a0% du budget`;
    return deltaText ? `${base} · ${deltaText}` : base;
  }

  if (rec.target_weight_pct != null && Number.isFinite(rec.target_weight_pct)) {
    if (rec.target_weight_pct === 0 || rec.action === 'VENDRE') {
      const base = `Cible ${formatPctFr(rec.target_weight_pct)}\u00a0% · tout vendre`;
      return deltaText ? `${base} (${deltaText})` : base;
    }
    const base = `Cible ${formatPctFr(rec.target_weight_pct)}\u00a0%`;
    return deltaText ? `${base} · ${deltaText}` : base;
  }

  if (rec.action === 'VENDRE') {
    const base = 'Cible 0\u00a0% · tout vendre';
    return deltaText ? `${base} (${deltaText})` : base;
  }

  return deltaText;
}

export const AdvisorySettingsPage: React.FC<AdvisorySettingsPageProps> = ({
  profile,
  portfolio,
  suggestions,
  advice,
  budgetInput,
  onBudgetInputChange,
  suggestLoading,
  suggestError,
  onRunSuggest,
  adviseLoading,
  adviseError,
  onRunAdvise,
  onProfileUpdated,
  onSelectSymbol,
  onLoggedOut,
}) => {
  const unevaluatedSymbols = (portfolio?.positions ?? [])
    .filter((pos) => pos.evaluation == null)
    .map((pos) => pos.symbol);
  const isPortfolioPendingEval = unevaluatedSymbols.length > 0;
  const pendingEvalPreview = unevaluatedSymbols.slice(0, 5).join(', ');
  const pendingEvalSuffix =
    unevaluatedSymbols.length > 5
      ? ` (+${unevaluatedSymbols.length - 5} autre${unevaluatedSymbols.length - 5 > 1 ? 's' : ''})`
      : '';
  const pendingEvalMessage = `En attente de l'évaluation du portefeuille (${unevaluatedSymbols.length} position${unevaluatedSymbols.length > 1 ? 's' : ''} en cours d'évaluation : ${pendingEvalPreview}${pendingEvalSuffix}).`;

  // AlertSettings
  const [alerts, setAlerts] = useState<AlertSettings>(profile.alerts);
  const [scoreDropInput, setScoreDropInput] = useState(String(profile.alerts.score_drop_threshold));
  const [cooldownInput, setCooldownInput] = useState(String(profile.alerts.cooldown_hours));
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
    setCooldownInput(String(profile.alerts.cooldown_hours));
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
          const registration = await getActiveServiceWorkerRegistration();
          const existing = await registration.pushManager.getSubscription();
          if (!cancelled) setPushSubscribed(existing !== null);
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

  const handleSuggest = () => {
    onRunSuggest();
  };

  const handleAdvise = (e: React.FormEvent) => {
    e.preventDefault();
    onRunAdvise();
  };

  const handleSaveAlerts = async (e: React.FormEvent) => {
    e.preventDefault();
    setAlertsMsg(null);
    const parsedScoreDrop = Number(scoreDropInput);
    const parsedCooldown = Number(cooldownInput);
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
    if (
      cooldownInput.trim() === '' ||
      !Number.isFinite(parsedCooldown) ||
      parsedCooldown < 0
    ) {
      setAlertsMsg({
        type: 'error',
        text: 'Le cooldown doit être un nombre d’heures positif ou nul.',
      });
      return;
    }
    setAlertsSaving(true);
    try {
      const updated = await api.updateAlerts({
        ...alerts,
        score_drop_threshold: Math.round(parsedScoreDrop),
        cooldown_hours: Math.round(parsedCooldown),
      });
      setAlerts(updated);
      setScoreDropInput(String(updated.score_drop_threshold));
      setCooldownInput(String(updated.cooldown_hours));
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

  const handleLogout = async () => {
    try {
      await api.logout();
    } catch {
      // Ignorer l'échec réseau (ex. hors-ligne) pour permettre la déconnexion locale
    } finally {
      onLoggedOut();
    }
  };

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-xl sm:text-2xl font-bold tracking-tight">
            Conseils &amp; Réglages
          </h1>
          <p className="text-xs text-slate-500 dark:text-[#94A3B8]">
            Diversification IA, plan d&apos;action, alertes passives et stratégie.
          </p>
        </div>
        <button
          type="button"
          onClick={handleLogout}
          className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl text-xs font-semibold bg-[#EF4444]/15 text-[#EF4444] border border-[#EF4444]/30 hover:bg-[#EF4444]/25"
        >
          <LogOut className="w-3.5 h-3.5" />
          Déconnexion
        </button>
      </div>

      {/* Section Suggest */}
      <section className="card-surface p-5 space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <Lightbulb className="w-4 h-4 text-[#F59E0B]" />
            <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
              Idées de diversification (3 titres)
            </h2>
          </div>
          <button
            type="button"
            onClick={handleSuggest}
            disabled={suggestLoading || isPortfolioPendingEval}
            title={isPortfolioPendingEval ? pendingEvalMessage : undefined}
            className="px-4 py-2 rounded-xl bg-[#6366F1] hover:bg-[#4F46E5] text-white text-xs font-semibold transition-colors disabled:opacity-50"
          >
            {suggestLoading ? 'Génération…' : 'Générer 3 idées'}
          </button>
        </div>

        {isPortfolioPendingEval && (
          <p className="text-xs rounded-lg px-3 py-2 bg-[#F59E0B]/10 text-[#F59E0B] border border-[#F59E0B]/25">
            {pendingEvalMessage}
          </p>
        )}

        {suggestError && (
          <p className="text-xs text-[#EF4444]">{suggestError}</p>
        )}

        {suggestions && (
          <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
            {suggestions.ideas.map((idea) => (
              <div
                key={idea.symbol}
                className="flex flex-col justify-between text-left rounded-xl p-4 bg-slate-50 dark:bg-[#0B0F17]/70 border border-slate-200 dark:border-white/[0.06] hover:border-[#6366F1]/50 transition-colors space-y-3"
              >
                <button
                  type="button"
                  onClick={() => onSelectSymbol(idea.symbol)}
                  className="text-left space-y-1.5 w-full rounded-lg focus:outline-none focus-visible:ring-2 focus-visible:ring-[#6366F1]"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-bold text-sm">{idea.symbol}</span>
                    <span className="text-[11px] px-2 py-0.5 rounded-full bg-[#6366F1]/15 text-[#6366F1] truncate">
                      {idea.sector}
                    </span>
                  </div>
                  <div className="text-xs font-medium text-slate-600 dark:text-[#94A3B8]">
                    {idea.name}
                  </div>
                  <p className="text-xs leading-relaxed text-slate-700 dark:text-[#F8FAFC]">
                    {idea.rationale}
                  </p>
                </button>
                <div className="pt-1 flex justify-end">
                  <button
                    type="button"
                    onClick={() => onSelectSymbol(idea.symbol, { intent: 'buy' })}
                    className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-[#10B981] hover:bg-[#059669] text-white text-xs font-semibold transition-colors"
                  >
                    <ShoppingCart className="w-3.5 h-3.5" />
                    Acheter
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}
      </section>

      {/* Section Advise */}
      <section className="card-surface p-5 space-y-4">
        <div className="flex items-center gap-2">
          <Compass className="w-4 h-4 text-[#6366F1]" />
          <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
            Diagnostic &amp; Plan d&apos;action
          </h2>
        </div>

        <form onSubmit={handleAdvise} className="flex flex-wrap gap-2 items-center">
          <input
            type="number"
            min="1"
            step="any"
            value={budgetInput}
            onChange={(e) => onBudgetInputChange(e.target.value)}
            placeholder={`Budget optionnel (${profile.base_currency ?? 'EUR'})`}
            className="input-surface px-3.5 py-2 text-sm tabular-nums w-60"
          />
          <button
            type="submit"
            disabled={adviseLoading || isPortfolioPendingEval}
            title={isPortfolioPendingEval ? pendingEvalMessage : undefined}
            className="px-4 py-2 rounded-xl bg-[#6366F1] hover:bg-[#4F46E5] text-white text-xs font-semibold transition-colors disabled:opacity-50"
          >
            {adviseLoading ? 'Analyse…' : 'Lancer le diagnostic'}
          </button>
        </form>

        {isPortfolioPendingEval && (
          <p className="text-xs rounded-lg px-3 py-2 bg-[#F59E0B]/10 text-[#F59E0B] border border-[#F59E0B]/25">
            {pendingEvalMessage}
          </p>
        )}

        {adviseError && <p className="text-xs text-[#EF4444]">{adviseError}</p>}

        {advice && (
          <div className="space-y-4 pt-2">
            <div className="rounded-xl p-4 bg-slate-50 dark:bg-[#0B0F17]/70 border border-slate-200 dark:border-white/[0.06]">
              <p className="text-sm leading-relaxed">{advice.diagnosis}</p>
            </div>
            <div className="space-y-2.5">
              {advice.recommendations.map((rec) => {
                const targetSummary = formatAdviceTarget(rec, profile.base_currency);
                const positionEval = portfolio?.positions.find(
                  (pos) => pos.symbol.trim().toUpperCase() === rec.symbol.trim().toUpperCase(),
                )?.evaluation;
                const criticalSell = isCriticalSell(rec.action, positionEval);
                return (
                <div
                  key={rec.symbol}
                  className="w-full text-left rounded-xl p-4 bg-slate-50 dark:bg-[#0B0F17]/70 border border-slate-200 dark:border-white/[0.06] hover:border-[#6366F1]/50 transition-colors space-y-2"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <button
                      type="button"
                      onClick={() => onSelectSymbol(rec.symbol)}
                      className="flex flex-wrap items-center gap-2 text-left rounded-lg focus:outline-none focus-visible:ring-2 focus-visible:ring-[#6366F1]"
                    >
                      <span
                        className={`px-2 py-0.5 rounded-full text-[11px] font-bold ${getActionBadgeClass(
                          rec.action,
                          positionEval,
                        )}`}
                      >
                        {rec.action}
                      </span>
                      {targetSummary && (
                        <span className="text-xs font-medium tabular-nums text-slate-600 dark:text-[#CBD5E1]">
                          {targetSummary}
                        </span>
                      )}
                      <span className="font-bold text-sm">{rec.symbol}</span>
                      <span className="text-xs text-slate-500 dark:text-[#94A3B8]">
                        {rec.name} · {rec.sector}
                      </span>
                    </button>
                    <div className="flex items-center gap-2.5">
                      {rec.action === 'ALLEGER' || rec.action === 'VENDRE' ? (
                        <button
                          type="button"
                          onClick={() => onSelectSymbol(rec.symbol)}
                          className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold transition-colors ${
                            criticalSell
                              ? 'bg-[#EF4444] hover:bg-[#DC2626] text-white'
                              : 'bg-[#F59E0B] hover:bg-[#D97706] text-slate-950'
                          }`}
                        >
                          <TrendingDown className="w-3.5 h-3.5" />
                          {rec.action === 'VENDRE' ? 'Vendre' : 'Alléger'}
                        </button>
                      ) : rec.action === 'CONSERVER' ? (
                        <button
                          type="button"
                          onClick={() => onSelectSymbol(rec.symbol)}
                          className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-slate-200 hover:bg-slate-300 dark:bg-white/[0.08] dark:hover:bg-white/[0.14] text-slate-800 dark:text-[#F8FAFC] text-xs font-semibold transition-colors"
                        >
                          Voir
                        </button>
                      ) : (
                        <button
                          type="button"
                          onClick={() => onSelectSymbol(rec.symbol, { intent: 'buy' })}
                          className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-[#10B981] hover:bg-[#059669] text-white text-xs font-semibold transition-colors"
                        >
                          <ShoppingCart className="w-3.5 h-3.5" />
                          Acheter
                        </button>
                      )}
                    </div>
                  </div>
                  <p className="text-xs leading-relaxed text-slate-700 dark:text-[#F8FAFC]">
                    {rec.rationale}
                  </p>
                </div>
                );
              })}
            </div>
          </div>
        )}
      </section>

      {/* Alertes passives + Profil */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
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

          <div className="grid grid-cols-2 gap-3">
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
            <div>
              <label className="block text-xs text-slate-500 dark:text-[#94A3B8] mb-1">
                Cooldown (heures)
              </label>
              <input
                type="number"
                required
                min={0}
                value={cooldownInput}
                onChange={(e) => setCooldownInput(e.target.value)}
                className="input-surface w-full px-3 py-2 text-sm tabular-nums"
              />
            </div>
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
              rows={2}
              required
              value={strategy}
              onChange={(e) => setStrategy(e.target.value)}
              className="input-surface w-full px-3 py-2 text-sm"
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
    </div>
  );
};
