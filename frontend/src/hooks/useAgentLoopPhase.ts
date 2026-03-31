import { useState, useEffect } from 'react'

const PHASES = ['observe', 'reason', 'decide', 'act'] as const
type LoopPhase = (typeof PHASES)[number] | 'idle'

export function useAgentLoopPhase(status: string): LoopPhase {
  const [phase, setPhase] = useState<LoopPhase>('observe')

  useEffect(() => {
    if (status !== 'running') {
      setPhase('idle')
      return
    }
    setPhase(PHASES[0])
    let idx = 0
    const timer = setInterval(() => {
      idx = (idx + 1) % PHASES.length
      setPhase(PHASES[idx]!)
    }, 2500)
    return () => clearInterval(timer)
  }, [status])

  return phase
}
