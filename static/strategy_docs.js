/**
 * Strategy document library: browse, edit, validate, rescan and GitHub pull.
 * Loaded only by templates/strategy_docs.html.
 */
(function () {
  'use strict';

  const state = {
    docs: [],
    editing: null,      // slug being edited, null for a new document
    check: null,        // last GitHub check payload
    selected: new Set(),// remote paths ticked by the operator
  };

  const TIMEFRAMES = ['1m', '3m', '5m', '15m', '30m', '1h', '2h', '4h', '6h', '12h', '1d'];
  const DEFAULT_BODY = `你是一位经验丰富的加密货币短线交易员，擅长捕捉超买/超卖后的反转机会。

【当前时间】：{current_time}
【交易对】：{symbol}
【当前价格】：{current_price}
【开仓名义金额（USDT）】：{position_notional_usdt}
【账户总权益（USDT）】：{equity}
【当前持仓】：{position_info}

【最近K线】：
{klines}

【技术指标】：
- RSI(14): {rsi}
- 布林带(20,2): 上轨={bb_upper}, 中轨={bb_middle}, 下轨={bb_lower}
- 布林带位置：{bb_position}%（0=下轨, 100=上轨）
- MACD: {macd} / 信号线: {macd_signal} / 柱状: {macd_histogram}
- 成交量趋势：{volume_trend}，量比={volume_ratio}
- 上影线占比：{upper_shadow_ratio}

【任务】：判断是否开仓或平仓。

【输出格式】：只输出一个合法 JSON 对象：
{{
  "action": "long" | "short" | "close_long" | "close_short" | "hold",
  "symbol": "{symbol}",
  "confidence": 0-100,
  "reasoning": "简短中文理由",
  "tp_price": 止盈价或 null,
  "sl_price": 止损价或 null
}}`;

  // ── helpers ────────────────────────────────────────
  function esc(v) {
    return String(v == null ? '' : v)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function stateBadge(stateName) {
    const map = {
      new: ['bg-success', '新增'],
      updated: ['bg-warning text-dark', '已更新'],
      unchanged: ['bg-secondary', '未变化'],
      local_only: ['bg-info text-dark', '仅本地'],
      conflict: ['bg-danger', '有冲突'],
    };
    const [cls, label] = map[stateName] || ['bg-secondary', stateName];
    return `<span class="badge ${cls}">${label}</span>`;
  }

  function docCard(doc) {
    const symbols = (doc.symbols || []).length
      ? doc.symbols.map(s => `<span class="badge bg-info me-1 mb-1">${esc(s)}</span>`).join('')
      : '<span class="text-muted small">未固定（涨幅榜扫描）</span>';

    return `
    <div class="col-md-6 col-xl-4">
      <div class="card h-100 ${doc.enabled ? 'border-success' : 'border-secondary'}">
        <div class="card-header d-flex justify-content-between align-items-center">
          <div class="text-truncate me-2" title="${esc(doc.name)}">
            <strong>${esc(doc.name)}</strong>
            ${doc.source === 'github' ? '<i class="bi bi-github ms-1" title="来自 GitHub"></i>' : ''}
          </div>
          ${doc.id
            ? `<span class="badge ${doc.enabled ? 'bg-success' : 'bg-secondary'}">${doc.enabled ? '已启用' : '已停用'}</span>`
            : '<span class="badge bg-info text-dark">文档模板</span>'}
        </div>
        <div class="card-body">
          <div class="mb-2 small text-muted">
            <code>${esc(doc.rel_path || doc.slug + '.md')}</code>
            ${doc.orphan ? '<span class="badge bg-danger ms-1">文件丢失</span>' : ''}
          </div>
          ${doc.description ? `<p class="small mb-2">${esc(doc.description)}</p>` : ''}
          <div class="mb-2">
            <small class="text-muted">交易对：</small>
            <div class="mt-1">${symbols}</div>
          </div>
          <div class="row text-center mt-3 g-1">
            <div class="col-4">
              <small class="text-muted d-block">周期</small>
              <strong>${doc.schedule.interval_minutes}分</strong>
            </div>
            <div class="col-4">
              <small class="text-muted d-block">K线</small>
              <strong>${esc(doc.schedule.timeframe)}</strong>
            </div>
            <div class="col-4">
              <small class="text-muted d-block">引擎</small>
              <strong>${doc.engine.mode === 'rules' ? '规则' : 'AI'}</strong>
            </div>
            <div class="col-4">
              <small class="text-muted d-block">名义金额</small>
              <strong>${doc.risk.position_usdt}U</strong>
            </div>
            <div class="col-4">
              <small class="text-muted d-block">杠杆</small>
              <strong>${doc.risk.leverage}x</strong>
            </div>
            <div class="col-4">
              <small class="text-muted d-block">账户</small>
              <strong>${doc.id ? (doc.account === 'live' ? '实盘' : '模拟') : '—'}</strong>
            </div>
          </div>
          ${doc.scan.enabled ? '<div class="alert alert-info py-1 px-2 small mt-3 mb-0"><i class="bi bi-radar"></i> 涨幅榜扫描 Top ' + doc.scan.top_n + '</div>' : ''}
        </div>
        <div class="card-footer d-flex gap-2">
          <button class="btn btn-sm btn-outline-primary" onclick="openEditor('${esc(doc.slug)}')">
            <i class="bi bi-pencil"></i> 编辑
          </button>
          <button class="btn btn-sm btn-outline-secondary" onclick="viewSource('${esc(doc.slug)}')">
            <i class="bi bi-code-slash"></i> 源码
          </button>
          <button class="btn btn-sm btn-outline-danger ms-auto" onclick="deleteDoc('${esc(doc.slug)}', '${esc(doc.name)}')">
            <i class="bi bi-trash"></i>
          </button>
        </div>
      </div>
    </div>`;
  }

  function renderDocs() {
    const grid = document.getElementById('docsGrid');
    if (!state.docs.length) {
      grid.innerHTML = `
        <div class="col-12">
          <div class="card">
            <div class="card-body text-center py-5 text-muted">
              <i class="bi bi-folder2-open" style="font-size:3rem"></i>
              <p class="mt-3 mb-1">策略目录中暂无文档</p>
              <p class="small mb-3">新建一个文档，或从 GitHub 仓库拉取</p>
              <button class="btn btn-sm btn-primary" onclick="openEditor(null)">
                <i class="bi bi-plus-lg"></i> 新建文档
              </button>
            </div>
          </div>
        </div>`;
      return;
    }
    grid.innerHTML = state.docs.map(docCard).join('');
  }

  async function loadDocs() {
    try {
      state.docs = await api('GET', '/strategy-docs') || [];
    } catch (e) {
      showToast('加载策略文档失败: ' + e.message, 'error');
      state.docs = [];
    }
    renderDocs();
  }

  // ── editor modal ───────────────────────────────────
  function ensureEditor() {
    let modal = document.getElementById('docEditorModal');
    if (modal) return modal;

    const html = `
    <div class="modal fade" id="docEditorModal" tabindex="-1">
      <div class="modal-dialog modal-xl modal-dialog-scrollable">
        <div class="modal-content">
          <div class="modal-header">
            <h5 class="modal-title" id="docEditorTitle">策略文档</h5>
            <button type="button" class="btn-close" data-bs-dismiss="modal"></button>
          </div>
          <div class="modal-body">
            <div id="editorAlert" class="d-none"></div>
            <div class="row g-3">
              <div class="col-md-6">
                <label class="form-label small text-muted">策略名称</label>
                <input class="form-control" id="docName" placeholder="例如：布林带反转做空">
              </div>
              <div class="col-md-6">
                <label class="form-label small text-muted">说明</label>
                <input class="form-control" id="docDesc" placeholder="一句话描述（可选）">
              </div>

              <div class="col-12">
                <label class="form-label small text-muted">交易对（逗号分隔，留空则启用涨幅榜扫描）</label>
                <input class="form-control" id="docSymbols" placeholder="BTC-USDT-SWAP, ETH-USDT-SWAP">
              </div>

              <div class="col-md-3">
                <label class="form-label small text-muted">执行间隔（分钟）</label>
                <input type="number" class="form-control" id="docInterval" min="1" max="1440" value="15">
              </div>
              <div class="col-md-3">
                <label class="form-label small text-muted">K 线周期</label>
                <select class="form-select" id="docTimeframe">
                  ${TIMEFRAMES.map(t => `<option value="${t}">${t}</option>`).join('')}
                </select>
              </div>
              <div class="col-md-3">
                <label class="form-label small text-muted">引擎</label>
                <select class="form-select" id="docEngine">
                  <option value="ai">AI 决策</option>
                  <option value="rules">纯规则</option>
                </select>
              </div>
              <div class="col-md-3">
                <label class="form-label small text-muted">开仓名义金额 (USDT)</label>
                <input type="number" class="form-control" id="docPositionUsdt" min="1" step="1" value="100">
              </div>
              <div class="col-md-3">
                <label class="form-label small text-muted">杠杆</label>
                <input type="number" class="form-control" id="docLeverage" min="1" max="125" value="3">
              </div>
              <div class="col-md-3">
                <label class="form-label small text-muted">最低置信度</label>
                <input type="number" class="form-control" id="docMinConfidence" min="0" max="100" value="0">
              </div>
              <div class="col-md-3">
                <label class="form-label small text-muted">最大同时持仓</label>
                <input type="number" class="form-control" id="docMaxOpen" min="0" value="0">
              </div>

              <div class="col-md-4">
                <label class="form-label small text-muted">冷却时间（分钟）</label>
                <input type="number" class="form-control" id="docCooldown" min="0" value="0">
              </div>
              <div class="col-md-4">
                <label class="form-label small text-muted">日亏损上限 (%)</label>
                <input type="number" class="form-control" id="docDailyLoss" min="0" max="100" step="0.1" value="0">
              </div>
              <div class="col-md-4">
                <label class="form-label small text-muted">最低盈亏比</label>
                <input type="number" class="form-control" id="docMinRr" min="0" step="0.1" value="0">
              </div>

              <div class="col-12">
                <div class="form-check form-switch">
                  <input class="form-check-input" type="checkbox" id="docScanEnabled">
                  <label class="form-check-label small" for="docScanEnabled">启用涨幅榜扫描（忽略固定交易对）</label>
                </div>
              </div>
              <div class="col-md-3 scan-field d-none">
                <label class="form-label small text-muted">扫描数量</label>
                <input type="number" class="form-control" id="docScanTopN" min="1" max="50" value="5">
              </div>
              <div class="col-md-3 scan-field d-none">
                <label class="form-label small text-muted">最小涨幅 (%)</label>
                <input type="number" class="form-control" id="docScanMinChange" min="0" step="0.1" value="3">
              </div>
              <div class="col-md-3 scan-field d-none">
                <label class="form-label small text-muted">最小成交额 (USDT)</label>
                <input type="number" class="form-control" id="docScanMinVolume" min="0" step="100000" value="500000">
              </div>
              <div class="col-md-3 scan-field d-none">
                <label class="form-label small text-muted">排除（逗号分隔）</label>
                <input class="form-control" id="docScanExclude" placeholder="BTC-USDT-SWAP">
              </div>

              <div class="col-md-4">
                <label class="form-label small text-muted">AI Provider（留空用全局）</label>
                <input class="form-control" id="docAiProvider" placeholder="deepseek">
              </div>
              <div class="col-md-4">
                <label class="form-label small text-muted">AI Model</label>
                <input class="form-control" id="docAiModel" placeholder="deepseek-chat">
              </div>
              <div class="col-md-4">
                <label class="form-label small text-muted">AI Base URL</label>
                <input class="form-control" id="docAiBaseUrl" placeholder="https://api.deepseek.com/v1">
              </div>

              <div class="col-12">
                <div class="form-check form-switch">
                  <input class="form-check-input" type="checkbox" id="docEnabled">
                  <label class="form-check-label small" for="docEnabled">创建/保存后立即启用</label>
                </div>
              </div>

              <div class="col-12">
                <label class="form-label small text-muted d-flex justify-content-between">
                  <span>提示词正文（Markdown）</span>
                  <button class="btn btn-link btn-sm p-0" type="button" onclick="validateDoc(this)">校验文档</button>
                </label>
                <textarea class="form-control font-monospace" id="docBody" rows="16"
                          style="font-size:0.82rem"></textarea>
              </div>
            </div>
          </div>
          <div class="modal-footer">
            <span class="text-muted small me-auto" id="editorHint"></span>
            <button class="btn btn-outline-secondary" data-bs-dismiss="modal">取消</button>
            <button class="btn btn-primary" id="editorSaveBtn" onclick="saveDoc(this)">
              <i class="bi bi-check2"></i> 保存
            </button>
          </div>
        </div>
      </div>
    </div>`;
    document.body.insertAdjacentHTML('beforeend', html);
    modal = document.getElementById('docEditorModal');

    document.getElementById('docScanEnabled').addEventListener('change', toggleScanFields);
    return modal;
  }

  function toggleScanFields() {
    const on = document.getElementById('docScanEnabled').checked;
    document.querySelectorAll('.scan-field').forEach(el => {
      el.classList.toggle('d-none', !on);
    });
  }

  function fillEditor(doc) {
    document.getElementById('docEditorTitle').textContent =
      doc ? `编辑：${doc.name}` : '新建策略文档';
    document.getElementById('editorHint').textContent =
      doc ? `文件：${doc.rel_path} · sha ${doc.sha.slice(0, 8)}` : '保存后将写入 strategies/ 目录';

    document.getElementById('docName').value = doc ? doc.name : '';
    document.getElementById('docDesc').value = doc ? (doc.description || '') : '';
    document.getElementById('docSymbols').value = doc ? (doc.symbols || []).join(', ') : '';
    document.getElementById('docInterval').value = doc ? doc.schedule.interval_minutes : 15;
    document.getElementById('docTimeframe').value = doc ? doc.schedule.timeframe : '15m';
    document.getElementById('docEngine').value = doc ? doc.engine.mode : 'ai';
    document.getElementById('docPositionUsdt').value = doc ? doc.risk.position_usdt : 100;
    document.getElementById('docLeverage').value = doc ? doc.risk.leverage : 3;
    document.getElementById('docMinConfidence').value = doc ? doc.risk.min_confidence : 0;
    document.getElementById('docMaxOpen').value = doc ? doc.risk.max_open_positions : 0;
    document.getElementById('docCooldown').value = doc ? doc.risk.cooldown_minutes : 0;
    document.getElementById('docDailyLoss').value = doc ? doc.risk.daily_loss_limit_pct : 0;
    document.getElementById('docMinRr').value = doc ? doc.risk.min_rr_ratio : 0;

    document.getElementById('docScanEnabled').checked = doc ? !!doc.scan.enabled : false;
    document.getElementById('docScanTopN').value = doc ? doc.scan.top_n : 5;
    document.getElementById('docScanMinChange').value = doc ? doc.scan.min_change_pct : 3;
    document.getElementById('docScanMinVolume').value = doc ? doc.scan.min_volume_usdt : 500000;
    document.getElementById('docScanExclude').value = doc ? (doc.scan.exclude || []).join(', ') : '';

    document.getElementById('docAiProvider').value = doc ? (doc.ai.provider || '') : '';
    document.getElementById('docAiModel').value = doc ? (doc.ai.model || '') : '';
    document.getElementById('docAiBaseUrl').value = doc ? (doc.ai.base_url || '') : '';
    document.getElementById('docEnabled').checked = doc ? !!doc.enabled : false;
    document.getElementById('docBody').value = doc ? doc.body : DEFAULT_BODY;

    document.getElementById('editorAlert').classList.add('d-none');
    toggleScanFields();
  }

  function readEditor() {
    const csv = v => String(v || '').split(',').map(x => x.trim()).filter(Boolean);
    return {
      name: document.getElementById('docName').value.trim(),
      description: document.getElementById('docDesc').value.trim(),
      enabled: document.getElementById('docEnabled').checked,
      symbols: csv(document.getElementById('docSymbols').value).map(s => s.toUpperCase()),
      schedule: {
        interval_minutes: Number(document.getElementById('docInterval').value) || 15,
        timeframe: document.getElementById('docTimeframe').value,
      },
      engine: { mode: document.getElementById('docEngine').value },
      scan: {
        enabled: document.getElementById('docScanEnabled').checked,
        top_n: Number(document.getElementById('docScanTopN').value) || 5,
        min_change_pct: Number(document.getElementById('docScanMinChange').value) || 0,
        min_volume_usdt: Number(document.getElementById('docScanMinVolume').value) || 0,
        exclude: csv(document.getElementById('docScanExclude').value).map(s => s.toUpperCase()),
      },
      ai: {
        provider: document.getElementById('docAiProvider').value.trim(),
        model: document.getElementById('docAiModel').value.trim(),
        base_url: document.getElementById('docAiBaseUrl').value.trim(),
      },
      risk: {
        position_usdt: Number(document.getElementById('docPositionUsdt').value) || 100,
        leverage: Number(document.getElementById('docLeverage').value) || 3,
        min_confidence: Number(document.getElementById('docMinConfidence').value) || 0,
        max_open_positions: Number(document.getElementById('docMaxOpen').value) || 0,
        cooldown_minutes: Number(document.getElementById('docCooldown').value) || 0,
        daily_loss_limit_pct: Number(document.getElementById('docDailyLoss').value) || 0,
        min_rr_ratio: Number(document.getElementById('docMinRr').value) || 0,
      },
      body: document.getElementById('docBody').value,
    };
  }

  function openEditor(slug) {
    ensureEditor();
    let doc = null;
    if (slug) {
      doc = state.docs.find(d => d.slug === slug) || null;
      if (!doc) {
        showToast('未找到该文档，请刷新后重试', 'error');
        return;
      }
    }
    state.editing = slug || null;
    fillEditor(doc);
    bootstrap.Modal.getOrCreateInstance(document.getElementById('docEditorModal')).show();
  }

  async function checkValidity(payload) {
    // Validate by rendering locally? The server owns validation, so build the
    // YAML the same way it would and ask it to parse it.
    const body = payload.body;
    if (!body.trim()) throw new Error('提示词正文不能为空');
    if (!payload.name) throw new Error('策略名称不能为空');

    const doc = await api('POST', '/strategy-docs/validate', {
      text: buildDocText(payload),
    });
    if (!doc.ok) throw new Error((doc.errors || []).join('；') || '文档校验失败');
    return doc;
  }

  function yamlScalar(v) {
    if (typeof v === 'boolean' || typeof v === 'number') return String(v);
    const s = String(v == null ? '' : v);
    if (s === '') return '""';
    if (/^[A-Za-z0-9_.\/@-]+$/.test(s) && !/^(true|false|null|yes|no|on|off)$/i.test(s)) return s;
    return JSON.stringify(s);
  }

  function buildDocText(payload) {
    const lines = ['---'];
    lines.push('apiVersion: 1');
    lines.push(`slug: ${yamlScalar(slugifyName(payload.name))}`);
    lines.push(`name: ${yamlScalar(payload.name)}`);
    lines.push('version: 1');
    lines.push(`enabled: ${payload.enabled ? 'true' : 'false'}`);
    if (payload.description) lines.push(`description: ${yamlScalar(payload.description)}`);

    lines.push('symbols:');
    if (!payload.symbols.length) lines.push('  []');
    else payload.symbols.forEach(s => lines.push(`  - ${yamlScalar(s)}`));

    lines.push('schedule:');
    lines.push(`  interval_minutes: ${payload.schedule.interval_minutes}`);
    lines.push(`  timeframe: ${yamlScalar(payload.schedule.timeframe)}`);

    lines.push('engine:');
    lines.push(`  mode: ${yamlScalar(payload.engine.mode)}`);
    if (payload.engine.mode === 'rules') {
      lines.push('  rules:');
      lines.push('    bb_high: 80');
      lines.push('    bb_low: 20');
      lines.push('    rsi_high: 60');
      lines.push('    rsi_low: 40');
      lines.push('    close_bb_pos_long: 65');
      lines.push('    close_bb_pos_short: 35');
    }

    lines.push('scan:');
    lines.push(`  enabled: ${payload.scan.enabled ? 'true' : 'false'}`);
    lines.push(`  top_n: ${payload.scan.top_n}`);
    lines.push(`  min_change_pct: ${payload.scan.min_change_pct}`);
    lines.push(`  min_volume_usdt: ${payload.scan.min_volume_usdt}`);
    lines.push('  exclude:');
    if (!payload.scan.exclude.length) lines.push('    []');
    else payload.scan.exclude.forEach(s => lines.push(`    - ${yamlScalar(s)}`));

    lines.push('ai:');
    lines.push(`  provider: ${yamlScalar(payload.ai.provider)}`);
    lines.push(`  model: ${yamlScalar(payload.ai.model)}`);
    lines.push(`  base_url: ${yamlScalar(payload.ai.base_url)}`);

    lines.push('risk:');
    lines.push(`  position_usdt: ${payload.risk.position_usdt}`);
    lines.push(`  leverage: ${payload.risk.leverage}`);
    lines.push(`  min_confidence: ${payload.risk.min_confidence}`);
    lines.push(`  max_open_positions: ${payload.risk.max_open_positions}`);
    lines.push(`  cooldown_minutes: ${payload.risk.cooldown_minutes}`);
    lines.push(`  daily_loss_limit_pct: ${payload.risk.daily_loss_limit_pct}`);
    lines.push(`  min_rr_ratio: ${payload.risk.min_rr_ratio}`);
    lines.push('---');
    lines.push('');
    lines.push(payload.body.trim());
    return lines.join('\n');
  }

  function slugifyName(name) {
    const s = String(name || '').trim().toLowerCase()
      .replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '');
    if (s) return s.slice(0, 60);
    // Non-latin names: deterministic fallback so the same name always maps to
    // the same file, matching the backend's slugify behaviour.
    let h = 0;
    const raw = String(name || '');
    for (let i = 0; i < raw.length; i++) {
      h = (h * 31 + raw.charCodeAt(i)) >>> 0;
    }
    return 'strategy-' + h.toString(16);
  }

  async function validateDoc(btn) {
    setLoading(btn, true);
    const alertBox = document.getElementById('editorAlert');
    try {
      const payload = readEditor();
      const res = await checkValidity(payload);
      alertBox.className = 'alert alert-success';
      alertBox.textContent = `校验通过：${res.name}（${res.slug}）`;
    } catch (e) {
      alertBox.className = 'alert alert-danger';
      alertBox.textContent = e.message;
    } finally {
      alertBox.classList.remove('d-none');
      setLoading(btn, false);
    }
  }

  async function saveDoc(btn) {
    setLoading(btn, true);
    const alertBox = document.getElementById('editorAlert');
    try {
      const payload = readEditor();
      let saved;
      if (state.editing) {
        saved = await api('PUT', `/strategy-docs/${encodeURIComponent(state.editing)}`, payload);
      } else {
        saved = await api('POST', '/strategy-docs', payload);
      }
      showToast(`已保存：${saved.name}`);
      bootstrap.Modal.getInstance(document.getElementById('docEditorModal')).hide();
      await loadDocs();
    } catch (e) {
      alertBox.className = 'alert alert-danger';
      alertBox.textContent = e.message;
      alertBox.classList.remove('d-none');
      showToast('保存失败: ' + e.message, 'error');
    } finally {
      setLoading(btn, false);
    }
  }

  async function viewSource(slug) {
    try {
      const res = await api('GET', `/strategy-docs/${encodeURIComponent(slug)}/raw`);

      let modal = document.getElementById('sourceModal');
      if (!modal) {
        document.body.insertAdjacentHTML('beforeend', `
          <div class="modal fade" id="sourceModal" tabindex="-1">
            <div class="modal-dialog modal-lg modal-dialog-scrollable">
              <div class="modal-content">
                <div class="modal-header">
                  <h5 class="modal-title">文档源码</h5>
                  <button type="button" class="btn-close" data-bs-dismiss="modal"></button>
                </div>
                <div class="modal-body">
                  <div class="small text-muted mb-2" id="sourcePath"></div>
                  <pre class="log-pre" id="sourcePre" style="max-height:60vh"></pre>
                </div>
              </div>
            </div>
          </div>`);
        modal = document.getElementById('sourceModal');
      }
      document.getElementById('sourcePath').textContent = res.rel_path;
      document.getElementById('sourcePre').textContent = res.text;
      bootstrap.Modal.getOrCreateInstance(modal).show();
    } catch (e) {
      showToast('读取失败: ' + e.message, 'error');
    }
  }

  async function deleteDoc(slug, name) {
    if (!confirm(`确认删除文档 "${name}"？\n\n文件会被移动到 strategies/_archive/；如果已用该文档创建交易策略，对应策略也会一并删除。`)) return;
    try {
      await api('DELETE', `/strategy-docs/${encodeURIComponent(slug)}`);
      showToast('已删除并归档');
      await loadDocs();
    } catch (e) {
      showToast('删除失败: ' + e.message, 'error');
    }
  }

  async function rescanDocs(btn) {
    setLoading(btn, true);
    try {
      const res = await api('POST', '/strategy-docs/rescan');
      showToast(`扫描完成：已刷新 ${res.updated.length} 个已创建策略，孤儿 ${res.orphaned.length}`);
      if (res.errors && res.errors.length) {
        showToast(`有 ${res.errors.length} 个文档校验失败，已在列表中标注`, 'warning');
      }
      await loadDocs();
    } catch (e) {
      showToast('扫描失败: ' + e.message, 'error');
    } finally {
      setLoading(btn, false);
    }
  }

  // ── GitHub sync ────────────────────────────────────
  function closeGithubPanel() {
    document.getElementById('githubPanel').classList.add('d-none');
  }

  async function checkGithub(btn) {
    setLoading(btn, true);
    const panel = document.getElementById('githubPanel');
    const body = document.getElementById('githubBody');
    panel.classList.remove('d-none');
    body.innerHTML = '<div class="text-muted small"><span class="spinner-border spinner-border-sm me-2"></span>正在读取仓库目录…</div>';
    state.selected.clear();

    try {
      const res = await api('POST', '/strategy-docs/github/check');
      state.check = res;

      if (!res.ok) {
        body.innerHTML = `<div class="alert alert-danger mb-0">${esc(res.error || '检查失败')}</div>`;
        document.getElementById('applyBtn').disabled = true;
        return;
      }

      const pending = (res.files || []).filter(f => f.state === 'new');
      if (!pending.length) {
        body.innerHTML = `
          <div class="alert alert-success mb-0">
            <i class="bi bi-check2-circle"></i>
            仓库中没有可新增的文档（同名本地策略会自动跳过，不会覆盖）。
          </div>`;
        document.getElementById('applyBtn').disabled = true;
        return;
      }

      pending.forEach(f => state.selected.add(f.path));

      const rows = (res.files || []).map(f => {
        const selectable = f.state === 'new';
        return `<tr>
          <td>${selectable
            ? `<input class="form-check-input gh-select" type="checkbox" data-path="${esc(f.path)}" checked>`
            : ''}</td>
          <td><code>${esc(f.path)}</code></td>
          <td>${stateBadge(f.state)}</td>
          <td><small class="text-muted">${esc(f.name || f.slug)}</small></td>
          <td><small class="text-muted">${f.error ? esc(f.error) : ''}</small></td>
        </tr>`;
      }).join('');

      body.innerHTML = `
        <div class="mb-2 small text-muted">
          仓库 <strong>${esc(res.repo)}</strong> · 路径 <code>${esc(res.path)}</code> · 分支 <code>${esc(res.ref)}</code>
          · 共 <strong>${pending.length}</strong> 个可新增文档（同名本地文档已自动跳过）
        </div>
        <div class="table-responsive">
          <table class="table table-sm table-hover align-middle">
            <thead class="table-dark">
              <tr><th style="width:36px"></th><th>文件</th><th>状态</th><th>策略</th><th>备注</th></tr>
            </thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
        <div class="alert alert-info py-2 mb-0 small">
          <i class="bi bi-info-circle"></i>
          只新增仓库中本地没有的文档；同名本地策略会自动跳过且不会显示，也不会被覆盖。
          拉取的文档会以「停用」状态存入本地，并归属模拟盘；确认参数无误后再手动启用。
        </div>`;

      body.querySelectorAll('.gh-select').forEach(cb => {
        cb.addEventListener('change', () => {
          if (cb.checked) state.selected.add(cb.dataset.path);
          else state.selected.delete(cb.dataset.path);
          document.getElementById('applyBtn').disabled = state.selected.size === 0;
        });
      });

      document.getElementById('applyBtn').disabled = state.selected.size === 0;
    } catch (e) {
      body.innerHTML = `<div class="alert alert-danger mb-0">${esc(e.message)}</div>`;
      document.getElementById('applyBtn').disabled = true;
    } finally {
      setLoading(btn, false);
    }
  }

  async function applyGithub(btn) {
    const paths = Array.from(state.selected);
    if (!paths.length) return;
    if (!confirm(`确认拉取并新增 ${paths.length} 个策略文档？\n\n只会新增，不会覆盖本地同名策略；拉取后以停用状态存入模拟盘。`)) return;

    setLoading(btn, true);
    try {
      const res = await api('POST', '/strategy-docs/github/apply', {
        paths,
        ref: state.check ? state.check.ref : null,
      });
      const applied = res.applied || [];
      const skipped = res.skipped || [];
      const errors = res.errors || [];

      if (applied.length) showToast(`同步完成：新增 ${applied.length} 个文档`);
      if (skipped.length) showToast(`${skipped.length} 个文档因本地已存在被跳过`, 'warning');

      applied.concat(skipped).forEach(p => state.selected.delete(p));
      document.getElementById('applyBtn').disabled = state.selected.size === 0;

      if (errors.length) {
        const body = document.getElementById('githubBody');
        body.querySelectorAll('.gh-apply-errors').forEach(el => el.remove());
        const box = document.createElement('div');
        box.className = 'alert alert-danger gh-apply-errors py-2 small';
        box.innerHTML = `<strong>${errors.length} 个文档同步失败：</strong><ul class="mb-0 mt-1">` +
          errors.map(e => `<li>${esc(e)}</li>`).join('') + '</ul>';
        body.prepend(box);
        showToast('同步失败：' + errors[0], 'error');
        if (applied.length) await loadDocs();
        return;
      }

      if (res.ok) {
        if (!applied.length && skipped.length) {
          showToast('没有新增文档：本地已有同名策略，已跳过', 'warning');
        }
        closeGithubPanel();
        await loadDocs();
      } else {
        showToast('同步失败: ' + (res.error || '未知错误'), 'error');
      }
    } catch (e) {
      showToast('同步失败: ' + e.message, 'error');
    } finally {
      setLoading(btn, false);
    }
  }

  // ── expose handlers used by inline onclick ─────────
  window.openEditor = openEditor;
  window.viewSource = viewSource;
  window.deleteDoc = deleteDoc;
  window.rescanDocs = rescanDocs;
  window.checkGithub = checkGithub;
  window.applyGithub = applyGithub;
  window.closeGithubPanel = closeGithubPanel;
  window.validateDoc = validateDoc;
  window.saveDoc = saveDoc;

  document.addEventListener('DOMContentLoaded', loadDocs);
  if (document.readyState !== 'loading') loadDocs();
})();
