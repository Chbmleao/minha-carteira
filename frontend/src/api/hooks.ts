import { useEffect, useRef } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  apiDelete,
  apiDownload,
  apiGet,
  apiPatch,
  apiPost,
  apiPut,
  apiUpload,
} from "./client";
import type {
  AccountingView,
  AllocationPlan,
  ClearSupersededResponse,
  CnpjOverrideIn,
  CnpjOverrideResult,
  HealthResponse,
  ImportKind,
  ReconciliationView,
  ImportStatus,
  ImportSummary,
  JobsStatus,
  LatestQuotes,
  PortfolioView,
  RefreshResult,
  ReturnsPeriod,
  ReturnsView,
  RunDailyResult,
  TargetsUpdate,
  TargetsView,
  Trade,
  TradeInput,
  TradeListResponse,
  TradeOrigin,
  TradeUpdate,
} from "./types";

const returnsKey = ["portfolio", "returns"] as const;

const HISTORY_POLL_MS = 5_000;

/** Central registry of React Query keys so hooks and invalidations stay in sync. */
export const queryKeys = {
  health: ["health"] as const,
  positions: ["positions"] as const,
  returns: (period?: ReturnsPeriod) =>
    [...returnsKey, period ?? "12m"] as const,
  allocationTargets: ["allocation", "targets"] as const,
  allocationPlan: (amount?: number) =>
    ["allocation", "plan", amount ?? 0] as const,
  accounting: ["accounting", "bens-e-direitos"] as const,
  importStatus: ["imports", "status"] as const,
  latestQuotes: ["quotes", "latest"] as const,
  trades: (origin?: TradeOrigin) => ["trades", origin ?? "manual"] as const,
  jobsStatus: ["jobs", "status"] as const,
  reconciliation: ["portfolio", "reconciliation"] as const,
};

/* ── Queries ─────────────────────────────────────────────────────────────── */

/** `GET /api/health` — used to verify backend connectivity. */
export function useHealth() {
  return useQuery({
    queryKey: queryKeys.health,
    queryFn: () => apiGet<HealthResponse>("/api/health"),
  });
}

/** `GET /api/portfolio/positions` — holdings + allocation. */
export function usePositions() {
  return useQuery({
    queryKey: queryKeys.positions,
    queryFn: () => apiGet<PortfolioView>("/api/portfolio/positions"),
  });
}

/** `GET /api/portfolio/returns?period=`: time-weighted return against CDI and Ibovespa. */
export function useReturns(period: ReturnsPeriod) {
  const qc = useQueryClient();
  const query = useQuery({
    queryKey: queryKeys.returns(period),
    queryFn: () => apiGet<ReturnsView>("/api/portfolio/returns", { period }),
    placeholderData: (previous) => previous,
    refetchInterval: ({ state }) =>
      state.status !== "error" && state.data?.history_loading
        ? HISTORY_POLL_MS
        : false,
  });

  // Periods cached before the download ended still hold the old numbers. That can
  // include this one, when switching to it is what turned `loading` off.
  // There is no data while a period fails to load, which says nothing about the download.
  const loading = query.data?.history_loading;
  const wasLoading = useRef(false);
  useEffect(() => {
    if (loading === undefined) return;
    if (wasLoading.current && !loading) {
      qc.removeQueries({ queryKey: returnsKey, type: "inactive" });
      void qc.invalidateQueries({ queryKey: returnsKey });
    }
    wasLoading.current = loading;
  }, [loading, qc]);

  return query;
}

/** `GET /api/allocation/targets`: group and asset targets for the Metas page. */
export function useAllocationTargets() {
  return useQuery({
    queryKey: queryKeys.allocationTargets,
    queryFn: () => apiGet<TargetsView>("/api/allocation/targets"),
  });
}

/** `GET /api/allocation/plan?amount=`: position against targets and its split. */
export function useAllocationPlan(amount?: number) {
  return useQuery({
    queryKey: queryKeys.allocationPlan(amount),
    queryFn: () =>
      apiGet<AllocationPlan>(
        "/api/allocation/plan",
        amount ? { amount } : undefined,
      ),
    placeholderData: (previous) => previous,
  });
}

/** Allocation views read positions and quotes; refetch them whenever those change. */
function invalidateAllocation(qc: ReturnType<typeof useQueryClient>) {
  void qc.invalidateQueries({ queryKey: ["allocation"] });
}

/** `GET /api/accounting/bens-e-direitos` — DIRPF preview rows. */
export function useAccounting() {
  return useQuery({
    queryKey: queryKeys.accounting,
    queryFn: () =>
      apiGet<AccountingView>("/api/accounting/bens-e-direitos"),
  });
}

/**
 * Non-hook helper: download the Bens e Direitos sheet as `.xlsx`
 * (`GET /api/accounting/bens-e-direitos.xlsx`).
 */
export function downloadAccountingXlsx(): Promise<void> {
  return apiDownload(
    "/api/accounting/bens-e-direitos.xlsx",
    "bens-e-direitos.xlsx",
  );
}

/** `GET /api/imports/status` — what has been imported so far. */
export function useImportStatus() {
  return useQuery({
    queryKey: queryKeys.importStatus,
    queryFn: () => apiGet<ImportStatus>("/api/imports/status"),
  });
}

