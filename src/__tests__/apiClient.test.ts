import { beforeEach, describe, expect, it, vi } from 'vitest';
import { _resetApiClientForTests, ApiRequestError, apiRequest, registerUnauthorizedHandler } from '../api/client';
import {
  clearAuthTokens,
  getAccessToken,
  getRefreshToken,
  isAccessTokenExpired,
  setAccessToken,
  setAuthTokens,
} from '../auth/tokenStorage';

function makeJwtWithExp(expSeconds: number): string {
  const encode = (obj: object) =>
    btoa(JSON.stringify(obj)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  return `${encode({ alg: 'HS256', typ: 'JWT' })}.${encode({ sub: 'u@gov.in', exp: expSeconds })}.sig`;
}

describe('apiClient & tokenStorage JWT refresh lifecycle', () => {
  beforeEach(() => {
    clearAuthTokens();
    _resetApiClientForTests();
    registerUnauthorizedHandler(null);
  });

  it('detects expired vs valid access tokens via JWT exp claim', () => {
    const futureJwt = makeJwtWithExp(Math.floor(Date.now() / 1000) + 600);
    const pastJwt = makeJwtWithExp(Math.floor(Date.now() / 1000) - 30);

    expect(isAccessTokenExpired(futureJwt)).toBe(false);
    expect(isAccessTokenExpired(pastJwt)).toBe(true);
    expect(isAccessTokenExpired('not-a-jwt')).toBe(true);
    expect(isAccessTokenExpired(null)).toBe(true);
  });

  it('proactively refreshes an expired access token before calling a protected endpoint', async () => {
    const expiredJwt = makeJwtWithExp(Math.floor(Date.now() / 1000) - 60);
    const freshJwt = makeJwtWithExp(Math.floor(Date.now() / 1000) + 1800);
    setAuthTokens(expiredJwt, 'valid-refresh-token-123456');

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith('/api/v1/auth/refresh')) {
        return new Response(
          JSON.stringify({ access_token: freshJwt, token_type: 'bearer', expires_in: 3600 }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      expect((init?.headers as Record<string, string>)?.Authorization).toBe(`Bearer ${freshJwt}`);
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });
    vi.stubGlobal('fetch', fetchMock);

    const res = await apiRequest<{ ok: boolean }>('/api/v1/centres');
    expect(res.ok).toBe(true);
    expect(getAccessToken()).toBe(freshJwt);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('coalesces concurrent 401 responses into a single refresh request and retries once without looping', async () => {
    const stillValidExpJwt = makeJwtWithExp(Math.floor(Date.now() / 1000) + 600);
    const refreshedJwt = makeJwtWithExp(Math.floor(Date.now() / 1000) + 3600);
    setAuthTokens(stillValidExpJwt, 'valid-refresh-token-concurrent');

    let refreshCalls = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith('/api/v1/auth/refresh')) {
        refreshCalls += 1;
        return new Response(
          JSON.stringify({ access_token: refreshedJwt, token_type: 'bearer', expires_in: 3600 }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      const authHeader = (init?.headers as Record<string, string>)?.Authorization;
      if (authHeader === `Bearer ${stillValidExpJwt}`) {
        return new Response(JSON.stringify({ detail: { error: { code: 'INVALID_TOKEN', message: 'Expired' } } }), {
          status: 401,
        });
      }
      return new Response(JSON.stringify({ path: url }), { status: 200 });
    });
    vi.stubGlobal('fetch', fetchMock);

    const [r1, r2] = await Promise.all([
      apiRequest<{ path: string }>('/api/v1/auth/me'),
      apiRequest<{ path: string }>('/api/v1/centres'),
    ]);

    expect(refreshCalls).toBe(1);
    expect(r1.path).toContain('/api/v1/auth/me');
    expect(r2.path).toContain('/api/v1/centres');
  });

  it('prevents infinite refresh loops when refresh returns 401 and triggers unauthorized handler', async () => {
    const validExpJwt = makeJwtWithExp(Math.floor(Date.now() / 1000) + 600);
    setAuthTokens(validExpJwt, 'expired-refresh-token-999');

    const onUnauthorized = vi.fn();
    registerUnauthorizedHandler(onUnauthorized);

    let refreshCalls = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).endsWith('/api/v1/auth/refresh')) {
        refreshCalls += 1;
        return new Response(
          JSON.stringify({
            detail: { error: { code: 'INVALID_REFRESH_TOKEN', message: 'Refresh token expired.' } },
          }),
          { status: 401 },
        );
      }
      return new Response(
        JSON.stringify({ detail: { error: { code: 'INVALID_TOKEN', message: 'Token rejected.' } } }),
        { status: 401 },
      );
    });
    vi.stubGlobal('fetch', fetchMock);

    await expect(apiRequest('/api/v1/auth/me')).rejects.toBeInstanceOf(ApiRequestError);
    expect(refreshCalls).toBe(1);
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
    expect(getAccessToken()).toBeNull();
    expect(getRefreshToken()).toBeNull();
  });

  it('never leaks access tokens in browser web storage', () => {
    const jwt = makeJwtWithExp(Math.floor(Date.now() / 1000) + 600);
    setAccessToken(jwt);
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.getItem('pop.auth.access_token')).toBeNull();
  });
});
