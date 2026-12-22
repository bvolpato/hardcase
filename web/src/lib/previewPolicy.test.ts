import { expect, test } from 'vitest';
import { RESTRICTED_SANDBOX, pdfReaderUrl, sandboxFor, trustedArtifactOrigin } from './previewPolicy';

const control = 'http://127.0.0.1:8420/#/runs/example';
const origin = 'http://127.0.0.1:8421';
const artifact = `${origin}/artifacts/run/workspace/page.html`;
const retained = `${RESTRICTED_SANDBOX} allow-same-origin allow-modals`;

test('the PDF reader receives only a saved path from the separate artifact origin', () => {
  for (const group of ['artifacts', 'evidence']) {
    const path = `/${group}/run/Field%20guide%20%231.pdf`;
    const reader = new URL(pdfReaderUrl(origin + path, origin, control));
    expect(reader.origin + reader.pathname).toBe(`${origin}/pdf-reader/`);
    expect(reader.searchParams.get('file')).toBe(path);
  }
  for (const url of [`${origin}/api/session`, `${origin}/artifacts/r/../../api/session`, `${origin}/pdf-reader/`, `${origin.replace('8421', '8420')}/artifacts/r/a.pdf`, 'https://example.com/artifacts/r/a.pdf']) {
    expect(pdfReaderUrl(url, origin, control)).toBe('');
  }
});

test('the advertised, separate artifact origin enables modules and printing only on archive paths', () => {
  expect(trustedArtifactOrigin(`${origin}/`, control)).toBe(origin);
  expect(sandboxFor(artifact, origin, control, true)).toBe(retained);
  expect(sandboxFor(`${origin}/evidence/run/review/page.html`, origin, control, true)).toBe(retained);
  expect(sandboxFor(artifact, origin, 'http://localhost:8420/#/cases', true)).toBe(retained);
  expect(retained.split(' ').sort()).toEqual(['allow-downloads', 'allow-forms', 'allow-modals', 'allow-same-origin', 'allow-scripts']);
});

test('missing, false, or nonboolean server capability keeps the opaque-origin sandbox', () => {
  for (const enabled of [undefined, null, false, 0, 1, 'true', {}, []]) {
    expect(sandboxFor(artifact, origin, control, enabled)).toBe(RESTRICTED_SANDBOX);
  }
});

test('every loopback alias of the control port is rejected as a trusted artifact origin', () => {
  for (const controlHost of ['127.0.0.1', 'localhost', '[::1]']) {
    for (const artifactHost of ['127.0.0.1', 'localhost', '[::1]']) {
      const candidate = `http://${artifactHost}:8420`;
      expect(trustedArtifactOrigin(candidate, `http://${controlHost}:8420/`)).toBe('');
      expect(sandboxFor(`${candidate}/artifacts/run/page.html`, candidate, `http://${controlHost}:8420/`, true)).toBe(RESTRICTED_SANDBOX);
    }
  }
  expect(trustedArtifactOrigin('http://localhost', 'http://127.0.0.1/')).toBe('');
  expect(trustedArtifactOrigin('https://localhost:8420', control)).toBe('');
});

test('a valid advertised origin never extends to another loopback origin or the control plane', () => {
  for (const url of [
    'http://localhost:8421/artifacts/run/page.html',
    'http://127.0.0.1:8422/artifacts/run/page.html',
    'http://127.0.0.1:8420/artifacts/run/page.html',
    'https://127.0.0.1:8421/artifacts/run/page.html',
    'http://127.0.0.1.attacker.invalid:8421/artifacts/run/page.html',
    'https://example.com/artifacts/run/page.html',
  ]) {
    expect(sandboxFor(url, origin, control, true)).toBe(RESTRICTED_SANDBOX);
  }
});

test('missing, malformed, credentialed, and non-origin session values fail closed', () => {
  for (const configured of [
    undefined, null, {}, '', 'null', '/artifacts', 'javascript:alert(1)', 'file:///tmp/artifact', 'https://example.com',
    `${origin}/path`, `${origin}?q=1`, `${origin}#fragment`, ` ${origin}`, `${origin}\n`, 'http://user:pass@127.0.0.1:8421',
    'http://@127.0.0.1:8421', 'http://127.0.0.1:0', 'http://127.0.0.1:65536',
  ]) {
    expect(trustedArtifactOrigin(configured, control)).toBe('');
    expect(sandboxFor(artifact, configured, control, true)).toBe(RESTRICTED_SANDBOX);
  }
  for (const invalidControl of [undefined, '', 'not a URL', 'https://example.com']) {
    expect(sandboxFor(artifact, origin, invalidControl, true)).toBe(RESTRICTED_SANDBOX);
  }
});

test('unsafe or credentialed artifact URLs and non-archive paths never retain origin', () => {
  for (const url of [
    undefined, {}, '', '/artifacts/run/page.html', 'javascript:alert(1)', 'data:text/html,test', `blob:${origin}/id`, ` ${artifact}`,
    `${artifact}\n`, 'http://user:pass@127.0.0.1:8421/artifacts/run/page.html', 'http://@127.0.0.1:8421/artifacts/run/page.html',
    'http:\\127.0.0.1:8421\\artifacts\\run\\page.html', `${origin}/`, `${origin}/api/session`, `${origin}/static/index.html`,
    `${origin}/artifacts/run/../../api/session`, `${origin}/artifacts/run/`,
  ]) {
    expect(sandboxFor(url, origin, control, true)).toBe(RESTRICTED_SANDBOX);
  }
});
