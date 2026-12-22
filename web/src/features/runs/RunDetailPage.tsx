import { useMemo } from 'react';
import { Link, useParams } from 'react-router';
import type { Overview, Run } from '../../api/types';
import { OverviewGate } from '../../components/OverviewGate';
import { CheckBadges, RunStatusBadge } from '../../components/ui/Badge';
import { Button } from '../../components/ui/Button';
import { CodeBlock, Disclosure, PageHeader } from '../../components/ui/Content';
import { EmptyState, ErrorPanel, Loading, Notice } from '../../components/ui/Feedback';
import { Kpi, KpiStrip } from '../../components/ui/Kpis';
import { Panel, PanelBody, PanelHeader } from '../../components/ui/Panel';
import { Tabs } from '../../components/ui/Tabs';
import { useToast } from '../../components/ui/Toast';
import { useRun } from '../../hooks/queries';
import { useDocumentTitle } from '../../hooks/useDocumentTitle';
import { useUrlState } from '../../hooks/useUrlState';
import { conversationView } from '../../lib/conversation';
import { cacheStats, estimateBand, estimateLabel, formatEstimate, reportedCost } from '../../lib/estimates';
import { budget, compact, date, duration, effortLabel, exactCount, money, percentage, shortId } from '../../lib/format';
import { allArtifacts } from '../../lib/heroes';
import { isActive } from '../../lib/outputs';
import { checkCount, elapsedSeconds, runBudget, runPrompt, runTitle } from '../../lib/runs';
import { useRunDialog } from '../new-run/RunDialog';
import { ChecksTab } from './ChecksTab';
import { ConversationTab } from './ConversationTab';
import { DetailsTab } from './DetailsTab';
import { OutputLink } from './OutputLink';
import { OutputTab } from './OutputTab';
import { useRunActions } from './useRunActions';
import styles from './Runs.module.css';

export function RunDetailPage() {
  const { runId = '' } = useParams();
  const run = useRun(runId);
  return (
    <OverviewGate>
      {(data) =>
        run.data ? (
          <RunDetail run={run.data} data={data} />
        ) : run.isError ? (
          <ErrorPanel title="This run could not be opened" error={run.error} onRetry={() => void run.refetch()} />
        ) : (
          <Loading />
        )
      }
    </OverviewGate>
  );
}

const RUN_TABS = ['output', 'conversation', 'checks', 'prompt', 'details'] as const;

function RunDetail({ run, data }: { run: Run; data: Overview }) {
  const openRunDialog = useRunDialog();
  const actions = useRunActions(run);
  const [params, update] = useUrlState();
  const live = isActive(run);
  const tab = RUN_TABS.find((value) => value === params.get('tab')) ?? (live ? 'conversation' : 'output');
  const title = runTitle(run, data.cases);
  useDocumentTitle(`${title} · ${shortId(run.id)}`);

  const wall = elapsedSeconds(run);
  const limit = runBudget(run);
  const cache = useMemo(() => cacheStats([run]), [run]);
  const conversation = useMemo(() => conversationView(run), [run]);
  const artifactCount = useMemo(() => allArtifacts(run).length, [run]);

  return (
    <>
      <PageHeader
        back={{ to: '/runs', label: 'Runs' }}
        eyebrow={<Link to={`/cases/${encodeURIComponent(run.case_id)}`}>{run.case_id}</Link>}
        title={title}
        actions={
          <>
            <OutputLink run={run} variant="primary" size="md" />
            <Button icon="refresh" onClick={() => openRunDialog({ caseId: run.case_id, previousRun: run })}>
              Run again
            </Button>
            {live && (
              <Button variant="danger" icon="stop" disabled={actions.busy !== null} onClick={actions.cancel}>
                Cancel run
              </Button>
            )}
          </>
        }
      >
        <div className={styles.subtitle}>
          <strong title={run.model}>{run.model ?? 'Model not recorded'}</strong>
          <span>
            {run.harness ?? 'Unknown harness'} · {effortLabel(run.effort)}
          </span>
          <RunStatusBadge status={run.status} />
          <span className="mono muted">{run.id}</span>
          <span className="muted">{date(run.created_at)}</span>
        </div>
      </PageHeader>

      <RunNotices run={run} />

      <KpiStrip label="Run summary">
        <Kpi
          label="Duration"
          value={duration(wall)}
          detail={limit !== null ? `of ${budget(limit)} budget${run.settings?.budget_override ? `, raised from ${budget(run.settings.budget_override.case_timeout_seconds)}` : ''}` : undefined}
        />
        <Kpi label="Output tokens" value={exactCount(run.usage?.output_tokens, '—')} detail={`${compact(run.usage?.input_tokens)} input processed`} />
        <Kpi label={estimateLabel(run)} value={formatEstimate(estimateBand(run))} detail={`${money(reportedCost(run))} reported`} />
        <Kpi label="Input cache hit" value={percentage(cache.percentage)} detail={cache.covered ? `${compact(cache.cached)} cached tokens` : 'Not reported'} />
        <Kpi label="Checks" value={<CheckBadges run={run} />} />
      </KpiStrip>

      <Panel>
        <Tabs
          label="Run details"
          value={tab}
          onValueChange={(value) => update({ tab: value })}
          items={[
            { value: 'output', label: 'Output', count: artifactCount },
            { value: 'conversation', label: live ? 'Live conversation' : 'Conversation', count: conversation.entries.length },
            { value: 'checks', label: 'Checks', count: checkCount(run) },
            { value: 'prompt', label: 'Prompt' },
            { value: 'details', label: 'Tokens & provenance' },
          ]}
        >
          {tab === 'output' && <OutputTab run={run} cases={data.cases} actions={actions} />}
          {tab === 'conversation' && <ConversationTab run={run} view={conversation} onShowPrompt={() => update({ tab: 'prompt' })} />}
          {tab === 'checks' && <ChecksTab run={run} />}
          {tab === 'prompt' && <PromptTab run={run} />}
          {tab === 'details' && <DetailsTab run={run} />}
        </Tabs>
      </Panel>
    </>
  );
}

