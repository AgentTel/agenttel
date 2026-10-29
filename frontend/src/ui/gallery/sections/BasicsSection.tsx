import { Plus, Settings } from 'lucide-react'
import { Button, IconButton } from '../../Button'
import { Chip, Count, Kbd, ModeChip } from '../../Chip'
import { Pill, StatusPill, Tag } from '../../Pill'
import { STATUS_LABEL, type StatusWord } from '../../status'
import { Demo, Row } from '../Demo'

export function BasicsSection() {
  return (
    <>
      <Demo label="Buttons">
        <Row>
          <Button variant="primary">Accept 2 SLOs</Button>
          <Button>Change target</Button>
          <Button variant="ghost">Not now</Button>
          <Button variant="danger">Stop agent</Button>
          <Button disabled>Disabled</Button>
          <Button size="sm">Small</Button>
          <Button size="sm" icon={<Plus size={14} aria-hidden="true" />}>
            Add SLO
          </Button>
          <IconButton label="Settings" icon={<Settings size={16} aria-hidden="true" />} />
        </Row>
      </Demo>
      <Demo label="Chips, counts and keys">
        <Row>
          <ModeChip mode="rules" />
          <ModeChip mode="paused" />
          <Chip dot={false}>checkout</Chip>
          <Count value={16} label="16 waiting" />
          <Tag>SLO agent</Tag>
          <span className="text-xs text-text-3">
            <Kbd>j</Kbd> <Kbd>k</Kbd> move · <Kbd>Enter</Kbd> opens · <Kbd>⌘K</Kbd> search
          </span>
        </Row>
      </Demo>
      <Demo label="Status words">
        <Row>
          {(Object.keys(STATUS_LABEL) as StatusWord[]).map(s => (
            <StatusPill key={s} status={s} />
          ))}
        </Row>
        <Row className="mt-3">
          <Pill tone="ok">Roomy</Pill>
          <Pill tone="warn">Tight</Pill>
        </Row>
      </Demo>
    </>
  )
}
