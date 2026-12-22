import clsx from 'clsx';
import { useState, type ReactNode } from 'react';
import { Link } from 'react-router';
import { Icon, type IconName } from './Icon';
import styles from './Content.module.css';

interface PageHeaderProps {
  title: ReactNode;
  description?: ReactNode;
  eyebrow?: ReactNode;
  back?: { to: string; label: string };
  actions?: ReactNode;
  children?: ReactNode;
}

export function PageHeader({ title, description, eyebrow, back, actions, children }: PageHeaderProps) {
  return (
    <>
      {back && (
        <Link className={styles.back} to={back.to}>
          <Icon name="back" size={13} />
          {back.label}
        </Link>
      )}
      <header className={styles.pageHeader}>
        <div className={styles.pageHeading}>
          {eyebrow && <div className={styles.eyebrow}>{eyebrow}</div>}
          <h1>{title}</h1>
          {description && <p className={styles.description}>{description}</p>}
          {children}
        </div>
        {actions && <div className={styles.actions}>{actions}</div>}
      </header>
    </>
  );
}

export function SectionTitle({ title, count, actions }: { title: ReactNode; count?: number; actions?: ReactNode }) {
  return (
    <div className={styles.section}>
      <h2>
        {title}
        {count !== undefined && <span className={styles.countPill}>{count}</span>}
      </h2>
      {actions && <div className={styles.actions}>{actions}</div>}
    </div>
  );
}

export function MetaList({ children }: { children: ReactNode }) {
  return <dl className={styles.metaList}>{children}</dl>;
}

export function MetaItem({ label, children, mono = false }: { label: ReactNode; children: ReactNode; mono?: boolean }) {
  return (
    <div className={styles.metaItem}>
      <dt>{label}</dt>
      <dd className={mono ? 'mono' : undefined}>{children}</dd>
    </div>
  );
}

export function Tag({ tone = 'default', icon, children }: { tone?: 'default' | 'suite' | 'warning'; icon?: IconName; children: ReactNode }) {
  return (
    <span className={clsx(styles.tag, styles[tone])}>
      {icon && <Icon name={icon} size={11} />}
      {children}
    </span>
  );
}

/** Collapsed details whose content mounts only while open, so long transcripts stay light. */
export function Disclosure({ summary, children }: { summary: ReactNode; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  return (
    <details className={styles.disclosure} open={open} onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary>{summary}</summary>
      {open && <div className={styles.disclosureBody}>{children}</div>}
    </details>
  );
}

export function CodeBlock({ children, className }: { children: ReactNode; className?: string }) {
  return <pre className={clsx(styles.code, className)}>{children}</pre>;
}

export function Footnote({ children }: { children: ReactNode }) {
  return <p className={styles.footnote}>{children}</p>;
}

export function TextLink({ to, children }: { to: string; children: ReactNode }) {
  return (
    <Link className={styles.textLink} to={to}>
      {children}
      <Icon name="arrow" size={12} />
    </Link>
  );
}
