import type { FeedItem, MemoryScope, Observation, SessionCatalogEntry } from '../types';
import { categoryOf } from './category.js';

export interface MemoryFilters {
  query: string;
  source: string;
  memoryScope: MemoryScope | '';
  days: number;
  categories: string[];
}
export const EMPTY_MEMORY_FILTERS: MemoryFilters = { query: '', source: '', memoryScope: '', days: 0, categories: [] };

export const MEMORY_SCOPES = [
  { id: 'global', label: '跨项目', heading: '跨项目经验' },
  { id: 'project', label: '项目内', heading: '项目内记忆' },
  { id: 'unknown', label: '待确认', heading: '范围待确认' },
] as const;

type ScopedItem = Pick<Observation, 'platform_source' | 'project' | 'memory_scope' | 'scope_label' | 'noteStatus'>;
export function memoryScopeOf(item: ScopedItem): MemoryScope {
  if (item.platform_source === 'codex' || item.platform_source === 'claude') return 'project';
  const scope = item.noteStatus?.memory_scope ?? item.memory_scope;
  return scope === 'global' || scope === 'project' ? scope : 'unknown';
}

export function memoryProject(item: ScopedItem): string {
  if (memoryScopeOf(item) !== 'project') return '';
  return item.platform_source === 'basic-memory' ? item.noteStatus?.scope_label || item.scope_label || '' : item.project;
}

export function groupMemories(items: FeedItem[]) {
  const groups: Record<MemoryScope, FeedItem[]> = { global: [], project: [], unknown: [] };
  for (const item of items) groups[memoryScopeOf(item)].push(item);
  return MEMORY_SCOPES.filter(scope => groups[scope.id].length)
    .map(scope => ({ ...scope, items: groups[scope.id] }));
}
function normalized(text: string): string {
  return text.normalize('NFKC').toLocaleLowerCase().replaceAll('\\', '/');
}
function matches(text: string, terms: string[]): boolean {
  const haystack = normalized(text);
  return terms.every(term => haystack.includes(term));
}
export function filterMemories(items: FeedItem[], filters: MemoryFilters, now: number): FeedItem[] {
  const terms = normalized(filters.query).trim().split(/\s+/u).filter(Boolean);
  const cutoff = filters.days ? now - filters.days * 86400000 : 0;
  return items.filter(item => {
    if (filters.source && item.platform_source !== filters.source) return false;
    if (filters.memoryScope && memoryScopeOf(item) !== filters.memoryScope) return false;
    if (cutoff && (!item.created_at_epoch || item.created_at_epoch < cutoff)) return false;
    if (filters.categories.length && !filters.categories.includes(categoryOf(item))) return false;
    const text = item.itemType === 'observation'
      ? [item.title, item.subtitle, item.note_path, item.narrative, item.text, item.facts, item.concepts, item.files_read, item.files_modified]
      : item.itemType === 'summary'
        ? [item.request, item.investigated, item.learned, item.completed, item.next_steps, item.notes]
        : [item.prompt_text];
    return matches([item.project, memoryProject(item), item.platform_source, ...text].filter(Boolean).join(' '), terms);
  });
}
export function filterSessions(items: SessionCatalogEntry[], filters: MemoryFilters, now: number): SessionCatalogEntry[] {
  const terms = normalized(filters.query).trim().split(/\s+/u).filter(Boolean);
  const cutoff = filters.days ? now - filters.days * 86400000 : 0;
  return items.filter(item => (!filters.source || item.platform_source === filters.source)
    && (!cutoff || !!item.started_at_epoch && item.started_at_epoch >= cutoff)
    && matches([item.custom_title, item.content_session_id, item.project, item.platform_source].filter(Boolean).join(' '), terms));
}
