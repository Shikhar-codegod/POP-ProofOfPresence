/**
 * Client-side token management aligned with the existing backend JSON JWT contract.
 *
 * Security design note:
 * - Short-lived `access_token` is kept strictly in memory and never persisted to
 *   `localStorage` or `sessionStorage`.
 * - Long-lived `refresh_token` is persisted only in tab-scoped `sessionStorage` so
 *   reloading the browser tab can restore an authenticated session via `/api/v1/auth/refresh`.
 * - Because any JavaScript-readable browser storage can be targeted by XSS, strict CSP
 *   and future HttpOnly cookie support remain advisable for hardened production deployments.
 * - Never log token strings to browser console or telemetry.
 */

const REFRESH_TOKEN_STORAGE_KEY = 'pop.auth.refresh_token';

let inMemoryAccessToken: string | null = null;

function getSessionStorageSafe(): Storage | null {
  try {
    if (typeof window !== 'undefined' && window.sessionStorage) {
      return window.sessionStorage;
    }
  } catch {
    return null;
  }
  return null;
}

export function getAccessToken(): string | null {
  return inMemoryAccessToken;
}

export function setAccessToken(token: string | null): void {
  inMemoryAccessToken = token && token.trim() ? token.trim() : null;
}

export function getRefreshToken(): string | null {
  const storage = getSessionStorageSafe();
  if (!storage) return null;
  const val = storage.getItem(REFRESH_TOKEN_STORAGE_KEY);
  return val && val.trim() ? val.trim() : null;
}

export function setRefreshToken(token: string | null): void {
  const storage = getSessionStorageSafe();
  if (!storage) return;
  if (token && token.trim()) {
    storage.setItem(REFRESH_TOKEN_STORAGE_KEY, token.trim());
  } else {
    storage.removeItem(REFRESH_TOKEN_STORAGE_KEY);
  }
}

export function setAuthTokens(accessToken: string, refreshToken: string): void {
  setAccessToken(accessToken);
  setRefreshToken(refreshToken);
}

export function clearAuthTokens(): void {
  inMemoryAccessToken = null;
  const storage = getSessionStorageSafe();
  if (storage) {
    storage.removeItem(REFRESH_TOKEN_STORAGE_KEY);
  }
}

/**
 * Decode JWT payload `exp` claim locally (read-only check; never used to trust identity without backend).
 * Returns `true` if missing `exp`, malformed, or within `skewSeconds` of expiry.
 */
export function isAccessTokenExpired(token: string | null, skewSeconds = 10): boolean {
  if (!token) return true;
  const parts = token.split('.');
  if (parts.length !== 3) return true;
  try {
    const base64 = parts[1].replace(/-/g, '+').replace(/_/g, '/');
    const padded = base64.padEnd(base64.length + ((4 - (base64.length % 4)) % 4), '=');
    const decoded = JSON.parse(atob(padded)) as { exp?: unknown };
    if (typeof decoded.exp !== 'number') return true;
    const nowSec = Math.floor(Date.now() / 1000);
    return nowSec >= decoded.exp - skewSeconds;
  } catch {
    return true;
  }
}
