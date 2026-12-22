import { useDeferredValue, useEffect, useMemo, useRef } from 'react';
import { useLocation } from 'react-router';
import type { Overview, Run } from '../../api/types';
import { OverviewGate } from '../../components/OverviewGate';
import { Button } from '../../components/ui/Button';
import { PageHeader } from '../../components/ui/Content';
import { EmptyState } from '../../components/ui/Feedback';
import { SearchField, Select, Toolbar } from '../../components/ui/Field';
import { Panel } from '../../components/ui/Panel';
import { useDocumentTitle } from '../../hooks/useDocumentTitle';
import { useUrlState } from '../../hooks/useUrlState';
import { matchesFilter, suiteNames } from '../../lib/cases';
import { plural } from '../../lib/format';
import { modelConfigs, runsByCell } from '../../lib/matrix';
import { useRunDialog } from '../new-run/RunDialog';
import { CaseCard } from './CaseCard';
import { TagFilters } from './TagFilters';
import styles from './Cases.module.css';

export function CasesPage() {
  useDocumentTitle('Cases');
  return <OverviewGate>{(data) => <Catalog data={data} />}</OverviewGate>;
}

const EMPTY_RUNS: Run[] = [];

function Catalog({ data }: { data: Overview }) {
  const { cases, runs, profiles, suites } = data;
  const [params, update] = useUrlState();
  const search = params.get('q') ?? '';
  const deferredSearch = useDeferredValue(search);
  const suite = params.get('suite') ?? '';
  const tags = useMemo(() => new Set(params.getAll('tag')), [params]);
  const excludeInternal = params.get('internal') === 'exclude';
  const openRunDialog = useRunDialog();
  const configs = useMemo(() => modelConfigs(runs, profiles), [runs, profiles]);
  const cells = useMemo(() => runsByCell(runs), [runs]);
  const runsByCase = useMemo(() => {
    const grouped = new Map<string, Run[]>();
    for (const run of runs) {
      const list = grouped.get(run.case_id);
      if (list) list.push(run);
      else grouped.set(run.case_id, [run]);
    }
    return grouped;
  }, [runs]);
  const filtered = useMemo(
    () => cases.filter((item) => matchesFilter(item, { search: deferredSearch, suite, tags, excludeInternal }, suites)),
    [cases, deferredSearch, suite, tags, excludeInternal, suites],
  );

  const searchRef = useRef<HTMLInputElement>(null);
  const location = useLocation();
  useEffect(() => {
    if ((location.state as { focusSearch?: boolean } | null)?.focusSearch) searchRef.current?.focus();
  }, [location.state]);

  return (
    <>
      <PageHeader
        title="Cases"
        description="Versioned prompts with their budgets and the latest result per model."
        actions={
          <Button icon="runs" disabled={!filtered.length} onClick={() => openRunDialog({ filters: { suite, tags: [...tags], excludeInternal } })}>
            Run visible cases
          </Button>
        }
      />
      <Toolbar count={plural(filtered.length, 'case')}>
        <SearchField ref={searchRef} label="Search cases" value={search} onChange={(value) => update({ q: value })} placeholder="Search cases, tags, or tasks" />
        <Select label="Suite" value={suite} onChange={(value) => update({ suite: value })}>
          <option value="">All suites</option>
          {suiteNames(cases, suites).map((name) => (
            <option key={name} value={name}>
              {name}
            </option>
          ))}
        </Select>
      </Toolbar>
      <TagFilters
        cases={cases}
        selected={tags}
        onToggle={(tag) => update({ tag: tags.has(tag) ? [...tags].filter((value) => value !== tag) : [...tags, tag] })}
        excludeInternal={excludeInternal}
        onExcludeInternalChange={(value) => update({ internal: value ? 'exclude' : null })}
      />
      {filtered.length ? (
        <div className={styles.grid}>
          {filtered.map((item) => (
            <CaseCard key={item.id} item={item} runs={runsByCase.get(item.id) ?? EMPTY_RUNS} configs={configs} cells={cells} />
          ))}
        </div>
      ) : (
        <Panel>
          <EmptyState
            icon="cases"
            title={cases.length ? 'No matching cases' : 'The catalog is empty'}
            description={cases.length ? 'Try a different search, suite, or tag.' : 'Add a Markdown case to the cases directory.'}
          />
        </Panel>
      )}
    </>
  );
}
