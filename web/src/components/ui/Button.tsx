import clsx from 'clsx';
import type { AnchorHTMLAttributes, ButtonHTMLAttributes, ReactNode } from 'react';
import { Link, type LinkProps } from 'react-router';
import { Icon, type IconName } from './Icon';
import styles from './Button.module.css';

export type ButtonVariant = 'primary' | 'secondary' | 'ghost' | 'danger' | 'soft';
export type ButtonSize = 'md' | 'sm';

interface StyleProps {
  variant?: ButtonVariant;
  size?: ButtonSize;
  icon?: IconName;
  children?: ReactNode;
}

const buttonClass = (variant: ButtonVariant = 'secondary', size: ButtonSize = 'md', className?: string) =>
  clsx(styles.button, styles[variant], size === 'sm' && styles.small, className);

function Content({ icon, size, children }: StyleProps) {
  return (
    <>
      {icon && <Icon name={icon} size={size === 'sm' ? 13 : 14} />}
      {children}
    </>
  );
}

export function Button({ variant, size, icon, className, children, type = 'button', ...props }: StyleProps & ButtonHTMLAttributes<HTMLButtonElement>) {
  return (
    <button type={type} className={buttonClass(variant, size, className)} {...props}>
      <Content icon={icon} size={size}>
        {children}
      </Content>
    </button>
  );
}

export function ButtonLink({ variant, size, icon, className, children, ...props }: StyleProps & LinkProps) {
  return (
    <Link className={buttonClass(variant, size, className)} {...props}>
      <Content icon={icon} size={size}>
        {children}
      </Content>
    </Link>
  );
}

/** Opens saved output or a running app in a new tab, without sharing the opener. */
export function ExternalButton({ variant, size, icon = 'external', className, children, ...props }: StyleProps & AnchorHTMLAttributes<HTMLAnchorElement>) {
  return (
    <a className={buttonClass(variant, size, className)} target="_blank" rel="noopener noreferrer" {...props}>
      <Content icon={icon} size={size}>
        {children}
      </Content>
    </a>
  );
}
