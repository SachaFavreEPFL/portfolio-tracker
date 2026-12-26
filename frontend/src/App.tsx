import React, { Suspense, lazy, useCallback, useEffect, useRef, useState } from 'react';
import { ApiError, api, setOnUnauthorized } from './api/client';
import { ActiveAiBanner, type ActiveAiTask } from './components/ActiveAiBanner';
import { Navigation, type NavTab } from './components/Navigation';
import { PortfolioPage } from './pages/PortfolioPage';
import type {
  DiversificationSuggestions,
  EvalResponse,
  PortfolioAdvice,
  PortfolioResponse,
  ProfileOut,
  QuotaStatus,
} from './types/api';

const AdvisorySettingsPage = lazy(() =>
  import('./pages/AdvisorySettingsPage').then((mod) => ({
    default: mod.AdvisorySettingsPage,
  })),
);
const LoginOnboardingPage = lazy(() =>
  import('./pages/LoginOnboardingPage').then((mod) => ({
    default: mod.LoginOnboardingPage,
  })),
);
const StockDetailPage = lazy(() =>
  import('./pages/StockDetailPage').then((mod) => ({
    default: mod.StockDetailPage,
  })),
);

const ADVISORY_STORAGE_PREFIX = 'pt_advisory_';
const ADVISORY_POLL_INTERVAL_MS = 5000;
const ADVISORY_LOCAL_LOCK_TTL_MS = 180_000;

interface StoredAdvisoryState {
  suggestions: DiversificationSuggestions | null;
  advice: PortfolioAdvice | null;
  adviseBudgetInput: string;
  suggestInFlightSince: number | null;
  adviseInFlightSince: number | null;
}

function isLocalLockFresh(ts: number | null | undefined): boolean {
  if (typeof ts !== 'number' || !Number.isFinite(ts)) {
    return false;
  }
  return Date.now() - ts < ADVISORY_LOCAL_LOCK_TTL_MS;
}

function isValidSuggestions(value: unknown): value is DiversificationSuggestions {
  if (typeof value !== 'object' || value === null) return false;
  const candidate = value as Record<string, unknown>;
  return (
    Array.isArray(candidate.ideas) &&
    typeof candidate.model === 'string' &&
    Array.isArray(candidate.sources)
  );
}

function isValidAdvice(value: unknown): value is PortfolioAdvice {
  if (typeof value !== 'object' || value === null) return false;
  const candidate = value as Record<string, unknown>;
  return (
    typeof candidate.diagnosis === 'string' &&
    Array.isArray(candidate.recommendations) &&
    typeof candidate.model === 'string' &&
    Array.isArray(candidate.sources)
  );
}

function loadAdvisoryFromSession(profileId: string): StoredAdvisoryState {
  try {
    const raw = window.sessionStorage.getItem(`${ADVISORY_STORAGE_PREFIX}${profileId}`);
    if (!raw) {
      return {
        suggestions: null,
        advice: null,
        adviseBudgetInput: '',
        suggestInFlightSince: null,
        adviseInFlightSince: null,
      };
    }
    const parsed = JSON.parse(raw) as Partial<StoredAdvisoryState>;
    return {
      suggestions: isValidSuggestions(parsed.suggestions) ? parsed.suggestions : null,
      advice: isValidAdvice(parsed.advice) ? parsed.advice : null,
      adviseBudgetInput: typeof parsed.adviseBudgetInput === 'string' ? parsed.adviseBudgetInput : '',
      suggestInFlightSince: isLocalLockFresh(parsed.suggestInFlightSince)
        ? (parsed.suggestInFlightSince ?? null)
        : null,
      adviseInFlightSince: isLocalLockFresh(parsed.adviseInFlightSince)
        ? (parsed.adviseInFlightSince ?? null)
        : null,
    };
  } catch {
    return {
      suggestions: null,
      advice: null,
      adviseBudgetInput: '',
      suggestInFlightSince: null,
      adviseInFlightSince: null,
    };
  }
}

