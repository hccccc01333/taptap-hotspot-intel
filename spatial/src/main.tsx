import { lazy, StrictMode, Suspense } from 'react';
import { createRoot } from 'react-dom/client';
import V3App from './V3App';
const V1 = lazy(() => import('./FieldStudio'));
const V2 = lazy(() => import('./V2App'));
const V4Home = lazy(() => import('./V4Home'));
const V4Showcase = lazy(() => import('./V4Showcase'));
const params = new URLSearchParams(location.search);
const version = params.get('version');
const view = params.get('view');

// 默认入口是 V4 交付首页；证据页固定在 ?version=4&view=evidence（省略 version 时同样生效），
// V3 仍是 ?version=3 的回滚入口，V1 / V2 行为不变。
const v4 = view === 'evidence' && (version === null || version === '4')
  ? <Suspense fallback={<p>正在打开 V4 证据页…</p>}><V4Showcase /></Suspense>
  : <Suspense fallback={<p>正在打开 V4 交付首页…</p>}><V4Home /></Suspense>;

createRoot(document.getElementById('root')!).render(<StrictMode>{version==='1'
  ? <Suspense fallback={<p>正在打开 V1…</p>}><V1 /></Suspense> : version==='2'
  ? <Suspense fallback={<p>正在打开 V2…</p>}><V2 /></Suspense> : version==='3'
  ? <V3App /> : v4}</StrictMode>);
