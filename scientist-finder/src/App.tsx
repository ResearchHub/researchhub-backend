import { useMemo, useState } from 'react';
import { CheckCircle2, X } from 'lucide-react';
import { FIRM_TEAM } from './data/organization';
import { INITIAL_PROJECTS } from './data/projects';
import {
  EXPANSION_DIRECTORY_SCIENTISTS,
  INITIAL_SCIENTISTS,
} from './data/scientists';
import {
  CoAuthorNode,
  Collaborator,
  FilterMode,
  ProfileModalTab,
  Project,
  Scientist,
  SearchFilter,
  TeamNote,
} from './types';
import { parseInitialPromptToProjectFilters } from './utils/aiFilterParser';
import { AddScientistsModal } from './components/AddScientistsModal';
import { HomePage } from './components/HomePage';
import { ProfileWorkspaceModal } from './components/ProfileWorkspaceModal';
import { ProjectWorkspace } from './components/ProjectWorkspace';
import { ShareProjectModal } from './components/ShareProjectModal';
import { TopNav } from './components/TopNav';

const NEXT_FILTER_MODE: Record<FilterMode, FilterMode> = {
  must: 'preferred',
  preferred: 'exclude',
  exclude: 'must',
};

export function App() {
  const [projects, setProjects] = useState<Project[]>(INITIAL_PROJECTS);
  const [scientists, setScientists] = useState<Scientist[]>(INITIAL_SCIENTISTS);
  const [activeView, setActiveView] = useState<'home' | 'project'>('home');
  const [activeProjectId, setActiveProjectId] = useState<string | null>(INITIAL_PROJECTS[0].id);
  const [autoFocusHomeSearch, setAutoFocusHomeSearch] = useState(false);

  const [addModalOpen, setAddModalOpen] = useState(false);
  const [shareProjectId, setShareProjectId] = useState<string | null>(null);
  const [profileModalTab, setProfileModalTab] = useState<ProfileModalTab | null>(null);
  const [toast, setToast] = useState<string | null>(null);

  const showToast = (message: string) => {
    setToast(message);
    window.setTimeout(() => {
      setToast((current) => (current === message ? null : current));
    }, 3400);
  };

  const scientistsById = useMemo(() => {
    const map: Record<string, Scientist> = {};
    for (const s of scientists) {
      map[s.id] = s;
    }
    return map;
  }, [scientists]);

  const activeProject = useMemo(
    () => projects.find((p) => p.id === activeProjectId) ?? projects[0],
    [projects, activeProjectId]
  );

  const shareProject = useMemo(
    () => projects.find((p) => p.id === shareProjectId) ?? null,
    [projects, shareProjectId]
  );

  const activeProjectScientists = useMemo(() => {
    if (!activeProject) return [];
    return activeProject.candidateIds
      .map((id) => scientistsById[id])
      .filter(Boolean);
  }, [activeProject, scientistsById]);

  const handleOpenProject = (projectId: string) => {
    setActiveProjectId(projectId);
    setActiveView('project');
    window.scrollTo({ top: 0, behavior: 'instant' });
  };

  const handleStartNewSearch = (prompt: string) => {
    const lower = prompt.toLowerCase();
    const derivedFilters = parseInitialPromptToProjectFilters(prompt);

    // Match relevant scientists from our rich dataset so new searches feel authentic
    let matchedIds: string[];
    if (lower.includes('protein') || lower.includes('binder') || lower.includes('diffusion')) {
      matchedIds = ['sci-p1', 'sci-p2', 'sci-p3', 'sci-p4', 'sci-p5', 'sci-p6'];
    } else if (lower.includes('spatial') || lower.includes('tumor') || lower.includes('oncology')) {
      matchedIds = ['sci-s1', 'sci-s2', 'sci-s3', 'sci-s4'];
    } else if (lower.includes('battery') || lower.includes('electrolyte') || lower.includes('lithium')) {
      matchedIds = ['sci-b1', 'sci-b2', 'sci-b3'];
    } else {
      matchedIds = INITIAL_PROJECTS[0].candidateIds.slice(0, 14);
    }

    const shortTitle =
      prompt.length > 58 ? `${prompt.slice(0, 58).trim()}…` : prompt.trim();

    const newProject: Project = {
      id: `proj-${Date.now()}`,
      title: shortTitle,
      clientName: 'New Client Mandate',
      clientStage: 'Active AI Search',
      originalPrompt: prompt,
      updatedAt: 'Just now',
      createdAt: 'Nov 28, 2026',
      collaborators: [FIRM_TEAM[0]],
      filters: derivedFilters,
      candidateIds: matchedIds,
    };

    setProjects((prev) => [newProject, ...prev]);
    setActiveProjectId(newProject.id);
    setActiveView('project');
    window.scrollTo({ top: 0, behavior: 'instant' });
    showToast(`Created search with ${derivedFilters.length} AI-parsed filters`);
  };

  // Filter mutations on active project
  const handleAddFilters = (newFilters: SearchFilter[]) => {
    if (!activeProject) return;
    setProjects((prev) =>
      prev.map((p) =>
        p.id === activeProject.id
          ? { ...p, filters: [...newFilters, ...p.filters], updatedAt: 'Just now' }
          : p
      )
    );
  };

  const handleRemoveFilter = (filterId: string) => {
    if (!activeProject) return;
    setProjects((prev) =>
      prev.map((p) =>
        p.id === activeProject.id
          ? { ...p, filters: p.filters.filter((f) => f.id !== filterId) }
          : p
      )
    );
  };

  const handleCycleFilterMode = (filterId: string) => {
    if (!activeProject) return;
    setProjects((prev) =>
      prev.map((p) =>
        p.id === activeProject.id
          ? {
              ...p,
              filters: p.filters.map((f) =>
                f.id === filterId ? { ...f, mode: NEXT_FILTER_MODE[f.mode] } : f
              ),
            }
          : p
      )
    );
  };

  const handleResetFilters = () => {
    if (!activeProject) return;
    const original = INITIAL_PROJECTS.find((p) => p.id === activeProject.id);
    setProjects((prev) =>
      prev.map((p) =>
        p.id === activeProject.id
          ? { ...p, filters: original ? original.filters : [] }
          : p
      )
    );
    showToast('Filters reset to project defaults');
  };

  // Candidate status mutations
  const handleToggleShortlist = (scientistId: string) => {
    setScientists((prev) =>
      prev.map((s) =>
        s.id === scientistId
          ? { ...s, status: s.status === 'shortlisted' ? 'unreviewed' : 'shortlisted' }
          : s
      )
    );
  };

  const handleToggleHide = (scientistId: string) => {
    setScientists((prev) =>
      prev.map((s) =>
        s.id === scientistId
          ? { ...s, status: s.status === 'hidden' ? 'unreviewed' : 'hidden' }
          : s
      )
    );
  };

  const handleBulkStatus = (ids: string[], status: 'shortlisted' | 'hidden') => {
    const idSet = new Set(ids);
    setScientists((prev) =>
      prev.map((s) => (idSet.has(s.id) ? { ...s, status } : s))
    );
    showToast(
      status === 'shortlisted'
        ? `Shortlisted ${ids.length} scientists`
        : `Hidden ${ids.length} scientists`
    );
  };

  const handleAddNote = (scientistId: string, note: Omit<TeamNote, 'id'>) => {
    setScientists((prev) =>
      prev.map((s) =>
        s.id === scientistId
          ? {
              ...s,
              teamNotes: [{ ...note, id: `note-${Date.now()}` }, ...s.teamNotes],
            }
          : s
      )
    );
    showToast('Diligence note added');
  };

  // Adding scientists to active project (via + Add Scientists modal)
  const handleAddScientistsToProject = (
    added: Scientist[],
    source: 'ai-expansion' | 'manual'
  ) => {
    if (!activeProject || added.length === 0) return;
    const tagged = added.map((s) => ({
      ...s,
      justAdded: true,
      addedSource: source,
      projectIds: Array.from(new Set([...s.projectIds, activeProject.id])),
    }));

    setScientists((prev) => {
      const existing = new Set(prev.map((s) => s.id));
      const newOnes = tagged.filter((t) => !existing.has(t.id));
      return [...newOnes, ...prev];
    });

    setProjects((prev) =>
      prev.map((p) =>
        p.id === activeProject.id
          ? {
              ...p,
              candidateIds: Array.from(
                new Set([...tagged.map((t) => t.id), ...p.candidateIds])
              ),
              updatedAt: 'Just now',
            }
          : p
      )
    );

    showToast(
      `Added ${added.length} ${added.length === 1 ? 'scientist' : 'scientists'} to ${activeProject.clientName} search`
    );
  };

  // Adding a co-author directly from the Side Peek Lab Network tab
  const handleAddCoAuthorToProject = (coAuthor: CoAuthorNode) => {
    if (!activeProject) return;
    const fromDir = EXPANSION_DIRECTORY_SCIENTISTS.find(
      (s) => s.name.toLowerCase() === coAuthor.name.toLowerCase()
    );

    const candidateToAdd: Scientist = fromDir ?? {
      id: `coauth-${coAuthor.id}`,
      name: coAuthor.name,
      credentials: 'PhD',
      initials: coAuthor.name
        .replace(/^Dr\.\s+|^Prof\.\s+/i, '')
        .split(' ')
        .map((w) => w[0])
        .join('')
        .slice(0, 2)
        .toUpperCase(),
      avatarTone: 'bg-primary-100 text-primary-800',
      orcidId: '0000-0002-7741-9028',
      orcidVerified: true,
      currentRole: coAuthor.title,
      institution: coAuthor.institution,
      location: 'Cambridge, MA',
      careerStage: coAuthor.relationship,
      matchScore: 90,
      evidenceSummary: `Added from co-author network (${coAuthor.sharedPapers} shared publications). Active researcher at ${coAuthor.institution} with h-index ${coAuthor.hIndex}.`,
      hIndex: coAuthor.hIndex,
      citations5y: coAuthor.hIndex * 115,
      citationVelocity: Math.round(coAuthor.hIndex * 24),
      firstOrLastAuthorCount: Math.max(3, Math.round(coAuthor.hIndex / 3)),
      patentsCount: 2,
      grantsTotal: 'Indexed via ResearchHub',
      careerHistory: [
        {
          role: coAuthor.title,
          organization: coAuthor.institution,
          period: 'Current',
        },
      ],
      matchedMethods: activeProject.filters.slice(0, 2).map((f) => f.label),
      secondaryTags: ['Added via Co-Author Graph', coAuthor.relationship],
      publications: [
        {
          id: `pub-${coAuthor.id}`,
          title: `Collaborative study in ${activeProject.filters[0]?.label ?? 'nucleic acid delivery'}`,
          journal: 'Nature Biotechnology',
          year: 2025,
          citations: 92,
          authorRole: 'Co-Author',
          doi: '10.1038/s41587-025-02418-9',
          methodsExtracted: 'Shared experimental protocol with shortlisted project candidate.',
          isAnchor: true,
        },
      ],
      patentsAndGrants: [],
      criteriaChecks: [],
      diligenceRisks: [],
      screeningQuestions: [],
      labLineage: {
        phdAdvisor: 'Indexed via ORCID',
        phdInstitution: coAuthor.institution,
      },
      coAuthors: [],
      teamNotes: [],
      status: 'unreviewed',
      projectIds: [activeProject.id],
    };

    handleAddScientistsToProject([candidateToAdd], 'ai-expansion');

    // Mark peer as alreadyInProject in existing coAuthor lists
    setScientists((prev) =>
      prev.map((s) => ({
        ...s,
        coAuthors: s.coAuthors.map((c) =>
          c.id === coAuthor.id ? { ...c, alreadyInProject: true } : c
        ),
      }))
    );
  };

  // Collaboration / Sharing mutations
  const handleInviteCollaborator = (projectId: string, collaborator: Collaborator) => {
    setProjects((prev) =>
      prev.map((p) =>
        p.id === projectId
          ? { ...p, collaborators: [...p.collaborators, collaborator] }
          : p
      )
    );
    showToast(`Invited ${collaborator.name} as ${collaborator.permission}`);
  };

  const handleUpdatePermission = (
    projectId: string,
    collaboratorId: string,
    permission: Collaborator['permission']
  ) => {
    setProjects((prev) =>
      prev.map((p) =>
        p.id === projectId
          ? {
              ...p,
              collaborators: p.collaborators.map((c) =>
                c.id === collaboratorId ? { ...c, permission } : c
              ),
            }
          : p
      )
    );
  };

  const handleRemoveCollaborator = (projectId: string, collaboratorId: string) => {
    setProjects((prev) =>
      prev.map((p) =>
        p.id === projectId
          ? {
              ...p,
              collaborators: p.collaborators.filter((c) => c.id !== collaboratorId),
            }
          : p
      )
    );
  };

  return (
    <div className="min-h-screen bg-gray-50 text-gray-900">
      <TopNav
        activeView={activeView}
        projects={projects}
        activeProjectId={activeProjectId}
        onGoHome={() => {
          setAutoFocusHomeSearch(false);
          setActiveView('home');
        }}
        onSelectProject={handleOpenProject}
        onOpenProfileTab={(tab) => setProfileModalTab(tab)}
        onQuickNewSearch={() => {
          setAutoFocusHomeSearch(true);
          setActiveView('home');
          window.scrollTo({ top: 0, behavior: 'smooth' });
        }}
        onSignOutToast={() => showToast('Signed in as Claire Lindholm (Demo Workspace)')}
      />

      {activeView === 'home' ? (
        <HomePage
          projects={projects}
          scientistsById={scientistsById}
          onStartNewSearch={handleStartNewSearch}
          onOpenProject={handleOpenProject}
          onShareProject={(pid) => setShareProjectId(pid)}
          autoFocusSearch={autoFocusHomeSearch}
        />
      ) : (
        activeProject && (
          <ProjectWorkspace
            project={activeProject}
            projectScientists={activeProjectScientists}
            onBackHome={() => setActiveView('home')}
            onOpenAddScientists={() => setAddModalOpen(true)}
            onOpenShareModal={() => setShareProjectId(activeProject.id)}
            onAddFilters={handleAddFilters}
            onRemoveFilter={handleRemoveFilter}
            onCycleFilterMode={handleCycleFilterMode}
            onResetFilters={handleResetFilters}
            onToggleShortlist={handleToggleShortlist}
            onToggleHide={handleToggleHide}
            onBulkStatus={handleBulkStatus}
            onAddNote={handleAddNote}
            onAddCoAuthorToProject={handleAddCoAuthorToProject}
          />
        )
      )}

      {/* In-Context + Add Scientists Modal */}
      {addModalOpen && activeProject && (
        <AddScientistsModal
          project={activeProject}
          existingIds={new Set(activeProject.candidateIds)}
          directory={EXPANSION_DIRECTORY_SCIENTISTS}
          shortlistedCount={
            activeProjectScientists.filter((s) => s.status === 'shortlisted').length
          }
          onClose={() => setAddModalOpen(false)}
          onAddScientists={handleAddScientistsToProject}
        />
      )}

      {/* Share & Invite Collaborators Modal */}
      {shareProject && (
        <ShareProjectModal
          project={shareProject}
          onClose={() => setShareProjectId(null)}
          onInviteCollaborator={handleInviteCollaborator}
          onUpdatePermission={handleUpdatePermission}
          onRemoveCollaborator={handleRemoveCollaborator}
        />
      )}

      {/* Profile / Organization / Billing Workspace Modal */}
      {profileModalTab && (
        <ProfileWorkspaceModal
          initialTab={profileModalTab}
          onClose={() => setProfileModalTab(null)}
          onNotify={showToast}
        />
      )}

      {/* Subtle Floating Confirmation Toast */}
      {toast && (
        <div className="fixed bottom-5 left-1/2 -translate-x-1/2 z-50 px-4 py-2.5 rounded-xl bg-gray-900 text-white text-xs font-medium shadow-popover flex items-center gap-2 animate-fade-up">
          <CheckCircle2 className="w-4 h-4 text-primary-400 shrink-0" />
          <span>{toast}</span>
          <button
            type="button"
            onClick={() => setToast(null)}
            className="ml-1 text-gray-400 hover:text-white"
            aria-label="Dismiss notification"
          >
            <X className="w-3.5 h-3.5" />
          </button>
        </div>
      )}
    </div>
  );
}

export default App;
