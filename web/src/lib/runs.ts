import type { Case, Run } from '../api/types';
import { reportedNumber } from './format';

/** Recorded duration, or live wall time for a run that has started but not finished. */
export const elapsedSeconds = (run: Run, now = Date.now()) =>
  run.duration_seconds ?? (run.started_at && !run.finished_at ? Math.max(0, (now - Date.parse(run.started_at)) / 1000) : null);

export const runBudget = (run: Run) => reportedNumber(run.settings?.timeout_seconds ?? run.case_snapshot?.timeout_seconds);

export const runTitle = (run: Run, cases?: Case[]) =>
  run.case_title || cases?.find((item) => item.id === run.case_id)?.title || run.case_id || 'Untitled case';

export function runPrompt(run: Run): string | null {
  const snapshot = run.prompt_snapshot;
  if (typeof snapshot === 'string') return snapshot;
  const fromProvenance = run.provenance?.prompt;
  return snapshot?.prompt ?? run.prompt ?? (typeof fromProvenance === 'string' ? fromProvenance : null);
}

export const checkCount = (run: Run) => (run.validation?.checks?.length ?? 0) + (run.validation?.browser_checks?.length ?? 0);

/** Finished without completing. These attempts are the ones worth recording a retry for. */
export const UNSUCCESSFUL_STATUSES: ReadonlySet<string> = new Set(['failed', 'timed_out', 'cancelled', 'interrupted']);

export const RUN_STATUSES = ['queued', 'running', 'completed', 'failed', 'timed_out', 'cancelled', 'interrupted'] as const;
