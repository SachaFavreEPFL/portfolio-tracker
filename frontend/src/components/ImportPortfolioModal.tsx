import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  Clock,
  ImagePlus,
  Loader2,
  Search,
  Trash2,
  Upload,
  X,
  XCircle,
} from 'lucide-react';
import { ApiError, api } from '../api/client';
import type {
  ImportCommitItem,
  ImportCommitResponse,
  ImportEvaluationStatus,
  ImportMimeType,
  ImportMode,
  ImportPreviewResponse,
  ImportPreviewRow,
  TickerIndexEntry,
} from '../types/api';

const MAX_IMAGE_BYTES = 5 * 1024 * 1024;
const ALLOWED_MIME_TYPES: readonly ImportMimeType[] = [
  'image/png',
  'image/jpeg',
  'image/webp',
];
const TICKER_INDEX_STORAGE_KEY = 'pt_ticker_index_v2';
const MAX_AUTOCOMPLETE_SUGGESTIONS = 6;

type ModalStep = 'select' | 'analyzing' | 'preview' | 'result';

interface EditableRow extends ImportPreviewRow {
  sharesInput: string;
}

interface ImportPortfolioModalProps {
  open: boolean;
  existingPositions: Array<{ symbol: string; shares: number }>;
  onClose: () => void;
  onImported: () => void;
}

let cachedTickerIndex: TickerIndexEntry[] | null = null;
let tickerIndexPromise: Promise<TickerIndexEntry[]> | null = null;

async function loadTickerIndex(): Promise<TickerIndexEntry[]> {
  if (cachedTickerIndex) return cachedTickerIndex;
  try {
    const raw = window.sessionStorage.getItem(TICKER_INDEX_STORAGE_KEY);
    if (raw) {
      const parsed = JSON.parse(raw) as unknown;
      if (Array.isArray(parsed) && parsed.length > 0) {
        cachedTickerIndex = parsed as TickerIndexEntry[];
        return cachedTickerIndex;
      }
    }
  } catch {
    // sessionStorage indisponible
  }

  if (!tickerIndexPromise) {
    tickerIndexPromise = api
      .getTickerIndex()
      .then((entries) => {
        const valid = Array.isArray(entries) ? entries : [];
        if (valid.length > 0) {
          cachedTickerIndex = valid;
          try {
            window.sessionStorage.setItem(
              TICKER_INDEX_STORAGE_KEY,
              JSON.stringify(valid),
            );
          } catch {
            // Quota sessionStorage dépassé
          }
        }
        return valid;
      })
      .catch(() => [])
      .finally(() => {
        tickerIndexPromise = null;
      });
  }
  return tickerIndexPromise;
}

function normalizeSearchText(value: string): string {
  return value
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .toLowerCase()
    .trim();
}

function filterTickerSuggestions(
  index: TickerIndexEntry[],
  query: string,
): TickerIndexEntry[] {
  const raw = query.trim();
  if (!raw || index.length === 0) return [];

  const upperQuery = raw.toUpperCase();
  const normQuery = normalizeSearchText(raw);
  const tokens = normQuery.split(/\s+/).filter(Boolean);

  const matches: Array<{ tier: number; entry: TickerIndexEntry }> = [];
  for (const entry of index) {
    const sym = entry.s.toUpperCase();
    const normName = normalizeSearchText(entry.n);
    let tier = -1;
    if (sym === upperQuery) tier = 0;
    else if (sym.startsWith(upperQuery)) tier = 1;
    else if (normQuery && normName.startsWith(normQuery)) tier = 2;
    else if (sym.includes(upperQuery)) tier = 3;
    else if (normQuery && normName.includes(normQuery)) tier = 4;
    else if (
      tokens.length > 1 &&
      tokens.every((t) => normName.includes(t) || sym.toLowerCase().includes(t))
    ) {
      tier = 5;
    }
    if (tier >= 0) matches.push({ tier, entry });
  }

  matches.sort(
    (a, b) => a.tier - b.tier || a.entry.s.length - b.entry.s.length || a.entry.s.localeCompare(b.entry.s),
  );
  return matches.slice(0, MAX_AUTOCOMPLETE_SUGGESTIONS).map((m) => m.entry);
}

function isAllowedMimeType(mime: string): mime is ImportMimeType {
  return (ALLOWED_MIME_TYPES as readonly string[]).includes(mime);
}

function readFileAsBase64(file: File): Promise<{ dataUrl: string; base64: string }> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error('Impossible de lire le fichier sélectionné.'));
    reader.onload = () => {
      const result = reader.result;
      if (typeof result !== 'string') {
        reject(new Error('Format de fichier non supporté.'));
        return;
      }
      const commaIdx = result.indexOf(',');
      const base64 = commaIdx >= 0 ? result.slice(commaIdx + 1) : result;
      resolve({ dataUrl: result, base64 });
    };
    reader.readAsDataURL(file);
  });
}

function parseShares(raw: string): number {
  const normalized = raw.replace(',', '.').trim();
  if (!normalized) return 0;
  const val = Number(normalized);
  if (!Number.isFinite(val) || val < 0) return 0;
  return val;
}

