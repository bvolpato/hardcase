import { describe, expect, test } from 'vitest';
import type { Artifact, Case, Check, Run } from '../api/types';
import { allArtifacts, caseHeroes, completedRuns, runHeroes } from './heroes';

const image = (path: string, extra: Partial<Artifact> = {}): Artifact => ({
  path,
  name: path.split('/').pop(),
  mime: path.endsWith('.svg') ? 'image/svg+xml' : 'image/png',
  url: `http://127.0.0.1:8421/artifacts/run/${path}`,
  ...extra,
});
const screenshot = (id: string, path = `evidence/${id}.png`, extra: Partial<Artifact> = {}) =>
  image(path, { id, url: `http://127.0.0.1:8421/evidence/run/${path}`, ...extra });
const run = (extra: Partial<Run> = {}): Run => ({ id: 'run', case_id: 'case', status: 'completed', artifacts: [], evidence: [], ...extra });
const item = (...rules: string[]): Case => ({ id: 'case', hero_images: rules });
const names = (entries: { artifact: Artifact }[]) => entries.map((entry) => entry.artifact.name);
const check = (id: string, extra: Partial<Check> = {}): Check => ({
  id,
  evidence_id: id,
  status: 'passed',
  source: 'app',
  checked_at: '2026-08-30T10:00:00Z',
  ...extra,
});

