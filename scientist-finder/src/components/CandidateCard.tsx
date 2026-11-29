import {
  Bookmark,
  BookmarkCheck,
  Briefcase,
  ChevronDown,
  ChevronUp,
  EyeOff,
  FileText,
  GraduationCap,
  MapPin,
  MessageSquare,
  PanelRightOpen,
  Sparkles,
} from 'lucide-react';
import { Scientist } from '../types';

interface CandidateCardProps {
  scientist: Scientist;
  isCollapsed: boolean;
  isSelected: boolean;
  isActivePeek: boolean;
  activeFilterLabels: string[];
  onToggleCollapse: () => void;
  onToggleSelect: () => void;
  onToggleShortlist: () => void;
  onToggleHide: () => void;
  onOpenDossier: () => void;
}

export function CandidateCard({
  scientist,
  isCollapsed,
  isSelected,
  isActivePeek,
  activeFilterLabels,
  onToggleCollapse,
  onToggleSelect,
  onToggleShortlist,
  onToggleHide,
  onOpenDossier,
}: CandidateCardProps) {
  const isShortlisted = scientist.status === 'shortlisted';
  const isHidden = scientist.status === 'hidden';
  const anchorPaper =
    scientist.publications.find((p) => p.isAnchor) ?? scientist.publications[0];

  const isMethodHighlighted = (method: string) =>
    activeFilterLabels.some(
      (label) =>
        label.toLowerCase().includes(method.toLowerCase().slice(0, 10)) ||
        method.toLowerCase().includes(label.toLowerCase().slice(0, 10))
    );

  // =========================================================================
  // COLLAPSED (COMPACT ROW) VIEW — Ultra-fast LinkedIn-style scannable triage
  // =========================================================================
  if (isCollapsed) {
    return (
      <article
        data-testid={`candidate-card-${scientist.id}`}
        data-collapsed="true"
        className={`group bg-white rounded-xl border transition-all px-4 py-3 flex items-center gap-3 ${
          isActivePeek
            ? 'border-primary-500 ring-2 ring-primary-500/15'
            : isSelected
              ? 'border-primary-300 bg-primary-50/20'
              : 'border-gray-200 hover:border-gray-300'
        } ${isHidden ? 'opacity-65' : ''}`}
      >
        <input
          type="checkbox"
          checked={isSelected}
          onChange={onToggleSelect}
          aria-label={`Select ${scientist.name}`}
          className="w-4 h-4 rounded border-gray-300 text-primary-500 focus:ring-primary-500 cursor-pointer shrink-0"
        />

        {/* Avatar + ORCID dot */}
        <div className="relative shrink-0">
          <div
            className={`w-9 h-9 rounded-full flex items-center justify-center text-xs font-semibold ${scientist.avatarTone}`}
          >
            {scientist.initials}
          </div>
          {scientist.orcidVerified && (
            <span
              title={`ORCID Verified · ${scientist.orcidId}`}
              className="absolute -bottom-0.5 -right-0.5 w-3.5 h-3.5 rounded-full bg-orcid-500 text-white text-[8px] font-bold flex items-center justify-center ring-2 ring-white"
            >
              iD
            </span>
          )}
        </div>

        {/* Name + Affiliation */}
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2 min-w-0">
            <button
              type="button"
              onClick={onOpenDossier}
              className="text-sm font-semibold text-gray-900 hover:text-primary-600 transition-colors shrink-0"
            >
              {scientist.name}, {scientist.credentials}
            </button>
            {scientist.justAdded && (
              <span className="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded text-[10px] font-semibold bg-primary-100 text-primary-800 shrink-0">
                <Sparkles className="w-2.5 h-2.5" />
                Added
              </span>
            )}
            <span className="text-xs text-gray-300 hidden sm:inline shrink-0">·</span>
            <span className="text-xs text-gray-600 truncate hidden sm:inline min-w-0">
              {scientist.currentRole},{' '}
              <span className="font-medium text-gray-800">{scientist.institution}</span>
            </span>
          </div>
          <div className="mt-0.5 flex items-center gap-2 text-[11px] text-gray-500 min-w-0">
            <span className="inline-flex items-center gap-1 shrink-0">
              <MapPin className="w-3 h-3 text-gray-400" />
              {scientist.location}
            </span>
            <span className="text-gray-300 shrink-0">·</span>
            <span className="truncate">{scientist.matchedMethods.slice(0, 2).join(' · ')}</span>
          </div>
        </div>

        {/* Compact Metric Pills */}
        <div className="hidden md:flex items-center gap-3 shrink-0">
          <span className="px-2 py-0.5 rounded-full text-xs font-mono font-semibold bg-primary-50 text-primary-700 border border-primary-200 tabular-nums whitespace-nowrap">
            {scientist.matchScore}%
          </span>
          <span className="text-xs font-mono text-gray-700 tabular-nums w-11 text-right whitespace-nowrap">
            h-{scientist.hIndex}
          </span>
          <span className="text-xs font-mono text-gray-500 tabular-nums w-20 text-right whitespace-nowrap">
            {scientist.citations5y.toLocaleString()} cit.
          </span>
        </div>

        {/* Compact Row Actions */}
        <div className="flex items-center gap-1 shrink-0">
          <button
            type="button"
            onClick={onToggleShortlist}
            title={isShortlisted ? 'Remove from Shortlist' : 'Shortlist Scientist'}
            className={`h-8 px-2.5 rounded-lg text-xs font-medium inline-flex items-center gap-1 border transition-colors ${
              isShortlisted
                ? 'bg-primary-500 text-white border-primary-500 hover:bg-primary-600'
                : 'bg-white text-gray-700 border-gray-300 hover:bg-gray-50'
            }`}
          >
            {isShortlisted ? (
              <BookmarkCheck className="w-3.5 h-3.5" />
            ) : (
              <Bookmark className="w-3.5 h-3.5" />
            )}
            <span className="hidden xl:inline">{isShortlisted ? 'Shortlisted' : 'Shortlist'}</span>
          </button>

          <button
            type="button"
            onClick={onOpenDossier}
            title="Open Scientific Dossier"
            className={`h-8 w-8 rounded-lg inline-flex items-center justify-center border transition-colors ${
              isActivePeek
                ? 'bg-primary-50 text-primary-700 border-primary-300'
                : 'bg-white text-gray-500 border-gray-200 hover:text-primary-600 hover:border-primary-200 hover:bg-primary-50/40'
            }`}
          >
            <PanelRightOpen className="w-4 h-4" />
          </button>

          <button
            type="button"
            onClick={onToggleCollapse}
            title="Expand card"
            aria-label={`Expand ${scientist.name}`}
            className="h-8 w-8 rounded-lg inline-flex items-center justify-center text-gray-400 hover:text-gray-700 hover:bg-gray-100 transition-colors"
          >
            <ChevronDown className="w-4 h-4" />
          </button>
        </div>
      </article>
    );
  }

  // =========================================================================
  // EXPANDED CARD VIEW — Familiar LinkedIn Recruiter structure, upgraded for science
  // =========================================================================
  return (
    <article
      data-testid={`candidate-card-${scientist.id}`}
      data-collapsed="false"
      className={`bg-white rounded-xl border transition-all shadow-subtle hover:shadow-card ${
        isActivePeek
          ? 'border-primary-500 ring-2 ring-primary-500/15'
          : isSelected
            ? 'border-primary-300 bg-primary-50/10'
            : 'border-gray-200 hover:border-gray-300'
      } ${isHidden ? 'opacity-65' : ''}`}
    >
      <div className="p-5">
        {/* Top Row: Identity + Match Score + Primary Triage Actions */}
        <div className="flex items-start justify-between gap-4">
          <div className="flex items-start gap-3.5 min-w-0">
            <input
              type="checkbox"
              checked={isSelected}
              onChange={onToggleSelect}
              aria-label={`Select ${scientist.name}`}
              className="mt-2.5 w-4 h-4 rounded border-gray-300 text-primary-500 focus:ring-primary-500 cursor-pointer shrink-0"
            />

            <div className="relative shrink-0 mt-0.5">
              <div
                className={`w-11 h-11 rounded-full flex items-center justify-center text-sm font-semibold ${scientist.avatarTone}`}
              >
                {scientist.initials}
              </div>
              {scientist.orcidVerified && (
                <span
                  title={`ORCID Verified · ${scientist.orcidId}`}
                  className="absolute -bottom-0.5 -right-0.5 w-4 h-4 rounded-full bg-orcid-500 text-white text-[9px] font-bold flex items-center justify-center ring-2 ring-white"
                >
                  iD
                </span>
              )}
            </div>

            <div className="min-w-0">
              <div className="flex items-center gap-2 flex-wrap">
                <button
                  type="button"
                  onClick={onOpenDossier}
                  className="text-[16px] font-semibold text-gray-900 hover:text-primary-600 transition-colors text-left"
                >
                  {scientist.name}, {scientist.credentials}
                </button>
                <span className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-mono font-semibold bg-primary-50 text-primary-700 border border-primary-200 tabular-nums">
                  {scientist.matchScore}% match
                </span>
                {scientist.justAdded && (
                  <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-medium bg-emerald-50 text-emerald-800 border border-emerald-200">
                    <Sparkles className="w-3 h-3" />
                    Just added
                  </span>
                )}
              </div>

              <p className="text-sm text-gray-800 mt-0.5">
                <span className="font-medium">{scientist.currentRole}</span>
                <span className="text-gray-400"> · </span>
                <span>{scientist.institution}</span>
                {scientist.labName && (
                  <span className="text-gray-500"> ({scientist.labName})</span>
                )}
              </p>

              <div className="mt-1 flex items-center gap-2.5 flex-wrap text-xs text-gray-500">
                <span className="inline-flex items-center gap-1">
                  <MapPin className="w-3.5 h-3.5 text-gray-400" />
                  {scientist.location}
                </span>
                <span className="text-gray-300">·</span>
                <span className="inline-flex items-center px-2 py-0.5 rounded-md bg-gray-100 text-gray-700 font-medium text-[11px]">
                  {scientist.careerStage}
                </span>
                {scientist.orcidVerified && (
                  <>
                    <span className="text-gray-300">·</span>
                    <span className="inline-flex items-center gap-1 text-[11px] font-mono text-orcid-600">
                      ORCID {scientist.orcidId}
                    </span>
                  </>
                )}
              </div>
            </div>
          </div>

          {/* Right Action Cluster */}
          <div className="flex items-center gap-1.5 shrink-0">
            <button
              type="button"
              onClick={onToggleShortlist}
              className={`h-8 px-3 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 border transition-colors ${
                isShortlisted
                  ? 'bg-primary-500 text-white border-primary-500 hover:bg-primary-600'
                  : 'bg-white text-gray-700 border-gray-300 hover:bg-gray-50'
              }`}
            >
              {isShortlisted ? (
                <>
                  <BookmarkCheck className="w-3.5 h-3.5" />
                  Shortlisted
                </>
              ) : (
                <>
                  <Bookmark className="w-3.5 h-3.5" />
                  Shortlist
                </>
              )}
            </button>

            <button
              type="button"
              onClick={onToggleHide}
              title={isHidden ? 'Restore candidate' : 'Hide from results'}
              className={`h-8 w-8 rounded-lg inline-flex items-center justify-center border transition-colors ${
                isHidden
                  ? 'bg-gray-100 text-gray-800 border-gray-300'
                  : 'bg-white text-gray-400 border-gray-200 hover:text-gray-700 hover:bg-gray-50'
              }`}
            >
              <EyeOff className="w-3.5 h-3.5" />
            </button>

            <button
              type="button"
              onClick={onToggleCollapse}
              title="Collapse card"
              aria-label={`Collapse ${scientist.name}`}
              className="h-8 w-8 rounded-lg inline-flex items-center justify-center text-gray-400 hover:text-gray-700 hover:bg-gray-100 transition-colors"
            >
              <ChevronUp className="w-4 h-4" />
            </button>
          </div>
        </div>

        {/* Body Indented to Align with Name */}
        <div className="mt-3.5 pl-0 sm:pl-[74px] space-y-3.5">
          {/* Transition Signal (when applicable) */}
          {scientist.transitionSignal && (
            <div className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-md bg-amber-50 border border-amber-200/80 text-xs font-medium text-amber-900">
              <span className="w-1.5 h-1.5 rounded-full bg-amber-500 shrink-0" />
              {scientist.transitionSignal}
            </div>
          )}

          {/* Concise Scientific Evidence Summary */}
          <p className="text-[13.5px] leading-relaxed text-gray-700">
            {scientist.evidenceSummary}
          </p>

          {/* LinkedIn Recruiter-Familiar Career & Academic Pedigree Block */}
          <div className="space-y-1.5 text-xs">
            {scientist.careerHistory.slice(0, 2).map((item, idx) => (
              <div key={`${scientist.id}-hist-${idx}`} className="flex items-start gap-2 text-gray-600">
                {idx === 0 ? (
                  <Briefcase className="w-3.5 h-3.5 text-gray-400 mt-0.5 shrink-0" />
                ) : (
                  <GraduationCap className="w-3.5 h-3.5 text-gray-400 mt-0.5 shrink-0" />
                )}
                <div className="min-w-0">
                  <span className="font-medium text-gray-900">{item.role}</span>
                  <span> at {item.organization}</span>
                  {item.advisor && (
                    <span className="text-gray-500"> · Advisor: {item.advisor}</span>
                  )}
                  <span className="text-gray-400 ml-1.5 font-mono text-[11px]">{item.period}</span>
                </div>
              </div>
            ))}
          </div>

          {/* Research Impact Strip — Tabular Mono Metrics */}
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 py-2.5 px-3 rounded-lg bg-gray-50/90 border border-gray-100">
            <div>
              <span className="block text-[10px] font-medium uppercase tracking-wider text-gray-500">
                h-index
              </span>
              <span className="text-sm font-semibold font-mono text-gray-900 tabular-nums">
                {scientist.hIndex}
              </span>
            </div>
            <div>
              <span className="block text-[10px] font-medium uppercase tracking-wider text-gray-500">
                Citations (5y)
              </span>
              <span className="text-sm font-semibold font-mono text-gray-900 tabular-nums">
                {scientist.citations5y.toLocaleString()}
                <span className="text-[11px] font-normal text-emerald-700 ml-1">
                  +{scientist.citationVelocity}/yr
                </span>
              </span>
            </div>
            <div>
              <span className="block text-[10px] font-medium uppercase tracking-wider text-gray-500">
                1st / Last Author
              </span>
              <span className="text-sm font-semibold font-mono text-gray-900 tabular-nums">
                {scientist.firstOrLastAuthorCount} papers
              </span>
            </div>
            <div>
              <span className="block text-[10px] font-medium uppercase tracking-wider text-gray-500">
                Patents & Grants
              </span>
              <span className="text-sm font-semibold font-mono text-gray-900 tabular-nums">
                {scientist.patentsCount} {scientist.patentsCount === 1 ? 'patent' : 'patents'}
              </span>
            </div>
          </div>

          {/* Matched Criteria + Secondary Techniques */}
          <div className="flex flex-wrap gap-1.5">
            {scientist.matchedMethods.map((method) => {
              const highlighted = isMethodHighlighted(method);
              return (
                <span
                  key={method}
                  className={`inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-medium border ${
                    highlighted
                      ? 'bg-primary-50 text-primary-800 border-primary-200'
                      : 'bg-gray-100 text-gray-700 border-gray-200'
                  }`}
                >
                  {method}
                </span>
              );
            })}
            {scientist.secondaryTags.slice(0, 3).map((tag) => (
              <span
                key={tag}
                className="inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-medium bg-white text-gray-600 border border-gray-200"
              >
                {tag}
              </span>
            ))}
          </div>

          {/* Anchor Paper + Open Deep Dossier Footer */}
          {anchorPaper && (
            <div className="pt-3 border-t border-gray-100 flex flex-col sm:flex-row sm:items-center justify-between gap-2.5">
              <div className="flex items-start gap-2 min-w-0">
                <FileText className="w-3.5 h-3.5 text-primary-500 mt-0.5 shrink-0" />
                <div className="min-w-0 text-xs">
                  <span className="font-medium text-gray-800 line-clamp-1">
                    “{anchorPaper.title}”
                  </span>
                  <span className="text-gray-500">
                    {anchorPaper.journal} ({anchorPaper.year}) ·{' '}
                    <span className="font-medium text-gray-700">{anchorPaper.authorRole}</span> ·{' '}
                    <span className="font-mono">{anchorPaper.citations} cit.</span>
                  </span>
                </div>
              </div>

              <div className="flex items-center gap-2 shrink-0">
                {scientist.teamNotes.length > 0 && (
                  <button
                    type="button"
                    onClick={onOpenDossier}
                    className="inline-flex items-center gap-1 px-2 py-1 rounded-md text-xs font-medium text-gray-600 hover:bg-gray-100 transition-colors"
                    title="View team notes in dossier"
                  >
                    <MessageSquare className="w-3.5 h-3.5 text-gray-400" />
                    {scientist.teamNotes.length}
                  </button>
                )}
                <button
                  type="button"
                  onClick={onOpenDossier}
                  data-testid={`open-dossier-${scientist.id}`}
                  className={`inline-flex items-center gap-1.5 h-7 px-2.5 rounded-lg text-xs font-medium border transition-colors ${
                    isActivePeek
                      ? 'bg-primary-50 text-primary-700 border-primary-300'
                      : 'bg-white text-primary-600 border-primary-200 hover:bg-primary-50'
                  }`}
                >
                  <PanelRightOpen className="w-3.5 h-3.5" />
                  Inspect Dossier
                </button>
              </div>
            </div>
          )}
        </div>
      </div>
    </article>
  );
}
