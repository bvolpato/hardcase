import { memo, useMemo } from 'react';
import { Link } from 'react-router';
import type { Case, Overview } from '../../api/types';
import { RunStatusBadge } from '../../components/ui/Badge';
import { Button, ButtonLink } from '../../components/ui/Button';
import { EmptyState, Notice } from '../../components/ui/Feedback';
import { Select, Toolbar } from '../../components/ui/Field';
import { Panel, PanelBody, PanelHeader } from '../../components/ui/Panel';
import { useUrlState } from '../../hooks/useUrlState';
import { modelPair, modelRows, modelTotals, sharedRows, type ModelRow, type ModelSide, type ModelTotals } from '../../lib/compare';
import { estimateBand, formatEstimate, formatReported, formatTotal, reportedTotal, summarizeEstimates } from '../../lib/estimates';
import { budget, duration, effortLabel, plural, shortModel } from '../../lib/format';
import { runHeroes } from '../../lib/heroes';
import { modelConfigs, usedConfigs, type ModelConfig } from '../../lib/matrix';
import { elapsedSeconds } from '../../lib/runs';
import { HeroImage } from '../artifacts/HeroImage';
import { useRunDialog } from '../new-run/RunDialog';
import styles from './Compare.module.css';

const FILTERS = {
  all: 'All cases',
  both: 'Completed by both',
  gaps: 'Not completed by both',
} as const;
const FILTER_NAMES = Object.keys(FILTERS) as (keyof typeof FILTERS)[];

const configLabel = (config: ModelConfig) => `${shortModel(config.model)} · ${config.harness} · ${effortLabel(config.effort)}`;

/** Two model configurations across every case, each with the attempt the results matrix shows. */
export function ModelCompare({ data }: { data: Overview }) {
  const { cases, runs, profiles } = data;
  const [params, update] = useUrlState();
  const configs = useMemo(() => modelConfigs(runs, profiles), [runs, profiles]);
  const available = useMemo(() => usedConfigs(configs, runs), [configs, runs]);
  const m1 = params.get('m1') ?? '';
  const m2 = params.get('m2') ?? '';
  const [leftKey, rightKey] = useMemo(() => modelPair(configs, runs, m1, m2), [configs, runs, m1, m2]);
  const rows = useMemo(() => modelRows(cases, runs, [leftKey, rightKey]), [cases, runs, leftKey, rightKey]);
  const left = available.find((config) => config.key === leftKey);
  const right = available.find((config) => config.key === rightKey);
  const filter = FILTER_NAMES.find((name) => name === params.get('show')) ?? 'all';
  const shared = useMemo(() => new Set(sharedRows(rows)), [rows]);
  const totalsA = useMemo(() => modelTotals(rows, 0), [rows]);
  const totalsB = useMemo(() => modelTotals(rows, 1), [rows]);
  const shown = useMemo(
    () => (filter === 'all' ? rows : rows.filter((row) => shared.has(row) === (filter === 'both'))),
    [rows, filter, shared],
  );
  const pairConfigs = useMemo<[ModelConfig, ModelConfig] | null>(() => (left && right ? [left, right] : null), [left, right]);

  if (!left || !right || !pairConfigs) {
    return (
      <Panel>
        <EmptyState icon="compare" title="Two models are needed" description="Run cases with two model configurations to compare them." />
      </Panel>
    );
  }
  const options = available.map((config) => (
    <option key={config.key} value={config.key}>
      {configLabel(config)}
    </option>
  ));

  return (
    <>
      <Toolbar count={`${shown.length} of ${plural(rows.length, 'case')}`}>
        <Select label="Model A" showLabel className={styles.modelSelect} value={leftKey} onChange={(value) => update({ m1: value })}>
          {options}
        </Select>
        <Select label="Model B" showLabel className={styles.modelSelect} value={rightKey} onChange={(value) => update({ m2: value })}>
          {options}
        </Select>
        <Button variant="ghost" size="sm" onClick={() => update({ m1: rightKey, m2: leftKey })}>
          Swap
        </Button>
        <Select label="Show" showLabel value={filter} onChange={(value) => update({ show: value === 'all' ? null : value })}>
          {FILTER_NAMES.map((name) => (
            <option key={name} value={name}>
              {FILTERS[name]}
            </option>
          ))}
        </Select>
      </Toolbar>
      {leftKey === rightKey && <Notice tone="info">Both sides show the same model configuration.</Notice>}
      <div className={styles.grid}>
        <TotalsCard label="A" config={left} totals={totalsA} cases={rows.length} />
        <TotalsCard label="B" config={right} totals={totalsB} cases={rows.length} />
      </div>
      <p className={styles.sharedNote}>
        Time and cost cover the {plural(shared.size, 'case')} that both models completed. Each case shows the attempt from the results matrix: a completed
        attempt on the current prompt revision when one exists.
      </p>
      {shown.length ? (
        shown.map((row) => <CaseRow key={row.item.id} row={row} configs={pairConfigs} />)
      ) : (
        <Panel>
          <EmptyState icon="compare" title="No cases match" description="Change the filter to see more cases." />
        </Panel>
      )}
    </>
  );
}

