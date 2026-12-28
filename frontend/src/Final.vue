<script setup lang="ts">
import { executionSummary } from './model'
import { ArrowLeft, ArrowUpRight, FileCheck2 } from 'lucide-vue-next'
import { clauses, labels, confidence, sources, reason, order, type Report } from './model'
const { report } = defineProps<{ report: Report }>()
const rows = order.map((c) => report.items.find((i) => i.clause === c)!)
const back = '/jobs/' + report.job_id
</script>
<template>
  <main class="wrap report">
    <RouterLink :to="back"><ArrowLeft />返回工作台</RouterLink>
    <div class="headline">
      <div>
        <h1>最终审查报告</h1>
        <p>{{ report.title }}</p>
        <p data-testid="execution">{{ executionSummary(report) }}</p>
      </div>
      <span class="seal"><FileCheck2 />复核完成 · v{{ report.review_version }}</span>
    </div>
    <div class="sheet">
      <div class="totals">
        <div
          v-for="[label, value] in [
            ['审查条款', report.total_items],
            ['自动通过', report.auto],
            ['人工复核', report.human],
            ['人工确认', report.confirmed],
            ['人工纠正', report.corrected],
            ['初始 → 生效名额', report.max_reviews + ' → ' + report.effective_max_reviews],
          ]"
          :key="label"
        >
          <small>{{ label }}</small
          ><b>{{ value }}</b>
        </div>
      </div>
      <div class="columns tablehead">
        <span>审查条款</span><span>机器判定 · 置信度</span><span>最终判定</span><span>判定来源</span
        ><span>复核原因</span>
      </div>
      <article v-for="row in rows" :key="row.clause" class="line" :data-clause="row.clause">
        <div class="columns">
          <RouterLink :to="{ path: back, query: { clause: row.clause } }"
            >{{ clauses[row.clause][0] }}<ArrowUpRight
          /></RouterLink>
          <span
            ><small>机器 </small>{{ row.machine.present ? labels[row.machine.present] : '执行失败' }} ·
            {{ confidence(row.machine.confidence) }}</span
          >
          <strong><small>最终 </small>{{ labels[row.final_present] }}</strong>
          <span class="tag" :class="row.final_source">{{ sources[row.final_source] }}</span>
          <span>{{ reason(row.review_reason) }}
            <small v-if="report.judge_mode === 'simulated' && row.machine.error_code">
              {{ row.machine.error_code }}
            </small>
          </span>
        </div>
        <div
          v-for="(s, i) in row.final_evidence"
          :key="i"
          class="quote"
          :class="{ manual: row.final_source === 'HUMAN_CORRECTED' }"
        >
          <small>最终证据 [{{ s.start }}, {{ s.end }})</small>
          <p>{{ 'original_text' in s ? s.original_text : s.quote }}</p>
        </div>
        <small v-if="!row.final_evidence.length">无最终引用</small>
        <p v-if="row.decision?.note">复核说明 · {{ row.decision.note }}</p>
      </article>
    </div>
    <p>本地离线 · 机器置信度未经校准，人工纠正次数仅统计操作。合成演示结果不能作为法律意见。</p>
  </main>
</template>
