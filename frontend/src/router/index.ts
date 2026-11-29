import { createRouter, createWebHistory } from 'vue-router'
import OrchestraDashboard from '../pages/OrchestraDashboard.vue'
import LoginPage from '../pages/LoginPage.vue'
import { TOKEN_KEY } from '../api/http'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/login', name: 'login', component: LoginPage },
    { path: '/', name: 'orchestra', component: OrchestraDashboard },
    { path: '/orchestra', redirect: '/' },
    { path: '/:pathMatch(.*)*', redirect: '/' },
  ],
})

router.beforeEach((to) => {
  const hasToken = Boolean(localStorage.getItem(TOKEN_KEY))
  if (to.name !== 'login' && !hasToken) {
    return { name: 'login', query: { next: to.fullPath } }
  }
  return true
})

export default router
