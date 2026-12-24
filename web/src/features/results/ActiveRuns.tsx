import { Link } from 'react-router';
import type { Case, Run } from '../../api/types';
import { RunStatusBadge } from '../../components/ui/Badge';
import { TextLink } from '../../components/ui/Content';
import { Panel, PanelHeader } from '../../components/ui/Panel';
import { budget, duration, effortLabel, plural, reportedNumber, shortModel } from '../../lib/format';
import { elapsedSeconds, runBudget, runTitle } from '../../lib/runs';
import styles from './Results.module.css';

const QUEUE_PREVIEW = 4;

/** Running attempts with their progress against the budget, and the queue as one summary line. */
export function ActiveRuns({ runs, cases }: { runs: Run[]; cases: Case[] }) {
  const running = runs.filter((run) => run.status === 'running');
  // Runs arrive newest first; the worker starts the oldest queued run first.
  const queued = runs.filter((run) => run.status === 'queued').reverse();
  if (!running.length && !queued.length) return null;
  return (
    <Panel className={styles.activePanel}>
      <PanelHeader
        level={2}
        title={
          <>
            {running.length > 0 && <span className={styles.liveDot} />}
            {running.length} running{queued.length > 0 && ` · ${queued.length} queued`}
          </>
        }
        actions={<TextLink to="/runs?status=active">All active runs</TextLink>}
      />
      {running.length > 0 && (
        <ul className={styles.activeList}>
          {running.map((run) => {
            const wall = elapsedSeconds(run);
            const limit = runBudget(run) ?? reportedNumber(cases.find((item) => item.id === run.case_id)?.timeout_seconds);
            const progress = wall !== null && limit ? Math.min(100, (wall / limit) * 100) : 0;
            return (
              <li key={run.id}>
                <Link className={styles.activeRun} to={`/runs/${encodeURIComponent(run.id)}`}>
                  <span className={styles.activeTitle}>
                    <strong>{runTitle(run, cases)}</strong>
                    <span>
                      {shortModel(run.model)} · {run.harness} · {effortLabel(run.effort)}
                    </span>
                  </span>
                  <RunStatusBadge status={run.status} />
                  <span className={styles.progress} title="Elapsed time against the budget">
                    <span style={{ width: `${progress.toFixed(1)}%` }} />
                  </span>
                  <span className="mono nowrap">
                    {duration(wall)}
                    {limit ? ` / ${budget(limit)}` : ''}
                  </span>
                </Link>
              </li>
            );
          })}
        </ul>
      )}
      {queued.length > 0 && (
        <p className={styles.queue}>
          <Link to="/runs?status=queued">{plural(queued.length, 'run')}</Link> waiting for a free slot, next up{' '}
          {queued
            .slice(0, QUEUE_PREVIEW)
            .map((run) => runTitle(run, cases))
            .join(', ')}
          {queued.length > QUEUE_PREVIEW && ', …'}
        </p>
      )}
    </Panel>
  );
}
