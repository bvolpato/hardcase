import clsx from 'clsx';
import { useMemo } from 'react';
import { renderMarkdown } from '../../lib/markdown';
import styles from './Markdown.module.css';

interface MarkdownProps {
  source: string;
  stripFrontmatter?: boolean;
  compact?: boolean;
  fallback?: string;
}

export function Markdown({ source, stripFrontmatter = true, compact = false, fallback = '' }: MarkdownProps) {
  const blocks = useMemo(() => renderMarkdown(source, stripFrontmatter), [source, stripFrontmatter]);
  return <div className={clsx(styles.markdown, compact && styles.compact)}>{blocks.length ? blocks : fallback && <p>{fallback}</p>}</div>;
}
