<template>
  <div class="sa-panel" data-testid="sa-panel">
    <header class="sa-panel-head">
      <div>
        <h3>静态交付验收</h3>
        <p class="sa-hint">
          浏览器实际收到的<b>普通版</b>与<b>压缩版</b>都必须属于本次候选：双编码解码摘要一致、
          许可清单核对通过、且任一响应不含调试源码，发布席才能放行。错误只指出资产与编码，不回显文件正文。
        </p>
      </div>
      <div class="sa-overview">
        <span class="sa-pill">候选 {{ overview.candidates }}</span>
        <span class="sa-pill">回滚单 {{ overview.tickets }}（待完成 {{ overview.open_tickets }}）</span>
        <span class="sa-pill">待核入口 {{ overview.pending_entries }}</span>
        <span class="sa-pill">回执 {{ overview.receipts }}</span>
      </div>
    </header>

    <p v-if="error" class="sa-error" data-testid="sa-error">{{ error }}</p>
    <p v-if="notice" class="sa-notice" data-testid="sa-notice">{{ notice }}</p>

    <!-- ============ 一、候选登记 + 双编码验收 + 放行 ============ -->
    <section class="sa-card" data-testid="sa-candidate-card">
      <h4>① 登记本次候选并实测两种响应</h4>
      <form class="sa-form" @submit.prevent="registerCandidate" data-testid="sa-candidate-form">
        <label>发布单 ID
          <input v-model="candidateForm.releaseId" data-testid="sa-release-id" placeholder="如 3（/api/release_mgmt 的 id）" />
        </label>
        <label>登记编号
          <input v-model="candidateForm.releaseCode" data-testid="sa-release-code" placeholder="如 RELE-0002" />
        </label>
        <label>候选版本
          <input v-model="candidateForm.version" data-testid="sa-version" placeholder="如 V3.0" />
        </label>
        <label>发布目录（服务器本地路径）
          <input v-model="candidateForm.root" data-testid="sa-root" placeholder="/workspace/release/v3-candidate" />
        </label>
        <label>交付基址（验收服务端实际请求的地址）
          <input v-model="candidateForm.baseUrl" data-testid="sa-base-url" placeholder="http://127.0.0.1:8000/delivery/edges/rel" />
        </label>
        <label>受管边缘 ID（可选，用于缓存控制）
          <input v-model="candidateForm.edgeId" data-testid="sa-edge-id" placeholder="rel" />
        </label>
        <label>边缘源站目录（交付边缘实际读取的目录）
          <input v-model="candidateForm.edgeRoot" data-testid="sa-edge-root" placeholder="/workspace/release/stage" />
        </label>
        <label>资产清单（逗号分隔，留空自动盘点）
          <input v-model="candidateForm.assetsText" data-testid="sa-assets" placeholder="main.js,client.js,desk.css,index.html" />
        </label>
        <label>放行批准人
          <input v-model="candidateForm.approver" data-testid="sa-approver" placeholder="发布席" />
        </label>
        <div class="sa-form-actions">
          <button class="btn" type="button" data-testid="sa-provision-edge" :disabled="busy === 'edge'" @click="provisionCandidateEdge">
            {{ busy === 'edge' ? '登记中…' : '登记/重置交付边缘' }}
          </button>
          <button class="btn primary" type="submit" data-testid="sa-register-candidate" :disabled="busy === 'register'">
            {{ busy === 'register' ? '登记中…' : '登记候选并盘点对应关系' }}
          </button>
          <button class="btn" type="button" data-testid="sa-verify" :disabled="!candidate || busy === 'verify'" @click="runVerify">
            {{ busy === 'verify' ? '验收中…' : '执行普通+压缩双编码验收' }}
          </button>
          <button class="btn primary" type="button" data-testid="sa-release" :disabled="!candidate || busy === 'release'" @click="doRelease">
            {{ busy === 'release' ? '放行核验中…' : '确认两种响应均属候选 → 放行' }}
          </button>
        </div>
      </form>

      <div v-if="candidate" class="sa-candidate-meta" data-testid="sa-candidate-meta">
        <strong>{{ candidate.cid }}</strong>
        <span>版本：{{ candidate.version || candidate.spec.version || '—' }}</span>
        <span>指纹：{{ shortDigest(candidate.fingerprint, 16) }}</span>
        <span v-if="candidate.spec.manifest">许可清单：{{ candidate.spec.manifest.path || '内置清单' }}（{{ candidate.spec.manifest.assets ? Object.keys(candidate.spec.manifest.assets).length : 0 }} 条）</span>
        <span v-if="candidate.spec.debug_materials?.length">内部调试资料 {{ candidate.spec.debug_materials.length }} 份（不得公开）</span>
      </div>

      <div v-if="candidate" class="table-scroll">
        <table class="data-table sa-table" data-testid="sa-correspondence-table">
          <thead>
            <tr><th>资产</th><th>候选普通摘要</th><th>版本标记</th><th>许可证</th><th>压缩副本对应</th><th>清单核对</th><th>调试特征</th></tr>
          </thead>
          <tbody>
            <tr v-for="asset in candidate.spec.assets" :key="asset.path" :data-testid="`sa-asset-${asset.path}`">
              <td>{{ asset.path }}</td>
              <td class="sa-mono">{{ shortDigest(asset.plain_sha256) }}</td>
              <td>{{ asset.observed_version || '—' }}</td>
              <td>{{ asset.license || '—' }}</td>
              <td>
                <span v-for="(copy, enc) in asset.copies" :key="enc" class="sa-badge"
                  :class="copy.exists ? (copy.matches_plain ? 'pass' : 'fail') : 'pending'">
                  {{ encodingLabel(enc) }}：{{ !copy.exists ? '无副本' : copy.matches_plain ? '解压一致' : '解压不一致' }}
                </span>
                <span v-if="!Object.keys(asset.copies).length" class="sa-badge pending">无压缩副本</span>
              </td>
              <td>
                <span v-if="asset.manifest_match === true" class="sa-badge pass">一致</span>
                <span v-else-if="asset.manifest_match === false" class="sa-badge fail">不符</span>
                <span v-else class="sa-badge pending">未登记摘要</span>
              </td>
              <td>
                <span v-if="asset.debug_findings.length" class="sa-badge fail">{{ asset.debug_findings.length }} 项</span>
                <span v-else class="sa-badge pass">无</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="candidate && candidate.spec.debug_materials && candidate.spec.debug_materials.length" class="sa-debug-materials" data-testid="sa-debug-materials">
        <h6>内部调试资料对应关系（仅登记隔离，不得进入任一公开响应）</h6>
        <ul>
          <li v-for="item in candidate.spec.debug_materials" :key="item.path" :data-testid="`sa-debug-material-${item.path}`">
            <span class="sa-mono">{{ item.path }}</span>
            <span class="sa-badge" :class="item.exists ? 'fail' : 'pass'">{{ item.exists ? '在发布目录中' : '缺失' }}</span>
            <span class="sa-badge" :class="item.declared ? 'pending' : 'fail'">{{ item.declared ? '清单声明' : '未声明发现' }}</span>
            <span v-if="(item.findings as unknown[]).length" class="sa-badge fail">调试特征 {{ (item.findings as unknown[]).length }} 项</span>
          </li>
        </ul>
      </div>

      <div v-if="report" class="sa-report" data-testid="sa-report">
        <div class="sa-report-head">
          <h4>实测验收报告 <span class="sa-badge" :class="report.ok ? 'pass' : 'fail'" data-testid="sa-report-ok">{{ report.ok ? '通过' : '拒绝' }}</span></h4>
          <span class="sa-mono sa-small">回执 {{ report.receipt_id || '—' }} ｜ {{ report.checked_at }}</span>
        </div>
        <div class="table-scroll">
          <table class="data-table sa-table" data-testid="sa-report-entries">
            <thead>
              <tr><th>资产</th><th>编码入口</th><th>结果</th><th>实际版本</th><th>解码摘要</th><th>缓存</th><th>调试特征</th></tr>
            </thead>
            <tbody>
              <tr v-for="entry in report.entries" :key="`${entry.asset}-${entry.encoding}`"
                :data-testid="`sa-entry-${entry.asset}-${entry.encoding}`" :data-state="entry.status">
                <td>{{ entry.asset }}</td>
                <td>{{ encodingLabel(entry.encoding) }} <span class="sa-mono sa-small">({{ entry.encoding }})</span></td>
                <td><span class="sa-badge" :class="entry.ok ? 'pass' : 'fail'">{{ entry.status }}</span></td>
                <td>{{ entry.observed_version || '—' }}</td>
                <td class="sa-mono">{{ shortDigest(entry.decoded_sha256) }}</td>
                <td>{{ entry.cache_status || '—' }}</td>
                <td>
                  <span v-if="entry.debug_codes?.length" class="sa-badge fail">{{ entry.debug_codes.join('、') }}</span>
                  <span v-else>—</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <ul v-if="report.errors.length" class="sa-error-list" data-testid="sa-report-errors">
          <li v-for="(err, idx) in report.errors" :key="idx" :data-testid="`sa-error-${err.asset}-${err.encoding}`">
            <b>[{{ err.asset }} · {{ encodingLabel(err.encoding) }} · {{ err.code }}]</b> {{ err.message }}
          </li>
        </ul>
      </div>
    </section>

    <!-- ============ 二、回滚单与缓存双表示核验 ============ -->
    <section class="sa-card" data-testid="sa-rollback-card">
      <h4>② 回滚单：普通 / 压缩两个编码入口都要确认读到获准旧版</h4>
      <form class="sa-form" @submit.prevent="createTicket" data-testid="sa-ticket-form">
        <label>发布单 ID
          <input v-model="ticketForm.releaseId" data-testid="sa-ticket-release-id" placeholder="如 3" />
        </label>
        <label>登记编号
          <input v-model="ticketForm.releaseCode" data-testid="sa-ticket-release-code" placeholder="如 RELE-RB-…" />
        </label>
        <label>撤下版本
          <input v-model="ticketForm.fromVersion" data-testid="sa-ticket-from" placeholder="V3.0" />
        </label>
        <label>获准旧版
          <input v-model="ticketForm.toVersion" data-testid="sa-ticket-to" placeholder="V2.0" />
        </label>
        <label>交付基址
          <input v-model="ticketForm.baseUrl" data-testid="sa-ticket-base-url" placeholder="http://127.0.0.1:8000/delivery/edges/rb" />
        </label>
        <label>受管边缘 ID
          <input v-model="ticketForm.edgeId" data-testid="sa-ticket-edge-id" placeholder="rb" />
        </label>
        <label>边缘源站目录（初始指向当前版本树）
          <input v-model="ticketForm.edgeRoot" data-testid="sa-ticket-edge-root" placeholder="/workspace/release/v3-candidate" />
        </label>
        <label>已批准旧版候选 CID（提供后自动取获准摘要）
          <input v-model="ticketForm.approvedCid" data-testid="sa-ticket-approved-cid" placeholder="CAND-0002" />
        </label>
        <label>资产（逗号分隔）
          <input v-model="ticketForm.assetsText" data-testid="sa-ticket-assets" placeholder="main.js,client.js" />
        </label>
        <div class="sa-form-actions">
          <button class="btn" type="button" data-testid="sa-provision-ticket-edge" :disabled="busy === 'edge'" @click="provisionTicketEdge">
            登记/重置回滚边缘
          </button>
          <button class="btn primary" type="submit" data-testid="sa-create-ticket" :disabled="busy === 'ticket'">
            {{ busy === 'ticket' ? '打开中…' : '打开回滚单' }}
          </button>
          <button class="btn" type="button" data-testid="sa-refresh-tickets" @click="loadTickets">刷新回滚单列表</button>
        </div>
      </form>

      <div v-if="tickets.length" class="sa-ticket-list" data-testid="sa-ticket-list">
        <button v-for="item in tickets" :key="item.tid" type="button" class="sa-ticket-chip"
          :class="{ active: ticket?.tid === item.tid }" :data-testid="`sa-ticket-chip-${item.tid}`"
          @click="openTicket(item.tid)">
          <span class="sa-mono">{{ item.tid }}</span>
          <span>{{ item.from_version || '?' }} → {{ item.to_version || '?' }}</span>
          <span class="sa-badge" :class="item.status === 'completed' ? 'pass' : 'pending'">{{ item.status === 'completed' ? '已完成' : '待核中' }}</span>
          <span class="sa-small sa-muted">{{ formatStates(item.entry_states) }}</span>
        </button>
      </div>

      <div v-if="ticket" class="sa-ticket-detail" data-testid="sa-ticket-detail">
        <div class="sa-ticket-head">
          <h5>
            回滚单 <span class="sa-mono">{{ ticket.tid }}</span>
            <span class="sa-badge" :class="ticket.status === 'completed' ? 'pass' : 'fail'" data-testid="sa-ticket-status">
              {{ ticket.status === 'completed' ? '当前已完成' : '当前未完成（待核）' }}
            </span>
            <span>{{ ticket.from_version }} → {{ ticket.to_version }}</span>
          </h5>
          <div class="sa-form-actions">
            <button class="btn" type="button" data-testid="sa-probe" :disabled="busy === 'probe'" @click="probe(false)">探测双入口</button>
            <button class="btn" type="button" data-testid="sa-probe-bypass" :disabled="busy === 'probe'" @click="probe(true)">绕过缓存探测新鲜旧版</button>
            <button class="btn" type="button" data-testid="sa-purge-cache" :disabled="busy === 'cache'" @click="cacheAction('purge')">清空缓存</button>
            <button class="btn" type="button" data-testid="sa-revalidate-cache" :disabled="busy === 'cache'" @click="cacheAction('revalidate')">重新核验缓存</button>
            <button class="btn" type="button" data-testid="sa-cache" :disabled="busy === 'cache'" @click="showCache()">查看缓存表示</button>
            <button class="btn primary" type="button" data-testid="sa-complete" :disabled="busy === 'complete'" @click="completeTicket">完成回滚</button>
          </div>
        </div>

        <div class="table-scroll">
          <table class="data-table sa-table" data-testid="sa-ticket-entries">
            <thead>
              <tr><th>资产</th><th>入口编码</th><th>本轮状态</th><th>实际版本</th><th>下游收到摘要</th><th>获准摘要</th><th>缓存</th><th>源站是否正确</th><th>核验时间</th></tr>
            </thead>
            <tbody>
              <tr v-for="entry in ticket.entries" :key="`${entry.asset}-${entry.encoding}`"
                :data-testid="`sa-ticket-entry-${entry.asset}-${entry.encoding}`" :data-state="entry.state">
                <td>{{ entry.asset }}</td>
                <td>{{ encodingLabel(entry.encoding) }} <span class="sa-mono sa-small">({{ entry.encoding }})</span></td>
                <td><span class="sa-badge" :class="stateClass(entry.state)">{{ stateText(entry.state) }}</span></td>
                <td>{{ entry.observed_version || '—' }}</td>
                <td class="sa-mono">{{ shortDigest(entry.decoded_sha256) }}</td>
                <td class="sa-mono">{{ shortDigest(entry.expected_sha256) }}</td>
                <td>{{ entry.cache_status || '—' }}</td>
                <td>
                  <span v-if="entry.origin_correct === 1" class="sa-badge pass">源站=获准版</span>
                  <span v-else-if="entry.origin_correct === 0" class="sa-badge fail">源站仍错误</span>
                  <span v-else>—</span>
                </td>
                <td class="sa-small">{{ entry.checked_at || '—' }}</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div v-if="cacheRows.length" class="sa-cache-box" data-testid="sa-cache-box">
          <h6>边缘缓存中的两个编码表示（保留下游实际字节摘要）</h6>
          <div class="table-scroll">
            <table class="data-table sa-table">
              <thead><tr><th>资产</th><th>编码</th><th>缓存解码摘要</th><th>源站当前摘要</th><th>版本</th><th>X-Cache</th><th>过期</th></tr></thead>
              <tbody>
                <tr v-for="(row, i) in cacheRows" :key="i">
                  <td>{{ row.path }}</td><td>{{ encodingLabel(String(row.encoding)) }}</td>
                  <td class="sa-mono">{{ shortDigest(String(row.decoded_sha256 || '')) }}</td>
                  <td class="sa-mono">{{ shortDigest(String(row.origin_decoded_sha256 || '')) }}</td>
                  <td>{{ row.release_version || '—' }}</td>
                  <td>{{ row.cache_status_last || '—' }}</td>
                  <td>{{ row.expired ? '已过期' : '新鲜' }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <div class="sa-late-box" data-testid="sa-late-box">
          <h6>迟到回执（只供回查，不能解除本轮待核）</h6>
          <div class="sa-late-row">
            <input v-model="lateReceiptId" data-testid="sa-late-receipt-id" placeholder="上一轮成功回执编号，如 RCPT-TICK-0001-OK" />
            <button class="btn" type="button" data-testid="sa-late-receipt" :disabled="busy === 'late'" @click="attachLateReceipt">同一时点登记迟到回执并重新打开本单</button>
          </div>
          <ul v-if="ticket.late_receipts?.length" class="sa-late-list" data-testid="sa-late-receipts">
            <li v-for="rid in ticket.late_receipts" :key="rid">
              <button class="link sa-mono" type="button" @click="lookupReceipt(rid)" :data-testid="`sa-receipt-link-${rid}`">{{ rid }}</button>
              <span class="sa-muted">（上一轮回执，仅回查）</span>
            </li>
          </ul>
          <ol v-if="ticket.events?.length" class="sa-events" data-testid="sa-ticket-events">
            <li v-for="(ev, i) in ticket.events" :key="i"><span class="sa-small sa-muted">{{ ev.created_at }}</span> {{ ev.message }}</li>
          </ol>
        </div>
      </div>
    </section>

    <!-- ============ 三、回执回查 ============ -->
    <section class="sa-card" data-testid="sa-receipt-card">
      <h4>③ 验收 / 回滚回执回查</h4>
      <div class="sa-late-row">
        <input v-model="receiptLookupId" data-testid="sa-receipt-lookup" placeholder="输入回执编号回查" />
        <button class="btn" type="button" data-testid="sa-receipt-lookup-btn" @click="lookupReceipt(receiptLookupId)">回查回执</button>
        <button class="btn ghost" type="button" data-testid="sa-receipt-refresh" @click="loadReceipts">刷新列表</button>
      </div>
      <div v-if="receiptDetail" class="sa-receipt-detail" data-testid="sa-receipt-detail">
        <p><b class="sa-mono">{{ receiptDetail.rid }}</b>
          <span class="sa-badge" :class="receiptDetail.ok ? 'pass' : 'fail'">{{ receiptDetail.ok ? '成功' : '失败' }}</span>
          {{ receiptDetail.kind }} ｜ 来源 {{ receiptDetail.source }} ｜ {{ receiptDetail.created_at }}</p>
        <pre class="sa-json">{{ JSON.stringify(receiptDetail.payload, null, 2).slice(0, 4000) }}</pre>
      </div>
      <div class="table-scroll">
        <table class="data-table sa-table" data-testid="sa-receipt-list">
          <thead><tr><th>回执编号</th><th>类型</th><th>结果</th><th>关联回滚单</th><th>来源</th><th>时间</th></tr></thead>
          <tbody>
            <tr v-for="r in receipts" :key="r.rid">
              <td><button class="link sa-mono" type="button" @click="lookupReceipt(r.rid)">{{ r.rid }}</button></td>
              <td>{{ r.kind }}</td>
              <td><span class="sa-badge" :class="r.ok ? 'pass' : 'fail'">{{ r.ok ? '成功' : '失败' }}</span></td>
              <td class="sa-mono">{{ r.ticket_tid || '—' }}</td>
              <td>{{ r.source }}</td>
              <td class="sa-small">{{ r.created_at }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
  </div>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import {
  acceptanceApi,
  encodingLabel,
  shortDigest,
  type Candidate,
  type Receipt,
  type RollbackTicket,
  type VerificationReport,
} from '@/api/release-accept'

const error = ref('')
const notice = ref('')
const busy = ref('')
const overview = ref({ candidates: 0, tickets: 0, open_tickets: 0, receipts: 0, pending_entries: 0 })

const candidateForm = ref({
  releaseId: '', releaseCode: '', version: 'V3.0',
  root: '/workspace/release/v3-candidate',
  baseUrl: 'http://127.0.0.1:8000/delivery/edges/rel',
  edgeId: 'rel', edgeRoot: '/workspace/release/stage',
  assetsText: 'main.js,client.js,desk.css,index.html', approver: '发布席',
})
const candidate = ref<Candidate | null>(null)
const report = ref<VerificationReport | null>(null)

const ticketForm = ref({
  releaseId: '', releaseCode: '', fromVersion: 'V3.0', toVersion: 'V2.0',
  baseUrl: 'http://127.0.0.1:8000/delivery/edges/rb',
  edgeId: 'rb', edgeRoot: '/workspace/release/v3-candidate',
  approvedCid: '', assetsText: 'main.js,client.js',
})
const tickets = ref<RollbackTicket[]>([])
const ticket = ref<RollbackTicket | null>(null)
const cacheRows = ref<Array<Record<string, unknown>>>([])
const lateReceiptId = ref('')

const receipts = ref<Receipt[]>([])
const receiptLookupId = ref('')
const receiptDetail = ref<Receipt | null>(null)

function setError(exc: unknown) {
  error.value = exc instanceof Error ? exc.message : '操作失败'
  notice.value = ''
}

function assetsOf(text: string): string[] | undefined {
  const list = text.split(',').map((s) => s.trim()).filter(Boolean)
  return list.length ? list : undefined
}

function stateClass(state: string): string {
  if (state === 'verified' || state === 'pass') return 'pass'
  if (state === 'pending') return 'pending'
  return 'fail'
}

function stateText(state: string): string {
  return { verified: '已确认获准版', pass: '通过', pending: '待核', mismatch: '版本失配', error: '探测错误' }[state] || state
}

function formatStates(states?: Record<string, number>): string {
  if (!states) return ''
  return Object.entries(states).map(([k, v]) => `${stateText(k)} ${v}`).join(' / ')
}

async function loadOverview() {
  try {
    overview.value = await acceptanceApi.overview()
  } catch {
    /* 面板总览失败不阻塞操作 */
  }
}

async function loadTickets() {
  try {
    const res = await acceptanceApi.listRollbacks()
    tickets.value = res.items
  } catch (exc) {
    setError(exc)
  }
}

async function loadReceipts() {
  try {
    const res = await acceptanceApi.listReceipts()
    receipts.value = res.items
  } catch (exc) {
    setError(exc)
  }
}

async function provisionEdge(edgeId: string, root: string, baseUrlField?: { value: { baseUrl: string } }) {
  if (!edgeId.trim() || !root.trim()) {
    error.value = '请填写边缘 ID 与源站目录'
    return
  }
  error.value = ''
  busy.value = 'edge'
  try {
    const res = await acceptanceApi.provisionEdge({ edge_id: edgeId.trim(), root: root.trim(), ttl: 60 })
    notice.value = `交付边缘 ${res.edge_id} 已登记，源站 ${res.root}`
    if (baseUrlField) {
      baseUrlField.value.baseUrl = `http://127.0.0.1:8000${res.base_path}`
    }
    await loadOverview()
  } catch (exc) {
    setError(exc)
  } finally {
    busy.value = ''
  }
}

function provisionCandidateEdge() {
  void provisionEdge(candidateForm.value.edgeId || 'rel', candidateForm.value.edgeRoot, candidateForm)
}

function provisionTicketEdge() {
  void provisionEdge(ticketForm.value.edgeId || 'rb', ticketForm.value.edgeRoot, ticketForm)
}

async function registerCandidate() {
  error.value = ''
  busy.value = 'register'
  try {
    const f = candidateForm.value
    const payload: Record<string, unknown> = {
      version: f.version || undefined,
      root: f.root || undefined,
      base_url: f.baseUrl || undefined,
      edge_id: f.edgeId || undefined,
      approver: f.approver || undefined,
      assets: assetsOf(f.assetsText),
    }
    if (f.releaseId.trim()) payload.release_id = Number(f.releaseId)
    if (f.releaseCode.trim()) payload.release_code = f.releaseCode.trim()
    const res = await acceptanceApi.createCandidate(payload)
    candidate.value = res.candidate
    report.value = null
    notice.value = res.message
    await loadOverview()
  } catch (exc) {
    setError(exc)
  } finally {
    busy.value = ''
  }
}

async function runVerify() {
  if (!candidate.value) return
  error.value = ''
  busy.value = 'verify'
  try {
    const res = await acceptanceApi.verifyCandidate(candidate.value.cid, {
      base_url: candidateForm.value.baseUrl || undefined,
    })
    report.value = res.report
    notice.value = res.message
    await loadOverview()
  } catch (exc) {
    setError(exc)
  } finally {
    busy.value = ''
  }
}

async function doRelease() {
  if (!candidate.value) return
  error.value = ''
  busy.value = 'release'
  try {
    const res = await acceptanceApi.releaseCandidate(candidate.value.cid, {
      approver: candidateForm.value.approver || '发布席',
      base_url: candidateForm.value.baseUrl || undefined,
    })
    if (res.report) report.value = res.report
    if (!res.ok) {
      error.value = res.message || '静态交付验收未通过，已拒绝放行'
    } else {
      notice.value = res.message || '放行成功'
    }
    await Promise.all([loadOverview(), loadTickets(), loadReceipts()])
  } catch (exc) {
    setError(exc)
  } finally {
    busy.value = ''
  }
}

async function createTicket() {
  error.value = ''
  busy.value = 'ticket'
  try {
    const f = ticketForm.value
    const payload: Record<string, unknown> = {
      from_version: f.fromVersion || undefined,
      to_version: f.toVersion || undefined,
      base_url: f.baseUrl || undefined,
      edge_id: f.edgeId || undefined,
      approved_candidate_cid: f.approvedCid || undefined,
      assets: assetsOf(f.assetsText),
    }
    if (f.releaseId.trim()) payload.release_id = Number(f.releaseId)
    if (f.releaseCode.trim()) payload.release_code = f.releaseCode.trim()
    const res = await acceptanceApi.createRollback(payload)
    ticket.value = res.ticket
    cacheRows.value = []
    notice.value = res.message
    await loadTickets()
    await loadOverview()
  } catch (exc) {
    setError(exc)
  } finally {
    busy.value = ''
  }
}

async function openTicket(tid: string) {
  error.value = ''
  try {
    const res = await acceptanceApi.getRollback(tid)
    ticket.value = res.ticket
    cacheRows.value = []
  } catch (exc) {
    setError(exc)
  }
}

async function probe(bypass: boolean) {
  if (!ticket.value) return
  error.value = ''
  busy.value = 'probe'
  try {
    const res = await acceptanceApi.probeRollback(ticket.value.tid, { bypass_cache: bypass })
    ticket.value = res.ticket
    notice.value = res.message
    await loadTickets()
    await loadOverview()
  } catch (exc) {
    setError(exc)
  } finally {
    busy.value = ''
  }
}

async function cacheAction(action: 'purge' | 'revalidate') {
  if (!ticket.value) return
  error.value = ''
  busy.value = 'cache'
  try {
    await acceptanceApi.cacheAction(ticket.value.tid, action, {})
    await showCache(true)
    await openTicket(ticket.value.tid)
    notice.value = action === 'purge' ? '缓存表示已清空，请重新探测两个入口' : '缓存已向源站重新核验'
  } catch (exc) {
    setError(exc)
  } finally {
    busy.value = ''
  }
}

async function showCache(silent = false) {
  if (!ticket.value) return
  try {
    const res = await acceptanceApi.cacheSnapshot(ticket.value.tid)
    const cache = res.cache as { cache?: Array<Record<string, unknown>> } | Array<Record<string, unknown>>
    cacheRows.value = Array.isArray(cache) ? cache : (cache.cache || [])
  } catch (exc) {
    if (!silent) setError(exc)
  }
}

async function attachLateReceipt() {
  if (!ticket.value) return
  const rid = lateReceiptId.value.trim()
  if (!rid) {
    error.value = '请填写上一轮回执编号'
    return
  }
  error.value = ''
  busy.value = 'late'
  try {
    const res = await acceptanceApi.lateReceipt(ticket.value.tid, { receipt_id: rid })
    ticket.value = res.ticket
    lateReceiptId.value = ''
    notice.value = `迟到回执 ${res.receipt.rid} 已归档回查；本轮待核状态保持不变`
    await loadReceipts()
  } catch (exc) {
    setError(exc)
  } finally {
    busy.value = ''
  }
}

async function completeTicket() {
  if (!ticket.value) return
  error.value = ''
  busy.value = 'complete'
  try {
    const res = await acceptanceApi.completeRollback(ticket.value.tid, {})
    if (!res.ok) {
      error.value = res.message || '回滚单仍有待核入口'
      if (res.ticket) ticket.value = res.ticket
    } else {
      ticket.value = res.ticket || ticket.value
      notice.value = res.message || '回滚完成'
      await Promise.all([loadTickets(), loadOverview(), loadReceipts()])
    }
  } catch (exc) {
    setError(exc)
  } finally {
    busy.value = ''
  }
}

async function lookupReceipt(rid: string) {
  if (!rid) return
  error.value = ''
  try {
    const res = await acceptanceApi.getReceipt(rid)
    receiptDetail.value = res.receipt
    receiptLookupId.value = rid
  } catch (exc) {
    setError(exc)
  }
}

onMounted(() => {
  void loadOverview()
  void loadTickets()
  void loadReceipts()
})
</script>

<style scoped>
.sa-panel { display: flex; flex-direction: column; gap: 14px; margin: 18px 0; }
.sa-panel-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; flex-wrap: wrap; }
.sa-panel-head h3 { margin: 0 0 6px; font-size: 20px; }
.sa-hint { margin: 0; max-width: 860px; color: var(--muted, #50665e); font-size: 13px; line-height: 1.7; }
.sa-overview { display: flex; gap: 8px; flex-wrap: wrap; }
.sa-pill { background: #e6ede7; border: 1px solid var(--border, #cfdbd5); border-radius: 999px; padding: 4px 12px; font-size: 12px; white-space: nowrap; }
.sa-card { background: #fff; border: 1px solid var(--border, #cfdbd5); border-radius: 12px; padding: 16px; }
.sa-card h4 { margin: 0 0 12px; font-size: 16px; }
.sa-card h5 { margin: 0; font-size: 15px; display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.sa-card h6 { margin: 12px 0 8px; font-size: 13px; color: #344e40; }
.sa-form { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px 12px; align-items: end; }
.sa-form label { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--muted, #50665e); }
.sa-form input { font: inherit; border: 1px solid #9eafa4; border-radius: 6px; padding: 8px; min-width: 0; }
.sa-form-actions { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; grid-column: 1 / -1; }
.sa-candidate-meta { display: flex; gap: 14px; flex-wrap: wrap; align-items: center; margin: 12px 0; font-size: 13px; color: #344e40; }
.sa-table { margin-top: 10px; }
.sa-mono { font-family: 'IBM Plex Mono', ui-monospace, monospace; font-size: 12px; }
.sa-small { font-size: 12px; }
.sa-muted { color: var(--muted, #50665e); }
.sa-badge { display: inline-block; border-radius: 6px; padding: 2px 8px; font-size: 12px; white-space: nowrap; background: #eef2f0; color: #475569; border: 1px solid transparent; }
.sa-badge.pass { background: #e7f6ec; color: #166534; border-color: #b7e0c4; }
.sa-badge.fail { background: #fdecea; color: #b42318; border-color: #f3c2bd; }
.sa-badge.pending { background: #fff6e5; color: #9a6700; border-color: #f0d9a8; }
.sa-error { background: #fdecea; border: 1px solid #f3c2bd; color: #b42318; border-radius: 8px; padding: 10px 12px; font-size: 13px; margin: 0; }
.sa-notice { background: #e7f6ec; border: 1px solid #b7e0c4; color: #166534; border-radius: 8px; padding: 10px 12px; font-size: 13px; margin: 0; }
.sa-report { margin-top: 14px; border-top: 1px dashed var(--border, #cfdbd5); padding-top: 12px; }
.sa-report-head { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; }
.sa-report-head h4 { display: flex; align-items: center; gap: 8px; margin: 0; }
.sa-error-list { margin: 10px 0 0; padding-left: 18px; color: #b42318; font-size: 13px; line-height: 1.7; }
.sa-ticket-list { display: flex; gap: 8px; flex-wrap: wrap; margin: 12px 0; }
.sa-ticket-chip { display: flex; align-items: center; gap: 8px; border: 1px solid var(--border, #cfdbd5); background: #fafbfc; border-radius: 999px; padding: 6px 12px; cursor: pointer; font-size: 12px; }
.sa-ticket-chip.active { border-color: #175849; box-shadow: 0 0 0 2px rgba(23, 88, 73, 0.15); }
.sa-ticket-detail { border-top: 1px dashed var(--border, #cfdbd5); padding-top: 14px; }
.sa-ticket-head { display: flex; justify-content: space-between; gap: 12px; align-items: flex-start; flex-wrap: wrap; margin-bottom: 10px; }
.sa-cache-box, .sa-late-box { margin-top: 14px; background: #fafbfc; border: 1px solid var(--border, #cfdbd5); border-radius: 10px; padding: 12px; }
.sa-debug-materials { margin-top: 12px; background: #fff8f7; border: 1px solid #f3c2bd; border-radius: 10px; padding: 12px; }
.sa-debug-materials h6 { margin: 0 0 8px; color: #b42318; }
.sa-debug-materials ul { margin: 0; padding-left: 0; list-style: none; display: flex; flex-direction: column; gap: 6px; }
.sa-debug-materials li { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; font-size: 12px; }
.sa-late-row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
.sa-late-row input { flex: 1; min-width: 240px; font: inherit; border: 1px solid #9eafa4; border-radius: 6px; padding: 8px; }
.sa-late-list { margin: 10px 0 0; padding-left: 18px; font-size: 13px; }
.sa-events { margin: 10px 0 0; padding-left: 18px; font-size: 12px; line-height: 1.8; color: #344e40; max-height: 220px; overflow-y: auto; }
.sa-receipt-detail { margin: 12px 0; background: #1e293b; color: #e2e8f0; border-radius: 10px; padding: 12px; font-size: 13px; }
.sa-json { max-height: 320px; overflow: auto; font-size: 12px; line-height: 1.5; white-space: pre-wrap; word-break: break-all; margin: 8px 0 0; }
@media (max-width: 720px) {
  .sa-form { grid-template-columns: 1fr; }
  .sa-ticket-head .sa-form-actions { grid-column: auto; }
}
</style>
