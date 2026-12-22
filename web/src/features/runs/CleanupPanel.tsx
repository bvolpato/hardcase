import type { Run } from '../../api/types';
import { Disclosure } from '../../components/ui/Content';
import { Icon } from '../../components/ui/Icon';
import { Panel, PanelBody, PanelHeader } from '../../components/ui/Panel';
import { bytes, plural, reportedNumber } from '../../lib/format';
import styles from './Output.module.css';

/** What post-episode cleanup removed from the workspace, and what it kept for recreating the output. */
export function CleanupPanel({ run }: { run: Run }) {
  const report = run.workspace_cleanup;
  if (!report) return null;
  const paths = report.paths ?? [];
  const kept = report.kept_scripts ?? [];
  const dependencies = report.dependency_dirs ?? [];
  const errors = report.errors ?? [];
  const freed = (reportedNumber(report.bytes_freed) ?? 0) + (reportedNumber(report.episode_tmpdir?.bytes) ?? 0);
  return (
    <Panel>
      <PanelHeader
        title={
          <>
            <Icon name="broom" size={15} /> Workspace cleanup
          </>
        }
        actions={<span className={styles.kind}>{bytes(freed)} freed</span>}
      />
      <PanelBody>
        <p className={styles.reason}>Scratch files, caches, and dependency installs were removed after the run. Sources, lockfiles, artifacts, and evidence are kept.</p>
        {kept.length > 0 && (
          <Disclosure summary={`Kept ${plural(kept.length, 'script')} from tmp`}>
            <ul className={styles.paths}>
              {kept.map((path) => (
                <li key={path}>
                  <code>{path}</code>
                </li>
              ))}
            </ul>
          </Disclosure>
        )}
        {dependencies.length > 0 && (
          <p className={styles.source}>
            Start app reinstalls{' '}
            {dependencies.map((path, index) => (
              <span key={path}>
                {index > 0 && ', '}
                <code>{path}</code>
              </span>
            ))}{' '}
            from the saved lockfiles first.
          </p>
        )}
        {paths.length > 0 && (
          <Disclosure summary={`${plural(paths.length, 'removed path')}${report.paths_truncated ? ' (truncated)' : ''}`}>
            <ul className={styles.paths}>
              {paths.map((item) => (
                <li key={item.path}>
                  <code>{item.path}</code>
                  <span>
                    {reportedNumber(item.files) ? `${plural(item.files ?? 0, 'file')} · ` : ''}
                    {bytes(item.bytes)}
                  </span>
                </li>
              ))}
              {report.episode_tmpdir?.path && (
                <li>
                  <code>{report.episode_tmpdir.path}</code>
                  <span>{bytes(report.episode_tmpdir.bytes)}</span>
                </li>
              )}
            </ul>
          </Disclosure>
        )}
        {errors.length > 0 && <p className={styles.error}>{plural(errors.length, 'path')} could not be removed.</p>}
      </PanelBody>
    </Panel>
  );
}
