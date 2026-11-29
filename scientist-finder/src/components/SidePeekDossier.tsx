import { FormEvent, useState } from 'react';
import {
  AlertTriangle,
  Award,
  Bookmark,
  BookmarkCheck,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Copy,
  FileText,
  FlaskConical,
  GitBranch,
  Lock,
  MessageSquare,
  MinusCircle,
  Plus,
  Send,
  Users,
  X,
} from 'lucide-react';
import { CURRENT_USER } from '../data/organization';
import { CoAuthorNode, Scientist, TeamNote } from '../types';

type DossierTab = 'evidence' | 'publications' | 'network' | 'notes';

interface SidePeekDossierProps {
  scientist: Scientist;
  clientName: string;
  currentIndex: number;
  totalCount: number;
  onClose: () => void;
  onNavigate: (direction: 'prev' | 'next') => void;
  onToggleShortlist: () => void;
  onAddNote: (scientistId: string, note: Omit<TeamNote, 'id'>) => void;
  onAddCoAuthorToProject: (coAuthor: CoAuthorNode) => void;
}

/**
 * Differentiated Deep Scientific Diligence Drawer.
 * Intentionally avoids repeating the feed card summary; instead surfaces
 * verification matrices, diligence risks, tailored screening questions,
 * extracted paper methods, patent/grant ledgers, co-author lineage, and team notes.
 */
