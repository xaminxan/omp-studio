import { defineStore } from 'pinia'
import { TOKEN_KEY } from '../api/http'
import { getAuthMe, getAuthStatus, loginWithPassword, loginWithToken, updatePassword } from '../api/auth'

export const useAuthStore = defineStore('auth', {
  state: () => ({
    token: localStorage.getItem(TOKEN_KEY) || '',
    user: '',
    hasPassword: false,
    checked: false,
  }),
  getters: {
    loggedIn: (s) => Boolean(s.token),
  },
  actions: {
    async fetchStatus() {
      try {
        const s = await getAuthStatus()
        this.hasPassword = s.has_password
      } catch {
        // ignore
      }
    },
    async checkMe(): Promise<boolean> {
      if (!this.token) {
        this.checked = true
        return false
      }
      try {
        const me = await getAuthMe()
        this.user = me.user
        this.hasPassword = me.has_password
        this.checked = true
        return true
      } catch {
        this.logout()
        this.checked = true
        return false
      }
    },
    async loginPassword(username: string, password: string) {
      const r = await loginWithPassword(username, password)
      this.token = r.token
      this.user = r.user
      this.hasPassword = r.has_password
      localStorage.setItem(TOKEN_KEY, r.token)
      return r
    },
    async loginToken(token: string) {
      const r = await loginWithToken(token)
      this.token = r.token
      this.user = r.user
      this.hasPassword = r.has_password
      localStorage.setItem(TOKEN_KEY, r.token)
      return r
    },
    async setPassword(newPassword: string, currentPassword = '') {
      const r = await updatePassword(newPassword, currentPassword)
      this.hasPassword = r.has_password
      return r
    },
    logout() {
      this.token = ''
      this.user = ''
      localStorage.removeItem(TOKEN_KEY)
    },
  },
})
