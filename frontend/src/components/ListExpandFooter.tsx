import React from 'react';
import { ChevronDown } from 'lucide-react';

export const SCROLLABLE_LIST_CLASSES =
  'overflow-y-auto [scrollbar-width:thin] [scrollbar-color:rgba(148,163,184,0.45)_transparent] [&::-webkit-scrollbar]:w-1.5 [&::-webkit-scrollbar-track]:bg-transparent [&::-webkit-scrollbar-thumb]:rounded-full [&::-webkit-scrollbar-thumb]:bg-slate-300/70 dark:[&::-webkit-scrollbar-thumb]:bg-white/15';

interface ListExpandFooterProps {
  expanded: boolean;
  totalCount: number;
  onToggle: () => void;
  className?: string;
}

export const ListExpandFooter: React.FC<ListExpandFooterProps> = ({
  expanded,
  totalCount,
  onToggle,
  className = 'mt-2 pt-2',
}) => (
  <div
    className={`border-t border-slate-200/70 dark:border-white/[0.06] flex justify-center ${className}`}
  >
    <button
      type="button"
      onClick={onToggle}
      aria-expanded={expanded}
      className="inline-flex items-center gap-1 rounded-full px-3 py-1 text-xs font-medium text-slate-600 dark:text-[#94A3B8] hover:text-[#6366F1] dark:hover:text-[#A5B4FC] hover:bg-slate-100 dark:hover:bg-white/[0.06] transition-colors cursor-pointer"
    >
      <span>{expanded ? 'Réduire' : `Tout afficher (${totalCount})`}</span>
      <ChevronDown
        className={`w-3.5 h-3.5 transition-transform duration-200 ${
          expanded ? 'rotate-180' : ''
        }`}
      />
    </button>
  </div>
);
