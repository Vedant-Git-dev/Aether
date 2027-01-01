import Icon from "./Icon.jsx";
import { Card } from "./ui.jsx";
import { statusColor } from "../lib/status.js";

export function BrandLogo({ icon, imgSrc }) {
  if (imgSrc) return <img src={imgSrc} alt="" className="h-9 w-9 rounded-lg object-contain" />;
  return (
    <span className="grid h-9 w-9 place-items-center rounded-lg border border-[var(--aether-hairline)] bg-card text-ink-2 shadow-[var(--aether-raise)]">
      <Icon name={icon || "apps"} className="h-5 w-5" />
    </span>
  );
}

export default function IntegrationCard({ logo, name, subtitle, settings, permission, statusText, statusTone, onConfigure, disabled, action = "Configure", children, ...rest }) {
  return (
    <Card className="flex flex-col gap-3 p-5" {...rest}>
      <div className="flex items-center gap-3">
        {logo}
        <div className="min-w-0">
          <div role="heading" className="text-[13px] font-medium text-ink">{name}</div>
          <p className="text-[11.5px] text-ink-3">{subtitle}</p>
        </div>
      </div>
      {permission && <div className="flex items-center gap-1.5 text-[11.5px] text-ink-3">
        <Icon name="lock" className="h-3.5 w-3.5" />
        <span>{permission}</span>
      </div>}
      <div className="mt-auto flex items-center justify-between gap-2">
        <span className={`text-[11.5px] font-medium ${statusColor(statusTone)}`}>{statusText}</span>
        {settings ? (
          <a href={`#/settings/${settings}`} className="text-sm underline underline-offset-4">Settings</a>
        ) : <button
          type="button"
          disabled={disabled}
          onClick={onConfigure}
          className="inline-flex min-h-9 items-center gap-1 text-sm text-accent hover:underline disabled:opacity-50"
        >
          {action} <Icon name="arrow" className="h-3 w-3" />
        </button>}
      </div>
      {children}
    </Card>
  );
}
