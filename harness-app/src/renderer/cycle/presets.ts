import type { PermissionMode } from "../../shared/permissions";
import type { AccessMode } from "../shell/feedModel";
import type { CyclePreset, CyclePresetId } from "./types";

const MODE_RANK: Record<AccessMode, number> = {
  plan: 0,
  careful: 1,
  smart: 2,
  ultra: 3,
};

const PERMISSION_RANK: Record<PermissionMode, number> = {
  read_only: 0,
  ask: 1,
  full: 2,
};

export const CYCLE_PRESETS: readonly CyclePreset[] = [
  {
    id: "custom",
    slug: "custom",
    labelEn: "Custom",
    labelRu: "Свой",
    descriptionEn: "Run the task with the current access mode and deadline.",
    descriptionRu: "Выполнить задачу с текущим режимом доступа и сроком.",
    recommendedPermission: "ask",
    planBeforeEdit: false,
    network: "denied",
  },
  {
    id: "bugfix",
    slug: "bugfix",
    labelEn: "Bugfix",
    labelRu: "Исправление бага",
    descriptionEn: "Reproduce, write failing test, patch atomically, verify.",
    descriptionRu: "Воспроизведение, тест, атомарная правка и проверка.",
    recommendedPermission: "ask",
    planBeforeEdit: true,
    network: "denied",
  },
  {
    id: "refactor",
    slug: "refactor",
    labelEn: "Refactor",
    labelRu: "Рефакторинг",
    descriptionEn: "Structured plan before edits, diff review, full checks.",
    descriptionRu: "Предплан до правок, проверка diff и тесты.",
    recommendedPermission: "ask",
    planBeforeEdit: true,
    network: "denied",
  },
  {
    id: "audit",
    slug: "audit",
    labelEn: "Security & Audit",
    labelRu: "Аудит (read-only)",
    descriptionEn: "Read-only inspection with findings, zero workspace edits.",
    descriptionRu: "Только чтение и отчёт о находках без правок файлов.",
    recommendedPermission: "read_only",
    planBeforeEdit: false,
    network: "denied",
  },
  {
    id: "migration",
    slug: "migration",
    labelEn: "Migration",
    labelRu: "Миграция",
    descriptionEn: "Multi-step migration with snapshot & rollback checkpoints.",
    descriptionRu: "Поэтапная миграция со снимком и точками отката.",
    recommendedPermission: "full",
    planBeforeEdit: true,
    network: "denied",
  },
] as const;

export function getPreset(id: CyclePresetId): CyclePreset {
  return CYCLE_PRESETS.find((p) => p.id === id) ?? CYCLE_PRESETS[0]!;
}

/** Filter check presets for the `/` composer menu. */
export function filterCheckPresets(query: string, language: "en" | "ru"): CyclePreset[] {
  const q = query.trim().replace(/^\/+/, "").toLocaleLowerCase();
  if (!q) return [...CYCLE_PRESETS];
  return CYCLE_PRESETS.filter((p) => {
    const hay = `${p.slug} ${p.id} ${p.labelEn} ${p.labelRu} ${p.descriptionEn} ${p.descriptionRu}`.toLocaleLowerCase();
    return hay.includes(q);
  });
}

/** Parse a leading `/bugfix …`, `/audit …` etc. check-preset command from the composer input. */
export function matchCheckPresetCommand(input: string): { preset: CyclePreset; goal: string } | null {
  const m = /^\/([a-z][a-z0-9-]*)(?:\s+([\s\S]*))?$/i.exec(input.trim());
  if (!m) return null;
  const cmd = m[1]!.toLowerCase();
  const preset = CYCLE_PRESETS.find((p) => p.slug === cmd && p.id !== "custom");
  if (!preset) return null;
  return { preset, goal: (m[2] ?? "").trim() };
}

export interface ResolvedPresetMode {
  mode: AccessMode;
  phase: "plan" | "build";
  /** True when the preset asked for wider rights than the owner's current cap and was clamped. */
  capped: boolean;
}

/**
 * Enforces permission monotonicity: picking a check preset through `/` MUST NEVER silently escalate
 * permissions above the owner's current access mode. A preset whose `planBeforeEdit` is true sets
 * `phase: "plan"` (read-only plan → owner review → approve starts implementation).
 */
export function resolvePresetMode(presetId: CyclePresetId, currentMode: AccessMode): ResolvedPresetMode {
  const preset = getPreset(presetId);
  if (preset.id === "custom") {
    // «Свой»: the task runs with the owner's access mode and deadline exactly as chosen.
    return { mode: currentMode, phase: currentMode === "plan" ? "plan" : "build", capped: false };
  }
  const currentRank = MODE_RANK[currentMode];
  const presetMode: AccessMode =
    preset.recommendedPermission === "read_only"
      ? "plan"
      : preset.recommendedPermission === "full"
        ? "ultra"
        : "careful";
  const capped = MODE_RANK[presetMode] > currentRank;
  const mode: AccessMode = capped ? currentMode : presetMode;
  const phase: "plan" | "build" =
    currentMode === "plan" || presetMode === "plan" || preset.planBeforeEdit ? "plan" : "build";
  return { mode, phase, capped };
}

/** Legacy rank helper for settings that still read `PermissionMode`. */
export function clampPermissionToCap(target: PermissionMode, cap: PermissionMode): { permission: PermissionMode; capped: boolean } {
  const capped = PERMISSION_RANK[target] > PERMISSION_RANK[cap];
  return { permission: capped ? cap : target, capped };
}
