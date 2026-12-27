import React, { useEffect, useRef, useState } from 'react';
import { CategoryFilter } from './CategoryFilter';
import { hasProjectScope, MEMORY_SCOPES, type MemoryFilters } from '../utils/quick-filter';

interface Props {
  value: MemoryFilters;
  onChange: (value: MemoryFilters) => void;
  onClear: () => void;
  counts: Record<string, number>;
  matched: number;
  loaded: number;
  hasMore: boolean;
  sessions: boolean;
  sourceProject: string;
}

interface FolderEntry { id: string; label: string; count: number }
interface ProjectEntry extends FolderEntry { folders: FolderEntry[] }

// Changing scope or source remounts this picker so late responses cannot replace its options.
function ProjectFilters({ value, sourceProject, onChange }: Pick<Props, 'value' | 'sourceProject' | 'onChange'>) {
  const [projects, setProjects] = useState<ProjectEntry[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    const params = new URLSearchParams();
    if (value.memoryScope === 'archived') params.set('memoryScope', 'archived');
    if (sourceProject) params.set('project', sourceProject);
    if (value.source) params.set('platformSource', value.source);
    const load = async () => {
      try {
        const response = await fetch('/api/rail/memory-folders' + (params.size ? '?' + params : ''), { signal: controller.signal });
        if (!response.ok) throw new Error();
        const catalog = await response.json();
        if (!Array.isArray(catalog.projects)) throw new Error();
        if (!controller.signal.aborted) setProjects(catalog.projects);
      } catch {
        if (!controller.signal.aborted) setFailed(true);
      }
    };
    void load();
    return () => controller.abort();
  }, [sourceProject, value.source, value.memoryScope, attempt]);

  if (failed) return <div className="archive-project-controls" role="alert">
    暂时无法读取项目目录
    <button className="rail-filter-clear" onClick={() => { setFailed(false); setAttempt(n => n + 1); }}>重试</button>
  </div>;

  const selected = projects?.find(project => project.id === value.memoryProject);
  const folders = selected?.folders ?? [];
  return <div className="archive-project-controls" role="group" aria-label="项目与文件夹" aria-busy={!projects}>
    <label className="rail-filter-time">项目
      <select aria-label="筛选记忆项目" value={value.memoryProject} disabled={!projects?.length}
        onChange={event => onChange({ ...value, memoryProject: event.target.value, memoryFolder: '' })}>
        <option value="">{!projects ? '正在载入…' : projects.length ? '全部项目' : '暂无项目'}</option>
        {projects?.map(project => <option key={project.id} value={project.id}>{project.label}</option>)}
      </select>
    </label>
    <label className="rail-filter-time">文件夹
      <select aria-label="筛选笔记文件夹" value={value.memoryFolder} disabled={!folders.length}
        onChange={event => onChange({ ...value, memoryFolder: event.target.value })}>
        <option value="">{!selected ? '先选择项目' : '全部文件夹'}</option>
        {folders.map(folder => <option key={folder.id} value={folder.id}>{folder.label}</option>)}
      </select>
    </label>
  </div>;
}
const SOURCES = [['', '全部来源'], ['basic-memory', 'Basic Memory'], ['codex', 'Codex'], ['claude', 'Claude']];
const CATEGORY_LABELS = { prompt: '请求', summary: '摘要', discovery: '发现', decision: '决策', bugfix: '修复', feature: '功能', refactor: '重构', change: '变更', security_alert: '安全警报', security_note: '安全记录', other: '其他' };
export function QuickFilters({ value, sourceProject, onChange, onClear, counts, matched, loaded, hasMore, sessions }: Props) {
  const input = useRef<HTMLInputElement>(null);
  useEffect(() => {
    const focusSearch = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement;
      if (event.key === '/' && !event.ctrlKey && !event.altKey && !event.metaKey
        && !target.closest('input,textarea,select,[contenteditable="true"]')) {
        event.preventDefault();
        input.current?.focus();
      }
    };
    window.addEventListener('keydown', focusSearch);
    return () => window.removeEventListener('keydown', focusSearch);
  }, []);
  return <section className="rail-quick-filters" aria-label="快速筛选档案">
    <div className="rail-filter-search">
      <span aria-hidden="true">⌕</span>
      <input ref={input} type="search" aria-label="搜索记忆档案" value={value.query}
        placeholder={sessions ? '搜索会话或项目…' : '搜索项目、标题、正文或路径…'}
        onChange={event => onChange({ ...value, query: event.target.value })}
        onKeyDown={event => { if (event.key === 'Escape') onChange({ ...value, query: '' }); }} />
      <kbd title="按斜杠聚焦搜索，Esc 清除关键词">/</kbd>
      <button className="rail-filter-clear" onClick={onClear}>清除筛选</button>
    </div>
    <div className="rail-filter-options">
      {!sessions && <div className="rail-filter-sources archive-scope-filters" role="group" aria-label="记忆适用范围">
        <button type="button" aria-pressed={!value.memoryScope}
          onClick={() => onChange({ ...value, memoryScope: '' })}>全部分区</button>
        {MEMORY_SCOPES.map(({ id, label }) => <button type="button" key={id} aria-pressed={value.memoryScope === id}
          onClick={() => onChange({ ...value, memoryScope: id })}>{label}</button>)}
      </div>}
      <div className="rail-filter-sources" role="group" aria-label="来源快捷筛选">
        {SOURCES.map(([source, label]) => <button key={source || 'all'} aria-pressed={value.source === source}
          onClick={() => onChange({ ...value, source })}>{label}</button>)}
      </div>
      <label className="rail-filter-time">时间 <select aria-label="筛选档案时间" value={value.days}
        onChange={event => onChange({ ...value, days: Number(event.target.value) })}>
        <option value="0">全部时间</option><option value="1">最近24小时</option>
        <option value="7">最近7天</option><option value="30">最近30天</option>
      </select></label>
      <span className="rail-filter-result" role="status" aria-live="polite">已载入 {loaded} 条{matched !== loaded && ` · 匹配 ${matched} 条`}{hasMore && (sessions || value.query || value.days || value.categories.length ? ' · 仅筛选已载入内容' : ' · 还有更多')}</span>
    </div>
    {!sessions && hasProjectScope(value.memoryScope) &&
      <ProjectFilters key={JSON.stringify([sourceProject, value.source, value.memoryScope])} value={value} sourceProject={sourceProject} onChange={onChange} />}
    {!sessions && <CategoryFilter labels={CATEGORY_LABELS} categoryCounts={counts} activeCategories={new Set(value.categories)}
      onToggle={category => onChange({ ...value, categories: value.categories.includes(category) ? value.categories.filter(c => c !== category) : [...value.categories, category] })}
      filteredCount={matched} totalCount={loaded} totalIsPartial={hasMore} />}
  </section>;
}
