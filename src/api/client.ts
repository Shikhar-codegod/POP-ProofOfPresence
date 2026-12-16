import {
  clearAuthTokens,
  getAccessToken,
  getRefreshToken,
  isAccessTokenExpired,
  setAccessToken,
} from '../auth/tokenStorage';
import { buildApiUrl } from '../config/env';
import type { TokenRefreshResponse } from '../types/auth';

export class ApiRequestError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.name = 'ApiRequestError';
    this.status = status;
    this.code = code;
  }
}

type UnauthorizedListener = () => void;
let unauthorizedListener: UnauthorizedListener | null = null;
let activeRefreshPromise: Promise<string | null> | null = null;

export function registerUnauthorizedHandler(handler: UnauthorizedListener | null): void {
  unauthorizedListener = handler;
}

function notifyUnauthorized(): void {
  clearAuthTokens();
  unauthorizedListener?.();
}

async function parseErrorResponse(response: Response): Promise<ApiRequestError> {
  const fallbackMsg = response.statusText || `Request failed with HTTP ${response.status}.`;
  try {
    const body = (await response.json()) as Record<string, unknown>;
    const detail = body.detail;

    // FastAPI nested error convention: `{ detail: { error: { code, message } } }`
    if (detail && typeof detail === 'object' && !Array.isArray(detail)) {
      const detailObj = detail as Record<string, unknown>;
      const nestedErr = detailObj.error;
      if (nestedErr && typeof nestedErr === 'object') {
        const errObj = nestedErr as Record<string, unknown>;
        return new ApiRequestError(
          response.status,
          typeof errObj.code === 'string' ? errObj.code : `HTTP_${response.status}`,
          typeof errObj.message === 'string' ? errObj.message : fallbackMsg,
        );
      }
      if (typeof detailObj.message === 'string') {
        return new ApiRequestError(response.status, `HTTP_${response.status}`, detailObj.message);
      }
    }

    // FastAPI 422 Pydantic validation list: `{ detail: [{ msg, loc }] }`
    if (Array.isArray(detail) && detail.length > 0) {
      const first = detail[0] as Record<string, unknown>;
      const msg = typeof first?.msg === 'string' ? first.msg : 'Request validation failed.';
      return new ApiRequestError(response.status, 'VALIDATION_ERROR', msg);
    }

    if (typeof detail === 'string' && detail.trim()) {
      return new ApiRequestError(response.status, `HTTP_${response.status}`, detail);
    }

    // Contract flat error fallback: `{ error: { code, message } }`
    if (body.error && typeof body.error === 'object') {
      const errObj = body.error as Record<string, unknown>;
      return new ApiRequestError(
        response.status,
        typeof errObj.code === 'string' ? errObj.code : `HTTP_${response.status}`,
        typeof errObj.message === 'string' ? errObj.message : fallbackMsg,
      );
    }
  } catch {
    // Non-JSON error body
  }

  return new ApiRequestError(response.status, `HTTP_${response.status}`, fallbackMsg);
}

/**
 * Single-flight JWT refresh against `POST /api/v1/auth/refresh`.
 * Concurrent expired requests await the same in-flight promise so refresh cannot loop.
 */
export async function refreshAccessTokenSingleFlight(): Promise<string | null> {
  if (activeRefreshPromise) {
    return activeRefreshPromise;
  }

  const refreshToken = getRefreshToken();
  if (!refreshToken) {
    return null;
  }

  activeRefreshPromise = (async () => {
    try {
      const response = await fetch(buildApiUrl('/api/v1/auth/refresh'), {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ refresh_token: refreshToken }),
      });

      if (!response.ok) {
        clearAuthTokens();
        return null;
      }

      const data = (await response.json()) as TokenRefreshResponse;
      if (!data.access_token || typeof data.access_token !== 'string') {
        clearAuthTokens();
        return null;
      }

      setAccessToken(data.access_token);
      return data.access_token;
    } catch {
      clearAuthTokens();
      return null;
    } finally {
      activeRefreshPromise = null;
    }
  })();

  return activeRefreshPromise;
}

export interface ApiFetchOptions extends Omit<RequestInit, 'headers'> {
  headers?: Record<string, string>;
  skipAuth?: boolean;
  retryOnUnauthorized?: boolean;
}

/**
 * Execute an HTTP request against the POP backend API.
 * - Proactively refreshes expired access tokens before protected calls when a refresh token exists.
 * - Retries at most ONCE on HTTP 401 after a single-flight refresh; never enters an infinite refresh loop.
 * - Invokes unauthorized logout handler if refresh fails or 401 persists.
 */
export async function apiRequest<T>(path: string, options: ApiFetchOptions = {}): Promise<T> {
  const { skipAuth = false, retryOnUnauthorized = true, headers = {}, ...fetchInit } = options;

  const requestHeaders: Record<string, string> = {
    Accept: 'application/json',
    ...headers,
  };

  if (fetchInit.body && !(fetchInit.body instanceof FormData) && !requestHeaders['Content-Type']) {
    requestHeaders['Content-Type'] = 'application/json';
  }

  if (!skipAuth) {
    let token = getAccessToken();
    if ((!token || isAccessTokenExpired(token)) && getRefreshToken()) {
      token = await refreshAccessTokenSingleFlight();
      if (!token) {
        notifyUnauthorized();
        throw new ApiRequestError(401, 'SESSION_EXPIRED', 'Your session has expired. Please sign in again.');
      }
    }
    if (token) {
      requestHeaders.Authorization = `Bearer ${token}`;
    }
  }

  let response: Response;
  try {
    response = await fetch(buildApiUrl(path), {
      ...fetchInit,
      headers: requestHeaders,
    });
  } catch {
    throw new ApiRequestError(0, 'NETWORK_ERROR', 'Unable to reach the POP backend server. Please verify connectivity.');
  }

  if (response.status === 401 && !skipAuth && retryOnUnauthorized) {
    const newAccessToken = await refreshAccessTokenSingleFlight();
    if (newAccessToken) {
      return apiRequest<T>(path, {
        ...options,
        retryOnUnauthorized: false,
      });
    }
    notifyUnauthorized();
    throw await parseErrorResponse(response);
  }

  if (response.status === 401 && !skipAuth) {
    notifyUnauthorized();
  }

  if (!response.ok) {
    throw await parseErrorResponse(response);
  }

  if (response.status === 204) {
    return undefined as T;
  }

  return (await response.json()) as T;
}

/** Reset internal single-flight refresh state (intended for unit tests). */
export function _resetApiClientForTests(): void {
  activeRefreshPromise = null;
}
