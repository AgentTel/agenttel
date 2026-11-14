import type { AuthMe } from '@/api/client'
import { useMe } from '@/hooks/useMe'
import { Card } from '@/ui'

/** Fields a server may add to /me about the tenant. */
interface TenantInfo extends AuthMe {
  tenant_name?: string
  tenant_slug?: string
}

/** Hidden: an install has one tenant, so the card says nothing useful yet. */
export function TenantInfoSection() {
  const me = useMe()
  const tenant = me.data?.tenant_id ? (me.data as TenantInfo) : null

  return (
    <Card padding="none">
      <div className="border-b border-line px-4 py-2.5">
        <h2 className="text-sm font-semibold text-text">Tenant</h2>
      </div>
      {me.isPending ? (
        <p className="px-4 py-3.5 text-[13px] text-text-3">Loading…</p>
      ) : !tenant ? (
        <p className="px-4 py-3.5 text-[13px] text-text-3">
          No tenant: this server runs single-tenant, or sign-in is off.
        </p>
      ) : (
        <dl className="grid grid-cols-[max-content_minmax(0,1fr)] gap-x-[18px] gap-y-1.5 px-4 py-3.5 text-[13px]">
          <dt className="text-text-3">Name</dt>
          <dd>{tenant.tenant_name || tenant.tenant_id}</dd>
          <dt className="text-text-3">Slug</dt>
          <dd className="font-mono text-xs">{tenant.tenant_slug || tenant.tenant_id}</dd>
          <dt className="text-text-3">Tenant ID</dt>
          <dd className="font-mono text-xs">{tenant.tenant_id}</dd>
        </dl>
      )}
    </Card>
  )
}
