import { useEffect, useMemo, useState } from "react";
import clsx from "clsx";

import { extractErrorMessage } from "../api/client";
import {
  useAllocationTargets,
  useSaveAllocationTargets,
} from "../api/hooks";
import type {
  AllocationGroupKey,
  AssetTarget,
  TargetsUpdate,
  TargetsView,
} from "../api/types";
import { Card } from "../components/Card";
import { ErrorBanner } from "../components/ErrorBanner";
import { LoadingSpinner } from "../components/LoadingSpinner";
import { PageHeader } from "../components/PageHeader";
import { formatBRL, formatPct } from "../lib/format";
import { useToast } from "../lib/toast";

const TICKER_GROUPS: { value: AllocationGroupKey; label: string }[] = [
  { value: "fii", label: "FII" },
  { value: "exterior", label: "Exterior" },
  { value: "acoes_br", label: "Ações Brasil" },
];

interface AssetDraft {
  pct: string;
  group: AllocationGroupKey;
}

/**
 * A percentage input as integer hundredths, or `null` when it is not a number
 * in [0, 100] with at most two decimals. Integers keep 33,33 x 3 exact.
 */
function toHundredths(value: string): number | null {
  const text = value.trim();
  if (!text) return 0;
  const match = /^(\d+)(?:[.,](\d{1,2}))?$/.exec(text);
  if (!match) return null;
  const hundredths = Number(match[1]) * 100 + Number((match[2] ?? "").padEnd(2, "0"));
  return hundredths <= 10000 ? hundredths : null;
}

function isFull(hundredths: number): boolean {
  return Math.abs(hundredths - 10000) <= 1;
}

function pctInput(value: number): string {
  return String(value).replace(".", ",");
}

function seed(view: TargetsView) {
  const groups = Object.fromEntries(
    view.groups.map((g) => [g.group, pctInput(g.target_pct)]),
  ) as Record<AllocationGroupKey, string>;
  const assets: Record<string, AssetDraft> = {};
  for (const asset of view.assets) {
    assets[asset.key] = { pct: pctInput(asset.target_pct), group: asset.group };
  }
  return { groups, assets };
}

function SumBadge({ hundredths, ok }: { hundredths: number; ok: boolean }) {
  return (
    <span
      className={clsx(
        "tabular-nums text-sm font-semibold",
        ok
          ? "text-neutral-600 dark:text-neutral-300"
          : "text-rose-600 dark:text-rose-400",
      )}
    >
      Soma: {formatPct(hundredths / 100)}
    </span>
  );
}

function Badge({ children }: { children: string }) {
  return (
    <span className="rounded-full bg-neutral-100 px-2 py-0.5 text-xs font-medium text-neutral-500 dark:bg-neutral-800 dark:text-neutral-400">
      {children}
    </span>
  );
}

function PctInput({
  value,
  invalid,
  label,
  onChange,
}: {
  value: string;
  invalid: boolean;
  label: string;
  onChange: (value: string) => void;
}) {
  return (
    <div className="inline-flex items-center gap-1">
      <input
        type="text"
        inputMode="decimal"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        aria-label={label}
        aria-invalid={invalid}
        className={clsx(
          "w-20 rounded-md border bg-white px-2 py-1 text-right tabular-nums text-neutral-900 focus:outline-none focus:ring-1 dark:bg-neutral-950 dark:text-neutral-100",
          invalid
            ? "border-rose-400 focus:border-rose-500 focus:ring-rose-500"
            : "border-neutral-300 focus:border-brand-500 focus:ring-brand-500 dark:border-neutral-700",
        )}
      />
      <span className="text-neutral-400">%</span>
    </div>
  );
}

