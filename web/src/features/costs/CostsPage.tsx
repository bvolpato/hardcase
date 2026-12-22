import { useMemo, useState } from 'react';
import { Link } from 'react-router';
import type { Case, Overview, Pricing } from '../../api/types';
import { OverviewGate } from '../../components/OverviewGate';
import { Button } from '../../components/ui/Button';
import { PageHeader, SectionTitle } from '../../components/ui/Content';
import { EmptyState, InlineEmpty } from '../../components/ui/Feedback';
import { Kpi, KpiStrip } from '../../components/ui/Kpis';
import { Panel, PanelHeader } from '../../components/ui/Panel';
import { CellText, Table, tableStyles } from '../../components/ui/Table';
import { useDocumentTitle } from '../../hooks/useDocumentTitle';
import { costGroups, type CostGroup } from '../../lib/costs';
import { cacheStats, coverageText, formatReported, formatTotal, reportedTotal, summarizeEstimates, totalTokens } from '../../lib/estimates';
import { compact, effortLabel, finiteNumber, money, percentage, plural, shortModel } from '../../lib/format';
import { PricingDialog } from './PricingDialog';
import styles from './Costs.module.css';

const sum = (values: number[]) => values.reduce((total, value) => total + value, 0);
const known = (value: number | null): value is number => value !== null;

export function CostsPage() {
  useDocumentTitle('Costs');
  return <OverviewGate>{(data) => <Costs data={data} />}</OverviewGate>;
}

function Costs({ data }: { data: Overview }) {
  const { runs, cases, profiles, pricing } = data;
  const [editing, setEditing] = useState<string | null>(null);
  const groups = useMemo(() => costGroups(runs), [runs]);
  const byCase = useMemo(() => costGroups(runs, true), [runs]);
  const summary = useMemo(() => {
    const estimates = summarizeEstimates(runs);
    const reported = reportedTotal(runs);
    const tokens = runs.map(totalTokens).filter(known);
    const cache = cacheStats(runs);
    const priced = groups.filter((group) => group.estimate.min !== null);
    const maxCost = Math.max(0, ...priced.map((group) => group.estimate.max ?? 0));
    const models = [...new Set([...profiles.map((profile) => profile.model), ...runs.flatMap((run) => (run.model ? [run.model] : [])), ...Object.keys(pricing)])].sort();
    return { estimates, reported, tokens, cache, priced, maxCost, models };
  }, [runs, groups, profiles, pricing]);
  const { estimates, reported, tokens, cache, priced, maxCost, models } = summary;

  return (
    <>
      <PageHeader
        title="Costs"
        description="Estimates from editable model prices, raw harness-reported costs, and prompt-cache telemetry. Estimates and reported costs are never added together."
      />
      <KpiStrip label="Spend summary">
        <Kpi label="Estimated cost" value={formatTotal(estimates)} detail={coverageText(estimates)} />
        <Kpi label="Reported cost" value={formatReported(reported)} detail={`${reported.count}/${runs.length} runs report USD`} />
        <Kpi label="Input cache hit" value={percentage(cache.percentage)} detail={cache.covered ? `${compact(cache.cached)} cached / ${compact(cache.input)} input` : 'No cache telemetry'} />
        <Kpi label="Reported tokens" value={tokens.length ? compact(sum(tokens)) : '—'} detail={`${tokens.length}/${runs.length} runs with telemetry`} />
      </KpiStrip>

      <Panel>
        <PanelHeader level={2} title="Estimated spend by model" description="USD. Striped segments are bounded ranges." />
        {priced.length ? (
          <div className={styles.bars}>
            {priced.slice(0, 8).map((group, index) => (
              <SpendBar key={group.key} group={group} max={maxCost} tone={index % 4} />
            ))}
          </div>
        ) : (
          <InlineEmpty>No estimates yet. Configure prices below; token telemetry is also required.</InlineEmpty>
        )}
      </Panel>

      <SectionTitle title="By model and effort" count={groups.length} />
      <Panel>{groups.length ? <Ledger groups={groups} /> : <EmptyState icon="costs" title="No spend recorded" description="Costs appear when a harness reports usage." />}</Panel>

      <SectionTitle title="By case, model, and effort" count={byCase.length} />
      <Panel>{byCase.length ? <Ledger groups={byCase} cases={cases} /> : <InlineEmpty>Task-level spend appears after a run is recorded.</InlineEmpty>}</Panel>

      <SectionTitle title="Model pricing" count={models.length} />
      <p className={styles.intro}>
        USD per 1M tokens. Map an exact model ID to a priced model, import catalog rates, or set your own. Saving recalculates estimates without changing reported usage. Blank rates
        mean unknown, not free.
      </p>
      <Panel>{models.length ? <PricingTable models={models} pricing={pricing} onEdit={setEditing} /> : <InlineEmpty>Model pricing appears once a profile or run is recorded.</InlineEmpty>}</Panel>
      {editing !== null && <PricingDialog model={editing} pricing={pricing[editing] ?? {}} onClose={() => setEditing(null)} />}
    </>
  );
}

