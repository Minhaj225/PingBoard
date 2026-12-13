import { screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { AxiosError, AxiosHeaders } from 'axios'
import { authApi } from '@/api/auth'
import { AuthProvider } from '@/features/auth/AuthProvider'
import { LoginPage } from '@/pages/LoginPage'
import { renderWithProviders } from '@/test/render'

vi.mock('@/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/client')>()),
  // No session to resume: the user starts signed out.
  refreshSession: vi.fn().mockRejectedValue(new Error('no session')),
}))

function renderLogin() {
  return renderWithProviders(
    <AuthProvider>
      <LoginPage />
    </AuthProvider>,
    { path: '/login' },
  )
}

describe('LoginPage', () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('renders the email and password fields and a submit button', () => {
    renderLogin()

    expect(screen.getByLabelText('Email')).toBeInTheDocument()
    expect(screen.getByLabelText('Password')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Sign in' })).toBeInTheDocument()
  })

  it('shows the server error when sign-in fails', async () => {
    const response = {
      status: 401,
      statusText: 'Unauthorized',
      data: { detail: 'Invalid email or password' },
      headers: {},
      config: { headers: new AxiosHeaders() },
    }
    vi.spyOn(authApi, 'login').mockRejectedValue(
      new AxiosError('Unauthorized', '401', undefined, undefined, response),
    )
    const user = userEvent.setup()
    renderLogin()

    await user.type(screen.getByLabelText('Email'), 'test@example.com')
    await user.type(screen.getByLabelText('Password'), 'wrongpassword')
    await user.click(screen.getByRole('button', { name: 'Sign in' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Invalid email or password')
    expect(authApi.login).toHaveBeenCalledWith({
      email: 'test@example.com',
      password: 'wrongpassword',
    })
  })
})
