import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { BrowserRouter, Navigate, Route, Routes } from 'react-router-dom';
import { AuthProvider } from './auth/AuthContext';
import { ProtectedRoute } from './auth/ProtectedRoute';
import { RoleRoute } from './auth/RoleRoute';
import { AppLayout } from './components/AppLayout';
import { ADMIN_ONLY_ROLES, NAVIGATION_ITEMS } from './config/navigation';
import { LoginPage } from './pages/LoginPage';
import { PlaceholderPage } from './pages/PlaceholderPage';
import { UnauthorizedPage } from './pages/UnauthorizedPage';

export function createAppQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
        refetchOnWindowFocus: false,
      },
    },
  });
}

export function AppRoutes() {
  const overviewItem = NAVIGATION_ITEMS.find((n) => n.id === 'overview')!;
  const centresItem = NAVIGATION_ITEMS.find((n) => n.id === 'centres')!;
  const alertsItem = NAVIGATION_ITEMS.find((n) => n.id === 'alerts')!;
  const reportsItem = NAVIGATION_ITEMS.find((n) => n.id === 'reports')!;
  const settingsItem = NAVIGATION_ITEMS.find((n) => n.id === 'settings')!;

  return (
    <Routes>
      <Route path="/login" element={<LoginPage />} />

      <Route element={<ProtectedRoute />}>
        <Route element={<AppLayout />}>
          <Route index element={<Navigate to="/overview" replace />} />
          <Route path="/overview" element={<PlaceholderPage item={overviewItem} />} />
          <Route path="/centres" element={<PlaceholderPage item={centresItem} />} />
          <Route path="/alerts" element={<PlaceholderPage item={alertsItem} />} />
          <Route path="/reports" element={<PlaceholderPage item={reportsItem} />} />
          <Route path="/unauthorized" element={<UnauthorizedPage />} />

          <Route element={<RoleRoute allowedRoles={ADMIN_ONLY_ROLES} featureLabel="Settings" />}>
            <Route path="/settings" element={<PlaceholderPage item={settingsItem} />} />
          </Route>
        </Route>
      </Route>

      <Route path="*" element={<Navigate to="/overview" replace />} />
    </Routes>
  );
}

const defaultQueryClient = createAppQueryClient();

export default function App() {
  return (
    <QueryClientProvider client={defaultQueryClient}>
      <AuthProvider>
        <BrowserRouter>
          <AppRoutes />
        </BrowserRouter>
      </AuthProvider>
    </QueryClientProvider>
  );
}
