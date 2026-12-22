import type { ReactNode } from 'react';
import type { Check, Run } from '../../api/types';
import { Badge, QaBadge, RunQaBadge } from '../../components/ui/Badge';
import { CodeBlock, Disclosure } from '../../components/ui/Content';
import { Notice } from '../../components/ui/Feedback';
import { Icon, type IconName } from '../../components/ui/Icon';
import { date, plural, statusLabel } from '../../lib/format';
import { browserChecks, checkPassed, contentChecks, qaCheckState, qaSummary } from '../../lib/qa';
import styles from './Checks.module.css';

const describe = (check: Check) => check.detail || check.message || check.description || check.error || '';

export function ChecksTab({ run }: { run: Run }) {
  const qa = qaSummary(run);
  const content = contentChecks(run);
  const browser = browserChecks(run);
  const counts = Object.entries(qa.counts)
    .filter(([, count]) => count)
    .map(([state, count]) => `${count} ${state.replace(/_/g, ' ')}`)
    .join(' · ');

  return (
    <div className={styles.checks}>
      <section className={styles.qaSummary} aria-label="Independent QA summary">
        <div className={styles.qaHeading}>
          <h3>Independent QA</h3>
          <RunQaBadge run={run} />
        </div>
        <p>{qa.checks.length ? `${plural(qa.checks.length, 'recorded check')} · ${counts}` : 'No Independent QA check is recorded.'}</p>
        {qa.scopes.length > 0 && (
          <p className={styles.scope}>
            <span>Scope:</span> {qa.scopes.join('; ')}
          </p>
        )}
      </section>

      {!content.length && !browser.length && !qa.checks.length && <Notice tone="info">No content, capture, or Independent QA checks are recorded for this attempt.</Notice>}

      {content.length > 0 && (
        <CheckGroup title="Content checks" explanation={run.validation?.scope}>
          {content.map((check, index) => (
            <CheckRow
              key={check.id ?? index}
              icon={checkPassed(check) ? 'check' : 'info'}
              title={check.name || check.id || check.type || 'Content check'}
              badge={
                <Badge tone={checkPassed(check) ? 'success' : check.passed === false || check.status === 'failed' ? 'danger' : 'neutral'}>
                  {statusLabel(check.status ?? (check.passed ? 'passed' : 'failed'))}
                </Badge>
              }
              detail={describe(check)}
            />
          ))}
        </CheckGroup>
      )}

      {qa.checks.length > 0 && (
        <CheckGroup title="Independent QA checks" explanation="Original scoped results and limits. Partial is not automatically a failure, and passed is not a whole-task verdict.">
          {qa.checks.map((check, index) => (
            <CheckRow
              key={check.id ?? index}
              icon={qaCheckState(check) === 'passed' ? 'check' : 'info'}
              title={check.name ?? 'Independent QA'}
              badge={<QaBadge state={qaCheckState(check)} />}
              scope={check.scope || 'Not recorded'}
              detail={describe(check)}
              record={check}
              recordLabel="Recorded details and limits"
            />
          ))}
        </CheckGroup>
      )}

      {browser.length > 0 && (
        <CheckGroup title="Browser and terminal captures" explanation="Health and capture checks only. They do not judge task quality.">
          {browser.map((check, index) => (
            <CheckRow
              key={check.id ?? index}
              icon="camera"
              title={`${check.source === 'terminal' ? 'Terminal capture' : 'Browser capture'} · ${date(check.checked_at)}`}
              badge={<Badge tone={check.status === 'passed' ? 'success' : check.status === 'failed' ? 'danger' : 'neutral'}>{statusLabel(check.status)}</Badge>}
              detail={check.error || check.message || check.detail || (check.url ? `Inspected ${check.url}` : 'Recorded browser inspection')}
              record={check}
              recordLabel="Inspection details"
            />
          ))}
        </CheckGroup>
      )}
    </div>
  );
}

function CheckGroup({ title, explanation, children }: { title: string; explanation?: string; children: ReactNode }) {
  return (
    <section className={styles.group}>
      <h3>{title}</h3>
      {explanation && <p className={styles.explanation}>{explanation}</p>}
      <div className={styles.list}>{children}</div>
    </section>
  );
}

interface CheckRowProps {
  icon: IconName;
  title: string;
  badge: ReactNode;
  detail: string;
  scope?: string;
  record?: Check;
  recordLabel?: string;
}

function CheckRow({ icon, title, badge, detail, scope, record, recordLabel }: CheckRowProps) {
  return (
    <div className={styles.row}>
      <Icon name={icon} size={15} />
      <div className={styles.rowBody}>
        <div className={styles.rowTitle}>
          <strong>{title}</strong>
          {badge}
        </div>
        {scope && <small className={styles.rowScope}>Scope: {scope}</small>}
        {detail && <small>{detail}</small>}
        {record && (
          <Disclosure summary={recordLabel}>
            <CodeBlock>{JSON.stringify(record, null, 2)}</CodeBlock>
          </Disclosure>
        )}
      </div>
    </div>
  );
}
