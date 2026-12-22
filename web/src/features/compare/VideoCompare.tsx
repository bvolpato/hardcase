import { useMutation, useQueryClient } from '@tanstack/react-query';
import clsx from 'clsx';
import { useEffect, useMemo, useState } from 'react';
import { api } from '../../api/client';
import type { ComparisonVideo, Overview, VideoMetric } from '../../api/types';
import { Badge } from '../../components/ui/Badge';
import { Button } from '../../components/ui/Button';
import { EmptyState, InlineEmpty, Notice } from '../../components/ui/Feedback';
import { Checkbox, FormError, Select, TextInput } from '../../components/ui/Field';
import { HeroImage } from '../artifacts/HeroImage';
import { Panel, PanelBody, PanelHeader } from '../../components/ui/Panel';
import { queryKeys, useComparisonVideos } from '../../hooks/queries';
import { useUrlState } from '../../hooks/useUrlState';
import {
  inOrder, VIDEO_MODEL_PARAMS, modelRows, moveItem, showsAction, usesInternalData, videoMedia, videoMetricText,
  videoModels, videoOrder, videoSegments, type ModelRow,
} from '../../lib/compare';
import { runHeroes } from '../../lib/heroes';
import { duration, effortLabel, plural, shortModel } from '../../lib/format';
import { modelConfigs, usedConfigs, type ModelConfig } from '../../lib/matrix';
import styles from './Compare.module.css';

const IMAGE_SECONDS = 5;
const MAX_CLIP_SECONDS = 15;
const modelParams = (keys: string[]) => Object.fromEntries(VIDEO_MODEL_PARAMS.map((param, i) => [param, keys[i] ?? null]));

const configLabel = (config: ModelConfig) => `${config.model} · ${config.harness} · ${effortLabel(config.effort)}`;
const sideMedia = (row: ModelRow) => row.sides.map(({ run }) => videoMedia(row.item, run));

const MEDIA_TEXT = { video: 'Own video', pdf: 'PDF', recording: 'Page', image: 'Page or image' };

export function VideoCompare({ data }: { data: Overview }) {
  const { runs, profiles } = data;
  const configs = useMemo(() => modelConfigs(runs, profiles), [runs, profiles]);
  const available = useMemo(() => usedConfigs(configs, runs), [configs, runs]);

  if (available.length < 2) {
    return (
      <Panel>
        <EmptyState icon="compare" title="Two models are needed" description="Run cases with two model configurations to compare them." />
      </Panel>
    );
  }
  return (
    <>
      <VideoForm data={data} available={available} />
      <VideoList />
    </>
  );
}

