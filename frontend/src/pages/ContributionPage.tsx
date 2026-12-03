import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import clsx from "clsx";

import { extractErrorMessage } from "../api/client";
import { useAllocationPlan } from "../api/hooks";
import type { PlanAsset } from "../api/types";
import { Card } from "../components/Card";
import { EmptyState } from "../components/EmptyState";
import { ErrorBanner } from "../components/ErrorBanner";
import { LoadingSpinner } from "../components/LoadingSpinner";
import { PageHeader } from "../components/PageHeader";
import { StatTile } from "../components/StatTile";
import { formatBRL, formatDate } from "../lib/format";

const pct1 = new Intl.NumberFormat("pt-BR", {
  minimumFractionDigits: 1,
  maximumFractionDigits: 1,
});

function formatPct1(value: number): string {
  return `${pct1.format(value)}%`;
}

/** Parse a pt-BR currency field ("1.234,56" -> 1234.56); blank or invalid is 0. */
function parseAmount(raw: string): number {
  const cleaned = raw.replace(/[^\d.,-]/g, "");
  if (!cleaned) return 0;
  // A lone dot before one or two digits ("1500.50", numpad) is the decimal mark.
  const decimalDot = /^\d+\.\d{1,2}$/.test(cleaned);
  const n = Number(decimalDot ? cleaned : cleaned.replace(/\./g, "").replace(",", "."));
  return Number.isFinite(n) && n >= 0 ? n : 0;
}

function Missing({ value }: { value: number }) {
  if (value < 0) {
    return (
      <span className="text-neutral-400 dark:text-neutral-500">
        Acima da meta {formatBRL(-value)}
      </span>
    );
  }
  return <>{formatBRL(value)}</>;
}

function Markers({ asset }: { asset: PlanAsset }) {
  const markers: string[] = [];
  if (asset.kind === "ticker" && asset.price == null) markers.push("Sem cotação");
  if (asset.kind === "ticker" && asset.price != null && asset.stale && asset.price_date) {
    markers.push(`cotação de ${formatDate(asset.price_date).slice(0, 5)}`);
  }
  if (!asset.held) markers.push("Fora da carteira");
  return (
    <>
      {markers.map((marker) => (
        <span
          key={marker}
          className="rounded-full bg-neutral-100 px-2 py-0.5 text-xs font-medium text-neutral-500 dark:bg-neutral-800 dark:text-neutral-400"
        >
          {marker}
        </span>
      ))}
    </>
  );
}

