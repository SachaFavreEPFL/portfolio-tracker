import React, { useEffect, useState } from 'react';
import { ArrowRight, Sparkles } from 'lucide-react';

export interface ActiveAiTask {
  id: string;
  label: string;
  startedAt: number | null;
  onOpen: () => void;
}

interface ActiveAiBannerProps {
  tasks: ActiveAiTask[];
}

function formatElapsed(startedAt: number | null, now: number): number {
  if (startedAt === null || !Number.isFinite(startedAt)) return 0;
  return Math.max(0, Math.floor((now - startedAt) / 1000));
}

export const ActiveAiBanner: React.FC<ActiveAiBannerProps> = ({ tasks }) => {
  const [now, setNow] = useState<number>(() => Date.now());

  useEffect(() => {
    if (tasks.length === 0) return;
    setNow(Date.now());
    const timer = window.setInterval(() => {
      setNow(Date.now());
    }, 1000);
    return () => {
      window.clearInterval(timer);
    };
  }, [tasks.length]);

  if (tasks.length === 0) return null;

  return (
    <div
      role="status"
      aria-live="polite"
      className="mb-4 rounded-xl bg-[#6366F1]/[0.08] dark:bg-[#6366F1]/[0.14] border border-[#6366F1]/25 px-3.5 py-2.5 flex flex-wrap items-center gap-2"
    >
      {tasks.map((task) => {
        const elapsed = formatElapsed(task.startedAt, now);
        return (
          <button
            key={task.id}
            type="button"
            onClick={task.onOpen}
            className="inline-flex items-center gap-2 rounded-lg bg-white/80 dark:bg-[#131A26]/90 hover:bg-white dark:hover:bg-[#131A26] border border-[#6366F1]/20 px-3 py-1.5 text-xs font-medium text-slate-800 dark:text-[#F8FAFC] transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-[#6366F1]"
          >
            <Sparkles className="w-3.5 h-3.5 text-[#6366F1] animate-pulse shrink-0" />
            <span>{task.label}</span>
            {task.startedAt !== null && (
              <span
                aria-hidden="true"
                className="text-[#6366F1] tabular-nums font-semibold"
              >
                · {elapsed}&nbsp;s
              </span>
            )}
            <span className="inline-flex items-center gap-0.5 text-[#4F46E5] dark:text-[#A5B4FC] font-semibold">
              Voir
              <ArrowRight className="w-3 h-3" />
            </span>
          </button>
        );
      })}
    </div>
  );
};
