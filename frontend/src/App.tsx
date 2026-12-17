import React, { useCallback, useEffect, useState } from 'react';
import { ApiError, api } from './api/client';
import { Navigation, type NavTab } from './components/Navigation';
import { AdvisorySettingsPage } from './pages/AdvisorySettingsPage';
import { LoginOnboardingPage } from './pages/LoginOnboardingPage';
import { PortfolioPage } from './pages/PortfolioPage';
import { StockDetailPage } from './pages/StockDetailPage';
import type { PortfolioResponse, ProfileOut } from './types/api';

export const App: React.FC = () => {
  const [darkMode, setDarkMode] = useState<boolean>(() => {
    const saved = window.localStorage.getItem('pt_theme');
    return saved ? saved === 'dark' : true;
  });

  const [bootstrapping, setBootstrapping] = useState(true);
  const [bootstrapError, setBootstrapError] = useState<string | null>(null);
  const [profile, setProfile] = useState<ProfileOut | null>(null);
  const [portfolio, setPortfolio] = useState<PortfolioResponse | null>(null);
  const [portfolioLoading, setPortfolioLoading] = useState(false);
  const [portfolioError, setPortfolioError] = useState<string | null>(null);

  const [activeTab, setActiveTab] = useState<NavTab>('portfolio');
  const [selectedSymbol, setSelectedSymbol] = useState<string>('');

  useEffect(() => {
    const root = document.documentElement;
    if (darkMode) {
      root.classList.add('dark');
      window.localStorage.setItem('pt_theme', 'dark');
    } else {
      root.classList.remove('dark');
      window.localStorage.setItem('pt_theme', 'light');
    }
  }, [darkMode]);

  const fetchPortfolio = useCallback(async () => {
    setPortfolioLoading(true);
    setPortfolioError(null);
    try {
      const data = await api.getPortfolio();
      setPortfolio(data);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        setProfile(null);
        setPortfolio(null);
        setActiveTab('profile');
      } else {
        setPortfolioError(
          err instanceof ApiError
            ? err.message
            : 'Impossible de charger le portefeuille.',
        );
      }
    } finally {
      setPortfolioLoading(false);
    }
  }, []);

  const bootstrap = useCallback(async () => {
    setBootstrapping(true);
    setBootstrapError(null);
    try {
      const me = await api.getMe();
      setProfile(me);
      setActiveTab('portfolio');
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        setProfile(null);
        setActiveTab('profile');
      } else {
        setBootstrapError(
          err instanceof ApiError
            ? err.message
            : 'Impossible de contacter le serveur. Veuillez réessayer.',
        );
      }
    } finally {
      setBootstrapping(false);
    }
  }, []);

  useEffect(() => {
    void bootstrap();
  }, [bootstrap]);

  useEffect(() => {
    if (profile) {
      void fetchPortfolio();
    }
  }, [profile, fetchPortfolio]);

  const handleAuthenticated = (nextProfile: ProfileOut) => {
    setProfile(nextProfile);
    setActiveTab('portfolio');
  };

  const handleLoggedOut = () => {
    setProfile(null);
    setPortfolio(null);
    setActiveTab('profile');
  };

  const handleSelectSymbol = (symbol: string) => {
    setSelectedSymbol(symbol.toUpperCase());
    setActiveTab('stock');
  };

  return (
    <div className="min-h-screen bg-[#F8FAFC] text-[#0F172A] dark:bg-[#0B0F17] dark:text-[#F8FAFC]">
      <Navigation
        activeTab={activeTab}
        onSelectTab={setActiveTab}
        isAuthenticated={profile !== null}
        darkMode={darkMode}
        onToggleTheme={() => setDarkMode((prev) => !prev)}
        profileName={profile?.name ?? null}
      />

      <main className="md:pl-64 pb-24 md:pb-10">
        <div className="max-w-5xl mx-auto px-4 sm:px-6 lg:px-8 py-6">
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
            <LoginOnboardingPage
              profile={profile}
              onAuthenticated={handleAuthenticated}
              onLoggedOut={handleLoggedOut}
            />
          ) : activeTab === 'portfolio' ? (
            <PortfolioPage
              profile={profile}
              portfolio={portfolio}
              loading={portfolioLoading}
              error={portfolioError}
              onRefresh={() => void fetchPortfolio()}
              onSelectSymbol={handleSelectSymbol}
            />
          ) : activeTab === 'stock' ? (
            <StockDetailPage
              selectedSymbol={selectedSymbol}
              portfolio={portfolio}
              onSelectSymbol={setSelectedSymbol}
              onPortfolioChanged={() => void fetchPortfolio()}
            />
          ) : (
            <AdvisorySettingsPage
              profile={profile}
              onProfileUpdated={setProfile}
              onSelectSymbol={handleSelectSymbol}
              onLoggedOut={handleLoggedOut}
            />
          )}
        </div>
      </main>
    </div>
  );
};

export default App;
