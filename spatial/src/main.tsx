import { lazy, StrictMode, Suspense } from 'react';
import { createRoot } from 'react-dom/client';
import V3App from './V3App';
const V1 = lazy(() => import('./FieldStudio'));
const V2 = lazy(() => import('./V2App'));
const V4 = lazy(() => import('./V4Showcase'));
const version = new URLSearchParams(location.search).get('version');

createRoot(document.getElementById('root')!).render(<StrictMode>{version==='1'
  ? <Suspense fallback={<p>正在打开 V1…</p>}><V1 /></Suspense> : version==='2'
  ? <Suspense fallback={<p>正在打开 V2…</p>}><V2 /></Suspense> : version==='4'
  ? <Suspense fallback={<p>正在打开 V4.0 展示页…</p>}><V4 /></Suspense> : <V3App />}</StrictMode>);
