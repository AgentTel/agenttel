import { useEffect } from 'react'

/**
 * Each tab's title is the page's own heading, then the app's name: "Decisions · AgentTel" (WCAG 2.4.2 Page Titled), so
 * a tab, the browser's history and a screen reader name the page. The sign-in page is "Sign in · AgentTel".
 */
export function pageTitle(heading: string): string {
  return `${heading} · AgentTel`
}

/** The title the document came with (index.html's), for a page that shows no heading yet: one still loading. */
const BASE_TITLE = typeof document === 'undefined' ? '' : document.title

/** The headings that set the title, the latest last. */
const headings: { text: string }[] = []

function show() {
  const latest = headings[headings.length - 1]
  document.title = latest ? pageTitle(latest.text) : BASE_TITLE
}

/**
 * Titles the tab after `heading` while the caller is shown, and again as the heading changes (an SLO's page moving to
 * another SLO). Gone, it leaves the title to the next page's heading, or the document's own while there's none: never
 * the last page's.
 */
export function useDocumentTitle(heading: string): void {
  useEffect(() => {
    if (!heading) return
    const entry = { text: heading }
    headings.push(entry)
    show()
    return () => {
      headings.splice(headings.indexOf(entry), 1)
      show()
    }
  }, [heading])
}
