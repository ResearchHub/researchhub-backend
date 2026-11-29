import { Collaborator } from '../types';

export const CURRENT_USER = {
  id: 'u-claire',
  name: 'Claire Lindholm',
  initials: 'CL',
  title: 'Principal Scientific Recruiter',
  email: 'claire@helixsearch.bio',
  location: 'Boston, MA',
  organization: 'Helix & Co. Scientific Search',
  organizationShort: 'Helix & Co.',
  plan: 'Team Scale',
  creditsUsed: 1080,
  creditsTotal: 2500,
  billingCycleEnd: 'Dec 15, 2026',
  avatarBg: 'bg-primary-600 text-white',
  focusAreas: ['RNA Therapeutics & LNP', 'Computational Biology', 'Translational Oncology'],
};

export const FIRM_TEAM: Collaborator[] = [
  {
    id: 'u-claire',
    name: 'Claire Lindholm',
    initials: 'CL',
    role: 'Principal Scientific Recruiter',
    organization: 'Helix & Co. Scientific Search',
    email: 'claire@helixsearch.bio',
    permission: 'Owner',
    isExternal: false,
    avatarBg: 'bg-primary-600 text-white',
  },
  {
    id: 'u-priya',
    name: 'Dr. Priya Nair',
    initials: 'PN',
    role: 'Scientific Advisor · Sourcing',
    organization: 'Helix & Co. Scientific Search',
    email: 'priya@helixsearch.bio',
    permission: 'Editor',
    isExternal: false,
    avatarBg: 'bg-slate-800 text-white',
  },
  {
    id: 'u-marcus',
    name: 'Marcus Vance',
    initials: 'MV',
    role: 'Managing Partner',
    organization: 'Helix & Co. Scientific Search',
    email: 'marcus@helixsearch.bio',
    permission: 'Editor',
    isExternal: false,
    avatarBg: 'bg-indigo-700 text-white',
  },
  {
    id: 'u-elena',
    name: 'Elena Rostova',
    initials: 'ER',
    role: 'Senior Research Associate',
    organization: 'Helix & Co. Scientific Search',
    email: 'elena@helixsearch.bio',
    permission: 'Editor',
    isExternal: false,
    avatarBg: 'bg-teal-700 text-white',
  },
];

export const EXTERNAL_PARTNERS: Collaborator[] = [
  {
    id: 'ext-david',
    name: 'Dr. David Chen',
    initials: 'DC',
    role: 'VP of R&D (Hiring Manager)',
    organization: 'Vespera Therapeutics',
    email: 'dchen@vesperatx.com',
    permission: 'Commenter',
    isExternal: true,
    avatarBg: 'bg-amber-700 text-white',
  },
  {
    id: 'ext-sophie',
    name: 'Dr. Sophie Marchand',
    initials: 'SM',
    role: 'Head of Platform Biology',
    organization: 'Arcadia BioLabs',
    email: 'smarchand@arcadiabio.ch',
    permission: 'Viewer',
    isExternal: true,
    avatarBg: 'bg-rose-700 text-white',
  },
  {
    id: 'ext-jonah',
    name: 'Dr. Jonah Whitaker',
    initials: 'JW',
    role: 'Chief Scientific Officer',
    organization: 'Kestrel Diagnostics',
    email: 'jwhitaker@kestreldx.com',
    permission: 'Commenter',
    isExternal: true,
    avatarBg: 'bg-emerald-700 text-white',
  },
];

export const ORGANIZATION_BILLING = {
  planName: 'Team Scale',
  priceMonthly: 890,
  seatsIncluded: 5,
  seatsUsed: 4,
  nextBillingDate: 'Dec 15, 2026',
  cardSummary: 'Visa ending in 4821',
  billingEmail: 'finance@helixsearch.bio',
  usageByProject: [
    { project: 'LNP Extrahepatic Delivery — Vespera Tx', credits: 410, pct: 38 },
    { project: 'De Novo Protein Design — Arcadia BioLabs', credits: 295, pct: 27 },
    { project: 'Spatial Transcriptomics — Kestrel Dx', credits: 215, pct: 20 },
    { project: 'Solid-State Electrolytes — Voltaic Materials', credits: 160, pct: 15 },
  ],
  invoices: [
    { id: 'INV-2026-11', date: 'Nov 15, 2026', amount: '$890.00', status: 'Paid' },
    { id: 'INV-2026-10', date: 'Oct 15, 2026', amount: '$890.00', status: 'Paid' },
    { id: 'INV-2026-09', date: 'Sep 15, 2026', amount: '$890.00', status: 'Paid' },
    { id: 'INV-2026-08', date: 'Aug 15, 2026', amount: '$640.00', status: 'Paid' },
  ],
};

export const SAVED_TEMPLATES = [
  {
    id: 'tpl-1',
    name: 'Industry-Ready Senior Postdoc (Boston / Bay Area)',
    description:
      '4th–6th year postdocs with 2+ first-author papers in top journals and expiring K99/F32 fellowship.',
    criteriaCount: 5,
    usedCount: 14,
  },
  {
    id: 'tpl-2',
    name: 'Founding Head of Formulation (RNA / LNP)',
    description:
      'Ionizable lipid chemistry, microfluidic formulation, NHP/in vivo delivery, and patent inventorship.',
    criteriaCount: 6,
    usedCount: 9,
  },
  {
    id: 'tpl-3',
    name: 'Computational + Wet-Lab Hybrid (Protein AI)',
    description:
      'Diffusion/PLM modeling paired with experimental affinity maturation or cryo-EM validation.',
    criteriaCount: 5,
    usedCount: 7,
  },
];

export const KEYBOARD_SHORTCUTS = [
  { keys: ['J', 'K'], action: 'Move to next / previous scientist in results' },
  { keys: ['Space'], action: 'Open or close side peek scientific dossier' },
  { keys: ['S'], action: 'Toggle shortlist on active scientist' },
  { keys: ['C'], action: 'Toggle compact / expanded card density' },
  { keys: ['/'], action: 'Focus the AI filter bar' },
  { keys: ['Esc'], action: 'Close open modal or side peek drawer' },
];
