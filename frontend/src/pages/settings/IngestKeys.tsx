import { useEffect, useMemo, useRef, useState } from 'react'
import type { ColumnDef } from '@tanstack/react-table'
import { AccessError, ingestionKeyIsActive, type IngestionKey } from '@/api/client'
import { useIngestionKeys, useRevokeIngestionKey, useRotateIngestionKey } from '@/hooks/useIngestion'
import { formatWhen } from '@/lib/format'
import { INGEST_KEY_HEADER } from '@/lib/otlp-snippets'
import { Button, DataTable, Pill, SectionHeader, toastDone, toastFailed } from '@/ui'

/** A rotated key keeps working this long (the server's ROTATION_GRACE_HOURS). */
const GRACE_HOURS = 24

/** A key the server just made, shown once in step 1. */
export interface ShownKey {
  name: string
  raw: string
  /** Rotated: the old key works until then. */
  oldUntil?: string
}

type Confirm = { kind: 'rotate' | 'revoke'; key: IngestionKey }

/** In its grace period after a rotate: still accepted, until revoked_at. */
function isRotating(key: IngestionKey): boolean {
  return ingestionKeyIsActive(key) && !!key.revoked_at
}

function KeyState({ ingestKey }: { ingestKey: IngestionKey }) {
  if (!ingestionKeyIsActive(ingestKey)) return <Pill tone="nodata" dot="none">Revoked</Pill>
  if (ingestKey.revoked_at) {
    return (
      <span className="inline-flex flex-wrap items-center gap-x-1.5">
        <Pill tone="warn" dot="none">Rotating</Pill>
        <span className="text-xs text-text-3">old key works until {formatWhen(ingestKey.revoked_at)}</span>
      </span>
    )
  }
  return <Pill tone="ok" dot="none">Active</Pill>
}

/** Under the demo's own key: what it is for, as no person made it. */
function DemoNote({ active }: { active: boolean }) {
  return (
    <span className="mt-0.5 block text-xs text-text-3">
      For the demo traffic (<code className="font-mono">docker compose --profile demo</code>).
      {active && ' Unused unless the demo runs.'}
    </span>
  )
}

/**
 * The ingest keys: Active, Rotating (the old key in its 24 h grace) and
 * Revoked, newest first. Rotate shows the new key once, in step 1; revoke asks first.
 * Values are never listed. Viewers and the live demo see the names, and the
 * buttons explain instead of acting.
 */
