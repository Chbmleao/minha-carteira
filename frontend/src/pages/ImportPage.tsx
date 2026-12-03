import { useMemo, useState, type ReactNode } from "react";
import clsx from "clsx";
import { useQueryClient } from "@tanstack/react-query";

import { extractErrorMessage } from "../api/client";
import {
  queryKeys,
  useClearSuperseded,
  useImportStatus,
  usePositions,
  useTrades,
} from "../api/hooks";
import type { ImportKind, ImportStatus, TradeOrigin } from "../api/types";
import { Card } from "../components/Card";
import { EmptyState } from "../components/EmptyState";
import { ErrorBanner } from "../components/ErrorBanner";
import { ImportPageTradeForm } from "../components/ImportPageTradeForm";
import { ImportPageTradesTable } from "../components/ImportPageTradesTable";
import { ImportPageUploadCard } from "../components/ImportPageUploadCard";
import { LoadingSpinner } from "../components/LoadingSpinner";
import { PageHeader } from "../components/PageHeader";
import { formatDate } from "../lib/format";
import { useToast } from "../lib/toast";

const TICKER_DATALIST_ID = "import-page-ticker-options";

const B3_PORTAL_URL = "https://www.investidor.b3.com.br";

/** Highlights a literal label from the B3 portal inside the how-to steps. */
function B3Item({ children }: { children: ReactNode }) {
  return (
    <span className="font-medium text-neutral-700 dark:text-neutral-100">
      {children}
    </span>
  );
}

/** The uploadable B3 exports, in the order they appear on the page. */
const UPLOADS: {
  kind: ImportKind;
  title: string;
  sheet: string;
  description: string;
  b3Path: string;
  b3Steps: ReactNode[];
  b3Warning?: ReactNode;
  statusKey: keyof ImportStatus;
}[] = [
  {
    kind: "positions",
    title: "Resumo de Negociação",
    sheet: "Negociação - Resumo",
    description:
      "Posição e preço médio por ativo. É a base autoritativa sobre a qual as operações manuais se somam.",
    b3Path: "Extratos › Negociação › Ver resumo",
    b3Steps: [
      <>
        No menu lateral, abra <B3Item>Extratos</B3Item> e escolha a aba{" "}
        <B3Item>Negociação</B3Item>.
      </>,
      <>
        Clique no botão flutuante <B3Item>Ver resumo</B3Item>, no canto inferior
        esquerdo. A tabela passa a mostrar{" "}
        <span className="italic">Resumo dos negócios no período</span>, uma linha
        por ativo.
      </>,
      <>
        Em <B3Item>Filtrar</B3Item>, defina a data inicial na sua primeira
        compra e a data final em 31/12 do ano-base.
      </>,
      <>
        Clique em <B3Item>Baixar</B3Item> e escolha{" "}
        <span className="italic">Arquivo em Excel para ser importado em planilhas</span>.
      </>,
    ],
    b3Warning: (
      <>
        O período importa: o <span className="font-medium">Preço Médio (Compra)</span>{" "}
        é a média apenas do intervalo exportado. Se começar depois da primeira
        compra, o custo de aquisição sai errado.
      </>
    ),
    statusKey: "position_summary",
  },
  {
    kind: "transactions",
    title: "Histórico de Negociação",
    sheet: "Negociação",
    description:
      "Todas as compras e vendas, operação a operação. Base da série de evolução do patrimônio.",
    b3Path: "Extratos › Negociação",
    b3Steps: [
      <>
        Mesma tela do resumo, mas na visão detalhada. Se o botão flutuante
        estiver como <B3Item>Ver detalhe</B3Item>, clique nele para voltar à
        lista operação a operação.
      </>,
      <>
        Em <B3Item>Filtrar</B3Item>, use o período mais longo possível: a
        evolução do patrimônio só cobre o intervalo exportado.
      </>,
      <>
        Clique em <B3Item>Baixar</B3Item> e escolha{" "}
        <span className="italic">Arquivo em Excel para ser importado em planilhas</span>.
      </>,
    ],
    statusKey: "transactions",
  },
  {
    kind: "proventos",
    title: "Proventos Recebidos",
    sheet: "Proventos Recebidos",
    description:
      "Dividendos, JCP e rendimentos recebidos, usados no total de proventos e na apuração.",
    b3Path: "Proventos › Recebidos",
    b3Steps: [
      <>
        No menu lateral, abra <B3Item>Proventos</B3Item> e escolha a aba{" "}
        <B3Item>Recebidos</B3Item> (não a Visão geral, que não exporta).
      </>,
      <>
        Em <B3Item>Filtrar</B3Item>, defina o período (no máximo 12 meses, o
        portal recusa intervalos maiores) e deixe{" "}
        <B3Item>Tipo de evento</B3Item> com todos marcados.
      </>,
      <>
        Clique em <B3Item>Baixar</B3Item> e escolha{" "}
        <span className="italic">Arquivo em Excel para ser importado em planilhas</span>.
      </>,
    ],
    b3Warning: (
      <>
        Suba um arquivo por ano (01/01 a 31/12): cada importação substitui só o
        período que o arquivo cobre, então os anos se acumulam e depois basta
        reexportar o ano corrente. Só Rendimento, Dividendo e JCP entram na
        apuração de Bens e Direitos.
      </>
    ),
    statusKey: "proventos",
  },
  {
    kind: "posicao",
    title: "Posição na B3",
    sheet: "Acoes, ETF, Renda Fixa... ou Posição - *",
    description:
      "Posição real na custódia, incluindo renda fixa e ações alugadas. É o que reconcilia a carteira com a B3 e a base das metas de alocação.",
    b3Path: "Posição › Baixar, ou Relatórios › Relatório Consolidado › Mensal",
    b3Steps: [
      <>
        Posição do dia: no menu lateral, abra <B3Item>Posição</B3Item>, clique
        em <B3Item>Baixar</B3Item> e escolha Excel. O arquivo vem como{" "}
        <span className="font-mono">posicao-AAAA-MM-DD-....xlsx</span>.
      </>,
      <>
        Fechamento de um mês: em <B3Item>Relatórios</B3Item>, aba{" "}
        <B3Item>Relatório Consolidado</B3Item>, escolha{" "}
        <B3Item>Mensal</B3Item> e selecione mês e ano. O mês corrente só fica
        disponível alguns dias depois de fechado.
      </>,
      <>
        No relatório mensal, marque <B3Item>Arquivo em Excel</B3Item> e clique
        em <B3Item>Baixar relatório</B3Item>.
      </>,
    ],
    b3Warning: (
      <>
        Envie com o nome original da B3: a data da posição é lida do nome do
        arquivo. A posição diária vale pelo fechamento do dia útil anterior ao
        download. Cada data é guardada separadamente e a mais recente vira a
        base da carteira.
      </>
    ),
    statusKey: "position_report",
  },
];