function VideoForm({ data: { cases, runs }, available }: { data: Overview; available: ModelConfig[] }) {
  const client = useQueryClient();
  const [params, update] = useUrlState();
  const models = useMemo(() => videoModels(available, params), [available, params]);
  const keys = useMemo(() => models.map((model) => model.key), [models]);
  const setModels = (next: string[]) => update(modelParams(next));
  // Save the default pair so that new runs cannot change the selection during editing.
  useEffect(() => {
    if (VIDEO_MODEL_PARAMS.some((param, i) => params.get(param) !== (keys[i] ?? null))) update(modelParams(keys));
  }, [keys, params, update]);
  const nextModel = available.find((model) => !keys.includes(model.key));
  const rows = useMemo(() => modelRows(cases, runs, keys), [cases, runs, keys]);
  const usable = useMemo(() => rows.filter((row) => sideMedia(row).some(Boolean)), [rows]);
  const [customLabels, setCustomLabels] = useState<Record<string, string>>({});
  const labels = models.map((model) => {
    const name = shortModel(model.model);
    const shared = models.some((other) => other.key !== model.key && shortModel(other.model) === name);
    return customLabels[model.key] ?? (shared ? configLabel(model) : name).slice(0, 60);
  });
  const requestedMetric = params.get('metric');
  const metric: VideoMetric = requestedMetric === 'tokens' || requestedMetric === 'none' ? requestedMetric : 'cost';
  const [showRuntime, setShowRuntime] = useState(false);
  const [includeAudio, setIncludeAudio] = useState(false);
  const [clipLength, setClipLength] = useState('');
  const [startApps, setStartApps] = useState(false);
  const [refreshRecordings, setRefreshRecordings] = useState(false);
  const [selected, setSelected] = useState(() => new Set(cases.filter((item) => !usesInternalData(item)).map((item) => item.id)));
  const suggested = useMemo(() => videoOrder(rows).map((row) => row.item.id), [rows]);
  const [order, setOrder] = useState(suggested);
  const ordered = useMemo(() => inOrder(rows, order), [rows, order]);
  const [dragged, setDragged] = useState<number | null>(null);
  const [target, setTarget] = useState<number | null>(null);
  const move = (from: number, to: number) => setOrder(moveItem(ordered.map((row) => row.item.id), from, to));
  const create = useMutation({
    mutationFn: () => api.createComparisonVideo({
      labels,
      metric,
      segments: videoSegments(ordered, selected, metric),
      start_apps: startApps,
      segment_seconds: clipLength ? Number(clipLength) : null,
      show_runtime: showRuntime,
      include_audio: includeAudio,
      refresh_recordings: refreshRecordings,
    }),
    onSuccess: () => client.invalidateQueries({ queryKey: queryKeys.comparisonVideos }),
  });
  const toggle = (id: string, checked: boolean) =>
    setSelected((current) => {
      const next = new Set(current);
      if (checked) next.add(id);
      else next.delete(id);
      return next;
    });
  const chosen = ordered.filter((row) => usable.includes(row) && selected.has(row.item.id));
  const estimatedSeconds = clipLength ? chosen.length * Number(clipLength) : chosen.reduce(
    (total, row) => total + (showsAction(row.item) || sideMedia(row).some((media) => media?.kind === 'video') ? MAX_CLIP_SECONDS : IMAGE_SECONDS),
    0,
  );
  const internal = chosen.some((row) => usesInternalData(row.item));

  return (
    <Panel>
      <PanelHeader
        level={2}
        title="New video"
        description={models.length === 4 ? 'The video shows two models per row, in the order below.' : 'The video shows the models side by side, in the order below.'}
        actions={
          <>
            {models.length === 2 && <Button variant="ghost" size="sm" onClick={() => setModels(keys.toReversed())}>Swap</Button>}
            {nextModel && models.length < VIDEO_MODEL_PARAMS.length && (
              <Button size="sm" icon="plus" onClick={() => setModels([...keys, nextModel.key])}>Add model</Button>
            )}
          </>
        }
      />
      <PanelBody>
        <div className={styles.videoModels}>
          {models.map((model, index) => (
            <div key={model.key} className={styles.videoModel}>
              <div className={styles.videoModelHeader}>
                <strong>Model {index + 1}</strong>
                {models.length > 2 && (
                  <>
                    <Button variant="ghost" size="sm" icon="back" aria-label={`Move model ${index + 1} earlier`} disabled={index === 0} onClick={() => setModels(moveItem(keys, index, index - 1))} />
                    <Button variant="ghost" size="sm" icon="arrow" aria-label={`Move model ${index + 1} later`} disabled={index === models.length - 1} onClick={() => setModels(moveItem(keys, index, index + 1))} />
                    <Button variant="ghost" size="sm" icon="close" aria-label={`Remove model ${index + 1}`} onClick={() => setModels(keys.filter((key) => key !== model.key))} />
                  </>
                )}
              </div>
              <Select label={`Model ${index + 1}`} value={model.key} className={styles.slot} onChange={(value) => setModels(keys.with(index, value))}>
                {available.map((config) => (
                  <option key={config.key} value={config.key} disabled={config.key !== model.key && keys.includes(config.key)}>
                    {configLabel(config)}
                  </option>
                ))}
              </Select>
              <label>
                Video label<span className="visually-hidden"> for model {index + 1}</span>
                <TextInput
                  value={labels[index]}
                  maxLength={60}
                  onChange={(event) => setCustomLabels({ ...customLabels, [model.key]: event.target.value })}
                />
              </label>
            </div>
          ))}
        </div>
        <div className={styles.videoOptions}>
          <Select label="Metric" showLabel value={metric} onChange={(value) => update({ metric: value === 'cost' ? null : value })}>
            <option value="cost">Estimated cost</option>
            <option value="tokens">Total tokens</option>
            <option value="none">None</option>
          </Select>
          <Select label="Case length" showLabel value={clipLength} onChange={setClipLength}>
            <option value="">Automatic</option>
            {[5, 10, 15, 20, 30].map((seconds) => <option key={seconds} value={seconds}>{seconds} seconds</option>)}
          </Select>
          <Checkbox label="Show run time" checked={showRuntime} onChange={(event) => setShowRuntime(event.target.checked)} />
          <Checkbox label="Include available audio" checked={includeAudio} onChange={(event) => setIncludeAudio(event.target.checked)} />
          <Checkbox label="Record pages again" checked={refreshRecordings} onChange={(event) => setRefreshRecordings(event.target.checked)} />
        </div>
        {metric === 'tokens' && <p className={styles.caseFacts}>A + after a token count means the run reported only part of its usage.</p>}
        <Checkbox label="Start web apps that need a server. This runs their generated code on this machine." checked={startApps} onChange={(event) => setStartApps(event.target.checked)} />
        <div className={styles.videoOptions}>
          <strong>Cases</strong>
          <Button variant="ghost" size="sm" onClick={() => setSelected(new Set(usable.map((row) => row.item.id)))}>
            Select all
          </Button>
          <Button variant="ghost" size="sm" onClick={() => setSelected(new Set())}>
            Clear
          </Button>
          <Button variant="ghost" size="sm" onClick={() => setOrder(suggested)}>
            Suggested order
          </Button>
        </div>
        <p className={styles.caseFacts}>Drag cases to reorder them. Hardcase records pages with basic demo inputs and uses saved media when it cannot open a page.</p>
        <ul className={styles.videoCases}>
          {ordered.map((row, index) => {
            const enabled = usable.includes(row);
            const title = row.item.title ?? row.item.id;
            return (
              <li
                key={row.item.id}
                draggable
                className={clsx(styles.videoCase, dragged === index && styles.videoCaseDragged, target === index && dragged !== index && styles.videoCaseTarget)}
                onDragStart={(event) => {
                  event.dataTransfer.effectAllowed = 'move';
                  event.dataTransfer.setData('text/plain', row.item.id);
                  setDragged(index);
                }}
                onDragOver={(event) => {
                  event.preventDefault();
                  setTarget(index);
                }}
                onDrop={(event) => {
                  event.preventDefault();
                  if (dragged !== null) move(dragged, index);
                  setDragged(null);
                  setTarget(null);
                }}
                onDragEnd={() => {
                  setDragged(null);
                  setTarget(null);
                }}
              >
                <span className={styles.videoCaseGrip} aria-hidden="true">
                  ⠿
                </span>
                <span className={styles.videoCaseNumber}>{index + 1}</span>
                <div className={styles.videoCaseText}>
                  <Checkbox label={title} checked={selected.has(row.item.id) && enabled} disabled={!enabled} onChange={(event) => toggle(row.item.id, event.target.checked)} />
                  {usesInternalData(row.item) && <span>Internal data</span>}
                </div>
                <div className={styles.videoPreviews}>
                  {row.sides.map(({ run }, side) => {
                    const media = videoMedia(row.item, run);
                    const value = videoMetricText(run, metric);
                    return (
                      <div key={keys[side]} className={styles.videoCaseThumb}>
                        <strong title={labels[side]}>{labels[side] || `Model ${side + 1}`}</strong>
                        <HeroImage variant="cell" candidates={run ? runHeroes(row.item, run) : []} fit={row.item.hero_fit} label={`${labels[side]} output for ${title}`} emptyLabel="No image" />
                        <span title={media ? MEDIA_TEXT[media.kind] : undefined}>
                          {media ? value ?? (metric === 'none' ? MEDIA_TEXT[media.kind] : 'Unknown') : 'No output'}
                        </span>
                      </div>
                    );
                  })}
                </div>
                <div className={styles.videoCaseMove}>
                  <Button variant="ghost" size="sm" aria-label={`Move ${title} up`} disabled={index === 0} onClick={() => move(index, index - 1)}>
                    ↑
                  </Button>
                  <Button variant="ghost" size="sm" aria-label={`Move ${title} down`} disabled={index === ordered.length - 1} onClick={() => move(index, index + 1)}>
                    ↓
                  </Button>
                </div>
              </li>
            );
          })}
        </ul>
        {internal && <Notice>This video includes a case that uses internal data. Review it before you share it.</Notice>}
        {create.error && <FormError>{create.error.message}</FormError>}
        <div className={styles.videoOptions}>
          <Button
            variant="primary"
            disabled={!chosen.length || !labels.every((label) => label.trim()) || create.isPending}
            onClick={() => create.mutate()}
          >
            Render video
          </Button>
          <span>
            {plural(chosen.length, 'case')} · {clipLength ? '' : 'up to '}{duration(estimatedSeconds)}
          </span>
        </div>
      </PanelBody>
    </Panel>
  );
}

