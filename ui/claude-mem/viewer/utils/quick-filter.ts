import type { FeedItem, MemoryScope, Observation, SessionCatalogEntry } from '../types';
import { categoryOf } from './category.js';

export interface MemorySelection {
  memoryScope: MemoryScope | '';
  memoryProject: string;
  memoryFolder: string;
}
export const ALL_MEMORIES: MemorySelection = { memoryScope: '', memoryProject: '', memoryFolder: '' };

export interface MemoryFilters extends MemorySelection {
  query: string;
  source: string;
  days: number;
  categories: string[];
}
export const EMPTY_MEMORY_FILTERS: MemoryFilters = { ...ALL_MEMORIES, query: '', source: '', days: 0, categories: [] };

export const MEMORY_SCOPES = [
  { id: 'global', label: '跨项目', heading: '跨项目经验' },
  { id: 'project', label: '项目内', heading: '项目内记忆' },
  { id: 'unknown', label: '待确认', heading: '范围待确认' },
] as const;

type ScopedItem = Pick<Observation, 'platform_source' | 'project' | 'memory_scope' | 'scope_label' | 'noteStatus' | 'memory_project' | 'memory_folder' | 'folder_label'>;
export function memoryScopeOf(item: ScopedItem): MemoryScope {
  if (item.platform_source === 'codex' || item.platform_source === 'claude') return 'project';
  const scope = item.noteStatus?.memory_scope ?? item.memory_scope;
  return scope === 'global' || scope === 'project' ? scope : 'unknown';
}

export function memoryProject(item: ScopedItem): string {
  if (memoryScopeOf(item) !== 'project') return '';
  return item.noteStatus?.scope_label || item.scope_label || (item.platform_source === 'basic-memory' ? '' : item.project);
}

export function memoryFolder(item: ScopedItem): string {
  return memoryScopeOf(item) === 'project' ? item.noteStatus?.folder_label || item.folder_label || '' : '';
}

const projectId = (item: ScopedItem) => item.noteStatus?.memory_project ?? item.memory_project;
const folderId = (item: ScopedItem) => item.noteStatus?.memory_folder ?? item.memory_folder;

export function matchesSelection(item: ScopedItem, selection: MemorySelection): boolean {
  if (selection.memoryScope && memoryScopeOf(item) !== selection.memoryScope) return false;
  if (selection.memoryScope !== 'project' || !selection.memoryProject) return true;
  return projectId(item) === selection.memoryProject && (!selection.memoryFolder || folderId(item) === selection.memoryFolder);
}

function projectGroups(items: FeedItem[]) {
  // Identity comes from the archive, never a display name that may repeat.
  type Folder = { id: string; label: string; items: FeedItem[] };
  const projects = new Map<string, { id: string; label: string; folders: Map<string, Folder> }>();
  for (const item of items) {
    const id = projectId(item) ?? '';
    const folder = folderId(item) ?? '';
    if (!projects.has(id)) projects.set(id, { id, label: id ? memoryProject(item) : '项目待确认', folders: new Map() });
    const folders = projects.get(id)!.folders;
    if (!folders.has(folder)) folders.set(folder, { id: folder, label: memoryFolder(item), items: [] });
    folders.get(folder)!.items.push(item);
  }
  return Array.from(projects.values(), group => ({ ...group, folders: [...group.folders.values()] }));
}

export function groupMemories(items: FeedItem[]) {
  const groups: Record<MemoryScope, FeedItem[]> = { global: [], project: [], unknown: [] };
  for (const item of items) groups[memoryScopeOf(item)].push(item);
  return MEMORY_SCOPES.filter(scope => groups[scope.id].length)
    .map(scope => ({ ...scope, items: groups[scope.id], projects: scope.id === 'project' ? projectGroups(groups.project) : [] }));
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
    if (!matchesSelection(item, filters)) return false;
    if (cutoff && (!item.created_at_epoch || item.created_at_epoch < cutoff)) return false;
    if (filters.categories.length && !filters.categories.includes(categoryOf(item))) return false;
    const text = item.itemType === 'observation'
      ? [item.title, item.subtitle, item.note_path, item.narrative, item.text, item.facts, item.concepts, item.files_read, item.files_modified]
      : item.itemType === 'summary'
        ? [item.request, item.investigated, item.learned, item.completed, item.next_steps, item.notes]
        : [item.prompt_text];
    return matches([item.project, memoryProject(item), memoryFolder(item), item.platform_source, ...text].filter(Boolean).join(' '), terms);
  });
}
export function filterSessions(items: SessionCatalogEntry[], filters: MemoryFilters, now: number): SessionCatalogEntry[] {
  const terms = normalized(filters.query).trim().split(/\s+/u).filter(Boolean);
  const cutoff = filters.days ? now - filters.days * 86400000 : 0;
  return items.filter(item => (!filters.source || item.platform_source === filters.source)
    && (!cutoff || !!item.started_at_epoch && item.started_at_epoch >= cutoff)
    && matches([item.custom_title, item.content_session_id, item.project, item.platform_source].filter(Boolean).join(' '), terms));
}
