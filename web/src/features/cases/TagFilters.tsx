import clsx from 'clsx';
import type { Case } from '../../api/types';
import { Checkbox } from '../../components/ui/Field';
import { Icon } from '../../components/ui/Icon';
import { FILTER_TAGS } from '../../lib/cases';
import styles from './TagFilters.module.css';

interface TagFiltersProps {
  cases: Case[];
  selected: ReadonlySet<string>;
  onToggle: (tag: string) => void;
  excludeInternal: boolean;
  onExcludeInternalChange: (value: boolean) => void;
}

export function TagFilters({ cases, selected, onToggle, excludeInternal, onExcludeInternalChange }: TagFiltersProps) {
  return (
    <div className={styles.filters}>
      <span className={styles.label}>Tags</span>
      <div className={styles.chips}>
        {FILTER_TAGS.map(({ tag, label }) => {
          const active = selected.has(tag);
          return (
            <button
              key={tag}
              type="button"
              className={clsx(styles.chip, active && styles.selected, tag === 'internal-data' && styles.sensitive)}
              aria-pressed={active}
              data-tag={tag}
              onClick={() => onToggle(tag)}
            >
              {active && <Icon name="check" size={11} />}
              {label}
              <span className={styles.count}>{cases.filter((item) => item.tags?.includes(tag)).length}</span>
            </button>
          );
        })}
      </div>
      <Checkbox label="Exclude internal data" checked={excludeInternal} onChange={(event) => onExcludeInternalChange(event.target.checked)} />
    </div>
  );
}
