import React, { useRef, useEffect } from 'react';
import { FeedItem } from '../types';
import { groupMemories } from '../utils/quick-filter';
import type { DeletableItemType } from '../utils/feed-deletion';
import { ObservationCard } from './ObservationCard';
import { SummaryCard } from './SummaryCard';
import { PromptCard } from './PromptCard';
import { ScrollToTop } from './ScrollToTop';
import { UI } from '../constants/ui';

interface FeedProps {
  /** Newest first; build with buildFeedItems. */
  items: FeedItem[];
  groupByScope?: boolean;
  manualLoadMore?: boolean;
  /** Rendered at the top of the scrolling column (view tabs, session header). */
  header?: React.ReactNode;
  onLoadMore: () => void;
  onDeleted: (itemType: DeletableItemType, id: number) => void;
  isLoading: boolean;
  hasMore: boolean;
  loadError?: string | null;
}

export function Feed({ items, header, onLoadMore, onDeleted, isLoading, hasMore, loadError, manualLoadMore = false, groupByScope = false }: FeedProps) {
  const loadMoreRef = useRef<HTMLDivElement>(null);
  const feedRef = useRef<HTMLDivElement>(null);
  const onLoadMoreRef = useRef(onLoadMore);

  useEffect(() => {
    onLoadMoreRef.current = onLoadMore;
  }, [onLoadMore]);

  useEffect(() => {
    const element = loadMoreRef.current;
    if (!element) return;

    const observer = new IntersectionObserver(
      (entries) => {
        const first = entries[0];
        // A notification can arrive after React removed this sentinel but before
        // this effect's cleanup ran, e.g. once the first page of an empty feed
        // started loading and failed. hasMore/isLoading/loadError are stale then,
        // so only a sentinel that is still rendered may load.
        if (first.isIntersecting && first.target.isConnected && hasMore && !isLoading && !loadError) {
          onLoadMoreRef.current?.();
        }
      },
      { threshold: UI.LOAD_MORE_THRESHOLD }
    );

    observer.observe(element);

    return () => {
      if (element) {
        observer.unobserve(element);
      }
      observer.disconnect();
    };
  }, [hasMore, isLoading, loadError, manualLoadMore]);

  const card = (item: FeedItem) => {
    const key = `${item.itemType}-${item.id}`;
    if (item.itemType === 'observation') return <ObservationCard key={key} observation={item} onDeleted={onDeleted} />;
    if (item.itemType === 'summary') return <SummaryCard key={key} summary={item} onDeleted={onDeleted} />;
    return <PromptCard key={key} prompt={item} />;
  };

  return (
    <main className="feed" ref={feedRef} aria-label="Memory timeline">
      <ScrollToTop targetRef={feedRef} />
      <div className="feed-content">
        {header}
        <div className="rail-memory-grid">
          {groupByScope ? groupMemories(items).flatMap(group => [
            <h3 className="archive-scope-heading" key={group.id}>
              {group.heading}<span aria-hidden="true">{group.items.length}</span>
            </h3>,
            ...(group.projects.length ? group.projects.flatMap(project => [
              <h4 className="archive-project-heading" key={group.id + '-' + project.id}>{project.label}</h4>,
              ...project.folders.flatMap(folder => [
                project.folders.length > 1 && folder.label && (
                  <h5 className="archive-folder-heading" key={JSON.stringify([group.id, project.id, folder.id])}>{folder.label}</h5>
                ),
                ...folder.items.map(card),
              ]),
            ]) : group.items.map(card)),
          ]) : items.map(card)}
        </div>
        {items.length === 0 && !isLoading && !loadError && (
          <div className="memory-empty-state">
            <h3>{manualLoadMore ? '已载入的内容中没有匹配项' : '暂无记忆记录'}</h3>
          </div>
        )}
        {isLoading && (
          <div style={{ textAlign: 'center', padding: '20px', color: 'var(--color-text-muted)' }}>
            <div className="spinner" style={{ display: 'inline-block', marginRight: '10px' }}></div>
            正在载入…
          </div>
        )}
        {loadError && !isLoading && (
          <div role="alert" style={{ textAlign: 'center', padding: '20px' }}>
            <p>{loadError}</p>
            <button onClick={onLoadMore}>重试</button>
          </div>
        )}
        {hasMore && !isLoading && !loadError && (
          manualLoadMore ? <button className="rail-filter-more" onClick={onLoadMore}>继续载入以扩大筛选范围</button> : <div ref={loadMoreRef} style={{ height: '20px', margin: '10px 0' }} />
        )}
      </div>
    </main>
  );
}
