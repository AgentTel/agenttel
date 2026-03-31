import { useRef, useEffect } from 'react'
import { usePrefersReducedMotion } from '../../hooks/usePrefersReducedMotion'

export interface AgentThoughtParticlesProps {
  color: string
  phase?: 'observe' | 'reason' | 'decide' | 'act' | 'idle'
  particleCount?: number
  width?: number
  height?: number
  className?: string
}

interface Particle {
  angle: number
  baseRadius: number
  speed: number
  size: number
  oscillationPhase: number
}

const PHASE_CONFIG = {
  observe: { radiusMult: 1.2, speedMult: 0.6, connectDist: 20, glowRadius: 6, label: 'scanning signals...' },
  reason:  { radiusMult: 0.8, speedMult: 1.0, connectDist: 35, glowRadius: 10, label: 'forming connections...' },
  decide:  { radiusMult: 0.5, speedMult: 0.6, connectDist: 45, glowRadius: 16, label: 'converging...' },
  act:     { radiusMult: 1.5, speedMult: 1.8, connectDist: 15, glowRadius: 8,  label: 'executing...' },
  idle:    { radiusMult: 1.0, speedMult: 0.3, connectDist: 25, glowRadius: 6,  label: '' },
} as const

function hexToRgb(hex: string): [number, number, number] {
  return [
    parseInt(hex.slice(1, 3), 16),
    parseInt(hex.slice(3, 5), 16),
    parseInt(hex.slice(5, 7), 16),
  ]
}

