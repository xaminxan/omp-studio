import axios from 'axios'

export const TOKEN_KEY = 'omp_studio_token'

export const http = axios.create({
  baseURL: '/v1',
  timeout: 20000,
})

http.interceptors.request.use((config) => {
  const tok = localStorage.getItem(TOKEN_KEY)
  if (tok && !config.headers.Authorization) {
    config.headers.Authorization = `Bearer ${tok}`
  }
  return config
})
