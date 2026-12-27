import { createApp } from 'vue'
import { createRouter, createWebHistory } from 'vue-router'
import App from './App.vue'
import Create from './Create.vue'
import Job from './Job.vue'
import './style.css'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', component: Create },
    { path: '/jobs/:jobId', component: Job },
    { path: '/jobs/:jobId/report', component: Job, meta: { report: true } },
    { path: '/:pathMatch(.*)*', component: Job },
  ],
  scrollBehavior: () => ({ top: 0 }),
})
createApp(App).use(router).mount('#app')
