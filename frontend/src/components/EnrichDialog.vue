<script setup>
/* 完善项目信息：上传招标文件/图片或粘贴网页内容 → 解析候选字段 → 勾选回填。
   覆盖策略：默认全勾选，手动取消的字段不覆盖。
   文件归属：一次性的，后端解析完即从临时目录删除，前端选完也清空。 */
import { ref, computed, watch } from 'vue'
import { api } from '@/api/client'
import { toast } from '@/stores/taizhang/bid'

const props = defineProps({
  open: { type: Boolean, default: false },
  rid: { type: String, default: '' },
  title: { type: String, default: '' }
})
const emit = defineEmits(['close', 'applied'])

const title = ref('')
const text = ref('')
const files = ref([])
const fileInput = ref(null)
const parsing = ref(false)
const applying = ref(false)
const err = ref('')
const result = ref(null)
const checked = ref({})

watch(() => props.open, v => {
  if(!v){
    title.value = ''; text.value = ''; files.value = []
    result.value = null; checked.value = {}; err.value = ''
    if(fileInput.value) fileInput.value.value = ''
  }else{
    title.value = props.title || ''
  }
})

const allChecked = computed(() => {
  const fs = (result.value && result.value.fields) || []
  return fs.length > 0 && fs.every(f => checked.value[f.k])
})
const pickedCount = computed(() => {
  const fs = (result.value && result.value.fields) || []
  return fs.filter(f => checked.value[f.k]).length
})
const grouped = computed(() => {
  const out = []
  ;((result.value && result.value.fields) || []).forEach(f => {
    let g = out.find(x => x.title === (f.g || '其他'))
    if(!g){ g = {title: f.g || '其他', items: []}; out.push(g) }
    g.items.push(f)
  })
  return out
})
const meta = computed(() => (result.value && result.value.meta) || {})

function toggleAll(){
  const v = !allChecked.value
  const next = {}
  ;((result.value && result.value.fields) || []).forEach(f => { next[f.k] = v })
  checked.value = next
}
function onFiles(e){
  files.value = Array.from(e.target.files || [])
  err.value = ''
}

function readAsBase64(f){
  return new Promise((resolve, reject) => {
    const r = new FileReader()
    r.onload = () => resolve(String(r.result || '').split(',').pop())
    r.onerror = () => reject(new Error('读取文件失败：' + f.name))
    r.readAsDataURL(f)
  })
}

async function doParse(){
  if(!props.rid){ err.value = '请先保存标段后再解析回填'; return }
  if(!title.value.trim() && !text.value.trim() && !files.value.length){
    err.value = '请粘贴公告/网页内容，或选择招标文件、图片'; return
  }
  parsing.value = true; err.value = ''; result.value = null
  try{
    const payload = {
      title: title.value.trim(), text: text.value.trim(),
      rid: props.rid, platform_id: 'manual',
      files: await Promise.all(files.value.map(async f => ({name: f.name, data: await readAsBase64(f)})))
    }
    const d = await api('/api/taizhang/enrich/parse', {method:'POST', body: JSON.stringify(payload)})
    result.value = d
    const sel = {}
    d.fields.forEach(f => { sel[f.k] = true })   // 默认全勾选
    checked.value = sel
    files.value = []                              // 一次性：立即丢弃本地选择
    if(fileInput.value) fileInput.value.value = ''
    if(!d.fields.length) err.value = '未识别到可回填字段：可补充更完整的公告正文，或在「标讯采集 → 字段正则」里补充匹配词。'
  }catch(e){ err.value = e.message || '解析失败' }
  finally{ parsing.value = false }
}

async function doApply(){
  if(!result.value) return
  const values = {}
  result.value.fields.forEach(f => { if(checked.value[f.k]) values[f.k] = f.v })
  if(!Object.keys(values).length){ err.value = '请至少勾选一个字段'; return }
  applying.value = true; err.value = ''
  try{
    const d = await api('/api/taizhang/enrich/apply', {
      method: 'POST',
      body: JSON.stringify({ rid: props.rid, values, source: meta.value.source || '' })
    })
    toast('已回填 ' + Object.keys(values).length + ' 个字段')
    emit('applied', { values, project: d.project })
  }catch(e){ err.value = e.message || '回填失败' }
  finally{ applying.value = false }
}
</script>