/** `GET /api/portfolio/reconciliation`: B3's position vs the traded one. */
export function useReconciliation() {
  return useQuery({
    queryKey: queryKeys.reconciliation,
    queryFn: () => apiGet<ReconciliationView>("/api/portfolio/reconciliation"),
  });
}

/** `GET /api/quotes/latest` — a `{ ticker: LatestQuote }` map. */
export function useLatestQuotes() {
  return useQuery({
    queryKey: queryKeys.latestQuotes,
    queryFn: () => apiGet<LatestQuotes>("/api/quotes/latest"),
  });
}

/** `GET /api/trades?origin=` — trades newest-first (default `manual`). */
export function useTrades(origin?: TradeOrigin) {
  return useQuery({
    queryKey: queryKeys.trades(origin),
    queryFn: () =>
      apiGet<TradeListResponse>(
        "/api/trades",
        origin != null ? { origin } : undefined,
      ),
  });
}

/** `GET /api/jobs/status` — data-freshness header payload. */
export function useJobsStatus() {
  return useQuery({
    queryKey: queryKeys.jobsStatus,
    queryFn: () => apiGet<JobsStatus>("/api/jobs/status"),
  });
}

/* ── Mutations ───────────────────────────────────────────────────────────── */

/** `POST /api/quotes/refresh` — refresh cached quotes, then refetch views. */
export function useRefreshQuotes() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => apiPost<RefreshResult>("/api/quotes/refresh"),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: queryKeys.positions });
      void qc.invalidateQueries({ queryKey: returnsKey });
      invalidateAllocation(qc);
      void qc.invalidateQueries({ queryKey: queryKeys.latestQuotes });
    },
  });
}

/** `POST /api/import/{kind}` — upload a B3 Excel export (multipart `file`). */
export function useImportFile() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ kind, file }: { kind: ImportKind; file: File }) =>
      apiUpload<ImportSummary>(`/api/import/${kind}`, file),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: queryKeys.importStatus });
      void qc.invalidateQueries({ queryKey: queryKeys.reconciliation });
      void qc.invalidateQueries({ queryKey: queryKeys.positions });
      void qc.invalidateQueries({ queryKey: returnsKey });
      invalidateAllocation(qc);
      void qc.invalidateQueries({ queryKey: ["trades"] });
    },
  });
}

/** `PUT /api/allocation/targets`: replace every stored target. */
export function useSaveAllocationTargets() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (targets: TargetsUpdate) =>
      apiPut<TargetsView>("/api/allocation/targets", targets),
    onSuccess: (view) => {
      qc.setQueryData(queryKeys.allocationTargets, view);
      invalidateAllocation(qc);
    },
  });
}

/** `POST /api/accounting/cnpj-overrides` — persist ticker→CNPJ overrides. */
export function useSaveCnpj() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (rows: CnpjOverrideIn[]) =>
      apiPost<CnpjOverrideResult>("/api/accounting/cnpj-overrides", rows),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: queryKeys.accounting });
    },
  });
}

/** `POST /api/trades` — create a manual trade. */
export function useAddTrade() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (trade: TradeInput) => apiPost<Trade>("/api/trades", trade),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["trades"] });
      void qc.invalidateQueries({ queryKey: queryKeys.positions });
      void qc.invalidateQueries({ queryKey: returnsKey });
      invalidateAllocation(qc);
    },
  });
}

/** `PATCH /api/trades/{trade_id}` — edit a manual trade. */
export function useEditTrade() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      tradeId,
      update,
    }: {
      tradeId: number;
      update: TradeUpdate;
    }) => apiPatch<Trade>(`/api/trades/${tradeId}`, update),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["trades"] });
      void qc.invalidateQueries({ queryKey: queryKeys.positions });
      void qc.invalidateQueries({ queryKey: returnsKey });
      invalidateAllocation(qc);
    },
  });
}

/** `DELETE /api/trades/{trade_id}` — delete a manual trade. */
export function useDeleteTrade() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (tradeId: number) =>
      apiDelete<void>(`/api/trades/${tradeId}`),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["trades"] });
      void qc.invalidateQueries({ queryKey: queryKeys.positions });
      void qc.invalidateQueries({ queryKey: returnsKey });
      invalidateAllocation(qc);
    },
  });
}

/** `POST /api/trades/clear-superseded` — drop manual trades now covered by a re-import. */
export function useClearSuperseded() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () =>
      apiPost<ClearSupersededResponse>("/api/trades/clear-superseded"),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["trades"] });
      void qc.invalidateQueries({ queryKey: queryKeys.positions });
      void qc.invalidateQueries({ queryKey: returnsKey });
      invalidateAllocation(qc);
    },
  });
}

/** `POST /api/jobs/run-daily`: trigger the daily quote refresh. */
export function useRunDaily() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => apiPost<RunDailyResult>("/api/jobs/run-daily"),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: queryKeys.positions });
      void qc.invalidateQueries({ queryKey: returnsKey });
      invalidateAllocation(qc);
      void qc.invalidateQueries({ queryKey: queryKeys.latestQuotes });
      void qc.invalidateQueries({ queryKey: queryKeys.jobsStatus });
    },
  });
}
