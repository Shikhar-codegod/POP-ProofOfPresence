import { Clock3, Info } from 'lucide-react';
import { useAuth } from '../auth/AuthContext';
import type { NavigationItem } from '../config/navigation';
import { USER_ROLE_LABELS } from '../types/auth';

interface PlaceholderPageProps {
  item: NavigationItem;
}

export function PlaceholderPage({ item }: PlaceholderPageProps) {
  const { user } = useAuth();

  return (
    <div className="mx-auto max-w-4xl space-y-6">
      <section className="rounded-lg border border-slate-200 bg-white p-6 shadow-xs">
        <div className="flex flex-wrap items-start justify-between gap-4 border-b border-slate-100 pb-4">
          <div>
            <span className="inline-flex items-center gap-1.5 rounded-md border border-amber-200 bg-amber-50 px-2.5 py-0.5 text-xs font-medium text-amber-800">
              <Clock3 className="h-3.5 w-3.5" aria-hidden="true" />
              Module Pending &mdash; Upcoming UI
            </span>
            <h2 className="mt-2.5 text-xl font-semibold text-slate-900">{item.label}</h2>
            <p className="mt-1 text-sm text-slate-600">{item.description}</p>
          </div>
          {user && (
            <div className="rounded-md border border-slate-200 bg-slate-50 px-3 py-2 text-xs text-slate-600">
              <div>
                Signed in: <span className="font-medium text-slate-900">{user.email}</span>
              </div>
              <div className="mt-0.5">
                Role: <span className="font-medium text-slate-900">{USER_ROLE_LABELS[user.role]}</span>
              </div>
            </div>
          )}
        </div>

        <div className="mt-5 space-y-3">
          <h3 className="text-sm font-semibold text-slate-800">Planned Scope for Future Modules</h3>
          <ul className="list-disc space-y-1.5 pl-5 text-sm text-slate-600">
            {item.plannedFeatures.map((feature) => (
              <li key={feature}>{feature}</li>
            ))}
          </ul>
        </div>

        <div className="mt-6 flex items-start gap-2.5 rounded-md border border-slate-200 bg-slate-50 p-3.5 text-xs leading-relaxed text-slate-600">
          <Info className="mt-0.5 h-4 w-4 shrink-0 text-slate-500" aria-hidden="true" />
          <p>
            This view is an authenticated Module 3.0 placeholder. Live centre counts, maps, flag queues, and
            reports will connect directly to verified backend APIs in subsequent modules without fabricated demo data.
          </p>
        </div>
      </section>
    </div>
  );
}
