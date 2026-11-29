import { Project } from '../types';
import { EXTERNAL_PARTNERS, FIRM_TEAM } from './organization';

export const EXAMPLE_SEARCH_PROMPTS = [
  {
    label: 'LNP Extrahepatic mRNA',
    prompt:
      'Lipid nanoparticle formulation scientists with first-author mRNA extrahepatic delivery papers since 2022, microfluidic scale-up experience, US East Coast or Europe',
  },
  {
    label: 'De Novo Protein Design',
    prompt:
      'Computational biologists using protein language models or diffusion for binder design with wet-lab validation, postdoc or Staff Scientist',
  },
  {
    label: 'Cryo-EM GPCR Bio',
    prompt:
      'Structural biologists solving membrane protein / GPCR cryo-EM complexes under 3Å resolution with industry or translational collaborations',
  },
  {
    label: 'Solid-State Electrolytes',
    prompt:
      'Electrochemists with sulfide or oxide solid-state lithium metal battery interface publications and active USPTO patents',
  },
];

export const INITIAL_PROJECTS: Project[] = [
  {
    id: 'proj-lnp',
    title: 'VP / Principal Scientist — LNP Extrahepatic Delivery',
    clientName: 'Vespera Therapeutics',
    clientStage: 'Series B · $145M',
    originalPrompt:
      'Find scientists leading lipid nanoparticle formulation for extrahepatic mRNA delivery (lung, spleen, or T-cell targeting) with ionizable lipid chemistry and in vivo validation since 2021. Open to senior postdocs transitioning to biotech or biotech Principal Scientists.',
    updatedAt: '2h ago',
    createdAt: 'Nov 18, 2026',
    collaborators: [FIRM_TEAM[0], FIRM_TEAM[1], EXTERNAL_PARTNERS[0]],
    filters: [
      {
        id: 'f-1',
        category: 'research_area',
        label: 'Extrahepatic mRNA Delivery',
        mode: 'must',
      },
      {
        id: 'f-2',
        category: 'research_area',
        label: 'Ionizable Lipid Chemistry',
        mode: 'must',
      },
      {
        id: 'f-3',
        category: 'methods',
        label: 'Microfluidic LNP Formulation',
        mode: 'must',
      },
      {
        id: 'f-4',
        category: 'methods',
        label: 'In Vivo Biodistribution (NHP / Murine)',
        mode: 'preferred',
      },
      {
        id: 'f-5',
        category: 'career_stage',
        label: 'Senior Postdoc · Staff / Principal Scientist',
        mode: 'must',
      },
      {
        id: 'f-6',
        category: 'impact',
        label: 'Published 2022–2026 · h-index ≥ 12',
        mode: 'preferred',
      },
      {
        id: 'f-7',
        category: 'location',
        label: 'US East Coast · Bay Area · EU',
        mode: 'preferred',
      },
    ],
    candidateIds: [
      'sci-01',
      'sci-02',
      'sci-03',
      'sci-04',
      'sci-05',
      'sci-06',
      'sci-07',
      'sci-08',
      'sci-09',
      'sci-10',
      'sci-11',
      'sci-12',
      'sci-13',
      'sci-14',
      'sci-15',
      'sci-16',
      'sci-17',
      'sci-18',
    ],
  },
  {
    id: 'proj-protein',
    title: 'Staff Computational Biologist — De Novo Protein Design',
    clientName: 'Arcadia BioLabs',
    clientStage: 'Series A · $62M',
    originalPrompt:
      'Computational protein design scientists combining diffusion or protein language models with wet-lab yeast display or SPR validation for therapeutic binders.',
    updatedAt: 'Yesterday',
    createdAt: 'Nov 12, 2026',
    collaborators: [FIRM_TEAM[0], FIRM_TEAM[2], EXTERNAL_PARTNERS[1]],
    filters: [
      {
        id: 'fp-1',
        category: 'research_area',
        label: 'De Novo Protein & Binder Design',
        mode: 'must',
      },
      {
        id: 'fp-2',
        category: 'methods',
        label: 'RFdiffusion / ProteinMPNN / PLMs',
        mode: 'must',
      },
      {
        id: 'fp-3',
        category: 'methods',
        label: 'Yeast Display · SPR Wet-Lab Validation',
        mode: 'preferred',
      },
      {
        id: 'fp-4',
        category: 'career_stage',
        label: 'Postdoc · Staff Scientist',
        mode: 'must',
      },
      {
        id: 'fp-5',
        category: 'location',
        label: 'Seattle · Boston · Basel · Bay Area',
        mode: 'preferred',
      },
    ],
    candidateIds: ['sci-p1', 'sci-p2', 'sci-p3', 'sci-p4', 'sci-p5', 'sci-p6'],
  },
  {
    id: 'proj-spatial',
    title: 'Principal Investigator — Spatial Transcriptomics Oncology',
    clientName: 'Kestrel Diagnostics',
    clientStage: 'Series C · $210M',
    originalPrompt:
      'Spatial omics and tumor microenvironment researchers developing multiplexed imaging or spatial transcriptomics pipelines for clinical solid tumor biopsies.',
    updatedAt: '3d ago',
    createdAt: 'Nov 4, 2026',
    sharedWithMe: true,
    collaborators: [FIRM_TEAM[1], FIRM_TEAM[0], FIRM_TEAM[3], EXTERNAL_PARTNERS[2]],
    filters: [
      {
        id: 'fs-1',
        category: 'research_area',
        label: 'Spatial Transcriptomics · Tumor Microenvironment',
        mode: 'must',
      },
      {
        id: 'fs-2',
        category: 'methods',
        label: 'MERFISH / Xenium / Visium HD',
        mode: 'must',
      },
      {
        id: 'fs-3',
        category: 'impact',
        label: 'First/Senior Author in Nature / Cell / Cancer Cell',
        mode: 'preferred',
      },
    ],
    candidateIds: ['sci-s1', 'sci-s2', 'sci-s3', 'sci-s4'],
  },
  {
    id: 'proj-battery',
    title: 'Senior Scientist — Solid-State Li-Metal Electrolytes',
    clientName: 'Voltaic Materials',
    clientStage: 'Series B · $95M',
    originalPrompt:
      'Materials electrochemists researching argyrodite sulfide or garnet oxide solid electrolytes with dendrite suppression and pouch-cell cycling experience.',
    updatedAt: '5d ago',
    createdAt: 'Oct 28, 2026',
    collaborators: [FIRM_TEAM[0], FIRM_TEAM[2]],
    filters: [
      {
        id: 'fb-1',
        category: 'research_area',
        label: 'Solid-State Batteries · Li-Metal Anodes',
        mode: 'must',
      },
      {
        id: 'fb-2',
        category: 'methods',
        label: 'EIS · Cryo-TEM · Pouch Cell Assembly',
        mode: 'preferred',
      },
      {
        id: 'fb-3',
        category: 'funding',
        label: 'Active USPTO / WIPO Patent Inventor',
        mode: 'preferred',
      },
    ],
    candidateIds: ['sci-b1', 'sci-b2', 'sci-b3'],
  },
];
