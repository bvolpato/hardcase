import type { ConversationEntry, Run } from '../api/types';

export type ToolStatus = 'running' | 'completed' | 'failed' | 'unknown';

export interface ViewEntry {
  key: string;
  role: ConversationEntry['role'];
  text: string;
  toolName: string;
  toolInput: string;
  toolOutput: string;
  toolStatus: ToolStatus;
  timestamp: string;
  raw: string;
  truncated: boolean;
}

export interface ConversationView {
  entries: ViewEntry[];
  source: string;
  truncated: boolean;
  warnings: string[];
  eventsRead: number | null;
  hiddenEvents: number | null;
}

const ROLES = new Set(['user', 'assistant', 'tool', 'status']);
const TOOL_STATUSES = new Set(['running', 'completed', 'failed']);

export function conversationView(run: Run): ConversationView {
  const saved = run.conversation;
  const records = saved?.version === 1 && Array.isArray(saved.entries) ? saved.entries : [];
  const occurrences = new Map<string, number>();
  const entries: ViewEntry[] = [];
  records.forEach((entry, index) => {
    if (!entry || !ROLES.has(entry.role)) return;
    const text = typeof entry.text === 'string' ? entry.text : '';
    if (!text.trim() && entry.role !== 'tool') return;
    const id = entry.id || `entry-${index}`;
    const occurrence = occurrences.get(id) ?? 0;
    occurrences.set(id, occurrence + 1);
    entries.push({
      key: `${id}:${occurrence}`,
      role: entry.role,
      text,
      toolName: entry.tool_name ?? '',
      toolInput: entry.tool_input ?? '',
      toolOutput: entry.tool_output ?? '',
      toolStatus: TOOL_STATUSES.has(String(entry.tool_status)) ? (entry.tool_status as ToolStatus) : 'unknown',
      timestamp: entry.timestamp ?? '',
      raw: entry.raw ?? '',
      truncated: entry.truncated === true,
    });
  });
  return {
    entries,
    source: saved?.source ?? 'Conversation not recorded',
    truncated: saved?.truncated === true,
    warnings: [...new Set((saved?.warnings ?? []).filter((warning) => warning.trim()))],
    eventsRead: typeof saved?.events_read === 'number' ? saved.events_read : null,
    hiddenEvents: typeof saved?.hidden_events === 'number' ? saved.hidden_events : null,
  };
}

/** One readable line for a tool call: its command, path, or query when the input is JSON. */
export function toolSummary(entry: ViewEntry): string {
  let value = entry.toolInput.trim();
  if (value) {
    try {
      const parsed = JSON.parse(value) as Record<string, unknown>;
      const field = ['command', 'cmd', 'command_line', 'file_path', 'path', 'filename', 'query', 'pattern']
        .map((key) => parsed[key])
        .find((item) => typeof item === 'string' || (Array.isArray(item) && item.every((part) => typeof part === 'string')));
      value = Array.isArray(field) ? field.join(' ') : typeof field === 'string' ? field : '';
    } catch {
      // A plain command or filename.
    }
  }
  const line = (value || entry.text).trim().split(/\r?\n/).find((part) => part.trim()) ?? '';
  return line.length > 180 ? `${line.slice(0, 180)}…` : line;
}
