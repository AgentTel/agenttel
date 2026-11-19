// React 18 has no `inert` prop (@types/react types it only for React's experimental builds, as a boolean).
// React 18 drops a boolean `inert` with a warning but writes a string through, so '' sets the attribute and
// undefined removes it. React 19 takes it as a boolean and reads '' as false: then this file goes, the chat
// panel passes !isOpen, the sidebar !shown and UnderDrawer drawerOpen.
export {}

declare module 'react' {
  interface HTMLAttributes<T> {
    inert?: '' | undefined
  }
}
