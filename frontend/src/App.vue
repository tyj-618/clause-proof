<script setup lang="ts">
import { useRoute } from 'vue-router'
import { ShieldCheck } from 'lucide-vue-next'
const route = useRoute()
</script>
<template>
  <header class="top">
    <RouterLink to="/" class="brand">
      <svg width="32" height="36" viewBox="0 0 32 36" fill="none" aria-hidden="true">
        <path d="M3 2h16l9 9v20H3z" stroke="currentColor" stroke-width="2.2" />
        <path d="M19 2v10h9M9 12h6M9 18h10" stroke="currentColor" stroke-width="2.2" />
        <path d="m14 26 5 5L31 18" stroke="#123e3c" stroke-width="7" />
        <path d="m14 26 5 5L31 18" stroke="#efcb88" stroke-width="3.5" /></svg
      >ClauseProof</RouterLink
    >
    <nav>
      <span
        v-for="(name, i) in ['新建审查', '审查工作台', '最终报告']"
        :key="name"
        :class="{ active: i === (route.meta.report ? 2 : route.path === '/' ? 0 : 1) }"
        ><b>0{{ i + 1 }}</b
        >{{ name }}</span
      >
    </nav>
    <div class="mode"><ShieldCheck :size="17" /> 本地 Mock <small>仅限合成合同 · 无身份认证</small></div>
  </header>
  <RouterView :key="route.path" />
</template>
