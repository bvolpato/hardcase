import type { Case, Run } from '../../api/types';
import { Button } from '../../components/ui/Button';
import { Footnote, SectionTitle } from '../../components/ui/Content';
import { InlineEmpty, Notice } from '../../components/ui/Feedback';
import { Icon } from '../../components/ui/Icon';
import { Panel, PanelHeader } from '../../components/ui/Panel';
import { duration, plural, reportedNumber, shortModel } from '../../lib/format';
import { runHeroes } from '../../lib/heroes';
import { isActive, outputTargetKind, runClips, splitArtifacts } from '../../lib/outputs';
import { runTitle } from '../../lib/runs';
import { ArtifactCard, FileRow } from '../artifacts/ArtifactCard';
import { HeroImage } from '../artifacts/HeroImage';
import { usePreview } from '../artifacts/PreviewDialog';
import { AppPanel } from './AppPanel';
import { CleanupPanel } from './CleanupPanel';
import { RunFacts } from './RunFacts';
import type { RunActions } from './useRunActions';
import styles from './Output.module.css';

const CAPTURE_LABELS: Record<string, string> = { page: 'Capture page', image: 'Capture image', terminal: 'Capture terminal', web: 'Capture app' };

export function OutputTab({ run, cases, actions }: { run: Run; cases: Case[]; actions: RunActions }) {
  const openPreview = usePreview();
  const item = cases.find((entry) => entry.id === run.case_id) ?? run.case_snapshot;
  const heroes = runHeroes(item, run);
  const { visual, files } = splitArtifacts(run);
  const total = visual.length + files.length;
  const [clip] = runClips(run);
  const { output } = actions;
  // A web output whose app is not running captures its saved screenshot instead.
  const captureKind = output.kind === 'web' && run.app?.status !== 'running' && outputTargetKind(output.target) === 'image' ? 'image' : output.kind;

  return (
    <div className={styles.layout}>
      <div className={styles.primary}>
        {run.portability?.images_only && (
          <Notice tone="info">This bundle contains saved images. The workspace, transcript, and data remain on the original machine.</Notice>
        )}
        {heroes.length ? (
          <HeroImage variant="detail" candidates={heroes} fit={item?.hero_fit} label={`${runTitle(run, cases)} from ${shortModel(run.model)}`} emptyLabel="No saved image" />
        ) : (
          <div className={styles.placeholder}>
            <Icon name="image" size={28} />
            <p>
              {isActive(run)
                ? 'The harness is still working. Output appears when it finishes.'
                : output.canCapture
                  ? 'No saved image yet. Capture one from the saved output.'
                  : 'No saved image for this attempt.'}
            </p>
          </div>
        )}

        <SectionTitle
          title={plural(total, 'saved file')}
          actions={
            <>
              {clip && (
                <Button size="sm" icon="video" onClick={() => openPreview(run, clip.index)}>
                  Play clip{reportedNumber(clip.artifact.duration_seconds) !== null && ` · ${duration(clip.artifact.duration_seconds)}`}
                </Button>
              )}
              {output.canCapture && (
                <Button size="sm" icon={actions.busy === 'capture' ? 'clock' : 'camera'} disabled={!actions.canCapture} onClick={actions.capture} title="Save a screenshot plus browser health checks">
                  {actions.busy === 'capture' ? 'Capturing…' : (CAPTURE_LABELS[captureKind] ?? 'Capture')}
                </Button>
              )}
              {actions.videoEnabled && output.canRecordVideo && (
                <Button size="sm" icon={actions.busy === 'record' ? 'clock' : 'video'} disabled={!actions.canRecord} onClick={actions.record} title="Record a 20-second clip. It appears only after it is saved.">
                  {actions.busy === 'record' ? 'Recording…' : 'Record 20s'}
                </Button>
              )}
            </>
          }
        />

        {Boolean(run.artifact_capture?.omitted) && (
          <Notice tone="info">
            The archive keeps at most {run.artifact_capture?.limit} files, so up to {plural(run.artifact_capture?.omitted ?? 0, 'more matching file')} stayed in the
            workspace and are not listed here.
          </Notice>
        )}
        {visual.length > 0 && (
          <div className={styles.artifactGrid}>
            {visual.map(({ index }) => (
              <ArtifactCard key={index} run={run} index={index} />
            ))}
          </div>
        )}
        {files.length > 0 && (
          <Panel className={styles.files}>
            <PanelHeader title="Other files" description={`${plural(files.length, 'file')} saved from the workspace. Text files preview inline.`} />
            {files.map(({ index }) => (
              <FileRow key={index} run={run} index={index} />
            ))}
          </Panel>
        )}
        {total ? (
          <Footnote>Previews use the read-only artifact server. HTML runs in a sandboxed frame.</Footnote>
        ) : (
          <InlineEmpty>{isActive(run) ? 'Files appear when the run finishes.' : 'No artifacts were captured. The conversation may explain why.'}</InlineEmpty>
        )}
      </div>
      <aside className={styles.aside}>
        {!run.portability?.images_only && (
          <>
            <AppPanel run={run} actions={actions} />
            <CleanupPanel run={run} />
          </>
        )}
        <RunFacts run={run} />
      </aside>
    </div>
  );
}
