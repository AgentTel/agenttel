/** A browser service, by how its name ends: "-web", "-frontend" or "-browser". */
export function isFrontendService(serviceName: string): boolean {
  return serviceName.endsWith('-web') || serviceName.endsWith('-frontend') || serviceName.endsWith('-browser')
}

/*
 * The trace pages mark a frontend service in violet, the --fe tokens (tokens.css): a kind
 * of service, not a status, so it follows the theme without borrowing a status colour.
 * Light keeps the violet it had: text #6d28d9 on #f5f3ff.
 */
export const FRONTEND_MARK = {
  /** A frontend service's chip: a soft fill and its text. */
  chip: 'bg-fe-soft text-fe-text',
  /** The chip's edge, for a chip with a border. */
  edge: 'border-[color-mix(in_srgb,var(--fe)_20%,transparent)]',
  /** The small "FE" label: a stronger fill under the same text. */
  label: 'bg-[color-mix(in_srgb,var(--fe)_30%,var(--surface))] text-fe-text',
  /** "FE" as text alone. */
  text: 'text-fe-text',
} as const
