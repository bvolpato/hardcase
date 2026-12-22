import { useQuery } from '@tanstack/react-query';
import { createContext, useCallback, useContext, useState, type ReactNode } from 'react';
import type { Artifact, Run } from '../../api/types';
import { ExternalButton } from '../../components/ui/Button';
import { Dialog } from '../../components/ui/Dialog';
import { EmptyState, Loading, Notice } from '../../components/ui/Feedback';
import { useSession } from '../../hooks/queries';
import { bytes } from '../../lib/format';
import { allArtifacts } from '../../lib/heroes';
import { artifactKind, artifactName, safeUrl, videoPoster } from '../../lib/outputs';
import { pdfReaderUrl, sandboxFor } from '../../lib/previewPolicy';
import styles from './PreviewDialog.module.css';

type OpenPreview = (run: Run, artifactIndex: number) => void;

const PreviewContext = createContext<OpenPreview>(() => {});

/** Opens any saved artifact of a run, by its index in allArtifacts(run). */
export const usePreview = () => useContext(PreviewContext);

export function PreviewProvider({ children }: { children: ReactNode }) {
  const [target, setTarget] = useState<{ run: Run; index: number } | null>(null);
  const open = useCallback<OpenPreview>((run, index) => setTarget({ run, index }), []);
  const artifact = target && allArtifacts(target.run)[target.index];
  return (
    <PreviewContext.Provider value={open}>
      {children}
      {target && artifact && <ArtifactPreview run={target.run} artifact={artifact} index={target.index} onClose={() => setTarget(null)} />}
    </PreviewContext.Provider>
  );
}

const NOTES: Record<string, string> = {
  html: 'Sandboxed HTML preview. The page cannot reach your workbench session. Start the app from the Output tab for app workflows.',
  pdf: 'Read the saved PDF here. Choose Download PDF only if you want a copy.',
  video: 'Saved clip. Playback is not an interaction test or a task-quality verdict.',
};

function ArtifactPreview({ run, artifact, index, onClose }: { run: Run; artifact: Artifact; index: number; onClose: () => void }) {
  const url = safeUrl(artifact.url);
  const kind = artifactKind(artifact);
  const name = artifact.path || artifactName(artifact, index);
  const details = [bytes(artifact.size), artifact.mime ?? kind, artifact.sha256 ? `SHA-256 ${artifact.sha256.slice(0, 12)}` : ''].filter(Boolean).join(' · ');
  return (
    <Dialog
      open
      onOpenChange={(open) => !open && onClose()}
      size="xl"
      title={name}
      description={details}
      headerActions={
        url && (
          <ExternalButton size="sm" href={url}>
            Open original
          </ExternalButton>
        )
      }
      footer={<span className={styles.note}>{NOTES[kind] ?? 'Original saved artifact.'}</span>}
    >
      <div className={styles.stage} data-kind={kind}>
        {url ? <PreviewBody run={run} artifact={artifact} url={url} name={name} /> : <EmptyState icon="alert" title="No safe local URL" description="This artifact cannot be previewed." />}
      </div>
    </Dialog>
  );
}

function PreviewBody({ run, artifact, url, name }: { run: Run; artifact: Artifact; url: string; name: string }) {
  switch (artifactKind(artifact)) {
    case 'image':
      return <img className={styles.image} src={url} alt={name} />;
    case 'video':
      return <video className={styles.video} src={url} poster={videoPoster(run, artifact) || undefined} controls autoPlay loop muted playsInline preload="metadata" />;
    case 'html':
      return <HtmlPreview url={url} name={name} />;
    case 'pdf':
      return <PdfPreview url={url} name={name} />;
    case 'text':
      return <TextPreview url={url} />;
    default:
      return <EmptyState icon="file" title="No inline preview" description="Open the original file to inspect it." />;
  }
}

function PdfPreview({ url, name }: { url: string; name: string }) {
  const session = useSession();
  if (session.isPending) return <Loading label="Opening PDF reader…" />;
  const src = pdfReaderUrl(url, session.data?.artifact_origin, window.location.href);
  if (!src) return <Notice tone="error">The PDF reader needs a file from the read-only artifact server.</Notice>;
  return <iframe className={styles.pdfFrame} src={src} title={`PDF reader: ${name}`} sandbox="allow-scripts allow-same-origin allow-downloads" referrerPolicy="no-referrer" />;
}

function HtmlPreview({ url, name }: { url: string; name: string }) {
  const session = useSession();
  // A sandbox attribute cannot be relaxed after the frame loads, so wait for the session's capabilities.
  if (session.isPending) return <Loading label="Preparing sandboxed preview…" />;
  const sandbox = sandboxFor(url, session.data?.artifact_origin, window.location.href, session.data?.capabilities.origin_retaining_artifact_previews);
  return <iframe className={styles.frame} src={url} title={`Sandboxed preview of ${name}`} sandbox={sandbox} referrerPolicy="no-referrer" />;
}

const TEXT_LIMIT = 1_000_000;

function TextPreview({ url }: { url: string }) {
  const text = useQuery({
    queryKey: ['artifact-text', url],
    queryFn: async () => {
      const response = await fetch(url, { credentials: 'omit' });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      return response.text();
    },
    staleTime: Infinity,
  });
  if (text.isPending) return <Loading label="Loading saved file…" />;
  if (text.isError) {
    return <Notice tone="error">The browser could not load this file ({text.error.message}). Use Open original to inspect it.</Notice>;
  }
  const truncated = text.data.length > TEXT_LIMIT;
  return (
    <>
      {truncated && <Notice tone="info">Showing the first 1 MB. Open the original for the full file.</Notice>}
      <pre className={styles.text}>{truncated ? text.data.slice(0, TEXT_LIMIT) : text.data}</pre>
    </>
  );
}
