import { ShieldCheck } from 'lucide-react';

interface BrandLogoProps {
  compact?: boolean;
  darkSurface?: boolean;
}

export function BrandLogo({ compact = false, darkSurface = false }: BrandLogoProps) {
  return (
    <div className="flex items-center gap-3">
      <div
        className={`flex h-9 w-9 shrink-0 items-center justify-center rounded-md border ${
          darkSurface
            ? 'border-slate-700 bg-slate-800 text-sky-400'
            : 'border-slate-800 bg-slate-900 text-white'
        }`}
        aria-hidden="true"
      >
        <ShieldCheck className="h-5 w-5" />
      </div>
      {!compact && (
        <div className="min-w-0 leading-tight">
          <div
            className={`truncate text-sm font-semibold tracking-tight ${
              darkSurface ? 'text-white' : 'text-slate-900'
            }`}
          >
            ProofOfPresence
          </div>
          <div
            className={`truncate text-xs ${
              darkSurface ? 'text-slate-400' : 'text-slate-500'
            }`}
          >
            POP Monitoring Portal
          </div>
        </div>
      )}
    </div>
  );
}
