import { Link } from "react-router-dom";

import { extractErrorMessage } from "../api/client";
import {
  usePositions,
  useReconciliation,
  useRefreshQuotes,
} from "../api/hooks";
import { Card } from "../components/Card";
import { DashboardAllocationDonut } from "../components/DashboardAllocationDonut";
import { DashboardPositionsTable } from "../components/DashboardPositionsTable";
import { DashboardReconciliation } from "../components/DashboardReconciliation";
import { EmptyState } from "../components/EmptyState";
import { ErrorBanner } from "../components/ErrorBanner";
import { LoadingSpinner } from "../components/LoadingSpinner";
import { PageHeader } from "../components/PageHeader";
import { StatTile } from "../components/StatTile";
import { formatBRL, formatDate, formatPct } from "../lib/format";
import { useToast } from "../lib/toast";

/** A pulsing placeholder tile shown while positions load. */
function TileSkeleton() {
  return (
    <Card>
      <div className="h-3 w-20 animate-pulse rounded bg-neutral-200 dark:bg-neutral-800" />
      <div className="mt-3 h-7 w-28 animate-pulse rounded bg-neutral-200 dark:bg-neutral-800" />
    </Card>
  );
}

/**
 * Dashboard (task 09): portfolio at a glance — KPI tiles, an allocation donut by
 * asset class, and a sortable positions table. Consumes
 * `GET /api/portfolio/positions` and re-reads after a global quote refresh.
 */
export function DashboardPage() {
  const positions = usePositions();
  const reconciliation = useReconciliation();
  const refresh = useRefreshQuotes();
  const { notify } = useToast();

  const handleRefresh = () => {
    refresh.mutate(undefined, {
      onSuccess: (result) =>
        notify(`${result.updated} cotações atualizadas`, "success"),
      // Errors are surfaced globally by the queryClient MutationCache.
    });
  };

  const refreshButton = (
    <button
      type="button"
      onClick={handleRefresh}
      disabled={refresh.isPending}
      className="inline-flex items-center gap-2 rounded-lg border border-neutral-300 px-3 py-2 text-sm font-medium text-neutral-700 transition-colors hover:bg-neutral-100 disabled:cursor-not-allowed disabled:opacity-60 dark:border-neutral-700 dark:text-neutral-200 dark:hover:bg-neutral-800"
    >
      {refresh.isPending ? (
        <LoadingSpinner className="h-4 w-4" />
      ) : (
        <span aria-hidden>↻</span>
      )}
      Atualizar cotações
    </button>
  );

  const data = positions.data;
  const asOfLabel =
    data?.as_of != null ? `Cotações de ${formatDate(data.as_of)}` : "Sem cotações ainda";

  return (
    <div className="space-y-6">
      <PageHeader
        title="Painel"
        description="Sua carteira, alocação e resultado não realizado num relance."
        actions={refreshButton}
      />

      {/* Loading */}
      {positions.isLoading && (
        <div className="space-y-6">
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
            <TileSkeleton />
            <TileSkeleton />
            <TileSkeleton />
            <TileSkeleton />
          </div>
          <Card title="Carteira">
            <LoadingSpinner label="Carregando posições..." />
          </Card>
        </div>
      )}

      {/* Error */}
      {positions.isError && (
        <ErrorBanner
          message={extractErrorMessage(positions.error)}
          onRetry={() => void positions.refetch()}
        />
      )}

      {/* Empty */}
      {data != null && data.positions.length === 0 && (
        <EmptyState
          icon="📊"
          title="Nenhuma posição ainda"
          description="Importe o Resumo de Negociação da B3 para ver sua carteira e alocação aqui."
          action={
            <Link
              to="/import"
              className="inline-flex items-center gap-2 rounded-lg bg-brand-600 px-4 py-2 text-sm font-medium text-white shadow-sm transition-colors hover:bg-brand-700"
            >
              Ir para importação
            </Link>
          }
        />
      )}

      {/* Data */}
      {data != null && data.positions.length > 0 && (
        <div className="space-y-6">
          {/* KPI row */}
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
            <StatTile
              label="Valor total"
              value={formatBRL(data.totals.market_value)}
              hint={asOfLabel}
            />
            <StatTile
              label="Investido"
              value={formatBRL(data.totals.invested)}
              hint={`${data.positions.length} ${
                data.positions.length === 1 ? "ativo" : "ativos"
              }`}
            />
            <StatTile
              label="Resultado não realizado"
              value={
                <span
                  className={
                    data.totals.pnl >= 0
                      ? "text-emerald-600 dark:text-emerald-400"
                      : "text-rose-600 dark:text-rose-400"
                  }
                >
                  {formatBRL(data.totals.pnl)}
                </span>
              }
              hint={formatPct(data.totals.pnl_pct, { signed: true })}
              trend={data.totals.pnl >= 0 ? "up" : "down"}
            />
            <StatTile
              label="Proventos"
              value={formatBRL(data.totals.proventos)}
              hint="Recebido dos ativos em carteira"
            />
          </div>

          {/* Allocation donut */}
          <Card title="Alocação por classe de ativo">
            {data.allocation_by_class.length > 0 ? (
              <DashboardAllocationDonut
                allocation={data.allocation_by_class}
                totalValue={data.totals.market_value}
              />
            ) : (
              <p className="text-sm text-neutral-500 dark:text-neutral-400">
                Sem dados de alocação.
              </p>
            )}
          </Card>

          {/* Positions table */}
          <Card
            title="Posições"
            action={
              <span className="text-xs text-neutral-500 dark:text-neutral-400">
                {data.positions.length}{" "}
                {data.positions.length === 1 ? "ativo" : "ativos"}
              </span>
            }
            flush
          >
            <DashboardPositionsTable positions={data.positions} />
          </Card>
          {reconciliation.data != null && (
            <DashboardReconciliation data={reconciliation.data} />
          )}
        </div>
      )}
    </div>
  );
}
