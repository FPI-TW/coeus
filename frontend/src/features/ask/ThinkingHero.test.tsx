import { act, render, screen } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import { ThinkingHero } from './ThinkingHero'
import type { Turn } from '../../lib/askReducer'

function turn(over: Partial<Turn>): Turn {
  return {
    id: 't', question: 'Q', phase: 'thinking', stages: ['understanding', 'retrieved'], webUsed: false,
    retrievedCount: null, answer: '', thinkingMs: null, startedAt: 0, sources: [], extSources: [],
    qaId: null, isOfftopic: false, noticeText: null, noticeKind: null,
    feedback: null,
    errorText: null, followups: [], priorVersions: [], versionIndex: 0, rootQaId: null, versionCount: 1, queuePosition: null,
    ...over,
  }
}

afterEach(() => { vi.useRealTimers() })

test('計時從這一輪的 startedAt 起算：重新掛載（重整後接回）不歸零', () => {
  vi.useFakeTimers()
  vi.setSystemTime(100_000)
  const live = turn({ startedAt: 100_000 - 12_300 })
  const first = render(<ThinkingHero turn={live} />)
  expect(screen.getByText('12.3 秒')).toBeInTheDocument()
  first.unmount()
  vi.setSystemTime(105_000)
  render(<ThinkingHero turn={live} />)
  expect(screen.getByText('17.3 秒')).toBeInTheDocument()
  act(() => { vi.advanceTimersByTime(1000) })
  expect(screen.getByText('18.3 秒')).toBeInTheDocument()
})

test('排隊中不顯示計時', () => {
  render(<ThinkingHero turn={turn({ startedAt: Date.now() - 5000, queuePosition: 2 })} />)
  expect(screen.queryByText(/^\d+\.\d 秒$/)).toBeNull()
})
