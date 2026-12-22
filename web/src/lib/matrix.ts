import type { Profile, Run } from '../api/types';

// A model configuration is the exact (model, harness, effort) triple a run used.

export interface ModelConfig {
  key: string;
  model: string;
  harness: string;
  effort?: string;
  profile: Profile | null;
  latest: string;
}

export const configKey = (model?: string, harness?: string, effort?: string) =>
  JSON.stringify([model ?? '', harness ?? '', effort ?? '']);

export const runConfigKey = (run: Run) => configKey(run.model, run.harness, run.effort);

export const cellKey = (caseId: string, config: string) => `${caseId}|${config}`;

/** Saved profiles first, then configurations by most recent submission. */
export function modelConfigs(runs: Run[], profiles: Profile[]): ModelConfig[] {
  const saved = new Map(profiles.map((profile) => [configKey(profile.model, profile.harness, profile.effort), profile]));
  const groups = new Map<string, ModelConfig>();
  for (const run of runs) {
    const key = runConfigKey(run);
    if (!groups.has(key)) {
      groups.set(key, {
        key,
        model: run.model ?? 'Unknown model',
        harness: run.harness ?? 'unknown',
        effort: run.effort,
        profile: saved.get(key) ?? null,
        latest: run.created_at ?? '',
      });
    }
  }
  for (const [key, profile] of saved) {
    if (!groups.has(key)) {
      groups.set(key, { key, model: profile.model, harness: profile.harness, effort: profile.effort, profile, latest: '' });
    }
  }
  return [...groups.values()].sort(
    (left, right) =>
      Number(Boolean(right.profile)) - Number(Boolean(left.profile)) ||
      right.latest.localeCompare(left.latest) ||
      left.model.localeCompare(right.model),
  );
}

/** Configurations that at least one run used, in display order. A saved profile without runs is left out. */
export function usedConfigs(configs: ModelConfig[], runs: Run[]): ModelConfig[] {
  const used = new Set(runs.map(runConfigKey));
  return configs.filter((config) => used.has(config.key));
}

/** Runs are expected newest first, so each cell's list keeps that order. */
export function runsByCell(runs: Run[]): Map<string, Run[]> {
  const cells = new Map<string, Run[]>();
  for (const run of runs) {
    const key = cellKey(run.case_id, runConfigKey(run));
    const list = cells.get(key);
    if (list) list.push(run);
    else cells.set(key, [run]);
  }
  return cells;
}

export const runRevision = (run: Run): string =>
  run.case_revision ?? run.provenance?.case_revision ?? run.case_snapshot?.revision ?? '';

/** Prefer the current prompt revision, then a completed attempt within that revision. */
export function representativeRun(runs: Run[], caseRevision?: string): Run | undefined {
  const current = caseRevision ? runs.filter((run) => runRevision(run) === caseRevision) : [];
  const candidates = current.length ? current : runs;
  return candidates.find((run) => run.status === 'completed') ?? candidates[0];
}