describe('runHeroes', () => {
  test('archived images remain visible when their case is absent from the current catalog', () => {
    expect(names(runHeroes(undefined, run({ artifacts: [image('saved.png')] })))).toEqual(['saved.png']);
  });
  test('candidate order, not manifest order, selects PNG before SVG and preserves preview indexes', () => {
    const record = run({
      artifacts: [{ path: 'readme.md', mime: 'text/markdown', url: '/readme' }, image('workspace/01_pelican.svg'), image('workspace/01_pelican.png')],
    });
    const heroes = runHeroes(item('01_pelican.png', '01_pelican.svg'), record);
    expect(names(heroes)).toEqual(['01_pelican.png', '01_pelican.svg']);
    expect(heroes.map((entry) => entry.index)).toEqual([2, 1]);
    for (const entry of heroes) expect(allArtifacts(record)[entry.index]).toBe(entry.artifact);
  });

  test('missing candidates fall through and an explicit empty list disables heroes', () => {
    const record = run({ artifacts: [image('workspace/01_pelican.svg')] });
    expect(names(runHeroes(item('missing.png', '01_pelican.svg'), record))).toEqual(['01_pelican.svg']);
    expect(names(runHeroes(item('missing.png'), record))).toEqual(['01_pelican.svg']);
    expect(runHeroes(item(), record)).toEqual([]);
    expect(runHeroes({ id: 'case', hero_images: '01_pelican.svg' } as unknown as Case, record)).toEqual([]);
  });

  test('literal screenshot IDs work with either evidence path convention', () => {
    const filename = '20260829T170411331423Z-f1e8285f3478fa53.png';
    for (const prefix of ['', 'evidence/']) {
      const record = run({ evidence: [screenshot('capture', prefix + filename)] });
      expect(names(runHeroes(item(filename), record))).toEqual([filename]);
    }
  });

  test('only images with URLs are candidates; HTML and misleading MIME types are excluded', () => {
    const record = run({
      artifacts: [image('fake.png', { mime: 'text/html' }), image('missing.png', { url: '' }), { path: 'page.html', mime: 'text/html', url: '/page.html' }, image('real.png')],
    });
    expect(names(runHeroes(item('*'), record))).toEqual(['real.png']);
  });

  test('paths, glob scopes and literal regex characters match only registered images', () => {
    const record = run({
      artifacts: [image('workspace/sub/picture(1).png'), image('workspace/cover.png')],
      evidence: [screenshot('qa', 'independent-qa/review/cover.png')],
    });
    expect(names(runHeroes(item('sub/picture(1).png'), record))).toEqual(['picture(1).png', 'cover.png', 'cover.png']);
    expect(names(runHeroes(item('evidence:independent-qa/*/cover.png'), record))).toEqual(['cover.png', 'picture(1).png', 'cover.png']);
    expect(runHeroes(item('artifact:**/cover.png'), record)[0]?.artifact).toBe(record.artifacts?.[1]);
    expect(names(runHeroes(item('picture[1].png'), record))).toEqual(['cover.png', 'picture(1).png', 'cover.png']);
  });

  test('repeated matching rules deduplicate images without losing the original preview index', () => {
    const photo = image('workspace/cover.png');
    const record = run({ artifacts: [photo], evidence: [photo, screenshot('other')] });
    const heroes = runHeroes(item('cover.png', '*.png', 'evidence:*.png'), record);
    expect(heroes.map((entry) => entry.index)).toEqual([0, 1]);
  });

  test('screenshot selectors join successful capture metadata, not opaque filenames', () => {
    const html = { path: 'workspace/customer report.html', mime: 'text/html', url: '/report' };
    const record = run({
      artifacts: [html],
      evidence: [screenshot('right'), screenshot('other')],
      validation: {
        browser_checks: [
          check('other', { source: 'artifact', url: 'http://127.0.0.1:8421/artifacts/another/workspace/customer%20report.html' }),
          check('right', { source: 'artifact', url: 'http://127.0.0.1:8421/artifacts/run/workspace/customer%20report.html' }),
        ],
      },
    });
    expect(names(runHeroes(item('screenshot:customer report.html'), record))).toEqual(['right.png', 'other.png']);
    expect(names(runHeroes(item('screenshot:customers.html'), record))).toEqual(['right.png', 'other.png']);
  });

  test('failed or unassociated newer captures do not replace a passed screenshot', () => {
    const record = run({
      evidence: [screenshot('good'), screenshot('failed'), screenshot('unknown')],
      validation: {
        browser_checks: [check('good'), check('failed', { status: 'failed', checked_at: '2026-08-30T12:00:00Z' }), check('missing', { checked_at: '2026-08-30T13:00:00Z' })],
      },
    });
    expect(names(runHeroes(item('screenshot:app'), record))).toEqual(['good.png', 'failed.png', 'unknown.png']);
    expect(names(runHeroes(item('failed.png'), record))).toEqual(['failed.png', 'good.png', 'unknown.png']);
  });

  test('screenshot selectors distinguish app, terminal, and artifact captures', () => {
    const record = run({
      evidence: [screenshot('app'), screenshot('terminal')],
      validation: { browser_checks: [check('app'), check('terminal', { source: 'terminal' })] },
    });
    expect(names(runHeroes(item('screenshot:terminal'), record))).toEqual(['terminal.png', 'app.png']);
    expect(names(runHeroes(item('screenshot:app'), record))).toEqual(['app.png', 'terminal.png']);
    expect(runHeroes(item('screenshot:*'), record)).toHaveLength(2);
  });

  test('artifact screenshot targets must reference a registered artifact in this run on loopback', () => {
    for (const url of [
      'https://example.com/artifacts/run/workspace/customers.html',
      'http://127.0.0.1:8421/artifacts/another/workspace/customers.html',
      'http://127.0.0.1:8421/artifacts/run/workspace/missing.html',
      'not a URL',
    ]) {
      const record = run({
        artifacts: [{ path: 'workspace/customers.html' }],
        evidence: [screenshot('image')],
        validation: { browser_checks: [check('image', { source: 'artifact', url })] },
      });
      // The selector rejects this URL, but the registered saved image remains a fallback.
      expect(names(runHeroes(item('screenshot:*'), record))).toEqual(['image.png']);
    }
  });

  test('scoped evidence globs support manual QA with no native capture checks', () => {
    const record = run({
      evidence: [
        screenshot('old', 'evidence/independent-qa/a/cover.png', { created_at: '2026-08-29T00:00:00Z' }),
        screenshot('new', 'independent-qa/b/cover.png', { created_at: '2026-08-30T00:00:00Z' }),
      ],
    });
    expect(runHeroes(item('evidence:independent-qa/*/cover.png'), record).map((entry) => entry.artifact.id)).toEqual(['new', 'old']);
  });

  test('omitted configuration uses a passed capture before loose image artifacts', () => {
    const record = run({ artifacts: [image('workspace/cover.png')], evidence: [screenshot('capture')], validation: { browser_checks: [check('capture')] } });
    expect(names(runHeroes({ id: 'case' }, record))).toEqual(['capture.png', 'cover.png']);
  });

  test('case preferences fall through to builder screenshots before unrelated artwork in any image format', () => {
    const record = run({ artifacts: [image('workspace/logo.svg'), image('workspace/validation/screenshots/initial.webp', { mime: 'image/webp' })] });
    expect(names(runHeroes(item('screenshot:app'), record))).toEqual(['initial.webp', 'logo.svg']);
    expect(runHeroes(item(), record)).toEqual([]);
  });

  test('a saved poster remains visible when a capture has partial or failed health checks', () => {
    for (const status of ['partial', 'failed']) {
      const record = run({ artifacts: [image('workspace/logo.svg')], evidence: [screenshot('poster')], validation: { browser_checks: [check('poster', { status })] } });
      const original = structuredClone(record);
      expect(names(runHeroes(item('screenshot:*'), record))).toEqual(['poster.png', 'logo.svg']);
      expect(record).toEqual(original);
    }
  });

  test('a partial offline preview does not hide an existing builder screenshot', () => {
    const record = run({
      artifacts: [image('workspace/evidence/original.png'), image('workspace/logo.svg')],
      evidence: [screenshot('partial')],
      validation: { browser_checks: [check('partial', { status: 'partial', scope: 'offline_initial_view_only' })] },
    });
    expect(names(runHeroes({ id: 'case' }, record))).toEqual(['original.png', 'partial.png', 'logo.svg']);
  });
});

