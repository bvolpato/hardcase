import { useMutation } from '@tanstack/react-query';
import { createContext, useCallback, useContext, useState, type FormEvent, type ReactNode } from 'react';
import { useNavigate } from 'react-router';
import { api } from '../../api/client';
import type { Overview, Run, SubmitRunsRequest } from '../../api/types';
import { Button } from '../../components/ui/Button';
import { Dialog } from '../../components/ui/Dialog';
import { InlineEmpty, Notice } from '../../components/ui/Feedback';
import { Checkbox, FieldGroup, FormError, NativeSelect, TextInput } from '../../components/ui/Field';
import { Icon } from '../../components/ui/Icon';
import { useToast } from '../../components/ui/Toast';
import { useOverview, useRefresh } from '../../hooks/queries';
import { isInternalCase, matchesFilter, scopeLabel, suiteNames } from '../../lib/cases';
import { budget, effortLabel, plural, shortId } from '../../lib/format';
import { UNSUCCESSFUL_STATUSES } from '../../lib/runs';
import { TagFilters } from '../cases/TagFilters';
import styles from './RunDialog.module.css';

export interface RunDialogOptions {
  caseId?: string;
  profileId?: string;
  /** Prefills the dialog from an earlier attempt and offers to record the new run as its retry. */
  previousRun?: Run;
  /** Starts from the catalog's current filters, with every visible case selected. */
  filters?: { suite: string; tags: string[]; excludeInternal: boolean };
}

const RunDialogContext = createContext<(options: RunDialogOptions) => void>(() => {});

export const useRunDialog = () => useContext(RunDialogContext);

export function RunDialogProvider({ children }: { children: ReactNode }) {
  const [request, setRequest] = useState<{ key: number; options: RunDialogOptions } | null>(null);
  const open = useCallback((options: RunDialogOptions) => setRequest((current) => ({ key: (current?.key ?? 0) + 1, options })), []);
  return (
    <RunDialogContext.Provider value={open}>
      {children}
      {request && <NewRunDialog key={request.key} options={request.options} onClose={() => setRequest(null)} />}
    </RunDialogContext.Provider>
  );
}

function NewRunDialog({ options, onClose }: { options: RunDialogOptions; onClose: () => void }) {
  const overview = useOverview();
  return overview.data ? <RunForm data={overview.data} options={options} onClose={onClose} /> : null;
}

const BUDGET_OPTIONS = [
  ['1800', '30m'],
  ['3600', '1h'],
  ['7200', '2h'],
  ['14400', '4h'],
  ['28800', '8h'],
] as const;
const DEFAULT_EFFORTS = ['low', 'medium', 'high', 'xhigh'];

const toggled = (set: ReadonlySet<string>, value: string, include: boolean) => {
  const next = new Set(set);
  if (include) next.add(value);
  else next.delete(value);
  return next;
};

