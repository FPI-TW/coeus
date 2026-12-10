import { useEffect, useState } from 'react'
import { Check, ChevronDown } from 'lucide-react'
import { motion } from 'motion/react'
import { ThinkingOrb, type OrbState } from 'thinking-orbs'
import { liveStatus, stagesToSteps, type ThinkStep } from '../../lib/thinkingStages'
import type { Turn } from '../../lib/askReducer'
import styles from './ThinkingSteps.module.css'
import { t } from '@/i18n'

// 開始寫答案之後多久自動收合步驟清單（交接包原型的節奏：讓「生成回答」那一格亮一下再收）。
const COLLAPSE_AFTER_MS = 700

interface Step extends ThinkStep {
  meta?: string
}

/** 思考中計時：自己掛一個 100ms 的計時器，只重畫這一小段，不讓整則訊息跟著每 0.1 秒重算。
 *  起點是這一輪的 `startedAt`（送出、重生、編輯當下；重整後接回時是重整前的那個時間），
 *  不是掛載當下：重整後元件重新掛載，秒數要接著走。沒給或不是有效時間才退回掛載當下。 */
export function ThinkClock({ className = styles.clock, startedAt }: { className?: string; startedAt?: number }) {
  const [mountedAt] = useState(() => Date.now())
  const [now, setNow] = useState(mountedAt)
  const start = startedAt != null && startedAt > 0 ? startedAt : mountedAt
  useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now()), 100)
    return () => window.clearInterval(id)
  }, [])
  return <span className={className}>{t('ask.thinkingSteps.s', { v: (Math.max(0, now - start) / 1000).toFixed(1) })}</span>
}

/** theme 固定 light：助理頁沒有暗色模式，auto 會在系統暗色時畫出淺色點。
 *  標頭文字已經念出目前步驟，orb 只是裝飾，所以 aria-hidden。 */
function Orb({ state }: { state: OrbState }) {
  return <ThinkingOrb state={state} size={20} theme="light" aria-hidden="true" data-orb-state={state} />
}

function HaltIcon() {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden="true">
      <circle className={styles.haltRing} cx="12" cy="12" r="9" strokeWidth="1.8" />
      <rect className={styles.haltSquare} x="9" y="9" width="6" height="6" rx="1" />
    </svg>
  )
}

interface Props {
  turn: Turn
  /** 目前顯示版本引用的研報篇數（完成後的「參考 N 篇研報」）。 */
  referenced: number
  /** 標頭點陣球的共享版面 id：思考中的大球縮小飛到這裡（AssistantMessage）。不給就不做過場。 */
  orbLayoutId?: string
}

/**
 * 回答上方的思考區（交接包「研究助理／思考區」）。
 *
 * - 思考中：點陣球（隨步驟換動畫）＋目前步驟的流光文字＋計時；寫答案時改成「正在撰寫回答」。
 *   助理頁的思考中由置中的大球（ThinkingHero）代替，這裡從寫答案開始才出現。
 * - 完成後**不放圖示**，只有「已思考 N 秒」與「參考 N 篇研報」；停止或失敗是灰色停止圖示，
 *   思考還沒完成就被打斷時寫「思考已中斷」（不寫沒發生過的「已思考 0 秒」）。
 * - 步驟清單：完成＝石墨圓勾、進行中＝金色脈動點、未到＝空心圓；連接線從本步圖示下緣接到下一步。
 *   終局（完成、停止、失敗）不留空心圓：殘留的未到步驟會讀成「還在等」。
 */
