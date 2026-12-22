import { AnnotationEditorType, AnnotationMode, GlobalWorkerOptions, PasswordException, getDocument } from 'pdfjs-dist';
import workerUrl from 'pdfjs-dist/build/pdf.worker.min.mjs?url';
import { EventBus, PDFLinkService, PDFViewer } from 'pdfjs-dist/web/pdf_viewer.mjs';
import 'pdfjs-dist/web/pdf_viewer.css';
import './reader.css';

GlobalWorkerOptions.workerSrc = workerUrl;

const status = document.querySelector<HTMLParagraphElement>('#status')!;
const fieldset = document.querySelector<HTMLFieldSetElement>('fieldset')!;
const previous = document.querySelector<HTMLButtonElement>('#previous')!;
const next = document.querySelector<HTMLButtonElement>('#next')!;
const number = document.querySelector<HTMLInputElement>('#number')!;
const zoom = document.querySelector<HTMLSelectElement>('#zoom')!;
const download = document.querySelector<HTMLAnchorElement>('#download')!;

function showError(message: string) {
  fieldset.disabled = true;
  status.hidden = false;
  status.setAttribute('role', 'alert');
  status.textContent = message;
}

async function openDocument() {
  const file = new URLSearchParams(location.search).get('file') ?? '';
  const source = new URL(file, location.origin);
  // Never use the control server, an external URL, or another local service as a PDF source.
  if (location.pathname !== '/pdf-reader/' || !file.startsWith('/') || source.origin !== location.origin ||
      source.username || source.password || source.search || source.hash || !/^\/(?:artifacts|evidence)\/[^/]+\/.+/.test(source.pathname)) {
    showError('Choose a saved PDF from the Hardcase artifact list.');
    return;
  }
  download.href = source.href;
  download.hidden = false;
  const asset = (dir: string) => new URL(`./${dir}/`, location.href).href;
  const task = getDocument({
    url: source.href, withCredentials: false, enableXfa: false,
    cMapUrl: asset('cmaps'), standardFontDataUrl: asset('standard_fonts'), wasmUrl: asset('wasm'), iccUrl: asset('iccs'),
  });
  window.addEventListener('pagehide', () => void task.destroy(), { once: true });
  const doc = await task.promise;
  const bus = new EventBus();
  const links = new PDFLinkService({ eventBus: bus, ignoreDestinationZoom: true });
  links.externalLinkEnabled = false;
  const viewer = new PDFViewer({
    container: document.querySelector<HTMLDivElement>('#scroll')!, eventBus: bus, linkService: links,
    annotationEditorMode: AnnotationEditorType.DISABLE, annotationMode: AnnotationMode.ENABLE,
    enableAutoLinking: false, imageResourcesPath: asset('web/images'),
  });
  links.setViewer(viewer);
  links.setDocument(doc);
  document.querySelector('#total')!.textContent = String(doc.numPages);
  number.max = String(doc.numPages);
  function showPage() {
    const page = viewer.currentPageNumber;
    number.value = String(page);
    previous.disabled = page === 1;
    next.disabled = page === doc.numPages;
  }
  function jump() {
    const page = number.valueAsNumber;
    if (Number.isInteger(page) && page >= 1 && page <= doc.numPages) viewer.currentPageNumber = page;
    showPage();
  }
  previous.onclick = () => viewer.currentPageNumber--;
  next.onclick = () => viewer.currentPageNumber++;
  number.onchange = jump;
  number.onkeydown = (event) => { if (event.key === 'Enter') jump(); };
  zoom.onchange = () => { viewer.currentScaleValue = zoom.value; };
  bus.on('pagechanging', showPage);
  bus.on('pagesinit', () => {
    fieldset.disabled = false;
    viewer.currentScaleValue = zoom.value;
    showPage();
  });
  bus.on('pagerendered', ({ error }: { error?: unknown }) => {
    if (error) {
      status.hidden = false;
      status.textContent = 'This page could not be drawn. Try another page or download the original PDF.';
    } else {
      status.hidden = true;
    }
  });
  viewer.setDocument(doc);
  const resize = new ResizeObserver(() => {
    if (!fieldset.disabled && zoom.value.startsWith('page-')) viewer.currentScaleValue = zoom.value;
  });
  resize.observe(viewer.container);
}

void openDocument().catch((error: unknown) => {
  showError(error instanceof PasswordException ? 'This PDF needs a password. Open the original to unlock it.' : 'This PDF could not be opened. The saved file may be missing or damaged.');
});
