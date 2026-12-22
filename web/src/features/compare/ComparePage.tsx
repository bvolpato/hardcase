import type { Overview } from '../../api/types';
import { OverviewGate } from '../../components/OverviewGate';
import { Button } from '../../components/ui/Button';
import { PageHeader } from '../../components/ui/Content';
import { useDocumentTitle } from '../../hooks/useDocumentTitle';
import { useUrlState } from '../../hooks/useUrlState';
import { comparisonView } from '../../lib/compare';
import { AttemptCompare } from './AttemptCompare';
import { ModelCompare } from './ModelCompare';
import { VideoCompare } from './VideoCompare';
import styles from './Compare.module.css';

export function ComparePage() {
  useDocumentTitle('Compare');
  return <OverviewGate>{(data) => <Compare data={data} />}</OverviewGate>;
}

/** The page header and the switch between the two comparisons; each view owns its own URL state. */
function Compare({ data }: { data: Overview }) {
  const [params, update] = useUrlState();
  const view = comparisonView(params);
  const models = view === 'models';
  const hasThird = params.has('c');
  return (
    <>
      <PageHeader
        title="Compare"
        description={
          view === 'video'
            ? 'Compare two to four models in a video. Rendering uses saved runs and makes no model calls.'
            : models
            ? 'Compare two models across every case, with their saved output, time, and costs. No invented quality score.'
            : 'Compare attempts side by side with their saved output and costs. No invented quality score.'
        }
        actions={
          <>
            <div className={styles.views} role="group" aria-label="Comparison view">
              <Button size="sm" variant={models ? 'soft' : 'ghost'} aria-pressed={models} onClick={() => update({ view: 'models' })}>
                Models
              </Button>
              <Button size="sm" variant={view === 'attempts' ? 'soft' : 'ghost'} aria-pressed={view === 'attempts'} onClick={() => update({ view: 'attempts' })}>
                Attempts
              </Button>
              <Button size="sm" variant={view === 'video' ? 'soft' : 'ghost'} aria-pressed={view === 'video'} onClick={() => update({ view: 'video' })}>
                Video
              </Button>
            </div>
            {view === 'attempts' && (
              <Button variant="ghost" onClick={() => update({ view: 'attempts', c: hasThird ? null : 'auto' })}>
                {hasThird ? 'Remove third attempt' : 'Add third attempt'}
              </Button>
            )}
          </>
        }
      />
      {view === 'video' ? <VideoCompare data={data} /> : models ? <ModelCompare data={data} /> : <AttemptCompare data={data} />}
    </>
  );
}
