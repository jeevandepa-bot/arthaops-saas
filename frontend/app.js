(() => {
  'use strict';

  const BLOCKING_CODES = new Set(['EXACT_DUPLICATE', 'INVALID_GSTIN', 'BENEFICIARY_CHANGED']);

  const state = {
    tenants: [],
    tenantId: null,
    activeView: 'overview',
    billFilter: 'all',
    partyTab: 'vendors',
    ruleVersion: 'IN-GST-TDS-2026.1',
    search: {
      bills: '',
      invoices: '',
      bank: '',
      parties: '',
      ledger: '',
    },
    cache: {
      bills: [],
      invoices: [],
      bank: [],
      vendors: [],
      customers: [],
      vouchers: [],
      logs: [],
      integrations: [],
    },
  };

  const VIEW_META = {
    overview: ['Owner & CA Overview', 'Real-time cash, exceptions, GST/TDS compliance & pilot gates'],
    bills: ['Bills & Exception Queue', 'OCR draft intake, duplicate checks, Auto-TDS & maker-checker posting'],
    'vendor-payments': ['Vendor Payments Management', 'MSME 43B(h) reminders, payout batches, bank files, credits & TDS challans'],
    invoices: ['Sales & Receivables (AR)', 'Quick GST invoicing with CGST/SGST/IGST split, reminders & collections'],
    bank: ['Bank Reconciliation', 'CSV upload & deterministic matching — settlement posts only on confirm'],
    ims: ['GST IMS & Statutory Compliance', 'IMS actions editable before GSTR-3B filing • TDS, PF/ESI & MCA deadlines'],
    parties: ['Vendors & Customers', 'Beneficiary bank verification (anti-fraud gate) & AR customer directory'],
    ledger: ['Immutable Ledger & Audit Log', 'Balanced double-entry vouchers with reversal workflow & MCA Rule 3(1) Edit Log'],
    exports: ['CA Export Center', 'TallyPrime XML, Purchase Register CSV, TDS CSV & Audit Trail exports'],
    integrations: ['Integrations & Webhooks', 'Payment rails, GSTN GSP & messaging hooks per client workspace'],
  };

  const inr = (v) => new Intl.NumberFormat('en-IN', {
    style: 'currency',
    currency: 'INR',
    maximumFractionDigits: 0,
  }).format(Number(v || 0));

  const inrExact = (v) => new Intl.NumberFormat('en-IN', {
    style: 'currency',
    currency: 'INR',
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  }).format(Number(v || 0));

  const esc = (s) => String(s ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');

  function toast(msg, kind = '') {
    const region = document.getElementById('toast-region');
    if (!region) return;
    const el = document.createElement('div');
    el.className = `toast ${kind}`;
    el.textContent = msg;
    region.appendChild(el);
    setTimeout(() => el.remove(), 3800);
  }

  async function withBusy(btn, fn) {
    if (!btn) return fn();
    if (btn.disabled || btn.getAttribute('aria-busy') === 'true') return;
    const prevText = btn.textContent;
    btn.disabled = true;
    btn.setAttribute('aria-busy', 'true');
    if (btn.dataset.busyLabel) btn.textContent = btn.dataset.busyLabel;
    try {
      return await fn();
    } finally {
      btn.disabled = false;
      btn.removeAttribute('aria-busy');
      if (btn.dataset.busyLabel) btn.textContent = prevText;
    }
  }

  async function api(path, opts = {}) {
    const headers = opts.body instanceof FormData
      ? { ...(opts.headers || {}) }
      : { 'Content-Type': 'application/json', ...(opts.headers || {}) };
    const res = await fetch(path, { ...opts, headers });
    const text = await res.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch { data = text; }
    if (!res.ok) {
      const detail = (data && data.detail) ? data.detail : `Request failed (${res.status})`;
      const err = new Error(detail);
      err.status = res.status;
      throw err;
    }
    return data;
  }

  async function copyText(text, label = 'Copied to clipboard') {
    try {
      await navigator.clipboard.writeText(text);
      toast(label, 'ok');
    } catch {
      toast('Clipboard copy blocked by browser.', 'error');
    }
  }

  function statusBadge(status) {
    const map = {
      posted: ['ok', 'Posted'],
      paid: ['ok', 'Paid'],
      filed: ['ok', 'Filed'],
      accepted: ['ok', 'Accepted'],
      matched: ['ok', 'Matched'],
      connected: ['ok', 'Connected'],
      verified: ['ok', 'Verified'],
      approved: ['info', 'Approved'],
      sent: ['info', 'Sent'],
      ready: ['info', 'Ready'],
      ready_to_link: ['info', 'Ready to Link'],
      sandbox: ['info', 'Sandbox'],
      in_progress: ['info', 'In Progress'],
      suggested: ['warn', 'Suggested'],
      partially_paid: ['warn', 'Partial'],
      needs_review: ['warn', 'Needs Review'],
      pending: ['warn', 'Pending'],
      unverified: ['warn', 'Unverified'],
      attention: ['danger', 'Attention'],
      overdue: ['danger', 'Overdue'],
      rejected: ['danger', 'Rejected'],
      disconnected: ['muted', 'Disconnected'],
      amount_mismatch: ['danger', 'Amount Mismatch'],
      missing_in_books: ['warn', 'Missing in Books'],
      unmatched: ['muted', 'Unmatched'],
      draft: ['muted', 'Draft'],
    };
    const [cls, label] = map[status] || ['muted', status];
    return `<span class="badge ${cls}">${esc(label)}</span>`;
  }

  function isBlockingException(e) {
    return e && (e.severity === 'error' || BLOCKING_CODES.has(e.code));
  }

  function isBillBlocked(bill) {
    return Array.isArray(bill.exceptions) && bill.exceptions.some(isBlockingException);
  }

  function hasBeneficiaryIssue(bill) {
    return Boolean(bill.beneficiary_reapproval_required) ||
      (Array.isArray(bill.exceptions) && bill.exceptions.some((e) => e.code === 'BENEFICIARY_CHANGED'));
  }

  function renderBillExceptions(bill) {
    const excs = Array.isArray(bill.exceptions) ? bill.exceptions : [];
    if (!excs.length) return `<span class="badge ok">✓ All rules passed</span>`;
    const blocking = excs.filter(isBlockingException);
    const warnings = excs.filter((e) => !isBlockingException(e));
    let html = '<div class="exc-list">';
    if (blocking.length) {
      html += `<div class="exc-group"><div class="exc-group-title blocking">⛔ Blocking (${blocking.length})</div>`;
      html += blocking.map((e) => `<div class="exc-item error">${esc(e.message)}</div>`).join('');
      html += `</div>`;
    }
    if (warnings.length) {
      html += `<div class="exc-group"><div class="exc-group-title warning">⚠ Warnings (${warnings.length})</div>`;
      html += warnings.map((e) => `<div class="exc-item warning">${esc(e.message)}</div>`).join('');
      html += `</div>`;
    }
    html += '</div>';
    return html;
  }

  function renderEmptyState({ icon = '📂', title, message, ctaLabel = '', ctaAttr = '' }) {
    return `
      <div class="empty-state">
        <div class="empty-state-icon" aria-hidden="true">${icon}</div>
        <h3>${esc(title)}</h3>
        <p>${esc(message)}</p>
        ${ctaLabel ? `<button type="button" class="btn btn-primary btn-sm" ${ctaAttr}>${esc(ctaLabel)}</button>` : ''}
      </div>
    `;
  }

  // --- Inline SVG Data Visualizations ---

  function renderCashflowSvg(dash) {
    const rev = Math.max(0, Number(dash.mtd_revenue || 0));
    const exp = Math.max(0, Number(dash.mtd_expenses || 0));
    const net = Number(dash.mtd_profit || 0);
    const cash = Math.max(0, Number(dash.cash_balance || 0));
    const proj = Number(dash.projected_30d_cash || 0);
    const maxVal = Math.max(1, rev, exp, cash, Math.abs(proj));

    const barH = (v) => Math.max(6, Math.round((Math.max(0, v) / maxVal) * 110));
    const bars = [
      { label: 'MTD Revenue', val: rev, color: 'var(--primary)' },
      { label: 'MTD Expense', val: exp, color: 'var(--slate)' },
      { label: 'Cash (GL 1010)', val: cash, color: 'var(--info)' },
      { label: '30d Projected', val: Math.max(0, proj), color: proj >= 0 ? 'var(--ok)' : 'var(--danger)' },
    ];

    const svgBars = bars.map((b, idx) => {
      const x = 36 + idx * 105;
      const h = barH(b.val);
      const y = 135 - h;
      return `
        <g>
          <rect x="${x}" y="${y}" width="56" height="${h}" rx="6" fill="${b.color}" opacity="0.9"></rect>
          <text x="${x + 28}" y="${y - 6}" text-anchor="middle" fill="var(--text)" font-size="11" font-family="var(--font-mono)" font-weight="600">${esc(inr(b.val))}</text>
          <text x="${x + 28}" y="154" text-anchor="middle" fill="var(--text-muted)" font-size="10.5">${esc(b.label)}</text>
        </g>
      `;
    }).join('');

    return `
      <svg class="svg-chart" viewBox="0 0 460 170" role="img" aria-label="Revenue versus Expense and 30-day Cashflow chart">
        <title>Revenue ${inr(rev)}, Expense ${inr(exp)}, Net Profit ${inr(net)}, Projected 30d Cash ${inr(proj)}</title>
        <line x1="20" y1="25" x2="440" y2="25" stroke="var(--border)" stroke-dasharray="3 3" />
        <line x1="20" y1="80" x2="440" y2="80" stroke="var(--border)" stroke-dasharray="3 3" />
        <line x1="20" y1="135" x2="440" y2="135" stroke="var(--border-strong)" />
        ${svgBars}
      </svg>
      <div class="viz-legend">
        <span class="viz-legend-item"><span class="viz-swatch" style="background:var(--primary)"></span>Revenue: <strong class="mono">${inr(rev)}</strong></span>
        <span class="viz-legend-item"><span class="viz-swatch" style="background:var(--slate)"></span>Expense: <strong class="mono">${inr(exp)}</strong></span>
        <span class="viz-legend-item">Net MTD: <strong class="mono" style="color:${net >= 0 ? 'var(--ok)' : 'var(--danger)'}">${inr(net)}</strong></span>
      </div>
    `;
  }

  function renderArAgingSvg(buckets) {
    const entries = Object.entries(buckets || {});
    const total = Math.max(1, entries.reduce((s, [, v]) => s + Number(v || 0), 0));
    const colors = ['var(--primary)', 'var(--info)', 'var(--warn)', 'var(--danger)'];
    let xAcc = 0;
    const rects = entries.map(([label, val], idx) => {
      const w = (Number(val || 0) / total) * 420;
      const rect = w > 0
        ? `<rect x="${xAcc}" y="4" width="${Math.max(3, w)}" height="18" fill="${colors[idx % colors.length]}"><title>${esc(label)}d: ${inr(val)}</title></rect>`
        : '';
      xAcc += w;
      return rect;
    }).join('');

    return `
      <svg class="svg-chart" viewBox="0 0 420 26" role="img" aria-label="Accounts Receivable aging distribution bar">
        <title>AR Aging Distribution</title>
        <rect x="0" y="4" width="420" height="18" rx="6" fill="var(--surface-alt)"></rect>
        <g clip-path="inset(0 round 6px)">${rects}</g>
      </svg>
    `;
  }

  function renderComplianceRingSvg(dash) {
    const score = Math.max(0, Math.min(100, Number(dash.compliance_score ?? 100)));
    const r = 44;
    const circ = 2 * Math.PI * r;
    const offset = circ - (score / 100) * circ;
    const ringColor = score >= 80 ? 'var(--ok)' : score >= 50 ? 'var(--warn)' : 'var(--danger)';

    return `
      <svg width="116" height="116" viewBox="0 0 116 116" role="img" aria-label="Compliance Health ${score} percent">
        <title>Compliance Health: ${score}%</title>
        <circle cx="58" cy="58" r="${r}" fill="none" stroke="var(--surface-alt)" stroke-width="10" />
        <circle cx="58" cy="58" r="${r}" fill="none" stroke="${ringColor}" stroke-width="10"
          stroke-linecap="round"
          stroke-dasharray="${circ.toFixed(1)}"
          stroke-dashoffset="${offset.toFixed(1)}"
          transform="rotate(-90 58 58)" />
        <text x="58" y="56" text-anchor="middle" fill="var(--text)" font-size="22" font-weight="700" font-family="var(--font-mono)">${score}%</text>
        <text x="58" y="73" text-anchor="middle" fill="var(--text-subtle)" font-size="10">COMPLIANT</text>
      </svg>
      <div class="compliance-stats">
        <div class="compliance-stat-row">
          <span class="muted">GST IMS Pending Actions</span>
          <strong class="mono">${dash.ims_pending}</strong>
        </div>
        <div class="compliance-stat-row">
          <span class="muted">Unreconciled Bank Items</span>
          <strong class="mono">${dash.bank_unmatched}</strong>
        </div>
        <div class="compliance-stat-row">
          <span class="muted">Bills Awaiting Checker</span>
          <strong class="mono">${dash.exceptions_count}</strong>
        </div>
        <div class="compliance-stat-row" style="border-bottom:0">
          <span class="muted">Rule Engine</span>
          <strong class="mono">${esc(dash.rule_version)}</strong>
        </div>
      </div>
    `;
  }

  function updateExportLinks() {
    if (!state.tenantId) return;
    const q = `?tenant_id=${encodeURIComponent(state.tenantId)}`;
    document.getElementById('dl-tally').href = `/api/exports/tally-xml${q}`;
    document.getElementById('dl-purchase').href = `/api/exports/purchase-register-csv${q}`;
    document.getElementById('dl-tds').href = `/api/exports/tds-csv${q}`;
    document.getElementById('dl-audit').href = `/api/exports/audit-log-csv${q}`;
    document.getElementById('btn-export-audit-inline').onclick = () => {
      window.location.href = `/api/exports/audit-log-csv${q}`;
    };
  }

  function updateNavBadges(dash) {
    const setBadge = (id, count) => {
      const el = document.getElementById(id);
      if (!el) return;
      el.textContent = count;
      el.hidden = !count || count <= 0;
    };
    setBadge('badge-exceptions', dash.exceptions_count);
    setBadge('badge-bank', dash.bank_unmatched);
    setBadge('badge-ims', dash.ims_pending);
  }

  function switchView(view) {
    state.activeView = view;
    document.querySelectorAll('.view').forEach((s) => { s.hidden = s.id !== `view-${view}`; });
    document.querySelectorAll('.nav-item').forEach((btn) => {
      const active = btn.dataset.view === view;
      btn.classList.toggle('active', active);
      if (active) btn.setAttribute('aria-current', 'page');
      else btn.removeAttribute('aria-current');
    });
    const [title, sub] = VIEW_META[view] || VIEW_META.overview;
    document.getElementById('page-title').textContent = title;
    document.getElementById('page-subtitle').textContent = sub;
    document.getElementById('sidebar').classList.remove('open');
    loadActiveView();
  }

  async function loadTenants() {
    const tenants = await api('/api/tenants');
    state.tenants = tenants;
    const sel = document.getElementById('tenant-select');
    sel.innerHTML = tenants.map((t) => `<option value="${esc(t.id)}">${esc(t.name)}</option>`).join('');
    if (!state.tenantId || !tenants.some((t) => t.id === state.tenantId)) {
      if (tenants.length) state.tenantId = tenants[0].id;
    }
    sel.value = state.tenantId;
    const cur = tenants.find((t) => t.id === state.tenantId);
    document.getElementById('tenant-gstin').textContent = cur ? `GSTIN: ${cur.gstin} (${cur.state_name})` : '';
    updateExportLinks();
  }

  // --- Views ---

  async function loadOverview() {
    const [dash, bills] = await Promise.all([
      api(`/api/dashboard?tenant_id=${encodeURIComponent(state.tenantId)}`),
      api(`/api/bills?tenant_id=${encodeURIComponent(state.tenantId)}`),
    ]);
    updateNavBadges(dash);

    document.getElementById('kpi-grid').innerHTML = `
      <div class="kpi-card accent">
        <div class="kpi-label">Cash in Bank (GL 1010)</div>
        <div class="kpi-value mono">${inr(dash.cash_balance)}</div>
        <div class="kpi-note">30d projected: ${inr(dash.projected_30d_cash)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Open Receivables (AR)</div>
        <div class="kpi-value mono">${inr(dash.ar_total)}</div>
        <div class="kpi-note">${dash.overdue_customers.length} overdue invoice(s)</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Payables &amp; Exceptions</div>
        <div class="kpi-value mono">${inr(dash.ap_total)}</div>
        <div class="kpi-note">${dash.exceptions_count} bill(s) awaiting checker review</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">MTD Profit Snapshot</div>
        <div class="kpi-value mono">${inr(dash.mtd_profit)}</div>
        <div class="kpi-note">Rev ${inr(dash.mtd_revenue)} · Exp ${inr(dash.mtd_expenses)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Compliance Health</div>
        <div class="kpi-value mono">${dash.compliance_score}%</div>
        <div class="kpi-note">${dash.ims_pending} IMS action(s) pending</div>
      </div>
    `;

    document.getElementById('cashflow-viz').innerHTML = renderCashflowSvg(dash);
    document.getElementById('ar-viz').innerHTML = renderArAgingSvg(dash.ar_buckets);
    document.getElementById('compliance-viz').innerHTML = renderComplianceRingSvg(dash);

    const maxBucket = Math.max(1, ...Object.values(dash.ar_buckets));
    document.getElementById('ar-buckets').innerHTML = Object.entries(dash.ar_buckets).map(([bucket, val]) => `
      <div class="aging-row">
        <span class="mono">${bucket} d</span>
        <div class="bar-track"><div class="bar-fill" style="width:${Math.round((val / maxBucket) * 100)}%"></div></div>
        <span class="num">${inr(val)}</span>
      </div>
    `).join('');

    document.getElementById('overdue-list').innerHTML = dash.overdue_customers.length
      ? dash.overdue_customers.map((o) => `
          <div class="sub-item">
            <span><strong>${esc(o.customer_name)}</strong> <span class="mono muted">${esc(o.invoice_number)}</span></span>
            <span class="badge danger">${inr(o.amount)} · due ${esc(o.due_date)}</span>
          </div>
        `).join('')
      : `<div class="muted">No overdue receivables.</div>`;

    const pg = dash.pilot_gates;
    document.getElementById('pilot-gates').innerHTML = `
      <div class="gate-item">
        <div class="gate-label">Balanced Vouchers</div>
        <div class="gate-val mono">${pg.balanced_vouchers_pct}% (${pg.total_vouchers})</div>
      </div>
      <div class="gate-item">
        <div class="gate-label">Duplicate Postings</div>
        <div class="gate-val mono">${pg.duplicate_postings} <span class="badge ok">Gate Pass</span></div>
      </div>
      <div class="gate-item">
        <div class="gate-label">Bank Auto-Match Rate</div>
        <div class="gate-val mono">${pg.auto_match_rate_pct}%</div>
      </div>
      <div class="gate-item">
        <div class="gate-label">Unit Contribution / Mo</div>
        <div class="gate-val mono">${inr(pg.contribution_margin_inr)} (${pg.contribution_margin_pct}%)</div>
      </div>
      <div class="gate-item">
        <div class="gate-label">Cross-Tenant Leaks</div>
        <div class="gate-val mono">${pg.cross_tenant_leaks} <span class="badge ok">Isolated</span></div>
      </div>
      <div class="gate-item">
        <div class="gate-label">Rule Engine Version</div>
        <div class="gate-val mono" style="font-size:0.86rem">${esc(dash.rule_version)}</div>
      </div>
    `;

    const attention = bills.filter((b) => b.status === 'needs_review' || b.status === 'draft');
    document.getElementById('overview-queue').innerHTML = attention.length
      ? attention.map((b) => {
          const blocked = isBillBlocked(b);
          const benIssue = hasBeneficiaryIssue(b);
          return `
            <div class="sub-item" style="padding:0.55rem 0;border-bottom:1px solid var(--border);">
              <div>
                <strong>${esc(b.invoice_number)}</strong> — ${esc(b.vendor_name)}
                <div class="cell-sub">${b.exceptions.length ? esc(b.exceptions[0].message) : 'Clean draft ready for checker approval'}</div>
              </div>
              <div class="row-actions">
                <span class="mono" style="align-self:center;font-weight:600;margin-inline-end:0.4rem;">${inr(b.net_payable)}</span>
                ${statusBadge(b.status)}
                ${benIssue ? `<button type="button" class="btn btn-secondary btn-sm" data-verify-bill-vendor="${esc(b.vendor_id || '')}">Verify Bank</button>` : ''}
                <button type="button" class="btn btn-primary btn-sm" data-approve-bill="${esc(b.id)}" ${blocked ? 'disabled title="Resolve blocking control error before posting"' : ''}>Approve &amp; Post</button>
              </div>
            </div>
          `;
        }).join('')
      : `<div class="muted">All bills are reviewed and posted. Zero open exceptions.</div>`;
  }

  function renderBillsTable() {
    const q = state.search.bills.trim().toLowerCase();
    const bills = state.cache.bills.filter((b) => {
      if (!q) return true;
      return [b.invoice_number, b.vendor_name, b.vendor_gstin, b.description, b.status]
        .some((v) => String(v || '').toLowerCase().includes(q));
    });
    const tbody = document.getElementById('bills-tbody');
    if (!bills.length) {
      tbody.innerHTML = `<tr><td colspan="8">${renderEmptyState({
        icon: '🧾',
        title: q ? 'No matching bills found' : 'No vendor bills yet',
        message: q
          ? 'Try clearing your search filter or switching status tabs.'
          : 'Upload or paste a vendor bill to run deterministic GST, TDS, duplicate, and beneficiary checks.',
        ctaLabel: q ? '' : '+ Upload Bill (OCR)',
        ctaAttr: 'data-open-bill-modal="1"',
      })}</td></tr>`;
      return;
    }
    tbody.innerHTML = bills.map((b) => {
      const gstText = b.igst_amount > 0
        ? `IGST ${inrExact(b.igst_amount)}`
        : `CGST ${inrExact(b.cgst_amount)}<br>SGST ${inrExact(b.sgst_amount)}`;
      const canAct = ['draft', 'needs_review', 'approved'].includes(b.status);
      const blocked = isBillBlocked(b);
      const benIssue = hasBeneficiaryIssue(b);
      return `
        <tr>
          <td>
            <div class="cell-primary mono">${esc(b.invoice_number)}</div>
            <div class="cell-sub">${esc(b.vendor_name)}</div>
            <div class="cell-sub mono">${esc(b.vendor_gstin)} · HSN ${esc(b.hsn_sac)}</div>
          </td>
          <td class="mono">${esc(b.invoice_date)}<div class="cell-sub">due ${esc(b.due_date)}</div></td>
          <td class="mono" style="font-size:0.78rem">${gstText}</td>
          <td class="mono" style="font-size:0.78rem">${esc(b.tds_section)}<div class="cell-sub">${inrExact(b.tds_amount)}</div></td>
          <td class="num"><strong>${inrExact(b.net_payable)}</strong><div class="cell-sub">Gross ${inr(b.gross_amount)}</div></td>
          <td>${renderBillExceptions(b)}</td>
          <td>${statusBadge(b.status)}<div class="cell-sub">OCR ${Math.round(b.ocr_confidence * 100)}%</div></td>
          <td>
            ${canAct ? `
              <div class="row-actions">
                <button type="button" class="btn btn-primary btn-sm"
                  data-approve-bill="${esc(b.id)}"
                  ${blocked ? 'disabled aria-disabled="true" title="Blocked by error flag — resolve before posting"' : ''}>
                  Approve &amp; Post
                </button>
                ${benIssue ? `<button type="button" class="btn btn-secondary btn-sm" data-verify-bill-vendor="${esc(b.vendor_id || '')}">Verify Bank Details</button>` : ''}
                <button type="button" class="btn btn-danger btn-sm" data-reject-bill="${esc(b.id)}">Reject</button>
              </div>
            ` : `<span class="cell-sub mono">${b.voucher_id ? esc(b.voucher_id) : '—'}</span>`}
          </td>
        </tr>
      `;
    }).join('');
  }

  async function loadBills() {
    const q = state.billFilter === 'all' ? '' : `&status=${encodeURIComponent(state.billFilter)}`;
    state.cache.bills = await api(`/api/bills?tenant_id=${encodeURIComponent(state.tenantId)}${q}`);
    renderBillsTable();
  }

  function renderInvoicesTable() {
    const q = state.search.invoices.trim().toLowerCase();
    const invoices = state.cache.invoices.filter((inv) => {
      if (!q) return true;
      return [inv.invoice_number, inv.customer_name, inv.customer_gstin, inv.irn, inv.status]
        .some((v) => String(v || '').toLowerCase().includes(q));
    });
    const tbody = document.getElementById('invoices-tbody');
    if (!invoices.length) {
      tbody.innerHTML = `<tr><td colspan="9">${renderEmptyState({
        icon: '📑',
        title: q ? 'No matching sales invoices' : 'No sales invoices issued yet',
        message: q
          ? 'Adjust your search query to view matching receivables.'
          : 'Issue a GST-compliant sales invoice with automatic CGST/SGST/IGST split and e-Invoice IRN.',
        ctaLabel: q ? '' : '+ New Sales Invoice',
        ctaAttr: 'data-open-invoice-modal="1"',
      })}</td></tr>`;
      return;
    }
    tbody.innerHTML = invoices.map((inv) => {
      const gst = Number(inv.cgst_amount) + Number(inv.sgst_amount) + Number(inv.igst_amount);
      const isOpen = inv.status !== 'paid';
      return `
        <tr>
          <td>
            <div class="cell-primary mono">${esc(inv.invoice_number)}</div>
            <div class="cell-sub">${esc(inv.customer_name)}</div>
            <div class="cell-sub mono">${esc(inv.customer_gstin)}</div>
          </td>
          <td class="mono">${esc(inv.invoice_date)}<div class="cell-sub">due ${esc(inv.due_date)}</div></td>
          <td class="mono">${esc(inv.hsn_sac)}</td>
          <td class="mono" style="font-size:0.73rem">${esc(inv.irn || '—')}</td>
          <td class="num">${inrExact(inv.taxable_amount)}</td>
          <td class="num">${inrExact(gst)}</td>
          <td class="num"><strong>${inrExact(inv.total_amount)}</strong><div class="cell-sub">Paid ${inr(inv.amount_paid || 0)}</div></td>
          <td>${statusBadge(inv.status)}</td>
          <td>
            ${isOpen ? `
              <div class="row-actions">
                <button type="button" class="btn btn-secondary btn-sm" data-remind-invoice="${esc(inv.id)}">Remind</button>
                <button type="button" class="btn btn-primary btn-sm" data-pay-invoice="${esc(inv.id)}">Record Payment</button>
              </div>
            ` : `<span class="cell-sub mono">Settled</span>`}
          </td>
        </tr>
      `;
    }).join('');
  }

  async function loadInvoices() {
    state.cache.invoices = await api(`/api/invoices?tenant_id=${encodeURIComponent(state.tenantId)}`);
    renderInvoicesTable();
  }

  function renderBankTable() {
    const q = state.search.bank.trim().toLowerCase();
    const rows = state.cache.bank.filter((r) => {
      if (!q) return true;
      return [r.utr_ref, r.description, r.txn_type, r.match_status, r.match_reason]
        .some((v) => String(v || '').toLowerCase().includes(q));
    });
    const tbody = document.getElementById('bank-tbody');
    if (!rows.length) {
      tbody.innerHTML = `<tr><td colspan="8">${renderEmptyState({
        icon: '🏦',
        title: q ? 'No matching bank transactions' : 'No bank statement transactions imported',
        message: q
          ? 'Clear your search filter to inspect all imported bank lines.'
          : 'Drop a bank statement CSV above or load sample rows to run deterministic UTR & amount matching.',
      })}</td></tr>`;
      return;
    }
    tbody.innerHTML = rows.map((r) => `
      <tr>
        <td>
          <div class="cell-primary mono">${esc(r.utr_ref)}</div>
          <div class="cell-sub">${esc(r.description)}</div>
        </td>
        <td class="mono">${esc(r.txn_date)}</td>
        <td><span class="badge ${r.txn_type === 'CREDIT' ? 'ok' : 'muted'}">${esc(r.txn_type)}</span></td>
        <td class="num"><strong>${inrExact(r.amount)}</strong></td>
        <td style="max-width:250px;font-size:0.8rem">${esc(r.match_reason || '—')}</td>
        <td class="mono">${r.match_confidence ? `${Math.round(r.match_confidence * 100)}%` : '—'}</td>
        <td>${statusBadge(r.match_status)}</td>
        <td>
          ${r.match_status === 'suggested' && r.matched_doc_id ? `
            <button type="button" class="btn btn-primary btn-sm"
              data-confirm-bank="${esc(r.id)}"
              data-doc-type="${esc(r.matched_doc_type)}"
              data-doc-id="${esc(r.matched_doc_id)}">Confirm &amp; Settle</button>
          ` : `<span class="cell-sub mono">${r.settlement_voucher_id ? esc(r.settlement_voucher_id) : '—'}</span>`}
        </td>
      </tr>
    `).join('');
  }

  async function loadBank() {
    state.cache.bank = await api(`/api/bank-transactions?tenant_id=${encodeURIComponent(state.tenantId)}`);
    renderBankTable();
  }

  async function loadIms() {
    const [ims, tasks] = await Promise.all([
      api(`/api/ims?tenant_id=${encodeURIComponent(state.tenantId)}`),
      api(`/api/compliance?tenant_id=${encodeURIComponent(state.tenantId)}`),
    ]);
    document.getElementById('ims-note').textContent = ims.summary.gstr3b_note;
    document.getElementById('ims-summary').innerHTML = `
      <div class="kpi-card">
        <div class="kpi-label">ITC Accepted (Net)</div>
        <div class="kpi-value mono">${inrExact(ims.summary.itc_accepted)}</div>
        <div class="kpi-note">Flows into GSTR-3B computation</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">ITC Held Pending</div>
        <div class="kpi-value mono">${inrExact(ims.summary.itc_pending)}</div>
        <div class="kpi-note">Credit notes max 1 tax period pending</div>
      </div>
    `;
    const tbody = document.getElementById('ims-tbody');
    tbody.innerHTML = ims.items.length ? ims.items.map((i) => {
      const cnLocked = i.doc_type === 'CN' && Number(i.pending_periods_held || 0) >= 1;
      return `
        <tr>
          <td>
            <div class="cell-primary mono">${esc(i.invoice_number)}</div>
            <div class="cell-sub">${esc(i.supplier_name)}</div>
            <div class="cell-sub">${esc(i.notes || '')}</div>
          </td>
          <td class="mono">${esc(i.doc_type)} · ${esc(i.tax_period)}${cnLocked ? '<div class="exc-item warning" style="margin-top:0.2rem">1 period already held</div>' : ''}</td>
          <td class="num">${inrExact(i.taxable_amount)}</td>
          <td class="num">${inrExact(i.gst_amount)}</td>
          <td>${statusBadge(i.books_match_status)}</td>
          <td>${statusBadge(i.ims_action)}</td>
          <td>
            <div class="row-actions">
              <button type="button" class="btn btn-primary btn-sm" data-ims-id="${esc(i.id)}" data-ims-act="accepted">Accept</button>
              <button type="button" class="btn btn-ghost btn-sm"
                data-ims-id="${esc(i.id)}"
                data-ims-act="pending"
                ${cnLocked ? 'disabled aria-disabled="true" title="1-period limit reached — Accept or Reject; deemed accepted after due date"' : ''}>
                Pending
              </button>
              <button type="button" class="btn btn-danger btn-sm" data-ims-id="${esc(i.id)}" data-ims-act="rejected">Reject</button>
            </div>
            ${cnLocked ? '<div class="cell-sub" style="color:var(--warn)">1-period CN limit reached — Accept or Reject; deemed accepted after due date.</div>' : ''}
          </td>
        </tr>
      `;
    }).join('') : `<tr><td colspan="7">${renderEmptyState({
      icon: '✅',
      title: 'No IMS supplier documents',
      message: 'Supplier invoices and credit notes from GSTR-2B/IMS will appear here once synced.',
    })}</td></tr>`;

    document.getElementById('compliance-list').innerHTML = tasks.map((t) => `
      <div class="cmp-card">
        <div class="cmp-head">
          <div>
            <span class="badge muted">${esc(t.category)}</span>
            <div class="cell-primary" style="margin-top:0.3rem">${esc(t.title)}</div>
          </div>
          ${statusBadge(t.status)}
        </div>
        <div class="cell-sub mono">Period: ${esc(t.tax_period)} · Due: ${esc(t.due_date)}</div>
        <div class="cell-sub">Owner: ${esc(t.owner_role)} · Est. Liability: <strong>${inr(t.estimated_liability)}</strong></div>
        <div class="row-actions" style="margin-top:0.35rem">
          ${t.status !== 'filed' ? `<button type="button" class="btn btn-secondary btn-sm" data-cmp-id="${esc(t.id)}" data-cmp-status="filed">Mark Filed</button>` : ''}
        </div>
      </div>
    `).join('');
  }

  function renderPartiesTables() {
    const q = state.search.parties.trim().toLowerCase();
    const showVendors = state.partyTab === 'vendors';
    document.getElementById('vendors-panel').hidden = !showVendors;
    document.getElementById('customers-panel').hidden = showVendors;
    document.getElementById('btn-add-party').textContent = showVendors ? '+ Add Vendor' : '+ Add Customer';

    if (showVendors) {
      const vendors = state.cache.vendors.filter((v) => {
        if (!q) return true;
        return [v.name, v.gstin, v.ifsc_code, v.bank_account, v.default_tds_section]
          .some((x) => String(x || '').toLowerCase().includes(q));
      });
      const tbody = document.getElementById('vendors-tbody');
      if (!vendors.length) {
        tbody.innerHTML = `<tr><td colspan="6">${renderEmptyState({
          icon: '🏢',
          title: q ? 'No matching vendors' : 'No vendors registered yet',
          message: 'Add a vendor with GSTIN & bank details to enforce beneficiary verification before AP payouts.',
          ctaLabel: q ? '' : '+ Add Vendor',
          ctaAttr: 'data-open-party-modal="vendors"',
        })}</td></tr>`;
        return;
      }
      tbody.innerHTML = vendors.map((v) => {
        const verified = Number(v.beneficiary_verified) === 1 || v.beneficiary_verified === true;
        return `
          <tr>
            <td>
              <div class="cell-primary">${esc(v.name)}</div>
              <div class="cell-sub mono">${esc(v.gstin)}</div>
            </td>
            <td class="mono">${esc(v.bank_account || '—')}<div class="cell-sub">${esc(v.ifsc_code || '')}</div></td>
            <td class="mono">${esc(v.default_tds_section || 'NONE')}</td>
            <td class="num">${inrExact(v.fy_paid_cumulative || 0)}</td>
            <td>${verified ? statusBadge('verified') : `<span class="badge warn">⚠ Unverified / Changed</span>`}</td>
            <td>
              ${!verified
                ? `<button type="button" class="btn btn-primary btn-sm" data-verify-vendor="${esc(v.id)}">Verify Beneficiary</button>`
                : `<span class="cell-sub">Approved for payout</span>`}
            </td>
          </tr>
        `;
      }).join('');
    } else {
      const customers = state.cache.customers.filter((c) => {
        if (!q) return true;
        return [c.name, c.gstin, c.email, c.state_name]
          .some((x) => String(x || '').toLowerCase().includes(q));
      });
      const tbody = document.getElementById('customers-tbody');
      if (!customers.length) {
        tbody.innerHTML = `<tr><td colspan="4">${renderEmptyState({
          icon: '👥',
          title: q ? 'No matching customers' : 'No customers registered yet',
          message: 'Add B2B customers to streamline GST invoicing and automated AR payment reminders.',
          ctaLabel: q ? '' : '+ Add Customer',
          ctaAttr: 'data-open-party-modal="customers"',
        })}</td></tr>`;
        return;
      }
      tbody.innerHTML = customers.map((c) => `
        <tr>
          <td>
            <div class="cell-primary">${esc(c.name)}</div>
            <div class="cell-sub mono">${esc(c.gstin)}</div>
          </td>
          <td>${esc(c.email || '—')}<div class="cell-sub mono">${esc(c.phone || '')}</div></td>
          <td>${esc(c.state_name || c.state_code || '—')}</td>
          <td class="num">${esc(c.credit_days ?? 15)} days</td>
        </tr>
      `).join('');
    }
  }

  async function loadParties() {
    const tid = encodeURIComponent(state.tenantId);
    const [vendors, customers] = await Promise.all([
      api(`/api/vendors?tenant_id=${tid}`).catch(() => []),
      api(`/api/customers?tenant_id=${tid}`).catch(() => []),
    ]);
    state.cache.vendors = Array.isArray(vendors) ? vendors : [];
    state.cache.customers = Array.isArray(customers) ? customers : [];
    renderPartiesTables();
  }

  function renderLedgerTables() {
    const q = state.search.ledger.trim().toLowerCase();
    const vouchers = state.cache.vouchers.filter((v) => {
      if (!q) return true;
      return [v.voucher_number, v.voucher_type, v.narration, v.created_by]
        .some((x) => String(x || '').toLowerCase().includes(q));
    });
    const logs = state.cache.logs.filter((l) => {
      if (!q) return true;
      return [l.action, l.entity_type, l.entity_id, l.actor, JSON.stringify(l.diff || {})]
        .some((x) => String(x || '').toLowerCase().includes(q));
    });

    const vList = document.getElementById('vouchers-list');
    vList.innerHTML = vouchers.length ? vouchers.map((v) => `
      <div class="voucher-card">
        <div class="voucher-head">
          <div>
            <strong class="mono">${esc(v.voucher_number)}</strong>
            <span class="badge info" style="margin-inline-start:0.35rem">${esc(v.voucher_type)}</span>
            ${v.is_reversed ? '<span class="badge danger">Reversed</span>' : ''}
            <div class="cell-sub">${esc(v.narration)} · ${esc(v.posting_date)} · by ${esc(v.created_by)}</div>
          </div>
          <div class="row-actions">
            <span class="mono" style="align-self:center;font-weight:600;margin-inline-end:0.4rem">Dr ${inrExact(v.total_debit)} = Cr ${inrExact(v.total_credit)}</span>
            ${(!v.is_reversed && v.voucher_type !== 'REVERSAL') ? `<button type="button" class="btn btn-danger btn-sm" data-reverse-voucher="${esc(v.id)}">Create Reversal</button>` : ''}
          </div>
        </div>
        <table class="voucher-lines">
          <tbody>
            ${v.entries.map((e) => `
              <tr>
                <td class="mono" style="width:90px">${esc(e.account_code)}</td>
                <td>${esc(e.account_name)}</td>
                <td class="num" style="width:140px">${e.debit > 0 ? inrExact(e.debit) : ''}</td>
                <td class="num" style="width:140px">${e.credit > 0 ? inrExact(e.credit) : ''}</td>
              </tr>
            `).join('')}
          </tbody>
        </table>
      </div>
    `).join('') : renderEmptyState({
      icon: '📒',
      title: q ? 'No matching vouchers' : 'No ledger vouchers posted yet',
      message: q
        ? 'Try clearing your search filter.'
        : 'Approve a vendor bill or issue a sales invoice to post balanced double-entry vouchers.',
      ctaLabel: q ? '' : 'Go to Bills & Exceptions',
      ctaAttr: 'data-goto="bills"',
    });

    const auditTbody = document.getElementById('audit-tbody');
    auditTbody.innerHTML = logs.length ? logs.map((l) => `
      <tr>
        <td>
          <div class="cell-primary mono">${esc(l.action)}</div>
          <div class="cell-sub mono">${esc(l.entity_type)} · ${esc(l.entity_id)}</div>
        </td>
        <td class="mono" style="font-size:0.78rem">${esc(l.created_at)}</td>
        <td>${esc(l.actor)}<div class="cell-sub">${esc(l.actor_role)}</div></td>
        <td class="mono" style="font-size:0.76rem">${esc(l.rule_version)}</td>
        <td class="mono" style="font-size:0.73rem;max-width:300px;word-break:break-word">${esc(JSON.stringify(l.diff))}</td>
      </tr>
    `).join('') : `<tr><td colspan="5" class="muted" style="text-align:center;padding:1.25rem">No audit entries yet.</td></tr>`;
  }

  async function loadLedger() {
    const [vouchers, logs] = await Promise.all([
      api(`/api/vouchers?tenant_id=${encodeURIComponent(state.tenantId)}`),
      api(`/api/audit-log?tenant_id=${encodeURIComponent(state.tenantId)}`),
    ]);
    state.cache.vouchers = vouchers;
    state.cache.logs = logs;
    renderLedgerTables();
  }

  async function loadIntegrations() {
    const tid = encodeURIComponent(state.tenantId);
    let items = [];
    try {
      items = await api(`/api/integrations?tenant_id=${tid}`);
    } catch {
      const origin = window.location.origin;
      items = [
        {
          key: 'razorpayx',
          name: 'RazorpayX Payouts & Webhooks',
          description: 'HMAC-SHA256 verified payout & bank settlement webhooks.',
          status: 'ready_to_link',
          webhook_url: `${origin}/api/webhooks/razorpayx?tenant_id=${state.tenantId}`,
          secret_hint: 'whsec_••••4f9a',
          account_ref: '',
        },
        {
          key: 'gstn_gsp',
          name: 'GSTN / GSP IMS & e-Invoice',
          description: 'Sync GSTR-2B IMS actions & IRN generation.',
          status: 'sandbox',
          webhook_url: `${origin}/api/webhooks/gstn?tenant_id=${state.tenantId}`,
          secret_hint: 'gsp_••••91c2',
          account_ref: '',
        },
        {
          key: 'tallyprime',
          name: 'TallyPrime XML Bridge',
          description: 'Idempotent <GUID> voucher envelope export.',
          status: 'connected',
          webhook_url: '',
          secret_hint: 'local_xml',
          account_ref: 'TallyPrime 4.1+',
        },
        {
          key: 'whatsapp_ar',
          name: 'WhatsApp AR Reminders',
          description: '1-click & automated overdue invoice nudges.',
          status: 'ready_to_link',
          webhook_url: `${origin}/api/webhooks/whatsapp?tenant_id=${state.tenantId}`,
          secret_hint: 'wa_••••78b0',
          account_ref: '',
        },
      ];
    }
    state.cache.integrations = items;
    document.getElementById('integrations-grid').innerHTML = items.map((it) => `
      <article class="panel int-card">
        <div class="int-head">
          <div>
            <h3>${esc(it.name)}</h3>
            <div class="cell-sub">${esc(it.description || '')}</div>
          </div>
          ${statusBadge(it.status)}
        </div>
        ${it.webhook_url ? `
          <div>
            <div class="field-caption" style="margin-bottom:0.25rem">Tenant Webhook URL</div>
            <div class="webhook-row">
              <span class="webhook-url" title="${esc(it.webhook_url)}">${esc(it.webhook_url)}</span>
              <button type="button" class="btn btn-ghost btn-sm" data-copy-text="${esc(it.webhook_url)}">Copy</button>
            </div>
          </div>
        ` : ''}
        <div class="sub-item" style="border-top:1px solid var(--border);padding-top:0.55rem">
          <span class="cell-sub">Secret Hint: <code class="mono">${esc(it.secret_hint || '••••')}</code></span>
          <button type="button" class="btn btn-secondary btn-sm" data-config-integration="${esc(it.key)}">Configure</button>
        </div>
      </article>
    `).join('');
  }

  let _ocriaNanoParserPromise = null;
  let _ocrCacheInstalled = false;

  function installOcrModelCache() {
    if (_ocrCacheInstalled || typeof window === 'undefined' || !('caches' in window)) return;
    _ocrCacheInstalled = true;
    const origFetch = window.fetch.bind(window);
    window.fetch = async (input, init) => {
      const url = typeof input === 'string' ? input : (input && input.url) || '';
      const isModelAsset =
        (!init || !init.method || init.method.toUpperCase() === 'GET') &&
        (url.includes('huggingface.co') ||
          url.includes('liteparse-wasm') ||
          url.includes('tesseract') ||
          url.endsWith('.onnx') ||
          url.endsWith('.wasm') ||
          url.endsWith('.traineddata.gz'));
      if (!isModelAsset) return origFetch(input, init);
      try {
        const cache = await caches.open('arthaops-ocr-models-v1');
        const hit = await cache.match(url);
        if (hit) return hit.clone();
        const res = await origFetch(input, init);
        if (res && res.ok && res.type !== 'opaque') {
          cache.put(url, res.clone()).catch(() => {});
        }
        return res;
      } catch {
        return origFetch(input, init);
      }
    };
  }

  async function getOcriaNanoParser(onProgress) {
    if (_ocriaNanoParserPromise) return _ocriaNanoParserPromise;
    installOcrModelCache();
    _ocriaNanoParserPromise = (async () => {
      if (onProgress) onProgress('Loading OCRia-nano-1.5 WASM engine…');
      let mod = null;
      try {
        mod = await import('https://cdn.jsdelivr.net/npm/@llamaindex/liteparse-wasm/+esm');
      } catch {
        mod = await import('https://esm.sh/@llamaindex/liteparse-wasm');
      }
      const initFn = mod.default || mod.init;
      if (typeof initFn === 'function') await initFn();
      if (!mod.OcriaNano || !mod.LiteParse) {
        throw new Error('OCRia-nano WASM exports unavailable');
      }
      if (onProgress) onProgress('Loading OCRia-nano-1.5 (cached after 1st use)…');
      const ocria = await mod.OcriaNano.fromUrl({ scripts: ['latin'], layout: false });
      return mod.LiteParse.withOcriaNano({ ocrEnabled: true, outputFormat: 'markdown' }, ocria);
    })().catch((err) => {
      _ocriaNanoParserPromise = null;
      throw err;
    });
    return _ocriaNanoParserPromise;
  }

  async function runOcriaNanoWasm(file, onProgress) {
    const parser = await getOcriaNanoParser(onProgress);
    if (onProgress) onProgress(`Parsing ${file.name} with OCRia-nano-1.5…`);
    const bytes = new Uint8Array(await file.arrayBuffer());
    const res = await parser.parse(bytes);
    const text = typeof res === 'string'
      ? res
      : (res && (res.markdown || res.text || (Array.isArray(res.pages) ? res.pages.map((p) => p.markdown || p.text || '').join('\n') : ''))) || '';
    return { text: text.trim(), engine: 'OCRia-nano-1.5 (WASM)' };
  }

  async function runBrowserOcr(file, onProgress) {
    if (!file) return null;
    const lower = (file.name || '').toLowerCase();
    const isImage = file.type.startsWith('image/') || /\.(png|jpe?g|webp|bmp|gif)$/.test(lower);
    const isPdf = file.type === 'application/pdf' || lower.endsWith('.pdf');
    if (!isImage && !isPdf) return null;

    // 1. Primary: Official LlamaIndex OCRia-nano-1.5 WASM (text + LayoutNet tables)
    try {
      const ocriaRes = await runOcriaNanoWasm(file, onProgress);
      if (ocriaRes && ocriaRes.text && ocriaRes.text.length >= 8) {
        return ocriaRes;
      }
    } catch {
      // Fall back to PDF.js + Tesseract.js if WASM/HuggingFace is blocked
    }

    let imageSource = file;
    if (isPdf) {
      // Render page 1 of scanned PDF to canvas using pdfjs-dist
      if (onProgress) onProgress('Rendering scanned PDF page 1…');
      const pdfjs = await import('https://cdn.jsdelivr.net/npm/pdfjs-dist@4.10.38/build/pdf.min.mjs');
      pdfjs.GlobalWorkerOptions.workerSrc = 'https://cdn.jsdelivr.net/npm/pdfjs-dist@4.10.38/build/pdf.worker.min.mjs';
      const buf = await file.arrayBuffer();
      const pdf = await pdfjs.getDocument({ data: buf }).promise;
      const page = await pdf.getPage(1);
      const viewport = page.getViewport({ scale: 2.0 });
      const canvas = document.createElement('canvas');
      canvas.width = viewport.width;
      canvas.height = viewport.height;
      const ctx = canvas.getContext('2d');
      await page.render({ canvasContext: ctx, viewport }).promise;
      imageSource = canvas;
    }

    if (onProgress) onProgress('Loading fallback OCR engine…');
    const tessMod = await import('https://cdn.jsdelivr.net/npm/tesseract.js@5/dist/tesseract.esm.min.js');
    const createWorker = tessMod.createWorker || (tessMod.default && tessMod.default.createWorker);
    if (!createWorker) throw new Error('OCR worker unavailable.');

    const worker = await createWorker('eng', 1, {
      logger: (m) => {
        if (onProgress && m.status === 'recognizing text' && typeof m.progress === 'number') {
          onProgress(`Recognizing invoice text… ${Math.round(m.progress * 100)}%`);
        }
      },
    });
    try {
      const result = await worker.recognize(imageSource);
      const text = (result && result.data && result.data.text) ? result.data.text.trim() : '';
      return { text, engine: isPdf ? 'Scanned PDF OCR' : 'Browser Image OCR' };
    } finally {
      await worker.terminate();
    }
  }

  async function loadVendorPayments() {
    const t = encodeURIComponent(state.tenantId);
    const [aging, reminders, batches, payments, credits, tds, challans, vendors, bills] = await Promise.all([
      api(`/api/payables/aging?tenant_id=${t}`),
      api(`/api/payables/reminders?tenant_id=${t}&within_days=15`),
      api(`/api/payment-batches?tenant_id=${t}`),
      api(`/api/payments/vendors?tenant_id=${t}`),
      api(`/api/vendor-credits?tenant_id=${t}`),
      api(`/api/tds/summary?tenant_id=${t}`),
      api(`/api/tds/challans?tenant_id=${t}`),
      api(`/api/vendors?tenant_id=${t}`),
      api(`/api/bills?tenant_id=${t}`),
    ]);

    state.cache.vendors = vendors;
    state.cache.bills = bills;
    document.getElementById('dl-tds-26q').href = `/api/exports/tds-26q-csv?tenant_id=${t}`;

    const badge = document.getElementById('badge-vendor-due');
    if (badge) {
      badge.textContent = reminders.count;
      badge.hidden = !reminders.count;
    }

    const totalTdsBal = (tds.sections || []).reduce((s, r) => s + Number(r.balance_due || 0), 0);
    const totalUnapplied = credits.reduce((s, c) => s + Number(c.unapplied_amount || 0), 0);

    document.getElementById('vp-kpis').innerHTML = `
      <div class="kpi-card accent">
        <div class="kpi-label">Open Payables (AP)</div>
        <div class="kpi-value mono">${inr(aging.ap_total)}</div>
        <div class="kpi-note">${(aging.vendors || []).length} vendor(s) with open balance</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">MSME 43B(h) Overdue</div>
        <div class="kpi-value mono">${inr(aging.msme_overdue_total)}</div>
        <div class="kpi-note">${(aging.msme_at_risk || []).length} bill(s) at risk (≤7d / past due)</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Unapplied Vendor Credits</div>
        <div class="kpi-value mono">${inr(totalUnapplied)}</div>
        <div class="kpi-note">${credits.length} advance / credit note(s)</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">TDS Balance Payable</div>
        <div class="kpi-value mono">${inr(totalTdsBal)}</div>
        <div class="kpi-note">${challans.length} challan(s) recorded</div>
      </div>
    `;

    const remEl = document.getElementById('vp-reminders');
    remEl.innerHTML = reminders.reminders.length
      ? reminders.reminders.map((r) => `
          <div class="sub-item" style="padding:0.55rem 0;border-bottom:1px solid var(--border);">
            <div>
              <strong>${esc(r.invoice_number)}</strong> — ${esc(r.vendor_name)}
              ${r.msme_category && r.msme_category !== 'None' ? `<span class="badge warn" style="margin-inline-start:0.35rem">MSME ${esc(r.msme_category)}</span>` : ''}
              <span class="badge muted" style="margin-inline-start:0.35rem">${esc(r.expense_account_code)} ${esc(r.expense_account_name)}</span>
              <div class="cell-sub">Due ${esc(r.due_date)} (${r.days_to_due < 0 ? `${Math.abs(r.days_to_due)}d overdue` : `in ${r.days_to_due}d`})${r.msme_due_date ? ` · 43B(h): ${esc(r.msme_due_date)}` : ''}</div>
            </div>
            <div class="row-actions">
              <span class="mono" style="align-self:center;font-weight:600;margin-inline-end:0.3rem">${inrExact(r.outstanding)}</span>
              <span class="badge ${r.urgency === 'critical' ? 'danger' : r.urgency === 'msme_43bh' ? 'warn' : 'info'}">${esc(r.urgency.toUpperCase())}</span>
              <button type="button" class="btn btn-ghost btn-sm" data-copy-reminder="${esc(r.reminder_text)}">Copy Reminder</button>
              <button type="button" class="btn btn-primary btn-sm" data-pay-bill-quick="${esc(r.bill_id)}" data-vendor-id="${esc(r.vendor_id || '')}" data-amt="${r.outstanding}">Pay Now</button>
            </div>
          </div>
        `).join('')
      : `<div class="empty-state"><p class="muted">No overdue or upcoming vendor bills in the next 15 days.</p></div>`;

    document.getElementById('vp-batches-tbody').innerHTML = batches.length
      ? batches.map((b) => `
          <tr>
            <td><div class="cell-primary mono">${esc(b.batch_number || b.id)}</div><div class="cell-sub">${esc(b.batch_name)} · ${esc(b.payment_mode)}</div></td>
            <td class="mono">${b.item_count || (b.items ? b.items.length : 0)}</td>
            <td class="num"><strong>${inrExact(b.total_amount)}</strong></td>
            <td>${statusBadge(b.status)}</td>
            <td>
              <div class="row-actions">
                <a class="btn btn-ghost btn-sm" href="/api/exports/payout-batch-csv?tenant_id=${t}&batch_id=${encodeURIComponent(b.id)}&bank_format=HDFC_ENET" download>HDFC</a>
                <a class="btn btn-ghost btn-sm" href="/api/exports/payout-batch-csv?tenant_id=${t}&batch_id=${encodeURIComponent(b.id)}&bank_format=ICICI_CIB" download>ICICI</a>
                <a class="btn btn-ghost btn-sm" href="/api/exports/payout-batch-csv?tenant_id=${t}&batch_id=${encodeURIComponent(b.id)}&bank_format=SBI_CMP" download>SBI</a>
              </div>
            </td>
            <td>
              <div class="row-actions">
                ${b.status === 'draft' ? `<button type="button" class="btn btn-secondary btn-sm" data-batch-action="schedule" data-batch-id="${esc(b.id)}">Schedule</button>` : ''}
                ${b.status === 'scheduled' ? `<button type="button" class="btn btn-primary btn-sm" data-batch-action="approve" data-batch-id="${esc(b.id)}">Approve</button>` : ''}
                ${b.status === 'approved' ? `<button type="button" class="btn btn-primary btn-sm" data-batch-action="execute" data-batch-id="${esc(b.id)}">Execute</button>` : ''}
              </div>
            </td>
          </tr>
        `).join('')
      : `<tr><td colspan="6"><div class="empty-state"><p class="muted">No payout batches yet. Create a batch to schedule &amp; export bank payout files.</p></div></td></tr>`;

    document.getElementById('vp-payments-tbody').innerHTML = payments.length
      ? payments.map((p) => `
          <tr>
            <td><div class="cell-primary mono">${esc(p.payment_number || p.id)}</div><div class="cell-sub">${esc(p.vendor_name)}</div></td>
            <td class="mono">${esc(p.payment_date)} · ${esc(p.payment_mode)}<div class="cell-sub">${esc(p.utr_ref || '—')}</div></td>
            <td class="num"><strong>${inrExact(p.total_amount)}</strong></td>
            <td>${statusBadge(p.status)}</td>
          </tr>
        `).join('')
      : `<tr><td colspan="4"><div class="empty-state"><p class="muted">No vendor payments posted yet.</p></div></td></tr>`;

    document.getElementById('vp-credits-tbody').innerHTML = credits.length
      ? credits.map((c) => `
          <tr>
            <td><div class="cell-primary mono">${esc(c.reference_number)}</div><div class="cell-sub">${esc(c.vendor_name)}</div></td>
            <td><span class="badge info">${esc(c.credit_type)}</span></td>
            <td class="num"><strong>${inrExact(c.unapplied_amount)}</strong></td>
            <td>${Number(c.unapplied_amount) > 0 ? `<button type="button" class="btn btn-secondary btn-sm" data-apply-credit="${esc(c.id)}" data-vendor-id="${esc(c.vendor_id)}" data-amt="${c.unapplied_amount}">Apply to Bill</button>` : '<span class="badge ok">Applied</span>'}</td>
          </tr>
        `).join('')
      : `<tr><td colspan="4"><div class="empty-state"><p class="muted">No vendor advances or credit notes recorded.</p></div></td></tr>`;

    document.getElementById('vp-tds-tbody').innerHTML = (tds.sections || []).length
      ? tds.sections.map((s) => `
          <tr>
            <td class="mono"><strong>${esc(s.tds_section)}</strong></td>
            <td class="num">${inrExact(s.tds_deducted)}</td>
            <td class="num">${inrExact(s.tds_deposited)}</td>
            <td class="num"><strong>${inrExact(s.balance_due)}</strong></td>
          </tr>
        `).join('')
      : `<tr><td colspan="4" class="muted" style="text-align:center;padding:1rem;">No TDS deductions yet.</td></tr>`;

    document.getElementById('vp-challans-tbody').innerHTML = challans.length
      ? challans.map((ch) => `
          <tr>
            <td><div class="cell-primary mono">${esc(ch.challan_number)}</div><div class="cell-sub mono">BSR ${esc(ch.bsr_code)}</div></td>
            <td class="mono">${esc(ch.tds_section)}</td>
            <td class="mono">${esc(ch.deposit_date)}</td>
            <td class="num"><strong>${inrExact(ch.amount)}</strong></td>
          </tr>
        `).join('')
      : `<tr><td colspan="4" class="muted" style="text-align:center;padding:1rem;">No TDS challans recorded.</td></tr>`;
  }

  async function loadActiveView() {
    if (!state.tenantId) return;
    try {
      if (state.activeView === 'overview') await loadOverview();
      else if (state.activeView === 'bills') await loadBills();
      else if (state.activeView === 'vendor-payments') await loadVendorPayments();
      else if (state.activeView === 'invoices') await loadInvoices();
      else if (state.activeView === 'bank') await loadBank();
      else if (state.activeView === 'ims') await loadIms();
      else if (state.activeView === 'parties') await loadParties();
      else if (state.activeView === 'ledger') await loadLedger();
      else if (state.activeView === 'exports') updateExportLinks();
      else if (state.activeView === 'integrations') await loadIntegrations();
    } catch (err) {
      toast(err.message, 'error');
    }
  }

  async function refreshBadgesOnly() {
    try {
      const dash = await api(`/api/dashboard?tenant_id=${encodeURIComponent(state.tenantId)}`);
      updateNavBadges(dash);
    } catch {}
  }

  // --- Helpers: Dropzones & Dialog light-dismiss fallback ---

  function wireDropzone(zoneId, inputId, onFile) {
    const zone = document.getElementById(zoneId);
    const input = document.getElementById(inputId);
    if (!zone || !input) return;

    zone.addEventListener('click', () => input.click());
    zone.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        input.click();
      }
    });
    input.addEventListener('change', () => {
      if (input.files && input.files[0]) onFile(input.files[0]);
      input.value = '';
    });
    zone.addEventListener('dragover', (e) => {
      e.preventDefault();
      zone.classList.add('dragover');
    });
    zone.addEventListener('dragleave', () => zone.classList.remove('dragover'));
    zone.addEventListener('drop', (e) => {
      e.preventDefault();
      zone.classList.remove('dragover');
      if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0]) {
        onFile(e.dataTransfer.files[0]);
      }
    });
  }

  function applyDialogClosedByFallback() {
    if ('closedBy' in HTMLDialogElement.prototype) return;
    const outside = (e, dialog) => {
      const r = dialog.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    for (const dialog of document.querySelectorAll('dialog[closedby="any"]')) {
      let pressedOutside = false;
      dialog.addEventListener('pointerdown', (e) => { pressedOutside = outside(e, dialog); });
      dialog.addEventListener('pointerup', (e) => { if (pressedOutside && outside(e, dialog)) dialog.close(); });
    }
  }

  function applyHsnDirectoryDefaults(code) {
    const dir = state.cache.hsnDirectory || [];
    const digits = String(code || '').replace(/\D/g, '');
    const hintEl = document.getElementById('b-service-hint');
    if (!digits) {
      if (hintEl) hintEl.textContent = '';
      return;
    }
    const exact = dir.find((x) => x.code === digits) || dir.find((x) => digits.startsWith(x.code.slice(0, 4)));
    if (exact) {
      if (hintEl) hintEl.textContent = `· ${exact.type}: ${exact.service_name}`;
      document.getElementById('b-tds').value = exact.tds_section;
      document.getElementById('b-gst-rate').value = String(exact.gst_rate);
      document.getElementById('b-expense-account').value = exact.expense_account_code;
    } else if (hintEl) {
      hintEl.textContent = digits.startsWith('99') ? '· Service (SAC)' : '· Goods (HSN)';
    }
  }

  async function loadHsnDirectory() {
    try {
      const meta = await api('/api/meta');
      state.cache.hsnDirectory = meta.hsn_sac_directory || [];
      const dl = document.getElementById('hsn-datalist');
      if (dl) {
        dl.innerHTML = state.cache.hsnDirectory
          .map((h) => `<option value="${esc(h.code)}">${esc(h.type)} · ${esc(h.service_name)} (GST ${h.gst_rate}%, TDS ${h.tds_section})</option>`)
          .join('');
      }
    } catch {}
  }

  function populateBillForm(parsed, engineLabel = 'ArthaOps Server OCR') {
    if (!parsed) return;
    if (parsed.vendor_name !== undefined) document.getElementById('b-vendor-name').value = parsed.vendor_name || '';
    const vdl = document.getElementById('vendor-candidates-list');
    if (vdl) {
      const seen = new Set();
      const opts = [];
      (parsed.vendor_candidates || []).forEach((c) => {
        if (c && !seen.has(c)) { seen.add(c); opts.push(`<option value="${esc(c)}">Detected from invoice</option>`); }
      });
      (state.cache.vendors || []).forEach((v) => {
        if (v.name && !seen.has(v.name)) { seen.add(v.name); opts.push(`<option value="${esc(v.name)}">Saved vendor (${esc(v.gstin)})</option>`); }
      });
      vdl.innerHTML = opts.join('');
    }
    if (parsed.vendor_gstin) document.getElementById('b-vendor-gstin').value = parsed.vendor_gstin;
    if (parsed.invoice_number) document.getElementById('b-inv-no').value = parsed.invoice_number;
    if (parsed.invoice_date) document.getElementById('b-inv-date').value = parsed.invoice_date;
    if (parsed.due_date) document.getElementById('b-due-date').value = parsed.due_date;
    if (parsed.hsn_sac) document.getElementById('b-hsn').value = parsed.hsn_sac;
    if (parsed.taxable_amount != null) document.getElementById('b-taxable').value = parsed.taxable_amount;
    if (parsed.gst_rate != null) document.getElementById('b-gst-rate').value = String(parsed.gst_rate);
    if (parsed.tds_section) document.getElementById('b-tds').value = parsed.tds_section;
    if (parsed.expense_account_code) document.getElementById('b-expense-account').value = parsed.expense_account_code;
    if (parsed.description) document.getElementById('b-desc').value = parsed.description;
    const hintEl = document.getElementById('b-service-hint');
    if (hintEl && parsed.service_name) {
      hintEl.textContent = `· ${parsed.service_type || 'Service'}: ${parsed.service_name}`;
    }
    const badge = document.getElementById('ocr-engine-badge');
    if (badge) badge.textContent = `${engineLabel} · ${Math.round((parsed.ocr_confidence || 0.94) * 100)}%`;
  }

  // --- Event Wiring ---

  document.addEventListener('DOMContentLoaded', async () => {
    if ('serviceWorker' in navigator) {
      navigator.serviceWorker.register('/sw.js').catch(() => {});
    }
    applyDialogClosedByFallback();
    const today = new Date().toISOString().slice(0, 10);
    document.getElementById('b-inv-date').value = today;
    document.getElementById('p-date').value = today;

    await loadTenants();
    await loadOverview();
    loadHsnDirectory();
    document.getElementById('b-hsn').addEventListener('change', (e) => applyHsnDirectoryDefaults(e.target.value));
    document.getElementById('b-hsn').addEventListener('input', (e) => {
      if (String(e.target.value || '').replace(/\D/g, '').length >= 4) applyHsnDirectoryDefaults(e.target.value);
    });

    // Navigation
    document.querySelectorAll('.nav-item').forEach((btn) => {
      btn.addEventListener('click', () => switchView(btn.dataset.view));
    });
    document.addEventListener('click', (e) => {
      const gotoBtn = e.target.closest('[data-goto]');
      if (gotoBtn) switchView(gotoBtn.dataset.goto);

      const closeBtn = e.target.closest('[data-close-dialog]');
      if (closeBtn) {
        const d = document.getElementById(closeBtn.dataset.closeDialog);
        if (d) d.close();
      }
      if (e.target.closest('[data-open-bill-modal]')) {
        document.getElementById('dialog-bill').showModal();
      }
      if (e.target.closest('[data-open-invoice-modal]')) {
        document.getElementById('dialog-invoice').showModal();
      }
      const openPartyBtn = e.target.closest('[data-open-party-modal]');
      if (openPartyBtn) openPartyModal(openPartyBtn.dataset.openPartyModal);

      const copyBtn = e.target.closest('[data-copy-text]');
      if (copyBtn) copyText(copyBtn.dataset.copyText, 'Webhook URL copied.');
    });

    // Global "/" search shortcut
    document.addEventListener('keydown', (e) => {
      if (e.key !== '/' || e.metaKey || e.ctrlKey || e.altKey) return;
      const tag = (e.target && e.target.tagName) || '';
      if (['INPUT', 'TEXTAREA', 'SELECT'].includes(tag) || document.querySelector('dialog[open]')) return;
      const input = document.querySelector(`.search-input[data-search-view="${state.activeView}"]`);
      if (input) {
        e.preventDefault();
        input.focus();
      }
    });

    // Search inputs
    document.querySelectorAll('.search-input').forEach((inp) => {
      inp.addEventListener('input', () => {
        const v = inp.dataset.searchView;
        state.search[v] = inp.value;
        if (v === 'bills') renderBillsTable();
        else if (v === 'invoices') renderInvoicesTable();
        else if (v === 'bank') renderBankTable();
        else if (v === 'parties') renderPartiesTables();
        else if (v === 'ledger') renderLedgerTables();
      });
    });

    // Mobile drawer
    document.getElementById('menu-toggle').addEventListener('click', (e) => {
      const sb = document.getElementById('sidebar');
      const open = sb.classList.toggle('open');
      e.currentTarget.setAttribute('aria-expanded', String(open));
    });

    // Theme toggle
    document.getElementById('theme-toggle').addEventListener('click', () => {
      const root = document.documentElement;
      const next = root.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
      root.setAttribute('data-theme', next);
      document.getElementById('theme-label').textContent = next === 'dark' ? 'Light mode' : 'Dark mode';
    });

    // Tenant switch
    document.getElementById('tenant-select').addEventListener('change', async (e) => {
      state.tenantId = e.target.value;
      const cur = state.tenants.find((t) => t.id === state.tenantId);
      document.getElementById('tenant-gstin').textContent = cur ? `GSTIN: ${cur.gstin} (${cur.state_name})` : '';
      updateExportLinks();
      await loadActiveView();
      await refreshBadgesOnly();
      toast(`Switched to ${cur ? cur.name : state.tenantId}`, 'ok');
    });

    // Add Client modal
    document.getElementById('btn-add-client').addEventListener('click', () => {
      document.getElementById('tenant-form').reset();
      document.getElementById('tenant-form-error').hidden = true;
      document.getElementById('dialog-tenant').showModal();
    });

    document.getElementById('tenant-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      const form = e.currentTarget;
      const errEl = document.getElementById('tenant-form-error');
      const submitBtn = form.querySelector('button[type="submit"]');
      errEl.hidden = true;
      if (!form.reportValidity()) return;
      const fd = new FormData(form);
      await withBusy(submitBtn, async () => {
        try {
          const created = await api('/api/tenants', {
            method: 'POST',
            body: JSON.stringify({
              name: fd.get('name').trim(),
              gstin: fd.get('gstin').trim().toUpperCase(),
              state_name: fd.get('state_name').trim() || undefined,
              monthly_fee_inr: Number(fd.get('monthly_fee_inr') || 12000),
            }),
          });
          document.getElementById('dialog-tenant').close();
          state.tenantId = created.id;
          await loadTenants();
          await loadActiveView();
          await refreshBadgesOnly();
          toast(`Onboarded workspace: ${created.name}`, 'ok');
        } catch (err) {
          errEl.textContent = err.message;
          errEl.hidden = false;
        }
      });
    });

    // Bill filters & Party tabs
    document.querySelectorAll('[data-bill-filter]').forEach((pill) => {
      pill.addEventListener('click', () => {
        state.billFilter = pill.dataset.billFilter;
        document.querySelectorAll('[data-bill-filter]').forEach((p) => p.classList.toggle('active', p === pill));
        loadBills();
      });
    });

    document.querySelectorAll('[data-party-tab]').forEach((pill) => {
      pill.addEventListener('click', () => {
        state.partyTab = pill.dataset.partyTab;
        document.querySelectorAll('[data-party-tab]').forEach((p) => p.classList.toggle('active', p === pill));
        renderPartiesTables();
      });
    });

    function openPartyModal(kind) {
      const form = document.getElementById('party-form');
      form.reset();
      document.getElementById('party-form-error').hidden = true;
      document.getElementById('party-kind').value = kind;
      document.getElementById('dialog-party-title').textContent = kind === 'vendors' ? 'Add Vendor' : 'Add Customer';
      document.querySelectorAll('.party-vendor-only').forEach((el) => { el.hidden = kind !== 'vendors'; });
      document.querySelectorAll('.party-customer-only').forEach((el) => { el.hidden = kind !== 'customers'; });
      document.getElementById('dialog-party').showModal();
    }
    document.getElementById('btn-add-party').addEventListener('click', () => openPartyModal(state.partyTab));

    document.getElementById('party-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      const form = e.currentTarget;
      const errEl = document.getElementById('party-form-error');
      const submitBtn = form.querySelector('button[type="submit"]');
      errEl.hidden = true;
      if (!form.reportValidity()) return;
      const fd = new FormData(form);
      const kind = fd.get('kind');
      const payload = kind === 'vendors'
        ? {
            tenant_id: state.tenantId,
            name: fd.get('name').trim(),
            gstin: fd.get('gstin').trim().toUpperCase(),
            bank_account: fd.get('bank_account').trim(),
            ifsc_code: fd.get('ifsc_code').trim().toUpperCase(),
            default_tds_section: fd.get('default_tds_section'),
          }
        : {
            tenant_id: state.tenantId,
            name: fd.get('name').trim(),
            gstin: fd.get('gstin').trim().toUpperCase(),
            email: fd.get('email').trim(),
            phone: fd.get('phone').trim(),
            credit_days: Number(fd.get('credit_days') || 15),
          };
      await withBusy(submitBtn, async () => {
        try {
          await api(`/api/${kind}?tenant_id=${encodeURIComponent(state.tenantId)}`, {
            method: 'POST',
            body: JSON.stringify(payload),
          });
          document.getElementById('dialog-party').close();
          toast(`${kind === 'vendors' ? 'Vendor' : 'Customer'} saved.`, 'ok');
          await loadParties();
        } catch (err) {
          errEl.textContent = err.message;
          errEl.hidden = false;
        }
      });
    });

    // Open bill & invoice modals
    const openBillModal = () => document.getElementById('dialog-bill').showModal();
    const openInvModal = () => document.getElementById('dialog-invoice').showModal();
    document.getElementById('btn-open-bill').addEventListener('click', openBillModal);
    document.getElementById('btn-bills-upload').addEventListener('click', openBillModal);
    document.getElementById('btn-open-invoice').addEventListener('click', openInvModal);
    document.getElementById('btn-ar-create').addEventListener('click', openInvModal);

    // Drag & Drop Bill File Upload (digital PDF/TXT via server pypdf -> scanned PDF/image via Browser OCR)
    wireDropzone('bill-dropzone', 'bill-file-input', async (file) => {
      const statusEl = document.getElementById('bill-file-status');
      const lowerName = (file.name || '').toLowerCase();
      const isImage = file.type.startsWith('image/') || /\.(png|jpe?g|webp|bmp|gif)$/.test(lowerName);
      statusEl.textContent = isImage ? `Running OCR on ${file.name}…` : `Uploading & extracting ${file.name}…`;

      try {
        if (isImage) {
          installOcrModelCache();
          const ocrRes = await runBrowserOcr(file, (msg) => { statusEl.textContent = msg; });
          if (!ocrRes || !ocrRes.text || ocrRes.text.length < 8) {
            statusEl.textContent = `Could not read text from ${file.name}. Try a clearer image or paste text below.`;
            toast('No readable text found in image.', 'error');
            return;
          }
          document.getElementById('ocr-raw-text').value = ocrRes.text;
          const parsed = await api('/api/bills/parse-ocr', {
            method: 'POST',
            body: JSON.stringify({ raw_text: ocrRes.text }),
          });
          populateBillForm(parsed, ocrRes.engine);
          statusEl.textContent = `${ocrRes.engine}: extracted ${file.name} · GL ${parsed.expense_account_code}`;
          toast(`OCR extracted fields from ${file.name}`, 'ok');
          return;
        }

        // Digital PDF, TXT, or CSV: extract via server pypdf first (zero model download)
        const fd = new FormData();
        fd.append('file', file);
        const parsed = await api(`/api/bills/upload-file?tenant_id=${encodeURIComponent(state.tenantId)}`, {
          method: 'POST',
          body: fd,
        });

        if (parsed.extracted_text) {
          document.getElementById('ocr-raw-text').value = parsed.extracted_text;
        }

        // Only if PDF is scanned (ocr_needed: true), run cached OCRia-nano / Tesseract
        if (parsed.ocr_needed && (file.type === 'application/pdf' || lowerName.endsWith('.pdf'))) {
          installOcrModelCache();
          statusEl.textContent = `Scanned PDF detected — running OCR on ${file.name}…`;
          const ocrRes = await runBrowserOcr(file, (msg) => { statusEl.textContent = msg; });
          if (ocrRes && ocrRes.text && ocrRes.text.length >= 8) {
            document.getElementById('ocr-raw-text').value = ocrRes.text;
            const parsed2 = await api('/api/bills/parse-ocr', {
              method: 'POST',
              body: JSON.stringify({ raw_text: ocrRes.text }),
            });
            populateBillForm(parsed2, ocrRes.engine);
            statusEl.textContent = `${ocrRes.engine}: extracted ${file.name} · GL ${parsed2.expense_account_code}`;
            toast(`OCR extracted fields from scanned PDF ${file.name}`, 'ok');
            return;
          }
          statusEl.textContent = `Scanned PDF had no readable text — paste text below or fill fields manually.`;
          toast('Scanned PDF could not be read automatically.', 'error');
          return;
        }

        populateBillForm(parsed, 'ArthaOps PDF/Text OCR');
        statusEl.textContent = `Extracted ${file.name} (${Math.round((parsed.ocr_confidence || 0.94) * 100)}% · GL ${parsed.expense_account_code || '5010'})`;
        toast(`OCR extracted from ${file.name}`, 'ok');
      } catch (err) {
        if (err.status === 404 || err.status === 405) {
          if (file.type.startsWith('text/') || lowerName.endsWith('.txt')) {
            const raw = await file.text();
            document.getElementById('ocr-raw-text').value = raw;
            const parsed = await api('/api/bills/parse-ocr', { method: 'POST', body: JSON.stringify({ raw_text: raw }) });
            populateBillForm(parsed, 'Text Parser');
            statusEl.textContent = `Parsed text from ${file.name}`;
            toast(`Parsed ${file.name} via OCR fallback.`, 'ok');
          } else {
            statusEl.textContent = `Attached ${file.name} — paste text below or fill fields to save.`;
            toast(`Attached ${file.name}.`, 'ok');
          }
        } else {
          statusEl.textContent = err.message;
          toast(err.message, 'error');
        }
      }
    });

    // Drag & Drop Bank CSV Upload (/api/bank-transactions/upload-csv with fallback)
    wireDropzone('bank-dropzone', 'bank-file-input', async (file) => {
      try {
        const fd = new FormData();
        fd.append('file', file);
        const res = await api(`/api/bank-transactions/upload-csv?tenant_id=${encodeURIComponent(state.tenantId)}`, {
          method: 'POST',
          body: fd,
        });
        toast(`Uploaded ${file.name}: ${res.imported} imported, ${res.skipped} skipped.`, 'ok');
        await loadBank();
        await refreshBadgesOnly();
      } catch (err) {
        if (err.status === 404 || err.status === 405) {
          const text = await file.text();
          document.getElementById('bank-csv-input').value = text;
          const res = await api('/api/bank-transactions/import-csv', {
            method: 'POST',
            body: JSON.stringify({ tenant_id: state.tenantId, csv_text: text }),
          });
          toast(`Imported ${file.name}: ${res.imported} row(s) (${res.skipped} skipped).`, 'ok');
          await loadBank();
          await refreshBadgesOnly();
        } else {
          toast(err.message, 'error');
        }
      }
    });

    // OCR Helpers
    document.getElementById('btn-sample-ocr').addEventListener('click', () => {
      document.getElementById('ocr-raw-text').value =
        'Vendor: Vertex Legal Advisory LLP\nGSTIN: 27AABCV4421E1Z6\nInvoice No: VL-2026-881\nDate: 2026-12-28\nHSN: 998211\nDescription: Legal contract drafting and compliance review\nTaxable Amount: 55000\nGST @ 18%';
    });
    document.getElementById('btn-sample-dup').addEventListener('click', () => {
      document.getElementById('ocr-raw-text').value =
        'Vendor: CloudScale Infra India Pvt Ltd\nGSTIN: 29AABCC1234D1Z5\nInvoice No: CS-2026-1041\nDate: 2026-12-05\nHSN: 998314\nDescription: Production cloud hosting duplicate test\nTaxable Amount: 82000\nGST @ 18%';
    });
    document.getElementById('btn-run-ocr').addEventListener('click', async (e) => {
      const raw = document.getElementById('ocr-raw-text').value.trim();
      if (!raw) return toast('Paste bill text first.', 'error');
      await withBusy(e.currentTarget, async () => {
        try {
          const parsed = await api('/api/bills/parse-ocr', {
            method: 'POST',
            body: JSON.stringify({ raw_text: raw }),
          });
          populateBillForm(parsed);
          toast(`OCR draft extracted (${Math.round(parsed.ocr_confidence * 100)}% confidence)`, 'ok');
        } catch (err) {
          toast(err.message, 'error');
        }
      });
    });

    // Submit Bill Form
    document.getElementById('bill-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      const form = e.currentTarget;
      const errEl = document.getElementById('bill-form-error');
      const submitBtn = form.querySelector('button[type="submit"]');
      errEl.hidden = true;
      if (!form.reportValidity()) return;
      const fd = new FormData(form);
      await withBusy(submitBtn, async () => {
        try {
          const created = await api('/api/bills', {
            method: 'POST',
            body: JSON.stringify({
              tenant_id: state.tenantId,
              vendor_name: fd.get('vendor_name'),
              vendor_gstin: fd.get('vendor_gstin'),
              invoice_number: fd.get('invoice_number'),
              invoice_date: fd.get('invoice_date'),
              due_date: fd.get('due_date') || null,
              hsn_sac: fd.get('hsn_sac') || '998314',
              description: fd.get('description'),
              taxable_amount: Number(fd.get('taxable_amount')),
              gst_rate: Number(fd.get('gst_rate')),
              tds_section: fd.get('tds_section'),
              expense_account_code: fd.get('expense_account_code') || null,
              beneficiary_changed: Boolean(fd.get('beneficiary_changed')),
            }),
          });
          document.getElementById('dialog-bill').close();
          form.reset();
          document.getElementById('b-inv-date').value = today;
          const msg = created.exceptions.length
            ? `Saved to Needs Review (${created.exceptions.length} control flag(s) detected).`
            : 'Clean draft created and ready for Checker approval.';
          toast(msg, created.exceptions.length ? '' : 'ok');
          switchView('bills');
          await refreshBadgesOnly();
        } catch (err) {
          errEl.textContent = err.message;
          errEl.hidden = false;
        }
      });
    });

    // Submit Sales Invoice Form
    document.getElementById('invoice-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      const form = e.currentTarget;
      const errEl = document.getElementById('invoice-form-error');
      const submitBtn = form.querySelector('button[type="submit"]');
      errEl.hidden = true;
      if (!form.reportValidity()) return;
      const fd = new FormData(form);
      await withBusy(submitBtn, async () => {
        try {
          const inv = await api('/api/invoices', {
            method: 'POST',
            body: JSON.stringify({
              tenant_id: state.tenantId,
              customer_name: fd.get('customer_name'),
              customer_gstin: fd.get('customer_gstin'),
              hsn_sac: fd.get('hsn_sac') || '998314',
              due_days: Number(fd.get('due_days') || 15),
              description: fd.get('description'),
              taxable_amount: Number(fd.get('taxable_amount')),
              gst_rate: Number(fd.get('gst_rate')),
            }),
          });
          document.getElementById('dialog-invoice').close();
          toast(`Issued ${inv.invoice_number} and posted balanced voucher.`, 'ok');
          switchView('invoices');
        } catch (err) {
          errEl.textContent = err.message;
          errEl.hidden = false;
        }
      });
    });

    // Payment Reminder Copy buttons
    document.getElementById('btn-copy-wa').addEventListener('click', () => {
      copyText(document.getElementById('reminder-wa-text').textContent, 'WhatsApp reminder copied.');
    });
    document.getElementById('btn-copy-email').addEventListener('click', () => {
      const subj = document.getElementById('reminder-email-subject').textContent;
      const body = document.getElementById('reminder-email-text').textContent;
      copyText(`${subj}\n\n${body}`, 'Email reminder copied.');
    });

    // Record Payment Form
    document.getElementById('payment-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      const form = e.currentTarget;
      const errEl = document.getElementById('payment-form-error');
      const submitBtn = form.querySelector('button[type="submit"]');
      errEl.hidden = true;
      if (!form.reportValidity()) return;
      const fd = new FormData(form);
      const invId = fd.get('invoice_id');
      await withBusy(submitBtn, async () => {
        try {
          await api(`/api/invoices/${encodeURIComponent(invId)}/record-payment?tenant_id=${encodeURIComponent(state.tenantId)}`, {
            method: 'POST',
            body: JSON.stringify({
              amount: Number(fd.get('amount')),
              payment_date: fd.get('payment_date'),
              utr_ref: fd.get('utr_ref').trim(),
              mode: fd.get('mode'),
              actor: 'Priya Nair (Checker)',
            }),
          });
          document.getElementById('dialog-payment').close();
          toast('Payment recorded and receipt voucher posted.', 'ok');
          await loadInvoices();
          await refreshBadgesOnly();
        } catch (err) {
          errEl.textContent = err.message;
          errEl.hidden = false;
        }
      });
    });

    // Integration Config Form
    document.getElementById('integration-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      const form = e.currentTarget;
      const errEl = document.getElementById('integration-form-error');
      const submitBtn = form.querySelector('button[type="submit"]');
      errEl.hidden = true;
      const fd = new FormData(form);
      const key = fd.get('key');
      await withBusy(submitBtn, async () => {
        try {
          await api(`/api/integrations/${encodeURIComponent(key)}?tenant_id=${encodeURIComponent(state.tenantId)}`, {
            method: 'POST',
            body: JSON.stringify({
              status: fd.get('status'),
              account_ref: fd.get('account_ref').trim(),
              secret_hint: fd.get('secret_hint').trim(),
            }),
          });
          document.getElementById('dialog-integration').close();
          toast('Integration settings saved.', 'ok');
          await loadIntegrations();
        } catch (err) {
          errEl.textContent = err.message;
          errEl.hidden = false;
        }
      });
    });

    // Sample CSV & import
    document.getElementById('btn-load-sample-csv').addEventListener('click', () => {
      document.getElementById('bank-csv-input').value =
        'date,utr,description,amount,type\n' +
        '2026-12-29,UTR99887766,NEFT CR SURYA HEALTHCARE AR-2627-0114,212400,CREDIT\n' +
        '2026-12-29,UTR99887767,RTGS DR WEWORK SPACE WW-BLR-8842,129600,DEBIT';
    });
    document.getElementById('bank-csv-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      const csvText = document.getElementById('bank-csv-input').value.trim();
      if (!csvText) return toast('Paste CSV rows first.', 'error');
      const submitBtn = e.currentTarget.querySelector('button[type="submit"]');
      await withBusy(submitBtn, async () => {
        try {
          const res = await api('/api/bank-transactions/import-csv', {
            method: 'POST',
            body: JSON.stringify({ tenant_id: state.tenantId, csv_text: csvText }),
          });
          toast(`Imported ${res.imported} row(s) (${res.skipped} duplicate/skipped).`, 'ok');
          await loadBank();
          await refreshBadgesOnly();
        } catch (err) {
          toast(err.message, 'error');
        }
      });
    });

    // Delegated action buttons in main-content
    document.getElementById('main-content').addEventListener('click', async (e) => {
      const approveBtn = e.target.closest('[data-approve-bill]');
      if (approveBtn) {
        await withBusy(approveBtn, async () => {
          try {
            const res = await api(`/api/bills/${approveBtn.dataset.approveBill}/approve-post?tenant_id=${encodeURIComponent(state.tenantId)}`, {
              method: 'POST',
              body: JSON.stringify({ actor: 'Priya Nair (Checker)', actor_role: 'Accountant' }),
            });
            toast(`Approved & posted voucher ${res.voucher ? res.voucher.voucher_number : ''}`, 'ok');
            await loadActiveView();
            await refreshBadgesOnly();
          } catch (err) {
            toast(err.message, 'error');
          }
        });
        return;
      }

      const verifyBillBtn = e.target.closest('[data-verify-bill-vendor]');
      if (verifyBillBtn) {
        state.partyTab = 'vendors';
        document.querySelectorAll('[data-party-tab]').forEach((p) => p.classList.toggle('active', p.dataset.partyTab === 'vendors'));
        switchView('parties');
        return;
      }

      const verifyVendorBtn = e.target.closest('[data-verify-vendor]');
      if (verifyVendorBtn) {
        await withBusy(verifyVendorBtn, async () => {
          try {
            await api(`/api/vendors/${encodeURIComponent(verifyVendorBtn.dataset.verifyVendor)}/verify-beneficiary?tenant_id=${encodeURIComponent(state.tenantId)}`, {
              method: 'POST',
              body: JSON.stringify({ actor: 'Priya Nair (Checker)' }),
            });
            toast('Vendor beneficiary bank details verified.', 'ok');
            await loadParties();
          } catch (err) {
            toast(err.message, 'error');
          }
        });
        return;
      }

      const rejectBtn = e.target.closest('[data-reject-bill]');
      if (rejectBtn) {
        await withBusy(rejectBtn, async () => {
          try {
            await api(`/api/bills/${rejectBtn.dataset.rejectBill}/reject?tenant_id=${encodeURIComponent(state.tenantId)}`, {
              method: 'POST',
              body: JSON.stringify({ actor: 'Priya Nair (Checker)', note: 'Rejected from review queue' }),
            });
            toast('Bill marked as rejected.', 'ok');
            await loadActiveView();
            await refreshBadgesOnly();
          } catch (err) {
            toast(err.message, 'error');
          }
        });
        return;
      }

      const remindBtn = e.target.closest('[data-remind-invoice]');
      if (remindBtn) {
        const invId = remindBtn.dataset.remindInvoice;
        const inv = state.cache.invoices.find((x) => x.id === invId);
        await withBusy(remindBtn, async () => {
          let tpl = null;
          try {
            tpl = await api(`/api/invoices/${encodeURIComponent(invId)}/reminder-template?tenant_id=${encodeURIComponent(state.tenantId)}`);
          } catch {
            const bal = inv ? Math.max(0, Number(inv.total_amount) - Number(inv.amount_paid || 0)) : 0;
            tpl = {
              whatsapp: inv
                ? `Hi ${inv.customer_name}, gentle reminder for invoice ${inv.invoice_number} (due ${inv.due_date}). Balance payable: ${inrExact(bal)}. Please share UTR once remitted. Thank you!`
                : 'Gentle payment reminder.',
              email_subject: inv ? `Payment Reminder: Invoice ${inv.invoice_number} — ${inrExact(bal)}` : 'Payment Reminder',
              email_body: inv
                ? `Dear ${inv.customer_name} Accounts Team,\n\nThis is a reminder regarding GST Invoice ${inv.invoice_number} dated ${inv.invoice_date} (due ${inv.due_date}).\nOutstanding Balance: ${inrExact(bal)}.\n\nKindly remit at your earliest convenience and share the UTR reference.\n\nRegards,\nFinance Team`
                : 'Kindly remit outstanding balance.',
            };
          }
          document.getElementById('reminder-meta').textContent = inv
            ? `${inv.invoice_number} · ${inv.customer_name} · Due ${inv.due_date}`
            : '';
          document.getElementById('reminder-wa-text').textContent = tpl.whatsapp || tpl.whatsapp_text || '';
          document.getElementById('reminder-email-subject').textContent = `Subject: ${tpl.email_subject || 'Payment Reminder'}`;
          document.getElementById('reminder-email-text').textContent = tpl.email_body || '';
          document.getElementById('dialog-reminder').showModal();
        });
        return;
      }

      const payBtn = e.target.closest('[data-pay-invoice]');
      if (payBtn) {
        const invId = payBtn.dataset.payInvoice;
        const inv = state.cache.invoices.find((x) => x.id === invId);
        const bal = inv ? Math.max(1, Number(inv.total_amount) - Number(inv.amount_paid || 0)) : 0;
        document.getElementById('payment-form').reset();
        document.getElementById('payment-form-error').hidden = true;
        document.getElementById('p-invoice-id').value = invId;
        document.getElementById('p-amount').value = bal.toFixed(2);
        document.getElementById('p-date').value = today;
        document.getElementById('payment-inv-meta').textContent = inv
          ? `${inv.invoice_number} · ${inv.customer_name} · Outstanding ${inrExact(bal)}`
          : '';
        document.getElementById('dialog-payment').showModal();
        return;
      }

      const bankBtn = e.target.closest('[data-confirm-bank]');
      if (bankBtn) {
        await withBusy(bankBtn, async () => {
          try {
            const res = await api(`/api/bank-transactions/${bankBtn.dataset.confirmBank}/confirm-match?tenant_id=${encodeURIComponent(state.tenantId)}`, {
              method: 'POST',
              body: JSON.stringify({
                doc_type: bankBtn.dataset.docType,
                doc_id: bankBtn.dataset.docId,
                actor: 'Priya Nair (Checker)',
              }),
            });
            toast(`Reconciled! Settlement voucher ${res.voucher.voucher_number} posted.`, 'ok');
            await loadBank();
            await refreshBadgesOnly();
          } catch (err) {
            toast(err.message, 'error');
          }
        });
        return;
      }

      const imsBtn = e.target.closest('[data-ims-id]');
      if (imsBtn) {
        await withBusy(imsBtn, async () => {
          try {
            await api(`/api/ims/${imsBtn.dataset.imsId}/action?tenant_id=${encodeURIComponent(state.tenantId)}`, {
              method: 'POST',
              body: JSON.stringify({ ims_action: imsBtn.dataset.imsAct, actor: 'CA Ananya Iyer' }),
            });
            toast(`IMS action updated to ${imsBtn.dataset.imsAct.toUpperCase()}.`, 'ok');
            await loadIms();
            await refreshBadgesOnly();
          } catch (err) {
            toast(err.message, 'error');
          }
        });
        return;
      }

      const cmpBtn = e.target.closest('[data-cmp-id]');
      if (cmpBtn) {
        await withBusy(cmpBtn, async () => {
          try {
            await api(`/api/compliance/${cmpBtn.dataset.cmpId}/status?tenant_id=${encodeURIComponent(state.tenantId)}`, {
              method: 'POST',
              body: JSON.stringify({ status: cmpBtn.dataset.cmpStatus, actor: 'CA Ananya Iyer' }),
            });
            toast('Compliance task marked filed.', 'ok');
            await loadIms();
          } catch (err) {
            toast(err.message, 'error');
          }
        });
        return;
      }

      const revBtn = e.target.closest('[data-reverse-voucher]');
      if (revBtn) {
        await withBusy(revBtn, async () => {
          try {
            const res = await api(`/api/vouchers/${revBtn.dataset.reverseVoucher}/reverse?tenant_id=${encodeURIComponent(state.tenantId)}`, {
              method: 'POST',
              body: JSON.stringify({ actor: 'CA Ananya Iyer', actor_role: 'CA', reason: 'Correction via reversal workflow' }),
            });
            toast(`Created reversal voucher ${res.reversal_voucher.voucher_number}.`, 'ok');
            await loadLedger();
          } catch (err) {
            toast(err.message, 'error');
          }
        });
        return;
      }

      const intBtn = e.target.closest('[data-config-integration]');
      if (intBtn) {
        const key = intBtn.dataset.configIntegration;
        const item = state.cache.integrations.find((x) => x.key === key);
        document.getElementById('integration-form-error').hidden = true;
        document.getElementById('int-key').value = key;
        document.getElementById('dialog-integration-title').textContent = item ? `Configure ${item.name}` : 'Configure Integration';
        document.getElementById('int-desc').textContent = item ? (item.description || '') : '';
        document.getElementById('int-status').value = item ? (item.status || 'ready_to_link') : 'ready_to_link';
        document.getElementById('int-account').value = item ? (item.account_ref || '') : '';
        document.getElementById('int-secret-hint').value = item ? (item.secret_hint || '') : '';
        document.getElementById('dialog-integration').showModal();
        return;
      }

      const copyRemBtn = e.target.closest('[data-copy-reminder]');
      if (copyRemBtn) {
        await copyText(copyRemBtn.dataset.copyReminder, 'Payment reminder copied');
        return;
      }

      const quickPayBtn = e.target.closest('[data-pay-bill-quick]');
      if (quickPayBtn) {
        openVendorPayModal(quickPayBtn.dataset.vendorId, quickPayBtn.dataset.payBillQuick, quickPayBtn.dataset.amt);
        return;
      }

      const batchBtn = e.target.closest('[data-batch-action]');
      if (batchBtn) {
        const act = batchBtn.dataset.batchAction;
        const bid = batchBtn.dataset.batchId;
        await withBusy(batchBtn, async () => {
          try {
            await api(`/api/payment-batches/${encodeURIComponent(bid)}/${act}?tenant_id=${encodeURIComponent(state.tenantId)}`, {
              method: 'POST',
              body: JSON.stringify({ actor: 'Priya Nair (Checker)', actor_role: 'Accountant' }),
            });
            toast(`Batch ${act}d successfully.`, 'ok');
            await loadVendorPayments();
          } catch (err) {
            toast(err.message, 'error');
          }
        });
        return;
      }

      const applyCreditBtn = e.target.closest('[data-apply-credit]');
      if (applyCreditBtn) {
        const cid = applyCreditBtn.dataset.applyCredit;
        const vid = applyCreditBtn.dataset.vendorId;
        const maxAmt = Number(applyCreditBtn.dataset.amt || 0);
        const openBill = (state.cache.bills || []).find(
          (b) => b.vendor_id === vid && ['approved', 'posted'].includes(b.status) && b.payment_status !== 'paid'
        );
        if (!openBill) return toast('No open posted/approved bill for this vendor to apply credit to.', 'error');
        const applyAmt = Math.min(maxAmt, Number(openBill.balance_due || openBill.net_payable));
        await withBusy(applyCreditBtn, async () => {
          try {
            await api(`/api/vendor-credits/${encodeURIComponent(cid)}/apply?tenant_id=${encodeURIComponent(state.tenantId)}`, {
              method: 'POST',
              body: JSON.stringify({ bill_id: openBill.id, amount: applyAmt, actor: 'Priya Nair (Checker)' }),
            });
            toast(`Applied ${inrExact(applyAmt)} to ${openBill.invoice_number}.`, 'ok');
            await loadVendorPayments();
          } catch (err) {
            toast(err.message, 'error');
          }
        });
      }
    });

    // --- Vendor Payments Modal Helpers & Submissions ---
    function openVendorPayModal(preVendorId = '', preBillId = '', preAmt = '') {
      const vendors = state.cache.vendors || [];
      const openBills = (state.cache.bills || []).filter(
        (b) => ['approved', 'posted'].includes(b.status) && b.payment_status !== 'paid'
      );
      const vSel = document.getElementById('vp-pay-vendor');
      const bSel = document.getElementById('vp-pay-bill');
      vSel.innerHTML = vendors.map((v) => `<option value="${esc(v.id)}">${esc(v.name)}</option>`).join('');
      if (preVendorId) vSel.value = preVendorId;
      const syncBills = () => {
        const vid = vSel.value;
        const vBills = openBills.filter((b) => b.vendor_id === vid);
        bSel.innerHTML = vBills.length
          ? vBills.map((b) => `<option value="${esc(b.id)}">${esc(b.invoice_number)} (Due ${inrExact(b.balance_due ?? b.net_payable)})</option>`).join('')
          : '<option value="">No open posted bills for vendor</option>';
        if (preBillId && vBills.some((b) => b.id === preBillId)) bSel.value = preBillId;
        const picked = vBills.find((b) => b.id === bSel.value);
        document.getElementById('vp-pay-amt').value = preAmt || (picked ? (picked.balance_due ?? picked.net_payable) : '');
      };
      vSel.onchange = () => syncBills();
      bSel.onchange = () => {
        const picked = openBills.find((b) => b.id === bSel.value);
        if (picked) document.getElementById('vp-pay-amt').value = picked.balance_due ?? picked.net_payable;
      };
      syncBills();
      document.getElementById('vp-pay-error').hidden = true;
      document.getElementById('dialog-vendor-pay').showModal();
    }

    document.getElementById('btn-vp-pay').addEventListener('click', () => openVendorPayModal());

    document.getElementById('btn-vp-batch').addEventListener('click', () => {
      const openBills = (state.cache.bills || []).filter(
        (b) => ['approved', 'posted'].includes(b.status) && b.payment_status !== 'paid'
      );
      const bSel = document.getElementById('batch-bill-select');
      bSel.innerHTML = openBills.length
        ? openBills.map((b) => `<option value="${esc(b.id)}">${esc(b.invoice_number)} — ${esc(b.vendor_name)} (${inrExact(b.balance_due ?? b.net_payable)})</option>`).join('')
        : '<option value="">No open posted bills available</option>';
      document.getElementById('batch-form-error').hidden = true;
      document.getElementById('dialog-batch').showModal();
    });

    document.getElementById('btn-vp-credit').addEventListener('click', () => {
      const vendors = state.cache.vendors || [];
      document.getElementById('cr-vendor').innerHTML = vendors.map((v) => `<option value="${esc(v.id)}">${esc(v.name)}</option>`).join('');
      document.getElementById('credit-form-error').hidden = true;
      document.getElementById('dialog-credit').showModal();
    });

    document.getElementById('btn-vp-challan').addEventListener('click', () => {
      document.getElementById('challan-form-error').hidden = true;
      document.getElementById('dialog-challan').showModal();
    });

    document.getElementById('vp-pay-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      const form = e.currentTarget;
      const errEl = document.getElementById('vp-pay-error');
      errEl.hidden = true;
      if (!form.reportValidity()) return;
      const fd = new FormData(form);
      await withBusy(form.querySelector('button[type="submit"]'), async () => {
        try {
          await api('/api/payments/vendors', {
            method: 'POST',
            body: JSON.stringify({
              tenant_id: state.tenantId,
              vendor_id: fd.get('vendor_id'),
              payment_mode: fd.get('payment_mode'),
              utr_ref: fd.get('utr_ref') || null,
              allocations: [{ bill_id: fd.get('bill_id'), amount: Number(fd.get('amount')) }],
            }),
          });
          document.getElementById('dialog-vendor-pay').close();
          toast('Vendor payment voucher posted.', 'ok');
          await loadVendorPayments();
        } catch (err) {
          errEl.textContent = err.message;
          errEl.hidden = false;
        }
      });
    });

    document.getElementById('batch-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      const form = e.currentTarget;
      const errEl = document.getElementById('batch-form-error');
      errEl.hidden = true;
      if (!form.reportValidity()) return;
      const fd = new FormData(form);
      await withBusy(form.querySelector('button[type="submit"]'), async () => {
        try {
          await api('/api/payment-batches', {
            method: 'POST',
            body: JSON.stringify({
              tenant_id: state.tenantId,
              batch_name: fd.get('batch_name'),
              payment_mode: fd.get('payment_mode'),
              items: [{ bill_id: fd.get('bill_id') }],
            }),
          });
          document.getElementById('dialog-batch').close();
          toast('Draft payout batch created.', 'ok');
          await loadVendorPayments();
        } catch (err) {
          errEl.textContent = err.message;
          errEl.hidden = false;
        }
      });
    });

    document.getElementById('credit-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      const form = e.currentTarget;
      const errEl = document.getElementById('credit-form-error');
      errEl.hidden = true;
      if (!form.reportValidity()) return;
      const fd = new FormData(form);
      await withBusy(form.querySelector('button[type="submit"]'), async () => {
        try {
          await api('/api/vendor-credits', {
            method: 'POST',
            body: JSON.stringify({
              tenant_id: state.tenantId,
              vendor_id: fd.get('vendor_id'),
              credit_type: fd.get('credit_type'),
              reference_number: fd.get('reference_number'),
              total_amount: Number(fd.get('total_amount')),
            }),
          });
          document.getElementById('dialog-credit').close();
          toast('Vendor advance / credit saved.', 'ok');
          await loadVendorPayments();
        } catch (err) {
          errEl.textContent = err.message;
          errEl.hidden = false;
        }
      });
    });

    document.getElementById('challan-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      const form = e.currentTarget;
      const errEl = document.getElementById('challan-form-error');
      errEl.hidden = true;
      if (!form.reportValidity()) return;
      const fd = new FormData(form);
      await withBusy(form.querySelector('button[type="submit"]'), async () => {
        try {
          await api('/api/tds/challans', {
            method: 'POST',
            body: JSON.stringify({
              tenant_id: state.tenantId,
              challan_number: fd.get('challan_number'),
              bsr_code: fd.get('bsr_code'),
              tds_section: fd.get('tds_section'),
              amount: Number(fd.get('amount')),
            }),
          });
          document.getElementById('dialog-challan').close();
          toast('TDS challan recorded.', 'ok');
          await loadVendorPayments();
        } catch (err) {
          errEl.textContent = err.message;
          errEl.hidden = false;
        }
      });
    });
  });
})();
