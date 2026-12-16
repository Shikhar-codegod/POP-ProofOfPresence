/**
 * Runtime frontend environment configuration resolved from Vite `import.meta.env`.
 *
 * `VITE_API_BASE_URL` may be:
 * - empty (`""`) to use same-origin Vite dev proxy (`/api/v1/...`),
 * - an origin (`"http://localhost:8000"`), or
 * - a full v1 prefix (`"http://localhost:8000/api/v1"`).
 */
export const API_BASE_URL: string = (import.meta.env.VITE_API_BASE_URL ?? '').trim().replace(/\/+$/, '');

export const APP_TITLE: string = (import.meta.env.VITE_APP_TITLE ?? 'ProofOfPresence (POP)').trim();

/**
 * Construct an endpoint URL cleanly regardless of whether `VITE_API_BASE_URL`
 * includes `/api/v1` or only the backend host origin.
 */
export function buildApiUrl(path: string): string {
  const cleanPath = path.startsWith('/') ? path : `/${path}`;
  if (!API_BASE_URL) {
    return cleanPath;
  }
  if (API_BASE_URL.endsWith('/api/v1') && cleanPath.startsWith('/api/v1')) {
    return `${API_BASE_URL}${cleanPath.slice('/api/v1'.length)}`;
  }
  return `${API_BASE_URL}${cleanPath}`;
}
