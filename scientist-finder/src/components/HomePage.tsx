import { FormEvent, useState } from 'react';
import {
  ArrowRight,
  Clock,
  Search,
  Share2,
  Sparkles,
  Users,
  BookmarkCheck,
  Loader2,
  Building,
} from 'lucide-react';
import { CURRENT_USER } from '../data/organization';
import { EXAMPLE_SEARCH_PROMPTS } from '../data/projects';
import { Project, Scientist } from '../types';

interface HomePageProps {
  projects: Project[];
  scientistsById: Record<string, Scientist>;
  onStartNewSearch: (prompt: string) => void;
  onOpenProject: (projectId: string) => void;
  onShareProject: (projectId: string) => void;
  autoFocusSearch?: boolean;
}

export function HomePage({
  projects,
  scientistsById,
  onStartNewSearch,
  onOpenProject,
  onShareProject,
  autoFocusSearch,
}: HomePageProps) {
  const [prompt, setPrompt] = useState('');
  const [isLaunching, setIsLaunching] = useState(false);
  const [projectFilter, setProjectFilter] = useState<'active' | 'shared' | 'archived'>('active');
  const [projectQuery, setProjectQuery] = useState('');

  const handleSubmit = (e: FormEvent) => {
    e.preventDefault();
    const trimmed = prompt.trim();
    if (!trimmed || isLaunching) return;
    setIsLaunching(true);
    window.setTimeout(() => {
      onStartNewSearch(trimmed);
      setIsLaunching(false);
    }, 450);
  };

  const filteredProjects = projects.filter((p) => {
    if (projectFilter === 'archived' && !p.archived) return false;
    if (projectFilter === 'active' && p.archived) return false;
    if (projectFilter === 'shared' && (!p.sharedWithMe || p.archived)) return false;
    if (projectQuery.trim()) {
      const q = projectQuery.toLowerCase();
      return (
        p.title.toLowerCase().includes(q) ||
        p.clientName.toLowerCase().includes(q) ||
        p.filters.some((f) => f.label.toLowerCase().includes(q))
      );
    }
    return true;
  });

  const activeCount = projects.filter((p) => !p.archived).length;
  const sharedCount = projects.filter((p) => p.sharedWithMe && !p.archived).length;

  return (
    <main className="max-w-[1160px] mx-auto px-4 sm:px-6 pt-8 pb-16">
      {/* AI-First Search Entry Hero */}
      <section className="bg-white rounded-2xl border border-gray-200 shadow-card p-6 sm:p-8">
        <div className="max-w-3xl mx-auto">
          <div className="flex items-center justify-between flex-wrap gap-2 mb-3">
            <div className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-primary-50 border border-primary-200 text-xs font-medium text-primary-700">
              <Sparkles className="w-3.5 h-3.5 text-primary-500" />
              AI Scientific Talent Search
            </div>
            <span className="text-xs text-gray-500">
              {CURRENT_USER.organization} · Indexed across 78M+ ORCID, PubMed & patent records
            </span>
          </div>

          <h1 className="text-2xl sm:text-[26px] font-semibold tracking-tight text-gray-900">
            Who are you recruiting next, {CURRENT_USER.name.split(' ')[0]}?
          </h1>
          <p className="mt-1.5 text-sm text-gray-600">
            Describe the research niche, wet-lab or computational methods, authorship signal, or career stage in plain language.
          </p>

          <form onSubmit={handleSubmit} className="mt-5">
            <div className="rounded-xl border border-gray-300 bg-white focus-within:border-primary-500 focus-within:ring-2 focus-within:ring-primary-500/20 transition-all overflow-hidden">
              <textarea
                rows={3}
                autoFocus={autoFocusSearch}
                value={prompt}
                onChange={(e) => setPrompt(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && !e.shiftKey) {
                    e.preventDefault();
                    handleSubmit(e);
                  }
                }}
                placeholder="e.g., Principal Scientist or senior postdoc leading extrahepatic mRNA LNP formulation (spleen or lung tropism), first-author papers since 2022, microfluidic scale-up, Boston or Basel..."
                className="w-full px-4 pt-3.5 pb-2 text-sm sm:text-[15px] text-gray-900 placeholder:text-gray-400 resize-none focus:outline-none bg-transparent"
              />
              <div className="px-3.5 py-2.5 bg-gray-50/70 border-t border-gray-100 flex items-center justify-between gap-3 flex-wrap">
                <span className="text-xs text-gray-500">
                  Press <kbd className="px-1.5 py-0.5 text-[11px] font-mono bg-white border border-gray-200 rounded text-gray-700">Enter</kbd> to parse criteria & build a ranked search
                </span>
                <button
                  type="submit"
                  disabled={!prompt.trim() || isLaunching}
                  className="inline-flex items-center gap-2 h-9 px-4 rounded-lg bg-primary-500 hover:bg-primary-600 disabled:opacity-50 disabled:pointer-events-none text-white text-sm font-medium transition-colors shadow-subtle"
                >
                  {isLaunching ? (
                    <>
                      <Loader2 className="w-4 h-4 animate-spin" />
                      Building search…
                    </>
                  ) : (
                    <>
                      <Sparkles className="w-4 h-4" />
                      Find Scientists
                    </>
                  )}
                </button>
              </div>
            </div>
          </form>

          {/* Example Starting Prompts */}
          <div className="mt-3.5 flex items-center gap-2 flex-wrap">
            <span className="text-xs font-medium text-gray-500 mr-0.5">Try an example:</span>
            {EXAMPLE_SEARCH_PROMPTS.map((item) => (
              <button
                key={item.label}
                type="button"
                onClick={() => setPrompt(item.prompt)}
                className="px-2.5 py-1 rounded-full text-xs font-medium bg-gray-100 hover:bg-primary-50 hover:text-primary-700 hover:border-primary-200 text-gray-700 border border-gray-200 transition-colors"
              >
                {item.label}
              </button>
            ))}
          </div>
        </div>
      </section>

      {/* Returning-User Active Projects Workspace */}
      <section className="mt-9">
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 mb-4">
          <div>
            <h2 className="text-base font-semibold text-gray-900">Your Recruiting Projects</h2>
            <p className="text-xs text-gray-500 mt-0.5">
              Pick up where you or your {CURRENT_USER.organizationShort} teammates left off.
            </p>
          </div>

          <div className="flex items-center gap-2.5 flex-wrap">
            <div className="inline-flex items-center p-0.5 bg-gray-100 rounded-lg border border-gray-200">
              <button
                type="button"
                onClick={() => setProjectFilter('active')}
                className={`px-2.5 py-1 rounded-md text-xs font-medium transition-colors ${
                  projectFilter === 'active'
                    ? 'bg-white text-gray-900 shadow-subtle'
                    : 'text-gray-600 hover:text-gray-900'
                }`}
              >
                All Active ({activeCount})
              </button>
              <button
                type="button"
                onClick={() => setProjectFilter('shared')}
                className={`px-2.5 py-1 rounded-md text-xs font-medium transition-colors ${
                  projectFilter === 'shared'
                    ? 'bg-white text-gray-900 shadow-subtle'
                    : 'text-gray-600 hover:text-gray-900'
                }`}
              >
                Shared with me ({sharedCount})
              </button>
            </div>

            <div className="relative">
              <Search className="w-3.5 h-3.5 text-gray-400 absolute left-2.5 top-1/2 -translate-y-1/2" />
              <input
                type="text"
                value={projectQuery}
                onChange={(e) => setProjectQuery(e.target.value)}
                placeholder="Filter projects or clients…"
                className="h-8 pl-8 pr-3 w-48 sm:w-56 text-xs bg-white border border-gray-200 rounded-lg text-gray-900 placeholder:text-gray-400 focus:outline-none focus:border-primary-500 focus:ring-1 focus:ring-primary-500"
              />
            </div>
          </div>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          {filteredProjects.map((project) => {
            const members = project.candidateIds
              .map((id) => scientistsById[id])
              .filter(Boolean);
            const shortlistedCount = members.filter((s) => s.status === 'shortlisted').length;
            const unreviewedCount = members.filter((s) => s.status === 'unreviewed').length;
            const externalCount = project.collaborators.filter((c) => c.isExternal).length;

            return (
              <article
                key={project.id}
                onClick={() => onOpenProject(project.id)}
                className="group bg-white rounded-xl border border-gray-200 hover:border-primary-300 shadow-subtle hover:shadow-card transition-all p-5 cursor-pointer flex flex-col justify-between"
              >
                <div>
                  {/* Client & Timestamp Header */}
                  <div className="flex items-center justify-between gap-2 text-xs">
                    <div className="flex items-center gap-1.5 min-w-0">
                      <Building className="w-3.5 h-3.5 text-gray-400 shrink-0" />
                      <span className="font-medium text-gray-700 truncate">
                        {project.clientName}
                      </span>
                      <span className="text-gray-300">·</span>
                      <span className="text-gray-500 truncate">{project.clientStage}</span>
                    </div>
                    <span className="inline-flex items-center gap-1 text-gray-400 shrink-0">
                      <Clock className="w-3 h-3" />
                      {project.updatedAt}
                    </span>
                  </div>

                  {/* Project Title */}
                  <h3 className="mt-2 text-[15px] font-semibold text-gray-900 group-hover:text-primary-600 transition-colors leading-snug">
                    {project.title}
                  </h3>

                  {/* Active Filter Preview Chips */}
                  <div className="mt-3 flex flex-wrap gap-1.5">
                    {project.filters.slice(0, 3).map((filter) => (
                      <span
                        key={filter.id}
                        className="inline-flex items-center px-2 py-0.5 rounded-md text-[11px] font-medium bg-gray-100 text-gray-700 border border-gray-200/80"
                      >
                        {filter.label}
                      </span>
                    ))}
                    {project.filters.length > 3 && (
                      <span className="inline-flex items-center px-2 py-0.5 rounded-md text-[11px] font-medium text-gray-500">
                        +{project.filters.length - 3} more
                      </span>
                    )}
                  </div>

                  {/* Sourcing Progress Metrics Strip */}
                  <div className="mt-4 grid grid-cols-3 gap-2 p-2.5 rounded-lg bg-gray-50 border border-gray-100">
                    <div>
                      <p className="text-[11px] text-gray-500">Identified</p>
                      <p className="text-sm font-semibold font-mono text-gray-900 tabular-nums mt-0.5">
                        {members.length}
                      </p>
                    </div>
                    <div>
                      <p className="text-[11px] text-gray-500 flex items-center gap-1">
                        <BookmarkCheck className="w-3 h-3 text-primary-500" />
                        Shortlisted
                      </p>
                      <p className="text-sm font-semibold font-mono text-primary-700 tabular-nums mt-0.5">
                        {shortlistedCount}
                      </p>
                    </div>
                    <div>
                      <p className="text-[11px] text-gray-500">Unreviewed</p>
                      <p className="text-sm font-semibold font-mono text-gray-700 tabular-nums mt-0.5">
                        {unreviewedCount}
                      </p>
                    </div>
                  </div>
                </div>

                {/* Footer: Collaborators + Quick Share + Resume */}
                <div className="mt-4 pt-3.5 border-t border-gray-100 flex items-center justify-between gap-3">
                  <div className="flex items-center gap-2 min-w-0">
                    <div className="flex -space-x-1.5">
                      {project.collaborators.slice(0, 4).map((collab) => (
                        <div
                          key={collab.id}
                          title={`${collab.name} (${collab.organization})`}
                          className={`w-6 h-6 rounded-full flex items-center justify-center text-[10px] font-semibold ring-2 ring-white ${collab.avatarBg}`}
                        >
                          {collab.initials}
                        </div>
                      ))}
                    </div>
                    <span className="text-xs text-gray-500 truncate flex items-center gap-1">
                      <Users className="w-3 h-3 text-gray-400 shrink-0" />
                      {project.collaborators.length}
                      {externalCount > 0 && (
                        <span className="text-[11px] text-amber-700 font-medium">
                          · {externalCount} external
                        </span>
                      )}
                    </span>
                  </div>

                  <div className="flex items-center gap-1.5 shrink-0">
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation();
                        onShareProject(project.id);
                      }}
                      className="inline-flex items-center gap-1 h-7 px-2.5 rounded-md text-xs font-medium text-gray-600 hover:text-gray-900 hover:bg-gray-100 border border-transparent hover:border-gray-200 transition-colors"
                    >
                      <Share2 className="w-3.5 h-3.5" />
                      Share
                    </button>
                    <span className="inline-flex items-center gap-1 h-7 px-2.5 rounded-md text-xs font-medium text-primary-600 group-hover:bg-primary-50 transition-colors">
                      Resume
                      <ArrowRight className="w-3.5 h-3.5 transition-transform group-hover:translate-x-0.5" />
                    </span>
                  </div>
                </div>
              </article>
            );
          })}
        </div>
      </section>
    </main>
  );
}
