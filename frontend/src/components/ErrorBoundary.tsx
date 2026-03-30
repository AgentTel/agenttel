import { Component, ReactNode } from 'react'
import { useLocation } from 'react-router-dom'

export interface ErrorBoundaryProps {
  children: ReactNode
  fallback?: ReactNode
  locationKey?: string
}

interface State {
  hasError: boolean
  error: Error | null
  locationKey?: string
}

class ErrorBoundaryInner extends Component<ErrorBoundaryProps, State> {
  constructor(props: ErrorBoundaryProps) {
    super(props)
    this.state = { hasError: false, error: null, locationKey: props.locationKey }
  }

  static getDerivedStateFromError(error: Error): Partial<State> {
    return { hasError: true, error }
  }

  static getDerivedStateFromProps(props: ErrorBoundaryProps, state: State): Partial<State> | null {
    // Reset error state when route changes
    if (props.locationKey !== state.locationKey) {
      return { hasError: false, error: null, locationKey: props.locationKey }
    }
    return null
  }

  componentDidCatch(error: Error, info: React.ErrorInfo): void {
    console.error('ErrorBoundary caught:', error, info)
  }

  render() {
    if (this.state.hasError) {
      if (this.props.fallback) return this.props.fallback
      return (
        <div className="min-h-[400px] flex items-center justify-center">
          <div className="text-center space-y-4 max-w-md">
            <div className="text-4xl">&#x26A0;&#xFE0F;</div>
            <h2 className="text-xl font-semibold text-surface-900">Something went wrong</h2>
            <p className="text-surface-600 text-sm">{this.state.error?.message || 'An unexpected error occurred'}</p>
            <button
              onClick={() => this.setState({ hasError: false, error: null })}
              className="px-4 py-2 bg-primary-600 text-white rounded-lg hover:bg-primary-500 transition-colors"
            >
              Try again
            </button>
          </div>
        </div>
      )
    }
    return this.props.children
  }
}

export function ErrorBoundary({ children, fallback }: { children: ReactNode; fallback?: ReactNode }) {
  const location = useLocation()
  return (
    <ErrorBoundaryInner locationKey={location.key} fallback={fallback}>
      {children}
    </ErrorBoundaryInner>
  )
}
