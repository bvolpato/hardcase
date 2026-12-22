import type { AppState, Case, ComparisonVideo, ComparisonVideoRequest, Overview, Pricing, Run, Session, SubmitRunsRequest } from './types';

class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
  }
}

const INVALID_TOKEN = 'Missing or invalid Hardcase session token';
let sessionRequest: Promise<Session> | null = null;

export function getSession(): Promise<Session> {
  sessionRequest ??= request<Session>('/api/session').catch((error: unknown) => {
    sessionRequest = null;
    throw error;
  });
  return sessionRequest;
}

function errorMessage(data: unknown, status: number): string {
  if (data && typeof data === 'object') {
    const record = data as Record<string, unknown>;
    for (const key of ['error', 'detail', 'message']) {
      if (typeof record[key] === 'string') return record[key];
    }
    if (record.detail) return JSON.stringify(record.detail);
  }
  return `Request failed (HTTP ${status}).`;
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(path, {
    ...init,
    credentials: 'same-origin',
    headers: { Accept: 'application/json', ...init.headers },
  });
  const text = await response.text();
  let data: unknown = {};
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      throw new ApiError(
        `The local server returned a non-JSON response (HTTP ${response.status}).`,
        response.status,
      );
    }
  }
  if (!response.ok) throw new ApiError(errorMessage(data, response.status), response.status);
  return data as T;
}

async function mutate<T>(path: string, method: 'POST' | 'PUT', body: unknown = {}): Promise<T> {
  for (let attempt = 0; ; attempt++) {
    const { token } = await getSession();
    try {
      return await request<T>(path, {
        method,
        body: JSON.stringify(body),
        headers: { 'Content-Type': 'application/json', 'X-Hardcase-Token': token },
      });
    } catch (error) {
      // A restarted server rotates its token. The middleware rejects before the mutation runs.
      if (attempt === 0 && error instanceof ApiError && error.status === 403 && error.message === INVALID_TOKEN) {
        sessionRequest = null;
        continue;
      }
      throw error;
    }
  }
}

const runPath = (id: string, suffix = '') => `/api/runs/${encodeURIComponent(id)}${suffix}`;
const casePath = (id: string) => `/api/cases/${encodeURIComponent(id)}`;

export const api = {
  overview: () => request<Overview>('/api/overview'),
  run: (id: string) => request<Run>(runPath(id)),
  case: (id: string) => request<Case>(casePath(id)),
  submitRuns: (payload: SubmitRunsRequest) => mutate<{ runs: Run[] }>('/api/runs', 'POST', payload),
  cancelRun: (id: string) => mutate<Run>(runPath(id, '/cancel'), 'POST'),
  capture: (id: string, videoSeconds?: number) =>
    mutate<Run>(runPath(id, '/capture'), 'POST', videoSeconds === undefined ? {} : { video_seconds: videoSeconds }),
  startApp: (id: string) => mutate<AppState>(runPath(id, '/app/start'), 'POST'),
  stopApp: (id: string) => mutate<{ status?: string; error?: string }>(runPath(id, '/app/stop'), 'POST'),
  saveCase: (id: string, markdown: string) => mutate<Case>(casePath(id), 'PUT', { markdown }),
  comparisonVideos: () => request<ComparisonVideo[]>('/api/comparison-videos'),
  createComparisonVideo: (payload: ComparisonVideoRequest) => mutate<ComparisonVideo>('/api/comparison-videos', 'POST', payload),
  lookupPricing: (model: string, providerId?: string) =>
    request<Pricing>(
      `/api/pricing/lookup?model=${encodeURIComponent(model)}${providerId ? `&provider_id=${encodeURIComponent(providerId)}` : ''}`,
    ),
  savePricing: (model: string, pricing: Pricing) =>
    mutate<{ model: string; pricing: Pricing }>(`/api/pricing/${encodeURIComponent(model)}`, 'PUT', pricing),
};
