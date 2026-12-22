import type { Run } from '../api/types';
import { finiteNumber, money } from './format';

// Estimates come from editable prices; reported costs come from the harness. They are never added.

export interface EstimateBand {
  kind: 'point' | 'bounded' | 'unknown';
  min: number | null;
  max: number | null;
  partial: boolean;
}

const UNKNOWN: EstimateBand = { kind: 'unknown', min: null, max: null, partial: false };

export function estimateBand(run: Run): EstimateBand {
  const estimate = run.estimate ?? {};
  if (estimate.coverage === 'bounded') {
    const min = finiteNumber(estimate.estimated_usd_min);
    const max = finiteNumber(estimate.estimated_usd_max);
    return min !== null && max !== null && min >= 0 && max >= min
      ? { kind: 'bounded', min, max, partial: false }
      : UNKNOWN;
  }
  const point = finiteNumber(estimate.cost_usd) ?? finiteNumber(estimate.observed_cost_usd);
  if (point === null) return UNKNOWN;
  return { kind: 'point', min: point, max: point, partial: String(estimate.coverage ?? '').includes('partial') };
}

/** Compact form for tables and cells. A trailing + marks a partial (observed-tokens-only) estimate. */
export function formatEstimate(band: EstimateBand): string {
  if (band.kind === 'unknown') return 'Unknown';
  if (band.kind === 'bounded') return `${money(band.min)}–${money(band.max)}`;
  return `${money(band.min)}${band.partial ? '+' : ''}`;
}

export function estimateLabel(run: Run): string {
  const band = estimateBand(run);
  if (band.kind === 'bounded') return 'Estimated cost (range)';
  return band.partial ? 'Estimated cost (partial)' : 'Estimated cost';
}

export interface EstimateTotal {
  min: number | null;
  max: number | null;
  points: number;
  bounded: number;
  unknown: number;
  partial: number;
}

export function summarizeEstimates(runs: Run[]): EstimateTotal {
  const total: EstimateTotal = { min: null, max: null, points: 0, bounded: 0, unknown: 0, partial: 0 };
  for (const run of runs) {
    const band = estimateBand(run);
    if (band.kind === 'unknown') {
      total.unknown++;
      continue;
    }
    total.min = (total.min ?? 0) + (band.min ?? 0);
    total.max = (total.max ?? 0) + (band.max ?? 0);
    if (band.kind === 'bounded') total.bounded++;
    else total.points++;
    if (band.partial) total.partial++;
  }
  return total;
}

export function formatTotal(total: EstimateTotal): string {
  if (total.min === null) return 'Unknown';
  return total.bounded ? `${money(total.min)}–${money(total.max)}` : money(total.min);
}

export function coverageText(total: EstimateTotal): string {
  const parts = [`${total.points} point`, `${total.bounded} bounded`, `${total.unknown} unknown`];
  if (total.partial) parts.push(`${total.partial} partial`);
  return parts.join(' · ');
}

export const reportedCost = (run: Run) => finiteNumber(run.usage?.cost_usd);

/** Sum of harness-reported costs, and how many of the runs report one. */
export function reportedTotal(runs: Run[]): { sum: number; count: number } {
  const costs = runs.map(reportedCost).filter((cost): cost is number => cost !== null);
  return { sum: costs.reduce((total, cost) => total + cost, 0), count: costs.length };
}

export const formatReported = (total: { sum: number; count: number }) => (total.count ? money(total.sum) : 'Unknown');

export interface CacheStats {
  input: number;
  cached: number;
  covered: number;
  total: number;
  percentage: number | null;
}

/** Token-weighted cache hit over runs that report both input and cache-read counts. */
export function cacheStats(runs: Run[]): CacheStats {
  let input = 0;
  let cached = 0;
  let covered = 0;
  for (const run of runs) {
    const runInput = finiteNumber(run.usage?.input_tokens);
    const runCached = finiteNumber(run.usage?.cached_input_tokens);
    if (runInput === null || runCached === null) continue;
    input += runInput;
    cached += runCached;
    covered++;
  }
  return { input, cached, covered, total: runs.length, percentage: input > 0 ? (cached / input) * 100 : null };
}

export function totalTokens(run: Run): number | null {
  const total = finiteNumber(run.usage?.total_tokens);
  if (total !== null) return total;
  const input = finiteNumber(run.usage?.input_tokens);
  const output = finiteNumber(run.usage?.output_tokens);
  return input === null && output === null ? null : (input ?? 0) + (output ?? 0);
}
