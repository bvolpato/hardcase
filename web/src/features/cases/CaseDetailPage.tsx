import { useMutation, useQueryClient } from '@tanstack/react-query';
import clsx from 'clsx';
import { useEffect, useState } from 'react';
import { useBlocker, useParams } from 'react-router';
import { api } from '../../api/client';
import type { Case, Overview, Run } from '../../api/types';
import { OverviewGate } from '../../components/OverviewGate';
import { CheckBadges, RunStatusBadge } from '../../components/ui/Badge';
import { Button, ButtonLink } from '../../components/ui/Button';
import { CodeBlock, Disclosure, MetaItem, MetaList, PageHeader, SectionTitle, Tag, TextLink } from '../../components/ui/Content';
import { EmptyState, ErrorPanel, InlineEmpty, Loading, Notice } from '../../components/ui/Feedback';
import { Icon } from '../../components/ui/Icon';
import { Markdown } from '../../components/ui/Markdown';
import { Panel, PanelHeader } from '../../components/ui/Panel';
import { Tabs } from '../../components/ui/Tabs';
import { useToast } from '../../components/ui/Toast';
import { queryKeys, useCase, useRefresh } from '../../hooks/queries';
import { useDocumentTitle } from '../../hooks/useDocumentTitle';
import { useUrlState } from '../../hooks/useUrlState';
import { hostToolNames, isInternalCase, scopeLabel, topicTags } from '../../lib/cases';
import { estimateBand, formatEstimate } from '../../lib/estimates';
import { budget, date, duration, effortLabel, plural, shortModel } from '../../lib/format';
import { completedRuns, runHeroes } from '../../lib/heroes';
import { runClips } from '../../lib/outputs';
import { HeroImage } from '../artifacts/HeroImage';
import { usePreview } from '../artifacts/PreviewDialog';
import { useRunDialog } from '../new-run/RunDialog';
import { OutputLink } from '../runs/OutputLink';
import { RunTable } from '../runs/RunTable';
import styles from './Cases.module.css';

export function CaseDetailPage() {
  const { caseId = '' } = useParams();
  const detail = useCase(caseId);
  useDocumentTitle(detail.data?.title ?? caseId);
  return (
    <OverviewGate>
      {(data) =>
        detail.data ? (
          <CaseDetail item={detail.data} data={data} />
        ) : detail.isError ? (
          <ErrorPanel title="This case could not be opened" error={detail.error} onRetry={() => void detail.refetch()} />
        ) : (
          <Loading />
        )
      }
    </OverviewGate>
  );
}

const CASE_TABS = ['brief', 'source', 'attempts'] as const;
type CaseTab = (typeof CASE_TABS)[number];

function CaseDetail({ item, data }: { item: Case; data: Overview }) {
  const openRunDialog = useRunDialog();
  const [params, update] = useUrlState();
  const tab: CaseTab = CASE_TABS.find((value) => value === params.get('tab')) ?? 'brief';
  const [editing, setEditing] = useState(false);
  const attempts = data.runs.filter((run) => run.case_id === item.id);
  const completed = completedRuns(data.runs, item.id);
  const source = item.markdown ?? item.prompt ?? '';

  return (
    <>
      <PageHeader
        back={{ to: '/cases', label: 'Cases' }}
        title={item.title ?? item.id}
        description={item.summary}
        actions={
          <>
            <Button icon="edit" disabled={editing} onClick={() => setEditing(true)}>
              {editing ? 'Editing' : 'Edit case'}
            </Button>
            <Button variant="primary" icon="runs" onClick={() => openRunDialog({ caseId: item.id })}>
              Run this case
            </Button>
          </>
        }
      >
        <div className={styles.metaRow}>
          <Tag tone="suite">{item.suite ?? 'custom'}</Tag>
          <span className={styles.metaItem}>
            <Icon name="clock" size={13} /> {budget(item.timeout_seconds)} budget
          </span>
          <span className={clsx(styles.metaItem, isInternalCase(item) && styles.sensitive)}>
            <Icon name="shield" size={13} /> {scopeLabel(item)}
          </span>
          {topicTags(item).map((tag) => (
            <Tag key={tag}>{tag}</Tag>
          ))}
        </div>
      </PageHeader>
      {isInternalCase(item) && <Notice>This case uses internal data. Review its access policy and choose only a model authorized for that data.</Notice>}

      <SectionTitle title="Completed runs" count={completed.length} actions={<TextLink to={`/runs?case=${encodeURIComponent(item.id)}`}>All {plural(attempts.length, 'attempt')}</TextLink>} />
      {completed.length ? (
        <div className={styles.resultGrid}>
          {completed.map((run) => (
            <ResultCard key={run.id} item={item} run={run} />
          ))}
        </div>
      ) : (
        <Panel>
          <EmptyState icon="runs" title="No completed runs yet" description="Failed, cancelled, and interrupted attempts stay in the run history." />
        </Panel>
      )}

      <SectionTitle title="Case" />
      <Panel>
        {editing ? (
          <CaseEditor item={item} onDone={() => setEditing(false)} />
        ) : (
          <Tabs
            label="Case contents"
            value={tab}
            onValueChange={(value) => update({ tab: value === 'brief' ? null : value })}
            items={[
              { value: 'brief', label: 'Brief' },
              { value: 'source', label: 'Markdown source' },
              { value: 'attempts', label: 'All attempts', count: attempts.length },
            ]}
          >
            {tab === 'brief' && (
              <div className={styles.brief}>
                <Markdown source={source} fallback="No case brief is available." />
                <CaseFacts item={item} />
              </div>
            )}
            {tab === 'source' && <CodeBlock>{source}</CodeBlock>}
            {tab === 'attempts' && (attempts.length ? <RunTable runs={attempts} cases={data.cases} /> : <InlineEmpty>This case has not been run yet.</InlineEmpty>)}
          </Tabs>
        )}
      </Panel>
    </>
  );
}

