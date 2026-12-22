import type { Run } from '../api/types';

// Queued configuration changes and environment interventions can carry arbitrary values. The UI shows
// only fields it knows are safe and marks everything else as redacted.

type Fields = Record<string, unknown>;
const isFields = (value: unknown): value is Fields => Boolean(value) && typeof value === 'object' && !Array.isArray(value);

const CHANGE_METADATA = ['at', 'reason', 'path', 'sha256', 'source'];
const SAFE_ENV = ['CLAUDE_CODE_RETRY_WATCHDOG', 'CLAUDE_CODE_MAX_RETRIES'];
const HOSTNAME = /^(?:\*\.)?[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$/i;

function disclosedChanges(changes: unknown): Fields[] {
  if (!Array.isArray(changes)) return [];
  return changes.map((change: unknown) => {
    if (!isFields(change)) return { redacted_fields: true };
    const record: Fields = {};
    const included = new Set<string>();
    let redacted = false;
    for (const key of CHANGE_METADATA) {
      if (typeof change[key] === 'string') {
        record[key] = change[key];
        included.add(key);
      }
    }
    if (change.field === 'profile.options.network_domains') {
      record.field = change.field;
      included.add('field');
      for (const key of ['before', 'after']) {
        const value = change[key];
        if (!Array.isArray(value)) continue;
        const hosts = value.filter((item) => typeof item === 'string' && HOSTNAME.test(item));
        record[key] = hosts;
        redacted ||= hosts.length !== value.length;
        included.add(key);
      }
    }
    if (isFields(change.env)) {
      const env: Fields = {};
      for (const key of SAFE_ENV) {
        const value = change.env[key];
        if ((typeof value === 'string' && /^\d+$/.test(value)) || (typeof value === 'number' && Number.isInteger(value) && value >= 0)) env[key] = value;
      }
      record.env = env;
      redacted ||= Object.keys(env).length !== Object.keys(change.env).length;
      included.add('env');
    }
    if (redacted || Object.keys(change).some((key) => !included.has(key))) record.redacted_fields = true;
    return record;
  });
}

const INTERVENTION_KINDS = new Set(['opencode_snapshot_exclusion', 'opencode_cache_cleanup_interrupt', 'opencode_snapshot_index_repair']);
const INTERVENTION_FLAGS = ['generated_source_changed', 'model_process_restarted', 'existing_snapshot_objects_deleted'];

function disclosedInterventions(interventions: unknown): Fields[] {
  if (!Array.isArray(interventions)) return [];
  return interventions.map((intervention: unknown) => {
    if (!isFields(intervention) || typeof intervention.kind !== 'string' || !INTERVENTION_KINDS.has(intervention.kind)) {
      return { redacted_fields: true };
    }
    const { kind } = intervention;
    const record: Fields = { kind };
    const exclusion = kind === 'opencode_snapshot_exclusion';
    if (typeof intervention.verified_at === 'string' && Number.isFinite(Date.parse(intervention.verified_at))) record.verified_at = intervention.verified_at;
    if (intervention.phase === 'during_execution' || (exclusion && ['active', 'before_execution'].includes(String(intervention.phase)))) {
      record.phase = intervention.phase;
    }
    const { path } = intervention;
    if (
      typeof path === 'string' &&
      path === path.trim() &&
      ((exclusion && path === 'workspace/.git/info/exclude') ||
        (kind === 'opencode_cache_cleanup_interrupt' && /^recovery\/snapshot-operation-[1-9]\d*\.json$/.test(path)) ||
        (kind === 'opencode_snapshot_index_repair' && /^recovery\/snapshot-index-repair-(?:[1-9]\d*|idle)(?:-[a-fA-F0-9]+)?\.json$/.test(path)))
    ) {
      record.path = path;
    }
    if (exclusion && intervention.pattern === '/tmp/hardcase-opencode/') record.pattern = intervention.pattern;
    if (typeof intervention.sha256 === 'string' && /^[a-f0-9]{64}$/i.test(intervention.sha256)) record.sha256 = intervention.sha256;
    if (typeof intervention.reason === 'string') record.reason = intervention.reason;
    for (const key of INTERVENTION_FLAGS) {
      if (typeof intervention[key] === 'boolean') record[key] = intervention[key];
    }
    if (Object.keys(intervention).some((key) => !Object.hasOwn(record, key))) record.redacted_fields = true;
    return record;
  });
}

/** The run's provenance with its sensitive audit lists replaced by their disclosed forms. */
export function disclosedProvenance(run: Run): Fields | null {
  const changes = disclosedChanges(run.queued_configuration_changes ?? run.provenance?.queued_configuration_changes);
  const interventions = disclosedInterventions(run.environment_interventions ?? run.provenance?.environment_interventions);
  if (!run.provenance && !changes.length && !interventions.length) return null;
  const provenance: Fields = { ...run.provenance };
  delete provenance.queued_configuration_changes;
  delete provenance.environment_interventions;
  if (changes.length) provenance.queued_configuration_changes = changes;
  if (interventions.length) provenance.environment_interventions = interventions;
  return provenance;
}
