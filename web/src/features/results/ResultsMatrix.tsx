import clsx from 'clsx';
import { memo, useMemo } from 'react';
import { Link } from 'react-router';
import type { Case, Run } from '../../api/types';
import { RunStatusBadge } from '../../components/ui/Badge';
import { Icon } from '../../components/ui/Icon';
import { estimateBand, formatEstimate } from '../../lib/estimates';
import { budget, duration, effortLabel, shortModel } from '../../lib/format';
import { runHeroes } from '../../lib/heroes';
import { cellKey, representativeRun, runRevision, runsByCell, type ModelConfig } from '../../lib/matrix';
import { elapsedSeconds } from '../../lib/runs';
import { HeroImage } from '../artifacts/HeroImage';
import { useRunDialog } from '../new-run/RunDialog';
import styles from './Results.module.css';

const EMPTY_RUNS: Run[] = [];

export function ResultsMatrix({ cases, runs, configs }: { cases: Case[]; runs: Run[]; configs: ModelConfig[] }) {
  const cells = useMemo(() => runsByCell(runs), [runs]);
  return (
    <div className={styles.matrixWrap}>
      <table className={styles.matrix}>
        <thead>
          <tr>
            <th scope="col" className={styles.corner}>
              Case
            </th>
            {configs.map((config) => (
              <th key={config.key} scope="col" className={styles.config}>
                <span className={styles.model} title={config.model}>
                  {shortModel(config.model)}
                </span>
                <span className={styles.sub}>
                  {config.harness} · {effortLabel(config.effort)}
                  {config.profile ? '' : ' · no saved profile'}
                </span>
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {cases.map((item) => (
            <tr key={item.id}>
              <th scope="row" className={styles.caseCell}>
                <Link to={`/cases/${encodeURIComponent(item.id)}`}>{item.title ?? item.id}</Link>
                <span className={styles.sub}>
                  {item.suite ?? 'custom'} · {budget(item.timeout_seconds)}
                </span>
              </th>
              {configs.map((config) => (
                <MatrixCell key={config.key} item={item} config={config} runs={cells.get(cellKey(item.id, config.key)) ?? EMPTY_RUNS} />
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

const MatrixCell = memo(function MatrixCell({ item, config, runs }: { item: Case; config: ModelConfig; runs: Run[] }) {
  const openRunDialog = useRunDialog();
  const run = representativeRun(runs, item.revision);
  if (!run) {
    return (
      <td className={clsx(styles.cell, styles.emptyCell)}>
        {config.profile ? (
          <button type="button" className={styles.runButton} onClick={() => openRunDialog({ caseId: item.id, profileId: config.profile?.id })}>
            <Icon name="plus" size={13} /> Run
          </button>
        ) : (
          <span className="muted">—</span>
        )}
      </td>
    );
  }
  const path = `/runs/${encodeURIComponent(run.id)}`;
  return (
    <td className={styles.cell}>
      <HeroImage variant="cell" candidates={runHeroes(item, run)} fit={item.hero_fit} to={path} label={`Open the ${shortModel(run.model)} run`} emptyLabel="No saved image" />
      <Link className={styles.cellLink} to={path}>
        <RunStatusBadge status={run.status} />
        {item.revision && runRevision(run) && item.revision !== runRevision(run) && <span className={styles.cellFacts}>Earlier prompt revision</span>}
        {run.started_at && (
          <span className={styles.cellFacts}>
            {duration(elapsedSeconds(run))} · {formatEstimate(estimateBand(run))}
          </span>
        )}
      </Link>
      {runs.length > 1 && (
        <Link className={styles.attempts} to={`/runs?case=${encodeURIComponent(item.id)}&model=${encodeURIComponent(run.model ?? '')}`}>
          {runs.length} attempts
        </Link>
      )}
    </td>
  );
});
