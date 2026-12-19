import React, { useState } from 'react';
import { LogOut, ShieldCheck, UserPlus } from 'lucide-react';
import { ApiError, api } from '../api/client';
import { GoogleSignInButton } from '../components/GoogleSignInButton';
import type { AccountType, ProfileOut } from '../types/api';

interface LoginOnboardingPageProps {
  profile: ProfileOut | null;
  onAuthenticated: (profile: ProfileOut) => void;
  onLoggedOut: () => void;
}

export const LoginOnboardingPage: React.FC<LoginOnboardingPageProps> = ({
  profile,
  onAuthenticated,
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
      <div className="max-w-xl mx-auto space-y-6">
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

          <div className="grid grid-cols-2 gap-3 pt-2 border-t border-slate-200 dark:border-white/[0.08] text-sm">
            <div>
              <span className="text-xs text-slate-500 dark:text-[#94A3B8] block">
                Devise de référence
              </span>
              <span className="font-semibold">{profile.base_currency ?? 'EUR'}</span>
            </div>
            <div>
              <span className="text-xs text-slate-500 dark:text-[#94A3B8] block">
                Exposition max / ligne
              </span>
              <span className="font-semibold tabular-nums">
                {profile.max_position_pct.toFixed(1)} %
              </span>
            </div>
            <div className="col-span-2">
              <span className="text-xs text-slate-500 dark:text-[#94A3B8] block">
                Stratégie
              </span>
              <p className="text-slate-700 dark:text-[#F8FAFC] mt-0.5">{profile.strategy}</p>
            </div>
          </div>
        </div>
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
                rows={2}
                value={strategy}
                onChange={(e) => setStrategy(e.target.value)}
                className="input-surface w-full px-3.5 py-2.5 text-sm"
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