/** How far the portfolio is from its targets and how to split a new amount. */
export function ContributionPage() {
  const [input, setInput] = useState("");
  const [amount, setAmount] = useState(0);

  // Refetch the plan only once the investor pauses typing.
  useEffect(() => {
    const handle = window.setTimeout(() => setAmount(parseAmount(input)), 400);
    return () => window.clearTimeout(handle);
  }, [input]);

  const plan = useAllocationPlan(amount);
  const data = plan.data;
  const hasTargets = data?.groups.some((g) => g.target_pct > 0) ?? false;

  return (
    <div className="space-y-6">
      <PageHeader
        title="Aporte"
        description="Quanto falta em cada grupo e ativo para chegar às metas, e como dividir o valor que você vai investir."
      />

      {plan.isLoading && (
        <Card>
          <LoadingSpinner label="Calculando aporte..." />
        </Card>
      )}

      {plan.isError && (
        <ErrorBanner
          message={extractErrorMessage(plan.error)}
          onRetry={() => void plan.refetch()}
        />
      )}

      {data && !hasTargets && (
        <EmptyState
          icon="🎯"
          title="Defina suas metas antes de planejar o aporte"
          action={
            <Link
              to="/metas"
              className="inline-flex items-center gap-2 rounded-lg bg-brand-600 px-3 py-2 text-sm font-medium text-white shadow-sm transition-colors hover:bg-brand-700"
            >
              Ir para Metas
            </Link>
          }
        />
      )}

      {data && hasTargets && (
        <>
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            <Card>
              <label
                htmlFor="aporte-valor"
                className="block text-xs font-medium uppercase tracking-wide text-neutral-500 dark:text-neutral-400"
              >
                Valor a investir
              </label>
              <div className="mt-2 flex items-center gap-2">
                <span className="text-neutral-500 dark:text-neutral-400">R$</span>
                <input
                  id="aporte-valor"
                  type="text"
                  inputMode="decimal"
                  value={input}
                  onChange={(e) => setInput(e.target.value)}
                  placeholder="0,00"
                  className="w-44 rounded-lg border border-neutral-300 bg-white px-3 py-2 text-right tabular-nums text-neutral-900 focus:border-brand-500 focus:outline-none focus:ring-1 focus:ring-brand-500 dark:border-neutral-700 dark:bg-neutral-950 dark:text-neutral-100"
                />
              </div>
            </Card>
            <StatTile
              label="Valor da carteira"
              value={formatBRL(data.total_value)}
              hint={
                data.reference_date
                  ? `Posição de ${formatDate(data.reference_date)}`
                  : undefined
              }
            />
          </div>

          {data.warnings.length > 0 && (
            <div className="rounded-lg border border-amber-300 bg-amber-50 px-4 py-3 text-sm text-amber-800 dark:border-amber-800 dark:bg-amber-950/50 dark:text-amber-200">
              <ul className="list-disc space-y-0.5 pl-5">
                {data.warnings.map((warning, i) => (
                  <li key={i}>{warning}</li>
                ))}
              </ul>
            </div>
          )}

          <Card flush>
            <div className="overflow-x-auto">
              <table className="w-full min-w-[860px] text-sm">
                <thead>
                  <tr className="border-b border-neutral-200 text-left text-xs uppercase tracking-wide text-neutral-500 dark:border-neutral-800 dark:text-neutral-400">
                    <th className="px-4 py-3 font-medium">Ativo</th>
                    <th className="px-4 py-3 text-right font-medium">Atual (R$)</th>
                    <th className="px-4 py-3 text-right font-medium">Atual (% da carteira)</th>
                    <th className="px-4 py-3 text-right font-medium">Meta (% da carteira)</th>
                    <th className="px-4 py-3 text-right font-medium">Falta (R$)</th>
                    <th className="px-4 py-3 text-right font-medium">Aportar (R$)</th>
                    <th className="px-4 py-3 text-right font-medium">Qtd.</th>
                  </tr>
                </thead>
                {data.groups.map((group) => (
                  <tbody
                    key={group.group}
                    className="divide-y divide-neutral-100 border-b border-neutral-200 dark:divide-neutral-800 dark:border-neutral-800"
                  >
                    <tr className="bg-neutral-50 font-semibold text-neutral-800 dark:bg-neutral-900/60 dark:text-neutral-100">
                      <td className="px-4 py-2">{group.label}</td>
                      <td className="px-4 py-2 text-right tabular-nums">
                        {formatBRL(group.current_value)}
                      </td>
                      <td className="px-4 py-2 text-right tabular-nums">
                        {formatPct1(group.current_pct)}
                      </td>
                      <td className="px-4 py-2 text-right tabular-nums">
                        {formatPct1(group.target_pct)}
                      </td>
                      <td className="px-4 py-2 text-right tabular-nums">
                        <Missing value={group.missing} />
                      </td>
                      <td className="px-4 py-2 text-right tabular-nums">
                        {group.amount == null ? "-" : formatBRL(group.amount)}
                      </td>
                      <td className="px-4 py-2" />
                    </tr>
                    {group.assets.map((asset) => (
                      <tr
                        key={asset.key}
                        className="text-neutral-600 hover:bg-neutral-50 dark:text-neutral-300 dark:hover:bg-neutral-800/40"
                      >
                        <td className="py-2 pl-8 pr-4">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="font-medium text-neutral-800 dark:text-neutral-100">
                              {asset.label}
                            </span>
                            <Markers asset={asset} />
                          </div>
                        </td>
                        <td className="px-4 py-2 text-right tabular-nums">
                          {formatBRL(asset.current_value)}
                        </td>
                        <td className="px-4 py-2 text-right tabular-nums">
                          {formatPct1(asset.current_pct)}
                        </td>
                        <td className="px-4 py-2 text-right tabular-nums">
                          {formatPct1(asset.target_pct)}
                        </td>
                        <td className="px-4 py-2 text-right tabular-nums">
                          <Missing value={asset.missing} />
                        </td>
                        <td
                          className={clsx(
                            "px-4 py-2 text-right tabular-nums",
                            (asset.amount ?? 0) > 0 &&
                              "font-medium text-emerald-600 dark:text-emerald-400",
                          )}
                        >
                          {asset.amount == null ? "-" : formatBRL(asset.amount)}
                        </td>
                        <td className="px-4 py-2 text-right tabular-nums">
                          {asset.quantity == null ? "-" : asset.quantity}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                ))}
              </table>
            </div>
            <div className="border-t border-neutral-200 px-4 py-3 text-right text-sm tabular-nums text-neutral-600 dark:border-neutral-800 dark:text-neutral-300">
              Sobra: <span className="font-semibold">{formatBRL(data.leftover)}</span>
            </div>
          </Card>
        </>
      )}
    </div>
  );
}
