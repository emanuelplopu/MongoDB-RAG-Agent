import { fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { ChatSession, SessionStats } from '../api/client'

const mocks = vi.hoisted(() => ({
  i18n: { language: 'en' },
  sidebar: {
    currentSession: null as unknown,
    setCurrentSession: vi.fn(),
  },
  api: { list: vi.fn(), get: vi.fn() },
}))

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key, i18n: mocks.i18n }),
}))

vi.mock('../contexts/ChatSidebarContext', () => ({
  useChatSidebar: () => mocks.sidebar,
}))

vi.mock('../api/client', () => ({
  sessionsApi: mocks.api,
}))

import { FleetGroup, FleetTranscript, useFleetHistory } from './FleetHistory'

const stats: SessionStats = {
  total_messages: 2,
  total_input_tokens: 0,
  total_output_tokens: 0,
  total_tokens: 0,
  total_cost_usd: 0,
  avg_tokens_per_second: 0,
  avg_latency_ms: 0,
}

const fleetLink = 'https://fleet.example/chat/' + 'a'.repeat(64)

function thread(overrides: Partial<ChatSession> = {}): ChatSession {
  return {
    id: 'fleet-example',
    title: 'What are my deadlines?',
    model: 'ollama/gemma4:12b',
    created_at: '2026-12-19T21:29:12',
    updated_at: '2026-12-19T22:20:05',
    messages: [],
    stats,
    is_pinned: false,
    is_archived: false,
    user_id: 'me',
    read_only: true,
    fleet_state: 'done',
    ...overrides,
  }
}

function answered(): ChatSession {
  return thread({
    messages: [
      { id: 'q1', role: 'user', content: 'What are my deadlines?', timestamp: '2026-12-19T21:29:12' },
      {
        id: 'a1',
        role: 'assistant',
        content: 'The demo is due on 15 January [1]. Nothing else is listed [3].',
        timestamp: '2026-12-19T21:29:12',
        sources: [{ title: 'Plan.md', source: fleetLink, relevance: 1, excerpt: 'verbatim quote' }],
      },
    ],
  })
}

beforeEach(() => {
  mocks.i18n.language = 'en'
  mocks.sidebar.currentSession = null
  mocks.sidebar.setCurrentSession.mockReset()
  mocks.api.list.mockReset()
  mocks.api.get.mockReset()
  Element.prototype.scrollIntoView = vi.fn()
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => false })
})

