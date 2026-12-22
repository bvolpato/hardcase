import clsx from 'clsx';
import type { ReactNode, TableHTMLAttributes } from 'react';
import styles from './Table.module.css';

/** Horizontally scrollable table. Cells opt into numeric alignment with the `num` class. */
export function Table({ className, children, ...props }: TableHTMLAttributes<HTMLTableElement> & { children: ReactNode }) {
  return (
    <div className={styles.wrap}>
      <table className={clsx(styles.table, className)} {...props}>
        {children}
      </table>
    </div>
  );
}

export function CellText({ primary, secondary, title }: { primary: ReactNode; secondary?: ReactNode; title?: string }) {
  return (
    <>
      <div className={styles.primary} title={title}>
        {primary}
      </div>
      {secondary !== undefined && <div className={styles.secondary}>{secondary}</div>}
    </>
  );
}

export const tableStyles = styles;
