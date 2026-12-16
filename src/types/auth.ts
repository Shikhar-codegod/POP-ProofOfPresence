/** Exact backend user roles defined by FastAPI `app.models.user.UserRole`. */
export type UserRole = 'admin' | 'inspector' | 'viewer';

export const USER_ROLE_LABELS: Record<UserRole, string> = {
  admin: 'Admin',
  inspector: 'Inspector',
  viewer: 'Viewer',
};

/** Subset returned inline inside POST /api/v1/auth/login (`TokenUser`). */
export interface TokenUser {
  id: string;
  email: string;
  role: UserRole;
}

/** Response schema for POST /api/v1/auth/login (`TokenResponse`). */
export interface TokenResponse {
  access_token: string;
  refresh_token: string;
  token_type: string;
  expires_in: number;
  user: TokenUser;
}

/** Response schema for POST /api/v1/auth/refresh (`TokenRefreshResponse`). */
export interface TokenRefreshResponse {
  access_token: string;
  token_type: string;
  expires_in: number;
}

/** Response schema for GET /api/v1/auth/me (`UserResponse`). */
export interface UserProfile {
  id: string;
  email: string;
  role: UserRole;
  is_active: boolean;
  created_at: string;
}

export interface LoginCredentials {
  email: string;
  password: string;
}

export type AuthStatus = 'checking' | 'authenticated' | 'unauthenticated';
