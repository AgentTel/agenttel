import { Modal } from './Modal'

interface Shortcut {
  keys: string[]
  description: string
}

const SHORTCUT_GROUPS: { title: string; shortcuts: Shortcut[] }[] = [
  {
    title: 'Global',
    shortcuts: [
      { keys: ['?'], description: 'Open keyboard shortcuts' },
      { keys: ['Cmd', 'K'], description: 'Open command palette' },
      { keys: ['Cmd', 'Shift', 'C'], description: 'Toggle chat panel' },
    ],
  },
  {
    title: 'Table Navigation',
    shortcuts: [
      { keys: ['j', '/'], description: 'Next row' },
      { keys: ['k', '/'], description: 'Previous row' },
      { keys: ['Enter'], description: 'Expand or navigate to selected row' },
    ],
  },
]

export interface KeyboardShortcutsModalProps {
  open: boolean
  onClose: () => void
}

export function KeyboardShortcutsModal({ open, onClose }: KeyboardShortcutsModalProps) {
  return (
    <Modal open={open} onClose={onClose} title="Keyboard Shortcuts" width="md">
      <div className="space-y-6">
        {SHORTCUT_GROUPS.map(group => (
          <div key={group.title}>
            <h3 className="text-xs font-semibold text-surface-500 uppercase tracking-wider mb-3">
              {group.title}
            </h3>
            <div className="space-y-2">
              {group.shortcuts.map((shortcut, i) => (
                <div key={i} className="flex items-center justify-between py-1.5">
                  <span className="text-sm text-surface-700">{shortcut.description}</span>
                  <div className="flex items-center gap-1">
                    {shortcut.keys.map((key, ki) => {
                      if (key === '/') {
                        return (
                          <span key={ki} className="text-xs text-surface-400 px-1">
                            or
                          </span>
                        )
                      }
                      return (
                        <kbd
                          key={ki}
                          className="inline-flex items-center justify-center min-w-[28px] h-7 px-2 text-xs font-medium text-surface-700 bg-surface-100 border border-surface-200 rounded-md shadow-sm"
                        >
                          {key}
                        </kbd>
                      )
                    })}
                  </div>
                </div>
              ))}
            </div>
          </div>
        ))}
      </div>
    </Modal>
  )
}
