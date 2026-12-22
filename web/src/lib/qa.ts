import type { Check, Run } from '../api/types';

// Content checks, Independent QA, and browser captures are separate evidence, not a quality score.

export type QaState = 'passed' | 'partial' | 'failed' | 'not_assessed';

export const isIndependentQa = (check: Check) =>
  typeof check.name === 'string' && /^Independent\b/i.test(check.name.trim());

export function qaCheckState(check: Check): QaState {
  const status = String(check.status ?? '').toLowerCase();
  if (status === 'passed' || status === 'partial' || status === 'failed') return status;
  if (!status && typeof check.passed === 'boolean') return check.passed ? 'passed' : 'failed';
  return 'not_assessed';
}

export interface QaSummary {
  status: QaState;
  checks: Check[];
  counts: Record<QaState, number>;
  scopes: string[];
}

export function qaSummary(run: Run): QaSummary {
  const checks = [...(run.validation?.checks ?? []), ...(run.validation?.browser_checks ?? [])].filter(isIndependentQa);
  const counts: Record<QaState, number> = { passed: 0, partial: 0, failed: 0, not_assessed: 0 };
  for (const check of checks) counts[qaCheckState(check)]++;
  let status: QaState = 'not_assessed';
  if (counts.failed) status = 'failed';
  else if (counts.partial || (counts.passed && counts.not_assessed)) status = 'partial';
  else if (checks.length && counts.passed === checks.length) status = 'passed';
  const scopes = [...new Set(checks.map((check) => check.scope?.trim() || 'Scope not recorded'))];
  return { status, checks, counts, scopes };
}

export const qaLabels: Record<QaState, string> = {
  passed: 'Scoped passed',
  partial: 'Scoped partial',
  failed: 'Scoped failed',
  not_assessed: 'Not assessed',
};

export type ContentState = 'passed' | 'failed' | 'partial' | 'missing' | 'unverified';

export function contentState(run: Run): ContentState {
  const status = String(run.validation?.status ?? 'unverified').toLowerCase();
  if (status === 'validated') return 'passed';
  return ['passed', 'failed', 'partial', 'missing'].includes(status) ? (status as ContentState) : 'unverified';
}

export const contentLabels: Record<ContentState, string> = {
  passed: 'Passed',
  failed: 'Failed',
  partial: 'Partial',
  missing: 'Missing',
  unverified: 'Not checked',
};

export const contentChecks = (run: Run) => (run.validation?.checks ?? []).filter((check) => !isIndependentQa(check));
export const browserChecks = (run: Run) =>
  (run.validation?.browser_checks ?? []).filter((check) => !isIndependentQa(check));

export const checkPassed = (check: Check) =>
  check.passed === true || ['passed', 'success', 'validated'].includes(String(check.status));
