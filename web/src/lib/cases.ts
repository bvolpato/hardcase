import type { Case } from '../api/types';

const SENSITIVE_TAGS = ['no-internal-data', 'public-data', 'internal-data'];

export const isInternalCase = (item: Case) => item.data_scope === 'internal' || (item.tags ?? []).includes('internal-data');

export function scopeLabel(item: Case): string {
  const tags = item.tags ?? [];
  if (isInternalCase(item)) return 'Internal data';
  if (item.data_scope === 'public' || tags.includes('public-data')) return 'Public data';
  if (item.data_scope === 'none' || tags.includes('no-internal-data')) return 'No internal data';
  return 'Data scope not declared';
}

export const topicTags = (item: Case) => (item.tags ?? []).filter((tag) => !SENSITIVE_TAGS.includes(tag));

export const hostToolNames = (item: Case) =>
  (item.host_tools ?? []).map((tool) => (typeof tool === 'string' ? tool : tool.name));

export function suiteNames(cases: Case[], suites: Record<string, string[]>): string[] {
  const names = new Set([...Object.keys(suites).filter((suite) => suite !== 'all'), ...cases.map((item) => item.suite ?? '')]);
  names.delete('');
  return [...names].sort();
}

export function inSuite(item: Case, suite: string, suites: Record<string, string[]>): boolean {
  if (!suite) return true;
  const members = suites[suite];
  return Array.isArray(members) ? members.includes(item.id) : item.suite === suite;
}

export const FILTER_TAGS: { tag: string; label: string }[] = [
  { tag: 'toy', label: 'Toy' },
  { tag: 'internal-data', label: 'Internal data' },
  { tag: 'no-internal-data', label: 'No internal data' },
  { tag: 'public-data', label: 'Public data' },
];

export interface CaseFilter {
  search: string;
  suite: string;
  tags: ReadonlySet<string>;
  excludeInternal: boolean;
}

export function matchesFilter(item: Case, filter: CaseFilter, suites: Record<string, string[]>): boolean {
  const tags = item.tags ?? [];
  if (!inSuite(item, filter.suite, suites)) return false;
  if (filter.tags.size && !tags.some((tag) => filter.tags.has(tag))) return false;
  if (filter.excludeInternal && isInternalCase(item)) return false;
  const query = filter.search.trim().toLowerCase();
  return !query || [item.id, item.title, item.summary, ...tags].join(' ').toLowerCase().includes(query);
}