describe('catalog heroes', () => {
  test('all completed attempts are ordered by finish time, independently of quality findings', () => {
    const records = [
      run({ id: 'submitted-later', created_at: '2026-08-30T09:00:00Z', finished_at: '2026-08-30T10:00:00Z' }),
      run({ id: 'finished-later', created_at: '2026-08-30T08:00:00Z', finished_at: '2026-08-30T11:00:00Z', validation: { status: 'failed' } }),
      run({ id: 'failed', status: 'failed', finished_at: '2026-08-30T12:00:00Z' }),
      run({ id: 'other', case_id: 'other' }),
    ];
    const before = [...records];
    expect(completedRuns(records, 'case').map((record) => record.id)).toEqual(['finished-later', 'submitted-later']);
    expect(records).toEqual(before);
  });

  test('catalog does not borrow an older image when the latest completed run has none', () => {
    const older = run({ id: 'older', finished_at: '2026-08-29T00:00:00Z', artifacts: [image('workspace/cover.png')] });
    const newest = run({ id: 'newest', finished_at: '2026-08-30T00:00:00Z' });
    const records = [newest, older, run({ id: 'bad', status: 'failed', artifacts: [image('cover.png')] }), run({ id: 'other', case_id: 'other', artifacts: [image('cover.png')] })];
    expect(caseHeroes(item('cover.png'), records)).toEqual([]);
    expect(runHeroes({ id: 'other', hero_images: ['cover.png'] }, older)).toEqual([]);
  });

  test('catalog candidates come only from the latest completed run and keep image fallback order', () => {
    const older = run({ id: 'older', finished_at: '2026-08-29T00:00:00Z', artifacts: [image('cover.png')] });
    const newest = run({ id: 'newest', finished_at: '2026-08-30T00:00:00Z', artifacts: [image('cover.svg'), image('cover.png')] });
    const failed = run({ id: 'failed', status: 'failed', finished_at: '2026-08-31T00:00:00Z', artifacts: [image('cover.png')] });
    const heroes = caseHeroes(item('cover.png', 'cover.svg'), [older, failed, newest]);
    expect(names(heroes)).toEqual(['cover.png', 'cover.svg']);
    expect(heroes.map((entry) => entry.index)).toEqual([1, 0]);
    expect(heroes.every((entry) => entry.run === newest)).toBe(true);
    expect(caseHeroes(item('cover.png'), [failed])).toEqual([]);
  });
});
