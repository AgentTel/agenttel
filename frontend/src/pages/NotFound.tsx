import { Link } from 'react-router-dom'

export default function NotFound() {
  return (
    <div className="min-h-[600px] flex items-center justify-center">
      <div className="text-center space-y-4">
        <h1 className="text-6xl font-bold text-surface-400">404</h1>
        <p className="text-xl text-surface-600">Page not found</p>
        <Link
          to="/"
          className="inline-block px-4 py-2 bg-primary-600 text-white rounded-lg hover:bg-primary-500 transition-colors"
        >
          Back to Dashboard
        </Link>
      </div>
    </div>
  )
}