export function ThinkingSteps({ turn, referenced, orbLayoutId }: Props) {
  const live = turn.phase === 'thinking' || turn.phase === 'streaming'
  const queued = live && turn.queuePosition !== null
  // 思考完成之前就結束（失敗，或停止時 thinkingMs 還沒量到）：最後一格沒有做完，不能標成完成。
  const halted = turn.phase === 'error' || (turn.phase === 'stopped' && turn.thinkingMs == null)

  // 展開狀態：思考中預設展開，寫答案後自動收合，失敗時收合；歷史紀錄掛載時就是收合。
  // 從寫答案才掛載（思考中是大球）也是收合：思考時沒看過清單，不做先展開再收起。
  // 依 phase 的轉變調整，用「render 中比對前值」而不是 effect——前值要確實拿到（交接包坑 5）。
  const [open, setOpen] = useState(turn.phase === 'thinking')
  const [prevPhase, setPrevPhase] = useState(turn.phase)
  if (prevPhase !== turn.phase) {
    setPrevPhase(turn.phase)
    if (turn.phase === 'thinking') setOpen(true)
    else if (turn.phase === 'error') setOpen(false)
  }
  useEffect(() => {
    if (turn.phase !== 'streaming') return
    const id = window.setTimeout(() => setOpen(false), COLLAPSE_AFTER_MS)
    return () => window.clearTimeout(id)
  }, [turn.phase])

  const raw: Step[] = stagesToSteps(turn.stages, turn.webUsed).map(s => (
    s.key === 'retrieved' && s.state !== 'pending' && turn.retrievedCount != null
      ? { ...s, meta: t('ask.thinkingSteps.foundRelevantReports', { retrievedCount: turn.retrievedCount }) }
      : s
  ))
  const steps: Step[] = live
    ? raw
    : halted
      ? raw.filter(s => s.state === 'done')
      : raw.map(s => (s.state === 'active' ? { ...s, state: 'done' as const } : s)).filter(s => s.state !== 'pending')
  // 兩個條件缺一不可：stages 空（歷史重播的舊列）時 stagesToSteps 仍回整排 pending；
  // 終局過濾後也可能一步不剩，只看 stages 會留下沒有內容的收合箭頭。
  const hasSteps = turn.stages.length > 0 && steps.length > 0

  const status = live ? liveStatus(turn) : null
  let label: string
  let sub: string | null = null
  if (status) {
    label = status.label
  } else if (halted) {
    label = t('ask.thinkingSteps.thinkingInterrupted')
  } else {
    label = turn.thinkingMs != null ? t('ask.thinkingSteps.thoughtForS', { max: Math.max(1, Math.round(turn.thinkingMs / 1000)) }) : t('ask.thinkingSteps.doneThinking')
    if (referenced > 0) sub = t('ask.thinkingSteps.referencedReports', { referenced })
  }
  const icon = status ? <Orb state={status.orb} /> : turn.phase === 'stopped' || turn.phase === 'error' ? <HaltIcon /> : null

  const headContent = (
    <>
      {icon && (status && orbLayoutId
        ? <motion.span layoutId={orbLayoutId} className={styles.icon}>{icon}</motion.span>
        : <span className={styles.icon}>{icon}</span>)}
      <span className={`${styles.label} ${live ? styles.shimmer : ''}`}>{label}</span>
      {sub && <span className={styles.sub}>{sub}</span>}
      {turn.phase === 'thinking' && !queued && <ThinkClock startedAt={turn.startedAt} />}
      {hasSteps && <ChevronDown size={15} strokeWidth={1.8} aria-hidden className={`${styles.chev} ${open ? styles.chevUp : ''}`} />}
    </>
  )

  return (
    <div className={styles.wrap}>
      {hasSteps ? (
        <button type="button" className={`${styles.head} ${styles.headBtn}`} aria-expanded={open} onClick={() => setOpen(o => !o)}>
          {headContent}
        </button>
      ) : (
        <div className={styles.head}>{headContent}</div>
      )}
      {hasSteps && (
        // 收合時仍留在 DOM 裡（高度動畫要有東西可收），所以用 inert 把它拿出焦點順序與無障礙樹。
        <div className={`${styles.collapse} ${open ? styles.open : ''}`} inert={!open} data-testid="thinking-steps">
          <div className={styles.inner}>
            <ol className={styles.steps}>
              {steps.map((s, i) => (
                <li key={s.key} className={styles.step} data-state={s.state}>
                  {i < steps.length - 1 && <span className={`${styles.line} ${s.state === 'done' ? styles.lineOn : ''}`} aria-hidden="true" />}
                  <span className={styles.ic} aria-hidden="true">
                    {s.state === 'done' && <span className={styles.doneDot}><Check size={11} strokeWidth={3} /></span>}
                    {s.state === 'active' && <span className={styles.activeDot}><span className={styles.ring} /><span className={styles.core} /></span>}
                    {s.state === 'pending' && <span className={styles.pendingDot} />}
                  </span>
                  <span className={styles.name}>{s.name}</span>
                  {s.meta && <span className={styles.meta}>{s.meta}</span>}
                </li>
              ))}
            </ol>
          </div>
        </div>
      )}
    </div>
  )
}
