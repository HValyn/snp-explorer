<script setup>
// Gene Evidence: for each uploaded SNP, which gene public GWAS evidence
// points to, and how far it can be trusted (status A–F). All logic lives in
// the backend lookup (gene_evidence_api.py); this page only displays it.
import { ref, computed, shallowRef, watch, onMounted } from 'vue'
import { API_BASE } from '../config.js'
import { apiFetch } from '../auth.js'
import {
  STATUS_CODES, STATUS_STYLE, EXAMPLE_RSIDS,
  parseGenesByTrait, splitList, splitGenes,
  formatDistance, formatPip, formatP, renderMarkdown,
} from '../utils/geneEvidence.js'
import {
  ArrowUpTrayIcon, DocumentTextIcon, XMarkIcon, ArrowPathIcon,
  ExclamationTriangleIcon, ArrowDownTrayIcon, ChevronRightIcon,
  ChevronUpIcon, ChevronDownIcon, MagnifyingGlassIcon, InformationCircleIcon,
  ShieldCheckIcon, BookOpenIcon, ChevronLeftIcon,
} from '@heroicons/vue/24/outline'

const API = `${API_BASE}/api/v2/gene-evidence`

// ── Input ────────────────────────────────────────────────────────────────────
const inputMode = ref('file')          // 'file' | 'paste'
const file = ref(null)
const fileInput = ref(null)
const isDragging = ref(false)
const pastedText = ref('')
const includeNone = ref(false)

const canSubmit = computed(() =>
  inputMode.value === 'file' ? !!file.value : pastedText.value.trim().length > 0)

function handleDrop(e) {
  isDragging.value = false
  const f = e.dataTransfer.files[0]
  if (f) file.value = f
}
function handleFileSelect(e) { file.value = e.target.files[0] || null }
function clearFile() {
  file.value = null
  if (fileInput.value) fileInput.value.value = ''
}
function useExample() {
  inputMode.value = 'paste'
  pastedText.value = EXAMPLE_RSIDS
}

// The same input is re-sent for the xlsx export, so keep what was submitted.
let lastInput = null
function buildRequest(input) {
  if (input.mode === 'file') {
    const fd = new FormData()
    fd.append('file', input.file)
    fd.append('include_none', input.includeNone ? '1' : '0')
    return { method: 'POST', body: fd }
  }
  return {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ text: input.text, include_none: input.includeNone }),
  }
}

// ── Lookup ───────────────────────────────────────────────────────────────────
const loading = ref(false)
const error = ref('')
const result = shallowRef(null)   // ~40k rows: keep them out of deep reactivity
const inputLabel = ref('')

async function runLookup() {
  error.value = ''
  lastInput = {
    mode: inputMode.value, file: file.value, text: pastedText.value, includeNone: includeNone.value,
  }
  inputLabel.value = inputMode.value === 'file' ? file.value.name : 'pasted list'
  loading.value = true
  try {
    const resp = await apiFetch(`${API}/lookup`, buildRequest(lastInput))
    const body = await resp.json().catch(() => ({}))
    if (!resp.ok) throw new Error(body.error || `Server error (${resp.status})`)
    for (const r of body.rows) {
      r._search = [r.rsid, r.l2g_gene, r.coloc_genes, r.nearest_gene, r.genes_by_trait,
        r.ot_traits, r.gwas_top_traits].filter(Boolean).join(' ').toLowerCase()
      r._key = `${r.rsid}_${r.alt ?? ''}`
    }
    result.value = Object.freeze(body)
    statusFilter.value = null
    search.value = ''
    page.value = 1
    expanded.value = new Set()
  } catch (e) {
    error.value = e.message === 'Failed to fetch'
      ? 'Could not reach the server. Is the backend running?'
      : e.message
  } finally {
    loading.value = false
  }
}

function newLookup() {
  result.value = null
  error.value = ''
}

