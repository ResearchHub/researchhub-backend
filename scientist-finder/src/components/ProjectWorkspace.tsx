import { useEffect, useMemo, useRef, useState } from 'react';
import {
  ArrowLeft,
  ArrowUpDown,
  BookmarkCheck,
  ChevronRight,
  EyeOff,
  LayoutList,
  Loader2,
  Plus,
  Rows3,
  Share2,
  UserPlus,
} from 'lucide-react';
import {
  CoAuthorNode,
  Project,
  ProjectTab,
  Scientist,
  SearchFilter,
  SortOption,
  TeamNote,
} from '../types';
import { CandidateCard } from './CandidateCard';
import { FilterSidebar } from './FilterSidebar';
import { SidePeekDossier } from './SidePeekDossier';

interface ProjectWorkspaceProps {
  project: Project;
  projectScientists: Scientist[];
  onBackHome: () => void;
  onOpenAddScientists: () => void;
  onOpenShareModal: () => void;
  onAddFilters: (newFilters: SearchFilter[]) => void;
  onRemoveFilter: (filterId: string) => void;
  onCycleFilterMode: (filterId: string) => void;
  onResetFilters: () => void;
  onToggleShortlist: (scientistId: string) => void;
  onToggleHide: (scientistId: string) => void;
  onBulkStatus: (scientistIds: string[], status: 'shortlisted' | 'hidden') => void;
  onAddNote: (scientistId: string, note: Omit<TeamNote, 'id'>) => void;
  onAddCoAuthorToProject: (coAuthor: CoAuthorNode) => void;
}

const INITIAL_BATCH_SIZE = 7;
const LOAD_MORE_BATCH_SIZE = 6;

