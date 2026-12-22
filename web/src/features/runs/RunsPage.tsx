import { useDeferredValue, useMemo } from 'react';
import type { Overview } from '../../api/types';
import { OverviewGate } from '../../components/OverviewGate';
import { Button } from '../../components/ui/Button';
import { Footnote, PageHeader } from '../../components/ui/Content';
import { EmptyState, Notice } from '../../components/ui/Feedback';
import { SearchField, Select, Toolbar } from '../../components/ui/Field';
import { Panel } from '../../components/ui/Panel';
import { useDocumentTitle } from '../../hooks/useDocumentTitle';
import { useUrlState } from '../../hooks/useUrlState';
import { plural, statusLabel } from '../../lib/format';
import { isActive } from '../../lib/outputs';
import { RUN_STATUSES } from '../../lib/runs';
import { useRunDialog } from '../new-run/RunDialog';
import { RunTable } from './RunTable';

export function RunsPage() {
  useDocumentTitle('Runs');
  return <OverviewGate>{(data) => <RunList data={data} />}</OverviewGate>;
}

function RunList({ data }: { data: Overview }) {
  const { cases, runs } = data;
  const openRunDialog = useRunDialog();
  const [params, update] = useUrlState();
  const search = params.get('q') ?? '';
  const deferredSearch = useDeferredValue(search);
  const caseId = params.get('case') ?? '';
  const model = params.get('model') ?? '';
  const status = params.get('status') ?? '';
  const caseById = useMemo(() => new Map(cases.map((item) => [item.id, item])), [cases]);
  const models = useMemo(() => [...new Set(runs.flatMap((run) => (run.model ? [run.model] : [])))].sort(), [runs]);
  const query = deferredSearch.trim().toLowerCase();
  const filtered = useMemo(
    () =>
      runs.filter((run) => {
        if (status && (status === 'active' ? !isActive(run) : run.status !== status)) return false;
        if (caseId && run.case_id !== caseId) return false;
        if (model && run.model !== model) return false;
        if (!query) return true;
        const title = run.case_title || caseById.get(run.case_id)?.title || run.case_id || 'Untitled case';
        return [run.id, title, run.model, run.harness, run.effort].join(' ').toLowerCase().includes(query);
      }),
    [runs, caseById, status, caseId, model, query],
  );
  const active = useMemo(() => runs.filter(isActive).length, [runs]);

  return (
    <>
      <PageHeader title="Runs" description="Every attempt with its process status, checks, duration, and cost." />
      <Toolbar count={plural(filtered.length, 'run')}>
        <SearchField label="Search runs" value={search} onChange={(value) => update({ q: value })} placeholder="Search runs, models, or cases" />
        <Select label="Case" value={caseId} onChange={(value) => update({ case: value })}>
          <option value="">All cases</option>
          {cases.map((item) => (
            <option key={item.id} value={item.id}>
              {item.title ?? item.id}
            </option>
          ))}
        </Select>
        <Select label="Model" value={model} onChange={(value) => update({ model: value })}>
          <option value="">All models</option>
          {models.map((value) => (
            <option key={value} value={value}>
              {value}
            </option>
          ))}
        </Select>
        <Select label="Status" value={status} onChange={(value) => update({ status: value })}>
          <option value="">All statuses</option>
          <option value="active">Active</option>
          {RUN_STATUSES.map((value) => (
            <option key={value} value={value}>
              {statusLabel(value)}
            </option>
          ))}
        </Select>
      </Toolbar>
      {active > 0 && <Notice tone="info">{plural(active, 'run')} in progress. This page refreshes automatically.</Notice>}
      <Panel>
        {filtered.length ? (
          <RunTable runs={filtered} cases={cases} />
        ) : (
          <EmptyState
            icon="runs"
            title={runs.length ? 'No matching runs' : 'No runs yet'}
            description={runs.length ? 'Adjust the filters to see more runs.' : 'Choose a case and a model profile to record the first attempt.'}
            action={
              !runs.length && (
                <Button variant="primary" icon="plus" onClick={() => openRunDialog({})}>
                  New run
                </Button>
              )
            }
          />
        )}
      </Panel>
      <Footnote>Status is the harness process result. Content checks and Independent QA are separate evidence, not a quality score. Unknown costs are never counted as zero.</Footnote>
    </>
  );
}
