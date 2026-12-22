import clsx from 'clsx';
import { memo, useLayoutEffect, useRef } from 'react';
import type { Run } from '../../api/types';
import { CodeBlock, Disclosure } from '../../components/ui/Content';
import { Notice } from '../../components/ui/Feedback';
import { Icon, type IconName } from '../../components/ui/Icon';
import { Markdown } from '../../components/ui/Markdown';
import { RUN_POLL_SECONDS } from '../../hooks/queries';
import { date, exactCount, plural } from '../../lib/format';
import { toolSummary, type ConversationView, type ToolStatus, type ViewEntry } from '../../lib/conversation';
import { isActive } from '../../lib/outputs';
import styles from './Conversation.module.css';

const TOOL_STATUS: Record<ToolStatus, string> = { running: 'Running', completed: 'Finished', failed: 'Failed', unknown: 'Status not reported' };
const SPEAKERS: Record<'assistant' | 'user' | 'status', [string, IconName]> = {
  assistant: ['Assistant', 'spark'],
  user: ['User', 'file'],
  status: ['Run status', 'info'],
};
const FOLLOW_THRESHOLD_PX = 24;

export function ConversationTab({ run, view, onShowPrompt }: { run: Run; view: ConversationView; onShowPrompt: () => void }) {
  const live = isActive(run);
  const streamRef = useRef<HTMLDivElement>(null);
  const followRef = useRef(true);
  // Follow new entries only while the reader is already at the bottom.
  useLayoutEffect(() => {
    const stream = streamRef.current;
    if (stream && followRef.current) stream.scrollTop = stream.scrollHeight;
  }, [view.entries.length]);
  const warnings = view.truncated
    ? ['Bounded view: earlier activity or long entries may be omitted. The raw log below is the complete saved tail.', ...view.warnings]
    : view.warnings;

  return (
    <section className={styles.conversation}>
      <div className={styles.heading}>
        <div>
          <h3>{live ? 'Live conversation' : 'Conversation'}</h3>
          <p>
            {live
              ? `Refreshes every ${RUN_POLL_SECONDS} seconds and follows new entries while you are at the bottom.`
              : `${plural(view.entries.length, 'entry', 'entries')} in recorded order`}
          </p>
        </div>
        <button type="button" className={styles.link} onClick={onShowPrompt}>
          Prompt snapshot <Icon name="arrow" size={12} />
        </button>
      </div>
      {warnings.length > 0 && (
        <Notice tone="info">
          {warnings.map((warning) => (
            <p key={warning}>{warning}</p>
          ))}
        </Notice>
      )}
      {view.entries.length ? (
        <div
          ref={streamRef}
          className={styles.stream}
          role="region"
          tabIndex={0}
          aria-label="Agent conversation"
          onScroll={(event) => {
            const stream = event.currentTarget;
            followRef.current = stream.scrollTop + stream.clientHeight >= stream.scrollHeight - FOLLOW_THRESHOLD_PX;
          }}
        >
          {view.entries.map((entry) => (
            <Entry key={entry.key} entry={entry} />
          ))}
        </div>
      ) : (
        <div className={styles.empty}>
          <strong>{live ? 'Waiting for agent activity' : 'No readable conversation recorded'}</strong>
          <p>{live ? 'Messages and tool calls appear when the harness reports them.' : 'The raw saved log remains available below.'}</p>
        </div>
      )}
      <Disclosure summary="Raw harness log">
        <p className={styles.meta}>
          {view.source}
          {view.eventsRead !== null && ` · ${exactCount(view.eventsRead)} events read`}
          {view.hiddenEvents !== null && ` · ${exactCount(view.hiddenEvents)} protocol events hidden`}
        </p>
        <CodeBlock>{run.log_tail || (live ? 'Waiting for harness output…' : 'No log output was recorded.')}</CodeBlock>
      </Disclosure>
    </section>
  );
}

const Entry = memo(function Entry({ entry }: { entry: ViewEntry }) {
  const time = entry.timestamp && Number.isFinite(Date.parse(entry.timestamp)) ? <time dateTime={entry.timestamp}>{date(entry.timestamp)}</time> : null;
  const raw = entry.raw && (
    <Disclosure summary="Raw event">
      <CodeBlock>{entry.raw}</CodeBlock>
    </Disclosure>
  );
  const truncated = entry.truncated && <p className={styles.note}>This entry is truncated in the recorded view.</p>;

  if (entry.role === 'tool') {
    const summary = toolSummary(entry);
    const failure = entry.toolStatus === 'failed' ? entry.toolOutput || entry.text || 'The tool reported a failure without further details.' : '';
    return (
      <article className={clsx(styles.entry, styles.tool)}>
        <header className={styles.entryHeader}>
          <span className={styles.speaker}>
            <Icon name="terminal" size={14} />
            {entry.toolName || 'Tool call'}
          </span>
          <span className={clsx(styles.toolStatus, styles[entry.toolStatus])}>{TOOL_STATUS[entry.toolStatus]}</span>
          {time}
        </header>
        {summary && <p className={styles.toolSummary}>{summary}</p>}
        {failure && <p className={styles.toolError}>{failure.length > 600 ? `${failure.slice(0, 600)}…` : failure}</p>}
        <div className={styles.toolDetails}>
          {entry.toolInput && (
            <Disclosure summary="Inputs">
              <CodeBlock>{entry.toolInput}</CodeBlock>
            </Disclosure>
          )}
          {entry.toolOutput && (
            <Disclosure summary="Output">
              <CodeBlock>{entry.toolOutput}</CodeBlock>
            </Disclosure>
          )}
          {raw}
        </div>
        {truncated}
      </article>
    );
  }

  const [speaker, icon] = SPEAKERS[entry.role];
  return (
    <article className={clsx(styles.entry, styles[entry.role])}>
      <header className={styles.entryHeader}>
        <span className={styles.speaker}>
          <Icon name={icon} size={14} />
          {speaker}
        </span>
        {time}
      </header>
      {entry.role === 'assistant' ? <Markdown source={entry.text} stripFrontmatter={false} compact /> : <p className={styles.message}>{entry.text}</p>}
      {truncated}
      {raw}
    </article>
  );
});
