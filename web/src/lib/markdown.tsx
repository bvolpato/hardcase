import { Fragment, type ReactNode } from 'react';

// A deliberately small Markdown subset for case briefs and assistant messages. It builds React
// elements, so model or case text is never injected as HTML.

const FRONTMATTER = /^---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$)/;
const INLINE = /`([^`]+)`|\*\*([^*]+)\*\*|\*([^*]+)\*/g;

function inline(text: string): ReactNode[] {
  const nodes: ReactNode[] = [];
  let last = 0;
  for (const match of text.matchAll(INLINE)) {
    if (match.index > last) nodes.push(text.slice(last, match.index));
    const [, code, strong, emphasis] = match;
    const key = match.index;
    if (code !== undefined) nodes.push(<code key={key}>{code}</code>);
    else if (strong !== undefined) nodes.push(<strong key={key}>{strong}</strong>);
    else nodes.push(<em key={key}>{emphasis}</em>);
    last = match.index + match[0].length;
  }
  if (last < text.length) nodes.push(text.slice(last));
  return nodes;
}

export function renderMarkdown(source: string, stripFrontmatter = true): ReactNode[] {
  const lines = (stripFrontmatter ? source.replace(FRONTMATTER, '') : source).split(/\r?\n/);
  const blocks: ReactNode[] = [];
  let paragraph: string[] = [];
  // Declared with a cast so control-flow analysis does not narrow it to null; the flush helpers reassign it.
  let list = null as { ordered: boolean; items: string[] } | null;
  let code: string[] | null = null;

  const flushParagraph = () => {
    if (!paragraph.length) return;
    blocks.push(
      <p key={blocks.length}>
        {paragraph.map((line, index) => (
          <Fragment key={index}>
            {index > 0 && <br />}
            {inline(line)}
          </Fragment>
        ))}
      </p>,
    );
    paragraph = [];
  };
  const flushList = () => {
    if (!list) return;
    const items = list.items.map((item, index) => <li key={index}>{inline(item)}</li>);
    blocks.push(list.ordered ? <ol key={blocks.length}>{items}</ol> : <ul key={blocks.length}>{items}</ul>);
    list = null;
  };
  const flush = () => {
    flushParagraph();
    flushList();
  };
  const flushCode = (content: string[]) => blocks.push(<pre key={blocks.length}><code>{content.join('\n')}</code></pre>);

  for (const line of lines) {
    if (/^\s*```/.test(line)) {
      flush();
      if (code) flushCode(code);
      code = code ? null : [];
      continue;
    }
    if (code) {
      code.push(line);
      continue;
    }
    if (!line.trim()) {
      flush();
      continue;
    }
    const heading = /^(#{1,6})\s+(.+)/.exec(line);
    if (heading) {
      flush();
      const level = Math.min(heading[1]?.length ?? 1, 3);
      const content = inline(heading[2] ?? '');
      blocks.push(level === 1 ? <h1 key={blocks.length}>{content}</h1> : level === 2 ? <h2 key={blocks.length}>{content}</h2> : <h3 key={blocks.length}>{content}</h3>);
      continue;
    }
    if (/^\s*([-*_])\1{2,}\s*$/.test(line)) {
      flush();
      blocks.push(<hr key={blocks.length} />);
      continue;
    }
    const bullet = /^\s*(?:([-*+])|\d+[.)])\s+(.+)/.exec(line);
    if (bullet) {
      flushParagraph();
      const ordered = !bullet[1];
      if (list?.ordered !== ordered) {
        flushList();
        list = { ordered, items: [] };
      }
      list.items.push(bullet[2] ?? '');
      continue;
    }
    if (/^>\s?/.test(line)) {
      flush();
      blocks.push(<blockquote key={blocks.length}>{inline(line.replace(/^>\s?/, ''))}</blockquote>);
      continue;
    }
    flushList();
    paragraph.push(line);
  }
  flush();
  if (code) flushCode(code);
  return blocks;
}