function RunNotices({ run }: { run: Run }) {
  const error = run.error ? String(run.error) : '';
  const firstLine = error.split(/\r?\n/).find((line) => line.trim()) ?? error;
  const retryId = run.recovery?.retry_run_id;
  return (
    <>
      {error &&
        (error.length <= 280 && !error.includes('\n') ? (
          <Notice tone="error">{error}</Notice>
        ) : (
          <Notice tone="error">
            <Disclosure summary={firstLine.length > 240 ? `${firstLine.slice(0, 240)}…` : firstLine}>
              <CodeBlock>{error}</CodeBlock>
            </Disclosure>
          </Notice>
        ))}
      {Boolean(run.api_errors?.length) && <ApiErrorReport run={run} />}
      {(run.retry_of || retryId) && (
        <Notice tone="info">
          {run.retry_of && (
            <p>
              This attempt retries <Link to={`/runs/${encodeURIComponent(run.retry_of)}`}>run {shortId(run.retry_of)}</Link>.
              {run.retry_reason && ` Reason: ${run.retry_reason}`}
            </p>
          )}
          {retryId && (
            <p>
              A retry of this attempt is recorded: <Link to={`/runs/${encodeURIComponent(retryId)}`}>run {shortId(retryId)}</Link>.
              {run.recovery?.reason && ` Reason: ${run.recovery.reason}`}
            </p>
          )}
        </Notice>
      )}
    </>
  );
}

/** The identifiers needed to report an API error, as one block that copies cleanly. */
function ApiErrorReport({ run }: { run: Run }) {
  const notify = useToast();
  const report = [
    `Run: ${run.id}`,
    `Model: ${run.model ?? 'not recorded'}`,
    `Session ID: ${run.session_id ?? 'not recorded'}`,
    ...(run.api_errors ?? []).map((item) => `Request ID: ${item.request_id ?? 'not recorded'}\nError: ${item.message}`),
  ].join('\n');
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(report);
      notify('Copied the error report.');
    } catch {
      notify('The browser blocked clipboard access. Select the text to copy it.', 'error');
    }
  };
  return (
    <Panel className={styles.apiErrors} data-testid="api-error-report">
      <PanelHeader
        title="API error report"
        description="Include these identifiers when reporting the error."
        actions={
          <Button size="sm" icon="file" onClick={() => void copy()}>
            Copy report
          </Button>
        }
      />
      <PanelBody>
        <CodeBlock>{report}</CodeBlock>
      </PanelBody>
    </Panel>
  );
}

function PromptTab({ run }: { run: Run }) {
  const prompt = runPrompt(run);
  if (prompt === null) {
    return <EmptyState icon="file" title="No prompt snapshot was recorded" description="The current case brief is not substituted for the original run prompt." />;
  }
  return (
    <>
      <p className={styles.promptNote}>The exact prompt this attempt received, including the execution contract. Case edits do not change it.</p>
      <CodeBlock className={styles.prompt}>{prompt}</CodeBlock>
    </>
  );
}
