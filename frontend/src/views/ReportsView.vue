<script setup>
// The signed-in user's batch reports, newest first. Opening one goes to /batch-report?job=<id>.
import { ref, computed, onMounted, onBeforeUnmount } from 'vue'
import { API_BASE } from '../config.js'
import { apiFetch } from '../auth.js'
import { ArrowDownTrayIcon, ArrowPathIcon, ExclamationTriangleIcon } from '@heroicons/vue/24/outline'

const jobs = ref(null)   // null until loaded
const error = ref('')
const anyActive = computed(() => (jobs.value || []).some(isActive))
let timer = null
let left = false

function isActive(job) {
  return ['queued', 'running'].includes(job.status)
}

async function load() {
  try {
    const resp = await apiFetch(`${API_BASE}/api/v2/batch/jobs`)
    if (!resp.ok) throw new Error()
    jobs.value = (await resp.json()).jobs
    error.value = ''
  } catch {
    error.value = 'Could not load your reports. Is the backend running?'
  }
  if (anyActive.value && !left) timer = setTimeout(load, 3000)   // keep the progress current
}
onMounted(load)
onBeforeUnmount(() => { left = true; clearTimeout(timer) })

const formatDate = (seconds) =>
  new Date(seconds * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' })

function statusOf(job) {
  if (isActive(job)) return { label: `Running (${Math.round((job.progress || 0) * 100)}%)`, style: 'bg-indigo-100 text-indigo-800' }
  if (job.status === 'error') return { label: 'Failed', style: 'bg-red-100 text-red-800' }
  if (!job.has_result) return { label: 'File deleted', style: 'bg-slate-100 text-slate-600' }
  return { label: 'Done', style: 'bg-green-100 text-green-800' }
}
const canOpen = (job) => isActive(job) || job.has_result
</script>

<template>
  <div class="max-w-5xl mx-auto px-4 sm:px-6 lg:px-8 py-12">
    <div class="flex justify-between items-end flex-wrap gap-4 mb-6">
      <div>
        <h2 class="text-2xl font-bold text-slate-900">My reports</h2>
        <p class="text-sm text-slate-500 mt-1">Batch reports you have run. Only you can see them.</p>
      </div>
      <router-link to="/batch-report"
        class="px-4 py-2 rounded-lg text-sm font-medium bg-indigo-600 text-white hover:bg-indigo-700">
        New Analysis
      </router-link>
    </div>

    <p v-if="error" class="text-sm text-red-600 flex items-center gap-2 mb-4">
      <ExclamationTriangleIcon class="w-4 h-4 flex-shrink-0" /> {{ error }}
    </p>

    <div v-if="!jobs && !error" class="flex justify-center py-16">
      <ArrowPathIcon class="w-8 h-8 text-indigo-500 animate-spin" />
    </div>

    <p v-else-if="jobs && !jobs.length"
      class="bg-white border border-slate-200 rounded-xl p-10 text-center text-slate-500">
      No reports yet. Run a batch analysis and it will be kept here.
    </p>

    <div v-else-if="jobs" class="bg-white border border-slate-200 rounded-xl overflow-x-auto">
      <table class="w-full text-sm">
        <thead>
          <tr class="bg-slate-50 text-slate-500 text-xs">
            <th class="text-left font-medium py-3 px-4">Input</th>
            <th class="text-left font-medium py-3 px-4">Submitted</th>
            <th class="text-right font-medium py-3 px-4">Variants</th>
            <th class="text-left font-medium py-3 px-4">Status</th>
            <th class="py-3 px-4"><span class="sr-only">Actions</span></th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="job in jobs" :key="job.job_id" class="border-t border-slate-100">
            <td class="py-3 px-4 max-w-xs truncate" :title="job.name">
              <span v-if="job.name" class="text-slate-800">{{ job.name }}</span>
              <span v-else class="text-slate-400">Not recorded</span>
            </td>
            <td class="py-3 px-4 text-slate-600 whitespace-nowrap">{{ formatDate(job.created_at) }}</td>
            <td class="py-3 px-4 text-right text-slate-600">{{ job.input_count?.toLocaleString() ?? '—' }}</td>
            <td class="py-3 px-4">
              <span :class="[statusOf(job).style, 'px-2 py-0.5 rounded-full text-xs font-semibold whitespace-nowrap']">
                {{ statusOf(job).label }}
              </span>
              <p v-if="job.status === 'error'" class="text-xs text-red-600 mt-1">{{ job.error_message }}</p>
            </td>
            <td class="py-3 px-4">
              <div class="flex justify-end items-center gap-4 whitespace-nowrap">
                <a v-if="job.status === 'done' && job.has_result" download
                  :href="`${API_BASE}/api/v2/batch/${job.job_id}/export.csv`"
                  class="flex items-center gap-1 text-slate-500 hover:text-slate-800">
                  <ArrowDownTrayIcon class="w-4 h-4" /> CSV
                </a>
                <router-link v-if="canOpen(job)" :to="{ name: 'batch-report', query: { job: job.job_id } }"
                  class="font-medium text-indigo-600 hover:text-indigo-800">
                  Open
                </router-link>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>
