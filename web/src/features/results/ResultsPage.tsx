import { useMemo, useState } from 'react';
import type { Overview } from '../../api/types';
import { OverviewGate } from '../../components/OverviewGate';
import { Button } from '../../components/ui/Button';
import { PageHeader } from '../../components/ui/Content';
import { EmptyState } from '../../components/ui/Feedback';
import { Checkbox } from '../../components/ui/Field';
import { Kpi, KpiStrip } from '../../components/ui/Kpis';
import { Panel, PanelHeader } from '../../components/ui/Panel';
import { OVERVIEW_POLL_SECONDS } from '../../hooks/queries';
import { useDocumentTitle } from '../../hooks/useDocumentTitle';
import { suiteNames } from '../../lib/cases';
import { coverageText, formatReported, formatTotal, reportedTotal, summarizeEstimates } from '../../lib/estimates';
import { plural } from '../../lib/format';
import { modelConfigs } from '../../lib/matrix';
import { isActive } from '../../lib/outputs';
import { UNSUCCESSFUL_STATUSES } from '../../lib/runs';
import { useRunDialog } from '../new-run/RunDialog';
import { ActiveRuns } from './ActiveRuns';
import { ResultsMatrix } from './ResultsMatrix';

export function ResultsPage() {
  useDocumentTitle('Results');
  return <OverviewGate>{(data) => <Results data={data} />}</OverviewGate>;
}

function Results({ data }: { data: Overview }) {
  const { cases, runs, profiles, suites } = data;
  const openRunDialog = useRunDialog();
  const [savedOnly, setSavedOnly] = useState(false);
  const configs = useMemo(() => modelConfigs(runs, profiles), [runs, profiles]);
  const shown = useMemo(() => (savedOnly ? configs.filter((config) => config.profile) : configs), [configs, savedOnly]);
  const summary = useMemo(() => {
    let active = 0;
    let completed = 0;
    let unsuccessful = 0;
    for (const run of runs) {
      if (isActive(run)) active++;
      if (run.status === 'completed') completed++;
      else if (UNSUCCESSFUL_STATUSES.has(run.status)) unsuccessful++;
    }
    return {
      active,
      completed,
      unsuccessful,
      estimates: summarizeEstimates(runs),
      reported: reportedTotal(runs),
      suitesCount: suiteNames(cases, suites).length,
    };
  }, [runs, cases, suites]);
  const { active, completed, unsuccessful, estimates, reported, suitesCount } = summary;

  return (
    <>
      <PageHeader title="Results" description="The latest attempt per case and model configuration. A completed attempt takes priority over newer failures." />
      <KpiStrip label="Workspace summary">
        <Kpi label="Cases" value={cases.length} detail={plural(suitesCount, 'suite')} />
        <Kpi label="Runs" value={runs.length} detail={`${completed} completed · ${unsuccessful} unsuccessful`} />
        <Kpi label="Active" value={active} detail={active ? `Refreshing every ${OVERVIEW_POLL_SECONDS}s` : 'Queue idle'} />
        <Kpi label="Estimated spend" value={formatTotal(estimates)} detail={coverageText(estimates)} />
        <Kpi
          label="Reported spend"
          value={formatReported(reported)}
          detail={`${reported.count}/${runs.length} runs report cost`}
        />
      </KpiStrip>
      <ActiveRuns runs={runs} cases={cases} />
      <Panel>
        <PanelHeader
          level={2}
          title="Case × model"
          description={`${plural(cases.length, 'case')} · ${plural(shown.length, 'configuration')}`}
          actions={
            configs.some((config) => !config.profile) && (
              <Checkbox label="Saved profiles only" checked={savedOnly} onChange={(event) => setSavedOnly(event.target.checked)} />
            )
          }
        />
        {cases.length && shown.length ? (
          <ResultsMatrix cases={cases} runs={runs} configs={shown} />
        ) : (
          <EmptyState
            icon="runs"
            title="No results yet"
            description="Run a case to fill in the matrix."
            action={
              <Button variant="primary" icon="plus" onClick={() => openRunDialog({})}>
                New run
              </Button>
            }
          />
        )}
      </Panel>
    </>
  );
}
