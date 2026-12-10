import { afterEach, expect, test, vi } from 'vitest'

vi.mock('./askApi', () => ({ stopAsk: vi.fn(async () => ({ qa_id: 'qa-stop' })) }))
import { peekUnfinished, saveUnfinished, takeResumable } from './unfinishedAsk'
import type { StopBody } from './askApi'

const KEY = 'tf.ask.unfinished'
const body = (requestId: string, over: Partial<StopBody> = {}): StopBody => ({
  question: 'Q', conversation_id: 'c1', partial_answer: '', sources: [], ext_sources: [], stages: [],
  request_id: requestId, ...over,
})
const stored = () => JSON.parse(sessionStorage.getItem(KEY) ?? 'null')

afterEach(() => {
  vi.useRealTimers()
  sessionStorage.clear()
})

test('第一次存入時寫下這一輪的開始時間，取出時帶回', () => {
  vi.useFakeTimers()
  vi.setSystemTime(50_000)
  saveUnfinished(body('r1'), { resume: true, startedAt: 42_000 })
  expect(stored()).toMatchObject({ startedAt: 42_000, at: 50_000 })
  expect(peekUnfinished()).toMatchObject({ resume: true, startedAt: 42_000 })
  expect(takeResumable('c1')).toMatchObject({ startedAt: 42_000 })
  expect(stored()).toBeNull()
})

test('同一輪再存一次：開始時間沿用第一次的，只有 at 與內容更新', () => {
  vi.useFakeTimers()
  vi.setSystemTime(50_000)
  saveUnfinished(body('r1'), { resume: true, startedAt: 42_000 })
  vi.setSystemTime(58_000)
  saveUnfinished(body('r1', { partial_answer: '半句' }), { resume: true, startedAt: 57_000 })
  expect(stored()).toMatchObject({ startedAt: 42_000, at: 58_000, body: { partial_answer: '半句' } })
  // 沒帶開始時間的再存一次也一樣沿用。
  vi.setSystemTime(59_000)
  saveUnfinished(body('r1'), { resume: true })
  expect(stored()).toMatchObject({ startedAt: 42_000, at: 59_000 })
})

test('換了一輪（request_id 不同）：不沿用上一輪的開始時間', () => {
  vi.useFakeTimers()
  vi.setSystemTime(50_000)
  saveUnfinished(body('r1'), { resume: true, startedAt: 42_000 })
  saveUnfinished(body('r2'), { resume: true, startedAt: 49_000 })
  expect(stored()).toMatchObject({ startedAt: 49_000, body: { request_id: 'r2' } })
})

test('沒給開始時間（或不是有效時間）就以存入當下為準', () => {
  vi.useFakeTimers()
  vi.setSystemTime(50_000)
  saveUnfinished(body('r1'), { resume: true })
  expect(stored().startedAt).toBe(50_000)
  saveUnfinished(body('r2'), { resume: true, startedAt: 0 })
  expect(stored().startedAt).toBe(50_000)
})

test('舊格式的存檔（沒有 startedAt）照樣讀得出來，開始時間是 undefined', () => {
  sessionStorage.setItem(KEY, JSON.stringify({ body: body('r1'), resume: true, fresh: true, at: Date.now() }))
  const peeked = peekUnfinished()
  expect(peeked).toMatchObject({ resume: true, fresh: true, body: { request_id: 'r1' } })
  expect(peeked?.startedAt).toBeUndefined()
  expect(takeResumable('c1')?.startedAt).toBeUndefined()
})

test('舊格式的存檔再存一次：補上開始時間', () => {
  vi.useFakeTimers()
  vi.setSystemTime(50_000)
  sessionStorage.setItem(KEY, JSON.stringify({ body: body('r1'), resume: true, fresh: true, at: 49_000 }))
  saveUnfinished(body('r1'), { resume: true, startedAt: 45_000 })
  expect(stored().startedAt).toBe(45_000)
})
