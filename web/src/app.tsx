import { lazy, Suspense, useEffect, useState } from 'react';
import { ErrorBoundary } from 'react-error-boundary';
import { createBrowserRouter, Navigate, Outlet, RouterProvider, useLocation } from 'react-router-dom';
import { authApi } from '@/api/auth';
import { ApiError, onUnauthorized } from '@/api/request';
import { ErrorFallback } from '@/components/ErrorFallback';
import { Layout } from '@/components/Layout';
import LoginGate, { AccessDenied, SetupGate } from '@/components/LoginGate';

// 所有页面按路由拆分：首屏与登录页不再一次性加载所有页面的代码，发版后只更新改动页面的 chunk。
const DashboardPage = lazy(() => import('@/pages/DashboardPage/DashboardPage'));
const InboxPage = lazy(() => import('@/pages/InboxPage/InboxPage'));
const TasksPage = lazy(() => import('@/pages/TasksPage/TasksPage'));
const LibraryPage = lazy(() => import('@/pages/LibraryPage/LibraryPage'));
const NotFoundPage = lazy(() => import('@/pages/NotFoundPage/NotFoundPage'));
const StatsPage = lazy(() => import('@/pages/StatsPage/StatsPage'));
const SettingsPage = lazy(() => import('@/pages/ConfigPage/SettingsPage'));
const PluginsPage = lazy(() => import('@/pages/ConfigPage/PluginsPage'));
const StoragePage = lazy(() => import('@/pages/StoragePage/StoragePage'));
const LogsPage = lazy(() => import('@/pages/LogsPage/LogsPage'));
const SubscriptionsPage = lazy(() => import('@/pages/SubscriptionsPage/SubscriptionsPage'));
const UpdatePage = lazy(() => import('@/pages/UpdatePage/UpdatePage'));

/** 根路由：还没有设置登录密码时先显示设置密码页（首次部署）；开启了密码且未登录时，任何地址都显示登录页；
 *  登录后回到原来的页面。服务端拒绝访问时整页说明原因。页面渲染出错时显示 ErrorFallback（换了地址自动重试）。 */
function Root() {
  const [needAuth, setNeedAuth] = useState<boolean | null>(null);
  const [authRequired, setAuthRequired] = useState(false);
  const [setup, setSetup] = useState<{ blocked: string | null } | null>(null);
  const [denied, setDenied] = useState('');
  const { pathname } = useLocation();

  useEffect(() => {
    authApi.status()
      .then((s) => {
        setAuthRequired(Boolean(s.auth_required));
        if (s.setup_required) setSetup({ blocked: s.setup_blocked ?? null });
        setNeedAuth(s.auth_required && !s.authenticated);
      })
      .catch((e: unknown) => {
        if (e instanceof ApiError && e.status === 403) setDenied(e.message);
        setNeedAuth(false);
      });
  }, []);

  // 会话失效（如改了密码、会话过期）：回到登录页，控制台各页面卸载后不再轮询
  useEffect(() => onUnauthorized(() => setNeedAuth(true)), []);

  if (denied) return <AccessDenied message={denied} />;
  if (setup) {
    return <SetupGate blocked={setup.blocked} onDone={() => { setSetup(null); setAuthRequired(true); setNeedAuth(false); }}
      onExisting={() => { setSetup(null); setAuthRequired(true); setNeedAuth(true); }} />;
  }
  if (needAuth === null) return null;
  return (
    <ErrorBoundary FallbackComponent={ErrorFallback} resetKeys={[pathname]}>
      {needAuth
        ? <LoginGate onOk={() => { setAuthRequired(true); setNeedAuth(false); }} />
        : <Outlet context={{ authRequired }} />}
    </ErrorBoundary>
  );
}

// 数据路由：设置页离开前确认未保存的修改要用到 useBlocker。
const router = createBrowserRouter([{
  element: <Root />,
  children: [
    {
      path: '/',
      element: <Layout />,
      children: [
        { index: true, element: <Navigate to="/dashboard" replace /> },
        { path: 'dashboard', element: <DashboardPage /> },
        { path: 'inbox', element: <InboxPage /> },
        { path: 'tasks', element: <TasksPage /> },
        { path: 'config', element: <SettingsPage /> },
        { path: 'extensions', element: <PluginsPage /> },
        { path: 'logs', element: <LogsPage /> },
        { path: 'storage', element: <StoragePage /> },
        { path: 'stats', element: <StatsPage /> },
        { path: 'library', element: <LibraryPage /> },
        { path: 'subscriptions', element: <SubscriptionsPage /> },
        { path: 'update', element: <UpdatePage /> },
      ],
    },
    { path: '*', element: <Suspense fallback={null}><NotFoundPage /></Suspense> },
  ],
}], { basename: import.meta.env.BASE_URL });

export default function App() {
  return <RouterProvider router={router} />;
}
