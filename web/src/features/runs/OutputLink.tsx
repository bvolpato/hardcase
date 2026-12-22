import type { Run } from '../../api/types';
import { ExternalButton, type ButtonSize, type ButtonVariant } from '../../components/ui/Button';
import { outputPresentation, outputTargetKind, safeUrl } from '../../lib/outputs';

/** Opens the running app, or the run's saved page or image, in a new tab. Renders nothing otherwise. */
export function OutputLink({ run, variant = 'secondary', size = 'sm' }: { run: Run; variant?: ButtonVariant; size?: ButtonSize }) {
  const appUrl = run.app?.status === 'running' ? safeUrl(run.app.url) : '';
  if (appUrl) {
    return (
      <ExternalButton variant={variant} size={size} href={appUrl} data-output-link="running-app">
        Open app
      </ExternalButton>
    );
  }
  const output = outputPresentation(run);
  const targetUrl = safeUrl(output.target?.url);
  const kind = outputTargetKind(output.target);
  if (!targetUrl || !kind || !['page', 'image', 'web'].includes(output.kind)) return null;
  return (
    <ExternalButton variant={variant} size={size} icon={kind === 'image' ? 'image' : 'external'} href={targetUrl} data-output-link={kind}>
      Open {output.kind === 'web' ? 'saved ' : ''}
      {kind}
    </ExternalButton>
  );
}
