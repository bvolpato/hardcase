import { useState } from 'react';
import { api } from '../../api/client';
import type { Run } from '../../api/types';
import { useToast } from '../../components/ui/Toast';
import { useRefresh, useSession } from '../../hooks/queries';
import { reportedNumber } from '../../lib/format';
import { isActive, outputPresentation, runClips } from '../../lib/outputs';

type Action = 'capture' | 'record' | 'start' | 'stop' | 'cancel';
type Outcome = [message: string, isError: boolean];

const FAILED_CHECK = new Set(['failed', 'unavailable', 'error']);
const VIDEO_SECONDS = 20;

export type RunActions = ReturnType<typeof useRunActions>;

/** Capture, recording, app, and cancellation actions for one run. At most one runs at a time. */
export function useRunActions(run: Run) {
  const notify = useToast();
  const refresh = useRefresh();
  const session = useSession();
  const [busy, setBusy] = useState<Action | null>(null);
  const output = outputPresentation(run);
  const capabilities = session.data?.capabilities;
  const videoEnabled = capabilities?.video_capture === true && (reportedNumber(capabilities.max_video_seconds) ?? 0) >= VIDEO_SECONDS;
  const appStatus = run.app?.status ?? '';
  const locked = busy !== null || isActive(run) || appStatus === 'starting' || appStatus === 'capturing';

  const perform = async (action: Action, task: () => Promise<Outcome>) => {
    if (busy) return;
    setBusy(action);
    try {
      const [message, isError] = await task();
      notify(message, isError ? 'error' : 'success');
    } catch (error) {
      notify(error instanceof Error ? error.message : String(error), 'error');
    } finally {
      setBusy(null);
      await refresh(run.id);
    }
  };

  const capture = (video: boolean) =>
    perform(video ? 'record' : 'capture', async () => {
      // A plain capture of an output that cannot record video must not ask for one.
      const seconds = video ? VIDEO_SECONDS : output.canRecordVideo ? undefined : 0;
      const result = await api.capture(run.id, seconds);
      const latest = result.validation?.browser_checks?.at(-1);
      const failed = FAILED_CHECK.has(String(latest?.status));
      if (latest?.video_evidence_id && runClips(result).some(({ artifact }) => artifact.id === latest.video_evidence_id)) {
        return [`Video clip saved. Capture checks: ${latest.status ?? 'not reported'}.`, failed];
      }
      if (video || latest?.video) {
        const reason = latest?.video?.error || latest?.error || 'Inspect the capture details.';
        return [`${latest?.evidence_id ? 'Still image saved, but ' : ''}no video clip was saved. ${reason}`, true];
      }
      if (latest && failed) return [latest.error || `Capture check ${latest.status}. Inspect the Checks tab.`, true];
      return ['Capture saved. See the Checks tab for details.', false];
    });

  return {
    busy,
    videoEnabled,
    output,
    canCapture: output.canCapture && !locked,
    canRecord: videoEnabled && output.canRecordVideo && !locked,
    canStart: output.canStart && appStatus !== 'running' && !locked,
    canStop: appStatus === 'running' && busy === null,
    /** Start app reinstalls dependency trees removed by workspace cleanup, which takes longer. */
    reinstalling: busy === 'start' && Boolean(run.workspace_cleanup?.dependency_dirs?.length),
    capture: () => capture(false),
    record: () => capture(true),
    startApp: () =>
      perform('start', async () => {
        const result = await api.startApp(run.id);
        return result.status === 'failed' ? [result.error || 'The app could not start. Inspect its run details.', true] : ['App launch details updated.', false];
      }),
    stopApp: () =>
      perform('stop', async () => {
        await api.stopApp(run.id);
        return ['App stop requested.', false];
      }),
    cancel: () => {
      if (!window.confirm('Cancel this run? Its existing logs and evidence will be kept.')) return;
      void perform('cancel', async () => {
        await api.cancelRun(run.id);
        return ['Cancellation requested.', false];
      });
    },
  };
}