function SpendBar({ group, max, tone }: { group: CostGroup; max: number; tone: number }) {
  const upper = group.estimate.max ?? 0;
  const width = max ? Math.max(upper > 0 ? 1 : 0, (upper / max) * 100) : 0;
  const band = group.estimate.bounded && upper > 0 ? ((upper - (group.estimate.min ?? 0)) / upper) * 100 : 0;
  return (
    <div>
      <div className={styles.barLabel}>
        <span>
          <strong title={group.model}>{shortModel(group.model)}</strong>{' '}
          <span className="muted">
            {group.harness} · {effortLabel(group.effort)} · {plural(group.runs.length, 'run')}
          </span>
        </span>
        <strong>{formatTotal(group.estimate)}</strong>
      </div>
      <div className={styles.track}>
        <div className={styles.fill} data-tone={tone} style={{ width: `${width}%` }}>
          {band > 0 && <span className={styles.band} style={{ width: `${band}%` }} />}
        </div>
      </div>
    </div>
  );
}

function Ledger({ groups, cases }: { groups: CostGroup[]; cases?: Case[] }) {
  const caseById = useMemo(() => (cases ? new Map(cases.map((item) => [item.id, item])) : null), [cases]);
  return (
    <Table>
      <thead>
        <tr>
          {cases && <th>Case</th>}
          <th>Model / harness</th>
          <th>Effort</th>
          <th className="num">Runs</th>
          <th className="num">Input / output</th>
          <th className="num">Cache hit</th>
          <th className="num">Estimated cost</th>
          <th className="num">Reported cost</th>
        </tr>
      </thead>
      <tbody>
        {groups.map((group) => (
          <tr key={group.key}>
            {caseById && (
              <td>
                <Link className={tableStyles.primary} to={`/cases/${encodeURIComponent(group.caseId)}`}>
                  {caseById.get(group.caseId)?.title ?? group.caseId}
                </Link>
              </td>
            )}
            <td>
              <CellText primary={shortModel(group.model)} title={group.model} secondary={group.harness} />
            </td>
            <td>{effortLabel(group.effort)}</td>
            <td className="num mono">{group.runs.length}</td>
            <td className="num mono">
              {group.input === null ? '—' : compact(group.input)} / {group.output === null ? '—' : compact(group.output)}
            </td>
            <td className="num mono">
              <CellText primary={percentage(group.cache.percentage)} secondary={`${group.cache.covered}/${group.cache.total} covered`} />
            </td>
            <td className="num mono">
              <CellText primary={formatTotal(group.estimate)} secondary={coverageText(group.estimate)} />
            </td>
            <td className="num mono">
              <CellText
                primary={group.reportedCount ? money(group.reported) : 'Unknown'}
                secondary={`${group.reportedCount}/${group.runs.length} reported${group.unknownBasis ? ` · ${group.unknownBasis} unknown basis` : ''}`}
              />
            </td>
          </tr>
        ))}
      </tbody>
    </Table>
  );
}

const rate = (value: unknown) => {
  const number = finiteNumber(value);
  return number === null ? 'Unknown' : `$${number.toLocaleString('en-US', { maximumFractionDigits: 6 })}`;
};

function PricingTable({ models, pricing, onEdit }: { models: string[]; pricing: Record<string, Pricing>; onEdit: (model: string) => void }) {
  return (
    <Table>
      <thead>
        <tr>
          <th>Model / priced as</th>
          <th className="num">Input</th>
          <th className="num">Output</th>
          <th className="num">Cache read</th>
          <th className="num">Cache write</th>
          <th>Source</th>
          <th aria-label="Edit pricing" />
        </tr>
      </thead>
      <tbody>
        {models.map((model) => {
          const price = pricing[model] ?? {};
          return (
            <tr key={model}>
              <td>
                <CellText primary={model} secondary={price.priced_as ? `Priced as ${price.priced_as}` : 'No pricing mapping'} />
              </td>
              <td className="num mono">{rate(price.input_per_million)}</td>
              <td className="num mono">{rate(price.output_per_million)}</td>
              <td className="num mono">{rate(price.cache_read_per_million)}</td>
              <td className="num mono">
                <CellText primary={rate(price.cache_write_per_million)} secondary={`1h: ${rate(price.cache_write_1h_per_million)}`} />
              </td>
              <td className={tableStyles.secondary}>{price.source ?? 'Not configured'}</td>
              <td className="num">
                <Button size="sm" icon="edit" data-model={model} onClick={() => onEdit(model)}>
                  Edit
                </Button>
              </td>
            </tr>
          );
        })}
      </tbody>
    </Table>
  );
}
