import type React from 'react';
import { useCallback, useEffect, useRef, useState } from 'react';

const LIST_STATES_STORAGE_KEY = 'pt_list_states_v1';

interface PersistedListEntry {
  expanded: boolean;
  scrollTop: number;
}

type PersistedListMap = Record<string, PersistedListEntry>;

const DEFAULT_ENTRY: PersistedListEntry = {
  expanded: false,
  scrollTop: 0,
};

let memoryStore: PersistedListMap | null = null;

function readStore(): PersistedListMap {
  if (memoryStore !== null) {
    return memoryStore;
  }
  const initial: PersistedListMap = {};
  try {
    const raw = window.sessionStorage.getItem(LIST_STATES_STORAGE_KEY);
    if (raw) {
      const parsed: unknown = JSON.parse(raw);
      if (parsed && typeof parsed === 'object') {
        for (const [key, value] of Object.entries(parsed as Record<string, unknown>)) {
          if (!value || typeof value !== 'object') continue;
          const candidate = value as Partial<PersistedListEntry>;
          initial[key] = {
            expanded: Boolean(candidate.expanded),
            scrollTop:
              typeof candidate.scrollTop === 'number' &&
              Number.isFinite(candidate.scrollTop) &&
              candidate.scrollTop >= 0
                ? candidate.scrollTop
                : 0,
          };
        }
      }
    }
  } catch {
    // sessionStorage indisponible (WebView restreinte ou JSON invalide)
  }
  memoryStore = initial;
  return memoryStore;
}

function writeStore(store: PersistedListMap): void {
  memoryStore = store;
  try {
    window.sessionStorage.setItem(LIST_STATES_STORAGE_KEY, JSON.stringify(store));
  } catch {
    // Stockage de session indisponible ou quota dépassé
  }
}

function getEntry(listKey: string): PersistedListEntry {
  const store = readStore();
  return store[listKey] ?? DEFAULT_ENTRY;
}

function updateEntry(listKey: string, patch: Partial<PersistedListEntry>): PersistedListEntry {
  const store = readStore();
  const prev = store[listKey] ?? DEFAULT_ENTRY;
  const next: PersistedListEntry = {
    expanded: patch.expanded ?? prev.expanded,
    scrollTop:
      patch.scrollTop !== undefined && Number.isFinite(patch.scrollTop) && patch.scrollTop >= 0
        ? patch.scrollTop
        : prev.scrollTop,
  };
  writeStore({ ...store, [listKey]: next });
  return next;
}

export interface PersistedListState {
  expanded: boolean;
  setExpanded: (value: boolean | ((prev: boolean) => boolean)) => void;
  toggleExpanded: () => void;
  scrollRef: React.RefObject<HTMLDivElement>;
  onScroll: (event: React.UIEvent<HTMLDivElement>) => void;
  resetScroll: () => void;
}

export function usePersistedListState(
  listKey: string,
  options?: { ready?: boolean },
): PersistedListState {
  const ready = options?.ready ?? true;
  const [expanded, setExpandedState] = useState<boolean>(() => getEntry(listKey).expanded);
  const scrollRef = useRef<HTMLDivElement>(null);
  const hasRestoredRef = useRef(false);
  const prevKeyRef = useRef(listKey);

  // Si la clé change dynamiquement, resynchronise l'état déplié et réarme la restauration du scroll.
  useEffect(() => {
    if (prevKeyRef.current === listKey) return;
    prevKeyRef.current = listKey;
    hasRestoredRef.current = false;
    setExpandedState(getEntry(listKey).expanded);
  }, [listKey]);

  const setExpanded = useCallback(
    (value: boolean | ((prev: boolean) => boolean)) => {
      setExpandedState((prev) => {
        const next = typeof value === 'function' ? value(prev) : value;
        updateEntry(listKey, { expanded: next });
        return next;
      });
    },
    [listKey],
  );

  const toggleExpanded = useCallback(() => {
    setExpanded((prev) => !prev);
  }, [setExpanded]);

  const resetScroll = useCallback(() => {
    updateEntry(listKey, { scrollTop: 0 });
    if (scrollRef.current) {
      scrollRef.current.scrollTop = 0;
    }
  }, [listKey]);

  // Restaure le scroll une fois le contenu prêt (en mode replié avec conteneur scrollable).
  useEffect(() => {
    if (hasRestoredRef.current || !ready) return;
    if (expanded) {
      hasRestoredRef.current = true;
      return;
    }
    const savedTop = getEntry(listKey).scrollTop;
    const rafId = window.requestAnimationFrame(() => {
      const container = scrollRef.current;
      if (container && savedTop > 0) {
        container.scrollTop = savedTop;
      }
      hasRestoredRef.current = true;
    });
    return () => window.cancelAnimationFrame(rafId);
  }, [listKey, ready, expanded]);

  const onScroll = useCallback(
    (event: React.UIEvent<HTMLDivElement>) => {
      // Évite d'écraser le scroll sauvegardé avant la restauration initiale.
      if (!hasRestoredRef.current || expanded) return;
      updateEntry(listKey, { scrollTop: event.currentTarget.scrollTop });
    },
    [listKey, expanded],
  );

  return {
    expanded,
    setExpanded,
    toggleExpanded,
    scrollRef,
    onScroll,
    resetScroll,
  };
}
