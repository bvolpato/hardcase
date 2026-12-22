import clsx from 'clsx';
import { useId, type InputHTMLAttributes, type ReactNode, type Ref, type SelectHTMLAttributes, type TextareaHTMLAttributes } from 'react';
import { Icon } from './Icon';
import styles from './Field.module.css';

interface SearchFieldProps {
  label: string;
  value: string;
  onChange: (value: string) => void;
  placeholder?: string;
  ref?: Ref<HTMLInputElement>;
}

export function SearchField({ label, value, onChange, placeholder, ref }: SearchFieldProps) {
  return (
    <label className={styles.search}>
      <Icon name="search" size={15} />
      <span className="visually-hidden">{label}</span>
      <input ref={ref} type="search" value={value} placeholder={placeholder} onChange={(event) => onChange(event.target.value)} />
    </label>
  );
}

interface SelectProps extends Omit<SelectHTMLAttributes<HTMLSelectElement>, 'onChange'> {
  label: string;
  value: string;
  onChange: (value: string) => void;
  showLabel?: boolean;
  children: ReactNode;
}

export function Select({ label, value, onChange, showLabel = false, className, children, ...props }: SelectProps) {
  const id = useId();
  return (
    <span className={clsx(styles.selectGroup, className)}>
      <label htmlFor={id} className={showLabel ? styles.inlineLabel : 'visually-hidden'}>
        {label}
      </label>
      <select id={id} className={styles.select} value={value} onChange={(event) => onChange(event.target.value)} {...props}>
        {children}
      </select>
    </span>
  );
}

export function Checkbox({ label, className, ...props }: { label: ReactNode } & InputHTMLAttributes<HTMLInputElement>) {
  return (
    <label className={clsx(styles.checkbox, className)}>
      <input type="checkbox" {...props} />
      {label}
    </label>
  );
}

interface FieldGroupProps {
  label: ReactNode;
  help?: ReactNode;
  /** Spread `describedBy` onto the control as `aria-describedby`; it is undefined without help text. */
  children: (id: string, describedBy: string | undefined) => ReactNode;
}

/** Associates a label and help text with the control rendered by the child function. */
export function FieldGroup({ label, help, children }: FieldGroupProps) {
  const id = useId();
  const helpId = `${id}-help`;
  return (
    <div className={styles.group}>
      <label htmlFor={id} className={styles.label}>
        {label}
      </label>
      {children(id, help ? helpId : undefined)}
      {help && (
        <span id={helpId} className={styles.help}>
          {help}
        </span>
      )}
    </div>
  );
}

export function TextInput({ className, ...props }: InputHTMLAttributes<HTMLInputElement>) {
  return <input className={clsx(styles.field, className)} {...props} />;
}

export function TextArea({ className, ...props }: TextareaHTMLAttributes<HTMLTextAreaElement>) {
  return <textarea className={clsx(styles.field, styles.textarea, className)} {...props} />;
}

export function NativeSelect({ className, ...props }: SelectHTMLAttributes<HTMLSelectElement>) {
  return <select className={clsx(styles.field, className)} {...props} />;
}

export function FormError({ children }: { children: ReactNode }) {
  return children ? (
    <p className={styles.error} role="alert">
      {children}
    </p>
  ) : null;
}

export function Toolbar({ count, children }: { count?: ReactNode; children: ReactNode }) {
  return (
    <div className={styles.toolbar}>
      {children}
      {count !== undefined && <span className={styles.count}>{count}</span>}
    </div>
  );
}
