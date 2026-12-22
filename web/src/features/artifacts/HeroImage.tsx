import clsx from 'clsx';
import { memo, useState, type SyntheticEvent } from 'react';
import { Link } from 'react-router';
import { Icon } from '../../components/ui/Icon';
import type { HeroCandidate } from '../../lib/heroes';
import { safeUrl } from '../../lib/outputs';
import { usePreview } from './PreviewDialog';
import styles from './HeroImage.module.css';

// A broken image is skipped by every hero showing it for a minute, then retried.
const recentFailures = new Map<string, number>();
const RETRY_AFTER_MS = 60_000;
const keyOf = (candidate: HeroCandidate) => `${candidate.artifact.url}|${candidate.artifact.sha256 ?? ''}`;

interface HeroImageProps {
  candidates: HeroCandidate[];
  variant: 'card' | 'detail' | 'thumbnail' | 'cell';
  fit?: 'cover' | 'contain';
  /** Navigates when set; otherwise a loaded image opens the preview dialog. */
  to?: string;
  label: string;
  emptyLabel: string;
}

/** Shows the first candidate image that loads, falling through missing or broken files in order. */
export const HeroImage = memo(function HeroImage({ candidates, variant, fit = 'cover', to, label, emptyLabel }: HeroImageProps) {
  const openPreview = usePreview();
  const [failed, setFailed] = useState<ReadonlySet<string>>(() => new Set());
  const [loadedKey, setLoadedKey] = useState('');
  const current = candidates.find((candidate) => {
    const key = keyOf(candidate);
    return safeUrl(candidate.artifact.url) && !failed.has(key) && Date.now() - (recentFailures.get(key) ?? 0) >= RETRY_AFTER_MS;
  });
  const currentKey = current ? keyOf(current) : '';
  const ready = Boolean(current) && loadedKey === currentKey;
  const quiet = variant === 'thumbnail' || variant === 'cell';

  const fail = () => {
    recentFailures.set(currentKey, Date.now());
    setFailed((keys) => new Set(keys).add(currentKey));
  };
  const onLoad = (event: SyntheticEvent<HTMLImageElement>) => {
    if (!event.currentTarget.naturalWidth) return fail();
    recentFailures.delete(currentKey);
    setLoadedKey(currentKey);
  };

  const content = (
    <>
      {current && (
        <img
          key={currentKey}
          className={clsx(styles.image, ready && styles.loaded)}
          src={safeUrl(current.artifact.url)}
          alt={to ? '' : `${label}: ${current.artifact.name ?? 'saved image'}`}
          loading={variant === 'detail' ? 'eager' : 'lazy'}
          fetchPriority={variant === 'detail' ? 'high' : undefined}
          decoding="async"
          onLoad={onLoad}
          onError={fail}
        />
      )}
      {!ready && (
        <span className={styles.placeholder}>
          <Icon name="image" size={quiet ? 18 : 26} />
          {!quiet && <span>{current ? 'Loading preview…' : emptyLabel}</span>}
        </span>
      )}
    </>
  );

  return (
    <div className={clsx(styles.hero, styles[variant])} data-hero={variant} data-fit={fit}>
      {to ? (
        <Link to={to} className={styles.frame} aria-label={label}>
          {content}
        </Link>
      ) : (
        <button
          type="button"
          className={styles.frame}
          disabled={!ready}
          aria-label={ready ? `Inspect ${label}` : emptyLabel}
          data-run-id={ready ? current?.run.id : undefined}
          data-artifact-index={ready ? current?.index : undefined}
          onClick={() => current && openPreview(current.run, current.index)}
        >
          {content}
        </button>
      )}
    </div>
  );
});