export function IngestKeys({ onRotated }: { onRotated: (key: ShownKey) => void }) {
  const keys = useIngestionKeys()
  const rotate = useRotateIngestionKey()
  const revoke = useRevokeIngestionKey()
  const [confirm, setConfirm] = useState<Confirm | null>(null)
  const confirmRef = useRef<HTMLButtonElement>(null)

  useEffect(() => {
    if (confirm) confirmRef.current?.focus()
  }, [confirm])

  const columns = useMemo<ColumnDef<IngestionKey>[]>(
    () => [
      {
        id: 'name',
        header: 'Name',
        cell: ({ row }) => (
          <>
            <b className="font-medium">{row.original.name}</b>
            {row.original.for_demo && <DemoNote active={ingestionKeyIsActive(row.original)} />}
          </>
        ),
        meta: { primary: true },
      },
      {
        id: 'environment',
        header: 'Environment',
        cell: ({ row }) => row.original.environment || <span className="text-text-3">—</span>,
      },
      { id: 'created', header: 'Created', cell: ({ row }) => formatWhen(row.original.created_at) },
      {
        id: 'used',
        header: 'Last used',
        cell: ({ row }) => {
          const { last_used_at: used } = row.original
          if (used) return formatWhen(used)
          return <span className="text-text-3">{ingestionKeyIsActive(row.original) ? 'Not yet' : '—'}</span>
        },
      },
      { id: 'status', header: 'Status', cell: ({ row }) => <KeyState ingestKey={row.original} /> },
      {
        id: 'actions',
        header: () => <span className="sr-only">Actions</span>,
        meta: { label: '' },
        cell: ({ row }) => {
          const key = row.original
          if (!ingestionKeyIsActive(key)) return null
          return (
            <div className="flex justify-end gap-1">
              {/* A rotating key is already being replaced: the server refuses a second rotate */}
              {!isRotating(key) && (
                <Button variant="ghost" size="sm" write="admin" aria-label={`Rotate ${key.name}`} onClick={() => setConfirm({ kind: 'rotate', key })}>
                  Rotate
                </Button>
              )}
              <Button variant="ghost" size="sm" write="admin" aria-label={`Revoke ${key.name}`} onClick={() => setConfirm({ kind: 'revoke', key })}>
                Revoke
              </Button>
            </div>
          )
        },
      },
    ],
    [],
  )

  const doRotate = async (key: IngestionKey) => {
    try {
      const result = await rotate.mutateAsync(key.id)
      const oldUntil = new Date(Date.now() + result.grace_period_hours * 3_600_000).toISOString()
      setConfirm(null)
      onRotated({ name: key.name, raw: result.raw_key, oldUntil })
      toastDone(`New key for ${key.name}, shown once in step 1`)
    } catch (err) {
      if (!(err instanceof AccessError)) toastFailed(`Couldn't rotate ${key.name}`, err instanceof Error ? err.message : undefined)
    }
  }

  const doRevoke = async (key: IngestionKey) => {
    try {
      await revoke.mutateAsync(key.id)
      setConfirm(null)
      toastDone(`${key.name} revoked`)
    } catch (err) {
      if (!(err instanceof AccessError)) toastFailed(`Couldn't revoke ${key.name}`, err instanceof Error ? err.message : undefined)
    }
  }

  const rows = keys.data ?? []
  const active = rows.filter(ingestionKeyIsActive).length

  return (
    <section aria-labelledby="ingest-keys">
      <SectionHeader
        id="ingest-keys"
        title="Ingest keys"
        description={keys.data ? `${active} active · sent in the ${INGEST_KEY_HEADER} header` : undefined}
      />

      {keys.isPending ? (
        <p className="rounded-lg border border-line bg-surface px-4 py-6 text-[13px] text-text-3" aria-busy="true">Loading the keys…</p>
      ) : keys.isError ? (
        <div className="flex flex-wrap items-center gap-3 rounded-lg border border-line bg-surface px-4 py-4 text-[13px] text-text-2">
          <span>Couldn&apos;t load the keys.</span>
          <Button size="sm" onClick={() => void keys.refetch()}>Try again</Button>
        </div>
      ) : (
        <DataTable data={rows} columns={columns} getRowId={k => k.id} label="Ingest keys" empty="No keys yet. Create one in step 1." />
      )}

      {confirm && (
        <div
          role="group"
          aria-label={confirm.kind === 'rotate' ? `Rotate ${confirm.key.name}` : `Revoke ${confirm.key.name}`}
          onKeyDown={e => {
            if (e.key === 'Escape') setConfirm(null)
          }}
          className="mt-2.5 flex flex-wrap items-center gap-2.5 rounded-lg bg-surface-2 px-3 py-2.5 text-[13px] text-text-2"
        >
          {confirm.kind === 'rotate' ? (
            <>
              <span className="min-w-0 flex-1 basis-64">
                Rotate <b className="font-medium text-text">{confirm.key.name}</b>? A new key is shown once; the old one keeps working
                for {GRACE_HOURS} h, until {formatWhen(new Date(Date.now() + GRACE_HOURS * 3_600_000).toISOString())}, so you can deploy the new one.
              </span>
              <Button ref={confirmRef} variant="primary" size="sm" write="admin" disabled={rotate.isPending} onClick={() => void doRotate(confirm.key)}>
                {rotate.isPending ? 'Rotating…' : 'Rotate'}
              </Button>
            </>
          ) : (
            <>
              <span className="min-w-0 flex-1 basis-64">
                Revoke <b className="font-medium text-text">{confirm.key.name}</b>? Apps using it are refused within a minute. This can&apos;t
                be undone.
              </span>
              <Button ref={confirmRef} variant="danger" size="sm" write="admin" disabled={revoke.isPending} onClick={() => void doRevoke(confirm.key)}>
                {revoke.isPending ? 'Revoking…' : 'Revoke'}
              </Button>
            </>
          )}
          <Button variant="ghost" size="sm" onClick={() => setConfirm(null)}>
            Cancel
          </Button>
        </div>
      )}
    </section>
  )
}
