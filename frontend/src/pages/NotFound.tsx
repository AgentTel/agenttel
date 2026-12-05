import { Link } from 'react-router-dom'
import { PageHeading } from '@/ui/PageHeading'

export function NotFound({ message = 'Page not found' }: { message?: string }) {
  return (
    <div className="min-h-[600px] flex items-center justify-center">
      <div className="text-center space-y-4">
        {/* As wide as its words (PageHeading), centred as they are */}
        <PageHeading text="404" className="mx-auto text-6xl font-bold text-surface-400" />
        <p className="text-xl text-surface-600">{message}</p>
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
