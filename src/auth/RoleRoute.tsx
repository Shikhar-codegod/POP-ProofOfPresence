import { Outlet } from 'react-router-dom';
import { isRoleAllowed } from '../config/navigation';
import { UnauthorizedPage } from '../pages/UnauthorizedPage';
import type { UserRole } from '../types/auth';
import { useAuth } from './AuthContext';

interface RoleRouteProps {
  allowedRoles: readonly UserRole[];
  featureLabel?: string;
}

/**
 * UI-level role restriction enforcing exact backend `UserRole` sets.
 * Server-side RBAC on FastAPI routes remains authoritative.
 */
export function RoleRoute({ allowedRoles, featureLabel }: RoleRouteProps) {
  const { user } = useAuth();

  if (!isRoleAllowed(user?.role, allowedRoles)) {
    return <UnauthorizedPage requiredRoles={allowedRoles} featureLabel={featureLabel} />;
  }

  return <Outlet />;
}
