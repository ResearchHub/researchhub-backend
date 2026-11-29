import { FormEvent, useState } from 'react';
import { Check, Copy, Globe, Link2, Mail, ShieldCheck, Trash2, UserPlus, X } from 'lucide-react';
import { CURRENT_USER, FIRM_TEAM } from '../data/organization';
import { Collaborator, Project } from '../types';

interface ShareProjectModalProps {
  project: Project;
  onClose: () => void;
  onInviteCollaborator: (projectId: string, collaborator: Collaborator) => void;
  onUpdatePermission: (
    projectId: string,
    collaboratorId: string,
    permission: Collaborator['permission']
  ) => void;
  onRemoveCollaborator: (projectId: string, collaboratorId: string) => void;
}

export function ShareProjectModal({
  project,
  onClose,
  onInviteCollaborator,
  onUpdatePermission,
  onRemoveCollaborator,
}: ShareProjectModalProps) {
  const [email, setEmail] = useState('');
  const [permission, setPermission] = useState<Collaborator['permission']>('Commenter');
  const [allowExternalShortlist, setAllowExternalShortlist] = useState(true);
  const [copiedLink, setCopiedLink] = useState(false);

  const existingIds = new Set(project.collaborators.map((c) => c.id));
  const suggestedTeammates = FIRM_TEAM.filter((m) => !existingIds.has(m.id));

  const handleInviteSubmit = (e: FormEvent) => {
    e.preventDefault();
    const trimmed = email.trim();
    if (!trimmed || !trimmed.includes('@')) return;

    const isInternal = trimmed.toLowerCase().endsWith('@helixsearch.bio');
    const localPart = trimmed.split('@')[0];
    const displayName = localPart
      .split(/[._-]/)
      .filter(Boolean)
      .map((s) => s.charAt(0).toUpperCase() + s.slice(1))
      .join(' ');
    const initials = displayName
      .split(' ')
      .map((w) => w[0])
      .join('')
      .slice(0, 2)
      .toUpperCase();

    onInviteCollaborator(project.id, {
      id: `inv-${Date.now()}`,
      name: displayName || trimmed,
      initials: initials || 'IN',
      role: isInternal ? 'Recruiter' : 'External Collaborator',
      organization: isInternal ? CURRENT_USER.organization : project.clientName,
      email: trimmed,
      permission,
      isExternal: !isInternal,
      avatarBg: isInternal ? 'bg-indigo-700 text-white' : 'bg-amber-700 text-white',
    });
    setEmail('');
  };

  const handleCopyLink = () => {
    const shareUrl = `https://finder.researchhub.com/projects/${project.id}?share=helix-team`;
    navigator.clipboard?.writeText(shareUrl).catch(() => {});
    setCopiedLink(true);
    window.setTimeout(() => setCopiedLink(false), 2000);
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-gray-900/45 backdrop-blur-[2px]"
      role="dialog"
      aria-modal="true"
      aria-labelledby="share-modal-title"
      data-testid="share-project-modal"
      onClick={onClose}
    >
      <div
        className="w-full max-w-lg bg-white rounded-2xl border border-gray-200 shadow-popover overflow-hidden animate-menu-in"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="px-6 pt-5 pb-4 border-b border-gray-200 flex items-start justify-between gap-4">
          <div className="min-w-0">
            <h2 id="share-modal-title" className="text-base font-semibold text-gray-900">
              Share & Collaborate
            </h2>
            <p className="text-xs text-gray-500 mt-0.5 truncate">{project.title}</p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close share modal"
            className="p-1.5 rounded-lg text-gray-400 hover:text-gray-700 hover:bg-gray-100 transition-colors"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="p-6 space-y-5">
          {/* Invite Input Row */}
          <form onSubmit={handleInviteSubmit} className="space-y-2.5">
            <label className="block text-xs font-semibold text-gray-800">
              Invite a {CURRENT_USER.organizationShort} teammate or external hiring partner
            </label>
            <div className="flex items-center gap-2">
              <div className="relative flex-1">
                <Mail className="w-3.5 h-3.5 text-gray-400 absolute left-3 top-1/2 -translate-y-1/2" />
                <input
                  type="email"
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                  placeholder="colleague@helixsearch.bio or hiring@client.bio"
                  className="w-full h-9 pl-8 pr-3 text-xs bg-white border border-gray-300 rounded-lg text-gray-900 placeholder:text-gray-400 focus:outline-none focus:border-primary-500 focus:ring-2 focus:ring-primary-500/20"
                />
              </div>
              <select
                value={permission}
                onChange={(e) => setPermission(e.target.value as Collaborator['permission'])}
                className="h-9 px-2.5 text-xs font-medium bg-white border border-gray-300 rounded-lg text-gray-700 focus:outline-none focus:border-primary-500"
              >
                <option value="Editor">Editor</option>
                <option value="Commenter">Commenter</option>
                <option value="Viewer">Viewer</option>
              </select>
              <button
                type="submit"
                disabled={!email.trim()}
                className="inline-flex items-center gap-1 h-9 px-3.5 rounded-lg bg-primary-500 hover:bg-primary-600 disabled:opacity-45 text-white text-xs font-medium transition-colors shrink-0"
              >
                <UserPlus className="w-3.5 h-3.5" />
                Invite
              </button>
            </div>

            {suggestedTeammates.length > 0 && (
              <div className="flex items-center gap-1.5 flex-wrap pt-0.5">
                <span className="text-[11px] text-gray-500">Quick add from Helix & Co.:</span>
                {suggestedTeammates.map((member) => (
                  <button
                    key={member.id}
                    type="button"
                    onClick={() => onInviteCollaborator(project.id, member)}
                    className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-medium bg-gray-100 hover:bg-primary-50 hover:text-primary-700 text-gray-700 border border-gray-200 transition-colors"
                  >
                    + {member.name}
                  </button>
                ))}
              </div>
            )}
          </form>

          {/* Current Collaborators */}
          <div>
            <p className="text-xs font-semibold text-gray-800 mb-2.5">
              People with access ({project.collaborators.length})
            </p>
            <div className="space-y-2 max-h-56 overflow-y-auto scrollbar-thin">
              {project.collaborators.map((collab) => (
                <div
                  key={collab.id}
                  className="flex items-center justify-between gap-3 py-1.5"
                >
                  <div className="flex items-center gap-2.5 min-w-0">
                    <div
                      className={`w-8 h-8 rounded-full flex items-center justify-center text-xs font-semibold shrink-0 ${collab.avatarBg}`}
                    >
                      {collab.initials}
                    </div>
                    <div className="min-w-0">
                      <div className="flex items-center gap-1.5">
                        <span className="text-xs font-semibold text-gray-900 truncate">
                          {collab.name}
                        </span>
                        {collab.isExternal && (
                          <span className="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded text-[10px] font-semibold bg-amber-50 text-amber-800 border border-amber-200 shrink-0">
                            <Globe className="w-2.5 h-2.5" />
                            External
                          </span>
                        )}
                      </div>
                      <p className="text-[11px] text-gray-500 truncate">
                        {collab.organization} · {collab.email}
                      </p>
                    </div>
                  </div>

                  <div className="flex items-center gap-1.5 shrink-0">
                    {collab.permission === 'Owner' ? (
                      <span className="text-xs font-medium text-gray-500 px-2">Owner</span>
                    ) : (
                      <>
                        <select
                          aria-label={`Permission for ${collab.name}`}
                          value={collab.permission}
                          onChange={(e) =>
                            onUpdatePermission(
                              project.id,
                              collab.id,
                              e.target.value as Collaborator['permission']
                            )
                          }
                          className="h-7 px-2 rounded-md border border-gray-200 bg-white text-xs text-gray-700 focus:outline-none focus:border-primary-500"
                        >
                          <option value="Editor">Editor</option>
                          <option value="Commenter">Commenter</option>
                          <option value="Viewer">Viewer</option>
                        </select>
                        <button
                          type="button"
                          onClick={() => onRemoveCollaborator(project.id, collab.id)}
                          aria-label={`Remove ${collab.name}`}
                          className="p-1.5 rounded-md text-gray-400 hover:text-red-600 hover:bg-red-50 transition-colors"
                        >
                          <Trash2 className="w-3.5 h-3.5" />
                        </button>
                      </>
                    )}
                  </div>
                </div>
              ))}
            </div>
          </div>

          {/* Client Collaboration Guardrail */}
          <div className="p-3 rounded-xl bg-gray-50 border border-gray-200 flex items-start justify-between gap-3">
            <div className="flex items-start gap-2.5">
              <ShieldCheck className="w-4 h-4 text-primary-600 mt-0.5 shrink-0" />
              <div>
                <p className="text-xs font-semibold text-gray-900">
                  External client shortlisting & notes
                </p>
                <p className="text-[11px] text-gray-500 mt-0.5">
                  Allow invited {project.clientName} partners to shortlist scientists and leave client-visible feedback. Internal Helix & Co. notes stay private.
                </p>
              </div>
            </div>
            <button
              type="button"
              role="switch"
              aria-checked={allowExternalShortlist}
              onClick={() => setAllowExternalShortlist((prev) => !prev)}
              className={`relative inline-flex h-5 w-9 shrink-0 rounded-full border-2 border-transparent transition-colors cursor-pointer ${
                allowExternalShortlist ? 'bg-primary-500' : 'bg-gray-300'
              }`}
            >
              <span
                className={`pointer-events-none inline-block h-4 w-4 transform rounded-full bg-white shadow transition ${
                  allowExternalShortlist ? 'translate-x-4' : 'translate-x-0'
                }`}
              />
            </button>
          </div>
        </div>

        {/* Footer: Copy Link + Done */}
        <div className="px-6 py-3.5 bg-gray-50 border-t border-gray-200 flex items-center justify-between gap-3">
          <button
            type="button"
            onClick={handleCopyLink}
            className="inline-flex items-center gap-1.5 h-8 px-3 rounded-lg text-xs font-medium text-primary-700 bg-primary-50 hover:bg-primary-100 border border-primary-200 transition-colors"
          >
            {copiedLink ? (
              <>
                <Check className="w-3.5 h-3.5 text-emerald-600" />
                Copied share link
              </>
            ) : (
              <>
                <Link2 className="w-3.5 h-3.5" />
                Copy view-only link
              </>
            )}
          </button>

          <button
            type="button"
            onClick={onClose}
            className="inline-flex items-center gap-1.5 h-8 px-4 rounded-lg text-xs font-medium text-white bg-gray-900 hover:bg-gray-800 transition-colors"
          >
            <Copy className="w-3 h-3 hidden" />
            Done
          </button>
        </div>
      </div>
    </div>
  );
}
