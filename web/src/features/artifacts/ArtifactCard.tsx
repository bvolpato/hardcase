import { useState } from 'react';
import type { Artifact, Run } from '../../api/types';
import { Icon, type IconName } from '../../components/ui/Icon';
import { bytes, duration, reportedNumber } from '../../lib/format';
import { allArtifacts } from '../../lib/heroes';
import { artifactKind, artifactName, safeUrl, videoPoster, type ArtifactKind } from '../../lib/outputs';
import { usePreview } from './PreviewDialog';
import styles from './ArtifactCard.module.css';

const GLYPHS: Record<ArtifactKind, IconName> = { image: 'image', video: 'video', html: 'globe', pdf: 'file', text: 'code', file: 'file' };

function kindLabel(artifact: Artifact, kind: ArtifactKind) {
  if (kind === 'image' && artifact.kind === 'screenshot') return 'screenshot';
  if (kind === 'video' && reportedNumber(artifact.duration_seconds) !== null) return `video · ${duration(artifact.duration_seconds)}`;
  if (kind === 'pdf') return 'PDF';
  return kind;
}

/** A visual file: image thumbnail, video poster, or a page glyph. Opens the preview dialog. */
export function ArtifactCard({ run, index, origin }: { run: Run; index: number; origin?: string }) {
  const openPreview = usePreview();
  const [broken, setBroken] = useState(false);
  const artifact = allArtifacts(run)[index];
  if (!artifact) return null;
  const kind = artifactKind(artifact);
  const url = safeUrl(artifact.url);
  const name = artifactName(artifact, index);
  const thumbnail = broken ? '' : kind === 'image' ? url : kind === 'video' ? videoPoster(run, artifact) : '';
  return (
    <article className={styles.card} data-artifact-kind={kind}>
      <button
        type="button"
        className={styles.preview}
        disabled={!url}
        onClick={() => openPreview(run, index)}
        aria-label={`${kind === 'video' ? 'Play' : 'Preview'} ${name}`}
      >
        {thumbnail ? (
          <img src={thumbnail} alt="" loading="lazy" onError={() => setBroken(true)} />
        ) : (
          <span className={styles.glyph}>
            <Icon name={GLYPHS[kind]} size={28} />
            <small>{['html', 'video', 'pdf'].includes(kind) ? kind.toUpperCase() : String(artifact.mime ?? kind).split(';')[0]?.toUpperCase()}</small>
          </span>
        )}
        {kind === 'video' && (
          <span className={styles.play}>
            <Icon name="video" size={11} /> Play
          </span>
        )}
      </button>
      <div className={styles.info}>
        <div className={styles.name} title={artifact.path ?? name}>
          {name}
        </div>
        <div className={styles.meta}>
          <span>
            {origin && `${origin} · `}
            {kindLabel(artifact, kind)}
          </span>
          <span>{bytes(artifact.size)}</span>
        </div>
      </div>
    </article>
  );
}

/** A source or data file row. Text files preview inline; others offer the original. */
export function FileRow({ run, index }: { run: Run; index: number }) {
  const openPreview = usePreview();
  const artifact = allArtifacts(run)[index];
  if (!artifact) return null;
  const name = artifact.path || artifactName(artifact, index);
  return (
    <button type="button" className={styles.fileRow} disabled={!safeUrl(artifact.url)} onClick={() => openPreview(run, index)} title={`Preview ${name}`}>
      <Icon name={artifactKind(artifact) === 'text' ? 'code' : 'file'} size={15} />
      <span className={styles.fileName}>{name}</span>
      <span className={styles.fileMeta}>{bytes(artifact.size)}</span>
    </button>
  );
}
