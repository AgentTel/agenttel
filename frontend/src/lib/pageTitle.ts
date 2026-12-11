import { useEffect } from 'react'

/**
 * Each tab's title is the page's own heading, then the app's name: "Decisions · AgentTel" (WCAG 2.4.2 Page Titled), so
 * a tab, the browser's history and a screen reader name the page. A page inside a part of the app names that part
 * between them, as its breadcrumb does: "General · Settings · AgentTel". The sign-in and sign-up pages are
 * "Sign in · AgentTel" and "Sign up · AgentTel".
 */
export function pageTitle(heading: string, within?: string): string {
  return within ? `${heading} · ${within} · AgentTel` : `${heading} · AgentTel`
}

/** The title the document came with (index.html's, "AgentTel"), for a page that shows no heading yet: one still loading. */
const BASE_TITLE = typeof document === 'undefined' ? '' : document.title

/** The titles the headings shown set, the latest last. */
const titles: { title: string }[] = []

function show() {
  const latest = titles[titles.length - 1]
  document.title = latest ? latest.title : BASE_TITLE
}

/**
 * Titles the tab after `heading` (inside `within`, if given) while the caller is shown, and again as the heading
 * changes (an SLO's page moving to another SLO). Gone, it leaves the title to the next page's heading, or the
 * document's own while there's none: never the last page's.
 */
export function useDocumentTitle(heading: string, within?: string): void {
  useEffect(() => {
    if (!heading) return
    const entry = { title: pageTitle(heading, within) }
    titles.push(entry)
    show()
    return () => {
      titles.splice(titles.indexOf(entry), 1)
      show()
    }
  }, [heading, within])
}
