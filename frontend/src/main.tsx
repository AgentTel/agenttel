import React from 'react'
import ReactDOM from 'react-dom/client'
import { MutationCache, QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { BrowserRouter } from 'react-router-dom'
import { App } from './App'
import { AccessError } from './api/client'
import { toastRefused } from './ui/toast'
import './styles/tokens.css'
import './styles/index.css'

const queryClient = new QueryClient({
  // A write refused for who's asking (the live demo, a viewer) says so once, here,
  // unless the screen handles its own errors
  mutationCache: new MutationCache({
    onError: (error, _variables, _context, mutation) => {
      if (error instanceof AccessError && !mutation.options.onError) toastRefused(error.code, error.message)
    },
  }),
  defaultOptions: {
    queries: {
      refetchInterval: 30000,
      staleTime: 10000,
    },
  },
})

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <App />
      </BrowserRouter>
    </QueryClientProvider>
  </React.StrictMode>,
)
