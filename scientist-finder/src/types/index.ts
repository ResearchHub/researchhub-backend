export type FilterCategory =
  | 'research_area'
  | 'methods'
  | 'career_stage'
  | 'impact'
  | 'location'
  | 'institutions'
  | 'funding';

export type FilterMode = 'must' | 'preferred' | 'exclude';

export interface SearchFilter {
  id: string;
  category: FilterCategory;
  label: string;
  mode: FilterMode;
  addedByAi?: boolean;
}

export interface Collaborator {
  id: string;
  name: string;
  initials: string;
  role: string;
  organization: string;
  email: string;
  permission: 'Owner' | 'Editor' | 'Commenter' | 'Viewer';
  isExternal: boolean;
  avatarBg: string;
}

export interface Publication {
  id: string;
  title: string;
  journal: string;
  year: number;
  citations: number;
  authorRole: 'First Author' | 'Co-First' | 'Senior Author' | 'Corresponding' | 'Co-Author';
  doi: string;
  methodsExtracted: string;
  isAnchor?: boolean;
}

export interface PatentOrGrant {
  id: string;
  kind: 'Patent' | 'Grant';
  identifier: string;
  title: string;
  organization: string;
  year: string;
  statusOrAmount: string;
}

export interface CoAuthorNode {
  id: string;
  name: string;
  title: string;
  institution: string;
  sharedPapers: number;
  relationship: 'PhD Advisor' | 'Postdoc PI' | 'Frequent Co-Author' | 'Lab Alumnus';
  hIndex: number;
  alreadyInProject?: boolean;
}

export interface CriteriaCheck {
  criterion: string;
  status: 'verified' | 'partial' | 'gap';
  evidence: string;
}

export interface TeamNote {
  id: string;
  authorName: string;
  authorInitials: string;
  authorOrg: string;
  isExternal: boolean;
  timestamp: string;
  body: string;
  visibility: 'internal' | 'shared';
}

export type CandidateStatus = 'unreviewed' | 'shortlisted' | 'hidden';

export interface Scientist {
  id: string;
  name: string;
  credentials: string;
  initials: string;
  avatarTone: string;
  orcidId: string;
  orcidVerified: boolean;
  currentRole: string;
  institution: string;
  labName?: string;
  location: string;
  careerStage: string;
  transitionSignal?: string;
  matchScore: number;
  evidenceSummary: string;
  hIndex: number;
  citations5y: number;
  citationVelocity: number; // citations per year recent 3y
  firstOrLastAuthorCount: number;
  patentsCount: number;
  grantsTotal: string;
  careerHistory: {
    role: string;
    organization: string;
    advisor?: string;
    period: string;
  }[];
  matchedMethods: string[];
  secondaryTags: string[];
  publications: Publication[];
  patentsAndGrants: PatentOrGrant[];
  criteriaChecks: CriteriaCheck[];
  diligenceRisks: string[];
  screeningQuestions: string[];
  labLineage: {
    phdAdvisor: string;
    phdInstitution: string;
    postdocPi?: string;
    postdocInstitution?: string;
  };
  coAuthors: CoAuthorNode[];
  teamNotes: TeamNote[];
  status: CandidateStatus;
  justAdded?: boolean;
  addedSource?: 'ai-expansion' | 'manual' | 'co-author';
  projectIds: string[];
}

export interface Project {
  id: string;
  title: string;
  clientName: string;
  clientStage: string;
  originalPrompt: string;
  updatedAt: string;
  createdAt: string;
  archived?: boolean;
  sharedWithMe?: boolean;
  collaborators: Collaborator[];
  filters: SearchFilter[];
  candidateIds: string[];
}

export type SortOption =
  | 'match_score'
  | 'citation_velocity'
  | 'h_index'
  | 'recent_pubs'
  | 'patents_grants';

export type ProjectTab = 'all' | 'shortlisted' | 'unreviewed' | 'hidden';

export type ProfileModalTab =
  | 'settings'
  | 'organization'
  | 'billing'
  | 'templates'
  | 'shortcuts';
