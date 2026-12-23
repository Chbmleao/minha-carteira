import type { ReactNode } from "react";

import { extractErrorMessage } from "../api/client";
import { useImportStatus } from "../api/hooks";
import type { ImportKind, ImportStatus } from "../api/types";
import { ErrorBanner } from "../components/ErrorBanner";
import { ImportPageUploadCard } from "../components/ImportPageUploadCard";
import { PageHeader } from "../components/PageHeader";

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
      "Todas as compras e vendas, operação a operação. Junto com a Movimentação, reconstrói a carteira dia a dia para a rentabilidade.",
    b3Path: "Extratos › Negociação",
    b3Steps: [
      <>
        Mesma tela do resumo, mas na visão detalhada. Se o botão flutuante
        estiver como <B3Item>Ver detalhe</B3Item>, clique nele para voltar à
        lista operação a operação.
      </>,
      <>
        Em <B3Item>Filtrar</B3Item>, use o período mais longo possível: a
        rentabilidade só cobre o intervalo exportado.
      </>,
      <>
        Clique em <B3Item>Baixar</B3Item> e escolha{" "}
        <span className="italic">Arquivo em Excel para ser importado em planilhas</span>.
      </>,
    ],
    statusKey: "transactions",
  },
  {
    kind: "movimentacao",
    title: "Movimentação",
    sheet: "Movimentação",
    description:
      "Proventos, desdobramentos, bonificações, incorporações e compras de Tesouro Direto. Completa a Negociação na rentabilidade.",
    b3Path: "Extratos › Movimentação",
    b3Steps: [
      <>
        No menu lateral, abra <B3Item>Extratos</B3Item> e escolha a aba{" "}
        <B3Item>Movimentação</B3Item>.
      </>,
      <>
        Em <B3Item>Filtrar</B3Item>, use o período mais longo possível: a
        rentabilidade só cobre o intervalo exportado.
      </>,
      <>
        Clique em <B3Item>Baixar</B3Item> e escolha{" "}
        <span className="italic">Arquivo em Excel para ser importado em planilhas</span>.
      </>,
    ],
    b3Warning: (
      <>
        Cada importação substitui só o período que o arquivo cobre, então
        arquivos de períodos diferentes se acumulam.
      </>
    ),
    statusKey: "movements",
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

// The position summary and Proventos exports, and manual trades, stay hidden
// until the screens that depend on them are finished.
const VISIBLE_KINDS: ImportKind[] = ["posicao", "transactions", "movimentacao"];
const VISIBLE_UPLOADS = VISIBLE_KINDS.flatMap((kind) =>
  UPLOADS.filter((upload) => upload.kind === kind),
);

export function ImportPage() {
  const importStatus = useImportStatus();

  return (
    <div className="space-y-10">
      <PageHeader
        title="Importar"
        description="Carregue seus extratos da B3: a posição atualiza a carteira, as metas e o aporte; Negociação e Movimentação alimentam a rentabilidade."
      />

      <section className="space-y-4">
        <div>
          <h2 className="text-base font-semibold text-neutral-800 dark:text-neutral-100">
            Extratos da B3
          </h2>
          <p className="mt-0.5 text-sm text-neutral-500 dark:text-neutral-400">
            Baixe os extratos na{" "}
            <a
              href={B3_PORTAL_URL}
              target="_blank"
              rel="noreferrer"
              className="font-medium text-brand-600 underline underline-offset-2 hover:text-brand-700 dark:text-brand-300 dark:hover:text-brand-200"
            >
              Área do Investidor da B3
            </a>{" "}
            (formato <code className="font-mono">.xlsx</code>) e envie abaixo. O
            caminho exato no portal está em{" "}
            <span className="font-medium">Como obter na B3</span>.
          </p>
        </div>

        {importStatus.isError && (
          <ErrorBanner
            title="Não foi possível carregar o status das importações"
            message={extractErrorMessage(importStatus.error)}
            onRetry={() => void importStatus.refetch()}
          />
        )}

        <div className="grid max-w-xl grid-cols-1 gap-4">
          {VISIBLE_UPLOADS.map((upload) => (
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
    </div>
  );
}