/** Target editor: a share per group, then a share per asset inside its group. */
export function TargetsPage() {
  const targets = useAllocationTargets();
  const save = useSaveAllocationTargets();
  const { notify } = useToast();

  const [groupDraft, setGroupDraft] = useState<Record<AllocationGroupKey, string> | null>(null);
  const [assetDraft, setAssetDraft] = useState<Record<string, AssetDraft>>({});
  const [dirty, setDirty] = useState(false);

  // A background refetch (quote refresh, import) must not wipe unsaved edits.
  useEffect(() => {
    if (!targets.data || dirty) return;
    const drafts = seed(targets.data);
    setGroupDraft(drafts.groups);
    setAssetDraft(drafts.assets);
  }, [targets.data, dirty]);

  const view = targets.data;

  const check = useMemo(() => {
    if (!view || !groupDraft) return null;
    const groupPct = Object.fromEntries(
      view.groups.map((g) => [g.group, toHundredths(groupDraft[g.group] ?? "")]),
    ) as Record<AllocationGroupKey, number | null>;
    const assetPct: Record<string, number | null> = {};
    const groupSums = Object.fromEntries(
      view.groups.map((g) => [g.group, 0]),
    ) as Record<AllocationGroupKey, number>;
    for (const asset of view.assets) {
      const draft = assetDraft[asset.key];
      if (!draft) continue;
      const pct = toHundredths(draft.pct);
      assetPct[asset.key] = pct;
      groupSums[draft.group] += pct ?? 0;
    }
    const groupTotal = Object.values(groupPct).reduce<number>((sum, p) => sum + (p ?? 0), 0);
    const groupOk = Object.fromEntries(
      view.groups.map((g) => {
        const sum = groupSums[g.group];
        const target = groupPct[g.group] ?? 0;
        return [g.group, target === 0 ? sum === 0 || isFull(sum) : isFull(sum)];
      }),
    ) as Record<AllocationGroupKey, boolean>;
    const anyInvalid =
      Object.values(groupPct).some((p) => p === null) ||
      Object.values(assetPct).some((p) => p === null);
    const canSave =
      !anyInvalid && isFull(groupTotal) && Object.values(groupOk).every(Boolean);
    return { groupPct, assetPct, groupSums, groupTotal, groupOk, canSave };
  }, [view, groupDraft, assetDraft]);

  const editGroup = (group: AllocationGroupKey, value: string) => {
    setDirty(true);
    setGroupDraft((prev) => (prev ? { ...prev, [group]: value } : prev));
  };

  const editAsset = (key: string, change: Partial<AssetDraft>) => {
    setDirty(true);
    setAssetDraft((prev) => ({ ...prev, [key]: { ...prev[key], ...change } }));
  };

  const handleSave = () => {
    if (!view || !groupDraft || !check?.canSave) return;
    const payload: TargetsUpdate = {
      groups: view.groups.map((g) => ({
        group: g.group,
        target_pct: (check.groupPct[g.group] ?? 0) / 100,
      })),
      assets: view.assets.map((asset) => ({
        key: asset.key,
        group: assetDraft[asset.key]?.group ?? asset.group,
        target_pct: (check.assetPct[asset.key] ?? 0) / 100,
      })),
    };
    save.mutate(payload, {
      onSuccess: () => {
        setDirty(false);
        notify("Metas salvas", "success");
      },
    });
  };

  const assetsOf = (group: AllocationGroupKey): AssetTarget[] =>
    view?.assets.filter((asset) => assetDraft[asset.key]?.group === group) ?? [];

  return (
    <div className="space-y-6">
      <PageHeader
        title="Metas"
        description="Quanto da carteira cada grupo deve ter e, dentro de cada grupo, quanto cabe a cada ativo."
      />

      {targets.isLoading && (
        <Card>
          <LoadingSpinner label="Carregando metas..." />
        </Card>
      )}

      {targets.isError && (
        <ErrorBanner
          message={extractErrorMessage(targets.error)}
          onRetry={() => void targets.refetch()}
        />
      )}

      {view && groupDraft && check && (
        <>
          {view.unset_count > 0 && (
            <div className="rounded-lg border border-amber-300 bg-amber-50 px-4 py-3 text-sm text-amber-800 dark:border-amber-800 dark:bg-amber-950/50 dark:text-amber-200">
              {view.unset_count} ativos sem meta
            </div>
          )}
          {view.warnings.length > 0 && (
            <div className="rounded-lg border border-amber-300 bg-amber-50 px-4 py-3 text-sm text-amber-800 dark:border-amber-800 dark:bg-amber-950/50 dark:text-amber-200">
              <ul className="list-disc space-y-0.5 pl-5">
                {view.warnings.map((warning, i) => (
                  <li key={i}>{warning}</li>
                ))}
              </ul>
            </div>
          )}

          <div className="flex flex-wrap items-center justify-between gap-3">
            <SumBadge hundredths={check.groupTotal} ok={isFull(check.groupTotal)} />
            <button
              type="button"
              onClick={handleSave}
              disabled={!check.canSave || save.isPending}
              className="inline-flex items-center gap-2 rounded-lg bg-brand-600 px-4 py-2 text-sm font-medium text-white shadow-sm transition-colors hover:bg-brand-700 disabled:cursor-not-allowed disabled:opacity-60"
            >
              {save.isPending && <LoadingSpinner className="h-4 w-4 border-white" />}
              Salvar
            </button>
          </div>

          <fieldset disabled={save.isPending} className="space-y-6">
            {view.groups.map((group) => {
              const rows = assetsOf(group.group);
              return (
                <Card
                  key={group.group}
                  title={group.label}
                  action={
                    <PctInput
                      value={groupDraft[group.group] ?? ""}
                      invalid={check.groupPct[group.group] === null}
                      label={`Meta de ${group.label}`}
                      onChange={(value) => editGroup(group.group, value)}
                    />
                  }
                >
                  <div className="overflow-x-auto">
                    <table className="w-full min-w-[520px] text-sm">
                      <thead>
                        <tr className="border-b border-neutral-200 text-left text-xs uppercase tracking-wide text-neutral-500 dark:border-neutral-800 dark:text-neutral-400">
                          <th className="py-2 pr-3 font-medium">Ativo</th>
                          <th className="px-3 py-2 text-right font-medium">Atual</th>
                          <th className="px-3 py-2 text-right font-medium">Meta no grupo</th>
                          <th className="py-2 pl-3 font-medium">Grupo</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-neutral-100 dark:divide-neutral-800">
                        {rows.length === 0 && (
                          <tr>
                            <td
                              colSpan={4}
                              className="py-6 text-center text-sm text-neutral-500 dark:text-neutral-400"
                            >
                              Nenhum ativo neste grupo.
                            </td>
                          </tr>
                        )}
                        {rows.map((asset) => {
                          const draft = assetDraft[asset.key];
                          return (
                            <tr key={asset.key}>
                              <td className="py-2 pr-3">
                                <div className="flex flex-wrap items-center gap-2">
                                  <span className="font-medium text-neutral-800 dark:text-neutral-100">
                                    {asset.label}
                                  </span>
                                  {!asset.saved && <Badge>Sem meta</Badge>}
                                  {!asset.held && <Badge>Fora da carteira</Badge>}
                                </div>
                              </td>
                              <td className="px-3 py-2 text-right tabular-nums text-neutral-500 dark:text-neutral-400">
                                {formatBRL(asset.current_value)}
                              </td>
                              <td className="px-3 py-2 text-right">
                                <PctInput
                                  value={draft.pct}
                                  invalid={check.assetPct[asset.key] === null}
                                  label={`Meta de ${asset.label}`}
                                  onChange={(value) => editAsset(asset.key, { pct: value })}
                                />
                              </td>
                              <td className="py-2 pl-3">
                                {asset.kind === "ticker" && (
                                  <select
                                    value={draft.group}
                                    onChange={(e) =>
                                      editAsset(asset.key, {
                                        group: e.target.value as AllocationGroupKey,
                                      })
                                    }
                                    aria-label={`Grupo de ${asset.label}`}
                                    className="rounded-md border border-neutral-300 bg-white px-2 py-1 text-sm text-neutral-900 focus:border-brand-500 focus:outline-none focus:ring-1 focus:ring-brand-500 dark:border-neutral-700 dark:bg-neutral-950 dark:text-neutral-100"
                                  >
                                    {TICKER_GROUPS.map((option) => (
                                      <option key={option.value} value={option.value}>
                                        {option.label}
                                      </option>
                                    ))}
                                  </select>
                                )}
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                      <tfoot>
                        <tr className="border-t border-neutral-200 dark:border-neutral-800">
                          <td colSpan={4} className="py-2 text-right">
                            <SumBadge
                              hundredths={check.groupSums[group.group]}
                              ok={check.groupOk[group.group]}
                            />
                          </td>
                        </tr>
                      </tfoot>
                    </table>
                  </div>
                </Card>
              );
            })}
          </fieldset>
        </>
      )}
    </div>
  );
}