// ── Export ───────────────────────────────────────────────────────────────────
const exporting = ref(false)
async function downloadXlsx() {
  if (!lastInput) return
  exporting.value = true
  error.value = ''
  try {
    const resp = await apiFetch(`${API}/export.xlsx`, buildRequest(lastInput))
    if (!resp.ok) {
      const body = await resp.json().catch(() => ({}))
      throw new Error(body.error || `Export failed (${resp.status})`)
    }
    const blob = await resp.blob()
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = 'snp_gene_evidence.xlsx'
    a.click()
    URL.revokeObjectURL(url)
  } catch (e) {
    error.value = e.message
  } finally {
    exporting.value = false
  }
}

// ── Summary cards ────────────────────────────────────────────────────────────
const legend = computed(() => {
  const l = result.value?.legend || help.value?.legend || []
  return Object.fromEntries(l.map(x => [x.code, x]))
})
const summary = computed(() => result.value?.summary)
const hasNoneRows = computed(() => !!result.value?.rows.some(r => r.status === null))
const pct = n => summary.value?.input ? `${((100 * n) / summary.value.input).toFixed(1)}%` : ''

const statusFilter = ref(null)   // null | 'A'..'F' | 'none'
function toggleStatus(code) {
  if (code === 'none' && !hasNoneRows.value) return
  statusFilter.value = statusFilter.value === code ? null : code
  page.value = 1
}

// ── Table: search, sort, paginate ────────────────────────────────────────────
const search = ref('')
const debouncedSearch = ref('')
let searchTimer = null
watch(search, v => {
  clearTimeout(searchTimer)
  searchTimer = setTimeout(() => { debouncedSearch.value = v.trim().toLowerCase(); page.value = 1 }, 200)
})

const sortKey = ref('status')
const sortDir = ref(1)
const STATUS_ORDER = Object.fromEntries([...STATUS_CODES, null].map((c, i) => [c, i]))
const SORTERS = {
  status:   r => STATUS_ORDER[r.status],
  rsid:     r => +r.rsid.slice(2),
  l2g:      r => r.l2g_score,
  nearest:  r => r.nearest_gene_distance,
  pip:      r => r.max_pip,
}
function setSort(key) {
  if (sortKey.value === key) sortDir.value = -sortDir.value
  else { sortKey.value = key; sortDir.value = key === 'l2g' || key === 'pip' ? -1 : 1 }
  page.value = 1
}

const filteredRows = computed(() => {
  if (!result.value) return []
  let rows = result.value.rows
  const sf = statusFilter.value
  if (sf) rows = rows.filter(r => (sf === 'none' ? r.status === null : r.status === sf))
  const q = debouncedSearch.value
  if (q) rows = rows.filter(r => r._search.includes(q))
  if (sortKey.value !== 'status' || sortDir.value !== 1) {
    const get = SORTERS[sortKey.value], dir = sortDir.value
    rows = [...rows].sort((a, b) => {
      const x = get(a), y = get(b)
      if (x === y) return 0
      if (x === null || x === undefined) return 1      // empty values always last
      if (y === null || y === undefined) return -1
      return x < y ? -dir : dir
    })
  }
  return rows
})

const PAGE_SIZES = [25, 50, 100, 250]
const pageSize = ref(50)
const page = ref(1)
const pageCount = computed(() => Math.max(1, Math.ceil(filteredRows.value.length / pageSize.value)))
const pageRows = computed(() =>
  filteredRows.value.slice((page.value - 1) * pageSize.value, page.value * pageSize.value))
watch(pageSize, () => { page.value = 1 })

const expanded = ref(new Set())
function toggleRow(key) {
  const s = new Set(expanded.value)
  s.has(key) ? s.delete(key) : s.add(key)
  expanded.value = s
}

