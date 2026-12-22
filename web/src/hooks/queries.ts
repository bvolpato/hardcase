import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useCallback } from 'react';
import { api, getSession } from '../api/client';
import type { Overview, Run } from '../api/types';
import { isActive } from '../lib/outputs';

// The overview recomputes every run's accounting and output, so it polls less often than one run's detail.
export const OVERVIEW_POLL_SECONDS = 10;
export const RUN_POLL_SECONDS = 4;

export const queryKeys = {
  overview: ['overview'] as const,
  run: (id: string) => ['run', id] as const,
  case: (id: string) => ['case', id] as const,
  session: ['session'] as const,
  comparisonVideos: ['comparison-videos'] as const,
};

async function loadOverview(): Promise<Overview> {
  const data = await api.overview();
  const runs = [...data.runs].sort((left, right) => String(right.created_at ?? '').localeCompare(String(left.created_at ?? '')));
  return { ...data, runs };
}

/** Cases, runs (newest first), profiles, and pricing. Polls while any run is queued or running. */
export function useOverview() {
  return useQuery({
    queryKey: queryKeys.overview,
    queryFn: loadOverview,
    staleTime: OVERVIEW_POLL_SECONDS * 1000,
    refetchInterval: (query) => (query.state.data?.runs.some(isActive) ? OVERVIEW_POLL_SECONDS * 1000 : false),
  });
}

/** Saved comparison videos, newest first. Polls while one is rendering. */
export function useComparisonVideos() {
  return useQuery({
    queryKey: queryKeys.comparisonVideos,
    queryFn: api.comparisonVideos,
    staleTime: 5_000,
    refetchInterval: (query) => (query.state.data?.some((job) => job.status === 'queued' || job.status === 'running') ? 2000 : false),
  });
}

const appBusy = (run: Run) => ['running', 'starting', 'capturing'].includes(run.app?.status ?? '');

/** Full run detail, including the conversation and log tail. Polls while the run or its app is live. */
export function useRun(id: string) {
  return useQuery({
    queryKey: queryKeys.run(id),
    queryFn: () => api.run(id),
    staleTime: RUN_POLL_SECONDS * 1000,
    refetchInterval: (query) => {
      const run = query.state.data;
      return run && (isActive(run) || appBusy(run)) ? RUN_POLL_SECONDS * 1000 : false;
    },
  });
}

export function useCase(id: string) {
  return useQuery({ queryKey: queryKeys.case(id), queryFn: () => api.case(id), staleTime: 10_000 });
}

export function useSession() {
  return useQuery({ queryKey: queryKeys.session, queryFn: getSession, staleTime: Infinity });
}

/** Refreshes the overview and, when given, one run's detail after a mutation. */
export function useRefresh() {
  const client = useQueryClient();
  return useCallback(
    async (runId?: string) => {
      await Promise.all([
        client.invalidateQueries({ queryKey: queryKeys.overview }),
        runId ? client.invalidateQueries({ queryKey: queryKeys.run(runId) }) : undefined,
      ]);
    },
    [client],
  );
}
