import { FormEvent, useMemo, useState } from 'react';
import {
  Check,
  FileSpreadsheet,
  Loader2,
  MapPin,
  Plus,
  Search,
  Sparkles,
  UserPlus,
  X,
} from 'lucide-react';
import { Project, Scientist } from '../types';

interface AddScientistsModalProps {
  project: Project;
  existingIds: Set<string>;
  directory: Scientist[];
  shortlistedCount: number;
  onClose: () => void;
  onAddScientists: (scientists: Scientist[], source: 'ai-expansion' | 'manual') => void;
}

const AI_EXPANSION_RECIPES = [
  {
    id: 'coauthors',
    label: 'Co-authors of my shortlisted scientists',
    prompt:
      'Find frequent first- and co-author lab peers who published alongside our shortlisted scientists.',
    matchIds: ['exp-01', 'exp-03', 'exp-06'],
  },
  {
    id: 'europe',
    label: 'Expand to European groups (Max Planck, Oxford, Basel)',
    prompt:
      'Discover senior scientists & group leaders in Europe working on extrahepatic mRNA or non-PEGylated LNP systems.',
    matchIds: ['exp-02', 'exp-05', 'exp-06'],
  },
  {
    id: 'adjacent',
    label: 'Adjacent modalities (polymer & exosome hybrids)',
    prompt:
      'Broaden beyond standard ionizable LNPs to polysarcosine, polymer-lipid, and exosome-LNP hybrid delivery.',
    matchIds: ['exp-02', 'exp-05', 'exp-04'],
  },
  {
    id: 'rising',
    label: '2026 graduating PhDs from top delivery labs',
    prompt:
      'Surface top graduating PhD candidates (MIT, UPenn, Stanford) with Nature/Science-family first-author papers.',
    matchIds: ['exp-04', 'exp-01'],
  },
];

