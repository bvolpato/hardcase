import type { Run } from '../api/types';
import { cacheStats, reportedCost, summarizeEstimates, type CacheStats, type EstimateTotal } from './estimates';
import { finiteNumber } from './format';

export interface CostGroup {
  key: string;
  caseId: string;
  model: string;
  harness: string;
  effort?: string;
  runs: Run[];
  reported: number;
  reportedCount: number;
  unknownBasis: number;
  input: number | null;
  output: number | null;
  cache: CacheStats;
  estimate: EstimateTotal;
}

/** Groups runs by harness, model, and effort, optionally per case. Most expensive first. */
export function costGroups(runs: Run[], byCase = false): CostGroup[] {
  const groups = new Map<string, Omit<CostGroup, 'cache' | 'estimate'>>();
  for (const run of runs) {
    const key = JSON.stringify([...(byCase ? [run.case_id] : []), run.harness ?? '', run.model ?? '', run.effort ?? '']);
    let group = groups.get(key);
    if (!group) {
      group = {
        key,
        caseId: run.case_id,
        model: run.model ?? 'Unknown model',
        harness: run.harness ?? 'Unknown harness',
        effort: run.effort,
        runs: [],
        reported: 0,
        reportedCount: 0,
        unknownBasis: 0,
        input: null,
        output: null,
      };
      groups.set(key, group);
    }
    group.runs.push(run);
    const cost = reportedCost(run);
    if (cost !== null) {
      group.reported += cost;
      group.reportedCount++;
      if (!run.usage?.cost_basis || run.usage.cost_basis === 'unknown') group.unknownBasis++;
    }
    const input = finiteNumber(run.usage?.input_tokens);
    if (input !== null) group.input = (group.input ?? 0) + input;
    const output = finiteNumber(run.usage?.output_tokens);
    if (output !== null) group.output = (group.output ?? 0) + output;
  }
  return [...groups.values()]
    .map((group) => ({ ...group, cache: cacheStats(group.runs), estimate: summarizeEstimates(group.runs) }))
    .sort(
      (left, right) =>
        (right.estimate.max ?? -1) - (left.estimate.max ?? -1) || right.reported - left.reported || right.runs.length - left.runs.length,
    );
}
