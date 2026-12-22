import clsx from 'clsx';
import type { ReactNode } from 'react';
import { Icon, type IconName } from './Icon';
import styles from './Feedback.module.css';

type NoticeTone = 'info' | 'warning' | 'error';
const noticeIcons: Record<NoticeTone, IconName> = { info: 'info', warning: 'alert', error: 'alert' };

export function Notice({ tone = 'warning', children }: { tone?: NoticeTone; children: ReactNode }) {
  return (
    <div className={clsx(styles.notice, styles[tone])} role={tone === 'error' ? 'alert' : undefined}>
      <Icon name={noticeIcons[tone]} size={16} />
      <div className={styles.noticeBody}>{children}</div>
    </div>
  );
}

interface EmptyStateProps {
  icon?: IconName;
  title: string;
  description?: ReactNode;
  action?: ReactNode;
}

export function EmptyState({ icon = 'runs', title, description, action }: EmptyStateProps) {
  return (
    <div className={styles.empty}>
      <Icon name={icon} size={28} />
      <h3>{title}</h3>
      {description && <p>{description}</p>}
      {action}
    </div>
  );
}

export function Loading({ label = 'Loading…' }: { label?: string }) {
  return (
    <div className={styles.loading} role="status">
      <span className={styles.spinner} aria-hidden="true" />
      <p>{label}</p>
    </div>
  );
}

export function InlineEmpty({ children }: { children: ReactNode }) {
  return <div className={styles.inlineEmpty}>{children}</div>;
}

export function ErrorPanel({ title, error, onRetry }: { title: string; error: Error; onRetry?: () => void }) {
  return (
    <div className={styles.errorPanel} role="alert">
      <Icon name="alert" size={28} />
      <h2>{title}</h2>
      <p>{error.message}</p>
      {onRetry && (
        <button type="button" className={styles.retry} onClick={onRetry}>
          <Icon name="refresh" size={14} /> Try again
        </button>
      )}
    </div>
  );
}
