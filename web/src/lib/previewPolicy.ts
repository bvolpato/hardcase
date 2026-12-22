// HTML previews run in sandboxed iframes. allow-same-origin is granted only for files served by the
// separate, read-only artifact origin, never for the control origin that holds the session token.

export const RESTRICTED_SANDBOX = 'allow-scripts allow-forms allow-downloads';
const LOOPBACK = new Set(['127.0.0.1', 'localhost', '[::1]']);
const port = (url: URL) => url.port || (url.protocol === 'https:' ? '443' : '80');

function httpUrl(value: unknown): URL | null {
  if (typeof value !== 'string' || !/^https?:\/\//i.test(value) || /[\u0000-\u0020\u007f\\]/.test(value)) return null;
  try {
    const url = new URL(value);
    const authority = value.split('://')[1]?.split(/[/?#]/, 1)[0] ?? '';
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || authority.includes('@') || Number(port(url)) < 1) {
      return null;
    }
    return url;
  } catch {
    return null;
  }
}

export function trustedArtifactOrigin(value: unknown, controlUrl: unknown): string {
  const artifact = httpUrl(value);
  const control = httpUrl(controlUrl);
  if (!artifact || !control || !LOOPBACK.has(artifact.hostname) || !LOOPBACK.has(control.hostname)) return '';
  if (artifact.origin === control.origin || port(artifact) === port(control)) return '';
  if (value !== artifact.origin && value !== `${artifact.origin}/`) return '';
  return artifact.origin;
}

function trustedArchiveUrl(value: unknown, configuredOrigin: unknown, controlUrl: unknown): URL | null {
  const trusted = trustedArtifactOrigin(configuredOrigin, controlUrl);
  const artifact = httpUrl(value);
  return trusted && artifact?.origin === trusted && /^\/(?:artifacts|evidence)\/[^/]+\/.+/.test(artifact.pathname) ? artifact : null;
}

export function pdfReaderUrl(value: unknown, configuredOrigin: unknown, controlUrl: unknown): string {
  const artifact = trustedArchiveUrl(value, configuredOrigin, controlUrl);
  if (!artifact) return '';
  const reader = new URL('/pdf-reader/', artifact.origin);
  reader.searchParams.set('file', artifact.pathname);
  return reader.href;
}

export function sandboxFor(value: unknown, configuredOrigin: unknown, controlUrl: unknown, enabled: unknown = false): string {
  if (enabled !== true || !trustedArchiveUrl(value, configuredOrigin, controlUrl)) return RESTRICTED_SANDBOX;
  // Only the isolated artifact origin can retain its origin and open print dialogs.
  return `${RESTRICTED_SANDBOX} allow-same-origin allow-modals`;
}
