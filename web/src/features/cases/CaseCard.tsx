import clsx from 'clsx';
import { memo, useMemo } from 'react';
import { Link } from 'react-router';
import type { Case, Run } from '../../api/types';
import { Button } from '../../components/ui/Button';
import { Tag, TextLink } from '../../components/ui/Content';
import { Icon } from '../../components/ui/Icon';
import { isInternalCase, topicTags } from '../../lib/cases';
import { budget, effortLabel, shortModel, statusLabel } from '../../lib/format';
import { completedRuns, runHeroes } from '../../lib/heroes';
import { cellKey, representativeRun, runRevision, type ModelConfig } from '../../lib/matrix';
import { HeroImage } from '../artifacts/HeroImage';
import { useRunDialog } from '../new-run/RunDialog';
import styles from './Cases.module.css';

interface CaseCardProps {
  item: Case;
  runs: Run[];
  configs: ModelConfig[];
  cells: Map<string, Run[]>;
}

const EMPTY_HEROES: ReturnType<typeof runHeroes> = [];

export const CaseCard = memo(function CaseCard({ item, runs, configs, cells }: CaseCardProps) {
  const openRunDialog = useRunDialog();
  const path = `/cases/${encodeURIComponent(item.id)}`;
  const heroDisabled = Array.isArray(item.hero_images) && !item.hero_images.length;
  const latestCompleted = useMemo(() => completedRuns(runs, item.id)[0], [runs, item.id]);
  const heroes = latestCompleted ? runHeroes(item, latestCompleted) : EMPTY_HEROES;
  const emptyLabel = heroDisabled ? 'No preview configured' : latestCompleted ? 'No saved image' : 'No completed runs yet';
  const chips = useMemo(
    () =>
      configs.flatMap((config) => {
        const run = representativeRun(cells.get(cellKey(item.id, config.key)) ?? [], item.revision);
        return run ? [run] : [];
      }),
    [configs, cells, item.id, item.revision],
  );

  return (
    <article className={styles.card} data-case-id={item.id}>
      <HeroImage variant="card" candidates={heroes} fit={item.hero_fit} to={path} label={`Open ${item.title ?? item.id}`} emptyLabel={emptyLabel} />
      <div className={styles.cardBody}>
        <div className={styles.titleRow}>
          <h3>
            <Link to={path}>{item.title ?? item.id}</Link>
          </h3>
          <span className={styles.budget} title="Maximum execution time per attempt">
            <Icon name="clock" size={12} /> {budget(item.timeout_seconds)}
          </span>
        </div>
        <p className={styles.summary}>{item.summary ?? 'No summary.'}</p>
        <div className={styles.tags}>
          <Tag tone="suite">{item.suite ?? 'custom'}</Tag>
          {topicTags(item)
            .slice(0, 4)
            .map((tag) => (
              <Tag key={tag}>{tag}</Tag>
            ))}
          {isInternalCase(item) && (
            <Tag tone="warning" icon="shield">
              Internal data
            </Tag>
          )}
        </div>
        <div className={styles.chips}>
          {chips.length ? (
            chips.map((run) => (
              <Link
                key={run.id}
                className={clsx(styles.chip, styles[run.status])}
                to={`/runs/${encodeURIComponent(run.id)}`}
                title={`${run.model} · ${run.harness} · ${effortLabel(run.effort)}: ${statusLabel(run.status)}${item.revision && runRevision(run) && item.revision !== runRevision(run) ? ' · earlier prompt revision' : ''}`}
              >
                <span className={styles.chipDot} />
                {shortModel(run.model)}
                {item.revision && runRevision(run) && item.revision !== runRevision(run) ? ' (earlier prompt)' : ''}
              </Link>
            ))
          ) : (
            <span className="muted">Not run yet</span>
          )}
        </div>
        <div className={styles.cardFooter}>
          <Button size="sm" icon="runs" onClick={() => openRunDialog({ caseId: item.id })}>
            Run case
          </Button>
          <TextLink to={path}>Details</TextLink>
        </div>
      </div>
    </article>
  );
});
