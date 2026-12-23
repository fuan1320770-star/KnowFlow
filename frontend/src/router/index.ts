import { createRouter, createWebHistory } from 'vue-router'
import Home from '../views/Home.vue'

const routes = [
  {
    path: '/',
    name: 'Home',
    component: Home
  },
  {
    path: '/knowledge-base',
    name: 'KnowledgeBase',
    component: () => import('../views/KnowledgeBase.vue')
  },
  {
    path: '/knowledge-base/debug',
    name: 'RetrievalDebug',
    component: () => import('../views/RetrievalDebug.vue')
  },
  {
    path: '/knowledge-base/evaluations',
    name: 'EvaluationDashboard',
    component: () => import('../views/EvaluationDashboard.vue')
  },
  {
    path: '/blog',
    name: 'BlogList',
    component: () => import('../views/BlogList.vue')
  },
  {
    path: '/xhs',
    name: 'XhsCreator',
    component: () => import('../views/XhsCreator.vue')
  },
  {
    path: '/books',
    name: 'Books',
    component: () => import('../views/Books.vue')
  },
  {
    path: '/book/:id',
    name: 'BookReader',
    component: () => import('../views/BookReader.vue')
  },
  {
    path: '/reviewer',
    name: 'Reviewer',
    component: () => import('../views/Reviewer.vue')
  },
  {
    path: '/blog/:id',
    name: 'BlogDetail',
    component: () => import('../views/BlogDetail.vue')
  },
  {
    path: '/generate/:taskId',
    name: 'Generate',
    component: () => import('../views/Generate.vue')
  },
  {
    path: '/dashboard',
    name: 'Dashboard',
    component: () => import('../views/Dashboard.vue')
  },
  {
    path: '/cron',
    name: 'CronManager',
    component: () => import('../views/CronManager.vue')
  },
  {
    path: '/workflows',
    name: 'WorkflowWorkbench',
    component: () => import('../views/WorkflowWorkbench.vue')
  },
  {
    path: '/workspace',
    name: 'Workspace',
    component: () => import('../views/Workspace.vue')
  },
  {
    path: '/connectors',
    name: 'ConnectorManager',
    component: () => import('../views/ConnectorManager.vue')
  }
]

const router = createRouter({
  history: createWebHistory(),
  routes
})

export default router
