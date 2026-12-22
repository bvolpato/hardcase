import { memo, useMemo } from 'react';
import { Link, useNavigate } from 'react-router';
import type { Case, Run } from '../../api/types';
import { CheckBadges, RunStatusBadge } from '../../components/ui/Badge';
import { CellText, Table, tableStyles } from '../../components/ui/Table';
import { estimateBand, formatEstimate, reportedCost } from '../../lib/estimates';
import { compact, date, duration, effortLabel, exactCount, money, shortId, shortModel } from '../../lib/format';
import { runHeroes } from '../../lib/heroes';
import { elapsedSeconds } from '../../lib/runs';
import { HeroImage } from '../artifacts/HeroImage';
import styles from './Runs.module.css';

export function RunTable({ runs, cases }: { runs: Run[]; cases: Case[] }) {
  const navigate = useNavigate();
  const caseById = useMemo(() => new Map(cases.map((entry) => [entry.id, entry])), [cases]);
  return (
    <Table className={styles.runTable}>
      <thead>
        <tr>
          <th>Case</th>
          <th>Model</th>
          <th>Status</th>
          <th>Checks</th>
          <th className="num">Duration</th>
          <th className="num">Output tokens</th>
          <th className="num">Est. cost</th>
        </tr>
      </thead>
      <tbody>
        {runs.map((run) => (
          <RunRow key={run.id} run={run} item={caseById.get(run.case_id)} onOpen={navigate} />
        ))}
      </tbody>
    </Table>
  );
}

const RunRow = memo(function RunRow({
  run,
  item,
  onOpen,
}: {
  run: Run;
  item: Case | undefined;
  onOpen: (path: string) => void;
}) {
  const path = `/runs/${encodeURIComponent(run.id)}`;
  const title = run.case_title || item?.title || run.case_id || 'Untitled case';
  return (
    <tr
      className={tableStyles.clickable}
      data-run-id={run.id}
      onClick={(event) => {
        if (!(event.target as HTMLElement).closest('a, button')) onOpen(path);
      }}
    >
      <td>
        <div className={styles.caseCell}>
          <HeroImage variant="thumbnail" candidates={runHeroes(item, run)} fit={item?.hero_fit} label={`${title} from ${shortModel(run.model)}`} emptyLabel="No saved image" />
          <div>
            <CellText
              primary={<Link to={path}>{title}</Link>}
              secondary={
                <>
                  <span className="mono">{shortId(run.id)}</span> · {date(run.created_at)}
                  {run.retry_of && ' · retry'}
                </>
              }
            />
          </div>
        </div>
      </td>
      <td className={styles.modelCell}>
        <CellText primary={shortModel(run.model)} title={run.model} secondary={`${run.harness ?? 'Unknown'} · ${effortLabel(run.effort)}`} />
      </td>
      <td>
        <RunStatusBadge status={run.status} />
      </td>
      <td>
        <CheckBadges run={run} />
      </td>
      <td className="num mono nowrap">{duration(elapsedSeconds(run))}</td>
      <td className="num mono" title={`Input: ${exactCount(run.usage?.input_tokens)}; cached input: ${exactCount(run.usage?.cached_input_tokens)}. Input includes repeated and cached context.`}>
        <CellText primary={exactCount(run.usage?.output_tokens, '—')} secondary={`${compact(run.usage?.input_tokens)} input`} />
      </td>
      <td className="num mono nowrap" title="Estimated from editable model prices. A trailing + marks a partial estimate.">
        <CellText primary={formatEstimate(estimateBand(run))} secondary={`${money(reportedCost(run))} reported`} />
      </td>
    </tr>
  );
});
