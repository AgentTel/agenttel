import { usePrefersReducedMotion } from '../../hooks/usePrefersReducedMotion'

export interface AgentPulseRingProps {
  status: 'running' | 'idle' | 'error' | 'stopped' | 'learning'
  color: string
  size?: number
  className?: string
}

function hexToRgba(hex: string, alpha: number): string {
  const r = parseInt(hex.slice(1, 3), 16)
  const g = parseInt(hex.slice(3, 5), 16)
  const b = parseInt(hex.slice(5, 7), 16)
  return `rgba(${r},${g},${b},${alpha})`
}

// Inject keyframes once into document head
if (typeof document !== 'undefined' && !document.getElementById('agent-pulse-ring-kf')) {
  const style = document.createElement('style')
  style.id = 'agent-pulse-ring-kf'
  style.textContent = '@keyframes agentPulseRing{0%{transform:scale(1);opacity:.5}100%{transform:scale(2.5);opacity:0}}'
  document.head.appendChild(style)
}

const STATUS_DOT_COLOR: Record<string, string | null> = {
  running: null,   // uses agent brand color
  error: '#ef4444',
  idle: '#f59e0b',
  stopped: '#71717a',
  learning: null,  // uses agent brand color
}

const RING_CONFIG: Record<string, { count: number; duration: number; colorOverride?: string }> = {
  running: { count: 2, duration: 2 },
  error: { count: 1, duration: 1, colorOverride: '#ef4444' },
  idle: { count: 1, duration: 3 },
  stopped: { count: 0, duration: 0 },
  learning: { count: 1, duration: 3 },
}

export function AgentPulseRing({ status, color, size = 8, className = '' }: AgentPulseRingProps) {
  const prefersReducedMotion = usePrefersReducedMotion()

  const dotColor = STATUS_DOT_COLOR[status] ?? color
  const ring = RING_CONFIG[status] ?? { count: 0, duration: 0 }
  const ringColor = ring.colorOverride ?? color
  const showRings = ring.count > 0 && !prefersReducedMotion

  return (
    <span
      className={className}
      style={{
        position: 'relative',
        display: 'inline-flex',
        alignItems: 'center',
        justifyContent: 'center',
        width: size,
        height: size,
        flexShrink: 0,
      }}
    >
      {showRings &&
        Array.from({ length: ring.count }, (_, i) => (
          <span
            key={i}
            style={{
              position: 'absolute',
              inset: 0,
              borderRadius: '50%',
              border: `1.5px solid ${hexToRgba(ringColor, 0.4)}`,
              animation: `agentPulseRing ${ring.duration}s ease-out infinite`,
              animationDelay: i === 1 ? '0.4s' : '0s',
            }}
          />
        ))}
      <span
        style={{
          width: size,
          height: size,
          borderRadius: '50%',
          backgroundColor: dotColor,
          position: 'relative',
          zIndex: 1,
        }}
        aria-hidden="true"
      />
    </span>
  )
}