export function AgentThoughtParticles({
  color,
  phase = 'idle',
  particleCount = 24,
  width = 160,
  height = 100,
  className = '',
}: AgentThoughtParticlesProps) {
  const canvasRef = useRef<HTMLCanvasElement>(null)
  const particlesRef = useRef<Particle[]>([])
  const rafRef = useRef(0)
  const phaseRef = useRef(phase)
  const radiusMultRef = useRef(PHASE_CONFIG[phase].radiusMult)
  const prefersReducedMotion = usePrefersReducedMotion()

  phaseRef.current = phase

  useEffect(() => {
    const canvas = canvasRef.current
    if (!canvas) return
    const ctx = canvas.getContext('2d')
    if (!ctx) return

    const dpr = window.devicePixelRatio || 1
    canvas.width = width * dpr
    canvas.height = height * dpr
    ctx.scale(dpr, dpr)

    const cx = width / 2
    const cy = height / 2 - 5
    const baseR = Math.min(width, height) * 0.3
    const [r, g, b] = hexToRgb(color)

    // Initialize particles once
    if (particlesRef.current.length !== particleCount) {
      particlesRef.current = Array.from({ length: particleCount }, () => ({
        angle: Math.random() * Math.PI * 2,
        baseRadius: baseR * (0.5 + Math.random() * 0.5),
        speed: 0.003 + Math.random() * 0.005,
        size: 1 + Math.random() * 2,
        oscillationPhase: Math.random() * Math.PI * 2,
      }))
    }

    const particles = particlesRef.current
    // Capture ctx in a local const that TS knows is non-null in the closure
    const c = ctx

    if (prefersReducedMotion) {
      const cfg = PHASE_CONFIG[phaseRef.current]
      c.clearRect(0, 0, width, height)

      const positions = particles.map(p => ({
        x: cx + Math.cos(p.angle) * p.baseRadius * cfg.radiusMult,
        y: cy + Math.sin(p.angle) * p.baseRadius * cfg.radiusMult,
      }))

      // Connections
      for (let i = 0; i < positions.length; i++) {
        const pi = positions[i]!
        for (let j = i + 1; j < positions.length; j++) {
          const pj = positions[j]!
          const dist = Math.hypot(pi.x - pj.x, pi.y - pj.y)
          if (dist < cfg.connectDist) {
            const opacity = 0.25 * (1 - dist / cfg.connectDist)
            c.strokeStyle = `rgba(${r},${g},${b},${opacity})`
            c.lineWidth = 0.6
            c.beginPath()
            c.moveTo(pi.x, pi.y)
            c.lineTo(pj.x, pj.y)
            c.stroke()
          }
        }
      }

      // Center glow + dot
      const grad = c.createRadialGradient(cx, cy, 0, cx, cy, cfg.glowRadius)
      grad.addColorStop(0, `rgba(${r},${g},${b},0.15)`)
      grad.addColorStop(1, 'transparent')
      c.fillStyle = grad
      c.fillRect(0, 0, width, height)

      c.fillStyle = color
      c.beginPath()
      c.arc(cx, cy, 2.5, 0, Math.PI * 2)
      c.fill()

      // Particles
      for (const pos of positions) {
        c.fillStyle = `rgba(${r},${g},${b},0.7)`
        c.beginPath()
        c.arc(pos.x, pos.y, 1.5, 0, Math.PI * 2)
        c.fill()
      }

      return
    }

    // Animated loop
    function draw() {
      c.clearRect(0, 0, width, height)

      const cfg = PHASE_CONFIG[phaseRef.current]
      const targetMult = cfg.radiusMult
      radiusMultRef.current += (targetMult - radiusMultRef.current) * 0.02

      const positions: Array<{ x: number; y: number }> = []

      // Update particles
      for (const p of particles) {
        p.angle += p.speed * cfg.speedMult
        p.oscillationPhase += 0.01
        const osc = Math.sin(p.oscillationPhase) * 3
        const effectiveR = p.baseRadius * radiusMultRef.current + osc
        positions.push({
          x: cx + Math.cos(p.angle) * effectiveR,
          y: cy + Math.sin(p.angle) * effectiveR,
        })
      }

      // Faint radial lines
      c.strokeStyle = `rgba(${r},${g},${b},0.04)`
      c.lineWidth = 0.5
      for (const pos of positions) {
        c.beginPath()
        c.moveTo(cx, cy)
        c.lineTo(pos.x, pos.y)
        c.stroke()
      }

      // Connections
      for (let i = 0; i < positions.length; i++) {
        const pi = positions[i]!
        for (let j = i + 1; j < positions.length; j++) {
          const pj = positions[j]!
          const dist = Math.hypot(pi.x - pj.x, pi.y - pj.y)
          if (dist < cfg.connectDist) {
            const opacity = 0.25 * (1 - dist / cfg.connectDist)
            c.strokeStyle = `rgba(${r},${g},${b},${opacity})`
            c.lineWidth = 0.6
            c.beginPath()
            c.moveTo(pi.x, pi.y)
            c.lineTo(pj.x, pj.y)
            c.stroke()
          }
        }
      }

      // Center glow
      const grad = c.createRadialGradient(cx, cy, 0, cx, cy, cfg.glowRadius)
      grad.addColorStop(0, `rgba(${r},${g},${b},0.2)`)
      grad.addColorStop(1, 'transparent')
      c.fillStyle = grad
      c.fillRect(0, 0, width, height)

      // Center dot
      c.save()
      c.shadowBlur = cfg === PHASE_CONFIG.decide ? 16 : 8
      c.shadowColor = `rgba(${r},${g},${b},0.6)`
      c.fillStyle = color
      c.beginPath()
      c.arc(cx, cy, 2.5, 0, Math.PI * 2)
      c.fill()
      c.restore()

      // Particles
      c.save()
      c.shadowBlur = 5
      c.shadowColor = `rgba(${r},${g},${b},0.4)`
      c.fillStyle = `rgba(${r},${g},${b},0.7)`
      for (let i = 0; i < particles.length; i++) {
        const pos = positions[i]!
        c.beginPath()
        c.arc(pos.x, pos.y, particles[i]!.size, 0, Math.PI * 2)
        c.fill()
      }
      c.restore()

      // Phase label
      if (cfg.label) {
        c.font = '9px system-ui, sans-serif'
        c.fillStyle = `rgba(${r},${g},${b},0.5)`
        c.textAlign = 'center'
        c.fillText(cfg.label, width / 2, height - 6)
      }

      rafRef.current = requestAnimationFrame(draw)
    }

    rafRef.current = requestAnimationFrame(draw)
    return () => cancelAnimationFrame(rafRef.current)
  }, [color, width, height, particleCount, prefersReducedMotion])

  return (
    <canvas
      ref={canvasRef}
      className={className}
      style={{ width, height }}
    />
  )
}
