import React from 'react';
import {
  Briefcase,
  LineChart,
  List,
  Sparkles,
  UserCircle2,
  Sun,
  Moon,
} from 'lucide-react';

export type NavTab = 'portfolio' | 'positions' | 'stock' | 'advisory' | 'profile';

interface NavigationProps {
  activeTab: NavTab;
  onSelectTab: (tab: NavTab) => void;
  isAuthenticated: boolean;
  darkMode: boolean;
  onToggleTheme: () => void;
  profileName?: string | null;
}

const TABS: { id: NavTab; label: string; shortLabel: string; icon: React.ComponentType<{ className?: string }> }[] = [
  { id: 'portfolio', label: 'Portefeuille', shortLabel: 'Portefeuille', icon: Briefcase },
  { id: 'positions', label: 'Positions & Watchlist', shortLabel: 'Positions', icon: List },
  { id: 'stock', label: 'Actions & Eval', shortLabel: 'Actions', icon: LineChart },
  { id: 'advisory', label: 'Conseils', shortLabel: 'Conseils', icon: Sparkles },
  { id: 'profile', label: 'Profil / Connexion', shortLabel: 'Profil', icon: UserCircle2 },
];

export const Navigation: React.FC<NavigationProps> = ({
  activeTab,
  onSelectTab,
  isAuthenticated,
  darkMode,
  onToggleTheme,
  profileName,
}) => {
  return (
    <>
      {/* Desktop Sidebar */}
      <aside className="hidden md:flex md:flex-col md:w-64 md:fixed md:inset-y-0 md:left-0 bg-white dark:bg-[#131A26] border-r border-slate-200 dark:border-white/[0.08] z-30">
        <div className="flex items-center justify-between px-5 h-16 border-b border-slate-200 dark:border-white/[0.08]">
          <div className="flex items-center gap-2.5">
            <div className="w-8 h-8 rounded-xl bg-[#6366F1]/15 border border-[#6366F1]/30 flex items-center justify-center">
              <LineChart className="w-4 h-4 text-[#6366F1]" />
            </div>
            <div>
              <span className="font-bold text-sm tracking-tight block">Portfolio Tracker</span>
              {profileName && (
                <span className="text-[11px] text-slate-500 dark:text-[#94A3B8] block truncate max-w-[130px]">
                  {profileName}
                </span>
              )}
            </div>
          </div>
          <button
            type="button"
            onClick={onToggleTheme}
            aria-label={darkMode ? 'Passer en mode clair' : 'Passer en mode sombre'}
            className="p-2 rounded-lg text-slate-500 dark:text-[#94A3B8] hover:bg-slate-100 dark:hover:bg-white/[0.06] transition-colors"
          >
            {darkMode ? <Sun className="w-4 h-4" /> : <Moon className="w-4 h-4" />}
          </button>
        </div>

        <nav className="flex-1 p-3 space-y-1">
          {TABS.map(({ id, label, icon: Icon }) => {
            const active = activeTab === id;
            const disabled = !isAuthenticated && id !== 'profile';
            return (
              <button
                key={id}
                type="button"
                disabled={disabled}
                onClick={() => onSelectTab(id)}
                className={`w-full flex items-center gap-3 px-3.5 py-2.5 rounded-xl text-sm font-medium transition-colors ${
                  active
                    ? 'bg-[#6366F1]/15 text-[#6366F1] border border-[#6366F1]/30'
                    : disabled
                      ? 'text-slate-400 dark:text-[#94A3B8]/40 cursor-not-allowed'
                      : 'text-slate-600 dark:text-[#94A3B8] hover:bg-slate-100 dark:hover:bg-white/[0.05] hover:text-slate-900 dark:hover:text-[#F8FAFC]'
                }`}
              >
                <Icon className="w-4 h-4 shrink-0" />
                <span>{label}</span>
              </button>
            );
          })}
        </nav>

        <div className="p-4 border-t border-slate-200 dark:border-white/[0.08] text-[11px] text-slate-400 dark:text-[#94A3B8]">
          PWA FinTech · Données temps réel
        </div>
      </aside>

      {/* Mobile Top Header (compact, avec toggle thème) */}
      <header className="md:hidden sticky top-0 z-20 flex items-center justify-between px-4 h-14 bg-white/90 dark:bg-[#0B0F17]/90 backdrop-blur border-b border-slate-200 dark:border-white/[0.08]">
        <div className="flex items-center gap-2">
          <div className="w-7 h-7 rounded-lg bg-[#6366F1]/15 border border-[#6366F1]/30 flex items-center justify-center">
            <LineChart className="w-4 h-4 text-[#6366F1]" />
          </div>
          <span className="font-bold text-sm tracking-tight">Portfolio Tracker</span>
        </div>
        <button
          type="button"
          onClick={onToggleTheme}
          aria-label={darkMode ? 'Passer en mode clair' : 'Passer en mode sombre'}
          className="p-2 rounded-lg text-slate-500 dark:text-[#94A3B8] hover:bg-slate-100 dark:hover:bg-white/[0.06]"
        >
          {darkMode ? <Sun className="w-4 h-4" /> : <Moon className="w-4 h-4" />}
        </button>
      </header>

      {/* Mobile Bottom Tab Bar */}
      <nav
        aria-label="Navigation principale"
        className="md:hidden fixed bottom-0 left-0 right-0 w-full max-w-full z-30 bg-white/95 dark:bg-[#131A26]/95 backdrop-blur border-t border-slate-200 dark:border-white/[0.08] pb-[env(safe-area-inset-bottom)]"
      >
        <div className="grid grid-cols-5 h-16 w-full min-w-0">
          {TABS.map(({ id, shortLabel, icon: Icon }) => {
            const active = activeTab === id;
            const disabled = !isAuthenticated && id !== 'profile';
            return (
              <button
                key={id}
                type="button"
                disabled={disabled}
                onClick={() => onSelectTab(id)}
                className={`flex flex-col items-center justify-center gap-1 min-w-0 text-[11px] font-medium transition-colors ${
                  active
                    ? 'text-[#6366F1]'
                    : disabled
                      ? 'text-slate-400 dark:text-[#94A3B8]/40 cursor-not-allowed'
                      : 'text-slate-500 dark:text-[#94A3B8]'
                }`}
              >
                <Icon className="w-5 h-5 shrink-0" />
                <span className="truncate max-w-full px-1">{shortLabel}</span>
              </button>
            );
          })}
        </div>
      </nav>
    </>
  );
};
