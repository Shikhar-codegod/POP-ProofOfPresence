import { useEffect, useState } from 'react';
import {
  AlertTriangle,
  Building2,
  FileBarChart2,
  LayoutDashboard,
  LogOut,
  Menu,
  Settings,
  X,
} from 'lucide-react';
import { NavLink, Outlet, useLocation } from 'react-router-dom';
import { useAuth } from '../auth/AuthContext';
import { isRoleAllowed, NAVIGATION_ITEMS, type NavIconKey } from '../config/navigation';
import { USER_ROLE_LABELS, type UserRole } from '../types/auth';
import { BrandLogo } from './BrandLogo';

const ICON_MAP: Record<NavIconKey, typeof LayoutDashboard> = {
  overview: LayoutDashboard,
  centres: Building2,
  alerts: AlertTriangle,
  reports: FileBarChart2,
  settings: Settings,
};

const ROLE_BADGE_STYLES: Record<UserRole, string> = {
  admin: 'border-indigo-200 bg-indigo-50 text-indigo-800',
  inspector: 'border-emerald-200 bg-emerald-50 text-emerald-800',
  viewer: 'border-slate-300 bg-slate-100 text-slate-700',
};

export function AppLayout() {
  const { user, logout } = useAuth();
  const location = useLocation();
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);

  const visibleNavItems = NAVIGATION_ITEMS.filter((item) => isRoleAllowed(user?.role, item.allowedRoles));
  const currentItem = NAVIGATION_ITEMS.find((item) => location.pathname.startsWith(item.path));
  const pageTitle = currentItem?.label ?? 'POP Portal';

  useEffect(() => {
    setMobileMenuOpen(false);
  }, [location.pathname]);

  useEffect(() => {
    if (!mobileMenuOpen) return;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setMobileMenuOpen(false);
      }
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [mobileMenuOpen]);

  const roleLabel = user ? USER_ROLE_LABELS[user.role] : 'Unknown';
  const roleBadgeClass = user ? ROLE_BADGE_STYLES[user.role] : 'border-slate-300 bg-slate-100 text-slate-700';

  const renderNavLinks = (onNavigate?: () => void) => (
    <nav className="flex-1 space-y-1 px-3 py-4" aria-label="Primary navigation">
      {visibleNavItems.map((item) => {
        const Icon = ICON_MAP[item.icon];
        return (
          <NavLink
            key={item.id}
            to={item.path}
            onClick={onNavigate}
            className={({ isActive }) =>
              `flex items-center gap-3 rounded-md px-3 py-2 text-sm font-medium transition-colors ${
                isActive
                  ? 'bg-slate-800 text-white'
                  : 'text-slate-300 hover:bg-slate-800/70 hover:text-white'
              }`
            }
          >
            <Icon className="h-4 w-4 shrink-0" aria-hidden="true" />
            <span>{item.label}</span>
          </NavLink>
        );
      })}
    </nav>
  );

  return (
    <div className="flex min-h-screen bg-slate-50 text-slate-900">
      <a
        href="#main-content"
        className="sr-only focus:not-sr-only focus:fixed focus:top-3 focus:left-3 focus:z-50 focus:rounded-md focus:bg-slate-900 focus:px-4 focus:py-2 focus:text-sm focus:font-medium focus:text-white"
      >
        Skip to main content
      </a>

      {/* Desktop persistent sidebar */}
      <aside
        className="hidden w-64 shrink-0 flex-col border-r border-slate-800 bg-slate-900 text-slate-100 lg:flex"
        aria-label="Desktop sidebar"
      >
        <div className="flex h-16 items-center border-b border-slate-800 px-4">
          <BrandLogo darkSurface />
        </div>
        {renderNavLinks()}
        <div className="border-t border-slate-800 px-4 py-3 text-xs text-slate-400">
          <p className="font-medium text-slate-300">Privacy-First Telemetry</p>
          <p className="mt-0.5 leading-relaxed">
            Aggregate occupancy &amp; advisory compliance signals only.
          </p>
        </div>
      </aside>

      {/* Mobile slide-over navigation drawer */}
      {mobileMenuOpen && (
        <div className="fixed inset-0 z-40 flex lg:hidden" role="dialog" aria-modal="true" aria-label="Navigation menu">
          <div
            className="fixed inset-0 bg-slate-950/50"
            aria-hidden="true"
            onClick={() => setMobileMenuOpen(false)}
          />
          <aside
            id="mobile-sidebar"
            className="relative z-50 flex w-64 max-w-[80vw] flex-col bg-slate-900 text-slate-100 shadow-xl"
          >
            <div className="flex h-16 items-center justify-between border-b border-slate-800 px-4">
              <BrandLogo darkSurface />
              <button
                type="button"
                onClick={() => setMobileMenuOpen(false)}
                aria-label="Close navigation menu"
                className="rounded-md p-1.5 text-slate-400 hover:bg-slate-800 hover:text-white focus:outline-2 focus:outline-offset-2 focus:outline-sky-400"
              >
                <X className="h-5 w-5" aria-hidden="true" />
              </button>
            </div>
            {renderNavLinks(() => setMobileMenuOpen(false))}
          </aside>
        </div>
      )}

      {/* Main application column */}
      <div className="flex min-w-0 flex-1 flex-col">
        <header className="sticky top-0 z-20 flex h-16 items-center justify-between gap-4 border-b border-slate-200 bg-white px-4 sm:px-6">
          <div className="flex min-w-0 items-center gap-3">
            <button
              type="button"
              onClick={() => setMobileMenuOpen(true)}
              aria-label="Open navigation menu"
              aria-expanded={mobileMenuOpen}
              aria-controls="mobile-sidebar"
              className="inline-flex items-center justify-center rounded-md border border-slate-200 p-2 text-slate-700 hover:bg-slate-100 focus:outline-2 focus:outline-offset-2 focus:outline-slate-800 lg:hidden"
            >
              <Menu className="h-5 w-5" aria-hidden="true" />
            </button>
            <div className="min-w-0">
              <h1 className="truncate text-base font-semibold text-slate-900 sm:text-lg">{pageTitle}</h1>
            </div>
          </div>

          <div className="flex items-center gap-3 sm:gap-4">
            {user && (
              <div className="flex items-center gap-2.5 text-right">
                <div className="hidden min-w-0 sm:block">
                  <p className="truncate text-sm font-medium text-slate-900" data-testid="header-user-email">
                    {user.email}
                  </p>
                </div>
                <span
                  className={`inline-flex items-center rounded-full border px-2.5 py-0.5 text-xs font-medium ${roleBadgeClass}`}
                  data-testid="header-user-role"
                >
                  {roleLabel}
                </span>
              </div>
            )}
            <button
              type="button"
              onClick={logout}
              className="inline-flex items-center gap-1.5 rounded-md border border-slate-300 bg-white px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-50 hover:text-slate-900 focus:outline-2 focus:outline-offset-2 focus:outline-slate-800"
            >
              <LogOut className="h-4 w-4" aria-hidden="true" />
              <span>Sign out</span>
            </button>
          </div>
        </header>

        <main id="main-content" className="flex-1 p-4 sm:p-6">
          <Outlet />
        </main>
      </div>
    </div>
  );
}
