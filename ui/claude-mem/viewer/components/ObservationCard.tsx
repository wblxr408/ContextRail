import React, { useState } from 'react';
import { Observation } from '../types';
import { formatDate } from '../utils/formatters';
import { ObservationMediaSection } from './ObservationMedia';
import type { DeletableItemType } from '../utils/feed-deletion';
import { parseStoredStringList } from '../utils/stored-string-list';
import { archiveLabel, hasProjectScope, memoryFolder, memoryProject, memoryScopeOf } from '../utils/quick-filter';

interface ObservationCardProps {
  observation: Observation;
  onDeleted: (itemType: DeletableItemType, id: number) => void;
}

function stripProjectRoot(filePath: string): string {
  const markers = ['/Scripts/', '/src/', '/plugin/', '/docs/'];

  for (const marker of markers) {
    const index = filePath.indexOf(marker);
    if (index !== -1) {
      return filePath.substring(index + 1);
    }
  }

  const projectIndex = filePath.indexOf('claude-mem/');
  if (projectIndex !== -1) {
    return filePath.substring(projectIndex + 'claude-mem/'.length);
  }

  const parts = filePath.split('/');
  return parts.length > 3 ? parts.slice(-3).join('/') : filePath;
}

function noteBody(text: string, title: string, bodyOnly = false) {
  // Only older/full Markdown rows still carry frontmatter. A preview can
  // legitimately begin with a divider around a condition or exception.
  const lines = text.replace(/^\uFEFF/, '').split(/\r?\n/);
  if (!bodyOnly && lines[0]?.trim() === '---') {
    const end = lines.findIndex((line, i) => i > 0 && ['---', '...'].includes(line.trim()));
    if (end > 0) lines.splice(0, end + 1);
  }
  while (lines.length && !lines[0].trim()) lines.shift();
  if (lines[0]?.replace(/^#+\s+/, '').trim() === title.trim()) lines.shift();
  return lines.join('\n').trim();
}

export function ObservationCard({ observation }: ObservationCardProps) {
  const [expanded, setExpanded] = useState(false);
  const isNote = observation.platform_source === 'basic-memory';
  const title = observation.title || '未命名记录';
  const text = observation.narrative || observation.text || '';
  const body = isNote ? noteBody(text, title, observation.note_body_only) : text.trim();
  const status = observation.noteStatus;
  const date = observation.created_at_epoch ? formatDate(observation.created_at_epoch) : '';
  const source = isNote ? 'Basic Memory' : observation.platform_source === 'codex' ? 'Codex' : 'Claude';
  const scope = memoryScopeOf(observation);
  const folder = memoryFolder(observation);
  const scopeLabel = hasProjectScope(scope) ? memoryProject(observation) || '项目内' : scope === 'global' ? '跨项目' : '范围待确认';
  const detailLabel = archiveLabel(observation);
  const statusLabel = status === undefined ? '正在核对笔记状态…' : !status ? '状态暂时无法核对，仅供参考。'
    : status.usable_as_current ? '可用作当前资料。'
    : status.state === 'superseded' ? '已有更新版本。' : '历史资料，仅供参考。';

  const facts = parseStoredStringList(observation.facts);
  const concepts = parseStoredStringList(observation.concepts);
  const filesRead = parseStoredStringList(observation.files_read).map(stripProjectRoot);
  const filesModified = parseStoredStringList(observation.files_modified).map(stripProjectRoot);

  const details = [...facts, ...concepts, ...filesRead, ...filesModified];
  const canExpand = body.length > 130 || body.split('\n').length > 3;
  return (
    <article className="card archive-entry">
      <header className="archive-byline">
        <span>{source} · <strong className="archive-scope-label">{scopeLabel}</strong></span>
        {detailLabel && <span>{detailLabel}</span>}
        <span>{date}</span>
      </header>
      {folder && <p className="archive-folder-label">{folder}</p>}
      <h3 className="card-title">{title}</h3>
      {body && <div className={expanded || !canExpand ? 'archive-body' : 'archive-body preview'}>{body}</div>}
      {isNote && ['superseded', 'expired', 'disputed'].includes(status?.state || '') &&
        <p className="archive-caution">{statusLabel}</p>}
      <div className="archive-actions">
        {canExpand && <button type="button" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
          {expanded ? '收起' : '展开正文'}
        </button>}
        {isNote && <a href={'/api/rail/note?id=' + observation.id} target="_blank" rel="noreferrer">打开原文 ↗</a>}
      </div>
      {isNote ? <details className="archive-source">
        <summary>来源信息</summary>
        <p>{statusLabel}</p>
        {observation.note_path && <p>{observation.note_path}</p>}
      </details> : details.length > 0 && <details className="archive-source">
        <summary>相关资料</summary>
        <ul>{details.map((fact, i) => <li key={i}>{fact}</li>)}</ul>
      </details>}
      {/* Attached images: only rows with validated media refs render this */}
      {observation.media && observation.media.attachments.length > 0 && (
        <ObservationMediaSection observationId={observation.id} media={observation.media} />
      )}

    </article>
  );
}
