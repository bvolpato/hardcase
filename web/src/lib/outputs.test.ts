import { expect, test } from 'vitest';
import { artifactKind } from './outputs';

test('PDFs get a document preview even when older archives lack a MIME type or extension', () => {
  expect(artifactKind({ mime_type: 'Application/PDF; version=1.7', name: 'report' })).toBe('pdf');
  expect(artifactKind({ mime: 'application/octet-stream', path: 'workspace/Book.PDF' })).toBe('pdf');
  expect(artifactKind({ kind: 'pdf' })).toBe('pdf');
  expect(artifactKind({ path: 'book.pdf.zip' })).toBe('file');
  expect(artifactKind({ path: 'book.pdf.png' })).toBe('image');
});