export function SidePeekDossier({
  scientist,
  clientName,
  currentIndex,
  totalCount,
  onClose,
  onNavigate,
  onToggleShortlist,
  onAddNote,
  onAddCoAuthorToProject,
}: SidePeekDossierProps) {
  const [activeTab, setActiveTab] = useState<DossierTab>('evidence');
  const [copiedQuestionIdx, setCopiedQuestionIdx] = useState<number | null>(null);
  const [noteText, setNoteText] = useState('');
  const [noteVisibility, setNoteVisibility] = useState<'internal' | 'shared'>('internal');

  const isShortlisted = scientist.status === 'shortlisted';

  const handleCopyQuestion = (text: string, idx: number) => {
    navigator.clipboard?.writeText(text).catch(() => {});
    setCopiedQuestionIdx(idx);
    window.setTimeout(() => setCopiedQuestionIdx(null), 1800);
  };

  const handlePostNote = (e: FormEvent) => {
    e.preventDefault();
    const trimmed = noteText.trim();
    if (!trimmed) return;
    onAddNote(scientist.id, {
      authorName: CURRENT_USER.name,
      authorInitials: CURRENT_USER.initials,
      authorOrg: CURRENT_USER.organizationShort,
      isExternal: false,
      timestamp: 'Just now',
      body: trimmed,
      visibility: noteVisibility,
    });
    setNoteText('');
  };

  // Provide realistic derived fallbacks for secondary projects if arrays are minimal
  const criteriaChecks =
    scientist.criteriaChecks.length > 0
      ? scientist.criteriaChecks
      : [
          {
            criterion: scientist.matchedMethods[0] ?? 'Core Domain Fit',
            status: 'verified' as const,
            evidence: `Peer-reviewed output in ${scientist.publications[0]?.journal ?? 'top-tier journal'} (${scientist.publications[0]?.year ?? 2024}).`,
          },
          {
            criterion: 'Independent Technical Ownership',
            status: 'verified' as const,
            evidence: `${scientist.firstOrLastAuthorCount} first/senior-author papers with ${scientist.citationVelocity}/yr recent citation velocity.`,
          },
          {
            criterion: 'Industry / Translational Readiness',
            status: 'partial' as const,
            evidence: `${scientist.patentsCount} patent filings on record; confirm timeline & team-leadership preferences during initial diligence.`,
          },
        ];

  const diligenceRisks =
    scientist.diligenceRisks.length > 0
      ? scientist.diligenceRisks
      : [
          'Verify whether candidate prefers hands-on wet-lab / modeling IC work vs. leading a multi-scientist functional team.',
          'Confirm patent assignment and non-compete boundaries with current institution or employer.',
        ];

  const screeningQuestions =
    scientist.screeningQuestions.length > 0
      ? scientist.screeningQuestions
      : [
          `In your ${scientist.publications[0]?.year ?? 2024} ${scientist.publications[0]?.journal ?? 'recent'} study, which experimental parameter had the sharpest sensitivity when scaling beyond bench validation?`,
          'What analytical failure modes did you hit first, and how would you redesign the platform in a biotech setting?',
        ];

  return (
    <aside
      aria-label="Scientific Dossier Side Peek"
      data-testid="side-peek-dossier"
      className="fixed inset-y-0 right-0 z-40 w-full sm:w-[500px] lg:w-[540px] bg-white border-l border-gray-200 shadow-drawer flex flex-col animate-slide-in-right"
    >
      {/* Compact Sticky Dossier Header (no duplicate full bio!) */}
      <div className="px-5 py-3.5 border-b border-gray-200 bg-white shrink-0">
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-2 text-xs text-gray-500">
            <span className="font-mono font-medium text-gray-700 tabular-nums">
              {currentIndex + 1} / {totalCount}
            </span>
            <div className="inline-flex items-center rounded-md border border-gray-200 overflow-hidden">
              <button
                type="button"
                onClick={() => onNavigate('prev')}
                disabled={currentIndex <= 0}
                title="Previous scientist (K)"
                className="p-1 hover:bg-gray-100 disabled:opacity-35 text-gray-600 transition-colors"
              >
                <ChevronUp className="w-3.5 h-3.5" />
              </button>
              <button
                type="button"
                onClick={() => onNavigate('next')}
                disabled={currentIndex >= totalCount - 1}
                title="Next scientist (J)"
                className="p-1 border-l border-gray-200 hover:bg-gray-100 disabled:opacity-35 text-gray-600 transition-colors"
              >
                <ChevronDown className="w-3.5 h-3.5" />
              </button>
            </div>
            <span className="text-[11px] font-semibold uppercase tracking-wider text-primary-600 ml-1">
              Deep Dossier
            </span>
          </div>

          <div className="flex items-center gap-2">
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
              onClick={onClose}
              aria-label="Close dossier"
              className="h-8 w-8 rounded-lg inline-flex items-center justify-center border border-gray-200 text-gray-600 hover:text-gray-900 hover:bg-gray-100 transition-colors"
            >
              <X className="w-4 h-4" />
            </button>
          </div>
        </div>

        <div className="mt-2.5 flex items-baseline justify-between gap-3">
          <div className="min-w-0">
            <h2 className="text-base font-semibold text-gray-900 truncate">
              {scientist.name}, {scientist.credentials}
            </h2>
            <p className="text-xs text-gray-500 truncate">
              {scientist.currentRole} · {scientist.institution}
            </p>
          </div>
          <span className="text-xs font-mono font-semibold text-primary-700 bg-primary-50 border border-primary-200 px-2 py-0.5 rounded-full shrink-0 tabular-nums">
            {scientist.matchScore}% fit
          </span>
        </div>

        {/* 4 Differentiated Diligence Tabs */}
        <div className="mt-3.5 -mb-3.5 flex items-center gap-1 overflow-x-auto">
          {(
            [
              { id: 'evidence', label: 'Evidence & Fit', icon: FlaskConical },
              {
                id: 'publications',
                label: `Papers & IP (${scientist.publications.length + scientist.patentsAndGrants.length})`,
                icon: FileText,
              },
              { id: 'network', label: 'Lab Network', icon: GitBranch },
              {
                id: 'notes',
                label: `Notes (${scientist.teamNotes.length})`,
                icon: MessageSquare,
              },
            ] as const
          ).map((tab) => {
            const Icon = tab.icon;
            const active = activeTab === tab.id;
            return (
              <button
                key={tab.id}
                type="button"
                onClick={() => setActiveTab(tab.id)}
                className={`inline-flex items-center gap-1.5 px-3 py-2 text-xs font-medium border-b-2 whitespace-nowrap transition-colors ${
                  active
                    ? 'border-primary-500 text-primary-700'
                    : 'border-transparent text-gray-500 hover:text-gray-800'
                }`}
              >
                <Icon className="w-3.5 h-3.5" />
                {tab.label}
              </button>
            );
          })}
        </div>
      </div>

      {/* Scrollable Tab Body */}
      <div className="flex-1 overflow-y-auto scrollbar-thin p-5 space-y-5 bg-gray-50/40">
        {/* TAB 1: CRITERIA VERIFICATION, RISKS & SCREENING QUESTIONS */}
        {activeTab === 'evidence' && (
          <>
            <section className="bg-white rounded-xl border border-gray-200 overflow-hidden">
              <div className="px-4 py-2.5 bg-gray-50/80 border-b border-gray-200 flex items-center justify-between">
                <h3 className="text-xs font-semibold uppercase tracking-wider text-gray-600">
                  Criteria Verification Matrix
                </h3>
                <span className="text-[11px] text-gray-500">Grounded in papers & filings</span>
              </div>
              <div className="divide-y divide-gray-100">
                {criteriaChecks.map((check) => (
                  <div key={check.criterion} className="px-4 py-3 flex items-start gap-3">
                    {check.status === 'verified' ? (
                      <CheckCircle2 className="w-4 h-4 text-emerald-600 mt-0.5 shrink-0" />
                    ) : check.status === 'partial' ? (
                      <MinusCircle className="w-4 h-4 text-amber-500 mt-0.5 shrink-0" />
                    ) : (
                      <AlertTriangle className="w-4 h-4 text-red-500 mt-0.5 shrink-0" />
                    )}
                    <div className="min-w-0">
                      <div className="flex items-center gap-2">
                        <span className="text-xs font-semibold text-gray-900">
                          {check.criterion}
                        </span>
                        <span
                          className={`text-[10px] font-semibold uppercase px-1.5 py-0.5 rounded ${
                            check.status === 'verified'
                              ? 'bg-emerald-50 text-emerald-700'
                              : check.status === 'partial'
                                ? 'bg-amber-50 text-amber-700'
                                : 'bg-red-50 text-red-700'
                          }`}
                        >
                          {check.status}
                        </span>
                      </div>
                      <p className="mt-1 text-xs text-gray-600 leading-relaxed">{check.evidence}</p>
                    </div>
                  </div>
                ))}
              </div>
            </section>

            {/* Honest Diligence Risks / Gaps */}
            <section className="bg-amber-50/70 rounded-xl border border-amber-200/90 p-4">
              <h3 className="text-xs font-semibold uppercase tracking-wider text-amber-900 flex items-center gap-1.5">
                <AlertTriangle className="w-3.5 h-3.5 text-amber-600" />
                Diligence Flags to Probe
              </h3>
              <ul className="mt-2.5 space-y-2">
                {diligenceRisks.map((risk, idx) => (
                  <li key={idx} className="text-xs text-amber-950/90 leading-relaxed flex gap-2">
                    <span className="text-amber-500 font-bold">•</span>
                    <span>{risk}</span>
                  </li>
                ))}
              </ul>
            </section>

            {/* Tailored Technical Screening Questions */}
            <section className="bg-white rounded-xl border border-gray-200 p-4">
              <div className="flex items-center justify-between mb-3">
                <h3 className="text-xs font-semibold uppercase tracking-wider text-gray-600">
                  Suggested Technical Screening Questions
                </h3>
                <span className="text-[11px] text-gray-400">From methods sections</span>
              </div>
              <div className="space-y-2.5">
                {screeningQuestions.map((q, idx) => (
                  <div
                    key={idx}
                    className="p-3 rounded-lg bg-gray-50 border border-gray-200/80 flex items-start justify-between gap-2.5"
                  >
                    <p className="text-xs text-gray-800 leading-relaxed">
                      <span className="font-mono font-semibold text-primary-600 mr-1.5">
                        Q{idx + 1}.
                      </span>
                      {q}
                    </p>
                    <button
                      type="button"
                      onClick={() => handleCopyQuestion(q, idx)}
                      title="Copy question"
                      className="p-1.5 rounded-md text-gray-400 hover:text-primary-600 hover:bg-white shrink-0 transition-colors"
                    >
                      {copiedQuestionIdx === idx ? (
                        <Check className="w-3.5 h-3.5 text-emerald-600" />
                      ) : (
                        <Copy className="w-3.5 h-3.5" />
                      )}
                    </button>
                  </div>
                ))}
              </div>
            </section>
          </>
        )}

        {/* TAB 2: PUBLICATIONS WITH EXTRACTED METHODS + PATENTS & GRANTS */}
        {activeTab === 'publications' && (
          <>
            <section className="space-y-3">
              <h3 className="text-xs font-semibold uppercase tracking-wider text-gray-600">
                Key Peer-Reviewed Publications ({scientist.publications.length})
              </h3>
              {scientist.publications.map((pub) => (
                <div
                  key={pub.id}
                  className="bg-white rounded-xl border border-gray-200 p-4 space-y-2.5"
                >
                  <div className="flex items-center justify-between gap-2 flex-wrap">
                    <div className="flex items-center gap-1.5">
                      <span className="px-2 py-0.5 rounded-md text-[11px] font-semibold bg-primary-50 text-primary-800 border border-primary-200">
                        {pub.authorRole}
                      </span>
                      <span className="text-xs font-medium text-gray-700">
                        {pub.journal} · {pub.year}
                      </span>
                    </div>
                    <span className="text-xs font-mono text-gray-600 tabular-nums">
                      {pub.citations} citations
                    </span>
                  </div>

                  <p className="text-sm font-medium text-gray-900 leading-snug">{pub.title}</p>

                  {/* Extracted Wet-Lab / Experimental Methods */}
                  <div className="p-2.5 rounded-lg bg-gray-50 border border-gray-200/70">
                    <span className="block text-[10px] font-semibold uppercase tracking-wider text-gray-500 mb-1">
                      Methods Extracted from Paper
                    </span>
                    <p className="text-xs text-gray-700 leading-relaxed">{pub.methodsExtracted}</p>
                  </div>

                  <p className="text-[11px] font-mono text-gray-400">DOI: {pub.doi}</p>
                </div>
              ))}
            </section>

            {/* Patents & Grants Ledger */}
            <section className="space-y-2.5">
              <h3 className="text-xs font-semibold uppercase tracking-wider text-gray-600 flex items-center gap-1.5">
                <Award className="w-3.5 h-3.5 text-primary-500" />
                Patents & Competitive Grants
              </h3>
              {scientist.patentsAndGrants.length > 0 ? (
                scientist.patentsAndGrants.map((item) => (
                  <div
                    key={item.id}
                    className="bg-white rounded-xl border border-gray-200 p-3.5 flex items-start justify-between gap-3"
                  >
                    <div className="min-w-0">
                      <div className="flex items-center gap-2">
                        <span
                          className={`px-1.5 py-0.5 rounded text-[10px] font-semibold uppercase ${
                            item.kind === 'Patent'
                              ? 'bg-indigo-50 text-indigo-800 border border-indigo-200'
                              : 'bg-emerald-50 text-emerald-800 border border-emerald-200'
                          }`}
                        >
                          {item.kind}
                        </span>
                        <span className="text-xs font-mono font-medium text-gray-700">
                          {item.identifier}
                        </span>
                      </div>
                      <p className="mt-1 text-xs font-medium text-gray-900">{item.title}</p>
                      <p className="mt-0.5 text-[11px] text-gray-500">
                        {item.organization} · {item.year}
                      </p>
                    </div>
                    <span className="text-[11px] font-medium text-gray-700 bg-gray-100 px-2 py-1 rounded-md shrink-0">
                      {item.statusOrAmount}
                    </span>
                  </div>
                ))
              ) : (
                <div className="bg-white rounded-xl border border-gray-200 p-4 text-xs text-gray-600">
                  <p className="font-medium text-gray-800">
                    {scientist.patentsCount} patent filings · {scientist.grantsTotal}
                  </p>
                  <p className="mt-1 text-gray-500">
                    Full USPTO/EPO and NIH RePORTER records indexed under ORCID {scientist.orcidId}.
                  </p>
                </div>
              )}
            </section>
          </>
        )}

        {/* TAB 3: SCIENTIFIC PEDIGREE & CO-AUTHOR NETWORK (With 1-click Add to Project!) */}
        {activeTab === 'network' && (
          <>
            <section className="bg-white rounded-xl border border-gray-200 p-4">
              <h3 className="text-xs font-semibold uppercase tracking-wider text-gray-600 mb-3">
                Scientific Lineage & Training Pedigree
              </h3>
              <div className="space-y-3 relative pl-4 border-l-2 border-primary-200">
                <div>
                  <span className="text-[10px] font-semibold uppercase tracking-wider text-gray-500">
                    PhD Advisor
                  </span>
                  <p className="text-sm font-semibold text-gray-900">
                    {scientist.labLineage.phdAdvisor}
                  </p>
                  <p className="text-xs text-gray-500">{scientist.labLineage.phdInstitution}</p>
                </div>
                {scientist.labLineage.postdocPi && (
                  <div>
                    <span className="text-[10px] font-semibold uppercase tracking-wider text-primary-600">
                      Postdoctoral PI
                    </span>
                    <p className="text-sm font-semibold text-gray-900">
                      {scientist.labLineage.postdocPi}
                    </p>
                    <p className="text-xs text-gray-500">
                      {scientist.labLineage.postdocInstitution}
                    </p>
                  </div>
                )}
              </div>
              <p className="mt-3 pt-3 border-t border-gray-100 text-[11px] text-gray-500">
                Useful for back-channel scientific references and identifying adjacent talent trained on the same wet-lab protocols.
              </p>
            </section>

            <section className="bg-white rounded-xl border border-gray-200 overflow-hidden">
              <div className="px-4 py-3 border-b border-gray-200 flex items-center justify-between">
                <h3 className="text-xs font-semibold uppercase tracking-wider text-gray-600 flex items-center gap-1.5">
                  <Users className="w-3.5 h-3.5 text-primary-500" />
                  Frequent Co-Authors & Lab Peers
                </h3>
                <span className="text-[11px] text-gray-400">Expand search from graph</span>
              </div>
              {scientist.coAuthors.length > 0 ? (
                <div className="divide-y divide-gray-100">
                  {scientist.coAuthors.map((peer) => (
                    <div
                      key={peer.id}
                      className="px-4 py-3 flex items-center justify-between gap-3"
                    >
                      <div className="min-w-0">
                        <div className="flex items-center gap-2">
                          <span className="text-xs font-semibold text-gray-900 truncate">
                            {peer.name}
                          </span>
                          <span className="px-1.5 py-0.5 rounded text-[10px] font-medium bg-gray-100 text-gray-600">
                            {peer.relationship}
                          </span>
                        </div>
                        <p className="text-[11px] text-gray-500 mt-0.5 truncate">
                          {peer.title} · {peer.institution}
                        </p>
                        <p className="text-[11px] font-mono text-gray-400 mt-0.5">
                          {peer.sharedPapers} shared papers · h-index {peer.hIndex}
                        </p>
                      </div>

                      {peer.alreadyInProject ? (
                        <span className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg text-[11px] font-medium bg-gray-100 text-gray-600 shrink-0">
                          <Check className="w-3 h-3 text-emerald-600" />
                          In project
                        </span>
                      ) : (
                        <button
                          type="button"
                          onClick={() => onAddCoAuthorToProject(peer)}
                          className="inline-flex items-center gap-1 h-7 px-2.5 rounded-lg text-xs font-medium text-primary-700 bg-primary-50 hover:bg-primary-100 border border-primary-200 shrink-0 transition-colors"
                        >
                          <Plus className="w-3 h-3" />
                          Add to Project
                        </button>
                      )}
                    </div>
                  ))}
                </div>
              ) : (
                <div className="p-4 text-xs text-gray-500">
                  Co-author graph indexed from {scientist.publications.length} recent publications. Use{' '}
                  <span className="font-medium text-gray-700">+ Add Scientists → Expand with AI</span>{' '}
                  to pull co-authors across your entire shortlist.
                </div>
              )}
            </section>
          </>
        )}

        {/* TAB 4: COLLABORATIVE RECRUITER & HIRING MANAGER NOTES */}
        {activeTab === 'notes' && (
          <div className="space-y-4">
            {/* Note Composer */}
            <form
              onSubmit={handlePostNote}
              className="bg-white rounded-xl border border-gray-200 p-3.5 space-y-2.5"
            >
              <textarea
                rows={3}
                value={noteText}
                onChange={(e) => setNoteText(e.target.value)}
                placeholder={`Add diligence notes for ${CURRENT_USER.organizationShort} or ${clientName}...`}
                className="w-full text-xs text-gray-900 placeholder:text-gray-400 resize-none focus:outline-none"
              />
              <div className="pt-2 border-t border-gray-100 flex items-center justify-between gap-2 flex-wrap">
                <div className="inline-flex items-center p-0.5 rounded-lg bg-gray-100 border border-gray-200 text-[11px]">
                  <button
                    type="button"
                    onClick={() => setNoteVisibility('internal')}
                    className={`inline-flex items-center gap-1 px-2 py-1 rounded-md font-medium transition-colors ${
                      noteVisibility === 'internal'
                        ? 'bg-white text-gray-900 shadow-subtle'
                        : 'text-gray-600'
                    }`}
                  >
                    <Lock className="w-3 h-3" />
                    Helix & Co. Only
                  </button>
                  <button
                    type="button"
                    onClick={() => setNoteVisibility('shared')}
                    className={`inline-flex items-center gap-1 px-2 py-1 rounded-md font-medium transition-colors ${
                      noteVisibility === 'shared'
                        ? 'bg-white text-primary-700 shadow-subtle'
                        : 'text-gray-600'
                    }`}
                  >
                    <Users className="w-3 h-3" />
                    Share with {clientName}
                  </button>
                </div>

                <button
                  type="submit"
                  disabled={!noteText.trim()}
                  className="inline-flex items-center gap-1.5 h-7 px-3 rounded-lg bg-primary-500 hover:bg-primary-600 disabled:opacity-45 text-white text-xs font-medium transition-colors"
                >
                  <Send className="w-3 h-3" />
                  Post Note
                </button>
              </div>
            </form>

            {/* Existing Notes Thread */}
            {scientist.teamNotes.length > 0 ? (
              <div className="space-y-2.5">
                {scientist.teamNotes.map((note) => (
                  <div
                    key={note.id}
                    className="bg-white rounded-xl border border-gray-200 p-3.5 space-y-2"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex items-center gap-2 min-w-0">
                        <div
                          className={`w-6 h-6 rounded-full flex items-center justify-center text-[10px] font-semibold shrink-0 ${
                            note.isExternal
                              ? 'bg-amber-700 text-white'
                              : 'bg-primary-600 text-white'
                          }`}
                        >
                          {note.authorInitials}
                        </div>
                        <span className="text-xs font-semibold text-gray-900 truncate">
                          {note.authorName}
                        </span>
                        <span className="text-[11px] text-gray-500 truncate">
                          · {note.authorOrg}
                        </span>
                      </div>
                      <span
                        className={`px-1.5 py-0.5 rounded text-[10px] font-medium shrink-0 ${
                          note.visibility === 'internal'
                            ? 'bg-gray-100 text-gray-600'
                            : 'bg-amber-50 text-amber-800 border border-amber-200'
                        }`}
                      >
                        {note.visibility === 'internal' ? 'Internal' : 'Client Visible'}
                      </span>
                    </div>
                    <p className="text-xs text-gray-700 leading-relaxed">{note.body}</p>
                    <p className="text-[10px] text-gray-400">{note.timestamp}</p>
                  </div>
                ))}
              </div>
            ) : (
              <div className="bg-white rounded-xl border border-dashed border-gray-300 p-6 text-center">
                <p className="text-xs font-medium text-gray-700">No evaluation notes yet</p>
                <p className="text-[11px] text-gray-500 mt-1">
                  Share diligence context with your recruiting pod or {clientName} hiring managers.
                </p>
              </div>
            )}
          </div>
        )}
      </div>
    </aside>
  );
}
