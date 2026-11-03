/**
 * Features that are built but hidden, because they said they worked when they
 * didn't. Nothing is deleted: the code stays behind `isHidden()`, and each entry
 * names the GitHub issue that says what's missing.
 *
 * To bring one back, build what its issue asks for, then delete its entry here.
 * TypeScript then points at every place that still asks about it.
 *
 * To review them all, start the dev server with VITE_SHOW_HIDDEN=true.
 * Production builds ignore the setting, so a release never shows them.
 */

export interface HiddenFeature {
  /** The GitHub issue that says what's missing. */
  issue: number
  /** What people saw, in a few words. */
  what: string
}

export const HIDDEN_FEATURES = {
  businessValue: { issue: 228, what: 'Settings, Business Value tab' },
  digest: { issue: 229, what: 'Settings, Digest tab' },
  agentSensitivity: { issue: 231, what: 'Agent settings, Sensitivity slider and "More settings coming soon"' },
  ssoSignIn: { issue: 232, what: 'Sign-in page, Sign in with SSO and Remember me' },
  displayPreferences: { issue: 233, what: 'Settings, General: Date Format and Timezone' },
  tenantCard: { issue: 234, what: 'Settings, General: Tenant card' },
  incidentSlots: { issue: 237, what: 'Incident slots in a build with no incident source' },
  llmBudget: { issue: 247, what: 'LLM usage, monthly budget and its cost alert' },
} as const satisfies Record<string, HiddenFeature>

export type HiddenFeatureId = keyof typeof HIDDEN_FEATURES

/** True on the dev server started with VITE_SHOW_HIDDEN=true. */
function showingHidden(): boolean {
  return import.meta.env.DEV && import.meta.env.VITE_SHOW_HIDDEN === 'true'
}

/** True while a feature is hidden. */
export function isHidden(id: HiddenFeatureId): boolean {
  return id in HIDDEN_FEATURES && !showingHidden()
}
