import { useEffect, useRef, useState } from 'react';
import {
  Building2,
  ChevronDown,
  CreditCard,
  FolderKanban,
  Home,
  Keyboard,
  LogOut,
  Plus,
  Settings,
  Sparkles,
  FileText,
  Check,
} from 'lucide-react';
import { CURRENT_USER } from '../data/organization';
import { ProfileModalTab, Project } from '../types';

interface TopNavProps {
  activeView: 'home' | 'project';
  projects: Project[];
  activeProjectId: string | null;
  onGoHome: () => void;
  onSelectProject: (projectId: string) => void;
  onOpenProfileTab: (tab: ProfileModalTab) => void;
  onQuickNewSearch: () => void;
  onSignOutToast: () => void;
}

export function TopNav({
  activeView,
  projects,
  activeProjectId,
  onGoHome,
  onSelectProject,
  onOpenProfileTab,
  onQuickNewSearch,
  onSignOutToast,
}: TopNavProps) {
  const [projectsMenuOpen, setProjectsMenuOpen] = useState(false);
  const [profileMenuOpen, setProfileMenuOpen] = useState(false);
  const projectsRef = useRef<HTMLDivElement>(null);
  const profileRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const handleOutsideClick = (event: MouseEvent) => {
      if (projectsRef.current && !projectsRef.current.contains(event.target as Node)) {
        setProjectsMenuOpen(false);
      }
      if (profileRef.current && !profileRef.current.contains(event.target as Node)) {
        setProfileMenuOpen(false);
      }
    };
    document.addEventListener('mousedown', handleOutsideClick);
    return () => document.removeEventListener('mousedown', handleOutsideClick);
  }, []);

  const creditsRemaining = CURRENT_USER.creditsTotal - CURRENT_USER.creditsUsed;
  const creditsPct = Math.round((creditsRemaining / CURRENT_USER.creditsTotal) * 100);
  const activeProject = projects.find((p) => p.id === activeProjectId);

  return (
    <header className="sticky top-0 z-30 h-14 bg-white border-b border-gray-200">
      <div className="h-full max-w-[1440px] mx-auto px-4 sm:px-6 flex items-center justify-between gap-4">
        {/* Left: ResearchHub Scientist Finder Brand + Primary Navigation */}
        <div className="flex items-center gap-6 min-w-0">
          <button
            type="button"
            onClick={onGoHome}
            className="flex items-center gap-2.5 group focus:outline-none shrink-0"
            aria-label="Scientist Finder Home"
          >
            {/* ResearchHub-inspired Beaker Brand Mark */}
            <div className="w-8 h-8 rounded-lg bg-primary-500 flex items-center justify-center shadow-subtle group-hover:bg-primary-600 transition-colors">
              <svg
                width="17"
                height="17"
                viewBox="0 0 24 24"
                fill="none"
                xmlns="http://www.w3.org/2000/svg"
                aria-hidden="true"
              >
                <path
                  d="M9 3H15M10 3V8.4L5.2 16.8C4.45 18.12 5.4 19.75 6.92 19.75H17.08C18.6 19.75 19.55 18.12 18.8 16.8L14 8.4V3"
                  stroke="white"
                  strokeWidth="2"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                />
                <path
                  d="M7.5 14.5H16.5"
                  stroke="white"
                  strokeWidth="1.75"
                  strokeLinecap="round"
                  strokeOpacity="0.85"
                />
                <circle cx="11" cy="17" r="1" fill="white" />
                <circle cx="14" cy="16.4" r="0.85" fill="white" fillOpacity="0.85" />
              </svg>
            </div>
            <div className="flex flex-col text-left leading-none">
              <span className="text-[15px] font-semibold tracking-tight text-gray-900">
                Scientist Finder
              </span>
              <span className="text-[11px] font-medium text-gray-500 mt-0.5">
                by ResearchHub
              </span>
            </div>
          </button>

          <nav className="hidden md:flex items-center gap-1" aria-label="Main">
            <button
              type="button"
              onClick={onGoHome}
              className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-sm font-medium transition-colors ${
                activeView === 'home'
                  ? 'bg-primary-50 text-primary-700'
                  : 'text-gray-600 hover:text-gray-900 hover:bg-gray-100'
              }`}
            >
              <Home className="w-4 h-4" />
              Home
            </button>

            <div className="relative" ref={projectsRef}>
              <button
                type="button"
                onClick={() => setProjectsMenuOpen((prev) => !prev)}
                className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-sm font-medium transition-colors ${
                  activeView === 'project'
                    ? 'bg-primary-50 text-primary-700'
                    : 'text-gray-600 hover:text-gray-900 hover:bg-gray-100'
                }`}
              >
                <FolderKanban className="w-4 h-4" />
                <span className="max-w-[200px] truncate">
                  {activeView === 'project' && activeProject ? activeProject.clientName : 'Projects'}
                </span>
                <span className="text-xs font-mono text-gray-400">
                  ({projects.filter((p) => !p.archived).length})
                </span>
                <ChevronDown className="w-3.5 h-3.5 text-gray-400" />
              </button>

              {projectsMenuOpen && (
                <div className="absolute left-0 mt-1.5 w-80 bg-white rounded-xl border border-gray-200 shadow-popover py-1.5 animate-menu-in origin-top-left z-50">
                  <div className="px-3 py-1.5 flex items-center justify-between border-b border-gray-100">
                    <span className="text-[11px] font-semibold uppercase tracking-wider text-gray-500">
                      Active Searches · {CURRENT_USER.organizationShort}
                    </span>
                    <button
                      type="button"
                      onClick={() => {
                        setProjectsMenuOpen(false);
                        onQuickNewSearch();
                      }}
                      className="text-xs font-medium text-primary-600 hover:text-primary-700 inline-flex items-center gap-1"
                    >
                      <Plus className="w-3.5 h-3.5" />
                      New
                    </button>
                  </div>
                  <div className="max-h-72 overflow-y-auto py-1">
                    {projects
                      .filter((p) => !p.archived)
                      .map((project) => {
                        const isSelected = activeView === 'project' && project.id === activeProjectId;
                        return (
                          <button
                            key={project.id}
                            type="button"
                            onClick={() => {
                              onSelectProject(project.id);
                              setProjectsMenuOpen(false);
                            }}
                            className={`w-full px-3 py-2 text-left flex items-start justify-between gap-2 transition-colors ${
                              isSelected ? 'bg-primary-50/70' : 'hover:bg-gray-50'
                            }`}
                          >
                            <div className="min-w-0">
                              <p
                                className={`text-sm truncate ${
                                  isSelected
                                    ? 'font-semibold text-primary-800'
                                    : 'font-medium text-gray-900'
                                }`}
                              >
                                {project.title}
                              </p>
                              <p className="text-xs text-gray-500 mt-0.5 truncate">
                                {project.clientName} · {project.candidateIds.length} scientists ·{' '}
                                {project.updatedAt}
                              </p>
                            </div>
                            {isSelected && (
                              <Check className="w-4 h-4 text-primary-600 shrink-0 mt-0.5" />
                            )}
                          </button>
                        );
                      })}
                  </div>
                </div>
              )}
            </div>
          </nav>
        </div>

        {/* Right: Quick New Search + Profile Dropdown */}
        <div className="flex items-center gap-2.5 shrink-0">
          {activeView === 'project' && (
            <button
              type="button"
              onClick={onQuickNewSearch}
              className="hidden sm:inline-flex items-center gap-1.5 h-8 px-3 rounded-lg text-xs font-medium text-gray-700 bg-white border border-gray-300 hover:bg-gray-50 transition-colors"
            >
              <Sparkles className="w-3.5 h-3.5 text-primary-500" />
              New AI Search
            </button>
          )}

          {/* Profile Trigger & Dropdown */}
          <div className="relative" ref={profileRef}>
            <button
              type="button"
              onClick={() => setProfileMenuOpen((prev) => !prev)}
              aria-expanded={profileMenuOpen}
              aria-haspopup="menu"
              data-testid="profile-menu-trigger"
              className={`flex items-center gap-2.5 pl-1.5 pr-2.5 py-1 rounded-lg border transition-colors ${
                profileMenuOpen
                  ? 'border-primary-300 bg-primary-50/50'
                  : 'border-gray-200 bg-white hover:bg-gray-50'
              }`}
            >
              <div
                className={`w-7 h-7 rounded-full flex items-center justify-center text-xs font-semibold ${CURRENT_USER.avatarBg}`}
              >
                {CURRENT_USER.initials}
              </div>
              <div className="hidden sm:flex flex-col text-left leading-tight">
                <span className="text-xs font-semibold text-gray-900">{CURRENT_USER.name}</span>
                <span className="text-[11px] text-gray-500">{CURRENT_USER.organizationShort}</span>
              </div>
              <ChevronDown
                className={`w-3.5 h-3.5 text-gray-400 transition-transform ${
                  profileMenuOpen ? 'rotate-180' : ''
                }`}
              />
            </button>

            {profileMenuOpen && (
              <div
                role="menu"
                data-testid="profile-dropdown"
                className="absolute right-0 mt-2 w-72 bg-white rounded-xl border border-gray-200 shadow-popover animate-menu-in origin-top-right z-50 overflow-hidden"
              >
                {/* User & Organization Identity Header */}
                <div className="p-3.5 bg-gray-50/80 border-b border-gray-200">
                  <div className="flex items-center gap-3">
                    <div
                      className={`w-9 h-9 rounded-full flex items-center justify-center text-sm font-semibold shrink-0 ${CURRENT_USER.avatarBg}`}
                    >
                      {CURRENT_USER.initials}
                    </div>
                    <div className="min-w-0">
                      <p className="text-sm font-semibold text-gray-900 truncate">
                        {CURRENT_USER.name}
                      </p>
                      <p className="text-xs text-gray-500 truncate">{CURRENT_USER.email}</p>
                    </div>
                  </div>
                  <div className="mt-2.5 flex items-center justify-between gap-2">
                    <span className="text-xs font-medium text-gray-700 truncate">
                      {CURRENT_USER.organization}
                    </span>
                    <span className="inline-flex items-center px-2 py-0.5 rounded-full text-[10px] font-semibold bg-primary-100 text-primary-800 border border-primary-200 shrink-0">
                      {CURRENT_USER.plan}
                    </span>
                  </div>

                  {/* AI Search Credits Usage Strip */}
                  <div className="mt-3 pt-2.5 border-t border-gray-200/80">
                    <div className="flex items-center justify-between text-[11px]">
                      <span className="text-gray-600 font-medium">AI Search Credits</span>
                      <span className="font-mono font-medium text-gray-900 tabular-nums">
                        {creditsRemaining.toLocaleString()} / {CURRENT_USER.creditsTotal.toLocaleString()}
                      </span>
                    </div>
                    <div className="mt-1.5 h-1.5 w-full rounded-full bg-gray-200 overflow-hidden">
                      <div
                        className="h-full rounded-full bg-primary-500"
                        style={{ width: `${creditsPct}%` }}
                      />
                    </div>
                    <p className="mt-1 text-[10px] text-gray-500">
                      Resets {CURRENT_USER.billingCycleEnd} · 4 of 5 seats active
                    </p>
                  </div>
                </div>

                {/* Standard Workspace / Account Actions */}
                <div className="p-1.5">
                  <ProfileMenuItem
                    icon={<Settings className="w-4 h-4 text-gray-500" />}
                    label="Account Settings"
                    sublabel="Profile, focus areas & alerts"
                    onClick={() => {
                      setProfileMenuOpen(false);
                      onOpenProfileTab('settings');
                    }}
                  />
                  <ProfileMenuItem
                    icon={<Building2 className="w-4 h-4 text-gray-500" />}
                    label="Organization & Team"
                    sublabel="Helix & Co. · 4 members"
                    onClick={() => {
                      setProfileMenuOpen(false);
                      onOpenProfileTab('organization');
                    }}
                  />
                  <ProfileMenuItem
                    icon={<CreditCard className="w-4 h-4 text-gray-500" />}
                    label="Billing & Plan"
                    sublabel="Team Scale · $890/mo"
                    onClick={() => {
                      setProfileMenuOpen(false);
                      onOpenProfileTab('billing');
                    }}
                  />
                  <ProfileMenuItem
                    icon={<FileText className="w-4 h-4 text-gray-500" />}
                    label="Saved Criteria Templates"
                    sublabel="Reusable scientific rubrics"
                    onClick={() => {
                      setProfileMenuOpen(false);
                      onOpenProfileTab('templates');
                    }}
                  />
                  <ProfileMenuItem
                    icon={<Keyboard className="w-4 h-4 text-gray-500" />}
                    label="Keyboard Shortcuts"
                    sublabel="J/K, Space, S, C, /"
                    onClick={() => {
                      setProfileMenuOpen(false);
                      onOpenProfileTab('shortcuts');
                    }}
                  />
                </div>

                <div className="p-1.5 border-t border-gray-100">
                  <button
                    type="button"
                    onClick={() => {
                      setProfileMenuOpen(false);
                      onSignOutToast();
                    }}
                    className="w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg text-sm text-gray-700 hover:bg-red-50 hover:text-red-700 transition-colors"
                  >
                    <LogOut className="w-4 h-4" />
                    <span className="font-medium">Sign out</span>
                  </button>
                </div>
              </div>
            )}
          </div>
        </div>
      </div>
    </header>
  );
}

function ProfileMenuItem({
  icon,
  label,
  sublabel,
  onClick,
}: {
  icon: React.ReactNode;
  label: string;
  sublabel: string;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      role="menuitem"
      onClick={onClick}
      className="w-full flex items-start gap-2.5 px-2.5 py-2 rounded-lg text-left hover:bg-gray-100/80 transition-colors"
    >
      <span className="mt-0.5 shrink-0">{icon}</span>
      <span className="min-w-0">
        <span className="block text-sm font-medium text-gray-900 leading-tight">{label}</span>
        <span className="block text-[11px] text-gray-500 mt-0.5 truncate">{sublabel}</span>
      </span>
    </button>
  );
}
