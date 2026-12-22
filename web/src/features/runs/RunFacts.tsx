import { Link } from 'react-router';
import type { Run } from '../../api/types';
import { MetaItem, MetaList } from '../../components/ui/Content';
import { Icon } from '../../components/ui/Icon';
import { Panel, PanelBody, PanelHeader } from '../../components/ui/Panel';
import { date, duration, plural } from '../../lib/format';
import styles from './Output.module.css';

export function RunFacts({ run }: { run: Run }) {
  const dependency = run.provenance?.dependency_script;
  const hostTools = run.provenance?.host_tools;
  return (
    <Panel>
      <PanelHeader title="Run facts" />
      <PanelBody>
        <MetaList>
          <MetaItem label="Case" mono>
            <Link className={styles.link} to={`/cases/${encodeURIComponent(run.case_id)}`}>
              {run.case_id}
            </Link>
          </MetaItem>
          <MetaItem label="Profile" mono>
            {run.profile_id ?? 'Custom configuration'}
          </MetaItem>
          {run.session_id && (
            <MetaItem label="Session ID" mono>
              {run.session_id}
            </MetaItem>
          )}
          <MetaItem label="Exit code" mono>
            {run.exit_code ?? 'Not available'}
          </MetaItem>
          {dependency && (
            <MetaItem label="Dependency script">
              <code>{dependency.path}</code> · exit {dependency.exit_code ?? 'not reported'} · {duration(dependency.duration_seconds)}
            </MetaItem>
          )}
          {hostTools && (
            <MetaItem label="Host tools">
              {Object.keys(hostTools.tools ?? {}).map((tool) => (
                <code key={tool}>{tool}</code>
              ))}{' '}
              · {plural(Number(hostTools.invocations) || 0, 'call')}
            </MetaItem>
          )}
          {run.started_at && (
            <MetaItem label="Started · finished">
              {date(run.started_at)} · {date(run.finished_at)}
            </MetaItem>
          )}
          {run.provenance?.case_revision && (
            <MetaItem label="Case revision" mono>
              {run.provenance.case_revision.slice(0, 16)}
            </MetaItem>
          )}
          {run.workspace && !run.portability?.images_only && (
            <MetaItem label="Workspace">
              <code>{run.workspace}</code>
            </MetaItem>
          )}
        </MetaList>
        {run.download_url && (
          <a className={styles.link} href={run.download_url}>
            <Icon name="download" size={13} /> Download run.json
          </a>
        )}
      </PanelBody>
    </Panel>
  );
}
