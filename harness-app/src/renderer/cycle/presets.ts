import type { PermissionMode } from "../../shared/permissions";
import type { CycleDraft, CyclePreset, CyclePresetId } from "./types";

const PERMISSION_RANK: Record<PermissionMode, number> = {
  read_only: 0,
  ask: 1,
  full: 2,
};

export const CYCLE_PRESETS: readonly CyclePreset[] = [
  {
    id: "custom",
    labelEn: "Custom",
    labelRu: "Свой",
    descriptionEn: "Configure goal, role, and limits manually.",
    descriptionRu: "Ручная настройка цели, роли и лимитов.",
    recommendedPermission: "ask",
    defaultRole: "lead",
    planBeforeEdit: false,
    network: "denied",
  },
  {
    id: "bugfix",
    labelEn: "Bugfix",
    labelRu: "Исправление бага",
    descriptionEn: "Reproduce, write failing test, patch atomically, verify.",
    descriptionRu: "Воспроизведение, тест, атомарная правка и проверка.",
    recommendedPermission: "ask",
    defaultRole: "qa-engineer",
    planBeforeEdit: true,
    network: "denied",
  },
  {
    id: "refactor",
    labelEn: "Refactor",
    labelRu: "Рефакторинг",
    descriptionEn: "Structured plan before edits, diff review, full checks.",
    descriptionRu: "Предплан до правок, проверка diff и тесты.",
    recommendedPermission: "ask",
    defaultRole: "reviewer",
    planBeforeEdit: true,
    network: "denied",
  },
  {
    id: "audit",
    labelEn: "Security & Audit",
    labelRu: "Аудит (read-only)",
    descriptionEn: "Read-only inspection with findings, zero workspace edits.",
    descriptionRu: "Только чтение и отчёт о находках без правок файлов.",
    recommendedPermission: "read_only",
    defaultRole: "security-auditor",
    planBeforeEdit: false,
    network: "denied",
  },
  {
    id: "migration",
    labelEn: "Migration",
    labelRu: "Миграция",
    descriptionEn: "Multi-step migration with snapshot & rollback checkpoints.",
    descriptionRu: "Поэтапная миграция со снимком и точками отката.",
    recommendedPermission: "full",
    defaultRole: "lead",
    planBeforeEdit: true,
    network: "denied",
  },
] as const;

export function getPreset(id: CyclePresetId): CyclePreset {
  return CYCLE_PRESETS.find((p) => p.id === id) ?? CYCLE_PRESETS[0]!;
}

/**
 * Enforces permission monotonicity: selecting a preset MUST NEVER silently escalate permissions
 * above the user's current cap (`currentPermission`). If the preset wants higher access or the
 * user overrides `recommendedPermission`, `overrideBadge` is marked `true`.
 */
export function applyPresetWithMonotonicity(
  presetId: CyclePresetId,
  currentPermission: PermissionMode,
  prev?: Partial<CycleDraft>,
): CycleDraft {
  const preset = getPreset(presetId);
  const currentRank = PERMISSION_RANK[currentPermission];
  const recRank = PERMISSION_RANK[preset.recommendedPermission];
  const cappedPermission: PermissionMode = recRank > currentRank ? currentPermission : preset.recommendedPermission;
  const overrideBadge = cappedPermission !== preset.recommendedPermission;

  return {
    goal: prev?.goal ?? "",
    preset: preset.id,
    role: preset.defaultRole,
    permission: cappedPermission,
    planBeforeEdit: preset.planBeforeEdit,
    deadlineKind: prev?.deadlineKind ?? "minutes",
    deadlineMinutes: prev?.deadlineMinutes ?? 30,
    network: "denied",
    usageTracked: prev?.usageTracked ?? false,
    maxTokens: prev?.maxTokens,
    maxUsd: prev?.maxUsd,
    skill: prev?.skill,
    slashCommand: prev?.slashCommand,
    overrideBadge,
  };
}