function TotalsCard({ label, config, totals, cases }: { label: string; config: ModelConfig; totals: ModelTotals; cases: number }) {
  const metrics: [string, string][] = [
    ['Completed cases', `${totals.completed} of ${cases}`],
    ['Time, shared cases', duration(totals.seconds)],
    ['Estimated cost, shared cases', formatTotal(summarizeEstimates(totals.shared))],
    ['Reported cost, shared cases', formatReported(reportedTotal(totals.shared))],
  ];
  return (
    <Panel>
      <PanelHeader
        level={2}
        title={<span title={config.model}>{shortModel(config.model)}</span>}
        description={`Model ${label} · ${config.harness} · ${effortLabel(config.effort)}${config.profile ? '' : ' · no saved profile'}`}
      />
      <PanelBody>
        <dl className={`${styles.metrics} ${styles.totals}`}>
          {metrics.map(([name, value]) => (
            <div key={name}>
              <dt>{name}</dt>
              <dd>{value}</dd>
            </div>
          ))}
        </dl>
      </PanelBody>
    </Panel>
  );
}

const CaseRow = memo(function CaseRow({ row, configs }: { row: ModelRow; configs: [ModelConfig, ModelConfig] }) {
  const { item, sides } = row;
  const [a, b] = sides;
  return (
    <Panel className={styles.caseRow} data-case-id={item.id}>
      <header className={styles.caseHeader}>
        <h2>
          <Link to={`/cases/${encodeURIComponent(item.id)}`}>{item.title ?? item.id}</Link>
        </h2>
        <span className={styles.caseFacts}>
          {item.suite ?? 'custom'} · {budget(item.timeout_seconds)}
        </span>
        {a.run && b.run && (
          <ButtonLink
            size="sm"
            variant="ghost"
            icon="compare"
            className={styles.caseAction}
            to={`/compare?view=attempts&case=${encodeURIComponent(item.id)}&a=${encodeURIComponent(a.run.id)}&b=${encodeURIComponent(b.run.id)}`}
          >
            Compare attempts
          </ButtonLink>
        )}
      </header>
      <div className={styles.sides}>
        <Side item={item} config={configs[0]} side={a} />
        <Side item={item} config={configs[1]} side={b} />
      </div>
    </Panel>
  );
});

function Side({ item, config, side }: { item: Case; config: ModelConfig; side: ModelSide }) {
  const openRunDialog = useRunDialog();
  const { run } = side;
  const name = shortModel(config.model);
  if (!run) {
    return (
      <div className={styles.sideEmpty}>
        <span>
          No {name} attempt
        </span>
        {config.profile && (
          <Button size="sm" icon="plus" onClick={() => openRunDialog({ caseId: item.id, profileId: config.profile?.id })}>
            Run
          </Button>
        )}
      </div>
    );
  }
  return (
    <div className={styles.side} data-run-id={run.id}>
      <HeroImage variant="card" candidates={runHeroes(item, run)} fit={item.hero_fit} label={`${name} output for ${item.title ?? item.id}`} emptyLabel="No saved image" />
      <div className={styles.sideFacts}>
        <span className={styles.sideModel} title={config.model}>
          {name}
        </span>
        <RunStatusBadge status={run.status} />
        {run.started_at && (
          <span className={styles.sideNumbers}>
            {duration(elapsedSeconds(run))} · {formatEstimate(estimateBand(run))}
          </span>
        )}
        <Link className={styles.sideLink} to={`/runs/${encodeURIComponent(run.id)}`}>
          Inspect run
        </Link>
        {side.attempts > 1 && (
          <Link className={styles.sideLink} to={`/runs?case=${encodeURIComponent(item.id)}&model=${encodeURIComponent(run.model ?? '')}`}>
            {side.attempts} attempts
          </Link>
        )}
      </div>
    </div>
  );
}