export const App: React.FC = () => {
  const [darkMode, setDarkMode] = useState<boolean>(() => {
    try {
      const saved = window.localStorage.getItem('pt_theme');
      return saved ? saved === 'dark' : true;
    } catch {
      return true;
    }
  });

  const [bootstrapping, setBootstrapping] = useState(true);
  const [bootstrapError, setBootstrapError] = useState<string | null>(null);
  const [profile, setProfile] = useState<ProfileOut | null>(null);
  const [portfolio, setPortfolio] = useState<PortfolioResponse | null>(null);
  const [portfolioLoading, setPortfolioLoading] = useState(false);
  const [portfolioError, setPortfolioError] = useState<string | null>(null);
  const [quota, setQuota] = useState<QuotaStatus | null>(null);

  const [evalJob, setEvalJob] = useState<{ symbol: string; startedAt: number } | null>(null);
  const [evalResult, setEvalResult] = useState<EvalResponse | null>(null);
  const [evalError, setEvalError] = useState<{ symbol: string; message: string } | null>(null);
  const evalInFlightRef = useRef(false);

  const [activeTab, setActiveTab] = useState<NavTab>('portfolio');
  const [selectedSymbol, setSelectedSymbol] = useState<string>('');
  const [stockIntent, setStockIntent] = useState<'buy' | null>(null);
  const tabScrollPositionsRef = useRef<Partial<Record<NavTab, number>>>({});

  const [suggestions, setSuggestions] = useState<DiversificationSuggestions | null>(null);
  const [advice, setAdvice] = useState<PortfolioAdvice | null>(null);
  const [adviseBudgetInput, setAdviseBudgetInput] = useState('');
  const [suggestInFlightSince, setSuggestInFlightSince] = useState<number | null>(null);
  const [adviseInFlightSince, setAdviseInFlightSince] = useState<number | null>(null);
  const [suggestRemoteSince, setSuggestRemoteSince] = useState<number | null>(null);
  const [adviseRemoteSince, setAdviseRemoteSince] = useState<number | null>(null);
  const [suggestInProgressRemote, setSuggestInProgressRemote] = useState(false);
  const [adviseInProgressRemote, setAdviseInProgressRemote] = useState(false);
  const [suggestError, setSuggestError] = useState<string | null>(null);
  const [adviseError, setAdviseError] = useState<string | null>(null);
  const suggestInFlightRef = useRef(false);
  const adviseInFlightRef = useRef(false);
  const loadedAdvisoryProfileRef = useRef<string | null>(null);
  const skipNextPortfolioFetchRef = useRef<string | null>(null);
  const bootstrapSeqRef = useRef(0);

  const profileId = profile?.id ?? null;
  const activeProfileIdRef = useRef<string | null>(profileId);
  activeProfileIdRef.current = profileId;

  useEffect(() => {
    const root = document.documentElement;
    if (darkMode) {
      root.classList.add('dark');
    } else {
      root.classList.remove('dark');
    }
    try {
      window.localStorage.setItem('pt_theme', darkMode ? 'dark' : 'light');
    } catch {
      // Stockage local indisponible (WebView restreinte ou quota dépassé)
    }
  }, [darkMode]);

  const clearAdvisoryState = useCallback((pid: string | null) => {
    setSuggestions(null);
    setAdvice(null);
    setAdviseBudgetInput('');
    setSuggestInFlightSince(null);
    setAdviseInFlightSince(null);
    setSuggestRemoteSince(null);
    setAdviseRemoteSince(null);
    setSuggestInProgressRemote(false);
    setAdviseInProgressRemote(false);
    setSuggestError(null);
    setAdviseError(null);
    suggestInFlightRef.current = false;
    adviseInFlightRef.current = false;
    if (pid) {
      try {
        window.sessionStorage.removeItem(`${ADVISORY_STORAGE_PREFIX}${pid}`);
      } catch {
        // Ignorer si sessionStorage est indisponible
      }
    }
  }, []);

  const fetchQuota = useCallback(async () => {
    const reqProfileId = activeProfileIdRef.current;
    if (!reqProfileId) return;
    try {
      const nextQuota = await api.getQuota();
      if (activeProfileIdRef.current !== reqProfileId) return;
      setQuota(nextQuota);
    } catch {
      // Tolérer gracieusement un échec ponctuel de /api/quota sans bloquer l'app
    }
  }, []);

  const fetchAdvisory = useCallback(async () => {
    const reqProfileId = activeProfileIdRef.current;
    if (!reqProfileId) return;
    try {
      const state = await api.getAdvisory();
      if (activeProfileIdRef.current !== reqProfileId) return;
      if (state.suggestions !== null) {
        setSuggestions(state.suggestions);
      }
      if (state.advice !== null) {
        setAdvice(state.advice);
      }
      setSuggestInProgressRemote(state.suggest_in_progress);
      setAdviseInProgressRemote(state.advise_in_progress);
      const parsedSuggestSince = state.suggest_in_progress_since
        ? Date.parse(state.suggest_in_progress_since)
        : NaN;
      setSuggestRemoteSince(
        state.suggest_in_progress && Number.isFinite(parsedSuggestSince)
          ? parsedSuggestSince
          : null,
      );
      const parsedAdviseSince = state.advise_in_progress_since
        ? Date.parse(state.advise_in_progress_since)
        : NaN;
      setAdviseRemoteSince(
        state.advise_in_progress && Number.isFinite(parsedAdviseSince)
          ? parsedAdviseSince
          : null,
      );
      if (!state.suggest_in_progress && !suggestInFlightRef.current) {
        setSuggestInFlightSince(null);
      }
      if (!state.advise_in_progress && !adviseInFlightRef.current) {
        setAdviseInFlightSince(null);
      }
    } catch {
      // Ne pas bloquer l'interface si la synchro advisory échoue ponctuellement
    }
  }, []);

  const handleSuggest = useCallback(async () => {
    const reqProfileId = activeProfileIdRef.current;
    if (!reqProfileId) return;
    if (suggestInFlightRef.current || suggestInProgressRemote) {
      setSuggestError(
        'Une recherche de suggestions est déjà en cours. Patientez quelques instants.',
      );
      return;
    }
    suggestInFlightRef.current = true;
    setSuggestInFlightSince(Date.now());
    setSuggestError(null);
    try {
      const res = await api.suggestDiversification();
      if (activeProfileIdRef.current !== reqProfileId) return;
      setSuggestions(res);
      setSuggestInProgressRemote(false);
      void fetchQuota();
    } catch (err) {
      if (activeProfileIdRef.current !== reqProfileId) return;
      if (err instanceof ApiError && err.status === 409) {
        setSuggestInProgressRemote(true);
        setSuggestError(err.message);
        void fetchAdvisory();
      } else if (err instanceof ApiError && err.status === 408) {
        setSuggestError(err.message);
        void fetchAdvisory();
      } else {
        setSuggestError(
          err instanceof ApiError
            ? err.message
            : 'Impossible de générer les suggestions.',
        );
      }
    } finally {
      if (activeProfileIdRef.current === reqProfileId) {
        suggestInFlightRef.current = false;
        setSuggestInFlightSince(null);
      }
    }
  }, [fetchAdvisory, fetchQuota, suggestInProgressRemote]);

  const handleAdvise = useCallback(async () => {
    const reqProfileId = activeProfileIdRef.current;
    if (!reqProfileId) return;
    if (adviseInFlightRef.current || adviseInProgressRemote) {
      setAdviseError('Un diagnostic est déjà en cours. Patientez quelques instants.');
      return;
    }
    const trimmed = adviseBudgetInput.trim();
    let parsedBudget: number | null = null;
    if (trimmed) {
      const normalized = trimmed.replace(',', '.');
      const parsed = Number(normalized);
      if (!Number.isFinite(parsed) || parsed <= 0 || parsed > 1_000_000_000) {
        setAdviseError('Le budget doit être un nombre positif compris entre 0 et 1 000 000 000.');
        return;
      }
      parsedBudget = parsed;
    }
    adviseInFlightRef.current = true;
    setAdviseInFlightSince(Date.now());
    setAdviseError(null);
    try {
      const res = await api.advisePortfolio(parsedBudget);
      if (activeProfileIdRef.current !== reqProfileId) return;
      setAdvice(res);
      setAdviseInProgressRemote(false);
      void fetchQuota();
    } catch (err) {
      if (activeProfileIdRef.current !== reqProfileId) return;
      if (err instanceof ApiError && err.status === 409) {
        setAdviseInProgressRemote(true);
        setAdviseError(err.message);
        void fetchAdvisory();
      } else if (err instanceof ApiError && err.status === 408) {
        setAdviseError(err.message);
        void fetchAdvisory();
      } else {
        setAdviseError(
          err instanceof ApiError
            ? err.message
            : 'Impossible de générer le conseil.',
        );
      }
    } finally {
      if (activeProfileIdRef.current === reqProfileId) {
        adviseInFlightRef.current = false;
        setAdviseInFlightSince(null);
      }
    }
  }, [adviseBudgetInput, adviseInProgressRemote, fetchAdvisory, fetchQuota]);

  const fetchPortfolio = useCallback(async () => {
    const reqProfileId = activeProfileIdRef.current;
    if (!reqProfileId) return;
    setPortfolioLoading(true);
    setPortfolioError(null);
    try {
      const data = await api.getPortfolio();
      if (activeProfileIdRef.current !== reqProfileId) return;
      setPortfolio(data);
      void fetchQuota();
    } catch (err) {
      if (activeProfileIdRef.current !== reqProfileId) return;
      if (err instanceof ApiError && err.status === 401) {
        activeProfileIdRef.current = null;
        setProfile(null);
        setPortfolio(null);
        setQuota(null);
        setEvalJob(null);
        setEvalResult(null);
        setEvalError(null);
        evalInFlightRef.current = false;
        clearAdvisoryState(loadedAdvisoryProfileRef.current);
        loadedAdvisoryProfileRef.current = null;
        setActiveTab('profile');
      } else {
        setPortfolioError(
          err instanceof ApiError
            ? err.message
            : 'Impossible de charger le portefeuille.',
        );
      }
    } finally {
      if (activeProfileIdRef.current === reqProfileId) {
        setPortfolioLoading(false);
      }
    }
  }, [clearAdvisoryState, fetchQuota]);

  const handleEvalSymbol = useCallback(
    async (symbol: string) => {
      const reqProfileId = activeProfileIdRef.current;
      const cleaned = symbol.trim().toUpperCase();
      if (!reqProfileId || !cleaned || evalInFlightRef.current) return;
      evalInFlightRef.current = true;
      setEvalJob({ symbol: cleaned, startedAt: Date.now() });
      setEvalError(null);
      try {
        const res = await api.evaluateSymbol(cleaned);
        if (activeProfileIdRef.current !== reqProfileId) return;
        setEvalResult(res);
        void fetchPortfolio();
      } catch (err) {
        if (activeProfileIdRef.current !== reqProfileId) return;
        if (err instanceof ApiError && err.status === 429) {
          void fetchQuota();
        }
        setEvalError({
          symbol: cleaned,
          message:
            err instanceof ApiError
              ? err.message
              : `Impossible d'évaluer ${cleaned}.`,
        });
      } finally {
        if (activeProfileIdRef.current === reqProfileId) {
          evalInFlightRef.current = false;
          setEvalJob(null);
        }
      }
    },
    [fetchPortfolio, fetchQuota],
  );

  const bootstrap = useCallback(async () => {
    const seq = ++bootstrapSeqRef.current;
    setBootstrapping(true);
    setBootstrapError(null);
    setPortfolioError(null);
    try {
      // Vérifie d'abord la session pour éviter un 401 inutile sur /api/portfolio.
      const me = await api.getMe();
      if (bootstrapSeqRef.current !== seq) return;
      activeProfileIdRef.current = me.id;
      skipNextPortfolioFetchRef.current = me.id;
      setProfile(me);
      setActiveTab('portfolio');
      setPortfolioLoading(true);
      setBootstrapping(false);
      void fetchQuota();

      try {
        const data = await api.getPortfolio();
        if (bootstrapSeqRef.current !== seq || activeProfileIdRef.current !== me.id) {
          return;
        }
        setPortfolio(data);
      } catch (err) {
        if (bootstrapSeqRef.current !== seq || activeProfileIdRef.current !== me.id) {
          return;
        }
        if (err instanceof ApiError && err.status === 401) {
          activeProfileIdRef.current = null;
          setProfile(null);
          setPortfolio(null);
          setQuota(null);
          setEvalJob(null);
          setEvalResult(null);
          setEvalError(null);
          evalInFlightRef.current = false;
          clearAdvisoryState(loadedAdvisoryProfileRef.current);
          loadedAdvisoryProfileRef.current = null;
          setActiveTab('profile');
        } else {
          setPortfolioError(
            err instanceof ApiError
              ? err.message
              : 'Impossible de charger le portefeuille.',
          );
        }
      } finally {
        if (bootstrapSeqRef.current === seq) {
          setPortfolioLoading(false);
        }
      }
    } catch (err) {
      if (bootstrapSeqRef.current !== seq) return;
      skipNextPortfolioFetchRef.current = null;
      if (err instanceof ApiError && err.status === 401) {
        setProfile(null);
        setPortfolio(null);
        setQuota(null);
        setActiveTab('profile');
      } else {
        setBootstrapError(
          err instanceof ApiError
            ? err.message
            : 'Impossible de contacter le serveur. Veuillez réessayer.',
        );
      }
      setBootstrapping(false);
    }
  }, [clearAdvisoryState, fetchQuota]);

  useEffect(() => {
    void bootstrap();
  }, [bootstrap]);

  useEffect(() => {
    if (!profileId) return;
    if (skipNextPortfolioFetchRef.current === profileId) {
      skipNextPortfolioFetchRef.current = null;
      return;
    }
    void fetchPortfolio();
  }, [profileId, fetchPortfolio]);

  useEffect(() => {
    if (!profileId) {
      loadedAdvisoryProfileRef.current = null;
      setSuggestions(null);
      setAdvice(null);
      setAdviseBudgetInput('');
      setSuggestInFlightSince(null);
      setAdviseInFlightSince(null);
      setSuggestInProgressRemote(false);
      setAdviseInProgressRemote(false);
      return;
    }
    const restored = loadAdvisoryFromSession(profileId);
    setSuggestions(restored.suggestions);
    setAdvice(restored.advice);
    setAdviseBudgetInput(restored.adviseBudgetInput);
    setSuggestInFlightSince(restored.suggestInFlightSince);
    setAdviseInFlightSince(restored.adviseInFlightSince);
    loadedAdvisoryProfileRef.current = profileId;
    void fetchAdvisory();
  }, [profileId, fetchAdvisory]);

  useEffect(() => {
    if (profileId && activeTab === 'advisory') {
      void fetchAdvisory();
    }
  }, [profileId, activeTab, fetchAdvisory]);

  const suggestBusy = suggestInProgressRemote || isLocalLockFresh(suggestInFlightSince);
  const adviseBusy = adviseInProgressRemote || isLocalLockFresh(adviseInFlightSince);
  const effectiveSuggestStartedAt = suggestInFlightSince ?? suggestRemoteSince;
  const effectiveAdviseStartedAt = adviseInFlightSince ?? adviseRemoteSince;

  useEffect(() => {
    const timers: number[] = [];
    const scheduleExpiry = (ts: number | null, clear: () => void) => {
      if (ts === null) return;
      const remainingMs = ts + ADVISORY_LOCAL_LOCK_TTL_MS - Date.now();
      if (remainingMs <= 0) {
        clear();
        return;
      }
      timers.push(window.setTimeout(clear, remainingMs));
    };
    scheduleExpiry(suggestInFlightSince, () => setSuggestInFlightSince(null));
    scheduleExpiry(adviseInFlightSince, () => setAdviseInFlightSince(null));
    return () => {
      timers.forEach((id) => window.clearTimeout(id));
    };
  }, [suggestInFlightSince, adviseInFlightSince]);

  useEffect(() => {
    if (!profileId || (!suggestBusy && !adviseBusy)) {
      return;
    }
    const timer = window.setInterval(() => {
      void fetchAdvisory();
    }, ADVISORY_POLL_INTERVAL_MS);
    return () => {
      window.clearInterval(timer);
    };
  }, [profileId, suggestBusy, adviseBusy, fetchAdvisory]);

  useEffect(() => {
    if (!profileId || loadedAdvisoryProfileRef.current !== profileId) {
      return;
    }
    try {
      const payload: StoredAdvisoryState = {
        suggestions,
        advice,
        adviseBudgetInput,
        suggestInFlightSince,
        adviseInFlightSince,
      };
      window.sessionStorage.setItem(
        `${ADVISORY_STORAGE_PREFIX}${profileId}`,
        JSON.stringify(payload),
      );
    } catch {
      // Ignorer si sessionStorage est indisponible
    }
  }, [
    profileId,
    suggestions,
    advice,
    adviseBudgetInput,
    suggestInFlightSince,
    adviseInFlightSince,
  ]);

  const handleAuthenticated = (nextProfile: ProfileOut) => {
    bootstrapSeqRef.current += 1;
    activeProfileIdRef.current = nextProfile.id;
    setBootstrapping(false);
    setBootstrapError(null);
    setProfile(nextProfile);
    setActiveTab('portfolio');
  };

  const handleLoggedOut = useCallback(() => {
    bootstrapSeqRef.current += 1;
    activeProfileIdRef.current = null;
    skipNextPortfolioFetchRef.current = null;
    clearAdvisoryState(loadedAdvisoryProfileRef.current);
    loadedAdvisoryProfileRef.current = null;
    // Un 401 sur /api/me incrémente bootstrapSeqRef : bootstrap() sort alors tôt sans
    // exécuter setBootstrapping(false). On réinitialise donc explicitement l'état ici.
    setBootstrapping(false);
    setBootstrapError(null);
    setProfile(null);
    setPortfolio(null);
    setPortfolioLoading(false);
    setPortfolioError(null);
    setQuota(null);
    setEvalJob(null);
    setEvalResult(null);
    setEvalError(null);
    evalInFlightRef.current = false;
    setSelectedSymbol('');
    setStockIntent(null);
    tabScrollPositionsRef.current = {};
    setActiveTab('profile');
  }, [clearAdvisoryState]);

  useEffect(() => {
    setOnUnauthorized(handleLoggedOut);
    return () => {
      setOnUnauthorized(null);
    };
  }, [handleLoggedOut]);

  const handleSelectTab = useCallback(
    (nextTab: NavTab) => {
      if (nextTab === activeTab) return;
      tabScrollPositionsRef.current[activeTab] = window.scrollY;
      setActiveTab(nextTab);
    },
    [activeTab],
  );

  // Restaure la position de scroll mémorisée pour l'onglet actif après rendu.
  useEffect(() => {
    const savedTop = tabScrollPositionsRef.current[activeTab] ?? 0;
    const rafId = window.requestAnimationFrame(() => {
      window.scrollTo({ top: savedTop, behavior: 'auto' });
    });
    return () => window.cancelAnimationFrame(rafId);
  }, [activeTab]);

  const handleSelectSymbol = (symbol: string, options?: { intent?: 'buy' }) => {
    tabScrollPositionsRef.current[activeTab] = window.scrollY;
    tabScrollPositionsRef.current.stock = 0;
    setSelectedSymbol(symbol.toUpperCase());
    setStockIntent(options?.intent ?? null);
    setActiveTab('stock');
  };

  const activeAiTasks: ActiveAiTask[] = [];
  if (
    profile &&
    evalJob &&
    !(activeTab === 'stock' && selectedSymbol.toUpperCase() === evalJob.symbol.toUpperCase())
  ) {
    activeAiTasks.push({
      id: `eval-${evalJob.symbol}`,
      label: `Analyse IA de ${evalJob.symbol} en cours`,
      startedAt: evalJob.startedAt,
      onOpen: () => handleSelectSymbol(evalJob.symbol),
    });
  }
  if (profile && suggestBusy && activeTab !== 'advisory') {
    activeAiTasks.push({
      id: 'suggest',
      label: 'Idées de diversification en cours',
      startedAt: effectiveSuggestStartedAt,
      onOpen: () => handleSelectTab('advisory'),
    });
  }
  if (profile && adviseBusy && activeTab !== 'advisory') {
    activeAiTasks.push({
      id: 'advise',
      label: 'Diagnostic IA en cours',
      startedAt: effectiveAdviseStartedAt,
      onOpen: () => handleSelectTab('advisory'),
    });
  }

  return (
    <div className="min-h-screen bg-[#F8FAFC] text-[#0F172A] dark:bg-[#0B0F17] dark:text-[#F8FAFC]">
      <Navigation
        activeTab={activeTab}
        onSelectTab={handleSelectTab}
        isAuthenticated={profile !== null}
        darkMode={darkMode}
        onToggleTheme={() => setDarkMode((prev) => !prev)}
        profileName={profile?.name ?? null}
      />

      <main className="md:pl-64 pb-24 md:pb-10 overflow-x-hidden">
        <div className="max-w-5xl mx-auto px-4 sm:px-6 lg:px-8 py-6">
          {!bootstrapping && !bootstrapError && profile && (
            <ActiveAiBanner tasks={activeAiTasks} />
          )}
          {bootstrapping ? (
            <div className="card-surface p-8 text-center text-sm text-slate-500 dark:text-[#94A3B8]">
              Chargement de la session…
            </div>
          ) : bootstrapError ? (
            <div
              role="alert"
              className="card-surface p-6 text-center space-y-4 border border-[#EF4444]/30"
            >
              <p className="text-sm text-[#EF4444]">{bootstrapError}</p>
              <button
                type="button"
                onClick={() => void bootstrap()}
                className="inline-flex items-center gap-2 px-4 py-2 rounded-xl text-xs font-semibold bg-[#6366F1] text-white hover:bg-[#5558E6] transition-colors"
              >
                Réessayer
              </button>
            </div>
          ) : !profile || activeTab === 'profile' ? (
            <Suspense
              fallback={
                <div className="card-surface p-8 text-center text-sm text-slate-500 dark:text-[#94A3B8]">
                  Chargement…
                </div>
              }
            >
              <LoginOnboardingPage
                profile={profile}
                quota={quota}
                onAuthenticated={handleAuthenticated}
                onProfileUpdated={setProfile}
                onLoggedOut={handleLoggedOut}
              />
            </Suspense>
          ) : activeTab === 'portfolio' ? (
            <PortfolioPage
              mode="overview"
              profile={profile}
              portfolio={portfolio}
              loading={portfolioLoading}
              error={portfolioError}
              onRefresh={() => void fetchPortfolio()}
              onSelectSymbol={handleSelectSymbol}
              onOpenPositions={() => handleSelectTab('positions')}
            />
          ) : activeTab === 'positions' ? (
            <PortfolioPage
              mode="positions"
              profile={profile}
              portfolio={portfolio}
              loading={portfolioLoading}
              error={portfolioError}
              onRefresh={() => void fetchPortfolio()}
              onSelectSymbol={handleSelectSymbol}
            />
          ) : activeTab === 'stock' ? (
            <Suspense
              fallback={
                <div className="card-surface p-8 text-center text-sm text-slate-500 dark:text-[#94A3B8]">
                  Chargement…
                </div>
              }
            >
              <StockDetailPage
                selectedSymbol={selectedSymbol}
                intent={stockIntent}
                onIntentConsumed={() => setStockIntent(null)}
                portfolio={portfolio}
                baseCurrency={profile.base_currency ?? portfolio?.currency ?? 'EUR'}
                maxPositionPct={profile.max_position_pct}
                quota={quota}
                evalJob={evalJob}
                evalResult={evalResult}
                evalError={evalError}
                onEvaluateSymbol={(sym) => void handleEvalSymbol(sym)}
                onOpenProfile={() => handleSelectTab('profile')}
                onSelectSymbol={setSelectedSymbol}
                onPortfolioChanged={() => void fetchPortfolio()}
              />
            </Suspense>
          ) : (
            <Suspense
              fallback={
                <div className="card-surface p-8 text-center text-sm text-slate-500 dark:text-[#94A3B8]">
                  Chargement…
                </div>
              }
            >
              <AdvisorySettingsPage
                profile={profile}
                portfolio={portfolio}
                suggestions={suggestions}
                advice={advice}
                budgetInput={adviseBudgetInput}
                onBudgetInputChange={setAdviseBudgetInput}
                suggestLoading={suggestBusy}
                suggestStartedAt={effectiveSuggestStartedAt}
                suggestError={suggestError}
                onRunSuggest={() => void handleSuggest()}
                adviseLoading={adviseBusy}
                adviseStartedAt={effectiveAdviseStartedAt}
                adviseError={adviseError}
                onRunAdvise={() => void handleAdvise()}
                onSelectSymbol={handleSelectSymbol}
              />
            </Suspense>
          )}
        </div>
      </main>
    </div>
  );
};

export default App;