describe('FleetGroup', () => {
  it('renders nothing without threads', () => {
    const { container } = render(
      <FleetGroup rows={[]} collapsed={false} onToggle={vi.fn()} onOpen={vi.fn()} />,
    )
    expect(container).toBeEmptyDOMElement()
  })

  it('lists the threads, marks the open one and opens a thread on click', () => {
    const onOpen = vi.fn()
    render(
      <FleetGroup
        rows={[thread(), thread({ id: 'fleet-other', title: 'Second thread' })]}
        selected="fleet-other"
        collapsed={false}
        onToggle={vi.fn()}
        onOpen={onOpen}
      />,
    )
    expect(screen.getByText('Read only')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Second thread' })).toHaveAttribute('aria-current', 'page')
    const first = screen.getByRole('button', { name: 'What are my deadlines?' })
    expect(first).not.toHaveAttribute('aria-current')
    fireEvent.click(first)
    expect(onOpen).toHaveBeenCalledWith('fleet-example')
  })

  it('hides the threads while collapsed and reports the toggle', () => {
    const onToggle = vi.fn()
    render(<FleetGroup rows={[thread()]} collapsed onToggle={onToggle} onOpen={vi.fn()} />)
    expect(screen.queryByRole('button', { name: 'What are my deadlines?' })).toBeNull()
    const header = screen.getByRole('button', { name: /Fleet Ask/ })
    expect(header).toHaveAttribute('aria-expanded', 'false')
    fireEvent.click(header)
    expect(onToggle).toHaveBeenCalledTimes(1)
  })
})

describe('FleetTranscript', () => {
  it('shows the conversation read-only, without an input', () => {
    render(<FleetTranscript session={answered()} />)
    expect(screen.getByRole('heading', { name: 'What are my deadlines?' })).toBeInTheDocument()
    expect(screen.getByText(/Fleet Ask · Read only/)).toBeInTheDocument()
    expect(screen.getByText(/The demo is due on 15 January/)).toBeInTheDocument()
    expect(screen.getByText('Open this conversation in Fleet to ask a follow-up.')).toBeInTheDocument()
    expect(screen.queryByRole('textbox')).toBeNull()
  })

  it('turns a citation into a button that opens its source and leaves unknown numbers as text', () => {
    render(<FleetTranscript session={answered()} />)
    const quote = screen.getByText('verbatim quote').closest('details')
    expect(quote).not.toBeNull()
    expect(quote?.open).toBe(false)
    fireEvent.click(screen.getByRole('button', { name: '[1]' }))
    expect(quote?.open).toBe(true)
    expect(screen.queryByRole('button', { name: '[3]' })).toBeNull()
    expect(screen.getByText(/Nothing else is listed \[3\]/)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Open in Fleet Historian' })).toHaveAttribute('href', fleetLink)
  })

  it('offers no link for a source that is not a Fleet Historian chat address', () => {
    const session = answered()
    session.messages[1].sources = [
      { title: 'Plan.md', source: 'javascript:alert(1)', relevance: 1, excerpt: 'verbatim quote' },
    ]
    render(<FleetTranscript session={session} />)
    expect(screen.getByText('verbatim quote')).toBeInTheDocument()
    expect(screen.queryByRole('link')).toBeNull()
  })

  it('says that the answer is still being written', () => {
    render(<FleetTranscript session={thread({ fleet_state: 'pending' })} />)
    expect(screen.getByRole('status')).toHaveTextContent('Waiting for the answer…')
  })

  it('uses German labels for a German interface', () => {
    mocks.i18n.language = 'de'
    render(<FleetTranscript session={answered()} />)
    expect(screen.getByText(/Fleet Ask · Nur lesen/)).toBeInTheDocument()
    expect(screen.getByText('Quellen')).toBeInTheDocument()
  })
})

describe('useFleetHistory', () => {
  it('asks for nothing without an owner', () => {
    const { result } = renderHook(() => useFleetHistory(undefined))
    expect(result.current).toEqual([])
    expect(mocks.api.list).not.toHaveBeenCalled()
  })

  it('loads the read-only threads of the owner from the fleet-ask folder', async () => {
    mocks.api.list.mockResolvedValue({
      sessions: [thread(), thread({ id: 'editable', read_only: false })],
      folders: [],
    })
    const { result } = renderHook(() => useFleetHistory('me'))
    await waitFor(() => expect(result.current).toHaveLength(1))
    expect(result.current[0].id).toBe('fleet-example')
    expect(mocks.api.list).toHaveBeenCalledWith('fleet-ask')
    expect(mocks.api.get).not.toHaveBeenCalled()
  })

  it('reloads the open thread when the list reports a newer state', async () => {
    const open = answered()
    const newer = { ...answered(), stats: { ...stats, total_messages: 4 } }
    mocks.sidebar.currentSession = open
    mocks.api.list.mockResolvedValue({ sessions: [newer], folders: [] })
    mocks.api.get.mockResolvedValue(newer)
    renderHook(() => useFleetHistory('me'))
    await waitFor(() => expect(mocks.sidebar.setCurrentSession).toHaveBeenCalled())
    expect(mocks.api.get).toHaveBeenCalledWith('fleet-example')
    const update = mocks.sidebar.setCurrentSession.mock.calls[0][0] as (
      previous: ChatSession | null,
    ) => ChatSession | null
    expect(update(open)).toBe(newer)
    const elsewhere = thread({ id: 'fleet-other' })
    expect(update(elsewhere)).toBe(elsewhere)
  })

  it('keeps the last list when a refresh fails', async () => {
    mocks.api.list.mockRejectedValue(new Error('offline'))
    const { result } = renderHook(() => useFleetHistory('me'))
    await waitFor(() => expect(mocks.api.list).toHaveBeenCalled())
    expect(result.current).toEqual([])
  })
})
