import { useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import ReactMarkdown from 'react-markdown'
import { Bars3Icon, ChevronDownIcon, LockClosedIcon } from '@heroicons/react/24/outline'
import { sessionsApi, type ChatSession, type SessionMessage } from '../api/client'
import { useChatSidebar } from '../contexts/ChatSidebarContext'

// Keep the read-only list out of the editable sidebar's bulk operations.
export function useFleetHistory(owner?: string) {
  const { currentSession, setCurrentSession } = useChatSidebar()
  const [list, setList] = useState<{ owner: string; rows: ChatSession[] }>()
  const selected = currentSession?.read_only ? currentSession : null
  useEffect(() => {
    if (!owner) return
    let cancelled = false
    let loading = false
    const refresh = async () => {
      if (document.hidden || loading) return
      loading = true
      try {
        const { sessions } = await sessionsApi.list('fleet-ask')
        if (cancelled) return
        const rows = sessions.filter(row => row.read_only)
        setList({ owner, rows })
        const latest = rows.find(row => row.id === selected?.id)
        if (selected && latest && (latest.updated_at !== selected.updated_at ||
            latest.fleet_state !== selected.fleet_state || latest.stats.total_messages !== selected.stats.total_messages)) {
          const next = await sessionsApi.get(selected.id)
          if (!cancelled && next.read_only) {
            setCurrentSession(previous => previous?.id === next.id ? next : previous)
          }
        }
      } catch {
        // Preserve the last successful view during transient network failures.
      } finally {
        loading = false
      }
    }
    void refresh()
    const timer = window.setInterval(refresh, selected ? 5000 : 15000)
    document.addEventListener('visibilitychange', refresh)
    return () => {
      cancelled = true
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', refresh)
    }
  }, [owner, selected, setCurrentSession])
  return owner && list?.owner === owner ? list.rows : []
}

export function FleetGroup({ rows, selected, collapsed, onToggle, onOpen }: {
  rows: ChatSession[]
  selected?: string
  collapsed: boolean
  onToggle: () => void
  onOpen: (id: string) => void
}) {
  const { i18n } = useTranslation()
  if (!rows.length) return null
  return (
    <section className="mb-2" aria-label="Fleet Ask">
      <button onClick={onToggle} aria-expanded={!collapsed}
        className="flex items-center gap-2 w-full px-2 py-2 rounded-lg hover:bg-surface-variant dark:hover:bg-gray-800">
        <ChevronDownIcon className={'h-4 w-4 ' + (collapsed ? '-rotate-90' : '')} />
        <LockClosedIcon className="h-4 w-4 text-teal-600 dark:text-teal-400" />
        <span className="text-sm font-semibold">Fleet Ask</span>
        <span className="ml-auto text-xs text-secondary dark:text-gray-400">
          {i18n.language?.startsWith('de') ? 'Nur lesen' : 'Read only'}
        </span>
      </button>
      {!collapsed && rows.map(row => (
        <button key={row.id} type="button" onClick={() => onOpen(row.id)} title={row.title}
          aria-current={row.id === selected ? 'page' : undefined}
          className={'block w-full truncate rounded-lg py-2 pl-8 pr-2 text-left text-sm ' +
            (row.id === selected ? 'bg-teal-50 text-teal-900 dark:bg-teal-900/40 dark:text-teal-100' :
              'hover:bg-surface-variant dark:hover:bg-gray-800')}>
          {row.title}
        </button>
      ))}
    </section>
  )
}

function FleetAnswer({ message, german }: { message: SessionMessage; german: boolean }) {
  const sources = message.sources ?? []
  const refs = useRef<Array<HTMLDetailsElement | null>>([])
  const body = message.content.replace(/```[\s\S]*?```|`[^`\n]*`|\[(\d+(?:\s*[,;]\s*\d+)*)\](?!\()/g,
    (match: string, ids?: string) => ids ? ids.split(/[,;]\s*/).map(raw => {
      const index = Number(raw)
      return sources[index - 1] ? '[\\[' + index + '\\]](#source-' + index + ')' : '[' + index + ']'
    }).join(' ') : match)
  return <>
    <div className="prose prose-sm max-w-none break-words dark:prose-invert">
      <ReactMarkdown skipHtml components={{
        img: ({ alt }) => <span>{alt}</span>,
        a: ({ href, children }) => {
          const citation = /^#source-(\d+)$/.exec(href ?? '')
          const index = citation ? Number(citation[1]) - 1 : -1
          if (!sources[index]) return <span>{children}</span>
          return <button className="text-teal-700 underline dark:text-teal-300"
            title={sources[index].title} onClick={() => {
              const ref = refs.current[index]
              if (ref) {
                ref.open = true
                ref.querySelector('summary')?.focus()
                ref.scrollIntoView({ block: 'nearest' })
              }
            }}>{children}</button>
        },
      }}>{body}</ReactMarkdown>
    </div>
    {sources.length > 0 && <div className="mt-4 space-y-1">
      <h3 className="text-xs font-semibold uppercase tracking-wide text-secondary dark:text-gray-400">
        {german ? 'Quellen' : 'Sources'}
      </h3>
      {sources.map((source, i) => <details key={i} ref={ref => { refs.current[i] = ref }}
        className="rounded-lg border border-gray-200 p-3 text-sm dark:border-gray-700">
        <summary className="cursor-pointer break-words font-medium">[{i + 1}] {source.title}</summary>
        <blockquote className="my-3 whitespace-pre-wrap break-words border-l-2 border-teal-500 pl-3">
          {source.excerpt}
        </blockquote>
        {/^https?:\/\/[^/]+\/chat\/[a-f0-9]{64}$/.test(source.source) &&
          <a href={source.source} rel="noreferrer" target="_blank" className="text-teal-700 underline dark:text-teal-300">
            {german ? 'In Fleet Historian öffnen' : 'Open in Fleet Historian'}
          </a>}
      </details>)}
    </div>}
  </>
}

export function FleetTranscript({ session }: { session: ChatSession }) {
  const { i18n } = useTranslation()
  const de = i18n.language?.startsWith('de') ?? false
  const status = session.fleet_state
  return <section className="flex h-full flex-col bg-background dark:bg-gray-800" aria-label="Fleet Ask">
    <header className="flex items-center gap-3 border-b px-5 py-3 dark:border-gray-700">
      <button aria-label="Chats" className="lg:hidden"
        onClick={() => window.dispatchEvent(new Event('open-mobile-sidebar'))}><Bars3Icon className="h-5 w-5" /></button>
      <div className="min-w-0">
        <div className="flex items-center gap-1 text-xs text-teal-700 dark:text-teal-300">
          <LockClosedIcon className="h-4 w-4" />Fleet Ask · {de ? 'Nur lesen' : 'Read only'}
        </div>
        <h1 className="truncate font-semibold" title={session.title}>{session.title}</h1>
      </div>
    </header>
    <div className="min-h-0 flex-1 overflow-y-auto">
      <div className="mx-auto max-w-3xl space-y-6 p-5">
        {session.messages.map(m => <article key={m.id} className={m.role === 'user' ?
          'rounded-xl bg-gray-100 p-4 dark:bg-gray-900' : 'px-1'}>
          <div className="mb-2 flex gap-2 text-xs text-secondary dark:text-gray-400">
            <strong>{m.role === 'user' ? (de ? 'Du' : 'You') : 'Quellex'}</strong>
            <time dateTime={m.timestamp}>{new Date(/(?:Z|[+-]\d{2}:\d{2})$/.test(m.timestamp) ? m.timestamp : m.timestamp + 'Z').toLocaleString(i18n.language)}</time>
          </div>
          {m.role === 'user' ? <p className="whitespace-pre-wrap break-words">{m.content}</p> :
            <FleetAnswer message={m} german={de} />}
        </article>)}
        {status && status !== 'done' && <p role="status">{status === 'pending' ?
          (de ? 'Antwort wird erstellt…' : 'Waiting for the answer…') : status}</p>}
      </div>
    </div>
    <footer className="border-t p-3 text-center text-sm text-secondary dark:border-gray-700 dark:text-gray-400">
      {de ? 'Für Rückfragen diesen Chat in Fleet öffnen.' : 'Open this conversation in Fleet to ask a follow-up.'}
    </footer>
  </section>
}
