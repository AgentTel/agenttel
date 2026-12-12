import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import type { Components } from 'react-markdown'

export interface AgentMarkdownProps {
  children: string
  className?: string
}

// The invisible characters that set text direction (U+202A-U+202E, U+2066-U+2069 and the marks). One in an alt would
// draw the rest of the label in another order: the server reversed, and a name from the alt where it should be.
const DIRECTION_CONTROLS = /\p{Bidi_Control}/gu

// The model writes this markdown, and an image in it can point anywhere. An <img> would have the viewer's browser
// fetch that address as soon as the text shows, and the address can carry what the model read. So an image is
// never loaded: it reads as text naming its alt and the server it's on.
function imageNotShown(src: string | undefined, alt: string | undefined): string {
  const text = alt?.replace(DIRECTION_CONTROLS, '').trim()
  const label = text ? `Image not shown: ${text}` : 'Image not shown'
  const host = hostname(src)
  return host ? `${label} (${host})` : label
}

// The server an image's address names, or '' for one that names none: a data: URI, a relative address or one that
// doesn't parse. react-markdown has already emptied any address whose scheme isn't http(s), irc(s), mailto or xmpp.
function hostname(src: string | undefined): string {
  if (!src) return ''
  try {
    return new URL(src).hostname
  } catch {
    return ''
  }
}

const components: Components = {
  p: ({ children }) => <p className="text-sm text-surface-700 mb-2 last:mb-0">{children}</p>,
  strong: ({ children }) => <strong className="font-semibold text-surface-900">{children}</strong>,
  em: ({ children }) => <em className="italic">{children}</em>,
  code: ({ children }) => (
    <code className="px-1.5 py-0.5 bg-surface-100 text-surface-800 rounded text-xs font-mono">{children}</code>
  ),
  pre: ({ children }) => (
    <pre className="bg-surface-100 rounded-md p-3 overflow-x-auto text-xs font-mono mb-2">{children}</pre>
  ),
  ul: ({ children }) => <ul className="list-disc list-inside text-sm text-surface-700 mb-2 space-y-0.5">{children}</ul>,
  ol: ({ children }) => <ol className="list-decimal list-inside text-sm text-surface-700 mb-2 space-y-0.5">{children}</ol>,
  li: ({ children }) => <li className="leading-relaxed">{children}</li>,
  a: ({ href, children }) => (
    <a href={href} className="text-primary-600 hover:text-primary-700 underline" target="_blank" rel="noopener noreferrer">{children}</a>
  ),
  // break-words: a server's name can be one very long word, and its end, the part that says whose it is, must wrap
  // into view rather than run past the edge.
  img: ({ src, alt }) => <span className="text-text-3 break-words">{imageNotShown(src, alt)}</span>,
  h1: ({ children }) => <h1 className="text-base font-semibold text-surface-900 mb-2">{children}</h1>,
  h2: ({ children }) => <h2 className="text-sm font-semibold text-surface-900 mb-1.5">{children}</h2>,
  h3: ({ children }) => <h3 className="text-sm font-medium text-surface-800 mb-1">{children}</h3>,
  blockquote: ({ children }) => (
    <blockquote className="border-l-2 border-surface-300 pl-3 text-sm text-surface-600 italic mb-2">{children}</blockquote>
  ),
  table: ({ children }) => (
    <div className="overflow-x-auto mb-2">
      <table className="min-w-full text-sm border-collapse">{children}</table>
    </div>
  ),
  th: ({ children }) => (
    <th className="border-b border-surface-200 px-2 py-1 text-left text-xs font-medium text-surface-600">{children}</th>
  ),
  td: ({ children }) => (
    <td className="border-b border-surface-100 px-2 py-1 text-sm text-surface-700">{children}</td>
  ),
}

export function AgentMarkdown({ children, className = '' }: AgentMarkdownProps) {
  return (
    <div className={className}>
      <ReactMarkdown remarkPlugins={[remarkGfm]} components={components}>
        {children}
      </ReactMarkdown>
    </div>
  )
}