<template>
  <div class="mask" :class="{on: open}" style="z-index:130;" @click.self="emit('close')">
    <div class="dlg enrich-dlg">
      <div class="dlg-h">
        <h3>完善项目信息 · 解析回填</h3>
        <span class="act" style="color:var(--mut)" @click="emit('close')">关闭 ✕</span>
      </div>
      <div class="dlg-b">
        <div class="enrich-tip">
          上传的招标文件 / 图片仅在本次解析使用，解析完成即删除，不保存到系统；
          文字内容可来自公告正文、网页复制或截图识别。解析结果<b>默认全勾选</b>，取消勾选的字段不会覆盖。
        </div>

        <div class="enrich-grid">
          <div class="fld">
            <label>公告标题（可选，帮助提高识别准确率）</label>
            <input v-model="title" type="text" placeholder="例：××项目招标公告">
          </div>
          <div class="fld">
            <label>公告 / 网页内容</label>
            <textarea v-model="text" rows="5" placeholder="把公告正文或网页内容整段粘贴到这里（支持 HTML）"></textarea>
          </div>
          <div class="fld">
            <label>招标文件 / 图片（可多选：PDF、Word、Excel、CSV、TXT、PNG/JPG）</label>
            <input ref="fileInput" type="file" multiple
              accept=".pdf,.doc,.docx,.xls,.xlsx,.xlsm,.csv,.txt,.md,.png,.jpg,.jpeg"
              @change="onFiles">
            <span v-if="files.length" class="enrich-files">已选 {{ files.length }} 个：{{ files.map(f=>f.name).join('、') }}</span>
          </div>
        </div>

        <div class="enrich-act">
          <button class="btn pri" :disabled="parsing" @click="doParse">
            {{ parsing ? '解析中…' : '解析候选字段' }}
          </button>
          <span v-if="meta.source" class="enrich-meta">
            来源 {{ meta.source === 'llm' ? 'AI' : (meta.source === 'fallback' ? '正则' : meta.source) }}
            · 正文 {{ meta.chars || 0 }} 字 · 命中 {{ meta.hit_fields || 0 }} 项
            <template v-if="meta.model && meta.source === 'llm'"> · {{ meta.model }}</template>
          </span>
        </div>
        <div v-if="meta.files && meta.files.length" class="enrich-ok">已解析文件：{{ meta.files.join('、') }}（临时文件已删除）</div>
        <div v-if="meta.file_errors && meta.file_errors.length" class="enrich-warn">{{ meta.file_errors.join('；') }}</div>
        <div v-if="err" class="enrich-warn">{{ err }}</div>

        <template v-if="result && result.fields.length">
          <div class="enrich-h">
            <b>识别到的字段</b>
            <span>已勾选 {{ pickedCount }} / {{ result.fields.length }}</span>
            <button class="chip ghost" @click="toggleAll()">{{ allChecked ? '全部取消' : '全部勾选' }}</button>
          </div>
          <div class="enrich-fields">
            <section v-for="g in grouped" :key="g.title" class="enrich-sec">
              <div class="enrich-sec-t">{{ g.title }}</div>
              <label v-for="f in g.items" :key="f.k" class="enrich-item">
                <input type="checkbox" v-model="checked[f.k]">
                <span class="ei-name">{{ f.l }}</span>
                <span class="ei-val">
                  <em v-if="f.old">原：{{ f.old }}</em>
                  <b :class="{diff: f.changed}">新：{{ f.v }}</b>
                </span>
              </label>
            </section>
          </div>
        </template>
      </div>
      <div class="dlg-f">
        <button class="btn" @click="emit('close')">取消</button>
        <button class="btn pri" :disabled="!result || applying || !pickedCount" @click="doApply()">
          {{ applying ? '回填中…' : '回填勾选字段' }}
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.enrich-dlg{ width:760px; max-width:94vw; }
.enrich-tip{ font-size:12px; line-height:1.7; color:var(--sub); background:rgba(127,127,127,.08);
  border-left:3px solid var(--pri-m); padding:8px 10px; border-radius:4px; margin-bottom:10px; }
.enrich-tip b{ color:var(--txt); }
.enrich-grid{ display:grid; gap:8px; }
.enrich-grid .fld label{ font-size:12px; }
.enrich-grid textarea{ width:100%; resize:vertical; min-height:92px; }
.enrich-files{ font-size:11px; color:var(--sub); word-break:break-all; }
.enrich-act{ display:flex; align-items:center; gap:10px; margin:10px 0 4px; }
.enrich-meta,.enrich-ok,.enrich-warn{ font-size:11.5px; color:var(--sub); }
.enrich-warn{ color:#e05252; line-height:1.6; }
.enrich-h{ display:flex; align-items:center; gap:10px; margin:12px 0 6px; font-size:12px; }
.enrich-h span{ color:var(--sub); }
.enrich-h button{ margin-left:auto; }
.enrich-fields{ max-height:330px; overflow:auto; border:1px solid var(--line); border-radius:6px; }
.enrich-sec{ padding:6px 10px 8px; }
.enrich-sec + .enrich-sec{ border-top:1px solid var(--line); }
.enrich-sec-t{ font-size:11px; color:var(--sub); margin:2px 0 4px; }
.enrich-item{ display:flex; align-items:center; gap:8px; padding:3px 0; cursor:pointer; font-size:12.5px; }
.enrich-item input[type=checkbox]{ width:auto; flex:none; margin:0; }
.ei-name{ width:110px; flex:none; color:var(--txt); }
.ei-val{ display:flex; flex-direction:column; min-width:0; font-size:11.5px; }
.ei-val em{ color:var(--sub); font-style:normal; }
.ei-val b{ color:var(--txt); font-weight:500; word-break:break-all; }
.ei-val b.diff{ color:#d9534f; }
</style>
