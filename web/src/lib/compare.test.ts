import { describe, expect, test } from 'vitest';
import type { Run } from '../api/types';
import { compareSelection, comparisonNotices, comparisonView, inOrder, modelPair, modelRows, modelTotals, moveItem, usesInternalData, videoMedia, videoMetricText, videoModels, videoOrder, videoSegments, type ModelRow } from './compare';
import { configKey, modelConfigs, representativeRun } from './matrix';

const run = (id: string, model: string, revision: string, extra: Partial<Run> = {}): Run => ({
  id, model, case_id: 'resume', case_revision: revision, harness: 'codex', effort: 'high', status: 'completed', ...extra,
});

test.each([
  ['', 'models'],
  ['m1=alpha&m2=beta', 'models'],
  ['case=lamp', 'attempts'],
  ['a=first', 'attempts'],
  ['b=second', 'attempts'],
  ['c=auto', 'attempts'],
  ['view=models&case=lamp&a=first', 'models'],
  ['view=attempts&m1=alpha&m2=beta', 'attempts'],
  ['view=video&m1=alpha&m2=beta', 'video'],
])('opens the intended comparison for "?%s"', (query, view) => {
  expect(comparisonView(new URLSearchParams(query))).toBe(view);
});

describe('versioned comparisons', () => {
  test('uses top-level saved revisions to select a matching model attempt', () => {
    const runs = [run('a', 'a', 'new'), run('b-old', 'b', 'old'), run('b-new', 'b', 'new')];
    expect(compareSelection(runs, 'a', '', { left: false, right: false })).toEqual(['a', 'b-new']);
  });

  test('selects a third distinct configuration on the same prompt revision', () => {
    const runs = [run('a', 'a', 'new'), run('b', 'b', 'new'), run('c-old', 'c', 'old'), run('c', 'c', 'new')];
    expect(compareSelection(runs.filter((run) => run.id !== 'b'), 'a', '', { left: false, right: false })).toEqual(['a', 'c']);
  });

  test('flags mismatched revisions and budgets across three attempts', () => {
    const runs = [run('a', 'a', 'new', { settings: { timeout_seconds: 60 } }), run('b', 'b', 'new', { settings: { timeout_seconds: 60 } }), run('c', 'c', 'old', { settings: { timeout_seconds: 120 } })];
    expect(comparisonNotices(runs)).toEqual([
      'These attempts used different case revisions. Check the prompt snapshots first.',
      'These attempts had different execution budgets.',
    ]);
    expect(comparisonNotices(runs.slice(0, 2))).toEqual([]);
  });

  test('current-revision failure takes precedence over an older completed result', () => {
    const failed = run('current', 'a', 'new', { status: 'failed' });
    const old = run('old', 'a', 'old');
    expect(representativeRun([failed, old], 'new')).toBe(failed);
    expect(representativeRun([old], 'new')).toBe(old);
  });
});

describe('model comparison', () => {
  const key = (model: string) => configKey(model, 'codex', 'high');
  const at = (id: string, model: string, caseId: string, extra: Partial<Run> = {}): Run => ({
    ...run(id, model, 'new', extra), case_id: caseId, created_at: id,
  });
  // Newest first, as the overview delivers them.
  const runs = [
    at('5', 'c', 'pelican', { duration_seconds: 9 }),
    at('4', 'b', 'lamp', { status: 'failed', duration_seconds: 50 }),
    at('3', 'b', 'pelican', { status: 'failed' }),
    at('2', 'b', 'pelican', { duration_seconds: 30 }),
    at('1', 'a', 'pelican', { duration_seconds: 10 }),
    at('0', 'a', 'lamp', { duration_seconds: 20 }),
  ];
  const cases = [{ id: 'pelican', revision: 'new' }, { id: 'lamp', revision: 'new' }, { id: 'rocket' }];

  test('pairs the two most recent models and keeps a chosen side', () => {
    const configs = modelConfigs(runs, [{ id: 'unused', name: 'Unused', model: 'z', harness: 'codex', effort: 'high' }]);
    expect(modelPair(configs, runs, '', '')).toEqual([key('c'), key('b')]);
    expect(modelPair(configs, runs, key('a'), '')).toEqual([key('a'), key('c')]);
    expect(modelPair(configs, runs, '', key('c'))).toEqual([key('b'), key('c')]);
    // A saved profile without runs, or an unknown key, is not a side to compare.
    expect(modelPair(configs, runs, key('z'), 'gone')).toEqual([key('c'), key('b')]);
  });

  test('shows the completed attempt per case and totals only the cases both completed', () => {
    const rows = modelRows(cases, runs, [key('a'), key('b')]);
    expect(rows.map((row) => row.sides.map((side) => [side.run?.id, side.attempts]))).toEqual([
      [['1', 1], ['2', 2]],
      [['0', 1], ['4', 1]],
      [[undefined, 0], [undefined, 0]],
    ]);
    const [left, right] = [modelTotals(rows, 0), modelTotals(rows, 1)];
    expect([left.completed, right.completed]).toEqual([2, 1]);
    // Lamp is left out of both totals because model b did not complete it.
    expect([left.seconds, right.seconds]).toEqual([10, 30]);
    expect(left.shared.map((item) => item.id)).toEqual(['1']);
  });
});

