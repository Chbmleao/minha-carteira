import type { ReconciliationView } from "../api/types";
import { Card } from "./Card";
import { formatBRL, formatDate } from "../lib/format";

interface DashboardReconciliationProps {
  data: ReconciliationView;
}

const CATEGORY_LABELS: Record<string, string> = {
  tesouro: "Tesouro Direto",
  renda_fixa: "Renda fixa",
};

function formatQty(value: number) {
  return value.toLocaleString("pt-BR", { maximumFractionDigits: 8 });
}

/**
 * Fixed income and position divergences from the B3 monthly report.
 *
 * The divergence table is the point: quantities are shown side by side and left
 * for the reader to act on, because correcting them changes the acquisition cost
 * behind the Bens e Direitos ficha.
 */
export function DashboardReconciliation({ data }: DashboardReconciliationProps) {
  const { reference_date, fixed_income, fixed_income_total, divergences } = data;
  if (reference_date == null) return null;

  return (
    <div className="space-y-6">
      {fixed_income.length > 0 && (
        <Card
          title="Renda fixa"
          action={
            <span className="text-xs text-neutral-500 dark:text-neutral-400">
              Posição da B3 em {formatDate(reference_date)}
            </span>
          }
        >
          <p className="mb-3 text-sm text-neutral-500 dark:text-neutral-400">
            Só existe no relatório de posição, e já está somada no valor total
            acima. Detalhe por título:{" "}
            <span className="font-semibold text-neutral-800 dark:text-neutral-100">
              {formatBRL(fixed_income_total)}
            </span>
          </p>
          <div className="overflow-x-auto">
            <table className="w-full min-w-[28rem] border-collapse text-sm">
              <thead>
                <tr className="border-b border-neutral-200 text-xs dark:border-neutral-800">
                  <th
                    scope="col"
                    className="px-3 py-2 text-left font-medium text-neutral-500 dark:text-neutral-400"
                  >
                    Título
                  </th>
                  <th
                    scope="col"
                    className="px-3 py-2 text-left font-medium text-neutral-500 dark:text-neutral-400"
                  >
                    Tipo
                  </th>
                  <th
                    scope="col"
                    className="px-3 py-2 text-right font-medium text-neutral-500 dark:text-neutral-400"
                  >
                    Valor
                  </th>
                </tr>
              </thead>
              <tbody className="divide-y divide-neutral-100 dark:divide-neutral-800/70">
                {fixed_income.map((item) => (
                  <tr key={`${item.category}-${item.product}`}>
                    <td className="px-3 py-2 text-neutral-700 dark:text-neutral-200">
                      {item.product}
                    </td>
                    <td className="px-3 py-2 text-neutral-500 dark:text-neutral-400">
                      {CATEGORY_LABELS[item.category] ?? item.category}
                    </td>
                    <td className="px-3 py-2 text-right tabular-nums text-neutral-700 dark:text-neutral-200">
                      {formatBRL(item.value)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Card>
      )}

      {divergences.length > 0 && (
        <Card
          title="Divergências com a B3"
          action={
            <span className="text-xs text-neutral-500 dark:text-neutral-400">
              {divergences.length} ativo(s)
            </span>
          }
        >
          <p className="mb-3 text-sm text-neutral-500 dark:text-neutral-400">
            O Resumo de Negociação só registra compra e venda. Bonificação,
            grupamento, amortização e conversão não aparecem nele, então a
            quantidade calculada se afasta da real. A coluna da B3 é a que vale.
          </p>
          <div className="overflow-x-auto">
            <table className="w-full min-w-[36rem] border-collapse text-sm">
              <thead>
                <tr className="border-b border-neutral-200 text-xs dark:border-neutral-800">
                  <th
                    scope="col"
                    className="px-3 py-2 text-left font-medium text-neutral-500 dark:text-neutral-400"
                  >
                    Ativo
                  </th>
                  <th
                    scope="col"
                    className="px-3 py-2 text-right font-medium text-neutral-500 dark:text-neutral-400"
                  >
                    Qtd calculada
                  </th>
                  <th
                    scope="col"
                    className="px-3 py-2 text-right font-medium text-neutral-500 dark:text-neutral-400"
                  >
                    Qtd na B3
                  </th>
                  <th
                    scope="col"
                    className="px-3 py-2 text-right font-medium text-neutral-500 dark:text-neutral-400"
                  >
                    Diferença
                  </th>
                  <th
                    scope="col"
                    className="px-3 py-2 text-right font-medium text-neutral-500 dark:text-neutral-400"
                  >
                    Alugado
                  </th>
                </tr>
              </thead>
              <tbody className="divide-y divide-neutral-100 dark:divide-neutral-800/70">
                {divergences.map((row) => (
                  <tr key={row.ticker}>
                    <td className="px-3 py-2 font-medium text-neutral-800 dark:text-neutral-100">
                      {row.ticker}
                    </td>
                    <td className="px-3 py-2 text-right tabular-nums text-neutral-700 dark:text-neutral-200">
                      {formatQty(row.traded_quantity)}
                    </td>
                    <td className="px-3 py-2 text-right tabular-nums text-neutral-700 dark:text-neutral-200">
                      {row.reported_quantity === 0 ? (
                        <span className="text-rose-600 dark:text-rose-400">
                          não possui
                        </span>
                      ) : (
                        formatQty(row.reported_quantity)
                      )}
                    </td>
                    <td
                      className={
                        row.difference > 0
                          ? "px-3 py-2 text-right tabular-nums text-amber-700 dark:text-amber-400"
                          : "px-3 py-2 text-right tabular-nums text-sky-700 dark:text-sky-400"
                      }
                    >
                      {row.difference > 0 ? "+" : ""}
                      {formatQty(row.difference)}
                    </td>
                    <td className="px-3 py-2 text-right tabular-nums text-neutral-500 dark:text-neutral-400">
                      {row.on_loan > 0 ? formatQty(row.on_loan) : "-"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Card>
      )}
    </div>
  );
}
