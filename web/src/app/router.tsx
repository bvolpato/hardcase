import { createHashRouter } from 'react-router';
import { CaseDetailPage } from '../features/cases/CaseDetailPage';
import { CasesPage } from '../features/cases/CasesPage';
import { ComparePage } from '../features/compare/ComparePage';
import { CostsPage } from '../features/costs/CostsPage';
import { HarnessesPage } from '../features/harnesses/HarnessesPage';
import { ResultsPage } from '../features/results/ResultsPage';
import { RunDetailPage } from '../features/runs/RunDetailPage';
import { RunsPage } from '../features/runs/RunsPage';
import { AppShell } from './AppShell';
import { NotFound, RouteError } from './RouteError';

// Hash routing keeps every view addressable while FastAPI serves a single index.html.
export const createAppRouter = () =>
  createHashRouter([
    {
      path: '/',
      element: <AppShell />,
      errorElement: <RouteError />,
      children: [
        { index: true, element: <ResultsPage /> },
        { path: 'cases', element: <CasesPage /> },
        { path: 'cases/:caseId', element: <CaseDetailPage /> },
        { path: 'runs', element: <RunsPage /> },
        { path: 'runs/:runId', element: <RunDetailPage /> },
        { path: 'compare', element: <ComparePage /> },
        { path: 'costs', element: <CostsPage /> },
        { path: 'harnesses', element: <HarnessesPage /> },
        { path: '*', element: <NotFound /> },
      ],
    },
  ]);
