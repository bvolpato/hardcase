import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { RouterProvider } from 'react-router';
import { createAppRouter } from './app/router';
import { ToastProvider } from './components/ui/Toast';
import './styles/global.css';

/** Earlier builds linked `#runs/<id>`; the router expects `#/runs/<id>`. */
function normalizeLegacyHash() {
  const { hash, pathname, search } = window.location;
  if (!hash || hash.startsWith('#/')) return;
  const path = hash.slice(1).replace(/^overview(?=\/|$)/, '');
  window.history.replaceState(window.history.state, '', `${pathname}${search}#/${path}`);
}

normalizeLegacyHash();
// Registered before the router so a legacy link is rewritten before the router reads the location.
window.addEventListener('popstate', normalizeLegacyHash);

const queryClient = new QueryClient({
  defaultOptions: { queries: { retry: 1, refetchOnWindowFocus: true } },
});

const root = document.getElementById('root');
if (!root) throw new Error('Missing #root element');

createRoot(root).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <ToastProvider>
        <RouterProvider router={createAppRouter()} />
      </ToastProvider>
    </QueryClientProvider>
  </StrictMode>,
);