function RunForm({ data, options, onClose }: { data: Overview; options: RunDialogOptions; onClose: () => void }) {
  const { cases, profiles, harnesses, suites } = data;
  const notify = useToast();
  const navigate = useNavigate();
  const refresh = useRefresh();
  const previous = options.previousRun;
  const matchedProfile = profiles.find((profile) => profile.id === (previous ? previous.profile_id : options.profileId));

  const [suite, setSuite] = useState(options.filters?.suite ?? '');
  const [tags, setTags] = useState<ReadonlySet<string>>(() => new Set(options.filters?.tags));
  const [excludeInternal, setExcludeInternal] = useState(options.filters?.excludeInternal ?? false);
  const visibleFor = (nextSuite: string, nextTags: ReadonlySet<string>, nextExclude: boolean) =>
    cases.filter((item) => matchesFilter(item, { search: '', suite: nextSuite, tags: nextTags, excludeInternal: nextExclude }, suites));
  const visible = visibleFor(suite, tags, excludeInternal);
  const [selectedCases, setSelectedCases] = useState<ReadonlySet<string>>(() => {
    if (options.caseId) return new Set([options.caseId]);
    const filtered = options.filters && (options.filters.suite || options.filters.tags.length || options.filters.excludeInternal);
    return new Set(filtered ? visible.map((item) => item.id) : []);
  });
  // Changing a filter selects exactly the cases it shows.
  const applyFilters = (nextSuite: string, nextTags: ReadonlySet<string>, nextExclude: boolean) => {
    setSuite(nextSuite);
    setTags(nextTags);
    setExcludeInternal(nextExclude);
    setSelectedCases(new Set(visibleFor(nextSuite, nextTags, nextExclude).map((item) => item.id)));
  };
  const toggleVisible = () => {
    const include = !visible.every((item) => selectedCases.has(item.id));
    setSelectedCases(visible.reduce((set, item) => toggled(set, item.id, include), selectedCases));
  };

  const [mode, setMode] = useState<'profiles' | 'custom'>((previous && !matchedProfile) || !profiles.length ? 'custom' : 'profiles');
  const [selectedProfiles, setSelectedProfiles] = useState<ReadonlySet<string>>(() => {
    const initial = matchedProfile ?? profiles[0];
    return new Set(initial ? [initial.id] : []);
  });
  const harnessIds = [...new Set([...harnesses.map((harness) => harness.id), ...profiles.map((profile) => profile.harness)])];
  const [harness, setHarness] = useState(previous?.harness ?? profiles[0]?.harness ?? harnessIds[0] ?? 'codex');
  const [model, setModel] = useState(previous?.model ?? profiles.find((profile) => profile.harness === harness)?.model ?? '');
  const efforts = harnesses.find((item) => item.id === harness)?.efforts ?? DEFAULT_EFFORTS;
  const [effortChoice, setEffort] = useState(previous?.effort ?? profiles[0]?.effort ?? 'xhigh');
  const effort = efforts.includes(effortChoice) ? effortChoice : efforts.includes('high') ? 'high' : (efforts[0] ?? '');
  const [timeoutSeconds, setTimeoutSeconds] = useState('');

  const configurations = mode === 'profiles' ? selectedProfiles.size : 1;
  const count = selectedCases.size * configurations;
  const singleCase = selectedCases.size === 1 ? cases.find((item) => selectedCases.has(item.id)) : undefined;
  const retryAvailable = previous !== undefined && singleCase?.id === previous.case_id && configurations === 1;
  const [recordRetry, setRecordRetry] = useState(previous !== undefined && UNSUCCESSFUL_STATUSES.has(previous.status));
  const [retryReason, setRetryReason] = useState('');
  const internalSelected = cases.filter((item) => selectedCases.has(item.id) && isInternalCase(item)).length;

  const submit = useMutation({
    mutationFn: async (payload: SubmitRunsRequest) => {
      const { runs } = await api.submitRuns(payload);
      if (!runs.length) throw new Error('The server did not return any submitted runs. Refresh the run list before retrying.');
      return runs;
    },
    onSuccess: (runs) => {
      notify(`${plural(runs.length, 'run')} queued.`);
      onClose();
      void refresh();
      const [first] = runs;
      navigate(runs.length === 1 && first ? `/runs/${encodeURIComponent(first.id)}` : '/runs?status=active');
    },
  });

  const onSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!count || submit.isPending) return;
    const payload: SubmitRunsRequest = { case_ids: [...selectedCases] };
    if (tags.size) payload.tags = [...tags];
    if (excludeInternal) payload.exclude_tags = ['internal-data'];
    if (mode === 'profiles') {
      payload.profile_ids = [...selectedProfiles];
    } else {
      payload.harness = harness;
      payload.model = model.trim();
      payload.effort = effort;
    }
    if (timeoutSeconds) payload.timeout_seconds = Number(timeoutSeconds);
    if (retryAvailable && recordRetry) {
      payload.retry_of = previous.id;
      if (retryReason.trim()) payload.retry_reason = retryReason.trim();
    }
    submit.mutate(payload);
  };

  const footer = (
    <>
      <span className={styles.count}>
        <strong>{selectedCases.size}</strong> {selectedCases.size === 1 ? 'case' : 'cases'} × <strong>{configurations}</strong>{' '}
        {configurations === 1 ? 'configuration' : 'configurations'}
      </span>
      <div className={styles.footerActions}>
        <Button onClick={onClose} disabled={submit.isPending}>
          Cancel
        </Button>
        <Button type="submit" variant="primary" icon="runs" disabled={!count || submit.isPending || (mode === 'custom' && !model.trim())}>
          {submit.isPending ? 'Starting…' : `Launch ${plural(count, 'run')}`}
        </Button>
      </div>
    </>
  );

  return (
    <Dialog
      open
      onOpenChange={(open) => !open && onClose()}
      locked={submit.isPending}
      size="lg"
      title="New run"
      description="Pick cases and model configurations. Every combination becomes one run."
      onSubmit={onSubmit}
      footer={footer}
    >
      <div className={styles.grid}>
        <section className={styles.column}>
          <h3 className={styles.step}>
            <span>1</span> Cases
          </h3>
          <FieldGroup label="Suite">
            {(id) => (
              <NativeSelect id={id} value={suite} onChange={(event) => applyFilters(event.target.value, tags, excludeInternal)}>
                <option value="">All suites</option>
                {suiteNames(cases, suites).map((name) => (
                  <option key={name} value={name}>
                    {name}
                  </option>
                ))}
              </NativeSelect>
            )}
          </FieldGroup>
          <TagFilters
            cases={cases}
            selected={tags}
            onToggle={(tag) => applyFilters(suite, toggled(tags, tag, !tags.has(tag)), excludeInternal)}
            excludeInternal={excludeInternal}
            onExcludeInternalChange={(value) => applyFilters(suite, tags, value)}
          />
          <div className={styles.listHeader}>
            <span className={styles.listLabel}>Selected cases</span>
            <button type="button" className={styles.textButton} onClick={toggleVisible}>
              Toggle visible
            </button>
          </div>
          <div className={styles.list}>
            {visible.length ? (
              visible.map((item) => (
                <label key={item.id} className={styles.row}>
                  <input
                    type="checkbox"
                    name="case"
                    value={item.id}
                    checked={selectedCases.has(item.id)}
                    onChange={(event) => setSelectedCases((current) => toggled(current, item.id, event.target.checked))}
                  />
                  <span className={styles.rowText}>
                    <strong>{item.title ?? item.id}</strong>
                    <small>
                      {item.suite ?? 'custom'} · <span className={isInternalCase(item) ? styles.sensitive : undefined}>{scopeLabel(item)}</span>
                    </small>
                  </span>
                  <span className={styles.budget} title={item.budget_reason ?? 'Maximum harness runtime for this case'}>
                    {budget(item.timeout_seconds)}
                  </span>
                </label>
              ))
            ) : (
              <InlineEmpty>No cases match this selection.</InlineEmpty>
            )}
          </div>
        </section>

        <section className={styles.column}>
          <h3 className={styles.step}>
            <span>2</span> Model configuration
          </h3>
          <FieldGroup label="Configuration">
            {(id) => (
              <NativeSelect id={id} value={mode} onChange={(event) => setMode(event.target.value === 'custom' ? 'custom' : 'profiles')}>
                <option value="profiles" disabled={!profiles.length}>
                  Saved model profiles
                </option>
                <option value="custom">Custom configuration</option>
              </NativeSelect>
            )}
          </FieldGroup>
          {mode === 'profiles' ? (
            <>
              <div className={styles.list}>
                {profiles.map((profile) => (
                  <label key={profile.id} className={styles.row}>
                    <input
                      type="checkbox"
                      name="profile"
                      value={profile.id}
                      checked={selectedProfiles.has(profile.id)}
                      onChange={(event) => setSelectedProfiles((current) => toggled(current, profile.id, event.target.checked))}
                    />
                    <span className={styles.rowText}>
                      <strong>{profile.name ?? `${profile.model} · ${effortLabel(profile.effort)}`}</strong>
                      <small>
                        {profile.harness} · {profile.model} · {effortLabel(profile.effort)}
                      </small>
                    </span>
                  </label>
                ))}
              </div>
              <p className={styles.help}>Select several profiles to run the same cases across models.</p>
            </>
          ) : (
            <>
              <FieldGroup label="Harness">
                {(id) => (
                  <NativeSelect id={id} value={harness} onChange={(event) => setHarness(event.target.value)}>
                    {harnessIds.map((value) => (
                      <option key={value} value={value}>
                        {value}
                      </option>
                    ))}
                  </NativeSelect>
                )}
              </FieldGroup>
              <FieldGroup label="Model">
                {(id) => <TextInput id={id} value={model} onChange={(event) => setModel(event.target.value)} placeholder="Exact model identifier" autoComplete="off" />}
              </FieldGroup>
              <FieldGroup label="Reasoning effort">
                {(id) => (
                  <NativeSelect id={id} value={effort} onChange={(event) => setEffort(event.target.value)}>
                    {efforts.map((value) => (
                      <option key={value} value={value}>
                        {value}
                      </option>
                    ))}
                  </NativeSelect>
                )}
              </FieldGroup>
            </>
          )}
          <FieldGroup label="Time budget" help="Overrides the case budget for these runs. Each run records the original budget.">
            {(id, describedBy) => (
              <NativeSelect id={id} aria-describedby={describedBy} value={timeoutSeconds} onChange={(event) => setTimeoutSeconds(event.target.value)}>
                <option value="">{singleCase ? `Case default (${budget(singleCase.timeout_seconds)})` : 'Case default'}</option>
                {BUDGET_OPTIONS.map(([value, label]) => (
                  <option key={value} value={value}>
                    {label}
                  </option>
                ))}
              </NativeSelect>
            )}
          </FieldGroup>
          {retryAvailable && (
            <div className={styles.retry}>
              <Checkbox
                label={
                  <>
                    Record as a retry of run <span className="mono">{shortId(previous.id)}</span>
                  </>
                }
                checked={recordRetry}
                onChange={(event) => setRecordRetry(event.target.checked)}
              />
              {recordRetry && (
                <TextInput value={retryReason} onChange={(event) => setRetryReason(event.target.value)} placeholder="Reason (optional)" aria-label="Retry reason" maxLength={500} />
              )}
            </div>
          )}
          {internalSelected > 0 && (
            <Notice tone="error">
              <strong>
                {plural(internalSelected, 'selected case')} {internalSelected === 1 ? 'uses' : 'use'} internal data.
              </strong>{' '}
              Confirm the selected model is authorized for that data before launching.
            </Notice>
          )}
          <p className={styles.help}>
            <Icon name="info" size={13} /> Harnesses execute code with your configured providers and can incur charges.
          </p>
        </section>
      </div>
      <FormError>{submit.error?.message}</FormError>
    </Dialog>
  );
}
