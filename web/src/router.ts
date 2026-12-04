import { createRouter, createWebHistory } from 'vue-router'

import TaskDetailView from './views/TaskDetailView.vue'
import TaskListView from './views/TaskListView.vue'

export const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', redirect: '/tasks' },
    {
      path: '/tasks',
      name: 'tasks',
      component: TaskListView,
      meta: { title: '任务列表' },
    },
    {
      path: '/tasks/:id',
      name: 'task-detail',
      component: TaskDetailView,
      props: true,
      meta: { title: '任务详情' },
    },
    {
      path: '/:pathMatch(.*)*',
      name: 'not-found',
      redirect: '/tasks',
    },
  ],
})

router.afterEach((to) => {
  const title = typeof to.meta['title'] === 'string' ? to.meta['title'] : 'agentd'
  document.title = `${title} · agentd`
})
