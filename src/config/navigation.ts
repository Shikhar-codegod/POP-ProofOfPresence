import type { UserRole } from '../types/auth';

export type NavIconKey = 'overview' | 'centres' | 'alerts' | 'reports' | 'settings';

export interface NavigationItem {
  id: string;
  path: string;
  label: string;
  description: string;
  icon: NavIconKey;
  /** Exact backend roles permitted to view this destination in the UI. */
  allowedRoles: readonly UserRole[];
  plannedFeatures: readonly string[];
}

export const ALL_AUTHENTICATED_ROLES: readonly UserRole[] = ['admin', 'inspector', 'viewer'];
export const ADMIN_ONLY_ROLES: readonly UserRole[] = ['admin'];

export const NAVIGATION_ITEMS: readonly NavigationItem[] = [
  {
    id: 'overview',
    path: '/overview',
    label: 'Overview',
    description: 'Platform summary, compliance posture, and system telemetry health.',
    icon: 'overview',
    allowedRoles: ALL_AUTHENTICATED_ROLES,
    plannedFeatures: [
      'Centre compliance ranking & advisory risk summary (`/api/v1/centres/compliance`)',
      'Active flag counts by severity (`HIGH`, `MEDIUM`, `LOW`)',
      'Camera connectivity & feed availability overview',
    ],
  },
  {
    id: 'centres',
    path: '/centres',
    label: 'Centres',
    description: 'Skilling centre dossiers, camera coverage zones, and inventory audits.',
    icon: 'centres',
    allowedRoles: ALL_AUTHENTICATED_ROLES,
    plannedFeatures: [
      'Centre directory & state filter (`/api/v1/centres`)',
      'Camera coverage & telemetry health history (`/api/v1/centres/{id}/camera-health`)',
      'UNVERIFIED-safe equipment inventory audits (`/api/v1/centres/{id}/inventory-audit`)',
    ],
  },
  {
    id: 'alerts',
    path: '/alerts',
    label: 'Alerts',
    description: 'Human-review discrepancy flags, tamper alerts, and audit trail actions.',
    icon: 'alerts',
    allowedRoles: ALL_AUTHENTICATED_ROLES,
    plannedFeatures: [
      'Filterable flag queue (`/api/v1/flags`)',
      'Inspector/Admin assign, confirm, resolve, and false-positive workflows',
      'Chronological immutable flag audit log inspection',
    ],
  },
  {
    id: 'reports',
    path: '/reports',
    label: 'Reports',
    description: 'Attendance verification summaries, session logs, and compliance exports.',
    icon: 'reports',
    allowedRoles: ALL_AUTHENTICATED_ROLES,
    plannedFeatures: [
      'Verified inferred-session vs official attendance comparison reports',
      'Centre compliance breakdown & exportable audit summaries',
    ],
  },
  {
    id: 'settings',
    path: '/settings',
    label: 'Settings',
    description: 'Admin-only user provisioning, edge device keys, and official attendance CSV imports.',
    icon: 'settings',
    allowedRoles: ADMIN_ONLY_ROLES,
    plannedFeatures: [
      'User management (`POST /api/v1/auth/users`) — Admin only',
      'Edge device key provisioning (`POST /api/v1/auth/device-keys`) — Admin only',
      'Official attendance CSV upload & import audit log (`/api/v1/attendance/import`) — Admin only',
    ],
  },
];

export function isRoleAllowed(role: UserRole | undefined, allowedRoles: readonly UserRole[]): boolean {
  if (!role) return false;
  return allowedRoles.includes(role);
}
