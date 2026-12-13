import type { ReactNode } from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import type { Components, ExtraProps } from 'react-markdown'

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

// The web server an image's or a link's address names, or '' for one that names none: a relative address, a data:,
// mailto: or other address that isn't http(s), or one that doesn't parse. An address that starts with // takes this
// page's scheme and leaves the app for the server it names. react-markdown has already emptied any address whose
// scheme isn't http(s), irc(s), mailto or xmpp.
function hostname(src: string | undefined): string {
  if (!src || isRelative(src)) return ''
  try {
    const url = hasScheme(src) ? new URL(src) : new URL(src, window.location.href)
    return url.protocol === 'http:' || url.protocol === 'https:' ? url.hostname : ''
  } catch {
    return ''
  }
}

// Whether an address starts with a scheme, as a browser reads it: after any leading spaces and control characters,
// and with tabs and line breaks removed.
function hasScheme(src: string): boolean {
  let start = 0
  while (start < src.length && src.charCodeAt(start) <= 0x20) start++
  return /^[a-z][a-z\d+.-]*:/i.test(src.slice(start).replace(/[\t\n\r]/g, ''))
}

// A relative address: it has no scheme and doesn't start with // (or with what a browser reads as //), so it opens
// on the app's own server. Read against pages on two other servers, it lands on each page's own server.
function isRelative(href: string | undefined): boolean {
  if (!href || hasScheme(href)) return false
  try {
    return ['one.invalid', 'two.invalid'].every(host => new URL(href, `https://${host}/`).host === host)
  } catch {
    return false
  }
}

type MarkdownNode = { type: string; tagName?: string; value?: string; children?: MarkdownNode[] }

// Whether a link has words to show: text that isn't only spaces, or an image, which shows as text.
function hasWords(node: MarkdownNode | undefined): boolean {
  if (!node) return false
  if (node.type === 'text') return !!node.value?.trim()
  if (node.type === 'element' && node.tagName === 'img') return true
  return node.children?.some(hasWords) ?? false
}

// A link's words as plain text, or null when an image is among them.
function plainText(node: MarkdownNode): string | null {
  if (node.type === 'text') return node.value ?? ''
  if (node.type === 'element' && node.tagName === 'img') return null
  let text = ''
  for (const child of node.children ?? []) {
    const part = plainText(child)
    if (part === null) return null
    text += part
  }
  return text
}

// The server a link's words name, as they write it, when the words are a web address: "www.example.com" names
// www.example.com and "https://docs.example/runbook" names docs.example. Words without http:// or https:// count
// only when the server has a dot in it. '' when the words aren't such an address, or name anything before an @.
function serverInWords(node: MarkdownNode | undefined): string {
  const words = node ? plainText(node)?.trim() : undefined
  const match = words ? /^(https?:\/\/)?([^\s/?#@:\\]+)(?::\d*)?(?:[/?#]\S*)?$/i.exec(words) : null
  if (!match) return ''
  const [, scheme, server = ''] = match
  return scheme || server.includes('.') ? server : ''
}

// A link's words lose the characters that set text direction, as an image's alt does: one there would draw the
// server after them in another order.
function dropDirectionControlsInLinks() {
  const walk = (node: MarkdownNode, inLink: boolean) => {
    if (inLink && node.type === 'text' && node.value) node.value = node.value.replace(DIRECTION_CONTROLS, '')
    const inside = inLink || (node.type === 'element' && node.tagName === 'a')
    node.children?.forEach(child => walk(child, inside))
  }
  return (tree: MarkdownNode) => walk(tree, false)
}

// The model writes the links too, and one to another server can carry what the model read in its address, sent as
// soon as a person clicks it. So only a relative link, to one of the app's own pages, is a link. Any other shows its
// words as plain text, then the server it names in muted text, and can't be followed. The server is left out when the
// words are a web address that names it, written the same way: shown twice, it would only repeat them.
function Link({ href, children, node }: { href?: string; children?: ReactNode } & ExtraProps) {
  if (isRelative(href)) {
    return (
      <a href={href} className="text-primary-600 hover:text-primary-700 underline" target="_blank" rel="noopener noreferrer">{children}</a>
    )
  }
  const words = hasWords(node)
  const host = hostname(href)
  const domain = host && serverInWords(node) !== host ? host : ''
  return (
    <>
      {words && children}
      {words && domain && ' '}
      {domain && <span className="text-text-3 break-words">({domain})</span>}
    </>
  )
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
  a: Link,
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
      <ReactMarkdown remarkPlugins={[remarkGfm]} rehypePlugins={[dropDirectionControlsInLinks]} components={components}>
        {children}
      </ReactMarkdown>
    </div>
  )
}