const ORIGIN_FILTERS: { value: TradeOrigin; label: string }[] = [
  { value: "manual", label: "Manuais" },
  { value: "import", label: "Importadas" },
  { value: "all", label: "Todas" },
];

export function ImportPage() {
  const importStatus = useImportStatus();
  const positions = usePositions();
  const clearSuperseded = useClearSuperseded();
  const queryClient = useQueryClient();
  const { notify } = useToast();

  const [originFilter, setOriginFilter] = useState<TradeOrigin>("manual");
  const trades = useTrades(originFilter);

  const manualCount = trades.data?.manual_count ?? 0;
  const latestManual = trades.data?.latest_manual_trade_date ?? null;

  // Autocomplete pool: held tickers + any ticker already seen in the list.
  const tickerOptions = useMemo(() => {
    const set = new Set<string>();
    positions.data?.positions.forEach((p) => set.add(p.ticker));
    trades.data?.trades.forEach((t) => set.add(t.ticker));
    return Array.from(set).sort();
  }, [positions.data, trades.data]);

  const handleClearSuperseded = () => {
    clearSuperseded.mutate(undefined, {
      onSuccess: (result) => {
        void queryClient.invalidateQueries({ queryKey: queryKeys.importStatus });
        notify(
          result.deleted > 0
            ? `${result.deleted} operação(ões) manual(is) superada(s) removida(s).`
            : "Nenhuma operação manual estava superada.",
          result.deleted > 0 ? "success" : "info",
        );
      },
    });
  };

  const rows = trades.data?.trades ?? [];

  return (
    <div className="space-y-10">
      <PageHeader
        title="Importar e operações manuais"
        description="Carregue seus extratos da B3 e registre operações manuais que complementam a última importação."
      />

      {/* ── B3 exports ─────────────────────────────────────────────────── */}
      <section className="space-y-4">
        <div>
          <h2 className="text-base font-semibold text-neutral-800 dark:text-neutral-100">
            Extratos da B3
          </h2>
          <p className="mt-0.5 text-sm text-neutral-500 dark:text-neutral-400">
            Baixe os relatórios na{" "}
            <a
              href={B3_PORTAL_URL}
              target="_blank"
              rel="noreferrer"
              className="font-medium text-brand-600 underline underline-offset-2 hover:text-brand-700 dark:text-brand-300 dark:hover:text-brand-200"
            >
              Área do Investidor da B3
            </a>{" "}
            (formato <code className="font-mono">.xlsx</code>) e envie cada um
            abaixo. Cada cartão traz o caminho exato no portal em{" "}
            <span className="font-medium">Como obter na B3</span>. Nos extratos
            com data, reimportar substitui apenas o período que o arquivo cobre,
            então dá para subir um ano de cada vez; suas operações manuais são
            sempre preservadas.
          </p>
          <p className="mt-2 text-xs text-neutral-400 dark:text-neutral-500">
            Vale para os três: o arquivo baixado respeita o período e os filtros
            ativos na tela, e o portal só disponibiliza dados a partir de
            01/11/2019.
          </p>
        </div>

        {importStatus.isError && (
          <ErrorBanner
            title="Não foi possível carregar o status das importações"
            message={extractErrorMessage(importStatus.error)}
            onRetry={() => void importStatus.refetch()}
          />
        )}

        <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-4">
          {UPLOADS.map((upload) => (
            <ImportPageUploadCard
              key={upload.kind}
              kind={upload.kind}
              title={upload.title}
              sheet={upload.sheet}
              description={upload.description}
              b3Path={upload.b3Path}
              b3Steps={upload.b3Steps}
              b3Warning={upload.b3Warning}
              status={importStatus.data?.[upload.statusKey]}
              statusLoading={importStatus.isLoading}
            />
          ))}
        </div>
      </section>

      {/* ── Manual trades ──────────────────────────────────────────────── */}
      <section className="space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h2 className="text-base font-semibold text-neutral-800 dark:text-neutral-100">
              Operações manuais
            </h2>
            <p className="mt-0.5 max-w-2xl text-sm text-neutral-500 dark:text-neutral-400">
              Registre compras e vendas que os extratos ainda não cobrem. Elas
              se somam ao último resumo da B3 (a partir da data final dele) e
              são preservadas em reimportações.
            </p>
          </div>
          {manualCount > 0 && (
            <button
              type="button"
              onClick={handleClearSuperseded}
              disabled={clearSuperseded.isPending}
              title="Remove operações manuais já cobertas por um resumo da B3 mais recente, evitando dupla contagem."
              className="inline-flex items-center gap-2 rounded-lg border border-neutral-300 px-3 py-2 text-sm font-medium text-neutral-700 transition-colors hover:bg-neutral-100 disabled:cursor-not-allowed disabled:opacity-60 dark:border-neutral-700 dark:text-neutral-200 dark:hover:bg-neutral-800"
            >
              {clearSuperseded.isPending && (
                <LoadingSpinner className="h-4 w-4" />
              )}
              Limpar operações superadas
            </button>
          )}
        </div>

        {/* Staleness / reconciliation hint */}
        {manualCount > 0 && (
          <div className="flex items-start gap-3 rounded-lg border border-amber-300 bg-amber-50 px-4 py-3 text-sm text-amber-800 dark:border-amber-800/70 dark:bg-amber-950/40 dark:text-amber-200">
            <span aria-hidden className="text-base leading-none">
              ⚠️
            </span>
            <p>
              Você tem{" "}
              <span className="font-semibold tabular-nums">{manualCount}</span>{" "}
              operação(ões) manual(is)
              {latestManual && (
                <>
                  {" "}
                  (a mais recente em{" "}
                  <span className="font-semibold tabular-nums">
                    {formatDate(latestManual)}
                  </span>
                  )
                </>
              )}
              . Assim que a B3 disponibilizar um resumo que já as inclua,
              reimporte o extrato para reconciliar e use{" "}
              <span className="font-medium">Limpar operações superadas</span>{" "}
              para evitar dupla contagem.
            </p>
          </div>
        )}

        <ImportPageTradeForm datalistId={TICKER_DATALIST_ID} />

        <Card
          title="Operações registradas"
          flush
          action={
            <div
              role="group"
              aria-label="Filtrar operações por origem"
              className="inline-flex rounded-lg border border-neutral-200 p-0.5 dark:border-neutral-700"
            >
              {ORIGIN_FILTERS.map((filter) => (
                <button
                  key={filter.value}
                  type="button"
                  aria-pressed={originFilter === filter.value}
                  onClick={() => setOriginFilter(filter.value)}
                  className={clsx(
                    "rounded-md px-2.5 py-1 text-xs font-medium transition-colors",
                    originFilter === filter.value
                      ? "bg-brand-600 text-white"
                      : "text-neutral-500 hover:text-neutral-800 dark:text-neutral-400 dark:hover:text-neutral-100",
                  )}
                >
                  {filter.label}
                </button>
              ))}
            </div>
          }
        >
          {trades.isLoading ? (
            <div className="p-6">
              <LoadingSpinner label="Carregando operações…" />
            </div>
          ) : trades.isError ? (
            <div className="p-4">
              <ErrorBanner
                message={extractErrorMessage(trades.error)}
                onRetry={() => void trades.refetch()}
              />
            </div>
          ) : rows.length === 0 ? (
            <div className="p-4">
              <EmptyState
                icon="🧾"
                title={
                  originFilter === "import"
                    ? "Nenhuma operação importada"
                    : originFilter === "all"
                      ? "Nenhuma operação registrada"
                      : "Nenhuma operação manual"
                }
                description={
                  originFilter === "import"
                    ? "Importe o Histórico de Negociação acima para ver suas operações da B3 aqui."
                    : "Adicione uma operação no formulário acima para complementar sua última importação."
                }
              />
            </div>
          ) : (
            <ImportPageTradesTable
              trades={rows}
              datalistId={TICKER_DATALIST_ID}
              showOrigin={originFilter !== "manual"}
            />
          )}
        </Card>
      </section>

      {/* Shared ticker autocomplete pool (always mounted for the add form). */}
      <datalist id={TICKER_DATALIST_ID}>
        {tickerOptions.map((t) => (
          <option key={t} value={t} />
        ))}
      </datalist>
    </div>
  );
}
