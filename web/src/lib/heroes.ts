import type { Artifact, Case, Check, Run } from '../api/types';

// Case frontmatter sets image priority. Other saved images remain available as fallbacks.
// Candidates never borrow another run's images.

export interface HeroCandidate {
  run: Run;
  artifact: Artifact;
  /** Index into allArtifacts(run), used to open the same file in the preview dialog. */
  index: number;
}

const IMAGE_EXTENSION = /\.(png|jpe?g|webp|gif|avif|svg)$/i;
const DEFAULT_RULES = ['screenshot:*'];
const artifactKey = (artifact: Artifact) => artifact.url || artifact.id || artifact.path;
const normalize = (value: string | undefined) =>
  typeof value === 'string' ? value.replace(/\\/g, '/').replace(/^\.\//, '') : '';
const timestamp = (value: string | null | undefined) => {
  const parsed = value ? Date.parse(value) : Number.NaN;
  return Number.isFinite(parsed) ? parsed : 0;
};

export function allArtifacts(run: Run): Artifact[] {
  const seen = new Set<string>();
  return [...(run.artifacts ?? []), ...(run.evidence ?? [])].filter((artifact) => {
    const key = artifact && artifactKey(artifact);
    if (!key || seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

export function isImage(artifact: Artifact): boolean {
  const mime = String(artifact.mime ?? artifact.mime_type ?? '').toLowerCase();
  // An explicitly non-image MIME must never be embedded as an image by its suffix alone.
  if (mime && mime !== 'application/octet-stream') return mime.startsWith('image/');
  return IMAGE_EXTENSION.test(artifact.path ?? artifact.name ?? '') || ['image', 'screenshot'].includes(String(artifact.kind));
}

const globCache = new Map<string, RegExp>();

function glob(pattern: string): RegExp {
  const cached = globCache.get(pattern);
  if (cached) return cached;
  let source = '^';
  for (let index = 0; index < pattern.length; index++) {
    const character = pattern[index];
    if (character === '*' && pattern[index + 1] === '*') {
      index++;
      if (pattern[index + 1] === '/') {
        index++;
        source += '(?:.*/)?';
      } else source += '.*';
    } else if (character === '*') source += '[^/]*';
    else if (character === '?') source += '[^/]';
    else source += String(character).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  }
  const regex = new RegExp(`${source}$`);
  if (globCache.size > 512) globCache.clear();
  globCache.set(pattern, regex);
  return regex;
}

function matches(pattern: string, artifact: Pick<Artifact, 'path' | 'name'>): boolean {
  if (!pattern || pattern.length > 2048) return false;
  const test = glob(normalize(pattern));
  const paths = [normalize(artifact.path), normalize(artifact.name)].filter(Boolean);
  return paths.some(
    (path) =>
      test.test(path) ||
      test.test(path.replace(/^(?:artifacts|evidence|workspace)\//, '')) ||
      (!pattern.includes('/') && test.test(path.split('/').pop() ?? '')),
  );
}

export function completedRuns(runs: Run[], caseId?: string): Run[] {
  const ranked = runs
    .filter((run) => run.status === 'completed' && (!caseId || run.case_id === caseId))
    .map((run) => {
      const started = timestamp(run.started_at);
      const created = timestamp(run.created_at);
      const primary = timestamp(run.finished_at) || started || created;
      return { run, primary, started, created };
    });
  ranked.sort(
    (left, right) =>
      right.primary - left.primary ||
      right.started - left.started ||
      right.created - left.created ||
      String(right.run.id).localeCompare(String(left.run.id)),
  );
  return ranked.map((entry) => entry.run);
}

/** The archived artifact a passed browser capture inspected, if it was one of this run's artifacts. */
function captureTarget(check: Check, run: Run): string {
  if (check.source !== 'artifact' || typeof check.url !== 'string') return '';
  try {
    const url = new URL(check.url);
    if (!['http:', 'https:'].includes(url.protocol) || !['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname)) return '';
    const parts = url.pathname.split('/').filter(Boolean).map(decodeURIComponent);
    if (parts[0] !== 'artifacts' || parts[1] !== run.id) return '';
    const path = parts.slice(2).join('/');
    return (run.artifacts ?? []).some((artifact) => normalize(artifact.path) === path) ? path : '';
  } catch {
    return '';
  }
}

const heroCache = new WeakMap<Run, Map<string, HeroCandidate[]>>();

export function runHeroes(item: Case | undefined, run: Run): HeroCandidate[] {
  if (item?.id && item.id !== run.case_id) return [];
  const configured = Boolean(item && Object.hasOwn(item, 'hero_images'));
  const cacheKey = `${item?.id ?? ''}|${configured ? JSON.stringify(item?.hero_images ?? null) : '*'}`;
  const perRun = heroCache.get(run);
  const cached = perRun?.get(cacheKey);
  if (cached) return cached;
  item ??= { id: run.case_id };
  const evidenceKeys = new Set((run.evidence ?? []).map(artifactKey));
  const images = allArtifacts(run)
    .map((artifact, index) => ({ artifact, index, evidence: evidenceKeys.has(artifactKey(artifact)) }))
    .filter((entry) => isImage(entry.artifact) && typeof entry.artifact.url === 'string' && entry.artifact.url.trim());
  const rules = configured ? (Array.isArray(item.hero_images) ? item.hero_images : []) : DEFAULT_RULES;
  if (configured && !rules.length) {
    const empty: HeroCandidate[] = [];
    if (perRun) perRun.set(cacheKey, empty);
    else heroCache.set(run, new Map([[cacheKey, empty]]));
    return empty;
  }
  const result: HeroCandidate[] = [];
  const seen = new Set<string | undefined>();
  const add = (entry: (typeof images)[number]) => {
    const key = artifactKey(entry.artifact);
    if (seen.has(key)) return;
    seen.add(key);
    result.push({ run, artifact: entry.artifact, index: entry.index });
  };
  for (const rule of rules) {
    if (typeof rule !== 'string' || !rule.trim() || rule.length > 2048) continue;
    const candidate = rule.trim();
    if (candidate.startsWith('screenshot:')) {
      const target = candidate.slice('screenshot:'.length);
      const checks = (run.validation?.browser_checks ?? [])
        .filter((check) => check.status === 'passed' && (check.evidence_id || check.id))
        .sort((left, right) => timestamp(right.checked_at) - timestamp(left.checked_at));
      for (const check of checks) {
        const matched =
          target === '*'
            ? ['app', 'terminal'].includes(String(check.source)) || Boolean(captureTarget(check, run))
            : ['app', 'terminal'].includes(target)
              ? check.source === target
              : matches(target, { path: captureTarget(check, run) });
        if (!matched) continue;
        const entry = images.find((image) => image.evidence && image.artifact.id === (check.evidence_id || check.id));
        if (entry) add(entry);
      }
      continue;
    }
    const scope = candidate.startsWith('artifact:') ? 'artifact' : candidate.startsWith('evidence:') ? 'evidence' : '';
    const pattern = scope ? candidate.slice(scope.length + 1) : candidate;
    const selected = images.filter((entry) => (!scope || (scope === 'evidence') === entry.evidence) && matches(pattern, entry.artifact));
    // A scoped evidence glob chooses the newest saved capture without guessing its random ID.
    if (scope === 'evidence') selected.sort((left, right) => timestamp(right.artifact.created_at) - timestamp(left.artifact.created_at));
    selected.forEach(add);
  }
  // Health failures can still leave a useful screenshot. Showing saved output does not change
  // the run status or its checks. Prefer captures and validation screenshots over loose assets.
  const captures = new Set(
    (run.validation?.browser_checks ?? []).map((check) => check.evidence_id || check.id).filter(Boolean),
  );
  const partialPreviews = new Set(
    (run.validation?.browser_checks ?? [])
      .filter((check) => check.scope === 'offline_initial_view_only' && check.status !== 'passed')
      .map((check) => check.evidence_id || check.id)
      .filter(Boolean),
  );
  const rank = (entry: (typeof images)[number]) =>
    entry.evidence && captures.has(entry.artifact.id) && !partialPreviews.has(entry.artifact.id) ? 0
      : !partialPreviews.has(entry.artifact.id) && (
        /(?:^|\/)(?:screenshots?|captures?)(?:\/|[-_.])/i.test(normalize(entry.artifact.path)) ||
        (!entry.evidence && partialPreviews.size > 0 && /(?:^|\/)evidence(?:\/|[-_.])/i.test(normalize(entry.artifact.path)))
      ) ? 1
        : entry.evidence && partialPreviews.has(entry.artifact.id) ? 2
          : entry.evidence ? 3 : 4;
  [...images]
    .sort((left, right) => rank(left) - rank(right) || timestamp(right.artifact.created_at) - timestamp(left.artifact.created_at))
    .forEach(add);
  if (perRun) perRun.set(cacheKey, result);
  else heroCache.set(run, new Map([[cacheKey, result]]));
  return result;
}

export function caseHeroes(item: Case, runs: Run[]): HeroCandidate[] {
  const latest = completedRuns(runs, item.id)[0];
  return latest ? runHeroes(item, latest) : [];
}
