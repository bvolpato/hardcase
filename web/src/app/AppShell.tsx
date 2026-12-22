import clsx from 'clsx';
import { useEffect } from 'react';
import { Link, NavLink, Outlet, useNavigate } from 'react-router';
import { Button } from '../components/ui/Button';
import { Icon, type IconName } from '../components/ui/Icon';
import { PreviewProvider } from '../features/artifacts/PreviewDialog';
import { RunDialogProvider, useRunDialog } from '../features/new-run/RunDialog';
import { useOverview } from '../hooks/queries';
import { plural } from '../lib/format';
import { isActive } from '../lib/outputs';
import styles from './AppShell.module.css';

const NAVIGATION: { to: string; label: string; icon: IconName }[] = [
  { to: '/', label: 'Results', icon: 'results' },
  { to: '/cases', label: 'Cases', icon: 'cases' },
  { to: '/runs', label: 'Runs', icon: 'runs' },
  { to: '/compare', label: 'Compare', icon: 'compare' },
  { to: '/costs', label: 'Costs', icon: 'costs' },
  { to: '/harnesses', label: 'Harnesses', icon: 'harnesses' },
];

export function AppShell() {
  return (
    <RunDialogProvider>
      <PreviewProvider>
        <Shell />
      </PreviewProvider>
    </RunDialogProvider>
  );
}

function Shell() {
  const overview = useOverview();
  const activeCount = overview.data?.runs.filter(isActive).length ?? 0;
  const openRunDialog = useRunDialog();
  const navigate = useNavigate();

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement;
      if (event.key !== '/' || event.metaKey || event.ctrlKey || event.altKey) return;
      if (target.closest('input, textarea, select, [contenteditable], [role="dialog"]')) return;
      event.preventDefault();
      navigate('/cases', { state: { focusSearch: true } });
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [navigate]);

  return (
    <div className={styles.shell}>
      <aside className={styles.sidebar}>
        <Link className={styles.brand} to="/" aria-label="Hardcase results">
          <span className={styles.mark} aria-hidden="true">
            H
          </span>
          <span className={styles.brandName}>hardcase</span>
        </Link>
        <nav className={styles.nav} aria-label="Main">
          {NAVIGATION.map((item) => (
            <NavLink key={item.to} to={item.to} end={item.to === '/'} className={({ isActive: current }) => clsx(styles.navItem, current && styles.current)} title={item.label}>
              <Icon name={item.icon} size={17} />
              <span className={styles.navLabel}>{item.label}</span>
              {item.to === '/runs' && activeCount > 0 && (
                <span className={styles.navCount}>
                  {activeCount}
                  <span className="visually-hidden"> {activeCount === 1 ? 'active run' : 'active runs'}</span>
                </span>
              )}
            </NavLink>
          ))}
        </nav>
        <p className={styles.connection} role="status" data-connected={overview.isError ? 'false' : 'true'}>
          <span className={styles.connectionDot} />
          <span className={styles.navLabel}>{overview.isError ? 'Local server disconnected' : 'Local server connected'}</span>
        </p>
      </aside>
      <div className={styles.main}>
        <header className={styles.topbar}>
          <Link className={styles.mobileBrand} to="/" aria-label="Hardcase results">
            <span className={styles.mark} aria-hidden="true">
              H
            </span>
          </Link>
          <div className={styles.topbarActions}>
            {activeCount > 0 && (
              <Link className={styles.activePill} to="/runs?status=active" title="Runs refresh automatically while work is active">
                <span className={styles.liveDot} />
                {plural(activeCount, 'active run')}
              </Link>
            )}
            <Button variant="primary" size="sm" icon="plus" onClick={() => openRunDialog({})}>
              New run
            </Button>
          </div>
        </header>
        <main id="main" className={styles.content} tabIndex={-1}>
          <Outlet />
        </main>
      </div>
    </div>
  );
}