export function AddScientistsModal({
  project,
  existingIds,
  directory,
  shortlistedCount,
  onClose,
  onAddScientists,
}: AddScientistsModalProps) {
  const [tab, setTab] = useState<'ai' | 'manual'>('ai');
  const [aiPrompt, setAiPrompt] = useState('');
  const [isSearchingAi, setIsSearchingAi] = useState(false);
  const [aiResults, setAiResults] = useState<Scientist[] | null>(null);
  const [selectedAiIds, setSelectedAiIds] = useState<Set<string>>(new Set());

  // Manual tab state
  const [manualQuery, setManualQuery] = useState('');
  const [bulkMode, setBulkMode] = useState(false);
  const [bulkInput, setBulkInput] = useState('');
  const [selectedManualIds, setSelectedManualIds] = useState<Set<string>>(new Set());

  const availableDirectory = useMemo(
    () => directory.filter((s) => !existingIds.has(s.id)),
    [directory, existingIds]
  );

  const runAiExpansion = (queryText: string, preferredIds?: string[]) => {
    const trimmed = queryText.trim();
    if (!trimmed || isSearchingAi) return;
    setIsSearchingAi(true);
    setAiPrompt(trimmed);

    window.setTimeout(() => {
      let candidates: Scientist[];
      if (preferredIds) {
        candidates = availableDirectory.filter((s) => preferredIds.includes(s.id));
      } else {
        const lower = trimmed.toLowerCase();
        candidates = availableDirectory.filter((s) => {
          const hay = [
            s.name,
            s.institution,
            s.location,
            s.evidenceSummary,
            ...s.matchedMethods,
            ...s.secondaryTags,
          ]
            .join(' ')
            .toLowerCase();
          return lower
            .split(/\s+/)
            .some((tok) => tok.length > 3 && hay.includes(tok));
        });
      }

      if (candidates.length === 0) {
        candidates = availableDirectory.slice(0, 4);
      }

      setAiResults(candidates);
      setSelectedAiIds(new Set(candidates.map((c) => c.id)));
      setIsSearchingAi(false);
    }, 450);
  };

  const handleAiFormSubmit = (e: FormEvent) => {
    e.preventDefault();
    runAiExpansion(aiPrompt);
  };

  const manualMatches = useMemo(() => {
    const q = manualQuery.trim().toLowerCase();
    if (!q) return availableDirectory;
    return availableDirectory.filter((s) => {
      const hay = [
        s.name,
        s.orcidId,
        s.institution,
        s.location,
        ...s.publications.map((p) => `${p.doi} ${p.title}`),
      ]
        .join(' ')
        .toLowerCase();
      return hay.includes(q);
    });
  }, [availableDirectory, manualQuery]);

  const toggleAiSelection = (id: string) => {
    setSelectedAiIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const toggleManualSelection = (id: string) => {
    setSelectedManualIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const handleCommitAi = () => {
    if (!aiResults) return;
    const chosen = aiResults.filter((s) => selectedAiIds.has(s.id));
    if (chosen.length === 0) return;
    onAddScientists(chosen, 'ai-expansion');
    onClose();
  };

  const handleCommitManual = () => {
    if (bulkMode) {
      const lines = bulkInput
        .split('\n')
        .map((l) => l.trim())
        .filter(Boolean);
      if (lines.length === 0) return;
      const matchedFromDir = availableDirectory.filter((s) =>
        lines.some(
          (line) =>
            s.name.toLowerCase().includes(line.toLowerCase()) ||
            s.orcidId.includes(line) ||
            s.publications.some((p) => p.doi.includes(line))
        )
      );
      const chosen =
        matchedFromDir.length > 0 ? matchedFromDir : availableDirectory.slice(0, Math.min(2, lines.length));
      if (chosen.length > 0) {
        onAddScientists(chosen, 'manual');
        onClose();
      }
      return;
    }

    const chosen = availableDirectory.filter((s) => selectedManualIds.has(s.id));
    if (chosen.length === 0) return;
    onAddScientists(chosen, 'manual');
    onClose();
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-gray-900/45 backdrop-blur-[2px]"
      role="dialog"
      aria-modal="true"
      aria-labelledby="add-scientists-title"
      data-testid="add-scientists-modal"
      onClick={onClose}
    >
      <div
        className="w-full max-w-2xl bg-white rounded-2xl border border-gray-200 shadow-popover overflow-hidden flex flex-col max-h-[86vh] animate-menu-in"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Contextual Header Anchoring the User Inside Their Project */}
        <div className="px-6 pt-5 pb-4 border-b border-gray-200 flex items-start justify-between gap-4">
          <div className="min-w-0">
            <div className="inline-flex items-center gap-1.5 text-[11px] font-medium text-primary-700 bg-primary-50 border border-primary-200 px-2 py-0.5 rounded-full">
              <UserPlus className="w-3 h-3" />
              Adding to active project
            </div>
            <h2
              id="add-scientists-title"
              className="mt-1.5 text-base font-semibold text-gray-900 truncate"
            >
              Add Scientists · {project.title}
            </h2>
            <p className="text-xs text-gray-500 mt-0.5">
              Expand your current list of {existingIds.size} scientists with AI discovery or manual ORCID / DOI lookup without losing your place.
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close modal"
            className="p-1.5 rounded-lg text-gray-400 hover:text-gray-700 hover:bg-gray-100 transition-colors shrink-0"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        {/* Mode Switcher Tabs: AI Expansion vs Manual Lookup */}
        <div className="px-6 bg-gray-50/70 border-b border-gray-200 flex items-center gap-1">
          <button
            type="button"
            onClick={() => setTab('ai')}
            className={`inline-flex items-center gap-1.5 px-3.5 py-2.5 text-xs font-semibold border-b-2 transition-colors ${
              tab === 'ai'
                ? 'border-primary-500 text-primary-700'
                : 'border-transparent text-gray-600 hover:text-gray-900'
            }`}
          >
            <Sparkles className="w-3.5 h-3.5" />
            Expand with AI
          </button>
          <button
            type="button"
            onClick={() => setTab('manual')}
            className={`inline-flex items-center gap-1.5 px-3.5 py-2.5 text-xs font-semibold border-b-2 transition-colors ${
              tab === 'manual'
                ? 'border-primary-500 text-primary-700'
                : 'border-transparent text-gray-600 hover:text-gray-900'
            }`}
          >
            <Search className="w-3.5 h-3.5" />
            Add Manually (Name · ORCID · DOI)
          </button>
        </div>

        {/* Modal Body */}
        <div className="flex-1 overflow-y-auto scrollbar-thin p-6 space-y-4">
          {tab === 'ai' ? (
            <>
              <form onSubmit={handleAiFormSubmit} className="space-y-2.5">
                <div className="rounded-xl border border-gray-300 focus-within:border-primary-500 focus-within:ring-2 focus-within:ring-primary-500/20 bg-white overflow-hidden transition-all">
                  <textarea
                    rows={2}
                    value={aiPrompt}
                    onChange={(e) => setAiPrompt(e.target.value)}
                    placeholder="Describe who else you want to add (e.g., co-authors of shortlisted candidates, European polymer-lipid groups, 2026 graduating PhDs)..."
                    className="w-full px-3.5 pt-3 pb-1.5 text-sm text-gray-900 placeholder:text-gray-400 resize-none focus:outline-none"
                  />
                  <div className="px-3 py-2 bg-gray-50 border-t border-gray-100 flex items-center justify-between gap-2">
                    <span className="text-[11px] text-gray-500">
                      Automatically deduplicates against your {existingIds.size} existing scientists
                    </span>
                    <button
                      type="submit"
                      disabled={!aiPrompt.trim() || isSearchingAi}
                      className="inline-flex items-center gap-1.5 h-8 px-3 rounded-lg bg-primary-500 hover:bg-primary-600 disabled:opacity-50 text-white text-xs font-medium transition-colors"
                    >
                      {isSearchingAi ? (
                        <>
                          <Loader2 className="w-3.5 h-3.5 animate-spin" />
                          Searching…
                        </>
                      ) : (
                        <>
                          <Sparkles className="w-3.5 h-3.5" />
                          Preview Candidates
                        </>
                      )}
                    </button>
                  </div>
                </div>
              </form>

              {/* Smart Expansion Recipes */}
              <div>
                <p className="text-[11px] font-semibold uppercase tracking-wider text-gray-500 mb-2">
                  Smart Expansion Strategies
                </p>
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                  {AI_EXPANSION_RECIPES.map((recipe) => (
                    <button
                      key={recipe.id}
                      type="button"
                      onClick={() => runAiExpansion(recipe.prompt, recipe.matchIds)}
                      className="text-left p-2.5 rounded-xl border border-gray-200 hover:border-primary-300 hover:bg-primary-50/40 transition-all group"
                    >
                      <p className="text-xs font-semibold text-gray-900 group-hover:text-primary-700">
                        {recipe.id === 'coauthors'
                          ? `Co-authors of my ${shortlistedCount} shortlisted scientists`
                          : recipe.label}
                      </p>
                      <p className="text-[11px] text-gray-500 mt-0.5 line-clamp-1">
                        {recipe.prompt}
                      </p>
                    </button>
                  ))}
                </div>
              </div>

              {/* AI Preview Results */}
              {aiResults && (
                <div className="pt-2 space-y-2.5 animate-fade-up">
                  <div className="flex items-center justify-between">
                    <p className="text-xs font-semibold text-gray-900">
                      {aiResults.length} new scientists discovered · Not in project yet
                    </p>
                    <button
                      type="button"
                      onClick={() => {
                        if (selectedAiIds.size === aiResults.length) {
                          setSelectedAiIds(new Set());
                        } else {
                          setSelectedAiIds(new Set(aiResults.map((c) => c.id)));
                        }
                      }}
                      className="text-xs font-medium text-primary-600 hover:text-primary-700"
                    >
                      {selectedAiIds.size === aiResults.length ? 'Deselect all' : 'Select all'}
                    </button>
                  </div>

                  <div className="space-y-2">
                    {aiResults.map((sci) => {
                      const checked = selectedAiIds.has(sci.id);
                      return (
                        <label
                          key={sci.id}
                          className={`flex items-start gap-3 p-3 rounded-xl border cursor-pointer transition-all ${
                            checked
                              ? 'border-primary-300 bg-primary-50/40'
                              : 'border-gray-200 hover:border-gray-300 bg-white'
                          }`}
                        >
                          <input
                            type="checkbox"
                            checked={checked}
                            onChange={() => toggleAiSelection(sci.id)}
                            className="mt-1 w-4 h-4 rounded border-gray-300 text-primary-500 focus:ring-primary-500"
                          />
                          <div className="min-w-0 flex-1">
                            <div className="flex items-center justify-between gap-2">
                              <span className="text-sm font-semibold text-gray-900 truncate">
                                {sci.name}, {sci.credentials}
                              </span>
                              <span className="text-[11px] font-mono font-semibold text-primary-700 bg-primary-50 border border-primary-200 px-2 py-0.5 rounded-full shrink-0">
                                {sci.matchScore}% match
                              </span>
                            </div>
                            <p className="text-xs text-gray-600 mt-0.5">
                              {sci.currentRole} · {sci.institution}
                            </p>
                            <p className="text-xs text-gray-500 mt-1 line-clamp-2 leading-relaxed">
                              {sci.evidenceSummary}
                            </p>
                          </div>
                        </label>
                      );
                    })}
                  </div>
                </div>
              )}
            </>
          ) : (
            /* MANUAL ADD TAB */
            <>
              <div className="flex items-center justify-between gap-2">
                <div className="relative flex-1">
                  <Search className="w-4 h-4 text-gray-400 absolute left-3 top-1/2 -translate-y-1/2" />
                  <input
                    type="text"
                    value={manualQuery}
                    onChange={(e) => {
                      setBulkMode(false);
                      setManualQuery(e.target.value);
                    }}
                    placeholder="Search by name, ORCID (0000-0002-...), institution, or paper DOI (10.1038/...)..."
                    className="w-full h-9 pl-9 pr-3 text-xs bg-white border border-gray-300 rounded-lg text-gray-900 placeholder:text-gray-400 focus:outline-none focus:border-primary-500 focus:ring-2 focus:ring-primary-500/20"
                  />
                </div>
                <button
                  type="button"
                  onClick={() => setBulkMode((prev) => !prev)}
                  className={`inline-flex items-center gap-1.5 h-9 px-3 rounded-lg text-xs font-medium border shrink-0 transition-colors ${
                    bulkMode
                      ? 'bg-primary-50 text-primary-700 border-primary-300'
                      : 'bg-white text-gray-700 border-gray-300 hover:bg-gray-50'
                  }`}
                >
                  <FileSpreadsheet className="w-3.5 h-3.5" />
                  Bulk Paste
                </button>
              </div>

              {bulkMode ? (
                <div className="space-y-2">
                  <label className="block text-xs font-medium text-gray-700">
                    Paste ORCID iDs, paper DOIs, or scientist names (one per line)
                  </label>
                  <textarea
                    rows={5}
                    value={bulkInput}
                    onChange={(e) => setBulkInput(e.target.value)}
                    placeholder={`0000-0002-6044-9123\n10.1038/s41563-025-02119-0\nDr. Nadia Benali`}
                    className="w-full p-3 text-xs font-mono bg-gray-50 border border-gray-300 rounded-xl text-gray-900 placeholder:text-gray-400 focus:bg-white focus:outline-none focus:border-primary-500"
                  />
                  <p className="text-[11px] text-gray-500">
                    We resolve each ORCID or DOI to verified first/senior authors and enrich their ResearchHub publication metrics.
                  </p>
                </div>
              ) : (
                <div className="space-y-2">
                  {availableDirectory.length === 0 ? (
                    <div className="p-6 text-center rounded-xl border border-dashed border-gray-300 text-xs text-gray-500">
                      All directory scientists have already been added to this project.
                    </div>
                  ) : manualMatches.length === 0 ? (
                    <div className="p-6 text-center rounded-xl border border-dashed border-gray-300 text-xs text-gray-500">
                      No direct matches for “{manualQuery}”. Try an ORCID prefix like{' '}
                      <span className="font-mono text-gray-700">0000-0002</span> or a last name like{' '}
                      <span className="font-medium text-gray-700">Benali</span> or{' '}
                      <span className="font-medium text-gray-700">Ferretti</span>.
                    </div>
                  ) : (
                    manualMatches.map((sci) => {
                      const picked = selectedManualIds.has(sci.id);
                      return (
                        <div
                          key={sci.id}
                          className={`p-3 rounded-xl border flex items-center justify-between gap-3 transition-colors ${
                            picked
                              ? 'border-primary-300 bg-primary-50/40'
                              : 'border-gray-200 bg-white hover:border-gray-300'
                          }`}
                        >
                          <div className="flex items-center gap-3 min-w-0">
                            <div
                              className={`w-9 h-9 rounded-full flex items-center justify-center text-xs font-semibold shrink-0 ${sci.avatarTone}`}
                            >
                              {sci.initials}
                            </div>
                            <div className="min-w-0">
                              <p className="text-sm font-semibold text-gray-900 truncate">
                                {sci.name}, {sci.credentials}
                              </p>
                              <p className="text-xs text-gray-600 truncate">
                                {sci.currentRole} · {sci.institution}
                              </p>
                              <p className="text-[11px] text-gray-500 flex items-center gap-2 mt-0.5">
                                <span className="inline-flex items-center gap-0.5">
                                  <MapPin className="w-3 h-3 text-gray-400" />
                                  {sci.location}
                                </span>
                                <span className="text-gray-300">·</span>
                                <span className="font-mono text-orcid-600">ORCID {sci.orcidId}</span>
                              </p>
                            </div>
                          </div>

                          <button
                            type="button"
                            onClick={() => toggleManualSelection(sci.id)}
                            className={`inline-flex items-center gap-1 h-8 px-3 rounded-lg text-xs font-medium border shrink-0 transition-colors ${
                              picked
                                ? 'bg-primary-500 text-white border-primary-500'
                                : 'bg-white text-gray-700 border-gray-300 hover:bg-gray-50'
                            }`}
                          >
                            {picked ? (
                              <>
                                <Check className="w-3.5 h-3.5" />
                                Selected
                              </>
                            ) : (
                              <>
                                <Plus className="w-3.5 h-3.5" />
                                Select
                              </>
                            )}
                          </button>
                        </div>
                      );
                    })
                  )}
                </div>
              )}
            </>
          )}
        </div>

        {/* Sticky Modal Footer */}
        <div className="px-6 py-3.5 bg-gray-50 border-t border-gray-200 flex items-center justify-between gap-3">
          <button
            type="button"
            onClick={onClose}
            className="h-9 px-3.5 rounded-lg text-xs font-medium text-gray-700 bg-white border border-gray-300 hover:bg-gray-50 transition-colors"
          >
            Cancel
          </button>

          {tab === 'ai' ? (
            <button
              type="button"
              disabled={!aiResults || selectedAiIds.size === 0}
              onClick={handleCommitAi}
              className="inline-flex items-center gap-1.5 h-9 px-4 rounded-lg text-xs font-medium text-white bg-primary-500 hover:bg-primary-600 disabled:opacity-45 transition-colors"
            >
              <Plus className="w-3.5 h-3.5" />
              Add {selectedAiIds.size > 0 ? selectedAiIds.size : ''}{' '}
              {selectedAiIds.size === 1 ? 'Scientist' : 'Scientists'} to Project
            </button>
          ) : (
            <button
              type="button"
              disabled={bulkMode ? !bulkInput.trim() : selectedManualIds.size === 0}
              onClick={handleCommitManual}
              className="inline-flex items-center gap-1.5 h-9 px-4 rounded-lg text-xs font-medium text-white bg-primary-500 hover:bg-primary-600 disabled:opacity-45 transition-colors"
            >
              <Plus className="w-3.5 h-3.5" />
              {bulkMode
                ? 'Import Pasted Scientists'
                : `Add ${selectedManualIds.size > 0 ? selectedManualIds.size : ''} Selected`}
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
