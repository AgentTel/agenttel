import { useState } from 'react'
import { Button } from '../../Button'
import { Dialog } from '../../Dialog'
import { FilterChips } from '../../FilterChips'
import { Segmented } from '../../Segmented'
import { Demo, Row } from '../Demo'

export function ChoiceSection() {
  const [service, setService] = useState('all')
  const [range, setRange] = useState('7d')
  const [open, setOpen] = useState(false)
  return (
    <>
      <Demo label="Filter chips · segmented control">
        <Row>
          <FilterChips
            label="Service"
            value={service}
            onChange={setService}
            options={[
              { value: 'all', label: 'All services' },
              { value: 'checkout', label: 'checkout' },
              { value: 'accounts', label: 'accounts' },
              { value: 'storefront', label: 'storefront' },
            ]}
          />
          <Segmented
            label="Range"
            value={range}
            onChange={setRange}
            options={[
              { value: '24h', label: '24 h' },
              { value: '7d', label: '7 days' },
              { value: '30d', label: '30 days' },
            ]}
          />
        </Row>
      </Demo>
      <Demo label="Dialog · a sheet on a phone">
        <Button onClick={() => setOpen(true)}>Accept 16…</Button>
        <Dialog
          open={open}
          onOpenChange={setOpen}
          title="Accept 16 proposals?"
          description="Each ticked operation gets its SLOs. Single decisions don't ask; they offer Undo."
          footer={
            <>
              <Button variant="primary" onClick={() => setOpen(false)}>
                Create 12 SLOs
              </Button>
              <Button variant="ghost" onClick={() => setOpen(false)}>
                Cancel
              </Button>
            </>
          }
        >
          <p className="text-[13px] text-text-2">What it will create, risky ones first and unticked.</p>
        </Dialog>
      </Demo>
    </>
  )
}
