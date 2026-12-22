import type { Launch, PresentationKind, Run } from '../../api/types';
import { Badge } from '../../components/ui/Badge';
import { Button, ExternalButton } from '../../components/ui/Button';
import { CodeBlock, Disclosure } from '../../components/ui/Content';
import { Panel, PanelBody, PanelHeader } from '../../components/ui/Panel';
import { plural, statusLabel } from '../../lib/format';
import { outputTargetKind, safeUrl } from '../../lib/outputs';
import type { RunActions } from './useRunActions';
import styles from './Output.module.css';

const KIND_LABELS: Record<PresentationKind, string> = {
  page: 'Saved page',
  image: 'Saved image',
  web: 'Web app',
  terminal: 'Terminal app',
  unavailable: 'Unavailable',
  pending: 'Pending',
};

const SOURCE_LABELS: Record<string, string> = {
  inferred_vite: 'Detected Vite project',
  detected_vite: 'Detected Vite project',
  case: 'Saved case launch',
  artifact: 'Registered artifact',
};

function LaunchCommand({ launch, title = 'Command (argv)' }: { launch: Partial<Launch>; title?: string }) {
  if (!launch.command?.length) return null;
  return (
    <div className={styles.command}>
      <span className={styles.label}>{title}</span>
      <CodeBlock>{JSON.stringify(launch.command, null, 2)}</CodeBlock>
      {launch.cwd && (
        <p className={styles.source}>
          cwd: <code>{launch.cwd}</code>
        </p>
      )}
      {(launch.port || launch.port_env) && (
        <p className={styles.source}>
          {launch.port ? `Port: ${launch.port}` : 'Port assigned at start'}
          {launch.port_env && ` · env: ${launch.port_env}`}
        </p>
      )}
    </div>
  );
}

/** How this attempt's output opens: a saved page or image, a startable app, or a terminal command. */
export function AppPanel({ run, actions }: { run: Run; actions: RunActions }) {
  const { output } = actions;
  const app = run.app ?? {};
  const running = app.status === 'running';
  const appUrl = safeUrl(app.url);
  const targetUrl = safeUrl(output.target?.url);
  const targetKind = outputTargetKind(output.target);
  const source = output.launch?.source || output.source;
  const detected = source === 'inferred_vite' || source === 'detected_vite';
  const previousAttempt = !running && (output.kind === 'page' || output.kind === 'image') && (app.error || app.status === 'failed');
  const startLabel = actions.reinstalling ? 'Reinstalling…' : 'Starting…';

  return (
    <Panel>
      <PanelHeader
        title="Output & app"
        actions={
          running ? (
            <Badge tone="warning" pulse>
              Running
            </Badge>
          ) : output.kind === 'web' ? (
            <Badge tone="neutral">{statusLabel(app.status ?? 'stopped')}</Badge>
          ) : (
            <span className={styles.kind}>{KIND_LABELS[output.kind]}</span>
          )
        }
      />
      <PanelBody>
        {output.reason && <p className={styles.reason}>{output.reason}</p>}
        {source && <p className={styles.source}>Source: {SOURCE_LABELS[source] ?? source}</p>}
        {detected && !running && <p className={styles.inference}>Detected configuration, not verified until started. Starting it executes generated code.</p>}
        <div className={styles.actions}>
          {targetUrl && targetKind && (running || ['page', 'image', 'web'].includes(output.kind)) && (
            <ExternalButton size="sm" icon={targetKind === 'image' ? 'image' : 'external'} href={targetUrl} data-output-link={targetKind}>
              Open {running || output.kind === 'web' ? 'saved ' : ''}
              {targetKind}
            </ExternalButton>
          )}
          {running && appUrl && (
            <ExternalButton size="sm" variant="primary" href={appUrl} data-output-link="running-app">
              Open app
            </ExternalButton>
          )}
          {running && (
            <Button size="sm" icon="stop" disabled={!actions.canStop} onClick={actions.stopApp}>
              {actions.busy === 'stop' ? 'Stopping…' : 'Stop app'}
            </Button>
          )}
          {!running && output.canStart && (
            <Button size="sm" variant="primary" icon={actions.busy === 'start' ? 'clock' : 'runs'} disabled={!actions.canStart} onClick={actions.startApp}>
              {actions.busy === 'start' ? startLabel : 'Start app'}
            </Button>
          )}
        </div>
        {running ? (
          <LaunchCommand launch={app} title={`Running command${app.source ? ` · ${app.source}` : ''}`} />
        ) : (
          (output.kind === 'terminal' || output.kind === 'web') &&
          output.launch && (
            <Disclosure summary={output.kind === 'terminal' ? 'Show command' : 'Launch command'}>
              <LaunchCommand launch={output.launch} />
            </Disclosure>
          )
        )}
        {(running || output.kind === 'web' || output.kind === 'terminal') && app.message && <p className={styles.source}>{app.message}</p>}
        {previousAttempt ? (
          <Disclosure summary="Previous launch attempt">
            <p>Recorded status: {app.status ?? 'not reported'}</p>
            {app.error && <p className={styles.error}>{app.error}</p>}
            <LaunchCommand launch={app} title="Previously recorded argv" />
          </Disclosure>
        ) : (
          app.error && <p className={styles.error}>{app.error}</p>
        )}
        {output.warnings.length > 0 && (
          <Disclosure summary={plural(output.warnings.length, 'output note')}>
            <ul className={styles.list}>
              {output.warnings.map((warning) => (
                <li key={warning}>{warning}</li>
              ))}
            </ul>
          </Disclosure>
        )}
        <p className={styles.safety}>Opening pages or starting apps can execute generated code locally.</p>
      </PanelBody>
    </Panel>
  );
}
