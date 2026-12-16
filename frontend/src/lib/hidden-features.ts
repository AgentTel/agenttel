/**
 * Features that are built but hidden, because they said they worked when they
 * didn't. Nothing is deleted: the code stays behind `isHidden()`, and each entry
 * says what's missing.
 *
 * To bring one back, build what's missing, then delete its entry here.
 * TypeScript then points at every place that still asks about it.
 *
 * To review them all, start the dev server with VITE_SHOW_HIDDEN=true.
 * Production builds ignore the setting, so a release never shows them.
 */

export interface HiddenFeature {
  /** What people saw, in a few words. */
  what: string
  /** What has to be built before it comes back. */
  missing: string
}

export const HIDDEN_FEATURES = {
  businessValue: {
    what: 'Settings, Business Value tab',
    missing: 'Somewhere to keep the values (the endpoint stores nothing), and something that reads them, such as the report\'s cost lines',
  },
  digest: {
    what: 'Settings, Digest tab',
    missing: 'Recipients, a schedule and a way to send it: it never sends',
  },
  agentSensitivity: {
    what: 'Agent settings, Sensitivity slider and "More settings coming soon"',
    missing: 'An agent that reads the value, as none does: wire it into the thresholds, or drop it',
  },
  ssoSignIn: {
    what: 'Sign-in page, Sign in with SSO and Remember me',
    missing: 'OAuth or OIDC sign-in, and a longer session when Remember me is ticked',
  },
  displayPreferences: {
    what: 'Settings, General: Date Format and Timezone',
    missing: 'Something that reads them, as they\'re saved but unused: wire them into the formatters, or drop them',
  },
  tenantCard: {
    what: 'Settings, General: Tenant card',
    missing: 'An endpoint the card can read its details from, or drop the card',
  },
  llmBudget: {
    what: 'LLM usage, monthly budget and its cost alert',
    missing: 'Somewhere to keep the budget (the endpoint stores nothing), the spend for the month so far, and a notice when it\'s crossed',
  },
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
