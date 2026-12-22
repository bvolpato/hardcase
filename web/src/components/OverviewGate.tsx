import type { ReactNode } from 'react';
import type { Overview } from '../api/types';
import { useOverview } from '../hooks/queries';
import { ErrorPanel, Loading } from './ui/Feedback';

/** Renders its children once the workspace overview is loaded; keeps stale data visible on refetch errors. */
export function OverviewGate({ children }: { children: (data: Overview) => ReactNode }) {
  const overview = useOverview();
  if (overview.data) return children(overview.data);
  if (overview.isError) {
    return <ErrorPanel title="The local workbench is not reachable" error={overview.error} onRetry={() => void overview.refetch()} />;
  }
  return <Loading />;
}
