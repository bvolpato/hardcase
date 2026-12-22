import clsx from 'clsx';
import { createContext, useCallback, useContext, useRef, useState, type ReactNode } from 'react';
import { Icon } from './Icon';
import styles from './Toast.module.css';

type Tone = 'success' | 'error';
type Notify = (message: string, tone?: Tone) => void;

interface ToastItem {
  id: number;
  message: string;
  tone: Tone;
}

const ToastContext = createContext<Notify>(() => {});

export function ToastProvider({ children }: { children: ReactNode }) {
  const [toasts, setToasts] = useState<ToastItem[]>([]);
  const nextId = useRef(0);
  const notify = useCallback<Notify>((message, tone = 'success') => {
    const id = ++nextId.current;
    setToasts((items) => [...items, { id, message, tone }]);
    window.setTimeout(() => setToasts((items) => items.filter((item) => item.id !== id)), tone === 'error' ? 9000 : 4500);
  }, []);
  return (
    <ToastContext.Provider value={notify}>
      {children}
      <div className={styles.region} role="status" aria-live="polite">
        {toasts.map((toast) => (
          <div key={toast.id} className={clsx(styles.toast, toast.tone === 'error' && styles.error)}>
            <Icon name={toast.tone === 'error' ? 'alert' : 'check'} size={15} />
            <span>{toast.message}</span>
          </div>
        ))}
      </div>
    </ToastContext.Provider>
  );
}

export const useToast = () => useContext(ToastContext);
