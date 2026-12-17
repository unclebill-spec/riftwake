import type { Drop, ShotType } from "@/game/types";

/**
 * World-drop look. Every power-up that changes projectile function or type has its own
 * neon hue (shot types match their spell colour in render.ts). Gear and weapons use a
 * framed gold plate instead of a neon orb, so they never read as power-ups.
 */
export const DROP_ICON_WORLD = 40; // ≈23 CSS px at VIEW_ZOOM 0.58
export const DROP_HALO_WORLD = 30;

export const SHOT_HEX: Record<ShotType, string> = {
  bolt: "#5ef2ff",
  beam: "#ff4ad8",
  wave: "#b46bff",
  fire: "#ff7a29",
  ice: "#d7f4ff",
  water: "#2ee0c0",
};

export type PowerKey = ShotType | "speed" | "amount" | "rage";

export const POWER_HEX: Record<PowerKey, string> = {
  ...SHOT_HEX,
  speed: "#ffe94a",
  amount: "#7dff5a",
  rage: "#ff2e4d",
};

export const POWER_GLYPH: Record<PowerKey, string> = {
  bolt: "B",
  beam: "|",
  wave: "~",
  fire: "F",
  ice: "*",
  water: "W",
  speed: "»",
  amount: "+",
  rage: "!",
};

export const GEAR_HEX = "#e0b15a";

/** Cosmetic spawn pop. Small, overshoot ~1.25, then settle. Never affects pickup. */
export const DROP_POP = 0.3;

/** Off-screen drop markers only reach this many screen-lengths from the hero. */
export const DROP_HINT_SCREENS = 1.2;

export function dropColor(d: Pick<Drop, "kind" | "mod" | "shot">): string {
  const key = powerKey(d);
  return key ? POWER_HEX[key] : GEAR_HEX;
}

/** Scale for a drop's spawn pop. Settled drops (age >= DROP_POP) stay at 1. */
export function dropPopScale(age: number): number {
  if (!(age < DROP_POP)) return 1;
  const u = age <= 0 ? 0 : age / DROP_POP;
  const up = 0.68;
  if (u < up) {
    const k = u / up;
    const e = 1 - (1 - k) * (1 - k);
    return 0.2 + 1.05 * e;
  }
  const k = (u - up) / (1 - up);
  return 1.25 - 0.25 * k;
}

/**
 * Idle sparkle on a settled drop. Period is 1.5–2.49 s from the drop index.
 * `nowMs` is the render clock. No gameplay rng.
 */
export function dropTwinkle(index: number, nowMs: number): { on: boolean; x: number; y: number; size: number } {
  const period = 1.5 + ((index * 17) % 100) / 100;
  const shift = ((index * 13) % 97) / 97 * period;
  const local = (((nowMs / 1000) + shift) % period + period) % period;
  return {
    on: local < 0.12,
    x: ((index * 19) % 9) - 4,
    y: -14 + ((index * 11) % 7),
    size: 1 + (index % 2),
  };
}

/** True when an alive drop should get an edge marker: off-screen, but within DROP_HINT_SCREENS. */
export function showDropHint(dist: number, screen: number, onScreen: boolean): boolean {
  if (onScreen || !(dist > 0)) return false;
  return dist <= DROP_HINT_SCREENS * screen;
}

export function powerKey(d: Pick<Drop, "kind" | "mod" | "shot">): PowerKey | null {
  if (d.kind === "rage") return "rage";
  if (d.kind === "type" && d.shot) return d.shot;
  if (d.kind === "mod" && d.mod) return d.mod;
  return null;
}

/** Short text floated over the hero's head on pickup (~1 s, then fades). */
export const PICKUP_LABEL: Record<PowerKey, string> = {
  bolt: "Bolt Shot",
  beam: "Beam Shot",
  wave: "Wave Shot",
  fire: "Fire Shot",
  ice: "Ice Shot",
  water: "Water Shot",
  speed: "Speed Up",
  amount: "+1 Shot",
  rage: "Rage!",
};
