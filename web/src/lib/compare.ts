import type { Artifact, Case, ComparisonVideoSegment, Run, VideoMetric } from '../api/types';
import { estimateBand, formatEstimate } from './estimates';
import { compact, reportedNumber } from './format';
import { allArtifacts, runHeroes } from './heroes';
import { cellKey, representativeRun, runConfigKey, runRevision, runsByCell, usedConfigs, type ModelConfig } from './matrix';
import { runBudget } from './runs';
import { artifactKind, safeUrl } from './outputs';

const isReady = (run: Run) => run.status === 'completed' || allArtifacts(run).length > 0;

export function comparisonView(params: URLSearchParams): 'models' | 'attempts' | 'video' {
  const view = params.get('view');
  if (view === 'models' || view === 'attempts' || view === 'video') return view;
  // Older links identify an attempt comparison by its case or selected runs.
  return ['case', 'a', 'b', 'c'].some((key) => params.has(key)) ? 'attempts' : 'models';
}

/** 2 when both attempts used the same case revision, 1 when either is unknown, 0 when they differ. */
function revisionRank(left: Run, right: Run) {
  const a = runRevision(left);
  const b = runRevision(right);
  if (!a || !b) return 1;
  return a === b ? 2 : 0;
}

const comparable = (left: Run, right: Run) =>
  left.id !== right.id && left.case_id === right.case_id && runConfigKey(left) !== runConfigKey(right);

function bestPair(runs: Run[]): [string, string] | null {
  // Runs are newest first, so ties keep the newest pair.
  let best: [string, string] | null = null;
  let bestRank = -1;
  for (const [index, left] of runs.entries()) {
    for (const right of runs.slice(index + 1)) {
      if (!comparable(left, right)) continue;
      const rank = revisionRank(left, right);
      if (rank > bestRank) {
        best = [left.id, right.id];
        bestRank = rank;
      }
      if (rank === 2) return best;
    }
  }
  return best;
}

function companion(anchor: Run, runs: Run[]): string {
  const candidates = runs.filter((run) => comparable(anchor, run));
  const ready = candidates.filter(isReady);
  let best: Run | null = null;
  let bestRank = -1;
  for (const candidate of ready.length ? ready : candidates) {
    const rank = revisionRank(anchor, candidate);
    if (rank > bestRank) {
      best = candidate;
      bestRank = rank;
    }
  }
  return best?.id ?? '';
}

/**
 * Fills a missing side with a comparable attempt: the same case with a different model configuration,
 * preferably on the same case revision. A side the user cleared on purpose stays blank.
 */
export function compareSelection(runs: Run[], leftId: string, rightId: string, keepBlank: { left: boolean; right: boolean }): [string, string] {
  const left = runs.find((run) => run.id === leftId);
  const right = runs.find((run) => run.id === rightId);
  const keepLeft = keepBlank.left && !leftId;
  const keepRight = keepBlank.right && !rightId;
  if ((left || keepLeft) && (right || keepRight)) return [leftId, rightId];
  if (left) return [left.id, companion(left, runs)];
  if (right) return [companion(right, runs), right.id];
  const ready = runs.filter(isReady);
  const fallback = ready[0]?.id ?? runs[0]?.id ?? '';
  if (keepLeft) return ['', fallback];
  if (keepRight) return [fallback, ''];
  return bestPair(ready) ?? bestPair(runs) ?? [fallback, ''];
}

export function comparisonNotices(runs: Run[]): string[] {
  if (runs.length < 2) return [];
  const notices: string[] = [];
  if (new Set(runs.map((run) => run.id)).size < runs.length) notices.push('Multiple sides show the same run.');
  if (new Set(runs.map((run) => run.case_id)).size > 1) notices.push('These runs use different cases, so differences are not a controlled model comparison.');
  const revisions = runs.map(runRevision);
  if (new Set(revisions.filter(Boolean)).size > 1) notices.push('These attempts used different case revisions. Check the prompt snapshots first.');
  if (revisions.some((revision) => !revision)) notices.push('A prompt revision is unknown. Verify the saved prompts before comparing.');
  const budgets = runs.map(runBudget).filter((budget) => budget !== null);
  if (new Set(budgets).size > 1) notices.push('These attempts had different execution budgets.');
  return notices;
}

export interface ComparePreview {
  artifactIndex: number;
  origin: 'Independent QA' | 'Captured' | 'Artifact';
}

