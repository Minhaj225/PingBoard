import { render, screen } from '@testing-library/react'
import { UptimeBar, UptimeLegend } from '@/components/UptimeBar'
import type { PublicDay } from '@/api/types'

const sampleDays: PublicDay[] = [
  { date: '2026-09-26', state: 'up', uptime_pct: 100 },
  { date: '2026-09-27', state: 'up', uptime_pct: 100 },
  { date: '2026-09-28', state: 'down', uptime_pct: 0 },
  { date: '2026-09-29', state: 'degraded', uptime_pct: 50 },
  { date: '2026-09-30', state: 'no_data', uptime_pct: 0 },
]

describe('UptimeBar', () => {
  it('draws one cell per day, coloured by state', () => {
    render(<UptimeBar days={sampleDays} />)

    const bar = screen.getByRole('img', { name: 'Daily uptime for the last 5 days' })
    const cells = Array.from(bar.children)
    expect(cells).toHaveLength(sampleDays.length)
    expect(cells[0]).toHaveClass('bg-up')
    expect(cells[2]).toHaveClass('bg-down')
    expect(cells[3]).toHaveClass('bg-degraded')
    expect(cells[4]).toHaveClass('bg-surface-sunken')
  })

  it('gives each cell a title with the date and figure', () => {
    render(<UptimeBar days={sampleDays} />)

    expect(screen.getByTitle('2026-09-26 — 100% (no failures)')).toBeInTheDocument()
    expect(screen.getByTitle('2026-09-28 — 0% (major outage)')).toBeInTheDocument()
    expect(screen.getByTitle('2026-09-29 — 50% (partial outage)')).toBeInTheDocument()
    expect(screen.getByTitle('2026-09-30 — no data')).toBeInTheDocument()
  })

  it('labels the first and last dates', () => {
    render(<UptimeBar days={sampleDays} />)

    expect(screen.getByText('2026-09-26')).toBeInTheDocument()
    expect(screen.getByText('2026-09-30')).toBeInTheDocument()
  })

  it('says so when there is no history', () => {
    render(<UptimeBar days={[]} />)

    expect(screen.getByText('No history yet.')).toBeInTheDocument()
    expect(screen.queryByRole('img')).not.toBeInTheDocument()
  })
})

describe('UptimeLegend', () => {
  it('lists every state', () => {
    render(<UptimeLegend />)

    for (const label of ['no failures', 'partial outage', 'major outage', 'no data']) {
      expect(screen.getByText(label)).toBeInTheDocument()
    }
  })
})
