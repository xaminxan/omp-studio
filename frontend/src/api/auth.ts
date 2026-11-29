import { http } from './http'

export interface AuthStatus {
  ok: boolean
  username: string
  has_password: boolean
}

export interface AuthLoginResponse {
  ok: boolean
  token: string
  user: string
  admin: boolean
  has_password: boolean
}

export async function getAuthStatus(): Promise<AuthStatus> {
  const r = await http.get<AuthStatus>('/auth/status')
  return r.data
}

export async function loginWithPassword(username: string, password: string): Promise<AuthLoginResponse> {
  const r = await http.post<AuthLoginResponse>('/auth/login', { username, password })
  return r.data
}

export async function loginWithToken(token: string): Promise<AuthLoginResponse> {
  const r = await http.post<AuthLoginResponse>('/auth/login', { token })
  return r.data
}

export async function getAuthMe(): Promise<{ ok: boolean; user: string; admin: boolean; has_password: boolean }> {
  const r = await http.get('/auth/me')
  return r.data
}

export async function updatePassword(newPassword: string, currentPassword = ''): Promise<{ ok: boolean; has_password: boolean; detail: string }> {
  const r = await http.post('/auth/password', {
    new_password: newPassword,
    ...(currentPassword ? { current_password: currentPassword } : {}),
  })
  return r.data
}
