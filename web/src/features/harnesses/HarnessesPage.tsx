import { useState } from 'react';
import type { Overview } from '../../api/types';
import { OverviewGate } from '../../components/OverviewGate';
import { Badge } from '../../components/ui/Badge';
import { Button } from '../../components/ui/Button';
import { Footnote, PageHeader, SectionTitle, Tag } from '../../components/ui/Content';
import { EmptyState } from '../../components/ui/Feedback';
import { Panel } from '../../components/ui/Panel';
import { CellText, Table } from '../../components/ui/Table';
import { useRefresh } from '../../hooks/queries';
import { useDocumentTitle } from '../../hooks/useDocumentTitle';
import { effortLabel } from '../../lib/format';
import styles from './Harnesses.module.css';

export function HarnessesPage() {
  useDocumentTitle('Harnesses');
  return <OverviewGate>{(data) => <Harnesses data={data} />}</OverviewGate>;
}

function Harnesses({ data }: { data: Overview }) {
  const { harnesses, profiles, runs } = data;
  const refresh = useRefresh();
  const [checking, setChecking] = useState(false);
  const recheck = async () => {
    setChecking(true);
    try {
      await refresh();
    } finally {
      setChecking(false);
    }
  };

  return (
    <>
      <PageHeader
        title="Harnesses"
        description="Locally installed agent CLIs and saved model profiles. Authentication and model access stay with each harness."
        actions={
          <Button icon="refresh" disabled={checking} onClick={() => void recheck()}>
            {checking ? 'Checking…' : 'Recheck'}
          </Button>
        }
      />
      {harnesses.length ? (
        <div className={styles.grid}>
          {harnesses.map((harness) => {
            const available = harness.available ?? harness.installed;
            return (
              <Panel key={harness.id} className={styles.card}>
                <div className={styles.heading}>
                  <span className={styles.symbol} aria-hidden="true">
                    {harness.id.slice(0, 2).toUpperCase()}
                  </span>
                  <h3>{harness.name ?? harness.id}</h3>
                  <Badge tone={available === undefined ? 'neutral' : available ? 'success' : 'danger'}>{available === undefined ? 'Unknown' : available ? 'Available' : 'Unavailable'}</Badge>
                </div>
                <p className={styles.notes}>{harness.notes ?? harness.description ?? 'Uses the locally installed CLI and its provider configuration.'}</p>
                <p className={styles.binary}>{harness.binary ?? harness.version ?? (available ? 'Installed' : 'Not found on PATH')}</p>
                {Boolean(harness.efforts?.length) && (
                  <div className={styles.efforts}>
                    {harness.efforts?.map((effort) => (
                      <Tag key={effort}>{effort}</Tag>
                    ))}
                  </div>
                )}
                {harness.error && <p className={styles.error}>{harness.error}</p>}
              </Panel>
            );
          })}
        </div>
      ) : (
        <Panel>
          <EmptyState icon="harnesses" title="No harness metadata" description="Check the server configuration for enabled CLI adapters." />
        </Panel>
      )}

      <SectionTitle title="Saved model profiles" count={profiles.length} />
      <Panel>
        {profiles.length ? (
          <Table>
            <thead>
              <tr>
                <th>Profile</th>
                <th>Harness</th>
                <th>Model</th>
                <th>Reasoning effort</th>
                <th className="num">Runs</th>
              </tr>
            </thead>
            <tbody>
              {profiles.map((profile) => (
                <tr key={profile.id}>
                  <td>
                    <CellText primary={profile.name ?? `${profile.model} · ${effortLabel(profile.effort)}`} secondary={<span className="mono">{profile.id}</span>} />
                  </td>
                  <td className="mono">{profile.harness}</td>
                  <td className="mono">{profile.model}</td>
                  <td>{effortLabel(profile.effort)}</td>
                  <td className="num mono">{runs.filter((run) => run.profile_id === profile.id).length}</td>
                </tr>
              ))}
            </tbody>
          </Table>
        ) : (
          <EmptyState icon="harnesses" title="No saved profiles" description="Use a custom harness, model, and effort when starting a run." />
        )}
      </Panel>
      <Footnote>Available means the executable was detected. It does not guarantee credentials, model access, or a successful run.</Footnote>
    </>
  );
}
