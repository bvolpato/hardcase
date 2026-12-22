import type { ReactNode } from 'react';
import type { Run } from '../../api/types';
import { CodeBlock, Disclosure, Footnote, MetaItem, TextLink } from '../../components/ui/Content';
import { Notice } from '../../components/ui/Feedback';
import { Panel, PanelBody, PanelHeader } from '../../components/ui/Panel';
import { cacheStats, estimateBand, formatEstimate, reportedCost } from '../../lib/estimates';
import { budget, compact, exactCount, money, nativeDuration, percentage, reportedNumber } from '../../lib/format';
import { disclosedProvenance } from '../../lib/provenance';
import { elapsedSeconds, runBudget } from '../../lib/runs';
import styles from './Details.module.css';

export function DetailsTab({ run }: { run: Run }) {
  return (
    <div className={styles.details}>
      <TokenAccounting run={run} />
      <ExecutionTiming run={run} />
      <CostEstimate run={run} />
      <Provenance run={run} />
    </div>
  );
}

function Counter({ label, value, detail, emphasis = false }: { label: string; value: ReactNode; detail?: string; emphasis?: boolean }) {
  return (
    <div className={emphasis ? styles.counterEmphasis : styles.counter}>
      <span className={styles.counterLabel}>{label}</span>
      <strong className={styles.counterValue}>{value}</strong>
      {detail && <span className={styles.counterDetail}>{detail}</span>}
    </div>
  );
}

function TokenAccounting({ run }: { run: Run }) {
  const usage = run.usage ?? {};
  const cache = cacheStats([run]);
  const scope = usage.accounting_source === 'all_reported_model_usage' ? 'All reported models' : 'Reported run usage';
  return (
    <Panel>
      <PanelHeader title="Token accounting" description={`${scope} · ${percentage(cache.percentage, 4)} input cache hit`} />
      <div className={styles.counters}>
        <Counter label="Output tokens" value={exactCount(usage.output_tokens)} detail="Generated output" emphasis />
        <Counter label="Input tokens processed" value={exactCount(usage.input_tokens)} detail="Includes repeated and cached context" />
        <Counter label="Cached input tokens" value={exactCount(usage.cached_input_tokens)} detail="Subset of input" />
        <Counter label="Total reported tokens" value={exactCount(usage.total_tokens)} detail="Input + output" />
      </div>
      <PanelBody className={styles.context}>
        <MetaItem label="Uncached input">{exactCount(usage.uncached_input_tokens)}</MetaItem>
        <MetaItem label="Cache writes">{exactCount(usage.cache_creation_input_tokens)}</MetaItem>
        <MetaItem label="Reasoning tokens">{exactCount(usage.reasoning_tokens)}</MetaItem>
        <MetaItem label="Accounting source" mono>
          {usage.accounting_source ?? 'Not reported'}
        </MetaItem>
      </PanelBody>
      <PanelBody>
        <Footnote>Input is summed across requests, so repeated context counts again. Parent-only harness counters are not substituted for the scope above.</Footnote>
      </PanelBody>
    </Panel>
  );
}

function ExecutionTiming({ run }: { run: Run }) {
  const metrics = run.telemetry?.execution_metrics ?? {};
  const wall = reportedNumber(elapsedSeconds(run));
  const limit = runBudget(run);
  const denials = Array.isArray(run.telemetry?.permission_denials) ? run.telemetry.permission_denials.length : null;
  return (
    <Panel>
      <PanelHeader title="Execution timing" description={`Native counters: ${metrics.source ?? 'not reported'}`} />
      <div className={styles.counters}>
        <Counter label="Wall elapsed" value={wall === null ? 'Not reported' : nativeDuration(wall * 1000)} detail={wall === null ? undefined : `${exactCount(wall)} s runner wall clock`} />
        <Counter label="Harness duration" value={nativeDuration(metrics.harness_duration_ms)} detail="Native counter" />
        <Counter label="API duration" value={nativeDuration(metrics.api_duration_ms)} detail="Can overlap other work" />
        <Counter label="Harness turns" value={exactCount(metrics.harness_turns)} detail="Top-level turns, not tool calls" />
      </div>
      <PanelBody className={styles.context}>
        <MetaItem label="Saved run budget">{limit === null ? 'Not reported' : `${budget(limit)} (${exactCount(limit)} s)`}</MetaItem>
        {run.settings?.budget_override && <MetaItem label="Case budget">{budget(run.settings.budget_override.case_timeout_seconds)}</MetaItem>}
        <MetaItem label="Permission denials">{exactCount(denials)}</MetaItem>
        <MetaItem label="Subagents spawned">{exactCount(run.telemetry?.subagent_stats?.spawned)}</MetaItem>
        <MetaItem label="Counter scope">{metrics.scope ?? 'Not reported'}</MetaItem>
      </PanelBody>
    </Panel>
  );
}

function CostEstimate({ run }: { run: Run }) {
  const band = estimateBand(run);
  const usage = run.usage ?? {};
  const warnings = [...new Set([...(run.warnings ?? []), ...(run.estimate?.warnings ?? [])].map((warning) => warning.trim()).filter(Boolean))];
  return (
    <Panel>
      <PanelHeader title="Cost estimate" description={run.estimate?.priced_as ? `Priced as ${run.estimate.priced_as}` : 'No pricing mapping'} />
      <PanelBody>
        {band.kind === 'bounded' && (
          <Notice tone="info">A bounded range, not a point estimate. {run.estimate?.range_reason ?? 'Known token counts have an unresolved pricing dimension.'}</Notice>
        )}
        {band.partial && <Notice tone="info">This estimate covers observed tokens only. Incomplete telemetry means the full run cost may be higher.</Notice>}
        <div className={styles.context}>
          <MetaItem label="Estimated cost">{formatEstimate(band)}</MetaItem>
          <MetaItem label="Raw reported cost">{money(reportedCost(run))}</MetaItem>
          <MetaItem label="Reported cost basis">{usage.cost_basis ?? 'unknown'}</MetaItem>
          <MetaItem label="Token coverage">{usage.coverage ?? 'Not reported'}</MetaItem>
          <MetaItem label="Input / output">
            {compact(usage.input_tokens)} / {compact(usage.output_tokens)}
          </MetaItem>
          <MetaItem label="Cache reads / writes">
            {compact(usage.cached_input_tokens)} / {compact(usage.cache_creation_input_tokens)}
          </MetaItem>
        </div>
        {warnings.length > 0 && (
          <Notice tone="info">
            {warnings.map((warning) => (
              <p key={warning}>{warning}</p>
            ))}
          </Notice>
        )}
        {run.estimate?.components !== undefined && (
          <Disclosure summary="Estimated cost components">
            <CodeBlock>{JSON.stringify(run.estimate.components, null, 2)}</CodeBlock>
          </Disclosure>
        )}
        <Footnote>
          Estimates use editable rates; raw reported costs are unchanged. <TextLink to="/costs">Review model prices</TextLink>
        </Footnote>
      </PanelBody>
    </Panel>
  );
}

function Provenance({ run }: { run: Run }) {
  const provenance = disclosedProvenance(run);
  if (!provenance) return null;
  return (
    <Panel>
      <PanelHeader title="Provenance" description="Invocation, sandbox, and model audit records" />
      <PanelBody>
        <Disclosure summary="Full provenance">
          <CodeBlock>{JSON.stringify(provenance, null, 2)}</CodeBlock>
        </Disclosure>
      </PanelBody>
    </Panel>
  );
}
