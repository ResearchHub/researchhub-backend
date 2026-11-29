import { FormEvent, useEffect, useRef, useState } from 'react';
import {
  ChevronDown,
  ChevronRight,
  Loader2,
  Plus,
  RotateCcw,
  Sparkles,
  X,
} from 'lucide-react';
import { FilterCategory, FilterMode, SearchFilter } from '../types';
import {
  AI_FILTER_SUGGESTIONS,
  FILTER_CATEGORY_META,
  parseNaturalLanguageToFilters,
} from '../utils/aiFilterParser';

interface FilterSidebarProps {
  filters: SearchFilter[];
  onAddFilters: (newFilters: SearchFilter[]) => void;
  onRemoveFilter: (filterId: string) => void;
  onCycleFilterMode: (filterId: string) => void;
  onResetFilters: () => void;
  aiFocusTrigger?: number;
}

const ORDERED_CATEGORIES: FilterCategory[] = [
  'research_area',
  'methods',
  'career_stage',
  'impact',
  'location',
  'institutions',
  'funding',
];

export function FilterSidebar({
  filters,
  onAddFilters,
  onRemoveFilter,
  onCycleFilterMode,
  onResetFilters,
  aiFocusTrigger,
}: FilterSidebarProps) {
  const [aiComposerOpen, setAiComposerOpen] = useState(false);
  const [aiInput, setAiInput] = useState('');
  const [isParsing, setIsParsing] = useState(false);
  const [lastFeedback, setLastFeedback] = useState<string | null>(null);
  const [collapsedSections, setCollapsedSections] = useState<Record<string, boolean>>({});
  const inputRef = useRef<HTMLTextAreaElement>(null);

  useEffect(() => {
    if (aiFocusTrigger && aiFocusTrigger > 0) {
      setAiComposerOpen(true);
      window.setTimeout(() => inputRef.current?.focus(), 40);
    }
  }, [aiFocusTrigger]);

  const applyAiInstruction = (instruction: string) => {
    const trimmed = instruction.trim();
    if (!trimmed || isParsing) return;
    setIsParsing(true);
    setLastFeedback(null);

    window.setTimeout(() => {
      const { filters: parsed, summary } = parseNaturalLanguageToFilters(trimmed);
      onAddFilters(parsed);
      setAiInput('');
      setIsParsing(false);
      setLastFeedback(summary);
      window.setTimeout(() => setLastFeedback(null), 4500);
    }, 380);
  };

  const handleSubmit = (e: FormEvent) => {
    e.preventDefault();
    applyAiInstruction(aiInput);
  };

  const toggleSection = (cat: FilterCategory) => {
    setCollapsedSections((prev) => ({ ...prev, [cat]: !prev[cat] }));
  };

  const modeBadgeStyles = (mode: FilterMode) => {
    switch (mode) {
      case 'must':
        return {
          chip: 'bg-primary-50 border-primary-200 text-primary-900',
          pill: 'bg-primary-500 text-white',
          label: 'Must',
          title: 'Must-have criterion — click to switch to Preferred',
        };
      case 'preferred':
        return {
          chip: 'bg-white border-gray-200 text-gray-800',
          pill: 'bg-gray-200 text-gray-700',
          label: 'Pref',
          title: 'Preferred criterion — click to switch to Exclude',
        };
      case 'exclude':
        return {
          chip: 'bg-red-50 border-red-200 text-red-900',
          pill: 'bg-red-600 text-white',
          label: 'Excl',
          title: 'Excluded criterion — click to switch to Must-have',
        };
    }
  };

  return (
    <aside
      aria-label="Search Filters"
      className="w-full lg:w-[292px] shrink-0 bg-white rounded-xl border border-gray-200 shadow-subtle overflow-hidden self-start lg:sticky lg:top-[72px]"
    >
      {/* Header */}
      <div className="px-4 py-3 border-b border-gray-200 flex items-center justify-between">
        <div className="flex items-center gap-2">
          <h2 className="text-sm font-semibold text-gray-900">Filters</h2>
          <span className="inline-flex items-center justify-center min-w-[20px] h-5 px-1.5 rounded-full text-[11px] font-mono font-semibold bg-primary-50 text-primary-700 border border-primary-200 tabular-nums">
            {filters.length}
          </span>
        </div>
        {filters.length > 0 && (
          <button
            type="button"
            onClick={onResetFilters}
            className="inline-flex items-center gap-1 text-xs font-medium text-gray-500 hover:text-gray-800 transition-colors"
          >
            <RotateCcw className="w-3 h-3" />
            Reset
          </button>
        )}
      </div>

      {/* Unified Top-Level AI Filter Composer (replaces manual per-section + buttons) */}
      <div className="p-3 bg-gray-50/70 border-b border-gray-200">
        {!aiComposerOpen ? (
          <button
            type="button"
            data-testid="open-ai-filter-btn"
            onClick={() => {
              setAiComposerOpen(true);
              window.setTimeout(() => inputRef.current?.focus(), 40);
            }}
            className="w-full flex items-center justify-between gap-2 px-3 py-2.5 rounded-lg bg-white border border-primary-200 hover:border-primary-400 hover:bg-primary-50/40 text-left shadow-subtle transition-all group"
          >
            <span className="flex items-center gap-2 min-w-0">
              <span className="w-5 h-5 rounded-md bg-primary-500 text-white flex items-center justify-center shrink-0">
                <Plus className="w-3.5 h-3.5" />
              </span>
              <span className="text-xs font-medium text-gray-800 group-hover:text-primary-800 truncate">
                Add or adjust filters with AI
              </span>
            </span>
            <kbd className="text-[10px] font-mono text-gray-400 bg-gray-100 px-1.5 py-0.5 rounded border border-gray-200 shrink-0">
              /
            </kbd>
          </button>
        ) : (
          <div className="rounded-lg bg-white border border-primary-300 ring-2 ring-primary-500/15 overflow-hidden animate-fade-up">
            <div className="px-3 pt-2.5 pb-1 flex items-center justify-between">
              <span className="inline-flex items-center gap-1.5 text-[11px] font-semibold text-primary-700">
                <Sparkles className="w-3.5 h-3.5 text-primary-500" />
                Describe any filter in plain words
              </span>
              <button
                type="button"
                onClick={() => setAiComposerOpen(false)}
                className="p-0.5 rounded text-gray-400 hover:text-gray-600"
                aria-label="Close AI filter input"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            </div>
            <form onSubmit={handleSubmit}>
              <textarea
                ref={inputRef}
                rows={2}
                value={aiInput}
                onChange={(e) => setAiInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && !e.shiftKey) {
                    e.preventDefault();
                    applyAiInstruction(aiInput);
                  } else if (e.key === 'Escape') {
                    setAiComposerOpen(false);
                  }
                }}
                placeholder="e.g., Must have Nature paper, exclude Big Pharma, only Boston or Basel..."
                className="w-full px-3 py-1.5 text-xs text-gray-900 placeholder:text-gray-400 resize-none focus:outline-none"
              />
              <div className="px-2.5 pb-2.5 flex items-center justify-between gap-2">
                <span className="text-[10px] text-gray-400">Auto-sorted into facets below</span>
                <button
                  type="submit"
                  disabled={!aiInput.trim() || isParsing}
                  className="inline-flex items-center gap-1 h-7 px-2.5 rounded-md bg-primary-500 hover:bg-primary-600 disabled:opacity-50 text-white text-xs font-medium transition-colors"
                >
                  {isParsing ? (
                    <>
                      <Loader2 className="w-3 h-3 animate-spin" />
                      Applying
                    </>
                  ) : (
                    'Apply'
                  )}
                </button>
              </div>
            </form>

            {/* Quick Natural-Language Suggestions */}
            <div className="px-2.5 py-2 bg-gray-50 border-t border-gray-100">
              <p className="text-[10px] font-medium text-gray-500 mb-1.5">Quick prompts</p>
              <div className="flex flex-wrap gap-1">
                {AI_FILTER_SUGGESTIONS.slice(0, 4).map((suggestion) => (
                  <button
                    key={suggestion}
                    type="button"
                    disabled={isParsing}
                    onClick={() => applyAiInstruction(suggestion)}
                    className="text-left px-2 py-1 rounded-md text-[11px] bg-white hover:bg-primary-50 hover:text-primary-700 hover:border-primary-200 text-gray-700 border border-gray-200 transition-colors leading-tight"
                  >
                    + {suggestion}
                  </button>
                ))}
              </div>
            </div>
          </div>
        )}

        {lastFeedback && (
          <div className="mt-2 px-2.5 py-1.5 rounded-md bg-primary-50 border border-primary-200 text-[11px] font-medium text-primary-800 flex items-center gap-1.5 animate-fade-up">
            <Sparkles className="w-3 h-3 text-primary-500 shrink-0" />
            <span>{lastFeedback}</span>
          </div>
        )}
      </div>

      {/* Structured Facets — Clean Read / Mode-Toggle / Remove */}
      <div className="divide-y divide-gray-100 max-h-[calc(100vh-250px)] overflow-y-auto scrollbar-thin">
        {ORDERED_CATEGORIES.map((category) => {
          const catFilters = filters.filter((f) => f.category === category);
          const isCollapsed = collapsedSections[category] ?? catFilters.length === 0;
          const meta = FILTER_CATEGORY_META[category];

          return (
            <div key={category} className="px-4 py-2.5">
              <button
                type="button"
                onClick={() => toggleSection(category)}
                className="w-full flex items-center justify-between text-left group"
              >
                <span className="flex items-center gap-1.5">
                  {isCollapsed ? (
                    <ChevronRight className="w-3.5 h-3.5 text-gray-400" />
                  ) : (
                    <ChevronDown className="w-3.5 h-3.5 text-gray-400" />
                  )}
                  <span
                    className={`text-xs font-semibold ${
                      catFilters.length > 0 ? 'text-gray-900' : 'text-gray-500'
                    }`}
                  >
                    {meta.label}
                  </span>
                </span>
                {catFilters.length > 0 && (
                  <span className="text-[11px] font-mono font-medium text-primary-600 tabular-nums">
                    {catFilters.length}
                  </span>
                )}
              </button>

              {!isCollapsed && (
                <div className="mt-2 space-y-1.5">
                  {catFilters.length === 0 ? (
                    <button
                      type="button"
                      onClick={() => {
                        setAiComposerOpen(true);
                        setAiInput(`${meta.label}: `);
                        window.setTimeout(() => inputRef.current?.focus(), 40);
                      }}
                      className="text-[11px] text-gray-400 hover:text-primary-600 transition-colors"
                    >
                      None active · Click to ask AI for {meta.shortLabel.toLowerCase()}
                    </button>
                  ) : (
                    catFilters.map((filter) => {
                      const style = modeBadgeStyles(filter.mode);
                      return (
                        <div
                          key={filter.id}
                          className={`flex items-center justify-between gap-1.5 pl-1.5 pr-1.5 py-1 rounded-lg border text-xs transition-colors ${style.chip}`}
                        >
                          <div className="flex items-center gap-1.5 min-w-0">
                            <button
                              type="button"
                              onClick={() => onCycleFilterMode(filter.id)}
                              title={style.title}
                              className={`px-1.5 py-0.5 rounded text-[9px] font-semibold uppercase tracking-wide shrink-0 transition-opacity hover:opacity-85 ${style.pill}`}
                            >
                              {style.label}
                            </button>
                            <span className="truncate font-medium leading-tight">
                              {filter.label}
                            </span>
                          </div>
                          <button
                            type="button"
                            onClick={() => onRemoveFilter(filter.id)}
                            aria-label={`Remove filter ${filter.label}`}
                            className="p-0.5 rounded hover:bg-black/5 text-gray-400 hover:text-gray-700 shrink-0"
                          >
                            <X className="w-3 h-3" />
                          </button>
                        </div>
                      );
                    })
                  )}
                </div>
              )}
            </div>
          );
        })}
      </div>

      {/* Subtle Tip Footer */}
      <div className="px-4 py-2.5 bg-gray-50/70 border-t border-gray-100">
        <p className="text-[11px] text-gray-500 leading-relaxed">
          Click <span className="font-semibold text-primary-700">Must</span> /{' '}
          <span className="font-semibold text-gray-700">Pref</span> /{' '}
          <span className="font-semibold text-red-700">Excl</span> on any pill to tune priority.
        </p>
      </div>
    </aside>
  );
}
