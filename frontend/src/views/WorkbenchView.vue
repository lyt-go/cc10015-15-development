<template>
  <section class="page" :data-module="meta.key">
    <header class="page-head">
      <div>
        <h2>{{ meta.name }}</h2>
        <p class="page-desc">{{ meta.desc }}</p>
      </div>
      <div class="page-actions">
        <button class="btn primary" data-testid="open-create" type="button" @click="openCreate">
          登记{{ meta.entity }}
        </button>
        <button class="btn" data-testid="export" type="button" @click="exportRows">
          导出{{ meta.name }}清单
        </button>
      </div>
    </header>

    <div class="stat-row">
      <article v-for="item in stats" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
    </div>

    <p class="status-legend">
      <span v-for="item in statusSummary" :key="item.status" class="legend-item">
        {{ item.status }}：{{ item.count }}
      </span>
    </p>

    <section v-if="meta.key === 'route_change_withdrawal'" class="domain-panel">
      <div class="domain-head">
        <strong>改线撤回办理</strong>
        <span>受理后先看的受影响站位，可与晚到复核同到；撤回结论发布前不会切换站位安排。</span>
      </div>
      <div class="domain-grid">
        <label v-for="field in lateReviewFields" :key="field" class="filter-item">
          <span>{{ field }}</span>
          <input v-model="lateReview[field]" :data-testid="`late-${field}`" :placeholder="lateReviewPlaceholder(field)" />
        </label>
        <label class="filter-item">
          <span>回执</span>
          <select v-model="lateReviewReceiptId" data-testid="late-receipt">
            <option :value="0">选择撤回回执</option>
            <option v-for="row in rows" :key="String(row.id)" :value="Number(row.id)">
              {{ row.撤回编号 }} · {{ row.航次编号 }} · 第{{ row.撤回改线版本 }}次
            </option>
          </select>
        </label>
      </div>
      <div class="page-actions">
        <button class="btn" data-testid="submit-late-review" type="button" @click="submitLateReview">
          登记晚到复核
        </button>
        <button class="btn ghost" data-testid="show-affected" type="button" @click="loadAffected">
          回查受影响站位
        </button>
      </div>
      <p v-if="affectedSummary" class="domain-note">{{ affectedSummary }}</p>
    </section>

    <form class="filter-bar" @submit.prevent="reload">
      <label v-for="field in filterFields" :key="field" class="filter-item">
        <span>{{ field }}</span>
        <input v-model="filters[field]" :data-testid="`filter-${field}`" :placeholder="`按${field}检索`" />
      </label>
      <button class="btn" data-testid="query" type="submit">查询</button>
      <button class="btn ghost" data-testid="reset" type="button" @click="resetFilters">重置条件</button>
    </form>

    <table class="data-table">
      <thead>
        <tr>
          <th v-for="column in meta.fields" :key="column">{{ column }}</th>
          <th>当前状态</th>
          <th>可执行动作</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in rows" :key="String(row.id)" :data-testid="`row-${row.id}`" :data-status="String(row.status)">
          <td v-for="column in meta.fields" :key="column">{{ row[column] ?? '—' }}</td>
          <td>{{ row.status }}</td>
          <td class="row-actions">
            <button v-for="action in meta.actions" :key="action" class="link" type="button"
              :data-testid="`action-${row.id}-${action}`" @click="runAction(action, row)">{{ action }}</button>
          </td>
        </tr>
        <tr v-if="!rows.length">
          <td :colspan="meta.fields.length + 2" class="empty-state">暂无{{ meta.name }}数据，可先登记{{ meta.entity }}</td>
        </tr>
      </tbody>
    </table>

    <div v-if="showCreate" class="modal-backdrop" data-testid="create-modal">
      <form class="modal" @submit.prevent="submitCreate">
        <h3>登记{{ meta.entity }}</h3>
        <label v-for="field in meta.fields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input v-model="createValues[field]" :data-testid="`create-${field}`" required />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="showCreate = false">取消</button>
          <button class="btn primary" data-testid="submit-create" type="submit" :disabled="creating">
            {{ creating ? '提交中…' : '确认登记' }}
          </button>
        </div>
      </form>
    </div>

    <footer class="page-foot">
      <span>共 {{ total }} 条{{ meta.name }}记录</span>
      <span v-if="errorMessage" class="error-text">{{ errorMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { createEntry, downloadEntries, listEntries, moduleMeta, runAction as applyAction } from '@/api/backend-service'
import type { EntryRow } from '@/data/types'

const props = defineProps<{ moduleKey: string }>()
const meta = moduleMeta(props.moduleKey)
const rows = ref<EntryRow[]>([])
const total = ref(0)
const errorMessage = ref('')
const filters = ref<Record<string, string>>({})
const filterFields = meta.fields.slice(0, 3)
const showCreate = ref(false)
const creating = ref(false)
const createValues = ref<Record<string, string>>({})

// 改线撤回回执的专用办理面板：晚到复核需要附加参数，普通行内动作不够用。
const lateReviewFields = ['涉及站位', '补交内容', '复核结论', '领队', '下次安排说明']
const lateReview = ref<Record<string, string>>({})
const lateReviewReceiptId = ref(0)
const affectedSummary = ref('')

function lateReviewPlaceholder(field: string): string {
  const hints: Record<string, string> = {
    涉及站位: '如 S14、S15',
    补交内容: '补交的作业或布设记录',
    复核结论: '采用 / 不采用',
    领队: '复核领队',
    下次安排说明: 'S14 下次坐标、S15 下次布设等',
  }
  return hints[field] ?? ''
}

async function submitLateReview() {
  if (!lateReviewReceiptId.value) { errorMessage.value = '请先选择撤回回执'; return }
  errorMessage.value = ''
  try {
    const r = await applyAction(
      'route_change_withdrawal', lateReviewReceiptId.value, '登记晚到复核', { ...lateReview.value })
    if (!r.ok) throw new Error(r.message)
    await reload()
  } catch (e) { errorMessage.value = e instanceof Error ? e.message : '晚到复核登记失败' }
}

async function loadAffected() {
  if (!lateReviewReceiptId.value) { errorMessage.value = '请先选择撤回回执'; return }
  errorMessage.value = ''
  try {
    const payload = await fetchJsonAffected(lateReviewReceiptId.value)
    const restorable = payload['可恢复站位'] || '无'
    const review = payload['待复核站位'] || '无'
    const history = (payload['历史依据保留'] as number[] | undefined)?.join('、') ?? ''
    affectedSummary.value = `可恢复：${restorable}；待领队复核：${review}；历史依据保留：${history}`
  } catch (e) { errorMessage.value = e instanceof Error ? e.message : '受影响站位读取失败' }
}

async function fetchJsonAffected(id: number): Promise<Record<string, unknown>> {
  const response = await fetch(`/api/route_change_withdrawal/${id}/affected`)
  if (!response.ok) throw new Error('受影响站位读取失败')
  return await response.json()
}

const stats = computed(() => [
  { label: meta.metrics[0], value: total.value },
  { label: meta.metrics[1], value: rows.value.filter((r) => r.status === meta.statuses[1]).length },
  { label: meta.metrics[2], value: rows.value.filter((r) => r.status === meta.statuses[meta.statuses.length - 1]).length },
])

const statusSummary = computed(() =>
  meta.statuses.map((s) => ({ status: s, count: rows.value.filter((r) => String(r.status) === s).length })),
)

function resetFilters() { filters.value = {}; void reload() }

async function exportRows() {
  errorMessage.value = ''
  try { await downloadEntries(meta.key, filters.value) }
  catch (e) { errorMessage.value = e instanceof Error ? e.message : '导出失败' }
}

function openCreate() {
  createValues.value = Object.fromEntries(meta.fields.map((f) => [f, '']))
  errorMessage.value = ''; showCreate.value = true
}

async function submitCreate() {
  creating.value = true; errorMessage.value = ''
  try {
    const r = await createEntry(meta.key, createValues.value)
    if (!r.ok) throw new Error(r.message)
    showCreate.value = false; await reload()
  } catch (e) { errorMessage.value = e instanceof Error ? e.message : '登记失败' }
  finally { creating.value = false }
}

async function runAction(action: string, row: EntryRow) {
  errorMessage.value = ''
  try {
    const r = await applyAction(meta.key, Number(row.id), action)
    if (!r.ok) throw new Error(r.message)
    await reload()
  } catch (e) { errorMessage.value = e instanceof Error ? e.message : '操作失败' }
}

async function reload() {
  errorMessage.value = ''
  try {
    const payload = await listEntries(meta.key, filters.value)
    rows.value = payload.items; total.value = payload.total
  } catch (e) { errorMessage.value = e instanceof Error ? e.message : '业务列表读取失败' }
}

onMounted(reload)
</script>

<style scoped>
.modal-backdrop { position:fixed; inset:0; background:rgba(0,0,0,.35); display:flex; align-items:center; justify-content:center; z-index:100; }
.modal { background:#fff; border-radius:8px; padding:24px; width:480px; max-height:80vh; overflow-y:auto; }
.create-field { display:flex; flex-direction:column; gap:4px; margin-bottom:12px; }
.create-field span { font-size:13px; color:var(--text-secondary,#4a5568); }
.create-field input { padding:6px 8px; border:1px solid var(--border-color,#e2e8f0); border-radius:4px; font-size:13px; }
.domain-panel { border:1px solid var(--border-color,#e2e8f0); border-radius:8px; padding:16px; margin:16px 0; background:#fafbfc; }
.domain-head { display:flex; flex-direction:column; gap:4px; margin-bottom:12px; }
.domain-head span { font-size:13px; color:var(--text-secondary,#4a5568); }
.domain-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(180px,1fr)); gap:10px; margin-bottom:12px; }
.domain-grid select { padding:6px 8px; border:1px solid var(--border-color,#e2e8f0); border-radius:4px; font-size:13px; }
.domain-note { font-size:13px; color:var(--text-secondary,#2d3748); background:#fff; border-left:3px solid #3182ce; padding:8px 10px; border-radius:4px; }
</style>