export function ProjectWorkspace({
  project,
  projectScientists,
  onBackHome,
  onOpenAddScientists,
  onOpenShareModal,
  onAddFilters,
  onRemoveFilter,
  onCycleFilterMode,
  onResetFilters,
  onToggleShortlist,
  onToggleHide,
  onBulkStatus,
  onAddNote,
  onAddCoAuthorToProject,
}: ProjectWorkspaceProps) {
  const [activeTab, setActiveTab] = useState<ProjectTab>('all');
  const [sortBy, setSortBy] = useState<SortOption>('match_score');
  const [globalCompact, setGlobalCompact] = useState(false);
  const [individualCollapseOverrides, setIndividualCollapseOverrides] = useState<
    Record<string, boolean>
  >({});
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  const [activePeekId, setActivePeekId] = useState<string | null>(null);
  const [visibleCount, setVisibleCount] = useState(INITIAL_BATCH_SIZE);
  const [isLoadingMore, setIsLoadingMore] = useState(false);
  const [aiFocusTrigger, setAiFocusTrigger] = useState(0);

  const sentinelRef = useRef<HTMLDivElement>(null);

  // Reset per-project view state when switching projects
  useEffect(() => {
    setActiveTab('all');
    setSelectedIds(new Set());
    setActivePeekId(null);
    setVisibleCount(INITIAL_BATCH_SIZE);
    setIndividualCollapseOverrides({});
  }, [project.id]);

  // Apply active filters (live responsive filtering/scoring) + pipeline tab + sort
  const filteredAndSorted = useMemo(() => {
    const excludeFilters = project.filters.filter((f) => f.mode === 'exclude');
    const mustFilters = project.filters.filter((f) => f.mode === 'must');

    const matchesFilters = (sci: Scientist) => {
      const haystack = [
        sci.name,
        sci.currentRole,
        sci.institution,
        sci.labName ?? '',
        sci.location,
        sci.careerStage,
        sci.evidenceSummary,
        ...sci.matchedMethods,
        ...sci.secondaryTags,
        ...sci.publications.map((p) => `${p.journal} ${p.title} ${p.authorRole}`),
      ]
        .join(' ')
        .toLowerCase();

      for (const ex of excludeFilters) {
        if (
          ex.label.toLowerCase().includes('big pharma') &&
          /(astrazeneca|biontech|pfizer|novartis|roche|merck)/i.test(sci.institution)
        ) {
          return false;
        }
        const exToken = ex.label.toLowerCase().split(' ')[0];
        if (exToken.length > 4 && haystack.includes(exToken)) {
          return false;
        }
      }

      // Apply strict AI-added must filters gently when explicitly added via AI composer
      for (const must of mustFilters.filter((f) => f.addedByAi)) {
        const lbl = must.label.toLowerCase();
        if (lbl.includes('nature') || lbl.includes('science')) {
          const hasTopJournal = sci.publications.some((p) =>
            /(nature|science|cell)/i.test(p.journal)
          );
          if (!hasTopJournal) return false;
        }
        if (lbl.includes('boston') && !lbl.includes('basel')) {
          if (!/(boston|cambridge|somerville|watertown)/i.test(sci.location)) return false;
        }
        if (lbl.includes('boston') && lbl.includes('basel')) {
          if (!/(boston|cambridge|somerville|watertown|basel)/i.test(sci.location)) return false;
        }
        if (lbl.includes('patent')) {
          if (sci.patentsCount < 1) return false;
        }
        if (lbl.includes('h-index')) {
          const m = lbl.match(/(\d+)/);
          const minH = m ? Number(m[1]) : 18;
          if (sci.hIndex < minH) return false;
        }
      }

      return true;
    };

    const byFilter = projectScientists.filter(matchesFilters);

    const byTab = byFilter.filter((sci) => {
      if (activeTab === 'all') return sci.status !== 'hidden';
      if (activeTab === 'shortlisted') return sci.status === 'shortlisted';
      if (activeTab === 'unreviewed') return sci.status === 'unreviewed';
      return sci.status === 'hidden';
    });

    return [...byTab].sort((a, b) => {
      // Newly added scientists float to top so user immediately sees their addition
      if (a.justAdded && !b.justAdded) return -1;
      if (!a.justAdded && b.justAdded) return 1;

      switch (sortBy) {
        case 'citation_velocity':
          return b.citationVelocity - a.citationVelocity;
        case 'h_index':
          return b.hIndex - a.hIndex;
        case 'recent_pubs':
          return (b.publications[0]?.year ?? 0) - (a.publications[0]?.year ?? 0);
        case 'patents_grants':
          return b.patentsCount - a.patentsCount;
        case 'match_score':
        default:
          return b.matchScore - a.matchScore;
      }
    });
  }, [projectScientists, project.filters, activeTab, sortBy]);

  // Tab badge counts
  const counts = useMemo(() => {
    const visibleAll = projectScientists.filter((s) => s.status !== 'hidden').length;
    const shortlisted = projectScientists.filter((s) => s.status === 'shortlisted').length;
    const unreviewed = projectScientists.filter((s) => s.status === 'unreviewed').length;
    const hidden = projectScientists.filter((s) => s.status === 'hidden').length;
    return { all: visibleAll, shortlisted, unreviewed, hidden };
  }, [projectScientists]);

  const displayedScientists = filteredAndSorted.slice(0, visibleCount);
  const hasMore = visibleCount < filteredAndSorted.length;

  // Real IntersectionObserver Infinite Scroll (zero pagination buttons!)
  useEffect(() => {
    const node = sentinelRef.current;
    if (!node || !hasMore) return;

    const observer = new IntersectionObserver(
      (entries) => {
        if (entries[0]?.isIntersecting && !isLoadingMore) {
          setIsLoadingMore(true);
          window.setTimeout(() => {
            setVisibleCount((prev) =>
              Math.min(prev + LOAD_MORE_BATCH_SIZE, filteredAndSorted.length)
            );
            setIsLoadingMore(false);
          }, 320);
        }
      },
      { rootMargin: '220px' }
    );

    observer.observe(node);
    return () => observer.disconnect();
  }, [hasMore, isLoadingMore, filteredAndSorted.length]);

  // Keyboard shortcuts for LinkedIn Recruiter power-user ergonomics
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      const isTyping =
        target?.tagName === 'INPUT' ||
        target?.tagName === 'TEXTAREA' ||
        target?.isContentEditable;
      if (isTyping) return;

      if (e.key === '/') {
        e.preventDefault();
        setAiFocusTrigger((n) => n + 1);
      } else if (e.key === 'c' || e.key === 'C') {
        setGlobalCompact((prev) => !prev);
        setIndividualCollapseOverrides({});
      } else if (e.key === 'Escape' && activePeekId) {
        setActivePeekId(null);
      } else if ((e.key === 'j' || e.key === 'k') && activePeekId) {
        const idx = filteredAndSorted.findIndex((s) => s.id === activePeekId);
        if (idx !== -1) {
          const nextIdx = e.key === 'j' ? idx + 1 : idx - 1;
          if (filteredAndSorted[nextIdx]) {
            setActivePeekId(filteredAndSorted[nextIdx].id);
          }
        }
      } else if ((e.key === 's' || e.key === 'S') && activePeekId) {
        onToggleShortlist(activePeekId);
      }
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [activePeekId, filteredAndSorted, onToggleShortlist]);

  const activePeekIndex = filteredAndSorted.findIndex((s) => s.id === activePeekId);
  const activePeekScientist =
    activePeekIndex >= 0 ? filteredAndSorted[activePeekIndex] : null;

  const isCardCollapsed = (id: string) =>
    individualCollapseOverrides[id] !== undefined
      ? individualCollapseOverrides[id]
      : globalCompact;

  const toggleSingleCollapse = (id: string) => {
    setIndividualCollapseOverrides((prev) => ({
      ...prev,
      [id]: !isCardCollapsed(id),
    }));
  };

  const handleGlobalDensity = (compact: boolean) => {
    setGlobalCompact(compact);
    setIndividualCollapseOverrides({});
  };

  const toggleSelect = (id: string) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const allDisplayedSelected =
    displayedScientists.length > 0 &&
    displayedScientists.every((s) => selectedIds.has(s.id));

  const toggleSelectAll = () => {
    if (allDisplayedSelected) {
      setSelectedIds(new Set());
    } else {
      setSelectedIds(new Set(displayedScientists.map((s) => s.id)));
    }
  };

  const activeFilterLabels = project.filters.map((f) => f.label);

  return (
    <div className="min-h-[calc(100vh-56px)] flex flex-col">
      {/* Project Header Bar (LinkedIn Recruiter Project Chrome — ResearchHub Style) */}
      <div className="bg-white border-b border-gray-200">
        <div className="max-w-[1440px] mx-auto px-4 sm:px-6 pt-4">
          {/* Breadcrumb + Action Row */}
          <div className="flex flex-col md:flex-row md:items-center justify-between gap-3">
            <div className="min-w-0">
              <div className="flex items-center gap-1.5 text-xs text-gray-500">
                <button
                  type="button"
                  onClick={onBackHome}
                  className="inline-flex items-center gap-1 hover:text-gray-900 font-medium transition-colors"
                >
                  <ArrowLeft className="w-3.5 h-3.5" />
                  Projects
                </button>
                <ChevronRight className="w-3.5 h-3.5 text-gray-300" />
                <span className="font-medium text-gray-700">{project.clientName}</span>
                <span className="text-gray-300">·</span>
                <span className="text-gray-500">{project.clientStage}</span>
              </div>
              <h1 className="mt-1 text-lg sm:text-xl font-semibold tracking-tight text-gray-900 truncate">
                {project.title}
              </h1>
            </div>

            {/* Right: Collaborators + Share + "+ Add Scientists" CTA */}
            <div className="flex items-center gap-2.5 shrink-0 flex-wrap">
              <div className="flex items-center gap-2 pr-1">
                <div className="flex -space-x-1.5">
                  {project.collaborators.slice(0, 4).map((collab) => (
                    <div
                      key={collab.id}
                      title={`${collab.name} (${collab.organization} · ${collab.permission})`}
                      className={`w-7 h-7 rounded-full flex items-center justify-center text-[11px] font-semibold ring-2 ring-white ${collab.avatarBg}`}
                    >
                      {collab.initials}
                    </div>
                  ))}
                </div>
                <button
                  type="button"
                  onClick={onOpenShareModal}
                  data-testid="share-project-btn"
                  className="inline-flex items-center gap-1.5 h-8 px-3 rounded-lg text-xs font-medium text-gray-700 bg-white border border-gray-300 hover:bg-gray-50 transition-colors"
                >
                  <Share2 className="w-3.5 h-3.5 text-gray-500" />
                  Share
                </button>
              </div>

              <button
                type="button"
                onClick={onOpenAddScientists}
                data-testid="add-scientists-btn"
                className="inline-flex items-center gap-1.5 h-8 px-3.5 rounded-lg text-xs font-medium text-white bg-primary-500 hover:bg-primary-600 transition-colors shadow-subtle"
              >
                <Plus className="w-3.5 h-3.5" />
                Add Scientists
              </button>
            </div>
          </div>

          {/* Pipeline / Identification Stage Tabs */}
          <div className="mt-4 flex items-center gap-1 overflow-x-auto">
            {(
              [
                { id: 'all', label: 'All Results', count: counts.all },
                { id: 'shortlisted', label: 'Shortlisted', count: counts.shortlisted },
                { id: 'unreviewed', label: 'Unreviewed', count: counts.unreviewed },
                { id: 'hidden', label: 'Hidden', count: counts.hidden },
              ] as const
            ).map((tab) => {
              const active = activeTab === tab.id;
              return (
                <button
                  key={tab.id}
                  type="button"
                  onClick={() => {
                    setActiveTab(tab.id);
                    setVisibleCount(INITIAL_BATCH_SIZE);
                  }}
                  className={`inline-flex items-center gap-2 px-3.5 py-2.5 text-sm font-medium border-b-2 whitespace-nowrap transition-colors ${
                    active
                      ? 'border-primary-500 text-primary-600'
                      : 'border-transparent text-gray-600 hover:text-gray-900'
                  }`}
                >
                  {tab.label}
                  <span
                    className={`px-1.5 py-0.5 rounded-full text-[11px] font-mono tabular-nums ${
                      active
                        ? 'bg-primary-50 text-primary-700'
                        : 'bg-gray-100 text-gray-600'
                    }`}
                  >
                    {tab.count}
                  </span>
                </button>
              );
            })}
          </div>
        </div>
      </div>

      {/* Main 2-Column Recruiter Workspace (Filter Rail + Infinite-Scroll Candidate Feed) */}
      <div className="flex-1 max-w-[1440px] w-full mx-auto px-4 sm:px-6 py-5">
        <div className="flex flex-col lg:flex-row items-start gap-5">
          {/* Left Rail: Unified AI-First Filters */}
          <FilterSidebar
            filters={project.filters}
            onAddFilters={onAddFilters}
            onRemoveFilter={onRemoveFilter}
            onCycleFilterMode={onCycleFilterMode}
            onResetFilters={onResetFilters}
            aiFocusTrigger={aiFocusTrigger}
          />

          {/* Center Feed Column */}
          <section className="flex-1 min-w-0 w-full">
            {/* Sticky Feed Utility Bar: Select All, Bulk Actions, Collapse/Expand Toggle, Sort */}
            <div className="bg-white rounded-xl border border-gray-200 shadow-subtle px-4 py-2.5 mb-3.5 flex items-center justify-between gap-3 flex-wrap">
              <div className="flex items-center gap-3">
                <label className="inline-flex items-center gap-2 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={allDisplayedSelected}
                    onChange={toggleSelectAll}
                    className="w-4 h-4 rounded border-gray-300 text-primary-500 focus:ring-primary-500 cursor-pointer"
                  />
                  <span className="text-xs font-medium text-gray-700 tabular-nums">
                    Showing <span className="font-semibold text-gray-900">{displayedScientists.length}</span> of{' '}
                    <span className="font-semibold text-gray-900">{filteredAndSorted.length}</span> scientists
                  </span>
                </label>

                {selectedIds.size > 0 && (
                  <div className="flex items-center gap-1.5 pl-2 border-l border-gray-200">
                    <span className="text-xs font-semibold text-primary-700 mr-1">
                      {selectedIds.size} selected
                    </span>
                    <button
                      type="button"
                      onClick={() => {
                        onBulkStatus(Array.from(selectedIds), 'shortlisted');
                        setSelectedIds(new Set());
                      }}
                      className="inline-flex items-center gap-1 h-7 px-2.5 rounded-md text-xs font-medium bg-primary-50 text-primary-700 hover:bg-primary-100 border border-primary-200 transition-colors"
                    >
                      <BookmarkCheck className="w-3.5 h-3.5" />
                      Shortlist
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        onBulkStatus(Array.from(selectedIds), 'hidden');
                        setSelectedIds(new Set());
                      }}
                      className="inline-flex items-center gap-1 h-7 px-2.5 rounded-md text-xs font-medium bg-gray-100 text-gray-700 hover:bg-gray-200 transition-colors"
                    >
                      <EyeOff className="w-3.5 h-3.5" />
                      Hide
                    </button>
                  </div>
                )}
              </div>

              <div className="flex items-center gap-2.5">
                {/* Global Card Collapse / Expand Density Toggle */}
                <div
                  className="inline-flex items-center p-0.5 rounded-lg bg-gray-100 border border-gray-200"
                  role="group"
                  aria-label="Card density"
                >
                  <button
                    type="button"
                    data-testid="density-expanded-btn"
                    onClick={() => handleGlobalDensity(false)}
                    className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-md text-xs font-medium transition-colors ${
                      !globalCompact
                        ? 'bg-white text-gray-900 shadow-subtle'
                        : 'text-gray-600 hover:text-gray-900'
                    }`}
                  >
                    <LayoutList className="w-3.5 h-3.5" />
                    Expanded
                  </button>
                  <button
                    type="button"
                    data-testid="density-compact-btn"
                    onClick={() => handleGlobalDensity(true)}
                    className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-md text-xs font-medium transition-colors ${
                      globalCompact
                        ? 'bg-white text-gray-900 shadow-subtle'
                        : 'text-gray-600 hover:text-gray-900'
                    }`}
                  >
                    <Rows3 className="w-3.5 h-3.5" />
                    Collapsed
                  </button>
                </div>

                {/* Sort Selector */}
                <div className="relative inline-flex items-center">
                  <ArrowUpDown className="w-3.5 h-3.5 text-gray-400 absolute left-2.5 pointer-events-none" />
                  <select
                    aria-label="Sort scientists"
                    value={sortBy}
                    onChange={(e) => setSortBy(e.target.value as SortOption)}
                    className="h-8 pl-8 pr-7 rounded-lg border border-gray-200 bg-white text-xs font-medium text-gray-700 focus:outline-none focus:border-primary-500 focus:ring-1 focus:ring-primary-500 cursor-pointer"
                  >
                    <option value="match_score">Sort: AI Match Score</option>
                    <option value="citation_velocity">Sort: Citation Velocity (3y)</option>
                    <option value="h_index">Sort: h-index</option>
                    <option value="recent_pubs">Sort: Most Recent Paper</option>
                    <option value="patents_grants">Sort: Patents Filed</option>
                  </select>
                </div>
              </div>
            </div>

            {/* Candidate Cards List */}
            {displayedScientists.length === 0 ? (
              <div className="bg-white rounded-xl border border-gray-200 p-10 text-center">
                <p className="text-sm font-semibold text-gray-900">
                  No scientists match the current filters in this tab
                </p>
                <p className="mt-1 text-xs text-gray-500">
                  Relax a Must-have filter in the left rail or expand this project with additional scientists.
                </p>
                <div className="mt-4 flex items-center justify-center gap-2">
                  <button
                    type="button"
                    onClick={onResetFilters}
                    className="h-8 px-3 rounded-lg text-xs font-medium text-gray-700 bg-white border border-gray-300 hover:bg-gray-50"
                  >
                    Reset Filters
                  </button>
                  <button
                    type="button"
                    onClick={onOpenAddScientists}
                    className="inline-flex items-center gap-1.5 h-8 px-3 rounded-lg text-xs font-medium text-white bg-primary-500 hover:bg-primary-600"
                  >
                    <Plus className="w-3.5 h-3.5" />
                    Add Scientists
                  </button>
                </div>
              </div>
            ) : (
              <div className={globalCompact ? 'space-y-2' : 'space-y-3'}>
                {displayedScientists.map((scientist) => (
                  <CandidateCard
                    key={scientist.id}
                    scientist={scientist}
                    isCollapsed={isCardCollapsed(scientist.id)}
                    isSelected={selectedIds.has(scientist.id)}
                    isActivePeek={activePeekId === scientist.id}
                    activeFilterLabels={activeFilterLabels}
                    onToggleCollapse={() => toggleSingleCollapse(scientist.id)}
                    onToggleSelect={() => toggleSelect(scientist.id)}
                    onToggleShortlist={() => onToggleShortlist(scientist.id)}
                    onToggleHide={() => onToggleHide(scientist.id)}
                    onOpenDossier={() =>
                      setActivePeekId((prev) => (prev === scientist.id ? null : scientist.id))
                    }
                  />
                ))}
              </div>
            )}

            {/* Infinite Scroll Sentinel & End-of-Feed Expansion Prompt */}
            {filteredAndSorted.length > 0 && (
              <div ref={sentinelRef} className="mt-5 pb-10">
                {hasMore ? (
                  <div className="py-5 flex items-center justify-center gap-2 text-xs text-gray-500">
                    <Loader2 className="w-4 h-4 animate-spin text-primary-500" />
                    <span>
                      {isLoadingMore
                        ? 'Loading more scientists…'
                        : `Scroll to load ${filteredAndSorted.length - displayedScientists.length} more matching scientists`}
                    </span>
                  </div>
                ) : (
                  <div className="bg-white rounded-xl border border-dashed border-gray-300 px-5 py-5 flex flex-col sm:flex-row items-center justify-between gap-3">
                    <div className="text-center sm:text-left">
                      <p className="text-xs font-semibold text-gray-800">
                        You’ve reached the end of this list ({filteredAndSorted.length} scientists)
                      </p>
                      <p className="text-xs text-gray-500 mt-0.5">
                        Want broader coverage? Expand via co-author graphs, adjacent domains, or paste ORCID / DOI links.
                      </p>
                    </div>
                    <button
                      type="button"
                      onClick={onOpenAddScientists}
                      className="inline-flex items-center gap-1.5 h-8 px-3.5 rounded-lg text-xs font-medium text-primary-700 bg-primary-50 hover:bg-primary-100 border border-primary-200 shrink-0 transition-colors"
                    >
                      <UserPlus className="w-3.5 h-3.5" />
                      Add More Scientists
                    </button>
                  </div>
                )}
              </div>
            )}
          </section>
        </div>
      </div>

      {/* Differentiated Side Peek Scientific Dossier */}
      {activePeekScientist && (
        <SidePeekDossier
          scientist={activePeekScientist}
          clientName={project.clientName}
          currentIndex={activePeekIndex}
          totalCount={filteredAndSorted.length}
          onClose={() => setActivePeekId(null)}
          onNavigate={(dir) => {
            const nextIdx = dir === 'next' ? activePeekIndex + 1 : activePeekIndex - 1;
            if (filteredAndSorted[nextIdx]) {
              setActivePeekId(filteredAndSorted[nextIdx].id);
            }
          }}
          onToggleShortlist={() => onToggleShortlist(activePeekScientist.id)}
          onAddNote={onAddNote}
          onAddCoAuthorToProject={onAddCoAuthorToProject}
        />
      )}
    </div>
  );
}
