import type { Case, Overview, Run } from '../../api/types';
import { CheckBadges, RunStatusBadge } from '../../components/ui/Badge';
import { Button, ButtonLink } from '../../components/ui/Button';
import { EmptyState, InlineEmpty, Notice } from '../../components/ui/Feedback';
import { Select, Toolbar } from '../../components/ui/Field';
import { Panel, PanelBody, PanelHeader } from '../../components/ui/Panel';
import { useUrlState } from '../../hooks/useUrlState';
import { comparePreviews, compareSelection, comparisonNotices } from '../../lib/compare';
import { cacheStats, estimateBand, estimateLabel, formatEstimate, reportedCost } from '../../lib/estimates';
import { budget, compact, duration, effortLabel, exactCount, money, percentage, plural, shortId, shortModel, statusLabel } from '../../lib/format';
import { allArtifacts } from '../../lib/heroes';
import { runConfigKey, runRevision } from '../../lib/matrix';
import { elapsedSeconds, runBudget, runTitle } from '../../lib/runs';
import { ArtifactCard } from '../artifacts/ArtifactCard';
import { useRunDialog } from '../new-run/RunDialog';
import { OutputLink } from '../runs/OutputLink';
import styles from './Compare.module.css';

// A side the reader cleared on purpose is stored as `none`, so it is not refilled automatically.
const CLEARED = 'none';

/** Two or three attempts side by side, each with its metrics and saved output. */
export function AttemptCompare({ data }: { data: Overview }) {
  const { cases, runs } = data;
  const openRunDialog = useRunDialog();
  const [params, update] = useUrlState();
  const caseId = params.get('case') ?? '';
  const a = params.get('a') ?? '';
  const b = params.get('b') ?? '';
  const c = params.get('c') ?? '';
  const hasThird = params.has('c');
  const scoped = caseId ? runs.filter((run) => run.case_id === caseId) : runs;
  const [leftId, rightId] = compareSelection(scoped, a === CLEARED ? '' : a, b === CLEARED ? '' : b, { left: a === CLEARED, right: b === CLEARED });
  const left = scoped.find((run) => run.id === leftId);
  const right = scoped.find((run) => run.id === rightId);
  const thirdCandidates = c && c !== 'auto' && c !== CLEARED ? scoped : scoped.filter((run) => !right || runConfigKey(run) !== runConfigKey(right));
  const [, thirdId] = hasThird ? compareSelection(thirdCandidates, leftId, c === CLEARED ? '' : c, { left: false, right: c === CLEARED }) : ['', ''];
  const third = scoped.find((run) => run.id === thirdId);
  const notices = comparisonNotices([left, right, ...(hasThird ? [third] : [])].filter((run): run is Run => Boolean(run)));

  const options = scoped.map((run) => (
    <option key={run.id} value={run.id}>
      {runTitle(run, cases)} · {shortModel(run.model ?? run.harness)} · {effortLabel(run.effort)} · {statusLabel(run.status)} · {shortId(run.id)}
    </option>
  ));

  return (
    <>
      <Toolbar count={plural(scoped.length, 'attempt')}>
        <Select label="Case" showLabel value={caseId} onChange={(value) => update({ view: 'attempts', case: value, a: null, b: null, c: hasThird ? 'auto' : null })}>
          <option value="">All cases</option>
          {cases.map((item) => (
            <option key={item.id} value={item.id}>
              {item.title ?? item.id}
            </option>
          ))}
        </Select>
      </Toolbar>
      {scoped.length ? (
        <>
          <div className={`${styles.controls} ${hasThird ? styles.three : ''}`}>
            {(
              [
                ['Attempt A', 'a', leftId],
                ['Attempt B', 'b', rightId],
                ...(hasThird ? [['Attempt C', 'c', thirdId] as const] : []),
              ] as const
            ).map(([label, key, value]) => (
              <Select key={key} label={label} showLabel className={styles.slot} value={value} onChange={(next) => update({ [key]: next || CLEARED })}>
                <option value="">Choose a recorded run…</option>
                {options}
              </Select>
            ))}
          </div>
          {notices.map((notice) => (
            <Notice key={notice} tone="info">
              {notice}
            </Notice>
          ))}
          <div className={`${styles.grid} ${hasThird ? styles.three : ''}`}>
            <CompareCard run={left} label="A" cases={cases} />
            <CompareCard run={right} label="B" cases={cases} />
            {hasThird && <CompareCard run={third} label="C" cases={cases} />}
          </div>
        </>
      ) : (
        <Panel>
          <EmptyState
            icon="compare"
            title="Nothing to compare yet"
            description="Record two attempts on the same case to compare them."
            action={
              <Button variant="primary" icon="plus" onClick={() => openRunDialog({})}>
                New run
              </Button>
            }
          />
        </Panel>
      )}
    </>
  );
}

function CompareCard({ run, label, cases }: { run: Run | undefined; label: string; cases: Case[] }) {
  if (!run) {
    return (
      <Panel>
        <EmptyState icon="compare" title="Choose an attempt" description="Pick a run to compare." />
      </Panel>
    );
  }
  const previews = comparePreviews(run, 4);
  const metrics: [string, string][] = [
    [estimateLabel(run), formatEstimate(estimateBand(run))],
    ['Reported cost', money(reportedCost(run))],
    ['Duration', duration(elapsedSeconds(run))],
    ['Output tokens', exactCount(run.usage?.output_tokens, '—')],
    ['Input processed', compact(run.usage?.input_tokens)],
    ['Input cache hit', percentage(cacheStats([run]).percentage)],
    ['Prompt revision', runRevision(run).slice(0, 12) || 'Unknown'],
    ['Budget', budget(runBudget(run))],
  ];
  return (
    <Panel data-run-id={run.id}>
      <PanelHeader
        level={2}
        title={<span title={run.model}>{shortModel(run.model ?? run.harness)}</span>}
        description={`Attempt ${label} · ${runTitle(run, cases)} · ${run.harness} · ${effortLabel(run.effort)} · ${shortId(run.id)}`}
        actions={<RunStatusBadge status={run.status} />}
      />
      <PanelBody>
        <dl className={styles.metrics}>
          {metrics.map(([name, value]) => (
            <div key={name}>
              <dt>{name}</dt>
              <dd>{value}</dd>
            </div>
          ))}
        </dl>
        <CheckBadges run={run} />
        <h3 className={styles.outputTitle}>
          Output <span>{plural(allArtifacts(run).length, 'file')}</span>
        </h3>
        {previews.length ? (
          <div className={styles.previews}>
            {previews.map(({ artifactIndex, origin }) => (
              <ArtifactCard key={artifactIndex} run={run} index={artifactIndex} origin={origin} />
            ))}
          </div>
        ) : (
          <InlineEmpty>No artifacts were recorded.</InlineEmpty>
        )}
        <div className={styles.actions}>
          <OutputLink run={run} />
          <ButtonLink size="sm" variant="ghost" icon="arrow" to={`/runs/${encodeURIComponent(run.id)}`}>
            Inspect run
          </ButtonLink>
        </div>
      </PanelBody>
    </Panel>
  );
}
