import { FilterCategory, FilterMode, SearchFilter } from '../types';

export const FILTER_CATEGORY_META: Record<
  FilterCategory,
  { label: string; shortLabel: string }
> = {
  research_area: { label: 'Research Area', shortLabel: 'Research Area' },
  methods: { label: 'Methods & Techniques', shortLabel: 'Methods' },
  career_stage: { label: 'Career Stage', shortLabel: 'Career Stage' },
  impact: { label: 'Publication Impact', shortLabel: 'Impact' },
  location: { label: 'Location', shortLabel: 'Location' },
  institutions: { label: 'Institutions & Labs', shortLabel: 'Institutions' },
  funding: { label: 'Patents & Grants', shortLabel: 'Funding & IP' },
};

export const AI_FILTER_SUGGESTIONS = [
  'Must have first-author Nature or Science paper',
  'Exclude Big Pharma, prefer academia or stealth',
  'Add T-cell targeting & in vivo NHP experience',
  'Only Boston / Cambridge or Basel',
  'Require USPTO patent inventorship',
  'h-index 20+ with high recent citation velocity',
];

/**
 * Parses a natural-language recruiter filter instruction into structured
 * SearchFilter chips so the AI filter composer feels live and responsive.
 */
export function parseNaturalLanguageToFilters(input: string): {
  filters: SearchFilter[];
  summary: string;
} {
  const lower = input.toLowerCase();
  const created: SearchFilter[] = [];
  const makeId = (suffix: string) => `ai-${Date.now()}-${suffix}`;

  const isExclude = /\b(exclude|no |without|not |avoid)\b/.test(lower);
  const defaultMode: FilterMode = isExclude
    ? 'exclude'
    : /\b(prefer|nice|bonus|ideally)\b/.test(lower)
      ? 'preferred'
      : 'must';

  if (lower.includes('nature') || lower.includes('science') || lower.includes('cell')) {
    created.push({
      id: makeId('journal'),
      category: 'impact',
      label: lower.includes('first-author') || lower.includes('first author')
        ? 'First-Author Nature / Science / Cell'
        : 'Nature / Science / Cell Authorship',
      mode: 'must',
      addedByAi: true,
    });
  }

  if (lower.includes('big pharma') || lower.includes('academia') || lower.includes('stealth')) {
    if (lower.includes('exclude') && lower.includes('pharma')) {
      created.push({
        id: makeId('nopharma'),
        category: 'institutions',
        label: 'Big Pharma',
        mode: 'exclude',
        addedByAi: true,
      });
    }
    if (lower.includes('academia') || lower.includes('stealth')) {
      created.push({
        id: makeId('acad'),
        category: 'institutions',
        label: 'Top Academic Labs · Stealth Biotech',
        mode: 'preferred',
        addedByAi: true,
      });
    }
  }

  if (lower.includes('t-cell') || lower.includes('t cell') || lower.includes('car-t')) {
    created.push({
      id: makeId('tcell'),
      category: 'research_area',
      label: 'In Vivo T-Cell / Immune Targeting',
      mode: defaultMode,
      addedByAi: true,
    });
  }

  if (lower.includes('nhp') || lower.includes('primate') || lower.includes('cynomolgus')) {
    created.push({
      id: makeId('nhp'),
      category: 'methods',
      label: 'NHP Preclinical Pharmacology',
      mode: defaultMode,
      addedByAi: true,
    });
  }

  if (lower.includes('boston') || lower.includes('cambridge') || lower.includes('east coast')) {
    created.push({
      id: makeId('bos'),
      category: 'location',
      label: lower.includes('basel') ? 'Boston / Cambridge · Basel' : 'Boston / Cambridge, MA',
      mode: defaultMode,
      addedByAi: true,
    });
  } else if (lower.includes('basel') || lower.includes('switzerland') || lower.includes('europe') || lower.includes('eu')) {
    created.push({
      id: makeId('eu'),
      category: 'location',
      label: 'Switzerland · EU Biotech Hubs',
      mode: defaultMode,
      addedByAi: true,
    });
  } else if (lower.includes('bay area') || lower.includes('san francisco') || lower.includes('stanford')) {
    created.push({
      id: makeId('bay'),
      category: 'location',
      label: 'San Francisco Bay Area',
      mode: defaultMode,
      addedByAi: true,
    });
  }

  if (lower.includes('patent') || lower.includes('ip') || lower.includes('uspto')) {
    created.push({
      id: makeId('pat'),
      category: 'funding',
      label: 'Named Patent Inventor (USPTO / WIPO)',
      mode: 'must',
      addedByAi: true,
    });
  }

  if (lower.includes('grant') || lower.includes('r01') || lower.includes('k99') || lower.includes('nih')) {
    created.push({
      id: makeId('grant'),
      category: 'funding',
      label: 'NIH K99 / R01 Principal Investigator',
      mode: defaultMode,
      addedByAi: true,
    });
  }

  if (lower.includes('h-index') || lower.includes('citation') || lower.includes('velocity')) {
    const hMatch = lower.match(/h-index\s*[≥>=]?\s*(\d+)/);
    created.push({
      id: makeId('hidx'),
      category: 'impact',
      label: hMatch
        ? `h-index ≥ ${hMatch[1]} · High Citation Velocity`
        : 'High Citation Velocity (3y)',
      mode: 'must',
      addedByAi: true,
    });
  }

  if (lower.includes('postdoc') || lower.includes('phd') || lower.includes('professor') || lower.includes('director')) {
    created.push({
      id: makeId('stage'),
      category: 'career_stage',
      label: lower.includes('postdoc')
        ? 'Senior Postdoc (Transition-Ready)'
        : lower.includes('director')
          ? 'Director / Principal Scientist'
          : 'Faculty / Independent PI',
      mode: defaultMode,
      addedByAi: true,
    });
  }

  if (lower.includes('microfluidic') || lower.includes('cryo-em') || lower.includes('spr') || lower.includes('polymer')) {
    created.push({
      id: makeId('meth'),
      category: 'methods',
      label: input.trim().slice(0, 44),
      mode: defaultMode,
      addedByAi: true,
    });
  }

  // Fallback: smartly categorize any custom phrasing into a clean filter pill
  if (created.length === 0) {
    const cleanText = input
      .trim()
      .replace(/^(add|include|must have|require|exclude|only|filter by|find)\s+/i, '');
    const formatted =
      cleanText.charAt(0).toUpperCase() + cleanText.slice(1, 48) + (cleanText.length > 48 ? '…' : '');
    const category: FilterCategory = /\b(city|state|us|uk|germany|remote|relocat)\b/.test(lower)
      ? 'location'
      : /\b(lab|mit|harvard|stanford|eth|university|startup|biotech)\b/.test(lower)
        ? 'institutions'
        : /\b(assay|sequencing|model|synthesis|microscopy|crispr|in vivo)\b/.test(lower)
          ? 'methods'
          : 'research_area';
    created.push({
      id: makeId('custom'),
      category,
      label: formatted || 'Custom Scientific Criterion',
      mode: defaultMode,
      addedByAi: true,
    });
  }

  const categoryNames = Array.from(
    new Set(created.map((f) => FILTER_CATEGORY_META[f.category].shortLabel))
  );
  const summary = `Added ${created.length} ${created.length === 1 ? 'filter' : 'filters'} under ${categoryNames.join(' & ')}`;
  return { filters: created, summary };
}

export function parseInitialPromptToProjectFilters(prompt: string): SearchFilter[] {
  const { filters } = parseNaturalLanguageToFilters(prompt);
  const base: SearchFilter[] = [...filters];

  if (!base.some((f) => f.category === 'career_stage')) {
    base.push({
      id: `init-stage-${Date.now()}`,
      category: 'career_stage',
      label: 'Senior Postdoc · Principal Scientist',
      mode: 'preferred',
      addedByAi: true,
    });
  }
  if (!base.some((f) => f.category === 'impact')) {
    base.push({
      id: `init-impact-${Date.now()}`,
      category: 'impact',
      label: 'Active Publishing (2022–2026)',
      mode: 'preferred',
      addedByAi: true,
    });
  }
  return base;
}
