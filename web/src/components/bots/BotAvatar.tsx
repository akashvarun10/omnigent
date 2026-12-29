import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import { PixelOmni } from "@/components/pixelAvatars/PixelOmni";
import {
  axel,
  brio,
  cora,
  echo,
  juno,
  koda,
  milo,
  nimbus,
  orbit,
  otto,
  quill,
  rivet,
  ruby,
  sol,
  stella,
  wisp,
  ziggy,
} from "@/components/pixelAvatars/avatars";
import type {
  PixelAvatarDefinition,
  PixelDetail,
  PixelEmotion,
  PixelScene,
} from "@/components/pixelAvatars/types";
import type { BotLiveStatus } from "@/lib/botsApi";
import { cn } from "@/lib/utils";

export interface BotAvatarPreset {
  readonly id: string;
  readonly label: string;
  readonly avatar: PixelAvatarDefinition;
}

export const BOT_AVATAR_PRESETS: readonly BotAvatarPreset[] = [
  { id: "otto", label: "Otto", avatar: otto },
  { id: "orbit", label: "Orbit", avatar: orbit },
  { id: "echo", label: "Echo", avatar: echo },
  { id: "quill", label: "Quill", avatar: quill },
  { id: "rivet", label: "Rivet", avatar: rivet },
  { id: "sol", label: "Sol", avatar: sol },
  { id: "ziggy", label: "Ziggy", avatar: ziggy },
  { id: "juno", label: "Juno", avatar: juno },
  { id: "koda", label: "Koda", avatar: koda },
  { id: "milo", label: "Milo", avatar: milo },
  { id: "nimbus", label: "Nimbus", avatar: nimbus },
  { id: "stella", label: "Stella", avatar: stella },
  { id: "wisp", label: "Wisp", avatar: wisp },
  { id: "brio", label: "Brio", avatar: brio },
  { id: "axel", label: "Axel", avatar: axel },
  { id: "cora", label: "Cora", avatar: cora },
  { id: "ruby", label: "Ruby", avatar: ruby },
];

const PRESET_BY_KEY = new Map<string, PixelAvatarDefinition>();
for (const preset of BOT_AVATAR_PRESETS) {
  PRESET_BY_KEY.set(preset.id.toLowerCase(), preset.avatar);
  PRESET_BY_KEY.set(preset.label.toLowerCase(), preset.avatar);
  PRESET_BY_KEY.set(preset.avatar.seed.toLowerCase(), preset.avatar);
}

function hashSeed(seed: string): number {
  let hash = 2166136261;
  for (let i = 0; i < seed.length; i++) {
    hash ^= seed.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  return hash >>> 0;
}

/** Resolve a bot avatar preset synchronously without WebCrypto or seeded.ts. */
export function resolveBotAvatar(seed: string): PixelAvatarDefinition {
  const normalized = seed.trim().toLowerCase();
  if (!normalized) return otto;
  const direct = PRESET_BY_KEY.get(normalized);
  if (direct) return direct;
  return BOT_AVATAR_PRESETS[hashSeed(normalized) % BOT_AVATAR_PRESETS.length]!.avatar;
}

export interface BotStatusVisual {
  readonly scene: PixelScene;
  readonly emotion: PixelEmotion;
  readonly ringClass: string;
  readonly dotClass: string;
  readonly label: string;
}

export const BOT_STATUS_VISUALS: Record<BotLiveStatus, BotStatusVisual> = {
  idle: {
    scene: "default",
    emotion: "default",
    ringClass: "ring-border",
    dotClass: "bg-muted-foreground/50",
    label: "Idle",
  },
  thinking: {
    scene: "thinking",
    emotion: "curious",
    ringClass: "ring-session-active/70",
    dotClass: "bg-session-active",
    label: "Thinking",
  },
  working: {
    scene: "processing",
    emotion: "default",
    ringClass: "ring-brand-accent/80",
    dotClass: "bg-brand-accent",
    label: "Working",
  },
  waiting: {
    scene: "waiting",
    emotion: "default",
    ringClass: "ring-warning/80",
    dotClass: "bg-warning",
    label: "Waiting",
  },
  blocked: {
    scene: "paused",
    emotion: "surprised",
    ringClass: "ring-destructive/80",
    dotClass: "bg-destructive",
    label: "Blocked",
  },
  done: {
    scene: "default",
    emotion: "happy",
    ringClass: "ring-success/80",
    dotClass: "bg-success",
    label: "Done",
  },
};

export interface BotAvatarProps {
  seed: string;
  name?: string;
  status?: BotLiveStatus;
  harness?: string | null;
  agentName?: string | null;
  size?: number;
  showHarnessBadge?: boolean;
  showStatusDot?: boolean;
  className?: string;
}

export function BotAvatar({
  seed,
  name,
  status = "idle",
  harness,
  agentName,
  size = 32,
  showHarnessBadge,
  showStatusDot = true,
  className,
}: BotAvatarProps) {
  const avatar = resolveBotAvatar(seed);
  const visual = BOT_STATUS_VISUALS[status];
  const detail: PixelDetail = size <= 24 ? 8 : size <= 40 ? 12 : 16;
  const animated = status === "working" || status === "thinking";
  const renderHarnessBadge = (showHarnessBadge ?? size >= 24) && Boolean(harness || agentName);
  const radiusClass = size <= 22 ? "rounded-md" : size <= 36 ? "rounded-lg" : "rounded-xl";
  const badgeSizeClass = size >= 44 ? "size-5 -right-1 -bottom-1" : "size-3.5 -right-1 -bottom-1";
  const iconSizeClass = size >= 44 ? "size-3" : "size-2.5";
  const dotSizeClass =
    size <= 22 ? "size-1.5 -right-0.5 -bottom-0.5" : "size-2 -right-0.5 -bottom-0.5";

  return (
    <span
      data-slot="bot-avatar"
      data-bot-status={status}
      className={cn("relative inline-flex shrink-0 items-center justify-center", className)}
      style={{ width: size, height: size }}
    >
      <span
        className={cn(
          "inline-flex size-full items-center justify-center overflow-hidden bg-card ring-[1.5px] ring-offset-1 ring-offset-background",
          radiusClass,
          visual.ringClass,
        )}
      >
        <PixelOmni
          avatar={avatar}
          size={size}
          detail={detail}
          scene={visual.scene}
          emotion={visual.emotion}
          animated={animated}
          aria-label={name ? `${name} (${visual.label})` : `${avatar.name} (${visual.label})`}
        />
      </span>
      {renderHarnessBadge ? (
        <span
          aria-hidden="true"
          data-slot="bot-avatar-harness"
          className={cn(
            "absolute inline-flex items-center justify-center rounded-full border border-border bg-card shadow-xs",
            badgeSizeClass,
          )}
        >
          <ComposerAgentIcon
            agent={{ name: agentName ?? harness ?? "", harness: harness ?? null }}
            className={iconSizeClass}
          />
        </span>
      ) : (
        showStatusDot && (
          <span
            aria-hidden="true"
            data-slot="bot-avatar-status-dot"
            className={cn(
              "absolute rounded-full border border-background",
              dotSizeClass,
              visual.dotClass,
            )}
          />
        )
      )}
    </span>
  );
}