function ResultCard({ item, run }: { item: Case; run: Run }) {
  const openPreview = usePreview();
  const [clip] = runClips(run);
  return (
    <article className={styles.resultCard} data-run-id={run.id}>
      <HeroImage variant="card" candidates={runHeroes(item, run)} fit={item.hero_fit} label={`${item.title ?? item.id} from ${shortModel(run.model)}`} emptyLabel="No saved image" />
      <div className={styles.resultBody}>
        <div className={styles.resultHeading}>
          <div>
            <h3 title={run.model}>{shortModel(run.model)}</h3>
            <p>
              {run.harness ?? 'Unknown harness'} · {effortLabel(run.effort)}
            </p>
          </div>
          <RunStatusBadge status={run.status} />
        </div>
        <dl className={styles.facts}>
          <div>
            <dt>Duration</dt>
            <dd>{duration(run.duration_seconds)}</dd>
          </div>
          <div>
            <dt>Est. cost</dt>
            <dd>{formatEstimate(estimateBand(run))}</dd>
          </div>
          <div>
            <dt>Finished</dt>
            <dd>{date(run.finished_at)}</dd>
          </div>
        </dl>
        <CheckBadges run={run} />
        <div className={styles.resultActions}>
          <OutputLink run={run} />
          {clip && (
            <Button size="sm" icon="video" onClick={() => openPreview(run, clip.index)}>
              Play clip
            </Button>
          )}
          <ButtonLink size="sm" variant="ghost" icon="arrow" to={`/runs/${encodeURIComponent(run.id)}`}>
            Inspect
          </ButtonLink>
        </div>
      </div>
    </article>
  );
}

function CaseFacts({ item }: { item: Case }) {
  const tools = hostToolNames(item);
  const patterns = item.artifact_patterns ?? [];
  return (
    <aside className={styles.facts2}>
      <MetaList>
        <MetaItem label="Case ID" mono>
          {item.id}
        </MetaItem>
        <MetaItem label="Revision" mono>
          {item.revision ? item.revision.slice(0, 16) : 'Not recorded'}
        </MetaItem>
        <MetaItem label="Budget">{budget(item.timeout_seconds)}</MetaItem>
        <MetaItem label="Concurrency">{item.concurrency ?? 'serial'}</MetaItem>
        {item.budget_reason && <MetaItem label="Budget rationale">{item.budget_reason}</MetaItem>}
        <MetaItem label="Data scope">
          <span className={isInternalCase(item) ? styles.sensitive : undefined}>{scopeLabel(item)}</span>
        </MetaItem>
        {item.dependency_script && (
          <MetaItem label="Dependency script">
            <code>cases/{item.dependency_script}</code>
          </MetaItem>
        )}
        {tools.length > 0 && (
          <MetaItem label="Host tools">
            {tools.map((tool) => (
              <code key={tool}>{tool}</code>
            ))}
          </MetaItem>
        )}
        <MetaItem label="Artifact patterns">
          {patterns.length ? (
            <Disclosure summary={plural(patterns.length, 'pattern')}>
              {patterns.map((pattern) => (
                <code key={pattern}>{pattern}</code>
              ))}
            </Disclosure>
          ) : (
            'None declared'
          )}
        </MetaItem>
      </MetaList>
    </aside>
  );
}

const DISCARD = 'Discard your unsaved case changes?';

function CaseEditor({ item, onDone }: { item: Case; onDone: () => void }) {
  const original = item.markdown ?? item.prompt ?? '';
  const [value, setValue] = useState(original);
  const dirty = value !== original;
  const notify = useToast();
  const client = useQueryClient();
  const refresh = useRefresh();

  const blocker = useBlocker(dirty);
  useEffect(() => {
    if (blocker.state !== 'blocked') return;
    if (window.confirm(DISCARD)) blocker.proceed();
    else blocker.reset();
  }, [blocker]);
  useEffect(() => {
    if (!dirty) return;
    const warn = (event: BeforeUnloadEvent) => event.preventDefault();
    window.addEventListener('beforeunload', warn);
    return () => window.removeEventListener('beforeunload', warn);
  }, [dirty]);

  const save = useMutation({
    mutationFn: () => api.saveCase(item.id, value),
    onSuccess: async () => {
      await Promise.all([client.invalidateQueries({ queryKey: queryKeys.case(item.id) }), refresh()]);
      notify('Case saved. Future runs use this revision.');
      onDone();
    },
    onError: (error) => notify(error.message, 'error'),
  });

  return (
    <div>
      <PanelHeader title="Markdown source" description="Saved edits apply to future runs only. Existing runs keep their original prompt." />
      <textarea className={styles.editor} value={value} onChange={(event) => setValue(event.target.value)} spellCheck={false} aria-label="Case Markdown" />
      <div className={styles.editorFooter}>
        <Button size="sm" disabled={save.isPending} onClick={() => (!dirty || window.confirm(DISCARD)) && onDone()}>
          Cancel
        </Button>
        <Button size="sm" variant="primary" icon="check" disabled={!dirty || save.isPending} onClick={() => save.mutate()}>
          {save.isPending ? 'Saving…' : 'Save case'}
        </Button>
      </div>
    </div>
  );
}
