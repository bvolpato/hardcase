import { isRouteErrorResponse, useRouteError } from 'react-router';
import { ButtonLink } from '../components/ui/Button';
import { EmptyState } from '../components/ui/Feedback';
import { Panel } from '../components/ui/Panel';

export function RouteError() {
  const error = useRouteError();
  const message = isRouteErrorResponse(error) ? error.statusText : error instanceof Error ? error.message : 'Unexpected error';
  return (
    <main style={{ padding: 32 }}>
      <Panel>
        <EmptyState icon="alert" title="This view crashed" description={message} action={<ButtonLink to="/">Back to results</ButtonLink>} />
      </Panel>
    </main>
  );
}

export function NotFound() {
  return (
    <Panel>
      <EmptyState icon="info" title="Page not found" description="The link may be from an older Hardcase build." action={<ButtonLink to="/">Back to results</ButtonLink>} />
    </Panel>
  );
}
