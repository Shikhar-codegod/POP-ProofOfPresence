import { QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { AppRoutes, createAppQueryClient } from '../App';
import { _resetApiClientForTests } from '../api/client';
import { AuthProvider } from '../auth/AuthContext';
import { clearAuthTokens, getAccessToken, getRefreshToken, setRefreshToken } from '../auth/tokenStorage';
import type { UserRole } from '../types/auth';

function makeJwtWithExp(expSeconds: number): string {
  const encode = (obj: object) =>
    btoa(JSON.stringify(obj)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  return `${encode({ alg: 'HS256', typ: 'JWT' })}.${encode({ sub: 'user@gov.in', exp: expSeconds })}.sig`;
}

function renderAppAt(initialEntries: string[] = ['/']) {
  const qc = createAppQueryClient();
  return render(
    <QueryClientProvider client={qc}>
      <AuthProvider>
        <MemoryRouter initialEntries={initialEntries}>
          <AppRoutes />
        </MemoryRouter>
      </AuthProvider>
    </QueryClientProvider>,
  );
}

function mockAuthFetch(options: {
  email?: string;
  role?: UserRole;
  loginStatus?: number;
  loginError?: { code: string; message: string };
  refreshStatus?: number;
  meStatus?: number;
}) {
  const email = options.email ?? 'inspector.verma@gov.in';
  const role: UserRole = options.role ?? 'inspector';
  const accessToken = makeJwtWithExp(Math.floor(Date.now() / 1000) + 3600);
  const refreshToken = makeJwtWithExp(Math.floor(Date.now() / 1000) + 86400 * 7);

  return vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith('/api/v1/auth/login')) {
      if (options.loginStatus && options.loginStatus !== 200) {
        return new Response(
          JSON.stringify({
            detail: {
              error: options.loginError ?? { code: 'INVALID_CREDENTIALS', message: 'Incorrect email or password.' },
            },
          }),
          { status: options.loginStatus, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response(
        JSON.stringify({
          access_token: accessToken,
          refresh_token: refreshToken,
          token_type: 'bearer',
          expires_in: 3600,
          user: { id: 'u-1', email, role },
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      );
    }

    if (url.endsWith('/api/v1/auth/refresh')) {
      if (options.refreshStatus && options.refreshStatus !== 200) {
        return new Response(
          JSON.stringify({
            detail: { error: { code: 'INVALID_REFRESH_TOKEN', message: 'The refresh token is invalid or expired.' } },
          }),
          { status: options.refreshStatus, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response(
        JSON.stringify({ access_token: accessToken, token_type: 'bearer', expires_in: 3600 }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      );
    }

    if (url.endsWith('/api/v1/auth/me')) {
      if (options.meStatus && options.meStatus !== 200) {
        return new Response(
          JSON.stringify({ detail: { error: { code: 'INVALID_TOKEN', message: 'Token rejected.' } } }),
          { status: options.meStatus, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response(
        JSON.stringify({
          id: 'u-1',
          email,
          role,
          is_active: true,
          created_at: '2026-11-01T00:00:00Z',
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      );
    }

    return new Response(JSON.stringify({}), { status: 404 });
  });
}

describe('POP Frontend Module 3.0 Auth, Layout & RBAC', () => {
  beforeEach(() => {
    clearAuthTokens();
    _resetApiClientForTests();
    window.localStorage.clear();
  });

  it('redirects unauthenticated users from protected routes to /login', async () => {
    renderAppAt(['/centres']);

    expect(await screen.findByRole('heading', { name: /sign in to pop/i })).toBeInTheDocument();
  });

  it('validates login form inputs and toggles password visibility cleanly', async () => {
    const user = userEvent.setup();
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);

    renderAppAt(['/login']);
    const submitBtn = await screen.findByRole('button', { name: /^sign in$/i });

    // Empty email
    await user.click(submitBtn);
    expect(screen.getByRole('alert')).toHaveTextContent(/enter your official email address/i);

    // Invalid email format
    const emailInput = screen.getByLabelText(/email address/i);
    await user.type(emailInput, 'not-an-email');
    await user.click(submitBtn);
    expect(screen.getByRole('alert')).toHaveTextContent(/valid email address/i);

    // Valid email, missing password
    await user.clear(emailInput);
    await user.type(emailInput, 'inspector@gov.in');
    await user.click(submitBtn);
    expect(screen.getByRole('alert')).toHaveTextContent(/enter your password/i);

    // Password toggle
    const passwordInput = screen.getByLabelText(/^password$/i) as HTMLInputElement;
    expect(passwordInput.type).toBe('password');
    const toggleBtn = screen.getByRole('button', { name: /show password/i });
    await user.click(toggleBtn);
    expect(passwordInput.type).toBe('text');
    expect(screen.getByRole('button', { name: /hide password/i })).toBeInTheDocument();

    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('displays backend error when login fails with 401', async () => {
    const user = userEvent.setup();
    vi.stubGlobal(
      'fetch',
      mockAuthFetch({
        loginStatus: 401,
        loginError: { code: 'INVALID_CREDENTIALS', message: 'Incorrect email or password.' },
      }),
    );

    renderAppAt(['/login']);
    await user.type(await screen.findByLabelText(/email address/i), 'wrong@gov.in');
    await user.type(screen.getByLabelText(/^password$/i), 'wrongpass');
    await user.click(screen.getByRole('button', { name: /^sign in$/i }));

    expect(await screen.findByRole('alert')).toHaveTextContent('Incorrect email or password.');
    expect(getAccessToken()).toBeNull();
    expect(getRefreshToken()).toBeNull();
  });

  it('logs in via /auth/login + /auth/me, renders authenticated layout, and supports logout', async () => {
    const user = userEvent.setup();
    const fetchMock = mockAuthFetch({ email: 'inspector.verma@gov.in', role: 'inspector' });
    vi.stubGlobal('fetch', fetchMock);

    renderAppAt(['/login']);
    await user.type(await screen.findByLabelText(/email address/i), 'inspector.verma@gov.in');
    await user.type(screen.getByLabelText(/^password$/i), 'InspectorSecret123!');
    await user.click(screen.getByRole('button', { name: /^sign in$/i }));

    expect(await screen.findByTestId('header-user-email')).toHaveTextContent('inspector.verma@gov.in');
    expect(screen.getByTestId('header-user-role')).toHaveTextContent('Inspector');
    expect(screen.getByText(/module pending/i)).toBeInTheDocument();
    expect(window.localStorage.length).toBe(0);

    // Confirmed both login and /auth/me were called
    const calledUrls = fetchMock.mock.calls.map((c) => String(c[0]));
    expect(calledUrls.some((u) => u.endsWith('/api/v1/auth/login'))).toBe(true);
    expect(calledUrls.some((u) => u.endsWith('/api/v1/auth/me'))).toBe(true);

    // Logout clears tokens & returns to /login
    await user.click(screen.getByRole('button', { name: /sign out/i }));
    expect(await screen.findByRole('heading', { name: /sign in to pop/i })).toBeInTheDocument();
    expect(getAccessToken()).toBeNull();
    expect(getRefreshToken()).toBeNull();
  });

  it('restores session via /auth/refresh + /auth/me and returns to /login if refresh is invalid', async () => {
    setRefreshToken(makeJwtWithExp(Math.floor(Date.now() / 1000) + 3600));
    vi.stubGlobal('fetch', mockAuthFetch({ email: 'viewer.sharma@gov.in', role: 'viewer', refreshStatus: 200 }));

    renderAppAt(['/reports']);
    expect(await screen.findByTestId('header-user-email')).toHaveTextContent('viewer.sharma@gov.in');
    expect(screen.getByTestId('header-user-role')).toHaveTextContent('Viewer');
    expect(screen.getByRole('heading', { level: 1, name: 'Reports' })).toBeInTheDocument();

    // Now test expired/invalid refresh on boot -> returns to /login cleanly
    clearAuthTokens();
    setRefreshToken('expired-or-revoked-refresh-token');
    vi.stubGlobal('fetch', mockAuthFetch({ refreshStatus: 401 }));

    renderAppAt(['/overview']);
    await waitFor(() => {
      expect(screen.getAllByRole('heading', { name: /sign in to pop/i }).length).toBeGreaterThanOrEqual(1);
    });
    expect(getRefreshToken()).toBeNull();
  });

  it('enforces role-based navigation visibility and route protection for Admin, Inspector, and Viewer', async () => {
    // 1. Viewer cannot see Settings link and sees HTTP 403 UI guard when visiting /settings directly
    setRefreshToken(makeJwtWithExp(Math.floor(Date.now() / 1000) + 3600));
    vi.stubGlobal('fetch', mockAuthFetch({ email: 'viewer.sharma@gov.in', role: 'viewer' }));

    const viewerRender = renderAppAt(['/settings']);
    expect(await screen.findByRole('heading', { name: /access restricted: settings/i })).toBeInTheDocument();
    const viewerSidebar = screen.getByLabelText('Desktop sidebar');
    expect(within(viewerSidebar).queryByRole('link', { name: 'Settings' })).toBeNull();
    expect(within(viewerSidebar).getByRole('link', { name: 'Overview' })).toBeInTheDocument();
    viewerRender.unmount();

    // 2. Inspector also restricted from /settings
    clearAuthTokens();
    setRefreshToken(makeJwtWithExp(Math.floor(Date.now() / 1000) + 3600));
    vi.stubGlobal('fetch', mockAuthFetch({ email: 'inspector.verma@gov.in', role: 'inspector' }));

    const inspRender = renderAppAt(['/settings']);
    expect(await screen.findByRole('heading', { name: /access restricted: settings/i })).toBeInTheDocument();
    inspRender.unmount();

    // 3. Admin sees Settings link in sidebar and can access /settings placeholder
    clearAuthTokens();
    setRefreshToken(makeJwtWithExp(Math.floor(Date.now() / 1000) + 3600));
    vi.stubGlobal('fetch', mockAuthFetch({ email: 'admin@pop.gov.in', role: 'admin' }));

    renderAppAt(['/settings']);
    expect(await screen.findByRole('heading', { level: 2, name: 'Settings' })).toBeInTheDocument();
    expect(screen.getByTestId('header-user-role')).toHaveTextContent('Admin');
    const adminSidebar = screen.getByLabelText('Desktop sidebar');
    expect(within(adminSidebar).getByRole('link', { name: 'Settings' })).toBeInTheDocument();
  });

  it('opens and closes the responsive mobile navigation drawer', async () => {
    const user = userEvent.setup();
    setRefreshToken(makeJwtWithExp(Math.floor(Date.now() / 1000) + 3600));
    vi.stubGlobal('fetch', mockAuthFetch({ email: 'admin@pop.gov.in', role: 'admin' }));

    renderAppAt(['/overview']);
    const openBtn = await screen.findByRole('button', { name: /open navigation menu/i });
    expect(openBtn).toHaveAttribute('aria-expanded', 'false');

    await user.click(openBtn);
    const mobileDialog = screen.getByRole('dialog', { name: /navigation menu/i });
    expect(within(mobileDialog).getByRole('link', { name: 'Settings' })).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /close navigation menu/i }));
    expect(screen.queryByRole('dialog', { name: /navigation menu/i })).toBeNull();
  });
});