// ── Help / about ─────────────────────────────────────────────────────────────
const help = shallowRef(null)
const helpOpen = ref(false)
// The panel has its own heading, so drop the document's top-level title.
const helpHtml = computed(() =>
  help.value ? renderMarkdown(help.value.markdown.replace(/^#\s.*\n/, '')) : '')
const meta = computed(() => result.value?.meta || help.value?.meta || null)
const META_LABELS = {
  sources: 'Sources', thresholds: 'Thresholds', nearest_gene: 'Nearest gene',
  vkey: 'Variant matching', built_on: 'Built on', built_by: 'Built by',
}
onMounted(async () => {
  try {
    const r = await apiFetch(`${API}/help`)
    if (r.ok) help.value = await r.json()
  } catch { /* help is optional; the page works without it */ }
})

const badgeClass = code => STATUS_STYLE[code ?? 'none'].badge
</script>

<template>
  <div class="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-10 space-y-6">

    <!-- ── Header ─────────────────────────────────────────────────────────── -->
    <div class="bg-slate-900 rounded-2xl px-8 py-9 text-white relative overflow-hidden shadow-xl">
      <div class="absolute inset-0 bg-gradient-to-r from-teal-600 to-indigo-600 opacity-20"></div>
      <div class="relative z-10 flex flex-wrap items-end justify-between gap-6">
        <div class="max-w-3xl">
          <h2 class="text-3xl font-bold tracking-tight">Gene evidence</h2>
          <p class="mt-3 text-slate-300 text-lg">
            For each SNP, the gene that public GWAS evidence points to, and how far that can be trusted.
          </p>
          <p class="mt-2 text-sm text-slate-400">
            Open Targets credible sets, locus-to-gene scores and QTL colocalisation, plus the GWAS Catalog · GRCh38
          </p>
        </div>
        <button @click="helpOpen = !helpOpen"
          class="flex items-center gap-2 px-4 py-2 rounded-lg text-sm font-medium bg-white/10 hover:bg-white/20 transition-colors">
          <BookOpenIcon class="w-5 h-5" /> How to read this
        </button>
      </div>
    </div>

    <!-- ── How to read this ───────────────────────────────────────────────── -->
    <transition name="fade">
      <section v-if="helpOpen" class="bg-white rounded-2xl border border-slate-200 shadow-sm p-6 lg:p-8">
        <div class="flex justify-between items-start gap-4">
          <h3 class="text-lg font-bold text-slate-900">How to read this</h3>
          <button @click="helpOpen = false" class="text-slate-400 hover:text-slate-600" aria-label="Close help">
            <XMarkIcon class="w-5 h-5" />
          </button>
        </div>
        <div class="grid lg:grid-cols-2 gap-8 mt-4">
          <div class="help-md text-sm text-slate-700" v-html="helpHtml" />
          <div>
            <h4 class="text-sm font-bold text-slate-900 mb-3">Status legend</h4>
            <dl class="space-y-3">
              <div v-for="code in STATUS_CODES" :key="code" class="flex gap-3">
                <dt>
                  <span :class="['status-badge', badgeClass(code)]">{{ code }}</span>
                </dt>
                <dd class="text-sm">
                  <span class="font-semibold text-slate-800">{{ legend[code]?.label }}</span>
                  <span class="text-slate-600"> · {{ legend[code]?.meaning }}</span>
                </dd>
              </div>
            </dl>
          </div>
        </div>
      </section>
    </transition>

    <!-- ── Input ──────────────────────────────────────────────────────────── -->
    <section v-if="!result" class="bg-white rounded-2xl border border-slate-200 shadow-sm p-6 lg:p-10 space-y-6">
      <div class="flex gap-2 border-b border-slate-200">
        <button v-for="m in [['file', 'Upload a file'], ['paste', 'Paste rsIDs']]" :key="m[0]"
          @click="inputMode = m[0]"
          :class="['px-4 py-2 text-sm font-medium border-b-2 -mb-px transition-colors',
            inputMode === m[0] ? 'border-teal-600 text-teal-700' : 'border-transparent text-slate-400 hover:text-slate-600']">
          {{ m[1] }}
        </button>
      </div>

      <div v-if="inputMode === 'file'"
        @dragover.prevent="isDragging = true"
        @dragleave.prevent="isDragging = false"
        @drop.prevent="handleDrop"
        @click="!file && fileInput.click()"
        :class="['border-2 border-dashed rounded-xl p-10 flex flex-col items-center justify-center text-center transition-colors group',
          file ? '' : 'cursor-pointer',
          isDragging ? 'border-teal-500 bg-teal-50' : 'border-slate-200 hover:border-teal-300']">
        <input type="file" ref="fileInput" class="hidden" accept=".txt,.csv,.tsv,.xlsx" @change="handleFileSelect" />
        <template v-if="!file">
          <div class="h-16 w-16 bg-teal-50 text-teal-700 rounded-full flex items-center justify-center mb-4 group-hover:scale-110 transition-transform">
            <ArrowUpTrayIcon class="w-8 h-8" />
          </div>
          <p class="text-slate-700 font-medium text-lg">Drop an rsID list here</p>
          <p class="text-slate-400 mt-1">or <span class="text-teal-700 font-semibold">browse files</span></p>
          <p class="text-xs text-slate-400 mt-4">.txt, .csv or .xlsx · any column layout, every cell like <code>rs123</code> is used</p>
        </template>
        <div v-else class="flex items-center gap-4 bg-white p-4 rounded-lg shadow-sm border border-slate-100 w-full max-w-md" @click.stop>
          <div class="h-10 w-10 bg-teal-50 text-teal-700 rounded-full flex items-center justify-center">
            <DocumentTextIcon class="w-6 h-6" />
          </div>
          <div class="flex-1 text-left overflow-hidden">
            <p class="font-medium text-slate-800 truncate">{{ file.name }}</p>
            <p class="text-xs text-slate-400">{{ (file.size / 1024).toFixed(1) }} KB</p>
          </div>
          <button @click="clearFile" class="text-slate-400 hover:text-slate-700" aria-label="Remove file">
            <XMarkIcon class="w-5 h-5" />
          </button>
        </div>
      </div>

      <div v-else>
        <label for="rsid-paste" class="block text-sm font-medium text-slate-700 mb-2">
          rsIDs, one per line (commas or spaces also work)
        </label>
        <textarea id="rsid-paste" v-model="pastedText" rows="8" placeholder="rs7903146&#10;rs7412&#10;rs7553"
          class="w-full rounded-xl border border-slate-200 focus:border-teal-500 focus:ring-teal-500 font-mono text-sm p-4 bg-slate-50 placeholder-slate-400" />
      </div>

      <div class="flex flex-wrap items-center justify-between gap-4">
        <p class="flex items-center gap-2 text-sm text-slate-500">
          <ShieldCheckIcon class="w-5 h-5 text-teal-700 flex-shrink-0" />
          Genotype files are read for rsIDs only and not stored.
        </p>
        <div class="flex items-center gap-5">
          <label class="flex items-center gap-2 text-sm text-slate-600 cursor-pointer">
            <input type="checkbox" v-model="includeNone" class="rounded border-slate-300 text-teal-600 focus:ring-teal-500" />
            Also list SNPs without GWAS evidence
          </label>
          <button @click="useExample" class="text-sm font-medium text-teal-700 hover:text-teal-900">Try an example</button>
        </div>
      </div>

      <p v-if="error" class="text-sm text-red-700 flex items-center gap-2">
        <ExclamationTriangleIcon class="w-4 h-4 flex-shrink-0" /> {{ error }}
      </p>

      <button @click="runLookup" :disabled="!canSubmit || loading"
        class="w-full flex items-center justify-center gap-2 bg-teal-700 hover:bg-teal-800 disabled:bg-slate-200 disabled:text-slate-400 disabled:cursor-not-allowed text-white font-semibold py-3.5 rounded-xl transition-colors text-lg">
        <ArrowPathIcon v-if="loading" class="w-5 h-5 animate-spin" />
        {{ loading ? 'Looking up…' : 'Look up gene evidence' }}
      </button>
    </section>

    <!-- ── Results ────────────────────────────────────────────────────────── -->
    <template v-if="result">
      <!-- Toolbar -->
      <div class="flex flex-wrap items-center justify-between gap-4">
        <div>
          <p class="text-sm text-slate-500">
            <span class="font-medium text-slate-700">{{ inputLabel }}</span> ·
            {{ summary.input.toLocaleString() }} rsIDs ·
            {{ summary.resolved.toLocaleString() }} found in dbSNP ·
            <span class="font-semibold text-slate-800">{{ summary.with_evidence.toLocaleString() }} with GWAS evidence</span>
          </p>
        </div>
        <div class="flex gap-2">
          <button @click="downloadXlsx" :disabled="exporting"
            class="flex items-center gap-1.5 px-4 py-2 rounded-lg text-sm font-medium bg-white border border-slate-200 text-slate-700 hover:bg-slate-50 disabled:opacity-60">
            <ArrowPathIcon v-if="exporting" class="w-4 h-4 animate-spin" />
            <ArrowDownTrayIcon v-else class="w-4 h-4" />
            Download .xlsx
          </button>
          <button @click="newLookup"
            class="px-4 py-2 rounded-lg text-sm font-medium bg-teal-700 text-white hover:bg-teal-800">
            New lookup
          </button>
        </div>
      </div>

      <p v-if="error" class="text-sm text-red-700 flex items-center gap-2">
        <ExclamationTriangleIcon class="w-4 h-4 flex-shrink-0" /> {{ error }}
      </p>

      <!-- Status cards -->
      <div class="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-7 gap-3">
        <button v-for="code in [...STATUS_CODES, 'none']" :key="code"
          @click="toggleStatus(code)"
          :aria-pressed="statusFilter === code"
          :title="code === 'none' ? 'Resolved in dbSNP, but in no credible set and not a GWAS Catalog hit' : legend[code]?.meaning"
          :class="['relative text-left bg-white rounded-xl border border-slate-200 p-4 pl-5 overflow-hidden transition-shadow',
            code === 'none' && !hasNoneRows ? 'cursor-default' : 'hover:shadow-md',
            statusFilter === code ? STATUS_STYLE[code].activeCard : '']">
          <span :class="['absolute left-0 inset-y-0 w-1.5', STATUS_STYLE[code].accent]" />
          <div class="flex items-center justify-between">
            <span v-if="code !== 'none'" :class="['status-badge', badgeClass(code)]">{{ code }}</span>
            <span v-else class="text-xs font-semibold uppercase tracking-wide text-slate-400">None</span>
            <span class="text-xs text-slate-400">{{ pct(summary[code]) }}</span>
          </div>
          <p :class="['text-2xl font-bold mt-2 tabular-nums', code === 'none' ? 'text-slate-400' : 'text-slate-900']">
            {{ summary[code].toLocaleString() }}
          </p>
          <p class="text-xs text-slate-500 mt-1 leading-snug">
            {{ code === 'none' ? (hasNoneRows ? 'no GWAS evidence' : 'no GWAS evidence (counted only)') : legend[code]?.label }}
          </p>
        </button>
      </div>

      <!-- Notices -->
      <div class="space-y-2 text-sm">
        <p v-if="summary.multi_allelic_rsids" class="flex items-start gap-2 text-amber-900 bg-amber-50 border border-amber-200 rounded-lg px-4 py-2.5">
          <InformationCircleIcon class="w-5 h-5 flex-shrink-0" />
          <span>
            {{ summary.multi_allelic_rsids.toLocaleString() }} multi-allelic rsID{{ summary.multi_allelic_rsids > 1 ? 's have' : ' has' }}
            evidence for more than one allele and {{ summary.multi_allelic_rsids > 1 ? 'are' : 'is' }} shown once per allele.
            The status can differ by allele: check which allele your array assays.
          </span>
        </p>
        <p v-if="summary.unresolved || summary.invalid" class="text-slate-500 px-1">
          <template v-if="summary.unresolved">
            {{ summary.unresolved.toLocaleString() }} rsID{{ summary.unresolved > 1 ? 's' : '' }} not found as an SNV in dbSNP common and not a GWAS Catalog hit.
          </template>
          <template v-if="summary.invalid">
            {{ summary.invalid.toLocaleString() }} line{{ summary.invalid > 1 ? 's' : '' }} without an rsID ignored.
          </template>
        </p>
      </div>

      <!-- Table -->
      <section class="bg-white rounded-2xl border border-slate-200 shadow-sm overflow-hidden">
        <div class="flex flex-wrap items-center gap-3 px-5 py-4 border-b border-slate-100">
          <div class="relative flex-1 min-w-[220px] max-w-md">
            <MagnifyingGlassIcon class="w-4 h-4 text-slate-400 absolute left-3 top-1/2 -translate-y-1/2" />
            <input v-model="search" type="search" placeholder="Search rsID, gene or trait"
              class="w-full pl-9 pr-3 py-2 text-sm rounded-lg border border-slate-200 focus:border-teal-500 focus:ring-teal-500" />
          </div>
          <div class="flex items-center gap-1.5">
            <button v-for="code in STATUS_CODES" :key="code" @click="toggleStatus(code)"
              :aria-pressed="statusFilter === code" :title="`Show only status ${code}`"
              :class="['status-badge transition-opacity', badgeClass(code),
                statusFilter && statusFilter !== code ? 'opacity-30 hover:opacity-70' : '']">{{ code }}</button>
            <button v-if="statusFilter" @click="toggleStatus(statusFilter)"
              class="ml-1 text-xs text-slate-500 hover:text-slate-800 underline">clear</button>
          </div>
          <p class="ml-auto text-sm text-slate-500 tabular-nums">
            {{ filteredRows.length.toLocaleString() }} row{{ filteredRows.length === 1 ? '' : 's' }}
          </p>
        </div>

        <div class="overflow-x-auto">
          <table class="w-full text-sm">
            <thead>
              <tr class="bg-slate-50 text-slate-500 text-xs uppercase tracking-wide">
                <th class="w-8"></th>
                <th v-for="col in [
                    ['rsid', 'rsID'], ['status', 'Status'], ['l2g', 'L2G gene (score)'], [null, 'Coloc genes'],
                    ['nearest', 'Nearest gene'], ['pip', 'Max PIP'], [null, 'Traits']]"
                  :key="col[1]" class="text-left font-semibold py-3 px-3 whitespace-nowrap">
                  <button v-if="col[0]" @click="setSort(col[0])" class="flex items-center gap-1 hover:text-slate-800 uppercase tracking-wide">
                    {{ col[1] }}
                    <ChevronUpIcon v-if="sortKey === col[0] && sortDir === 1" class="w-3.5 h-3.5" />
                    <ChevronDownIcon v-else-if="sortKey === col[0]" class="w-3.5 h-3.5" />
                  </button>
                  <span v-else>{{ col[1] }}</span>
                </th>
              </tr>
            </thead>
            <tbody>
              <template v-for="r in pageRows" :key="r._key">
                <tr @click="toggleRow(r._key)" :aria-expanded="expanded.has(r._key)"
                  :class="['border-t border-slate-100 cursor-pointer align-top', expanded.has(r._key) ? 'bg-slate-50' : 'hover:bg-slate-50/70']">
                  <td class="py-3 pl-3">
                    <ChevronRightIcon :class="['w-4 h-4 text-slate-400 transition-transform', expanded.has(r._key) ? 'rotate-90' : '']" />
                  </td>
                  <td class="py-3 px-3 whitespace-nowrap">
                    <div class="font-mono font-medium text-slate-900">{{ r.rsid }}</div>
                    <div class="text-xs text-slate-400 font-mono">
                      <template v-if="r.chrom">{{ r.chrom }}:{{ r.pos.toLocaleString() }} {{ r.ref }}&gt;{{ r.alt }}</template>
                      <template v-else>position unknown</template>
                    </div>
                    <div v-if="r.multi_allelic" class="mt-1 inline-block text-[11px] font-medium text-amber-900 bg-amber-100 rounded px-1.5">multi-allelic</div>
                  </td>
                  <td class="py-3 px-3">
                    <div class="flex items-center gap-2">
                      <span :class="['status-badge', badgeClass(r.status)]">{{ r.status ?? '–' }}</span>
                      <span class="text-xs text-slate-500 leading-tight min-w-[8rem] max-w-[11rem]">{{ r.category_label }}</span>
                    </div>
                  </td>
                  <td class="py-3 px-3 whitespace-nowrap">
                    <template v-if="r.l2g_gene">
                      <span class="font-semibold text-slate-900">{{ r.l2g_gene }}</span>
                      <span class="ml-1 text-slate-400 tabular-nums">{{ r.l2g_score.toFixed(2) }}</span>
                      <div v-if="r.l2g_gene === r.nearest_gene" class="text-[11px] text-slate-400">= nearest gene</div>
                    </template>
                    <span v-else class="text-slate-300">–</span>
                  </td>
                  <td class="py-3 px-3">
                    <template v-if="r.coloc_genes">
                      <span class="text-slate-800">{{ splitGenes(r.coloc_genes).slice(0, 3).join(', ') }}</span>
                      <span v-if="splitGenes(r.coloc_genes).length > 3" class="text-slate-400 text-xs">
                        +{{ splitGenes(r.coloc_genes).length - 3 }}</span>
                    </template>
                    <span v-else class="text-slate-300">–</span>
                  </td>
                  <td class="py-3 px-3 whitespace-nowrap">
                    <template v-if="r.nearest_gene">
                      <span class="text-slate-800">{{ r.nearest_gene }}</span>
                      <span class="ml-1 text-slate-400 text-xs tabular-nums">{{ formatDistance(r.nearest_gene_distance) }}</span>
                    </template>
                    <span v-else class="text-slate-300">–</span>
                  </td>
                  <td class="py-3 px-3 tabular-nums whitespace-nowrap">
                    <span v-if="r.max_pip !== null" :class="r.max_pip >= 0.1 ? 'text-slate-900 font-medium' : 'text-slate-400'">{{ formatPip(r.max_pip) }}</span>
                    <span v-else class="text-slate-300">–</span>
                  </td>
                  <td class="py-3 px-3 text-slate-600 min-w-[14rem]">
                    <span class="line-clamp-2">{{ splitList(r.ot_traits || r.gwas_top_traits)[0] || '–' }}</span>
                    <span v-if="splitList(r.ot_traits || r.gwas_top_traits).length > 1" class="text-xs text-slate-400">
                      +{{ splitList(r.ot_traits || r.gwas_top_traits).length - 1 }} more</span>
                  </td>
                </tr>

                <!-- Expanded detail -->
                <tr v-if="expanded.has(r._key)" class="bg-slate-50">
                  <td></td>
                  <td colspan="7" class="pb-5 pt-1 px-3">
                    <div class="grid md:grid-cols-2 xl:grid-cols-3 gap-5 text-sm">
                      <div v-if="r.genes_by_trait" class="md:col-span-2 xl:col-span-1">
                        <h5 class="detail-h">Gene → traits <span class="normal-case font-normal text-slate-400">(why this is a conflict)</span></h5>
                        <ul class="space-y-2">
                          <li v-for="g in parseGenesByTrait(r.genes_by_trait)" :key="g.gene">
                            <span class="font-semibold text-slate-900">{{ g.gene }}</span>
                            <span class="text-slate-600">: {{ g.traits.join('; ') }}</span>
                          </li>
                        </ul>
                      </div>
                      <div v-if="r.ot_traits">
                        <h5 class="detail-h">Open Targets traits</h5>
                        <ul class="list-disc pl-4 space-y-0.5 text-slate-700">
                          <li v-for="t in splitList(r.ot_traits)" :key="t">{{ t }}</li>
                        </ul>
                        <p class="text-xs text-slate-400 mt-1">{{ r.n_credible_sets }} credible set{{ r.n_credible_sets === 1 ? '' : 's' }} in total; first five traits shown.</p>
                      </div>
                      <div v-if="r.gwas_top_traits">
                        <h5 class="detail-h">GWAS Catalog <span class="normal-case font-normal text-slate-400">(min p {{ formatP(r.gwas_min_p) }})</span></h5>
                        <ul class="list-disc pl-4 space-y-0.5 text-slate-700">
                          <li v-for="(t, i) in splitList(r.gwas_top_traits)" :key="i">{{ t }}</li>
                        </ul>
                        <p class="text-xs text-slate-400 mt-1">{{ r.gwas_n_traits }} trait association{{ r.gwas_n_traits === 1 ? '' : 's' }} at p &lt; 5×10⁻⁸.</p>
                      </div>
                      <div>
                        <h5 class="detail-h">Genes</h5>
                        <dl class="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-slate-700">
                          <dt class="text-slate-400">L2G</dt>
                          <dd>{{ r.l2g_gene ? `${r.l2g_gene} (${r.l2g_score.toFixed(3)})` : 'none ≥ 0.5' }}</dd>
                          <dt class="text-slate-400">Coloc</dt>
                          <dd>{{ r.coloc_genes || 'none' }}</dd>
                          <dt class="text-slate-400">Nearest</dt>
                          <dd>{{ r.nearest_gene ? `${r.nearest_gene}, ${formatDistance(r.nearest_gene_distance)} from TSS` : 'none within 2 Mb' }}</dd>
                        </dl>
                        <p v-if="r.note" class="mt-2 text-xs text-amber-900">{{ r.note }}</p>
                      </div>
                    </div>
                  </td>
                </tr>
              </template>
              <tr v-if="!pageRows.length">
                <td colspan="8" class="py-12 text-center text-slate-400">No rows match.</td>
              </tr>
            </tbody>
          </table>
        </div>

        <!-- Pagination -->
        <div class="flex flex-wrap items-center justify-between gap-3 px-5 py-3 border-t border-slate-100 text-sm text-slate-500">
          <label class="flex items-center gap-2">
            Rows per page
            <select v-model.number="pageSize" class="rounded-md border border-slate-200 py-1 pl-2 pr-7 text-sm">
              <option v-for="n in PAGE_SIZES" :key="n" :value="n">{{ n }}</option>
            </select>
          </label>
          <div class="flex items-center gap-2">
            <button @click="page = Math.max(1, page - 1)" :disabled="page === 1"
              class="p-1.5 rounded-md hover:bg-slate-100 disabled:opacity-30" aria-label="Previous page">
              <ChevronLeftIcon class="w-4 h-4" />
            </button>
            <span class="tabular-nums">Page {{ page.toLocaleString() }} of {{ pageCount.toLocaleString() }}</span>
            <button @click="page = Math.min(pageCount, page + 1)" :disabled="page === pageCount"
              class="p-1.5 rounded-md hover:bg-slate-100 disabled:opacity-30" aria-label="Next page">
              <ChevronRightIcon class="w-4 h-4" />
            </button>
          </div>
        </div>
      </section>
    </template>

    <!-- ── About this data ────────────────────────────────────────────────── -->
    <footer v-if="meta" class="text-xs text-slate-500 border-t border-slate-200 pt-5">
      <h4 class="font-semibold text-slate-600 mb-2">About this data</h4>
      <dl class="grid sm:grid-cols-[10rem_1fr] gap-x-4 gap-y-1">
        <template v-for="(label, key) in META_LABELS" :key="key">
          <template v-if="meta[key]">
            <dt class="text-slate-400">{{ label }}</dt>
            <dd>{{ meta[key] }}</dd>
          </template>
        </template>
      </dl>
    </footer>
  </div>
</template>

<style scoped>
.status-badge {
  @apply inline-flex items-center justify-center w-7 h-7 rounded-md border text-sm font-bold shrink-0;
}
.detail-h {
  @apply text-xs font-semibold uppercase tracking-wide text-slate-500 mb-2;
}
.help-md :deep(h3) { @apply text-base font-bold text-slate-900 mb-2; }
.help-md :deep(h4) { @apply text-sm font-bold text-slate-900 mt-5 mb-2; }
.help-md :deep(p)  { @apply mb-3 leading-relaxed; }
.help-md :deep(ul) { @apply list-disc pl-5 space-y-1.5 mb-3; }
.help-md :deep(strong) { @apply text-slate-900; }
.fade-enter-active, .fade-leave-active { transition: opacity 0.15s ease; }
.fade-enter-from, .fade-leave-to { opacity: 0; }
</style>
