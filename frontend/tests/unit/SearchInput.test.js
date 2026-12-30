import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import SearchInput from '../../src/components/SearchInput.vue'
import { useVariantStore } from '../../src/stores/variantStore.js'

let store

function mountIt() {
  const wrapper = mount(SearchInput)
  store = useVariantStore()
  store.analyzeVariants = vi.fn()
  return wrapper
}

const analyzeButton = w => w.findAll('button').find(b => b.text().includes('Analyze Variants'))

// jsdom's FileReader works on File objects, so a real upload path can be driven.
async function uploadCsv(wrapper, text, name = 'ids.csv') {
  const input = wrapper.find('input[type="file"]')
  const file = new File([text], name, { type: 'text/csv' })
  Object.defineProperty(input.element, 'files', { value: [file] })
  await input.trigger('change')
  await new Promise(r => setTimeout(r, 20))
  await flushPromises()
}

beforeEach(() => setActivePinia(createPinia()))

describe('SearchInput', () => {
  it('analyze button is disabled until something is typed', async () => {
    const w = mountIt()
    expect(analyzeButton(w).attributes('disabled')).toBeDefined()
    await w.find('textarea').setValue('rs1')
    expect(analyzeButton(w).attributes('disabled')).toBeUndefined()
  })

  it('splits pasted IDs on commas, spaces and newlines', async () => {
    const w = mountIt()
    await w.find('textarea').setValue('rs1, rs2\nrs3\t rs4,,')
    await analyzeButton(w).trigger('click')
    expect(store.analyzeVariants).toHaveBeenCalledWith(['rs1', 'rs2', 'rs3', 'rs4'])
  })

  it('example buttons fill the box with that many IDs', async () => {
    const w = mountIt()
    await w.findAll('button').find(b => b.text() === '3').trigger('click')
    expect(w.find('textarea').element.value).toBe('rs9900000001, rs9900000002, rs9900000003')
    await w.findAll('button').find(b => b.text() === '50').trigger('click')
    expect(w.find('textarea').element.value.split(', ')).toHaveLength(50)
  })

  it('reads rsIDs from the first CSV column and switches back to the paste tab', async () => {
    const w = mountIt()
    await w.findAll('button').find(b => b.text().includes('Upload')).trigger('click')
    await uploadCsv(w, 'rsid,gene\r\n"rs429358",APOE\r\nrs7412,APOE\r\nnot_an_id,x\r\n')
    expect(w.find('textarea').element.value).toBe('rs429358, rs7412')
  })

  it('warns when the CSV has no rsIDs in the first column', async () => {
    const alert = vi.spyOn(window, 'alert').mockImplementation(() => {})
    const w = mountIt()
    await w.findAll('button').find(b => b.text().includes('Upload')).trigger('click')
    await uploadCsv(w, 'gene,rsid\nAPOE,rs429358\n')
    expect(alert).toHaveBeenCalledWith(expect.stringContaining('No valid rsIDs'))
  })
})