function isValidSharesInput(raw: string): boolean {
  const normalized = raw.replace(',', '.').trim();
  if (!normalized) return false;
  const val = Number(normalized);
  return Number.isFinite(val) && val >= 0;
}

function formatShares(val: number): string {
  if (Number.isInteger(val)) return String(val);
  return val.toFixed(6).replace(/\.?0+$/, '');
}

const EVAL_STATUS_CONFIG: Record<
  ImportEvaluationStatus,
  { label: string; className: string; icon: React.ReactNode }
> = {
  evaluated: {
    label: 'Évalué',
    className: 'bg-[#10B981]/15 text-[#10B981] border-[#10B981]/30',
    icon: <CheckCircle2 className="w-3.5 h-3.5" />,
  },
  already_evaluated: {
    label: 'Déjà en catalogue',
    className: 'bg-[#3B82F6]/15 text-[#3B82F6] border-[#3B82F6]/30',
    icon: <CheckCircle2 className="w-3.5 h-3.5" />,
  },
  pending: {
    label: 'En cours',
    className: 'bg-[#F59E0B]/15 text-[#F59E0B] border-[#F59E0B]/30',
    icon: <Clock className="w-3.5 h-3.5" />,
  },
  failed: {
    label: 'Échec',
    className: 'bg-[#EF4444]/15 text-[#EF4444] border-[#EF4444]/30',
    icon: <XCircle className="w-3.5 h-3.5" />,
  },
};

