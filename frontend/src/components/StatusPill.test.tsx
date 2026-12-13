import { render, screen } from '@testing-library/react'
import { StatusPill } from '@/components/StatusPill'

describe('StatusPill', () => {
  it.each([
    ['up', 'Up'],
    ['down', 'Down'],
    ['unknown', 'Pending'],
  ] as const)('labels the %s status as "%s"', (status, label) => {
    render(<StatusPill status={status} />)
    expect(screen.getByText(label)).toBeInTheDocument()
  })

  it('shows Paused instead of the last status when paused', () => {
    render(<StatusPill status="up" paused />)
    expect(screen.getByText('Paused')).toBeInTheDocument()
    expect(screen.queryByText('Up')).not.toBeInTheDocument()
  })

  it('does not rely on colour alone: the dot is decorative', () => {
    const { container } = render(<StatusPill status="down" />)
    const dot = container.querySelector('span > span')
    expect(dot).toHaveAttribute('aria-hidden')
    expect(dot).toHaveClass('bg-down')
  })
})
