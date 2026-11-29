import { useState } from 'react';
import {
  Building2,
  Check,
  CreditCard,
  Download,
  FileText,
  Keyboard,
  Mail,
  Settings,
  UserPlus,
  X,
} from 'lucide-react';
import {
  CURRENT_USER,
  FIRM_TEAM,
  KEYBOARD_SHORTCUTS,
  ORGANIZATION_BILLING,
  SAVED_TEMPLATES,
} from '../data/organization';
import { ProfileModalTab } from '../types';

interface ProfileWorkspaceModalProps {
  initialTab: ProfileModalTab;
  onClose: () => void;
  onNotify: (msg: string) => void;
}

export function ProfileWorkspaceModal({
  initialTab,
  onClose,
  onNotify,
}: ProfileWorkspaceModalProps) {
  const [activeTab, setActiveTab] = useState<ProfileModalTab>(initialTab);
  const [displayName, setDisplayName] = useState(CURRENT_USER.name);
  const [title, setTitle] = useState(CURRENT_USER.title);
  const [defaultCompact, setDefaultCompact] = useState(false);
  const [weeklyDigest, setWeeklyDigest] = useState(true);
  const [newPaperAlerts, setNewPaperAlerts] = useState(true);
  const [inviteEmail, setInviteEmail] = useState('');
  const [members, setMembers] = useState(FIRM_TEAM);

  const navItems: { id: ProfileModalTab; label: string; icon: React.ComponentType<{ className?: string }> }[] = [
    { id: 'settings', label: 'Account Settings', icon: Settings },
    { id: 'organization', label: 'Organization & Team', icon: Building2 },
    { id: 'billing', label: 'Billing & Plan', icon: CreditCard },
    { id: 'templates', label: 'Saved Templates', icon: FileText },
    { id: 'shortcuts', label: 'Keyboard Shortcuts', icon: Keyboard },
  ];

  const handleInviteMember = () => {
    const trimmed = inviteEmail.trim();
    if (!trimmed || !trimmed.includes('@')) return;
    const rawName = trimmed.split('@')[0].replace(/[._-]/g, ' ');
    const capName = rawName.replace(/\b\w/g, (c) => c.toUpperCase());
    setMembers((prev) => [
      ...prev,
      {
        id: `org-${Date.now()}`,
        name: capName,
        initials: capName.slice(0, 2).toUpperCase(),
        role: 'Scientific Recruiter (Pending)',
        organization: CURRENT_USER.organization,
        email: trimmed,
        permission: 'Editor',
        isExternal: false,
        avatarBg: 'bg-gray-700 text-white',
      },
    ]);
    setInviteEmail('');
    onNotify(`Invitation sent to ${trimmed}`);
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-gray-900/45 backdrop-blur-[2px]"
      role="dialog"
      aria-modal="true"
      data-testid="profile-workspace-modal"
      onClick={onClose}
    >
      <div
        className="w-full max-w-4xl bg-white rounded-2xl border border-gray-200 shadow-popover overflow-hidden flex flex-col sm:flex-row h-[82vh] max-h-[680px] animate-menu-in"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Left Settings Navigation Rail */}
        <aside className="w-full sm:w-56 bg-gray-50 border-b sm:border-b-0 sm:border-r border-gray-200 p-4 flex flex-col justify-between shrink-0">
          <div>
            <div className="px-2 pb-3 mb-2 border-b border-gray-200">
              <p className="text-xs font-semibold text-gray-900 truncate">
                {CURRENT_USER.organization}
              </p>
              <p className="text-[11px] text-gray-500 mt-0.5">{CURRENT_USER.plan} Workspace</p>
            </div>
            <nav className="space-y-0.5">
              {navItems.map((item) => {
                const Icon = item.icon;
                const active = activeTab === item.id;
                return (
                  <button
                    key={item.id}
                    type="button"
                    onClick={() => setActiveTab(item.id)}
                    className={`w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg text-xs font-medium transition-colors ${
                      active
                        ? 'bg-primary-50 text-primary-700 border border-primary-200/80'
                        : 'text-gray-700 hover:bg-gray-100 border border-transparent'
                    }`}
                  >
                    <Icon className={`w-4 h-4 ${active ? 'text-primary-600' : 'text-gray-400'}`} />
                    {item.label}
                  </button>
                );
              })}
            </nav>
          </div>

          <div className="hidden sm:block pt-3 border-t border-gray-200 text-[11px] text-gray-500 px-2">
            <p className="font-medium text-gray-700">ResearchHub Enterprise ID</p>
            <p className="font-mono text-[10px] mt-0.5">org_helix_9482a</p>
          </div>
        </aside>

        {/* Right Detail Panel */}
        <div className="flex-1 flex flex-col min-w-0">
          <div className="px-6 py-4 border-b border-gray-200 flex items-center justify-between shrink-0">
            <h2 className="text-base font-semibold text-gray-900">
              {navItems.find((n) => n.id === activeTab)?.label}
            </h2>
            <button
              type="button"
              onClick={onClose}
              aria-label="Close workspace settings"
              className="p-1.5 rounded-lg text-gray-400 hover:text-gray-700 hover:bg-gray-100 transition-colors"
            >
              <X className="w-4 h-4" />
            </button>
          </div>

          <div className="flex-1 overflow-y-auto scrollbar-thin p-6 space-y-6">
            {/* ACCOUNT SETTINGS */}
            {activeTab === 'settings' && (
              <>
                <div className="flex items-center gap-4">
                  <div
                    className={`w-14 h-14 rounded-full flex items-center justify-center text-lg font-semibold ${CURRENT_USER.avatarBg}`}
                  >
                    {CURRENT_USER.initials}
                  </div>
                  <div>
                    <p className="text-sm font-semibold text-gray-900">{displayName}</p>
                    <p className="text-xs text-gray-500">
                      {CURRENT_USER.email} · {CURRENT_USER.location}
                    </p>
                    <div className="mt-1.5 flex flex-wrap gap-1.5">
                      {CURRENT_USER.focusAreas.map((area) => (
                        <span
                          key={area}
                          className="px-2 py-0.5 rounded-full text-[10px] font-medium bg-primary-50 text-primary-700 border border-primary-200"
                        >
                          {area}
                        </span>
                      ))}
                    </div>
                  </div>
                </div>

                <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
                  <div>
                    <label className="block text-xs font-medium text-gray-700 mb-1">
                      Full Name
                    </label>
                    <input
                      type="text"
                      value={displayName}
                      onChange={(e) => setDisplayName(e.target.value)}
                      className="w-full h-9 px-3 rounded-lg border border-gray-300 text-xs text-gray-900 focus:outline-none focus:border-primary-500"
                    />
                  </div>
                  <div>
                    <label className="block text-xs font-medium text-gray-700 mb-1">
                      Role Title
                    </label>
                    <input
                      type="text"
                      value={title}
                      onChange={(e) => setTitle(e.target.value)}
                      className="w-full h-9 px-3 rounded-lg border border-gray-300 text-xs text-gray-900 focus:outline-none focus:border-primary-500"
                    />
                  </div>
                </div>

                <div className="space-y-3 pt-2 border-t border-gray-200">
                  <h3 className="text-xs font-semibold uppercase tracking-wider text-gray-500">
                    Search & Alert Preferences
                  </h3>
                  <ToggleRow
                    label="Default to collapsed candidate cards"
                    description="Start every search in compact list mode for rapid high-volume triage."
                    checked={defaultCompact}
                    onChange={setDefaultCompact}
                  />
                  <ToggleRow
                    label="New publication alerts for shortlisted scientists"
                    description="Notify me when a shortlisted candidate publishes a preprint or peer-reviewed paper."
                    checked={newPaperAlerts}
                    onChange={setNewPaperAlerts}
                  />
                  <ToggleRow
                    label="Weekly client-project collaboration digest"
                    description="Summary of teammate shortlists and hiring manager notes across active searches."
                    checked={weeklyDigest}
                    onChange={setWeeklyDigest}
                  />
                </div>

                <div className="pt-2 flex justify-end">
                  <button
                    type="button"
                    onClick={() => {
                      onNotify('Account preferences saved');
                      onClose();
                    }}
                    className="h-9 px-4 rounded-lg bg-primary-500 hover:bg-primary-600 text-white text-xs font-medium transition-colors"
                  >
                    Save Preferences
                  </button>
                </div>
              </>
            )}

            {/* ORGANIZATION & TEAM */}
            {activeTab === 'organization' && (
              <>
                <div className="p-4 rounded-xl bg-gray-50 border border-gray-200 flex items-center justify-between gap-4 flex-wrap">
                  <div>
                    <p className="text-sm font-semibold text-gray-900">
                      {CURRENT_USER.organization}
                    </p>
                    <p className="text-xs text-gray-500 mt-0.5">
                      Boston, MA & Basel · Executive Life Sciences & Deep-Tech Search
                    </p>
                  </div>
                  <span className="px-2.5 py-1 rounded-full text-xs font-mono font-semibold bg-white border border-gray-200 text-gray-800">
                    {members.length} / {ORGANIZATION_BILLING.seatsIncluded} seats used
                  </span>
                </div>

                {/* Invite Teammate */}
                <div className="flex items-center gap-2">
                  <div className="relative flex-1">
                    <Mail className="w-3.5 h-3.5 text-gray-400 absolute left-3 top-1/2 -translate-y-1/2" />
                    <input
                      type="email"
                      value={inviteEmail}
                      onChange={(e) => setInviteEmail(e.target.value)}
                      placeholder="Invite new recruiter to Helix & Co. (e.g. alex@helixsearch.bio)"
                      className="w-full h-9 pl-8 pr-3 text-xs border border-gray-300 rounded-lg focus:outline-none focus:border-primary-500"
                    />
                  </div>
                  <button
                    type="button"
                    onClick={handleInviteMember}
                    disabled={!inviteEmail.trim()}
                    className="inline-flex items-center gap-1.5 h-9 px-3.5 rounded-lg bg-primary-500 hover:bg-primary-600 disabled:opacity-45 text-white text-xs font-medium transition-colors shrink-0"
                  >
                    <UserPlus className="w-3.5 h-3.5" />
                    Send Seat Invite
                  </button>
                </div>

                {/* Members Table */}
                <div className="rounded-xl border border-gray-200 overflow-hidden divide-y divide-gray-100">
                  {members.map((member) => (
                    <div
                      key={member.id}
                      className="px-4 py-3 flex items-center justify-between gap-3 bg-white"
                    >
                      <div className="flex items-center gap-3 min-w-0">
                        <div
                          className={`w-8 h-8 rounded-full flex items-center justify-center text-xs font-semibold shrink-0 ${member.avatarBg}`}
                        >
                          {member.initials}
                        </div>
                        <div className="min-w-0">
                          <p className="text-xs font-semibold text-gray-900 truncate">
                            {member.name}
                          </p>
                          <p className="text-[11px] text-gray-500 truncate">
                            {member.role} · {member.email}
                          </p>
                        </div>
                      </div>
                      <span className="px-2 py-0.5 rounded-md text-[11px] font-medium bg-gray-100 text-gray-700 shrink-0">
                        {member.permission === 'Owner' ? 'Admin' : 'Recruiter'}
                      </span>
                    </div>
                  ))}
                </div>
              </>
            )}

            {/* BILLING & PLAN */}
            {activeTab === 'billing' && (
              <>
                <div className="p-4 rounded-xl bg-navy text-white flex flex-col sm:flex-row sm:items-center justify-between gap-4">
                  <div>
                    <span className="inline-flex items-center px-2 py-0.5 rounded-full text-[10px] font-semibold bg-primary-500 text-white">
                      Active Plan
                    </span>
                    <h3 className="mt-1.5 text-lg font-semibold">
                      {ORGANIZATION_BILLING.planName} · ${ORGANIZATION_BILLING.priceMonthly}/mo
                    </h3>
                    <p className="text-xs text-gray-300 mt-0.5">
                      Includes {ORGANIZATION_BILLING.seatsIncluded} recruiter seats, 2,500 monthly AI discovery credits, and unlimited external hiring manager guest access.
                    </p>
                  </div>
                  <button
                    type="button"
                    onClick={() => onNotify('Plan management request sent to ResearchHub Enterprise')}
                    className="h-9 px-3.5 rounded-lg bg-white text-gray-900 hover:bg-gray-100 text-xs font-semibold shrink-0 transition-colors"
                  >
                    Manage Plan
                  </button>
                </div>

                {/* Usage by Project */}
                <div className="rounded-xl border border-gray-200 p-4 space-y-3">
                  <div className="flex items-center justify-between">
                    <h3 className="text-xs font-semibold text-gray-900">
                      AI Search Credit Usage by Project (Current Cycle)
                    </h3>
                    <span className="text-xs font-mono text-gray-600 tabular-nums">
                      {CURRENT_USER.creditsUsed.toLocaleString()} /{' '}
                      {CURRENT_USER.creditsTotal.toLocaleString()} used
                    </span>
                  </div>
                  <div className="space-y-2.5">
                    {ORGANIZATION_BILLING.usageByProject.map((row) => (
                      <div key={row.project}>
                        <div className="flex items-center justify-between text-xs mb-1">
                          <span className="text-gray-700 font-medium">{row.project}</span>
                          <span className="font-mono text-gray-600 tabular-nums">
                            {row.credits} credits
                          </span>
                        </div>
                        <div className="h-1.5 w-full bg-gray-100 rounded-full overflow-hidden">
                          <div
                            className="h-full bg-primary-500 rounded-full"
                            style={{ width: `${row.pct * 2}%` }}
                          />
                        </div>
                      </div>
                    ))}
                  </div>
                </div>

                {/* Payment Method + Invoice History */}
                <div className="rounded-xl border border-gray-200 overflow-hidden">
                  <div className="px-4 py-3 bg-gray-50 border-b border-gray-200 flex items-center justify-between text-xs">
                    <span className="font-semibold text-gray-800">
                      Payment Method: {ORGANIZATION_BILLING.cardSummary}
                    </span>
                    <span className="text-gray-500">
                      Next charge: {ORGANIZATION_BILLING.nextBillingDate}
                    </span>
                  </div>
                  <div className="divide-y divide-gray-100">
                    {ORGANIZATION_BILLING.invoices.map((inv) => (
                      <div
                        key={inv.id}
                        className="px-4 py-2.5 flex items-center justify-between text-xs"
                      >
                        <div className="flex items-center gap-3">
                          <span className="font-mono font-medium text-gray-900">{inv.id}</span>
                          <span className="text-gray-500">{inv.date}</span>
                        </div>
                        <div className="flex items-center gap-3">
                          <span className="font-mono font-semibold text-gray-900 tabular-nums">
                            {inv.amount}
                          </span>
                          <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-semibold bg-emerald-50 text-emerald-700">
                            <Check className="w-2.5 h-2.5" />
                            {inv.status}
                          </span>
                          <button
                            type="button"
                            onClick={() => onNotify(`Downloaded ${inv.id}.pdf`)}
                            className="text-gray-400 hover:text-primary-600 transition-colors"
                            title="Download invoice PDF"
                          >
                            <Download className="w-3.5 h-3.5" />
                          </button>
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              </>
            )}

            {/* SAVED CRITERIA TEMPLATES */}
            {activeTab === 'templates' && (
              <div className="space-y-3">
                <p className="text-xs text-gray-500">
                  Reusable scientific filter bundles shared across {CURRENT_USER.organization}.
                </p>
                {SAVED_TEMPLATES.map((tpl) => (
                  <div
                    key={tpl.id}
                    className="p-4 rounded-xl border border-gray-200 bg-white flex items-start justify-between gap-4"
                  >
                    <div>
                      <p className="text-sm font-semibold text-gray-900">{tpl.name}</p>
                      <p className="text-xs text-gray-600 mt-1">{tpl.description}</p>
                      <p className="text-[11px] font-mono text-gray-400 mt-2">
                        {tpl.criteriaCount} criteria · Used in {tpl.usedCount} firm searches
                      </p>
                    </div>
                    <button
                      type="button"
                      onClick={() => {
                        onNotify(`Template "${tpl.name}" copied to clipboard`);
                      }}
                      className="h-8 px-3 rounded-lg border border-gray-300 text-xs font-medium text-gray-700 hover:bg-gray-50 shrink-0"
                    >
                      Use Template
                    </button>
                  </div>
                ))}
              </div>
            )}

            {/* KEYBOARD SHORTCUTS */}
            {activeTab === 'shortcuts' && (
              <div className="rounded-xl border border-gray-200 divide-y divide-gray-100 overflow-hidden">
                {KEYBOARD_SHORTCUTS.map((sc) => (
                  <div
                    key={sc.action}
                    className="px-4 py-3 flex items-center justify-between gap-4 bg-white"
                  >
                    <span className="text-xs text-gray-700 font-medium">{sc.action}</span>
                    <div className="flex items-center gap-1">
                      {sc.keys.map((k) => (
                        <kbd
                          key={k}
                          className="px-2 py-0.5 rounded-md bg-gray-100 border border-gray-300 text-[11px] font-mono font-semibold text-gray-800"
                        >
                          {k}
                        </kbd>
                      ))}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

function ToggleRow({
  label,
  description,
  checked,
  onChange,
}: {
  label: string;
  description: string;
  checked: boolean;
  onChange: (val: boolean) => void;
}) {
  return (
    <div className="flex items-start justify-between gap-4">
      <div>
        <p className="text-xs font-semibold text-gray-900">{label}</p>
        <p className="text-[11px] text-gray-500 mt-0.5">{description}</p>
      </div>
      <button
        type="button"
        role="switch"
        aria-checked={checked}
        onClick={() => onChange(!checked)}
        className={`relative inline-flex h-5 w-9 shrink-0 rounded-full border-2 border-transparent transition-colors cursor-pointer ${
          checked ? 'bg-primary-500' : 'bg-gray-300'
        }`}
      >
        <span
          className={`pointer-events-none inline-block h-4 w-4 transform rounded-full bg-white shadow transition ${
            checked ? 'translate-x-4' : 'translate-x-0'
          }`}
        />
      </button>
    </div>
  );
}
