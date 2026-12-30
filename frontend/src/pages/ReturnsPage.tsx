import { useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import {
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import clsx from "clsx";

import { extractErrorMessage } from "../api/client";
import { useReturns } from "../api/hooks";
import type { AutomaticChange, ReturnPoint, ReturnsPeriod, ReturnsView } from "../api/types";
import { Card } from "../components/Card";
import { EmptyState } from "../components/EmptyState";
import { ErrorBanner } from "../components/ErrorBanner";
import { LoadingSpinner } from "../components/LoadingSpinner";
import { PageHeader } from "../components/PageHeader";
import { StatTile } from "../components/StatTile";
import { formatBRL, formatDate, formatPct, formatQty } from "../lib/format";
import { usePrefersDark } from "../lib/usePrefersDark";

const PERIOD_OPTIONS: { value: ReturnsPeriod; label: string }[] = [
  { value: "month", label: "No mês" },
  { value: "ytd", label: "No ano" },
  { value: "12m", label: "12 meses" },
  { value: "all", label: "Desde o início" },
];

const UNAVAILABLE = "indisponível";

interface SeriesPalette {
  wallet: string;
  cdi: string;
  ibov: string;
  grid: string;
  axis: string;
  surface: string;
  cursor: string;
}

/** Colorblind-safe roles from the `dataviz` reference palette, per theme. */
const LIGHT: SeriesPalette = {
  wallet: "#2a78d6",
  cdi: "#eb6834",
  ibov: "#4a3aa7",
  grid: "#e1e0d9",
  axis: "#898781",
  surface: "#ffffff",
  cursor: "#c3c2b7",
};

const DARK: SeriesPalette = {
  wallet: "#3987e5",
  cdi: "#d95926",
  ibov: "#9085e9",
  grid: "#2c2c2a",
  axis: "#898781",
  surface: "#171717",
  cursor: "#52514e",
};

const SERIES = [
  { key: "wallet_pct", name: "Carteira", tone: "wallet", width: 2.5 },
  { key: "cdi_pct", name: "CDI", tone: "cdi", width: 1.75 },
  { key: "ibov_pct", name: "Ibovespa", tone: "ibov", width: 1.75 },
] as const;

const MONTHS_PT = [
  "jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez",
];

/** A fraction (`0.1234`) as `+12,34%`; `null` reads "indisponível". */
function formatRatio(value: number | null, signed = true): string {
  if (value == null) return UNAVAILABLE;
  return formatPct(value * 100, { signed });
}

function formatAxisDate(value: string, monthly: boolean): string {
  const [year, month, day] = value.split("-");
  if (monthly) return `${MONTHS_PT[Number(month) - 1]}/${year.slice(2)}`;
  return `${day}/${month}`;
}

function formatQuantity(value: number): string {
  const text = formatQty(value);
  return value > 0 ? `+${text}` : text;
}

function signClass(value: number | null): string {
  if (value == null || value === 0) return "text-neutral-900 dark:text-neutral-50";
  return value > 0
    ? "text-emerald-600 dark:text-emerald-400"
    : "text-rose-600 dark:text-rose-400";
}

function MetricTile({
  label,
  value,
  sign,
}: {
  label: string;
  value: string;
  sign: number | null;
}) {
  return <StatTile label={label} value={<span className={signClass(sign)}>{value}</span>} />;
}

function PeriodToggle({
  value,
  onChange,
}: {
  value: ReturnsPeriod;
  onChange: (value: ReturnsPeriod) => void;
}) {
  return (
    <div
      role="group"
      aria-label="Período"
      className="inline-flex rounded-lg border border-neutral-200 bg-neutral-50 p-0.5 dark:border-neutral-800 dark:bg-neutral-950"
    >
      {PERIOD_OPTIONS.map((option) => {
        const active = option.value === value;
        return (
          <button
            key={option.value}
            type="button"
            aria-pressed={active}
            onClick={() => onChange(option.value)}
            className={clsx(
              "rounded-md px-2.5 py-1 text-xs font-medium transition-colors",
              active
                ? "bg-white text-neutral-900 shadow-sm dark:bg-neutral-800 dark:text-neutral-50"
                : "text-neutral-500 hover:text-neutral-800 dark:text-neutral-400 dark:hover:text-neutral-100",
            )}
          >
            {option.label}
          </button>
        );
      })}
    </div>
  );
}

function ReturnsTooltip({
  active,
  payload,
  palette,
}: {
  active?: boolean;
  payload?: { payload: ReturnPoint }[];
  palette: SeriesPalette;
}) {
  if (!active || !payload || payload.length === 0) return null;
  const point = payload[0].payload;
  return (
    <div className="rounded-lg border border-neutral-200 bg-white px-3 py-2 text-xs shadow-md dark:border-neutral-700 dark:bg-neutral-900">
      <div className="mb-1.5 font-semibold text-neutral-800 dark:text-neutral-100">
        {formatDate(point.date)}
      </div>
      <div className="space-y-1">
        {SERIES.map((row) => (
          <div key={row.key} className="flex items-center justify-between gap-6">
            <span className="flex items-center gap-1.5 text-neutral-500 dark:text-neutral-400">
              <span
                aria-hidden
                className="inline-block h-2 w-2 rounded-full"
                style={{ backgroundColor: palette[row.tone] }}
              />
              {row.name}
            </span>
            <span className="font-semibold tabular-nums text-neutral-800 dark:text-neutral-100">
              {formatRatio(point[row.key])}
            </span>
          </div>
        ))}
      </div>
    </div>
  );
}

function ReturnsChart({ points, monthly }: { points: ReturnPoint[]; monthly: boolean }) {
  const palette = usePrefersDark() ? DARK : LIGHT;
  const axisTick = { fill: palette.axis, fontSize: 12 };
  const soloDot = points.length === 1;

  return (
    <div className="h-80 w-full">
      <ResponsiveContainer width="100%" height="100%">
        <LineChart data={points} margin={{ top: 8, right: 12, bottom: 4, left: 4 }}>
          <CartesianGrid vertical={false} stroke={palette.grid} strokeWidth={1} />
          <XAxis
            dataKey="date"
            tickFormatter={(value: string) => formatAxisDate(value, monthly)}
            tick={axisTick}
            tickLine={false}
            axisLine={{ stroke: palette.grid }}
            minTickGap={28}
            interval="preserveStartEnd"
          />
          <YAxis
            tickFormatter={(value: number) => formatPct(value * 100)}
            tick={axisTick}
            tickLine={false}
            axisLine={false}
            width={64}
          />
          <Tooltip
            content={<ReturnsTooltip palette={palette} />}
            cursor={{ stroke: palette.cursor, strokeWidth: 1 }}
          />
          <Legend iconType="plainline" wrapperStyle={{ fontSize: 12 }} />
          {SERIES.map((line) => (
            <Line
              key={line.key}
              dataKey={line.key}
              name={line.name}
              type="linear"
              stroke={palette[line.tone]}
              strokeWidth={line.width}
              dot={soloDot ? { r: 3 } : false}
              activeDot={{ r: 4, strokeWidth: 2, stroke: palette.surface, fill: palette[line.tone] }}
              connectNulls={false}
              isAnimationActive={false}
            />
          ))}
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}

function Notice({ children }: { children: ReactNode }) {
  return (
    <div className="rounded-lg border border-amber-300 bg-amber-50 px-4 py-3 text-sm text-amber-800 dark:border-amber-800 dark:bg-amber-950/50 dark:text-amber-200">
      {children}
    </div>
  );
}

function AdjustmentsNotice({
  adjustments,
  reconciledWith,
}: {
  adjustments: AutomaticChange[];
  reconciledWith: string | null;
}) {
  return (
    <details className="rounded-lg border border-neutral-200 bg-white text-sm dark:border-neutral-800 dark:bg-neutral-900">
      <summary className="cursor-pointer px-4 py-3 font-medium text-neutral-700 dark:text-neutral-200">
        Ajustes automáticos ({adjustments.length})
      </summary>
      <div className="border-t border-neutral-200 px-4 py-3 dark:border-neutral-800">
        <p className="mb-2 text-xs text-neutral-500 dark:text-neutral-400">
          {reconciledWith
            ? `Conferido com a Posição de ${formatDate(reconciledWith)}`
            : "Sem Posição importada: ajustes não aplicados"}
        </p>
        {adjustments.length > 0 && (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead>
                <tr className="text-neutral-500 dark:text-neutral-400">
                  <th className="py-1.5 pr-4 font-medium">Ativo</th>
                  <th className="py-1.5 pr-4 font-medium">Data</th>
                  <th className="py-1.5 pr-4 text-right font-medium">Quantidade</th>
                  <th className="py-1.5 font-medium">Motivo</th>
                </tr>
              </thead>
              <tbody>
                {adjustments.map((item, index) => (
                  <tr
                    key={`${item.ticker}-${item.date}-${item.reason}-${index}`}
                    className="border-t border-neutral-100 text-neutral-700 dark:border-neutral-800/60 dark:text-neutral-200"
                  >
                    <td className="py-1.5 pr-4 font-medium">{item.ticker}</td>
                    <td className="py-1.5 pr-4 tabular-nums">{formatDate(item.date)}</td>
                    <td className="py-1.5 pr-4 text-right tabular-nums">
                      {formatQuantity(item.quantity)}
                    </td>
                    <td className="py-1.5">{item.reason}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </details>
  );
}

function ReturnsContent({ data, monthly }: { data: ReturnsView; monthly: boolean }) {
  const metrics = data.metrics;
  const twr = metrics?.twr ?? null;

  return (
    <>
      <div className="grid grid-cols-2 gap-4 lg:grid-cols-5">
        <MetricTile label="Rentabilidade" value={formatRatio(twr)} sign={twr} />
        <MetricTile
          label="CDI"
          value={formatRatio(metrics?.cdi ?? null)}
          sign={metrics?.cdi ?? null}
        />
        <MetricTile
          label="% do CDI"
          value={formatRatio(metrics?.pct_of_cdi ?? null, false)}
          sign={null}
        />
        <MetricTile
          label="Ibovespa"
          value={formatRatio(metrics?.ibov ?? null)}
          sign={metrics?.ibov ?? null}
        />
        <MetricTile
          label="Ganho"
          value={formatBRL(metrics?.gain ?? null)}
          sign={metrics?.gain ?? null}
        />
      </div>

      <Card>
        <ReturnsChart points={data.points} monthly={monthly} />
      </Card>

      <div className="space-y-3">
        {data.history_loading && <Notice>Buscando histórico de preços na B3...</Notice>}
        {data.excluded.value > 0 && (
          <Notice>
            Fora do gráfico: CDB, CRI e outros ({formatBRL(data.excluded.value)},{" "}
            {formatPct(data.excluded.pct * 100)} da carteira)
          </Notice>
        )}
        {data.unpriced.length > 0 && (
          <Notice>
            Sem cotação: {data.unpriced.join(", ")}. Valor pelo custo ou último preço
            conhecido.
          </Notice>
        )}
        {(data.adjustments.length > 0 || data.reconciled_with == null) && (
          <AdjustmentsNotice
            adjustments={data.adjustments}
            reconciledWith={data.reconciled_with}
          />
        )}
      </div>
    </>
  );
}

/**
 * Rentabilidade: time-weighted return of the B3 wallet against CDI and
 * Ibovespa, rebuilt from the Negociação and Movimentação exports.
 */
export function ReturnsPage() {
  const [period, setPeriod] = useState<ReturnsPeriod>("12m");
  const { data, isLoading, isError, error, refetch, isPlaceholderData } = useReturns(period);

  return (
    <div className="space-y-6">
      <PageHeader
        title="Rentabilidade"
        description={
          data?.ready ? `Cotações até ${formatDate(data.as_of)}` : undefined
        }
        actions={<PeriodToggle value={period} onChange={setPeriod} />}
      />

      {isLoading && (
        <Card>
          <div className="flex h-80 items-center justify-center">
            <LoadingSpinner label="Calculando rentabilidade..." />
          </div>
        </Card>
      )}

      {isError && (
        <ErrorBanner message={extractErrorMessage(error)} onRetry={() => void refetch()} />
      )}

      {!isLoading && !isError && data && !data.ready && (
        <EmptyState
          icon="📈"
          title="Sem dados para a rentabilidade"
          description="Importe Negociação e Movimentação da B3 em Importar para ver sua rentabilidade."
          action={
            <Link
              to="/import"
              className="inline-flex items-center gap-1 rounded-lg bg-neutral-900 px-3 py-2 text-sm font-medium text-white transition-colors hover:bg-neutral-700 dark:bg-neutral-100 dark:text-neutral-900 dark:hover:bg-neutral-300"
            >
              Ir para Importar
            </Link>
          }
        />
      )}

      {!isLoading && !isError && data?.ready && (
        <div className={clsx("space-y-6 transition-opacity", isPlaceholderData && "opacity-60")}>
          <ReturnsContent data={data} monthly={period === "all"} />
        </div>
      )}
    </div>
  );
}
