import { ShieldAlert } from 'lucide-react';
import { Link } from 'react-router-dom';
import { useAuth } from '../auth/AuthContext';
import { USER_ROLE_LABELS, type UserRole } from '../types/auth';

interface UnauthorizedPageProps {
  requiredRoles?: readonly UserRole[];
  featureLabel?: string;
}

export function UnauthorizedPage({ requiredRoles = ['admin'], featureLabel }: UnauthorizedPageProps) {
  const { user } = useAuth();
  const currentRoleLabel = user ? USER_ROLE_LABELS[user.role] : 'Unauthenticated';
  const requiredLabel = requiredRoles.map((r) => USER_ROLE_LABELS[r]).join(', ');

  return (
    <div className="mx-auto max-w-xl py-8">
      <section
        className="rounded-lg border border-red-200 bg-white p-6 shadow-xs sm:p-8"
        role="alert"
        aria-labelledby="unauthorized-heading"
      >
        <div className="flex items-start gap-3">
          <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-md border border-red-200 bg-red-50 text-red-700">
            <ShieldAlert className="h-5 w-5" aria-hidden="true" />
          </div>
          <div>
            <p className="text-xs font-semibold tracking-wider text-red-700 uppercase">HTTP 403 &middot; Restricted</p>
            <h2 id="unauthorized-heading" className="mt-1 text-lg font-semibold text-slate-900">
              Access Restricted{featureLabel ? `: ${featureLabel}` : ''}
            </h2>
            <p className="mt-2 text-sm leading-relaxed text-slate-600">
              Your current role (<span className="font-medium text-slate-900">{currentRoleLabel}</span>) does not have
              permission to view this section. Permitted roles: <span className="font-medium text-slate-900">{requiredLabel}</span>.
            </p>
            <p className="mt-2 text-xs text-slate-500">
              Frontend navigation guards are UI restrictions only; FastAPI backend endpoints enforce authoritative role
              permissions on every request.
            </p>
            <div className="mt-5">
              <Link
                to="/overview"
                className="inline-flex items-center rounded-md bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800 focus:outline-2 focus:outline-offset-2 focus:outline-slate-900"
              >
                Return to Overview
              </Link>
            </div>
          </div>
        </div>
      </section>
    </div>
  );
}
