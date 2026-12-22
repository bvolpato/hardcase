import clsx from 'clsx';
import type { Run, RunStatus } from '../../api/types';
import { contentLabels, contentState, qaLabels, qaSummary, type ContentState, type QaState } from '../../lib/qa';
import { statusLabel } from '../../lib/format';
import styles from './Badge.module.css';

type Tone = 'success' | 'warning' | 'danger' | 'neutral';

interface BadgeProps {
  tone: Tone;
  children: React.ReactNode;
  title?: string;
  pulse?: boolean;
}

export function Badge({ tone, children, title, pulse }: BadgeProps) {
  return (
    <span className={clsx(styles.badge, styles[tone], pulse && styles.pulse)} title={title}>
      {children}
    </span>
  );
}

const runTones: Record<RunStatus, Tone> = {
  completed: 'success',
  running: 'warning',
  queued: 'warning',
  failed: 'danger',
  timed_out: 'danger',
  cancelled: 'neutral',
  interrupted: 'neutral',
};

export function RunStatusBadge({ status }: { status: RunStatus }) {
  return (
    <Badge tone={runTones[status] ?? 'neutral'} pulse={status === 'running'}>
      {statusLabel(status).replace(/^./, (letter) => letter.toUpperCase())}
    </Badge>
  );
}

const contentTones: Record<ContentState, Tone> = {
  passed: 'success',
  failed: 'danger',
  missing: 'danger',
  partial: 'warning',
  unverified: 'neutral',
};

function ContentChecksBadge({ run }: { run: Run }) {
  const state = contentState(run);
  return (
    <Badge tone={contentTones[state]} title="Baseline content checks (file validity and structure). Not a whole-task verdict.">
      Content: {contentLabels[state]}
    </Badge>
  );
}

const qaTones: Record<QaState, Tone> = { passed: 'success', partial: 'warning', failed: 'danger', not_assessed: 'neutral' };

export function QaBadge({ state, title, prefixed = false }: { state: QaState; title?: string; prefixed?: boolean }) {
  return (
    <Badge tone={qaTones[state]} title={title ?? 'Recorded Independent QA scope only. Not a whole-task verdict.'}>
      {prefixed ? `QA: ${qaLabels[state]}` : qaLabels[state]}
    </Badge>
  );
}

export function RunQaBadge({ run, prefixed = false }: { run: Run; prefixed?: boolean }) {
  const summary = qaSummary(run);
  const title = summary.checks.length
    ? `${summary.scopes.join('; ')}. Recorded scope only; partial is not automatically a failure.`
    : 'No Independent QA result is recorded. Content and browser checks are separate.';
  return <QaBadge state={summary.status} title={title} prefixed={prefixed} />;
}

export function CheckBadges({ run }: { run: Run }) {
  return (
    <span className={styles.group}>
      <ContentChecksBadge run={run} />
      <RunQaBadge run={run} prefixed />
    </span>
  );
}
