import { createRouter, createWebHistory } from 'vue-router'
import { checkLogin } from '../auth.js'
import HomeView        from '../views/HomeView.vue'
import LoginView       from '../views/LoginView.vue'
import BatchReportView from '../views/BatchReportView.vue'
import ReportsView     from '../views/ReportsView.vue'
import GeneEvidenceView from '../views/GeneEvidenceView.vue'

const router = createRouter({
  history: createWebHistory(import.meta.env.BASE_URL),
  routes: [
    {
      path: '/login',
      name: 'login',
      component: LoginView,
      meta: { public: true }
    },
    {
      path: '/',
      name: 'home',
      component: HomeView
    },
    {
      path: '/batch-report',
      name: 'batch-report',
      component: BatchReportView   // ?job=<id> opens a saved report
    },
    {
      path: '/my-reports',
      name: 'my-reports',
      component: ReportsView
    },
    {
      path: '/gene-evidence',
      name: 'gene-evidence',
      component: GeneEvidenceView
    }
  ]
})

// Shows the login page to anyone not logged in. The backend enforces access to the data.
router.beforeEach(async (to) => {
  const user = await checkLogin()
  if (!to.meta.public && !user) return { name: 'login' }
  if (to.name === 'login' && user) return { name: 'home' }
})

export default router