function VideoList() {
  const { data: videos = [] } = useComparisonVideos();
  return (
    <Panel>
      <PanelHeader level={2} title="Videos" description="Rendered videos stay on this machine until you share them." />
      <PanelBody>
        {videos.length ? videos.map((video) => <VideoEntry key={video.id} video={video} />) : <InlineEmpty>No videos yet.</InlineEmpty>}
      </PanelBody>
    </Panel>
  );
}

function VideoEntry({ video }: { video: ComparisonVideo }) {
  const active = video.status === 'queued' || video.status === 'running';
  return (
    <article className={styles.videoEntry}>
      <div className={styles.videoOptions}>
        <strong>{video.labels.join(' vs ')}</strong>
        <Badge tone={video.status === 'completed' ? 'success' : video.status === 'failed' ? 'danger' : 'neutral'} pulse={active}>
          {active ? `${video.stage === 'composing' ? 'Composing' : 'Recording'} ${video.segments_done} of ${video.segments_total}` : video.status}
        </Badge>
        <span>
          {plural(video.cases.length, 'case')}
          {video.metric === 'tokens' && ' · total tokens'}
          {video.show_price && ' · costs shown'}
          {video.show_runtime ? ' · run times shown' : ''}
          {video.has_audio ? ' · audio' : ''}
          {video.duration_seconds ? ` · ${Math.round(video.duration_seconds)} s` : ''}
        </span>
        {video.status === 'completed' && (
          <a href={video.url} download={video.file_name}>
            Download
          </a>
        )}
      </div>
      {video.error && <FormError>{video.error}</FormError>}
      {video.notes?.map((note) => <Notice key={note}>{note}</Notice>)}
      {video.status === 'completed' && <video className={styles.videoPlayer} src={video.url} controls preload="metadata" />}
    </article>
  );
}
