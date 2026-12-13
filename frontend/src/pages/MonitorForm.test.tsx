import { screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { monitorsApi } from '@/api/monitors'
import type { Monitor } from '@/api/types'
import { NewMonitorPage } from '@/pages/NewMonitorPage'
import { renderWithProviders } from '@/test/render'

const ORG_ID = 'org-1'

function renderForm() {
  return renderWithProviders(<NewMonitorPage />, {
    path: `/orgs/${ORG_ID}/monitors/new`,
    route: '/orgs/:orgId/monitors/new',
  })
}

describe('NewMonitorPage', () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('renders every field of the form', () => {
    renderForm()

    for (const label of [
      'Name',
      /^URL/, // the label also wraps the field's hint text
      'Method',
      'Interval',
      'Timeout (ms)',
      'Expected status code',
      'Max latency (ms)',
      'Body contains',
      'Body does not contain',
    ]) {
      expect(screen.getByLabelText(label)).toBeInTheDocument()
    }
    expect(screen.getByRole('group', { name: 'Assertions' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Create monitor' })).toBeInTheDocument()
  })

  it('offers every HTTP method', () => {
    renderForm()

    const options = Array.from(
      (screen.getByLabelText('Method') as HTMLSelectElement).options,
      (o) => o.value,
    )
    expect(options).toEqual(['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'])
  })

  it('sends only the assertions that were filled in', async () => {
    const create = vi
      .spyOn(monitorsApi, 'create')
      .mockResolvedValue({ id: 'mon-1', name: 'API' } as Monitor)
    const user = userEvent.setup()
    renderForm()

    await user.type(screen.getByLabelText('Name'), 'API')
    await user.type(screen.getByLabelText(/^URL/), '  https://api.example.com/health ')
    await user.type(screen.getByLabelText('Expected status code'), '200')
    await user.type(screen.getByLabelText('Body contains'), 'ok')
    await user.click(screen.getByRole('button', { name: 'Create monitor' }))

    expect(create).toHaveBeenCalledWith(ORG_ID, {
      name: 'API',
      url: 'https://api.example.com/health',
      method: 'GET',
      interval_s: 60,
      timeout_ms: 5000,
      assertions: { status_code: 200, body_contains: 'ok' },
    })
  })
})