/** Images first, then pages and clips, each labelled by where the file came from. */
export function comparePreviews(run: Run, limit: number): ComparePreview[] {
  const evidence = new Set((run.evidence ?? []).map((artifact) => artifact.url || artifact.id || artifact.path));
  const priority = { image: 0, html: 1, pdf: 1, video: 2 } as Record<string, number>;
  return allArtifacts(run)
    .map((artifact, index) => {
      const captured = evidence.has(artifact.url || artifact.id || artifact.path);
      const independent =
        captured &&
        (/^independent(?:_|$)/.test(String(artifact.provenance?.source ?? '')) || /^evidence\/independent-qa\//.test(String(artifact.path ?? '')));
      const origin: ComparePreview['origin'] = independent ? 'Independent QA' : captured ? 'Captured' : 'Artifact';
      const rank = safeUrl(artifact.url) ? (priority[artifactKind(artifact)] ?? 3) : 3;
      return { artifactIndex: index, origin, rank };
    })
    .sort((left, right) => left.rank - right.rank || left.artifactIndex - right.artifactIndex)
    .slice(0, limit)
    .map(({ artifactIndex, origin }) => ({ artifactIndex, origin }));
}

export interface ModelSide {
  run?: Run;
  attempts: number;
}

/** One case with each model's representative attempt, chosen as in the results matrix. */
export interface ModelRow {
  item: Case;
  sides: [ModelSide, ModelSide, ...ModelSide[]];
}

export function modelRows(cases: Case[], runs: Run[], keys: readonly string[]): ModelRow[] {
  const [first, second, ...others] = keys;
  if (!first || !second) return [];
  const cells = runsByCell(runs);
  const side = (item: Case, key: string): ModelSide => {
    const attempts = cells.get(cellKey(item.id, key)) ?? [];
    return { run: representativeRun(attempts, item.revision), attempts: attempts.length };
  };
  return cases.map((item) => ({ item, sides: [side(item, first), side(item, second), ...others.map((key) => side(item, key))] }));
}

/** Keeps a chosen configuration that has runs and fills a missing side with the next one in display order. */
export function modelPair(configs: ModelConfig[], runs: Run[], left: string, right: string): [string, string] {
  const available = usedConfigs(configs, runs).map((config) => config.key);
  let a = available.includes(left) ? left : '';
  let b = available.includes(right) ? right : '';
  if (!a) a = available.find((key) => key !== b) ?? '';
  if (!b) b = available.find((key) => key !== a) ?? '';
  return [a, b];
}

const completed = (side: ModelSide) => side.run?.status === 'completed';

/** Cases that both models completed. Time and cost are compared on these, so they cover the same work. */
export const sharedRows = (rows: ModelRow[]) => rows.filter((row) => row.sides.every(completed));

export interface ModelTotals {
  completed: number;
  /** This model's runs on the shared cases. */
  shared: Run[];
  /** Total duration of the shared runs, or null when none reports one. */
  seconds: number | null;
}

export function modelTotals(rows: ModelRow[], index: 0 | 1): ModelTotals {
  const shared = sharedRows(rows).flatMap((row) => row.sides[index].run ?? []);
  const durations = shared.map((run) => run.duration_seconds).filter((value): value is number => typeof value === 'number');
  return {
    completed: rows.filter((row) => completed(row.sides[index])).length,
    shared,
    seconds: durations.length ? durations.reduce((sum, value) => sum + value, 0) : null,
  };
}

export const VIDEO_MODEL_PARAMS = ['m1', 'm2', 'm3', 'm4'] as const;

/** Keep valid selections in order. Fill only the two required positions. */
export function videoModels(available: ModelConfig[], params: URLSearchParams): ModelConfig[] {
  const remaining = new Map(available.map((config) => [config.key, config]));
  const slots = VIDEO_MODEL_PARAMS.map((param) => {
    const key = params.get(param) ?? '';
    const model = remaining.get(key);
    remaining.delete(key);
    return model;
  });
  const defaults = remaining.values();
  for (let i = 0; i < 2; i++) {
    slots[i] ??= defaults.next().value;
  }
  return slots.filter((config) => config !== undefined);
}

const VIDEO_FILE = /\.(mp4|webm|mov|m4v)$/i;
const STILL_FILE = /\.(png|jpe?g|webp|gif|svg)$/i;

export interface VideoMedia {
  kind: 'video' | 'recording' | 'pdf' | 'image';
  path: string;
}

/** The file a side falls back to: its own video, a browser recording, its own PDF, then its best still image. */
export function videoMedia(item: Case, run: Run | undefined): VideoMedia | null {
  if (!run) return null;
  const isClip = (artifact: Artifact) => VIDEO_FILE.test(artifact.path ?? '');
  const own = (run.artifacts ?? []).find((artifact) => isClip(artifact) && /^workspace\/[^/]+$/.test(artifact.path ?? ''));
  if (own?.path) return { kind: 'video', path: own.path };
  const recording = (run.evidence ?? []).filter(isClip).at(-1);
  if (recording?.path) return { kind: 'recording', path: recording.path };
  const pdf = (run.artifacts ?? []).find((artifact) => /^workspace\/[^/]+\.pdf$/i.test(artifact.path ?? ''));
  if (pdf?.path) return { kind: 'pdf', path: pdf.path };
  const still = runHeroes(item, run).find(({ artifact }) => STILL_FILE.test(artifact.path ?? ''));
  return still?.artifact.path ? { kind: 'image', path: still.artifact.path } : null;
}

/** These cases are about what happens on screen, so they can use the longer clip. */
export const showsAction = (item: Case) => Boolean(item.tags?.some((tag) => ['motion', 'game', 'typing'].includes(tag)));

/** Rough motion of one side, known before anything is recorded: 2 plays, 1 scrolls, 0 stays still. */
function expectedMotion(item: Case, media: VideoMedia | null): number {
  if (!media) return 0;
  if (media.kind === 'video' || showsAction(item)) return 2;
  return /\.svg$/i.test(media.path) ? 0 : 1;
}

/** The suggested order: the cases that should move most come first. Equal cases keep their catalog order. */
export function videoOrder(rows: ModelRow[]): ModelRow[] {
  const scores = new Map(
    rows.map((row) => [row, row.sides.reduce((total, { run }) => total + expectedMotion(row.item, videoMedia(row.item, run)), 0)]),
  );
  return [...rows].sort((left, right) => (scores.get(right) ?? 0) - (scores.get(left) ?? 0));
}

/** Rows in a saved order. A case that the order does not know yet goes last. */
export function inOrder(rows: ModelRow[], order: readonly string[]): ModelRow[] {
  const indexById = new Map(order.map((id, index) => [id, index]));
  return [...rows].sort((left, right) => (indexById.get(left.item.id) ?? order.length) - (indexById.get(right.item.id) ?? order.length));
}

export function moveItem<T>(items: readonly T[], from: number, to: number): T[] {
  const next = [...items];
  const [moved] = next.splice(from, 1);
  if (moved !== undefined) next.splice(to, 0, moved);
  return next;
}

/** Cases that use internal data stay out of a video until someone selects them. */
export const usesInternalData = (item: Case) => item.data_scope === 'internal' || Boolean(item.tags?.includes('internal-data'));

export function videoPrice(run: Run | undefined): string | null {
  if (!run) return null;
  const band = estimateBand(run);
  if (band.kind !== 'unknown') return `Est. ${formatEstimate(band)}`;
  const reported = reportedNumber(run.usage?.cost_usd);
  return reported === null ? null : `${formatEstimate({ kind: 'point', min: reported, max: reported, partial: false })} reported`;
}

function tokenCount(value?: number | null) {
  return value != null && Number.isSafeInteger(value) && value >= 0 ? value : null;
}

export function videoMetricText(run: Run | undefined, metric: VideoMetric): string | null {
  if (!run || metric === 'none') return null;
  if (metric === 'cost') return videoPrice(run);
  const input = tokenCount(run.usage?.input_tokens);
  const output = tokenCount(run.usage?.output_tokens);
  const total = tokenCount(run.usage?.total_tokens) ?? (input !== null && output !== null ? input + output : null);
  if (total === null) return 'Tokens unknown';
  const partial = run.usage?.coverage?.includes('partial');
  return `${compact(total)}${partial ? '+' : ''} ${total === 1 && !partial ? 'token' : 'tokens'}`;
}

export function videoSegments(rows: ModelRow[], selected: ReadonlySet<string>, metric: VideoMetric): ComparisonVideoSegment[] {
  return rows
    .filter((row) => selected.has(row.item.id))
    .map((row) => ({
      case_id: row.item.id,
      sides: row.sides.map(({ run }) => {
        const media = videoMedia(row.item, run);
        return media && run ? { run_id: run.id, path: media.path, price: metric === 'cost' ? videoPrice(run) : null } : { run_id: null, path: null, price: null };
      }),
    }))
    .filter((segment) => segment.sides.some((side) => side.run_id));
}
