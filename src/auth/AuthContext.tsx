import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { fetchCurrentUserRequest, loginRequest } from '../api/auth';
import {
  refreshAccessTokenSingleFlight,
  registerUnauthorizedHandler,
} from '../api/client';
import {
  clearAuthTokens,
  getAccessToken,
  getRefreshToken,
  setAuthTokens,
} from './tokenStorage';
import type { AuthStatus, LoginCredentials, UserProfile } from '../types/auth';

export interface AuthContextValue {
  status: AuthStatus;
  user: UserProfile | null;
  isAuthenticated: boolean;
  isLoading: boolean;
  login: (credentials: LoginCredentials) => Promise<UserProfile>;
  logout: () => void;
  refreshUser: () => Promise<UserProfile | null>;
}

const AuthContext = createContext<AuthContextValue | undefined>(undefined);

export function AuthProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const [status, setStatus] = useState<AuthStatus>('checking');
  const [user, setUser] = useState<UserProfile | null>(null);

  const performLocalLogout = useCallback(() => {
    clearAuthTokens();
    setUser(null);
    setStatus('unauthenticated');
    queryClient.clear();
  }, [queryClient]);

  useEffect(() => {
    registerUnauthorizedHandler(() => {
      setUser(null);
      setStatus('unauthenticated');
      queryClient.clear();
    });
    return () => {
      registerUnauthorizedHandler(null);
    };
  }, [queryClient]);

  useEffect(() => {
    let active = true;

    async function bootstrapSession() {
      const existingAccess = getAccessToken();
      const existingRefresh = getRefreshToken();

      if (!existingAccess && !existingRefresh) {
        if (active) {
          setUser(null);
          setStatus('unauthenticated');
        }
        return;
      }

      if (!existingAccess && existingRefresh) {
        const renewed = await refreshAccessTokenSingleFlight();
        if (!renewed) {
          if (active) {
            clearAuthTokens();
            setUser(null);
            setStatus('unauthenticated');
          }
          return;
        }
      }

      try {
        const profile = await fetchCurrentUserRequest();
        if (active) {
          setUser(profile);
          setStatus('authenticated');
        }
      } catch {
        if (active) {
          clearAuthTokens();
          setUser(null);
          setStatus('unauthenticated');
        }
      }
    }

    void bootstrapSession();
    return () => {
      active = false;
    };
  }, []);

  const login = useCallback(async (credentials: LoginCredentials): Promise<UserProfile> => {
    const tokenRes = await loginRequest(credentials);
    setAuthTokens(tokenRes.access_token, tokenRes.refresh_token);

    try {
      const profile = await fetchCurrentUserRequest();
      setUser(profile);
      setStatus('authenticated');
      return profile;
    } catch (err) {
      clearAuthTokens();
      setUser(null);
      setStatus('unauthenticated');
      throw err;
    }
  }, []);

  const refreshUser = useCallback(async (): Promise<UserProfile | null> => {
    try {
      const profile = await fetchCurrentUserRequest();
      setUser(profile);
      setStatus('authenticated');
      return profile;
    } catch {
      performLocalLogout();
      return null;
    }
  }, [performLocalLogout]);

  const value = useMemo<AuthContextValue>(
    () => ({
      status,
      user,
      isAuthenticated: status === 'authenticated' && user !== null,
      isLoading: status === 'checking',
      login,
      logout: performLocalLogout,
      refreshUser,
    }),
    [status, user, login, performLocalLogout, refreshUser],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error('useAuth must be used inside AuthProvider.');
  }
  return ctx;
}
