import { readFileSync, readdirSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { defineConfig } from 'vite';

const pdfjs = dirname(fileURLToPath(import.meta.resolve('pdfjs-dist/package.json')));

// The read-only server ships this reader separately. Opening the workbench does not load PDF.js.
export default defineConfig({
  root: 'pdf-reader',
  base: './',
  build: { outDir: '../../static/pdf-reader', emptyOutDir: true },
  plugins: [{
    name: 'offline-pdf-resources',
    generateBundle() {
      const copy = (fileName) => this.emitFile({ type: 'asset', fileName, source: readFileSync(join(pdfjs, fileName)) });
      copy('LICENSE');
      for (const dir of ['cmaps', 'standard_fonts', 'iccs', 'wasm']) {
        for (const name of readdirSync(join(pdfjs, dir)).sort()) {
          // The reader does not run scripts embedded in PDFs.
          if (!name.startsWith('quickjs-')) copy(`${dir}/${name}`);
        }
      }
      for (const name of readdirSync(join(pdfjs, 'web/images')).sort()) {
        if (name.startsWith('annotation-')) copy(`web/images/${name}`);
      }
    },
  }],
});
