import clsx from 'clsx';
import type { HTMLAttributes, ReactNode } from 'react';
import styles from './Panel.module.css';

export function Panel({ className, ...props }: HTMLAttributes<HTMLElement>) {
  return <section className={clsx(styles.panel, className)} {...props} />;
}

interface PanelHeaderProps {
  title: ReactNode;
  level?: 2 | 3;
  description?: ReactNode;
  actions?: ReactNode;
}

export function PanelHeader({ title, level = 3, description, actions }: PanelHeaderProps) {
  const Heading = level === 2 ? 'h2' : 'h3';
  return (
    <header className={styles.header}>
      <div className={styles.heading}>
        <Heading className={level === 2 ? styles.title2 : styles.title3}>{title}</Heading>
        {description && <p className={styles.description}>{description}</p>}
      </div>
      {actions && <div className={styles.actions}>{actions}</div>}
    </header>
  );
}

export function PanelBody({ className, ...props }: HTMLAttributes<HTMLDivElement>) {
  return <div className={clsx(styles.body, className)} {...props} />;
}
