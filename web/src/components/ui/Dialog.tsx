import * as RadixDialog from '@radix-ui/react-dialog';
import clsx from 'clsx';
import type { FormEvent, ReactNode } from 'react';
import { Icon } from './Icon';
import styles from './Dialog.module.css';

interface DialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: ReactNode;
  description?: ReactNode;
  size?: 'md' | 'lg' | 'xl';
  headerActions?: ReactNode;
  footer?: ReactNode;
  /** Wraps the body and footer in a form, so the footer can hold the submit button. */
  onSubmit?: (event: FormEvent<HTMLFormElement>) => void;
  /** Blocks Escape, outside clicks, and the close button, e.g. while a submission is in flight. */
  locked?: boolean;
  children: ReactNode;
}

export function Dialog({ open, onOpenChange, title, description, size = 'md', headerActions, footer, onSubmit, locked = false, children }: DialogProps) {
  const block = (event: Event) => {
    if (locked) event.preventDefault();
  };
  const content = (
    <>
      <div className={styles.body}>{children}</div>
      {footer && <footer className={styles.footer}>{footer}</footer>}
    </>
  );
  return (
    <RadixDialog.Root open={open} onOpenChange={(next) => !locked && onOpenChange(next)}>
      <RadixDialog.Portal>
        <RadixDialog.Overlay className={styles.overlay} />
        <RadixDialog.Content
          className={clsx(styles.content, styles[size])}
          onEscapeKeyDown={block}
          onPointerDownOutside={block}
          {...(description ? {} : { 'aria-describedby': undefined })}
        >
          <header className={styles.header}>
            <div className={styles.heading}>
              <RadixDialog.Title className={styles.title}>{title}</RadixDialog.Title>
              {description && <RadixDialog.Description className={styles.description}>{description}</RadixDialog.Description>}
            </div>
            <div className={styles.headerActions}>
              {headerActions}
              <RadixDialog.Close className={styles.close} aria-label="Close" disabled={locked}>
                <Icon name="close" size={18} />
              </RadixDialog.Close>
            </div>
          </header>
          {onSubmit ? (
            <form className={styles.form} onSubmit={onSubmit}>
              {content}
            </form>
          ) : (
            content
          )}
        </RadixDialog.Content>
      </RadixDialog.Portal>
    </RadixDialog.Root>
  );
}
