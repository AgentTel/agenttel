import { useState, useCallback, useRef } from 'react'
import { useMutation } from '@tanstack/react-query'

export interface ChatMessageLink {
  label: string
  href: string
}

export interface ChatMessage {
  role: 'user' | 'assistant'
  content: string
  sources?: string[]
  agent_id?: string | null
  links?: ChatMessageLink[]
  timestamp: string
  /** Set on messages a chat extension added; that extension draws them. */
  source?: string
  /** The extension's own payload for the message. */
  data?: unknown
}

interface ChatResponse {
  reply: string
  sources: string[]
  agent_id: string | null
  links?: ChatMessageLink[]
}

// The API's limit (api/chat.py): over it a question would answer 422 in a long conversation.
const MAX_HISTORY_MESSAGES = 50

interface ChatRequest {
  message: string
  history: { role: string; content: string }[]
}

async function postChat(req: ChatRequest): Promise<ChatResponse> {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' }
  const token = localStorage.getItem('agenttel_token')
  if (token) {
    headers['Authorization'] = `Bearer ${token}`
  }
  const res = await fetch('/api/chat', {
    method: 'POST',
    headers,
    body: JSON.stringify(req),
  })

  if (!res.ok) {
    throw new Error(`Chat error: ${res.status}`)
  }

  const envelope = await res.json()
  return envelope.data as ChatResponse
}

export function useChat() {
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const messagesRef = useRef(messages)
  messagesRef.current = messages

  const mutation = useMutation({
    mutationFn: postChat,
    onSuccess: (data) => {
      const assistantMsg: ChatMessage = {
        role: 'assistant',
        content: data.reply,
        sources: data.sources,
        agent_id: data.agent_id,
        links: data.links,
        timestamp: new Date().toISOString(),
      }
      setMessages(prev => [...prev, assistantMsg])
    },
    onError: (e) => {
      const errorMsg: ChatMessage = {
        role: 'assistant',
        content: `Failed to get response: ${e instanceof Error ? e.message : 'Unknown error'}`,
        timestamp: new Date().toISOString(),
      }
      setMessages(prev => [...prev, errorMsg])
    },
  })

  const sendMessage = useCallback((message: string) => {
    const userMsg: ChatMessage = {
      role: 'user',
      content: message,
      timestamp: new Date().toISOString(),
    }
    setMessages(prev => [...prev, userMsg])

    const history = messagesRef.current.slice(-MAX_HISTORY_MESSAGES).map(m => ({ role: m.role, content: m.content }))
    mutation.mutate({ message, history })
  }, [mutation])

  const clearHistory = useCallback(() => setMessages([]), [])

  const addMessage = useCallback((msg: ChatMessage) => {
    setMessages(prev => [...prev, msg])
  }, [])

  return { messages, isLoading: mutation.isPending, sendMessage, addMessage, clearHistory }
}