describe('comparison videos', () => {
  const lamp = { id: 'lamp', hero_images: ['*.png'] };
  const png = { path: 'workspace/lamp.png', name: 'lamp.png', url: 'http://x/lamp.png', mime: 'image/png', kind: 'image' };
  const clip = { path: 'evidence/take.webm', name: 'take.webm', url: 'http://x/take.webm', mime: 'video/webm', kind: 'video' };
  const film = { path: 'workspace/film.mp4', name: 'film.mp4', url: 'http://x/film.mp4', mime: 'video/mp4', kind: 'video' };
  const qaClip = { path: 'workspace/qa/check.mp4', name: 'check.mp4', url: 'http://x/check.mp4', mime: 'video/mp4', kind: 'video' };
  const svg = { path: 'workspace/lamp.svg', name: 'lamp.svg', url: 'http://x/lamp.svg', mime: 'image/svg+xml', kind: 'image' };
  const bitmap = { path: 'workspace/lamp.bmp', name: 'lamp.bmp', url: 'http://x/lamp.bmp', mime: 'image/bmp', kind: 'image' };

  test('prefers the model video, then a recording, then a still image', () => {
    const output = (extra: Partial<Run>) => run('a', 'a', 'r', { case_id: 'lamp', ...extra });
    expect(videoMedia(lamp, output({ artifacts: [png, film], evidence: [clip] }))).toEqual({ kind: 'video', path: film.path });
    expect(videoMedia(lamp, output({ artifacts: [png, qaClip], evidence: [clip] }))).toEqual({ kind: 'recording', path: clip.path });
    expect(videoMedia(lamp, output({ artifacts: [png, qaClip] }))).toEqual({ kind: 'image', path: png.path });
  });

  test('does not offer an image that the renderer cannot decode', () => {
    const output = (artifact: typeof svg) => run('a', 'a', 'r', { case_id: 'lamp', artifacts: [artifact] });
    expect(videoMedia({ id: 'lamp', hero_images: ['*.svg'] }, output(svg))).toEqual({ kind: 'image', path: svg.path });
    expect(videoMedia({ id: 'lamp', hero_images: ['*.bmp'] }, output(bitmap))).toBeNull();
  });

  test('builds segments for selected cases and omits prices on request', () => {
    const priced = { ...run('a', 'a', 'r', { case_id: 'lamp', artifacts: [png] }), estimate: { cost_usd: 13.1 } };
    const rows = [
      { item: lamp, sides: [{ run: priced, attempts: 1 }, { attempts: 0 }] },
      { item: { id: 'empty' }, sides: [{ attempts: 0 }, { attempts: 0 }] },
    ] as ModelRow[];
    const blank = { run_id: null, path: null, price: null };
    expect(videoSegments(rows, new Set(['lamp', 'empty']), 'cost')).toEqual([
      { case_id: 'lamp', sides: [{ run_id: 'a', path: png.path, price: 'Est. $13.10' }, blank] },
    ]);
    expect(videoSegments(rows, new Set(['lamp']), 'none')[0]?.sides[0]?.price).toBeNull();
    expect(videoSegments(rows, new Set(), 'cost')).toEqual([]);
  });

  test('keeps distinct configurations and preserves a missing output between two images', () => {
    const runs = ['a', 'b', 'c', 'd'].map((model) => run(model, model, 'r', {
      case_id: 'lamp', artifacts: model === 'b' ? [] : [png], estimate: { cost_usd: 3 },
    }));
    const available = modelConfigs(runs, []);
    const keys = (params: Record<string, string>) => videoModels(available, new URLSearchParams(params)).map((model) => model.key);
    const [a, b, c, d] = available.map((model) => model.key) as [string, string, string, string];
    expect(keys({})).toEqual([a, b]);
    expect(keys({ m1: 'gone', m2: a, m3: a, m4: c })).toEqual([b, a, c]);
    expect(keys({ m1: d, m2: b, m3: c, m4: a })).toEqual([d, b, c, a]);
    const rows = modelRows([lamp], runs, [c, b, a]);
    const sides = videoSegments(rows, new Set(['lamp']), 'tokens')[0]?.sides;
    expect(sides?.map((side) => side.run_id)).toEqual(['c', null, 'a']);
    expect(sides?.every((side) => side.price === null)).toBe(true);
  });

  test('shows token totals without double counting cached input or reasoning', () => {
    const text = (usage: Run['usage']) => videoMetricText(run('a', 'a', 'r', { usage }), 'tokens');
    expect(text({ total_tokens: 10000, input_tokens: 1, output_tokens: 2 })).toBe('10K tokens');
    expect(text({ total_tokens: 899_999 })).toBe('900K tokens');
    expect(text({ total_tokens: 999_950 })).toBe('1M tokens');
    expect(text({ total_tokens: 8_610_000 })).toBe('8.6M tokens');
    expect(text({ total_tokens: 9_350_000, coverage: 'partial' })).toBe('9.4M+ tokens');
    expect(text({ input_tokens: 100, cached_input_tokens: 50, output_tokens: 60, reasoning_tokens: 10 })).toBe('160 tokens');
    expect(text({ total_tokens: 0 })).toBe('0 tokens');
    expect(text({ input_tokens: 20 })).toBe('Tokens unknown');
    expect(text({ total_tokens: 80, coverage: 'partial' })).toBe('80+ tokens');
    expect(videoMetricText(undefined, 'tokens')).toBeNull();
  });

  test('suggests moving cases first and keeps the chosen order in the request', () => {
    const output = (case_id: string, artifacts: (typeof png)[]) => ({ run: run(case_id, 'a', 'r', { case_id, artifacts }), attempts: 1 });
    const row = (id: string, artifact: typeof png, tags: string[] = []) => ({ item: { id, tags }, sides: [output(id, [artifact]), output(id, [artifact])] });
    const drawing = row('drawing', { ...svg, url: 'http://x/a.svg' });
    const page = row('page', png);
    const game = row('game', png, ['game']);
    const ownVideo = row('film', film);
    const rows = [drawing, page, game, ownVideo] as unknown as ModelRow[];
    const suggested = videoOrder(rows).map((entry) => entry.item.id);
    expect(suggested).toEqual(['game', 'film', 'page', 'drawing']);
    const chosen = moveItem(suggested, 3, 0);
    expect(chosen).toEqual(['drawing', 'game', 'film', 'page']);
    expect(videoSegments(inOrder(rows, chosen), new Set(suggested), 'none').map((segment) => segment.case_id)).toEqual(chosen);
    expect(inOrder(rows, ['film']).map((entry) => entry.item.id)[0]).toBe('film');
  });

  test('keeps internal data out of the default selection', () => {
    expect(usesInternalData({ id: 'private-case', data_scope: 'internal' })).toBe(true);
    expect(usesInternalData({ id: 'private-case', tags: ['internal-data'] })).toBe(true);
    expect(usesInternalData({ id: 'lamp', data_scope: 'public', tags: ['toy'] })).toBe(false);
  });
});
