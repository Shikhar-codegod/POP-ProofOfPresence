import { apiRequest } from './client';
import type { LoginCredentials, TokenResponse, UserProfile } from '../types/auth';

export async function loginRequest(credentials: LoginCredentials): Promise<TokenResponse> {
  return apiRequest<TokenResponse>('/api/v1/auth/login', {
    method: 'POST',
    skipAuth: true,
    retryOnUnauthorized: false,
    body: JSON.stringify({
      email: credentials.email.trim(),
      password: credentials.password,
    }),
  });
}

export async function fetchCurrentUserRequest(): Promise<UserProfile> {
  return apiRequest<UserProfile>('/api/v1/auth/me', {
    method: 'GET',
  });
}
