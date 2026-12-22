// Display formatting. Unknown values stay visibly unknown; they never become zero.

export function finiteNumber(value: unknown): number | null {
  if (value === null || value === undefined || value === '') return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

export function reportedNumber(value: unknown): number | null {
  const number = finiteNumber(value);
  return number !== null && number >= 0 && (typeof value === 'number' || typeof value === 'string') ? number : null;
}

export const plural = (count: number, word: string, pluralWord = `${word}s`) =>
  `${count.toLocaleString()} ${count === 1 ? word : pluralWord}`;

export const exactCount = (value: unknown, fallback = 'Not reported') => {
  const number = reportedNumber(value);
  return number === null ? fallback : new Intl.NumberFormat('en-US', { maximumFractionDigits: 20 }).format(number);
};

export const compact = (value: unknown) => {
  const number = finiteNumber(value);
  return number === null
    ? '—'
    : new Intl.NumberFormat('en', { notation: 'compact', maximumFractionDigits: 1 }).format(number);
};

export const money = (value: unknown) => {
  const number = finiteNumber(value);
  if (number === null) return 'Unknown';
  return new Intl.NumberFormat('en-US', {
    style: 'currency',
    currency: 'USD',
    minimumFractionDigits: 2,
    maximumFractionDigits: number > 0 && number < 0.01 ? 4 : 2,
  }).format(number);
};

export const bytes = (value: unknown) => {
  const number = finiteNumber(value);
  if (number === null) return 'Size unknown';
  const units = [
    [1073741824, 'GB'],
    [1048576, 'MB'],
    [1024, 'KB'],
  ] as const;
  for (const [size, unit] of units) if (number >= size) return `${(number / size).toFixed(1)} ${unit}`;
  return `${number} B`;
};

export const date = (value: string | null | undefined) => {
  const parsed = value ? new Date(value) : null;
  return parsed && !Number.isNaN(parsed.getTime())
    ? parsed.toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })
    : '—';
};

export const duration = (value: unknown) => {
  const seconds = finiteNumber(value);
  if (seconds === null) return '—';
  if (seconds < 60) return `${Math.round(seconds)}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ${Math.floor(seconds % 60)}s`;
  return `${Math.floor(seconds / 3600)}h ${Math.floor((seconds % 3600) / 60)}m`;
};

export const budget = (value: unknown) => {
  const seconds = finiteNumber(value);
  if (seconds === null) return 'Harness default';
  if (seconds % 3600 === 0) return `${seconds / 3600}h`;
  return seconds % 60 === 0 ? `${seconds / 60}m` : duration(seconds);
};

export const nativeDuration = (milliseconds: unknown) => {
  const value = reportedNumber(milliseconds);
  if (value === null) return 'Not reported';
  const total = Math.round(value);
  const hours = Math.floor(total / 3600000);
  const minutes = Math.floor((total % 3600000) / 60000);
  const seconds = Number(((total % 60000) / 1000).toFixed(3));
  return `${hours ? `${hours}h ` : ''}${hours || minutes ? `${minutes}m ` : ''}${seconds}s`;
};

export const percentage = (value: unknown, digits = 1) => {
  const number = finiteNumber(value);
  return number === null ? 'Unknown' : `${number.toFixed(digits)}%`;
};

export const shortId = (id: string | undefined) => {
  const value = String(id ?? '');
  return value.length > 16 ? value.slice(-10) : value;
};

/** `baseten/zai-org/GLM-5.3` reads as `GLM-5.3`; the full identifier stays in tooltips. */
export const shortModel = (model: string | undefined) => {
  const value = String(model || 'Unknown model');
  return value.split('/').pop() || value;
};

export const effortLabel = (effort: string | undefined) =>
  effort ? effort.replace(/_/g, ' ') : 'default effort';

export const statusLabel = (status: string | undefined) => String(status ?? 'unknown').replace(/_/g, ' ');
