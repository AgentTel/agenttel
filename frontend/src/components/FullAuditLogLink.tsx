import { Link } from 'react-router-dom'
import { cn } from '@/lib/utils'

/** From a short list of what happened to the whole record, in Settings → Audit log. */
export function FullAuditLogLink({ className }: { className?: string }) {
  return (
    <Link to="/settings/audit" className={cn('text-accent-text hover:underline', className)}>
      Full audit log
    </Link>
  )
}
