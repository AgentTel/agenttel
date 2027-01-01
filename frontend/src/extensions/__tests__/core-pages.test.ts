import { describe, expect, it } from 'vitest'
// The build's registry loads first, as in the app: an installed one includes the core parts.
import '@extensions'
import { coreExtensionParts } from '../index'

describe("the core build's registry", () => {
  it('adds no pages of its own: every core page is in routes.tsx', () => {
    expect(coreExtensionParts.flatMap(part => part.routes ?? [])).toEqual([])
  })

  it('declares no agent-page sections', () => {
    expect(coreExtensionParts.flatMap(part => part.agentSections ?? [])).toEqual([])
  })
})