export const ImportPortfolioModal: React.FC<ImportPortfolioModalProps> = ({
  open,
  existingPositions,
  onClose,
  onImported,
}) => {
  const [step, setStep] = useState<ModalStep>('select');
  const [mode, setMode] = useState<ImportMode>('merge');
  const [file, setFile] = useState<File | null>(null);
  const [mimeType, setMimeType] = useState<ImportMimeType | null>(null);
  const [previewUrl, setPreviewUrl] = useState<string | null>(null);
  const [imageBase64, setImageBase64] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const [previewData, setPreviewData] = useState<ImportPreviewResponse | null>(null);
  const [rows, setRows] = useState<EditableRow[]>([]);
  const [committing, setCommitting] = useState(false);
  const [commitResult, setCommitResult] = useState<ImportCommitResponse | null>(null);

  const [tickerIndex, setTickerIndex] = useState<TickerIndexEntry[]>([]);
  const [editingRowId, setEditingRowId] = useState<string | null>(null);
  const [searchQuery, setSearchQuery] = useState('');

  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const fileReadSeqRef = useRef(0);
  const analyzeAbortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    if (!open) {
      analyzeAbortRef.current?.abort();
      analyzeAbortRef.current = null;
      return;
    }
    // Réinitialise l'état à chaque ouverture et invalide toute lecture de fichier en vol
    fileReadSeqRef.current += 1;
    setStep('select');
    setMode('merge');
    setFile(null);
    setMimeType(null);
    setPreviewUrl(null);
    setImageBase64(null);
    setError(null);
    setPreviewData(null);
    setRows([]);
    setCommitting(false);
    setCommitResult(null);
    setEditingRowId(null);
    setSearchQuery('');
  }, [open]);

  useEffect(() => {
    if (!open || step !== 'preview') return;
    void loadTickerIndex().then((entries) => {
      if (entries.length > 0) setTickerIndex(entries);
    });
  }, [open, step]);

  useEffect(() => {
    if (!open) return;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && step !== 'analyzing' && !committing) {
        if (editingRowId !== null) {
          setEditingRowId(null);
          setSearchQuery('');
          return;
        }
        if (step === 'result') {
          onImported();
          onClose();
        } else {
          onClose();
        }
      }
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [open, step, committing, editingRowId, onClose, onImported]);

  const existingSharesBySymbol = useMemo(() => {
    const map = new Map<string, number>();
    for (const pos of existingPositions) {
      map.set(pos.symbol.toUpperCase(), pos.shares);
    }
    return map;
  }, [existingPositions]);

  const maxPositions = previewData?.max_positions ?? 200;

  const suggestions = useMemo(
    () => (editingRowId ? filterTickerSuggestions(tickerIndex, searchQuery) : []),
    [editingRowId, tickerIndex, searchQuery],
  );

  const diffSummary = useMemo(() => {
    const aggregated = new Map<string, number>();
    let sumDuplicates = 0;
    let unresolvedCount = 0;

    for (const row of rows) {
      if (row.duplicate_count > 1) {
        sumDuplicates += 1;
      }
      if (!row.matched_symbol || row.status !== 'matched') {
        unresolvedCount += 1;
      }
      if (!row.included || !row.matched_symbol) continue;
      const sym = row.matched_symbol.toUpperCase();
      const qty = parseShares(row.sharesInput);
      aggregated.set(sym, (aggregated.get(sym) ?? 0) + qty);
    }

    let addCount = 0;
    let updateCount = 0;
    const removedSymbols: string[] = [];

    if (mode === 'merge') {
      for (const sym of aggregated.keys()) {
        if (existingSharesBySymbol.has(sym)) updateCount += 1;
        else addCount += 1;
      }
      const projectedSymbols = new Set<string>([
        ...existingSharesBySymbol.keys(),
        ...aggregated.keys(),
      ]);
      const projectedCount = projectedSymbols.size;
      return {
        detectedCount: rows.length,
        addCount,
        updateCount,
        sumDuplicates,
        unresolvedCount,
        removedSymbols,
        projectedCount,
        exceedsMax: projectedCount > maxPositions,
        aggregated,
      };
    }

    // Mode replace
    for (const sym of aggregated.keys()) {
      if (existingSharesBySymbol.has(sym)) updateCount += 1;
      else addCount += 1;
    }
    for (const existingSym of existingSharesBySymbol.keys()) {
      if (!aggregated.has(existingSym)) {
        removedSymbols.push(existingSym);
      }
    }
    removedSymbols.sort();
    const projectedCount = aggregated.size;
    return {
      detectedCount: rows.length,
      addCount,
      updateCount,
      sumDuplicates,
      unresolvedCount,
      removedSymbols,
      projectedCount,
      exceedsMax: projectedCount > maxPositions,
      aggregated,
    };
  }, [rows, mode, existingSharesBySymbol, maxPositions]);

  if (!open) return null;

  const handleFileChange = async (event: React.ChangeEvent<HTMLInputElement>) => {
    const selected = event.target.files?.[0];
    if (!selected) return;
    const seq = ++fileReadSeqRef.current;
    setError(null);

    if (!isAllowedMimeType(selected.type)) {
      setError('Format non supporté. Utilisez une image PNG, JPEG ou WEBP.');
      setFile(null);
      setMimeType(null);
      setPreviewUrl(null);
      setImageBase64(null);
      return;
    }
    if (selected.size > MAX_IMAGE_BYTES) {
      const sizeMb = (selected.size / (1024 * 1024)).toFixed(1);
      setError(`L'image est trop lourde (${sizeMb} Mo). La taille maximale est de 5 Mo.`);
      setFile(null);
      setMimeType(null);
      setPreviewUrl(null);
      setImageBase64(null);
      return;
    }

    try {
      const { dataUrl, base64 } = await readFileAsBase64(selected);
      if (seq !== fileReadSeqRef.current) return;
      setFile(selected);
      setMimeType(selected.type);
      setPreviewUrl(dataUrl);
      setImageBase64(base64);
    } catch (err) {
      if (seq !== fileReadSeqRef.current) return;
      setError(err instanceof Error ? err.message : 'Erreur de lecture du fichier.');
    }
  };

  const handleCancelAnalyze = () => {
    if (analyzeAbortRef.current) {
      analyzeAbortRef.current.abort();
      analyzeAbortRef.current = null;
    }
    setStep('select');
    setError(null);
  };

  const handleAnalyze = async () => {
    if (!imageBase64 || !mimeType) {
      setError('Veuillez sélectionner une image avant de lancer l’analyse.');
      return;
    }
    analyzeAbortRef.current?.abort();
    const controller = new AbortController();
    analyzeAbortRef.current = controller;
    setError(null);
    setStep('analyzing');
    try {
      const response = await api.previewPortfolioImport(
        {
          image_base64: imageBase64,
          mime_type: mimeType,
          mode,
        },
        controller.signal,
      );
      if (analyzeAbortRef.current !== controller) return;
      analyzeAbortRef.current = null;
      setPreviewData(response);
      setRows(
        response.rows.map((r) => ({
          ...r,
          sharesInput: formatShares(r.shares),
        })),
      );
      setStep('preview');
    } catch (err) {
      if (controller.signal.aborted && analyzeAbortRef.current !== controller) {
        return;
      }
      if (analyzeAbortRef.current === controller) {
        analyzeAbortRef.current = null;
      }
      if (err instanceof DOMException && err.name === 'AbortError') {
        setStep('select');
        return;
      }
      setStep('select');
      setError(
        err instanceof ApiError
          ? err.message
          : 'Impossible d’analyser la capture. Veuillez réessayer.',
      );
    }
  };

  const toggleRowIncluded = (rowId: string) => {
    setRows((prev) =>
      prev.map((row) => {
        if (row.row_id !== rowId || !row.matched_symbol) return row;
        return { ...row, included: !row.included };
      }),
    );
  };

  const updateRowShares = (rowId: string, value: string) => {
    setRows((prev) =>
      prev.map((row) =>
        row.row_id === rowId
          ? { ...row, sharesInput: value, shares: parseShares(value) }
          : row,
      ),
    );
  };

  const openTickerSearch = (row: EditableRow) => {
    setEditingRowId(row.row_id);
    setSearchQuery(row.raw_symbol || row.raw_name || '');
  };

  const selectTickerForRow = (rowId: string, entry: TickerIndexEntry) => {
    setRows((prev) =>
      prev.map((row) => {
        if (row.row_id !== rowId) return row;
        return {
          ...row,
          status: 'matched',
          matched_symbol: entry.s.toUpperCase(),
          matched_name: entry.n,
          included: true,
          note: row.note && row.note.includes('Doublon') ? row.note : null,
        };
      }),
    );
    setEditingRowId(null);
    setSearchQuery('');
  };

  const handleCommit = async () => {
    if (diffSummary.exceedsMax) return;
    if (diffSummary.aggregated.size === 0) {
      setError('Sélectionnez au moins une position résolue à importer.');
      return;
    }

    const invalidRow = rows.find(
      (row) => row.included && row.matched_symbol && !isValidSharesInput(row.sharesInput),
    );
    if (invalidRow) {
      setError(
        `Quantité invalide pour ${invalidRow.matched_symbol} : saisissez un nombre positif ou 0 (watchlist).`,
      );
      return;
    }

    const positions: ImportCommitItem[] = Array.from(
      diffSummary.aggregated.entries(),
    ).map(([symbol, shares]) => ({ symbol, shares }));

    setError(null);
    setCommitting(true);
    try {
      const response = await api.commitPortfolioImport({
        mode,
        positions,
      });
      setCommitResult(response);
      setStep('result');
    } catch (err) {
      setError(
        err instanceof ApiError
          ? err.message
          : 'Impossible de valider l’import du portefeuille.',
      );
    } finally {
      setCommitting(false);
    }
  };

  const handleFinish = () => {
    onImported();
    onClose();
  };

  const canClose = step !== 'analyzing' && !committing;

  return (
    <div
      className="fixed inset-0 z-50 flex items-end sm:items-center justify-center bg-black/60 backdrop-blur-sm sm:p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="import-modal-title"
    >
      <div className="card-surface w-full sm:max-w-2xl max-h-[92vh] sm:max-h-[86vh] flex flex-col rounded-t-2xl sm:rounded-2xl overflow-hidden shadow-2xl border border-slate-200 dark:border-white/[0.1]">
        {/* Header */}
        <div className="flex items-center justify-between gap-3 px-5 py-4 border-b border-slate-200 dark:border-white/[0.08] shrink-0">
          <div className="flex items-center gap-2.5 min-w-0">
            <div className="w-8 h-8 rounded-lg bg-[#6366F1]/15 text-[#6366F1] flex items-center justify-center shrink-0">
              <Upload className="w-4 h-4" />
            </div>
            <div className="min-w-0">
              <h2
                id="import-modal-title"
                className="text-base font-bold truncate"
              >
                Importer par capture d&apos;écran
              </h2>
              <p className="text-[11px] text-slate-500 dark:text-[#94A3B8]">
                {step === 'select' && 'Étape 1/3 · Sélection de l’image'}
                {step === 'analyzing' && 'Étape 2/3 · Analyse en cours'}
                {step === 'preview' && 'Étape 2/3 · Vérification avant import'}
                {step === 'result' && 'Étape 3/3 · Résultat de l’import'}
              </p>
            </div>
          </div>
          {canClose && (
            <button
              type="button"
              onClick={step === 'result' ? handleFinish : onClose}
              aria-label="Fermer"
              className="p-1.5 rounded-lg text-slate-500 hover:text-slate-900 dark:text-[#94A3B8] dark:hover:text-white hover:bg-slate-100 dark:hover:bg-white/[0.08] transition-colors"
            >
              <X className="w-5 h-5" />
            </button>
          )}
        </div>

        {/* Body */}
        <div className="flex-1 overflow-y-auto p-5 space-y-5">
          {error && (
            <div
              role="alert"
              className="flex items-start gap-2.5 rounded-xl border border-[#EF4444]/30 bg-[#EF4444]/10 px-3.5 py-2.5 text-xs text-[#EF4444]"
            >
              <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
              <span>{error}</span>
            </div>
          )}

          {/* Étape 1 : Sélection */}
          {step === 'select' && (
            <div className="space-y-5">
              <input
                ref={fileInputRef}
                type="file"
                accept="image/png,image/jpeg,image/webp"
                onChange={(e) => void handleFileChange(e)}
                className="hidden"
                aria-label="Sélectionner une capture d'écran de portefeuille"
              />

              <button
                type="button"
                onClick={() => fileInputRef.current?.click()}
                className="w-full rounded-2xl border-2 border-dashed border-slate-300 dark:border-white/[0.14] hover:border-[#6366F1]/70 bg-slate-50/70 dark:bg-white/[0.02] p-6 transition-colors flex flex-col items-center justify-center gap-3 text-center"
              >
                {previewUrl ? (
                  <>
                    <img
                      src={previewUrl}
                      alt="Aperçu de la capture sélectionnée"
                      className="max-h-48 w-auto rounded-xl object-contain border border-slate-200 dark:border-white/[0.08] shadow-sm"
                    />
                    <div className="text-xs text-slate-600 dark:text-[#94A3B8]">
                      <span className="font-semibold text-slate-900 dark:text-white">
                        {file?.name}
                      </span>{' '}
                      · {file ? `${(file.size / (1024 * 1024)).toFixed(2)} Mo` : ''}
                      <span className="block text-[#6366F1] font-medium mt-1">
                        Cliquer pour changer d&apos;image
                      </span>
                    </div>
                  </>
                ) : (
                  <>
                    <div className="w-12 h-12 rounded-2xl bg-[#6366F1]/10 text-[#6366F1] flex items-center justify-center">
                      <ImagePlus className="w-6 h-6" />
                    </div>
                    <div>
                      <p className="text-sm font-semibold">
                        Choisir une capture d&apos;écran
                      </p>
                      <p className="text-xs text-slate-500 dark:text-[#94A3B8] mt-1">
                        PNG, JPEG ou WEBP · 5 Mo maximum
                      </p>
                    </div>
                  </>
                )}
              </button>

              <div className="space-y-2">
                <span className="text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
                  Mode d&apos;import
                </span>
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                  <button
                    type="button"
                    onClick={() => setMode('merge')}
                    className={`text-left rounded-xl p-3.5 border transition-colors ${
                      mode === 'merge'
                        ? 'border-[#6366F1] bg-[#6366F1]/10'
                        : 'border-slate-200 dark:border-white/[0.08] hover:border-[#6366F1]/40'
                    }`}
                  >
                    <div className="text-sm font-semibold">Fusionner</div>
                    <p className="text-xs text-slate-500 dark:text-[#94A3B8] mt-0.5">
                      Ajoute les nouvelles lignes et somme les quantités existantes.
                    </p>
                  </button>
                  <button
                    type="button"
                    onClick={() => setMode('replace')}
                    className={`text-left rounded-xl p-3.5 border transition-colors ${
                      mode === 'replace'
                        ? 'border-[#6366F1] bg-[#6366F1]/10'
                        : 'border-slate-200 dark:border-white/[0.08] hover:border-[#6366F1]/40'
                    }`}
                  >
                    <div className="text-sm font-semibold">Remplacer tout</div>
                    <p className="text-xs text-slate-500 dark:text-[#94A3B8] mt-0.5">
                      Remplace les positions actuelles par celles sélectionnées.
                    </p>
                  </button>
                </div>
              </div>

              <p className="text-[11px] text-slate-500 dark:text-[#94A3B8] leading-relaxed">
                L&apos;image est analysée uniquement en mémoire pour extraire vos lignes et
                n&apos;est jamais stockée sur nos serveurs.
              </p>
            </div>
          )}

          {/* Étape 2 : Analyse en cours */}
          {step === 'analyzing' && (
            <div className="py-12 flex flex-col items-center justify-center text-center gap-4">
              <div className="w-14 h-14 rounded-2xl bg-[#6366F1]/10 text-[#6366F1] flex items-center justify-center">
                <Loader2 className="w-7 h-7 animate-spin" />
              </div>
              <div className="space-y-1">
                <p className="text-sm font-semibold">
                  Lecture de la capture et résolution des tickers…
                </p>
                <p className="text-xs text-slate-500 dark:text-[#94A3B8]">
                  Cela peut prendre quelques secondes.
                </p>
              </div>
              <button
                type="button"
                onClick={handleCancelAnalyze}
                className="mt-2 px-4 py-2 rounded-xl border border-slate-200 dark:border-white/[0.12] text-xs font-semibold text-slate-700 dark:text-[#F8FAFC] hover:bg-slate-100 dark:hover:bg-white/[0.06] transition-colors"
              >
                Annuler
              </button>
            </div>
          )}

          {/* Étape 3 : Aperçu avec diff obligatoire */}
          {step === 'preview' && (
            <div className="space-y-4">
              {/* Toggle mode rapide */}
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div className="inline-flex rounded-xl p-1 bg-slate-100 dark:bg-white/[0.06]">
                  <button
                    type="button"
                    onClick={() => setMode('merge')}
                    className={`px-3 py-1.5 rounded-lg text-xs font-semibold transition-colors ${
                      mode === 'merge'
                        ? 'bg-white dark:bg-[#131A26] text-[#6366F1] shadow-sm'
                        : 'text-slate-600 dark:text-[#94A3B8]'
                    }`}
                  >
                    Fusionner
                  </button>
                  <button
                    type="button"
                    onClick={() => setMode('replace')}
                    className={`px-3 py-1.5 rounded-lg text-xs font-semibold transition-colors ${
                      mode === 'replace'
                        ? 'bg-white dark:bg-[#131A26] text-[#6366F1] shadow-sm'
                        : 'text-slate-600 dark:text-[#94A3B8]'
                    }`}
                  >
                    Remplacer tout
                  </button>
                </div>

                <span
                  className={`text-xs font-semibold tabular-nums px-2.5 py-1 rounded-full border ${
                    diffSummary.exceedsMax
                      ? 'bg-[#EF4444]/15 text-[#EF4444] border-[#EF4444]/30'
                      : 'bg-slate-100 dark:bg-white/[0.06] text-slate-700 dark:text-[#F8FAFC] border-slate-200 dark:border-white/[0.08]'
                  }`}
                >
                  Total projeté : {diffSummary.projectedCount} / {maxPositions}
                </span>
              </div>

              {/* Résumé chiffré */}
              <div className="grid grid-cols-2 sm:grid-cols-3 gap-2">
                <div className="rounded-xl bg-slate-50 dark:bg-white/[0.03] border border-slate-200 dark:border-white/[0.06] px-3 py-2">
                  <div className="text-[11px] text-slate-500 dark:text-[#94A3B8]">Détectées</div>
                  <div className="text-sm font-bold tabular-nums">{diffSummary.detectedCount}</div>
                </div>
                <div className="rounded-xl bg-[#10B981]/5 border border-[#10B981]/20 px-3 py-2">
                  <div className="text-[11px] text-[#10B981]">Ajouts</div>
                  <div className="text-sm font-bold tabular-nums text-[#10B981]">
                    {diffSummary.addCount}
                  </div>
                </div>
                <div className="rounded-xl bg-[#3B82F6]/5 border border-[#3B82F6]/20 px-3 py-2">
                  <div className="text-[11px] text-[#3B82F6]">Mises à jour</div>
                  <div className="text-sm font-bold tabular-nums text-[#3B82F6]">
                    {diffSummary.updateCount}
                  </div>
                </div>
                <div className="rounded-xl bg-[#6366F1]/5 border border-[#6366F1]/20 px-3 py-2">
                  <div className="text-[11px] text-[#6366F1]">Doublons sommés</div>
                  <div className="text-sm font-bold tabular-nums text-[#6366F1]">
                    {diffSummary.sumDuplicates}
                  </div>
                </div>
                <div className="rounded-xl bg-[#F59E0B]/5 border border-[#F59E0B]/20 px-3 py-2">
                  <div className="text-[11px] text-[#F59E0B]">Non résolues</div>
                  <div className="text-sm font-bold tabular-nums text-[#F59E0B]">
                    {diffSummary.unresolvedCount}
                  </div>
                </div>
                {mode === 'replace' && (
                  <div className="rounded-xl bg-[#EF4444]/5 border border-[#EF4444]/20 px-3 py-2">
                    <div className="text-[11px] text-[#EF4444]">Supprimées</div>
                    <div className="text-sm font-bold tabular-nums text-[#EF4444]">
                      {diffSummary.removedSymbols.length}
                    </div>
                  </div>
                )}
              </div>

              {/* Alerte dépassement plafond */}
              {diffSummary.exceedsMax && (
                <div
                  role="alert"
                  className="flex items-start gap-2.5 rounded-xl border border-[#EF4444]/40 bg-[#EF4444]/10 px-3.5 py-3 text-xs text-[#EF4444]"
                >
                  <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
                  <div>
                    <span className="font-semibold">
                      Limite de {maxPositions} positions dépassée ({diffSummary.projectedCount} /{' '}
                      {maxPositions}).
                    </span>{' '}
                    Décochez des lignes avant de valider l&apos;import.
                  </div>
                </div>
              )}

              {/* Alerte positions supprimées en mode replace */}
              {mode === 'replace' && diffSummary.removedSymbols.length > 0 && (
                <div className="rounded-xl border border-[#F59E0B]/30 bg-[#F59E0B]/10 px-3.5 py-2.5 text-xs text-[#F59E0B]">
                  <div className="flex items-center gap-1.5 font-semibold">
                    <Trash2 className="w-3.5 h-3.5" />
                    Positions retirées ({diffSummary.removedSymbols.length}) :
                  </div>
                  <p className="mt-1 text-slate-700 dark:text-[#F8FAFC]/90 break-words">
                    {diffSummary.removedSymbols.join(', ')}
                  </p>
                </div>
              )}

              {/* Liste des lignes */}
              {rows.length === 0 ? (
                <div className="rounded-xl border border-slate-200 dark:border-white/[0.08] p-6 text-center text-sm text-slate-500 dark:text-[#94A3B8]">
                  Aucune position détectée dans cette capture.
                </div>
              ) : (
                <div className="space-y-2.5">
                  {rows.map((row) => {
                    const isMatched = Boolean(row.matched_symbol) && row.status === 'matched';
                    const existingQty = row.matched_symbol
                      ? existingSharesBySymbol.get(row.matched_symbol.toUpperCase())
                      : undefined;
                    const parsedQty = parseShares(row.sharesInput);
                    const resultingQty =
                      mode === 'merge' && existingQty != null
                        ? existingQty + parsedQty
                        : parsedQty;
                    const isSearching = editingRowId === row.row_id;

                    return (
                      <div
                        key={row.row_id}
                        className={`rounded-xl border p-3.5 space-y-2.5 transition-colors ${
                          row.included
                            ? 'border-slate-200 dark:border-white/[0.1] bg-white dark:bg-white/[0.02]'
                            : 'border-slate-200/70 dark:border-white/[0.05] bg-slate-50/70 dark:bg-white/[0.01] opacity-80'
                        }`}
                      >
                        <div className="flex items-start gap-3">
                          <input
                            type="checkbox"
                            checked={row.included}
                            disabled={!row.matched_symbol}
                            onChange={() => toggleRowIncluded(row.row_id)}
                            aria-label={`Inclure ${row.matched_symbol ?? row.raw_name}`}
                            className="mt-1 h-4 w-4 rounded border-slate-300 text-[#6366F1] focus:ring-[#6366F1] disabled:opacity-40"
                          />
                          <div className="min-w-0 flex-1 space-y-1">
                            <div className="flex flex-wrap items-center gap-1.5">
                              <span className="font-bold text-sm">
                                {row.matched_symbol ?? row.raw_symbol ?? '—'}
                              </span>
                              {row.status === 'matched' && (
                                <span className="px-2 py-0.5 rounded-full text-[10px] font-semibold bg-[#10B981]/15 text-[#10B981]">
                                  Résolu
                                </span>
                              )}
                              {row.status === 'ambiguous' && (
                                <span className="px-2 py-0.5 rounded-full text-[10px] font-semibold bg-[#F59E0B]/15 text-[#F59E0B]">
                                  Ambigu
                                </span>
                              )}
                              {row.status === 'not_found' && (
                                <span className="px-2 py-0.5 rounded-full text-[10px] font-semibold bg-[#EF4444]/15 text-[#EF4444]">
                                  Introuvable
                                </span>
                              )}
                              {row.duplicate_count > 1 && (
                                <span className="px-2 py-0.5 rounded-full text-[10px] font-semibold bg-[#6366F1]/15 text-[#6366F1]">
                                  Doublon ×{row.duplicate_count}
                                </span>
                              )}
                            </div>

                            <div className="text-xs text-slate-600 dark:text-[#94A3B8] truncate">
                              {row.matched_name ?? row.raw_name}
                              {row.raw_isin && (
                                <span className="ml-1.5 font-mono text-[10px] opacity-80">
                                  ({row.raw_isin})
                                </span>
                              )}
                            </div>

                            {row.matched_symbol &&
                              row.matched_name &&
                              row.raw_name &&
                              row.matched_name.toLowerCase() !== row.raw_name.toLowerCase() && (
                                <div className="text-[11px] text-slate-400 dark:text-[#64748B] truncate">
                                  Détecté : {row.raw_name}
                                  {row.raw_symbol ? ` (${row.raw_symbol})` : ''}
                                </div>
                              )}

                            {row.note && (
                              <div className="text-[11px] text-[#6366F1]">{row.note}</div>
                            )}

                            {existingQty != null && mode === 'merge' && row.included && (
                              <div className="text-[11px] text-[#3B82F6] tabular-nums">
                                Existant : {formatShares(existingQty)} → Nouveau total :{' '}
                                {formatShares(resultingQty)}
                              </div>
                            )}
                          </div>

                          <div className="flex flex-col items-end gap-1.5 shrink-0">
                            <label className="text-[10px] uppercase tracking-wider text-slate-400 dark:text-[#64748B]">
                              Qté
                              <input
                                type="number"
                                min="0"
                                step="any"
                                value={row.sharesInput}
                                onChange={(e) => updateRowShares(row.row_id, e.target.value)}
                                aria-label={`Quantité pour ${row.matched_symbol ?? row.raw_name}`}
                                className="mt-0.5 block w-20 rounded-lg border border-slate-200 dark:border-white/[0.12] bg-white dark:bg-[#0B0F17] px-2 py-1 text-xs font-semibold tabular-nums text-right focus:outline-none focus:ring-2 focus:ring-[#6366F1]/50"
                              />
                            </label>
                            <button
                              type="button"
                              onClick={() =>
                                isSearching ? setEditingRowId(null) : openTickerSearch(row)
                              }
                              className={`inline-flex items-center gap-1 text-[11px] font-semibold px-2 py-0.5 rounded-lg transition-colors ${
                                isMatched
                                  ? 'text-slate-500 hover:text-[#6366F1] hover:bg-[#6366F1]/10'
                                  : 'text-[#6366F1] bg-[#6366F1]/10 hover:bg-[#6366F1]/20'
                              }`}
                            >
                              <Search className="w-3 h-3" />
                              {isSearching ? 'Fermer' : isMatched ? 'Changer' : 'Résoudre'}
                            </button>
                          </div>
                        </div>

                        {isSearching && (
                          <div className="pt-2 border-t border-slate-200/70 dark:border-white/[0.06] space-y-2">
                            <div className="relative">
                              <Search className="w-3.5 h-3.5 text-slate-400 absolute left-3 top-1/2 -translate-y-1/2" />
                              <input
                                type="text"
                                value={searchQuery}
                                onChange={(e) => setSearchQuery(e.target.value)}
                                placeholder="Rechercher un ticker ou nom (ex. AAPL, LVMH, CW8.PA)…"
                                autoFocus
                                className="w-full pl-8 pr-3 py-2 rounded-lg text-xs border border-slate-200 dark:border-white/[0.12] bg-slate-50 dark:bg-[#0B0F17] focus:outline-none focus:ring-2 focus:ring-[#6366F1]/50"
                              />
                            </div>
                            {suggestions.length > 0 ? (
                              <ul className="divide-y divide-slate-100 dark:divide-white/[0.06] rounded-lg border border-slate-200 dark:border-white/[0.08] overflow-hidden bg-white dark:bg-[#131A26]">
                                {suggestions.map((entry) => (
                                  <li key={`${entry.s}-${entry.e}`}>
                                    <button
                                      type="button"
                                      onClick={() => selectTickerForRow(row.row_id, entry)}
                                      className="w-full text-left px-3 py-2 hover:bg-[#6366F1]/10 transition-colors flex items-center justify-between gap-2 text-xs"
                                    >
                                      <div className="min-w-0 truncate">
                                        <span className="font-bold">{entry.s}</span>
                                        <span className="text-slate-500 dark:text-[#94A3B8] ml-2">
                                          {entry.n}
                                        </span>
                                      </div>
                                      <span className="text-[10px] text-slate-400 dark:text-[#64748B] shrink-0">
                                        {entry.e || entry.t}
                                      </span>
                                    </button>
                                  </li>
                                ))}
                              </ul>
                            ) : searchQuery.trim() ? (
                              <p className="text-[11px] text-slate-500 dark:text-[#94A3B8] px-1">
                                Aucun résultat dans l&apos;index pour « {searchQuery.trim()} ».
                              </p>
                            ) : null}
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          )}

          {/* Étape 4 : Résultat */}
          {step === 'result' && commitResult && (
            <div className="space-y-4">
              <div className="rounded-xl border border-[#10B981]/30 bg-[#10B981]/10 px-4 py-3 flex items-start gap-3">
                <CheckCircle2 className="w-5 h-5 text-[#10B981] shrink-0 mt-0.5" />
                <div className="text-sm">
                  <p className="font-semibold text-[#10B981]">Import enregistré avec succès</p>
                  <p className="text-xs text-slate-700 dark:text-[#F8FAFC]/90 mt-0.5 tabular-nums">
                    {commitResult.applied_count} position(s) appliquée(s) · Total portefeuille :{' '}
                    {commitResult.total_positions}
                  </p>
                </div>
              </div>

              {commitResult.results.length > 0 ? (
                <div className="space-y-2">
                  <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-[#94A3B8]">
                    Statut des nouvelles valeurs ({commitResult.results.length})
                  </h3>
                  <div className="divide-y divide-slate-200 dark:divide-white/[0.06] rounded-xl border border-slate-200 dark:border-white/[0.08] overflow-hidden">
                    {commitResult.results.map((item) => {
                      const cfg = EVAL_STATUS_CONFIG[item.status];
                      return (
                        <div
                          key={item.symbol}
                          className="px-3.5 py-2.5 flex items-center justify-between gap-3 bg-white dark:bg-white/[0.02]"
                        >
                          <div className="min-w-0">
                            <span className="font-bold text-sm">{item.symbol}</span>
                            {item.error && (
                              <p className="text-[11px] text-[#EF4444] mt-0.5 break-words">
                                {item.error}
                              </p>
                            )}
                          </div>
                          <span
                            className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-[11px] font-semibold border shrink-0 ${cfg.className}`}
                          >
                            {cfg.icon}
                            {cfg.label}
                          </span>
                        </div>
                      );
                    })}
                  </div>
                </div>
              ) : (
                <p className="text-xs text-slate-500 dark:text-[#94A3B8]">
                  Aucune nouvelle valeur à évaluer.
                </p>
              )}
            </div>
          )}
        </div>

        {/* Footer */}
        <div className="px-5 py-3.5 border-t border-slate-200 dark:border-white/[0.08] bg-slate-50/70 dark:bg-[#0B0F17]/40 flex items-center justify-between gap-3 shrink-0">
          {step === 'select' && (
            <>
              <button
                type="button"
                onClick={onClose}
                className="px-4 py-2 rounded-xl text-xs font-semibold text-slate-600 dark:text-[#94A3B8] hover:bg-slate-200/70 dark:hover:bg-white/[0.08] transition-colors"
              >
                Annuler
              </button>
              <button
                type="button"
                onClick={() => void handleAnalyze()}
                disabled={!imageBase64 || !mimeType}
                className="inline-flex items-center gap-2 px-4 py-2 rounded-xl text-xs font-semibold bg-[#6366F1] hover:bg-[#5558E6] text-white transition-colors disabled:opacity-50"
              >
                <Upload className="w-3.5 h-3.5" />
                Analyser la capture
              </button>
            </>
          )}

          {step === 'analyzing' && (
            <div className="w-full text-right text-xs text-slate-500 dark:text-[#94A3B8]">
              Analyse en cours…
            </div>
          )}

          {step === 'preview' && (
            <>
              <button
                type="button"
                onClick={() => {
                  setError(null);
                  setStep('select');
                }}
                disabled={committing}
                className="px-3.5 py-2 rounded-xl text-xs font-semibold text-slate-600 dark:text-[#94A3B8] hover:bg-slate-200/70 dark:hover:bg-white/[0.08] transition-colors disabled:opacity-50"
              >
                Changer d&apos;image
              </button>
              <button
                type="button"
                onClick={() => void handleCommit()}
                disabled={
                  committing ||
                  diffSummary.exceedsMax ||
                  diffSummary.aggregated.size === 0
                }
                className="inline-flex items-center gap-2 px-4 py-2 rounded-xl text-xs font-semibold bg-[#6366F1] hover:bg-[#5558E6] text-white transition-colors disabled:opacity-50"
              >
                {committing ? (
                  <>
                    <Loader2 className="w-3.5 h-3.5 animate-spin" />
                    Import en cours…
                  </>
                ) : (
                  <>
                    Valider l&apos;import ({diffSummary.aggregated.size})
                  </>
                )}
              </button>
            </>
          )}

          {step === 'result' && (
            <div className="w-full flex justify-end">
              <button
                type="button"
                onClick={handleFinish}
                className="inline-flex items-center gap-2 px-5 py-2 rounded-xl text-xs font-semibold bg-[#6366F1] hover:bg-[#5558E6] text-white transition-colors"
              >
                Terminer
              </button>
            </div>
          )}
        </div>
      </div>
    </div>
  );
};
