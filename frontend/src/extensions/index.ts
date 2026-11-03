/**
 * The registry: the built-in agents (SLO, Error Budget). An installed extension
 * replaces this module through the `@extensions` alias.
 */
import { errorBudgetExtension } from '../agents/error-budget/extension'
import { sloExtension } from '../agents/slo/extension'
import { mergeExtensions } from './merge'

export const coreExtensionParts = [sloExtension, errorBudgetExtension]

export const extensions = mergeExtensions(...coreExtensionParts)
