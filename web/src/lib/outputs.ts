import type { Artifact, Launch, PresentationKind, Run } from '../api/types';
import { allArtifacts } from './heroes';

export type ArtifactKind = 'image' | 'video' | 'html' | 'pdf' | 'text' | 'file';

/** Loopback or same-origin http(s) URLs only; anything else is not rendered. */
export function safeUrl(value: string | undefined): string {
  if (!value) return '';
  try {
    const url = new URL(value, window.location.origin);
    if (!['http:', 'https:'].includes(url.protocol)) return '';
    if (url.origin !== window.location.origin && !['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname)) return '';
    return url.href;
  } catch {
    return '';
  }
}

export function artifactKind(artifact: Artifact): ArtifactKind {
  const type = String(artifact.mime ?? artifact.mime_type ?? '').toLowerCase();
  const name = String(artifact.path ?? artifact.name ?? '').toLowerCase();
  if (type.split(';')[0]?.trim() === 'application/pdf' || name.endsWith('.pdf')) return 'pdf';
  if (type.startsWith('image/') || /\.(png|jpe?g|webp|gif|avif|svg)$/.test(name)) return 'image';
  if (type.startsWith('video/') || /\.(mp4|webm|mov|m4v)$/.test(name)) return 'video';
  if (type.includes('html') || /\.html?$/.test(name)) return 'html';
  if (type.startsWith('text/') || /\.(txt|md|json|log|csv|py|js|ts|tsx|jsx|css|yaml|yml|sh|toml|xml)$/.test(name)) return 'text';
  if (artifact.kind === 'screenshot') return 'image';
  return (['image', 'video', 'html', 'pdf', 'text'] as const).find((kind) => kind === artifact.kind) ?? 'file';
}

export const artifactName = (artifact: Artifact, index = 0) =>
  artifact.name || String(artifact.path ?? '').split('/').pop() || `Artifact ${index + 1}`;

export function outputTargetKind(artifact: Artifact | null | undefined): 'page' | 'image' | null {
  if (!artifact) return null;
  const mime = String(artifact.mime ?? artifact.mime_type ?? '').toLowerCase();
  if (mime && mime !== 'application/octet-stream') {
    if (mime.startsWith('image/')) return 'image';
    return ['text/html', 'application/xhtml+xml'].includes(mime.split(';')[0] ?? '') ? 'page' : null;
  }
  if (artifact.kind === 'image' || artifact.kind === 'screenshot') return 'image';
  return artifact.kind === 'html' ? 'page' : null;
}

export const isActive = (run: Run) => run.status === 'queued' || run.status === 'running';

export interface OutputPresentation {
  kind: PresentationKind;
  source: string;
  reason: string;
  warnings: string[];
  /** The saved artifact the output opens, only when it is one of this run's registered files. */
  target: Artifact | null;
  launch: Launch | null;
  canStart: boolean;
  canCapture: boolean;
  canRecordVideo: boolean;
}

const PRESENTATION_KINDS: readonly PresentationKind[] = ['page', 'image', 'web', 'terminal', 'unavailable', 'pending'];
const NUL = String.fromCharCode(0);

function launchConfig(value: Launch | null | undefined): Launch | null {
  if (!value || !Array.isArray(value.command) || !value.command.length) return null;
  if (value.command.some((arg) => typeof arg !== 'string' || !arg.trim() || arg.includes(NUL))) return null;
  if (value.kind && !['web', 'terminal'].includes(value.kind)) return null;
  return { ...value, kind: value.kind ?? 'web' };
}

/** The server's output resolution with every capability re-checked against the run's own records. */
export function outputPresentation(run: Run): OutputPresentation {
  const raw = run.presentation;
  if (!raw || !PRESENTATION_KINDS.includes(raw.kind)) {
    return {
      kind: isActive(run) ? 'pending' : 'unavailable',
      source: '',
      reason: isActive(run) ? 'The harness is still working. Output appears when it finishes.' : 'The server did not report an output resolution for this run.',
      warnings: [],
      target: null,
      launch: null,
      canStart: false,
      canCapture: false,
      canRecordVideo: false,
    };
  }
  const targetUrl = safeUrl(raw.target?.url);
  const target = targetUrl
    ? (allArtifacts(run).find((artifact) => safeUrl(artifact.url) === targetUrl && (!raw.target?.id || artifact.id === raw.target.id)) ?? null)
    : null;
  const launch = launchConfig(raw.launch);
  const canCapture = !['unavailable', 'pending'].includes(raw.kind) && raw.can_capture === true;
  return {
    kind: raw.kind,
    source: raw.source ?? 'Server output resolution',
    reason: raw.reason ?? '',
    warnings: [...new Set((raw.warnings ?? []).map((warning) => warning.trim()).filter(Boolean))],
    target,
    launch,
    canStart: raw.kind === 'web' && raw.can_start === true && launch?.kind === 'web',
    canCapture,
    canRecordVideo: ['page', 'web'].includes(raw.kind) && raw.can_record_video === true && canCapture,
  };
}

export interface IndexedArtifact {
  artifact: Artifact;
  index: number;
}

/** Saved video clips, newest first, keeping their preview indexes. */
export function runClips(run: Run): IndexedArtifact[] {
  return allArtifacts(run)
    .map((artifact, index) => ({ artifact, index }))
    .filter(({ artifact }) => artifactKind(artifact) === 'video' && safeUrl(artifact.url))
    .sort(
      (left, right) =>
        (Date.parse(right.artifact.created_at ?? '') || 0) - (Date.parse(left.artifact.created_at ?? '') || 0) ||
        right.index - left.index,
    );
}

export function videoPoster(run: Run, video: Artifact): string {
  if (!video.poster_id) return '';
  const poster = allArtifacts(run).find((artifact) => artifact.id === video.poster_id);
  return poster && artifactKind(poster) === 'image' ? safeUrl(poster.url) : '';
}

/** Show visual artifacts and documents before source files. Keep their original preview indexes. */
export function splitArtifacts(run: Run): { visual: IndexedArtifact[]; files: IndexedArtifact[] } {
  const priority: Partial<Record<ArtifactKind, number>> = { image: 0, video: 1, html: 2, pdf: 2 };
  const indexed = allArtifacts(run).map((artifact, index) => ({ artifact, index }));
  const visual = indexed
    .filter(({ artifact }) => artifactKind(artifact) in priority)
    .sort((left, right) => (priority[artifactKind(left.artifact)] ?? 3) - (priority[artifactKind(right.artifact)] ?? 3) || left.index - right.index);
  return { visual, files: indexed.filter(({ artifact }) => !(artifactKind(artifact) in priority)) };
}
