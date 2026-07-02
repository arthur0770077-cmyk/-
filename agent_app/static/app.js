const state = {
  samples: [],
  currentImage: null,
  role: null,
  datasetsLoaded: false,
  auditLoaded: false,
};

const $ = (id) => document.getElementById(id);

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (!res.ok) throw new Error(await res.text());
  return res.json();
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function enterRole(role) {
  state.role = role;
  $("portal-screen").classList.add("hidden");
  $("app-shell").classList.remove("hidden");
  $("patient-interface").classList.toggle("hidden", role !== "patient");
  $("doctor-interface").classList.toggle("hidden", role !== "doctor");
  $("role-subtitle").textContent =
    role === "patient" ? "患者端：报告整理、解释与复诊提醒" : "医生端：患者指标复核与随访计划调整";

  if (role === "patient") loadFollowups();
  if (role === "doctor") {
    loadReviews();
    loadDoctorFollowups();
  }
}

function showPortal() {
  state.role = null;
  $("portal-screen").classList.remove("hidden");
  $("app-shell").classList.add("hidden");
  closeSettings();
}

function riskLabel(level) {
  return { low: "低风险", medium: "中风险", high: "高风险", red: "红旗风险" }[level] || level;
}

function statusLabel(status) {
  return { normal: "正常", high: "升高", low: "降低", unknown: "未标注" }[status] || status;
}

function labelForEngine(engine) {
  return engine === "sample_ocr_fallback" ? "样例OCR降级" : engine;
}

function extractValueFromLine(line) {
  const valueMatch =
    line.match(/(?:^|[\s:：])([-+]?\d+(?:\.\d+)?)(?=\s*(?:10\^9\/L|10\*9\/L|g\/L|U\/L|umol\/L|mmol\/L|%|mg\/L|ng\/mL|$))/i) ||
    line.match(/(?:^|[\s:：])([-+]?\d+(?:\.\d+)?)/);
  if (!valueMatch) return null;
  const raw = valueMatch[1] || valueMatch[0].trim();
  const index = line.indexOf(raw, Math.max(0, valueMatch.index));
  return { raw, index };
}

function parseReportRows(text) {
  return text
    .split(/\n+/)
    .map((line) => line.trim())
    .filter(Boolean)
    .map((line) => {
      const valueMatch = extractValueFromLine(line);
      if (!valueMatch) return null;
      const before = line.slice(0, valueMatch.index).trim();
      const after = line.slice(valueMatch.index + valueMatch.raw.length).trim();
      const unit = after.replace(/[↑↓]/g, "").trim().split(/\s+/).slice(0, 2).join(" ");
      const abnormal = line.includes("↑") ? "high" : line.includes("↓") ? "low" : "unknown";
      return {
        name: before || "未命名指标",
        value: valueMatch.raw,
        unit,
        abnormal,
      };
    })
    .filter(Boolean);
}

function rowTemplate(row = {}) {
  const abnormal = row.abnormal || "unknown";
  return `
    <tr>
      <td><input class="metric-name" value="${escapeHtml(row.name || "")}" placeholder="如 ALT 谷丙转氨酶" /></td>
      <td><input class="metric-value" value="${escapeHtml(row.value || "")}" placeholder="数值" /></td>
      <td><input class="metric-unit" value="${escapeHtml(row.unit || "")}" placeholder="单位" /></td>
      <td>
        <select class="metric-abnormal">
          <option value="unknown"${abnormal === "unknown" ? " selected" : ""}>未标注</option>
          <option value="normal"${abnormal === "normal" ? " selected" : ""}>正常</option>
          <option value="high"${abnormal === "high" ? " selected" : ""}>升高</option>
          <option value="low"${abnormal === "low" ? " selected" : ""}>降低</option>
        </select>
      </td>
      <td><button class="remove-row" title="删除" aria-label="删除指标">×</button></td>
    </tr>
  `;
}

function setTableRows(rows) {
  $("metric-table-body").innerHTML = rows.length ? rows.map(rowTemplate).join("") : rowTemplate();
}

function getTableRows() {
  return [...document.querySelectorAll("#metric-table-body tr")]
    .map((tr) => ({
      name: tr.querySelector(".metric-name").value.trim(),
      value: tr.querySelector(".metric-value").value.trim(),
      unit: tr.querySelector(".metric-unit").value.trim(),
      abnormal: tr.querySelector(".metric-abnormal").value,
    }))
    .filter((row) => row.name && row.value);
}

function tableRowsToReportText(rows) {
  return rows
    .map((row) => {
      const flag = row.abnormal === "high" ? " ↑" : row.abnormal === "low" ? " ↓" : "";
      return `${row.name} ${row.value} ${row.unit}${flag}`;
    })
    .join("\n");
}

function fillSample(sample) {
  if (!sample) return;
  $("patient-name").value = sample.patient.name;
  $("patient-age").value = sample.patient.age;
  $("patient-sex").value = sample.patient.sex;
  $("patient-symptoms").value = sample.patient.symptoms;
  setTableRows(parseReportRows(sample.report_text));
}

function currentPatient() {
  return {
    name: $("patient-name").value,
    age: Number($("patient-age").value || 0),
    sex: $("patient-sex").value,
    symptoms: $("patient-symptoms").value,
  };
}

async function refreshOcrStatus() {
  try {
    const status = await api("/api/ocr/status");
    $("ocr-status").textContent = labelForEngine(status.preferred);
    $("ocr-detail").textContent =
      status.available.length > 0
        ? `已检测到本地OCR：${status.available.join("、")}。识别后仍需人工核对原文和表格。`
        : "未检测到本地OCR引擎，识别时会使用样例OCR回填，并要求人工核对。";
  } catch {
    $("ocr-status").textContent = "OCR未知";
    $("ocr-detail").textContent = "OCR状态检测失败，请确认本地服务正常。";
  }
}

async function runOcr() {
  const sampleId = $("sample-select").value;
  $("ocr-status").textContent = "识别中";
  $("ocr-detail").textContent = "正在调用本地OCR引擎并转换为结构化指标。";
  const result = await api("/api/ocr", {
    method: "POST",
    body: JSON.stringify({
      sampleId,
      imageName: state.currentImage?.name || "未选择图片",
      imageData: state.currentImage?.dataUrl || "",
      patient: currentPatient(),
    }),
  });

  $("patient-name").value = result.patient.name || $("patient-name").value;
  $("patient-age").value = result.patient.age || $("patient-age").value;
  $("patient-sex").value = result.patient.sex || $("patient-sex").value;
  $("patient-symptoms").value = result.patient.symptoms || $("patient-symptoms").value;
  setTableRows(result.rows?.length ? result.rows : parseReportRows(result.text));

  $("ocr-status").textContent = result.engine === "sample_ocr_fallback" ? "样例OCR回填" : "OCR已完成";
  const confidence = result.confidence ? `，平均置信度 ${Math.round(result.confidence * 100)}%` : "";
  $("ocr-detail").textContent = `${result.message} 引擎：${labelForEngine(result.engine)}${confidence}。请核对识别原文和表格后再生成解读。`;
  $("ocr-review").classList.remove("hidden");
  $("ocr-raw-text").value = result.text || "";
  $("ocr-confidence").textContent = result.confidence ? `置信度 ${Math.round(result.confidence * 100)}%` : "需人工核对";
}

async function applyOcrText() {
  const text = $("ocr-raw-text").value.trim();
  if (!text) {
    $("ocr-detail").textContent = "识别原文为空，无法重建表格。";
    return;
  }
  const result = await api("/api/parse-text", {
    method: "POST",
    body: JSON.stringify({ text }),
  });
  setTableRows(result.rows?.length ? result.rows : parseReportRows(text));
  $("ocr-detail").textContent = `已按校对后的识别原文重建表格，共 ${getTableRows().length} 项。`;
}

async function analyze() {
  const rows = getTableRows();
  if (!rows.length) {
    $("risk-summary").className = "empty-state";
    $("risk-summary").textContent = "请先上传图片识别，或在指标表中录入至少一项结果。";
    return;
  }

  const result = await api("/api/analyze", {
    method: "POST",
    body: JSON.stringify({ patient: currentPatient(), reportText: tableRowsToReportText(rows) }),
  });
  renderResult(result);
  loadFollowups();
  loadHistory(currentPatient().name);
}

function renderResult(result) {
  $("task-id").textContent = result.review_task ? "已生成医生审核单" : "无需医生审核";
  const risk = result.risk;
  const red = risk.red_flags?.length ? `<div>红旗提示：${escapeHtml(risk.red_flags.join("；"))}</div>` : "";
  $("risk-summary").className = `risk-card risk-${risk.risk_level}`;
  $("risk-summary").innerHTML = `
    <strong>${riskLabel(risk.risk_level)}</strong>
    <div>风险分：${risk.risk_score}；${risk.requires_review ? "需要医生复核后再用于患者沟通" : "可按常规随访展示"}</div>
    ${red}
    <div>${escapeHtml(result.followup.title)}，截止日期：${escapeHtml(result.followup.due_date)}</div>
  `;
  renderHandoff(result);
  $("explanations").innerHTML = `
    <table>
      <thead>
        <tr>
          <th>指标</th>
          <th>结果</th>
          <th>参考范围</th>
          <th>状态</th>
          <th>解释</th>
        </tr>
      </thead>
      <tbody>
        ${result.explanations
          .map(
            (item) => `
          <tr>
            <td><strong>${escapeHtml(item.name)}</strong><br/><span class="muted">${escapeHtml(item.code)}</span></td>
            <td>${escapeHtml(item.value)}${escapeHtml(item.unit)}</td>
            <td>${escapeHtml(item.reference)}</td>
            <td><span class="tag ${escapeHtml(item.status)}">${statusLabel(item.status)}</span></td>
            <td>${escapeHtml(item.message)}<br/><span class="muted">来源：${escapeHtml(item.source)}</span></td>
          </tr>
        `
          )
          .join("")}
      </tbody>
    </table>
  `;
  $("safety-boundary").classList.remove("hidden");
  $("safety-boundary").innerHTML = `<strong>医学边界提示：</strong>${escapeHtml(
    result.safety_notice
  )} 红旗风险、严重异常、特殊人群或低置信度输出应由医生审核后再用于复诊沟通。`;
}

function renderHandoff(result) {
  const reviewBlock = result.review_task
    ? `
      <article class="handoff-card">
        <strong>医生审核单</strong>
        <span>${escapeHtml(result.review_task.case_no)}</span>
        <div>${escapeHtml(result.review_task.reason)}；状态：${escapeHtml(result.review_task.status)}</div>
      </article>
    `
    : `
      <article class="handoff-card">
        <strong>医生审核</strong>
        <span>未触发强制复核</span>
        <div>当前风险等级允许直接展示随访提醒，但仍可由线下医生复核。</div>
      </article>
    `;
  $("handoff-summary").classList.remove("hidden");
  $("handoff-summary").innerHTML = `
    ${reviewBlock}
    <article class="handoff-card">
      <strong>复诊随访单</strong>
      <span>${escapeHtml(result.followup.follow_id)}</span>
      <div>${escapeHtml(result.followup.title)}；截止日期：${escapeHtml(result.followup.due_date)}</div>
    </article>
  `;
}

async function loadReviews() {
  const reviews = await api("/api/reviews");
  $("review-list").innerHTML =
    reviews.length === 0
      ? '<div class="empty-state">暂无待审核任务。患者端运行一次高风险样例后，会自动生成医生复核单。</div>'
      : reviews.map(reviewTemplate).join("");

  document.querySelectorAll("[data-view-detail]").forEach((btn) => {
    btn.addEventListener("click", () => loadPatientDetail(btn.dataset.viewDetail));
  });
  document.querySelectorAll("[data-submit-review]").forEach((btn) => {
    btn.addEventListener("click", () => submitReview(btn.closest(".review-card"), false));
  });
  document.querySelectorAll("[data-save-draft]").forEach((btn) => {
    btn.addEventListener("click", () => submitReview(btn.closest(".review-card"), true));
  });
}

function reviewTemplate(item) {
  const patient = item.patient || {};
  const review = item.doctor_review || {};
  const abnormal = item.abnormal_items || [];
  return `
    <article class="review-card" data-review-id="${escapeHtml(item.review_id || item.task_id)}">
      <header>
        <div>
          <strong>${escapeHtml(item.case_no || item.review_id || item.task_id)}</strong>
          <div class="review-meta">${escapeHtml(patient.name || item.patient || "模拟患者")} · ${escapeHtml(patient.sex || "")} · ${escapeHtml(patient.age || "")}岁</div>
        </div>
        <span class="tag">${escapeHtml(item.status)}</span>
      </header>
      <div class="review-reason">${riskLabel(item.risk_level)} · 风险分 ${escapeHtml(item.risk_score)} · ${escapeHtml(item.review_reason || "需要复核")}</div>
      <div class="review-focus">
        ${abnormal.length ? abnormal.map((x) => `<span>${escapeHtml(x.name)} ${escapeHtml(x.value)}${escapeHtml(x.unit)} ${statusLabel(x.status)}</span>`).join("") : "<span>未列出异常指标</span>"}
      </div>
      <div class="muted">${escapeHtml(item.summary || "")}</div>

      <div class="review-form">
        <label>
          医生风险判断
          <select class="doctor-risk">
            ${["low", "medium", "high", "red"].map((level) => `<option value="${level}"${(review.risk_level || item.risk_level) === level ? " selected" : ""}>${riskLabel(level)}</option>`).join("")}
          </select>
        </label>
        <label>
          处理结论
          <select class="doctor-decision">
            ${["通过并随访", "调整后通过", "建议线下就诊", "退回补充资料"].map((decision) => `<option${(review.decision || "") === decision ? " selected" : ""}>${decision}</option>`).join("")}
          </select>
        </label>
        <label>
          复查截止日期
          <input class="doctor-due" type="date" value="${escapeHtml(review.due_date || item.proposed_followup?.due_date || "")}" />
        </label>
        <label>
          建议复查项目
          <input class="doctor-tests" value="${escapeHtml(review.tests || "")}" />
        </label>
        <label class="wide-field">
          审核意见
          <textarea class="doctor-opinion" rows="3">${escapeHtml(review.opinion || "")}</textarea>
        </label>
        <label class="wide-field">
          给患者的说明
          <textarea class="doctor-message" rows="3">${escapeHtml(review.patient_message || "")}</textarea>
        </label>
      </div>
      <div class="doctor-actions">
        <button data-view-detail="${escapeHtml(item.review_id || item.task_id)}">查看患者指标详情</button>
        <button data-save-draft="${escapeHtml(item.review_id || item.task_id)}">保存草稿</button>
        <button class="primary" data-submit-review="${escapeHtml(item.review_id || item.task_id)}">提交复核结论</button>
      </div>
    </article>
  `;
}

async function submitReview(card, draft) {
  if (!card) return;
  const payload = {
    reviewId: card.dataset.reviewId,
    draft,
    status: draft ? "已保存草稿" : "已提交审核意见",
    riskLevel: card.querySelector(".doctor-risk").value,
    decision: card.querySelector(".doctor-decision").value,
    dueDate: card.querySelector(".doctor-due").value,
    tests: card.querySelector(".doctor-tests").value,
    opinion: card.querySelector(".doctor-opinion").value,
    patientMessage: card.querySelector(".doctor-message").value,
    reviewer: "课程设计医生端",
  };
  await api("/api/reviews/decision", { method: "POST", body: JSON.stringify(payload) });
  await loadReviews();
  await loadFollowups();
  await loadDoctorFollowups();
}

async function loadPatientDetail(reviewId) {
  const item = await api(`/api/reviews/detail?reviewId=${encodeURIComponent(reviewId)}`);
  const history = await api(`/api/history?patient=${encodeURIComponent(item.patient?.name || "")}`);
  $("patient-detail-panel").classList.remove("hidden");
  $("patient-detail-content").innerHTML = detailTemplate(item, history);
  $("patient-detail-panel").scrollIntoView({ behavior: "smooth", block: "start" });
}

function detailTemplate(item, history = []) {
  const patient = item.patient || {};
  const context = item.patient_context || {};
  const allItems = item.all_items || [];
  return `
    <div class="detail-grid">
      <section class="detail-block">
        <h3>患者情况</h3>
        <dl>
          <div><dt>姓名</dt><dd>${escapeHtml(patient.name || "")}</dd></div>
          <div><dt>年龄/性别</dt><dd>${escapeHtml(patient.age || "")}岁 / ${escapeHtml(patient.sex || "")}</dd></div>
          <div><dt>症状病史</dt><dd>${escapeHtml(context.symptoms || patient.symptoms || "未填写")}</dd></div>
          <div><dt>复核原因</dt><dd>${escapeHtml(item.review_reason || "")}</dd></div>
        </dl>
      </section>
      <section class="detail-block">
        <h3>红旗与风险</h3>
        <div class="risk-card risk-${escapeHtml(item.risk_level)}">
          <strong>${riskLabel(item.risk_level)}</strong>
          <div>风险分：${escapeHtml(item.risk_score)}</div>
          <div>${(item.red_flags || []).length ? escapeHtml(item.red_flags.join("；")) : "未触发红旗症状或红旗阈值"}</div>
        </div>
      </section>
    </div>
    <section class="detail-block">
      <h3>全部指标</h3>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>指标</th>
              <th>结果</th>
              <th>参考范围</th>
              <th>状态</th>
              <th>解释</th>
            </tr>
          </thead>
          <tbody>
            ${allItems
              .map(
                (x) => `
              <tr>
                <td><strong>${escapeHtml(x.name)}</strong><br/><span class="muted">${escapeHtml(x.code)}</span></td>
                <td>${escapeHtml(x.value)}${escapeHtml(x.unit)}</td>
                <td>${escapeHtml(x.reference)}</td>
                <td><span class="tag ${escapeHtml(x.status)}">${statusLabel(x.status)}</span></td>
                <td>${escapeHtml(x.message)}</td>
              </tr>
            `
              )
              .join("")}
          </tbody>
        </table>
      </div>
    </section>
    <section class="detail-block">
      <h3>原始报告文本</h3>
      <pre class="raw-report">${escapeHtml(context.raw_text || "未保存原始文本")}</pre>
    </section>
    <section class="detail-block">
      <h3>历史趋势</h3>
      ${historyTemplate(history)}
    </section>
  `;
}

async function loadFollowups() {
  const items = await api("/api/followups");
  $("followup-list").innerHTML =
    items.length === 0
      ? '<div class="empty-state">暂无随访任务。完成一次分析后会自动生成。</div>'
      : items.map(followupTemplate).join("");
  document.querySelectorAll("[data-submit-feedback]").forEach((btn) => {
    btn.addEventListener("click", () => submitFollowupFeedback(btn.closest(".task-card")));
  });
}

async function loadDoctorFollowups() {
  const target = $("doctor-followup-list");
  if (!target) return;
  const items = await api("/api/followups");
  const ordered = [...items].sort((a, b) => {
    const overdueDelta = Number(Boolean(b.overdue)) - Number(Boolean(a.overdue));
    if (overdueDelta) return overdueDelta;
    return String(a.due_date || "").localeCompare(String(b.due_date || ""));
  });
  target.innerHTML =
    ordered.length === 0
      ? '<div class="empty-state">暂无随访任务。患者端完成一次报告解读后会生成复诊随访单。</div>'
      : ordered.map(doctorFollowupTemplate).join("");
}

function followupTemplate(item) {
  const disabled = item.status === "已反馈" ? " disabled" : "";
  const overdue = item.overdue ? '<span class="tag overdue">逾期</span>' : "";
  return `
    <article class="task-card followup-card" data-follow-id="${escapeHtml(item.follow_id || item.task_id)}">
      <header>
        <strong>${escapeHtml(item.owner)} · ${escapeHtml(item.title)}</strong>
        <span><span class="tag">${escapeHtml(item.priority)}</span>${overdue}</span>
      </header>
      <div>截止日期：${escapeHtml(item.due_date)}；状态：${escapeHtml(item.status)}</div>
      <div class="feedback-questions">
        ${item.questions
          .map(
            (q, idx) => `
          <label>
            <input type="checkbox" class="feedback-answer" value="${escapeHtml(q)}"${disabled} />
            ${escapeHtml(q)}
          </label>
        `
          )
          .join("")}
      </div>
      <label>
        新增不适/补充说明
        <textarea class="feedback-note" rows="2"${disabled}>${escapeHtml(item.feedback?.note || item.feedback?.new_symptoms || "")}</textarea>
      </label>
      <label class="check-line">
        <input type="checkbox" class="feedback-completed"${item.feedback?.completed ? " checked" : ""}${disabled} />
        已完成线下复查或医生沟通
      </label>
      <button data-submit-feedback="${escapeHtml(item.follow_id || item.task_id)}"${disabled}>提交随访反馈</button>
      <small class="muted">${escapeHtml(item.follow_id || item.task_id)} · ${escapeHtml(item.created_at || "")}</small>
    </article>
  `;
}

function doctorFollowupTemplate(item) {
  const feedback = item.feedback || null;
  const overdue = item.overdue ? '<span class="tag overdue">逾期</span>' : "";
  const feedbackTag = feedback ? '<span class="tag normal">已反馈</span>' : '<span class="tag">未反馈</span>';
  const answers = feedback?.answers?.length ? feedback.answers.join("；") : "暂无勾选反馈";
  return `
    <article class="task-card doctor-reminder-card">
      <header>
        <div>
          <strong>${escapeHtml(item.owner || "模拟患者")}</strong>
          <small>${escapeHtml(item.follow_id || item.task_id || "")}</small>
        </div>
        <span>${overdue}${feedbackTag}</span>
      </header>
      <div>${escapeHtml(item.title || "随访任务")}；截止日期：${escapeHtml(item.due_date || "")}</div>
      <div class="muted">状态：${escapeHtml(item.status || "")}；优先级：${escapeHtml(item.priority || "")}</div>
      <div class="feedback-note-view">
        <strong>患者反馈</strong>
        <span>${escapeHtml(feedback?.note || feedback?.new_symptoms || "尚未提交补充说明")}</span>
        <small>${escapeHtml(answers)}</small>
      </div>
    </article>
  `;
}

async function submitFollowupFeedback(card) {
  if (!card) return;
  const answers = [...card.querySelectorAll(".feedback-answer:checked")].map((el) => el.value);
  const payload = {
    followId: card.dataset.followId,
    completed: card.querySelector(".feedback-completed")?.checked,
    note: card.querySelector(".feedback-note")?.value || "",
    newSymptoms: card.querySelector(".feedback-note")?.value || "",
    answers,
  };
  await api("/api/followups/feedback", { method: "POST", body: JSON.stringify(payload) });
  await loadFollowups();
  await loadDoctorFollowups();
  await loadHistory(currentPatient().name);
}

async function loadHistory(patientName = "") {
  const history = await api(`/api/history?patient=${encodeURIComponent(patientName || "")}`);
  $("history-list").innerHTML = historyTemplate(history);
}

function historyTemplate(history) {
  if (!history.length) {
    return '<div class="empty-state">暂无历史记录。完成一次报告解读后会自动生成趋势。</div>';
  }
  const ordered = [...history].sort((a, b) => String(a.created_at || "").localeCompare(String(b.created_at || "")));
  return `
    ${metricTrendTemplate(ordered)}
    <div class="history-strip">
      ${ordered
        .slice(0, 8)
        .map((item) => {
          const abnormal = (item.explanations || []).filter((x) => x.status !== "normal");
          return `
          <article class="history-card">
            <strong>${escapeHtml((item.created_at || "").slice(0, 10))}</strong>
            <span class="tag ${escapeHtml(item.risk?.risk_level || "")}">${riskLabel(item.risk?.risk_level)}</span>
            <div>风险分：${escapeHtml(item.risk?.risk_score ?? "")}</div>
            <small>${escapeHtml(abnormal.slice(0, 3).map((x) => `${x.code}:${x.value}${x.unit}`).join("；") || "未见异常")}</small>
          </article>
        `;
        })
        .join("")}
    </div>
  `;
}

function metricTrendTemplate(history) {
  const groups = new Map();
  history.forEach((entry) => {
    (entry.explanations || []).forEach((item) => {
      const value = Number(item.value);
      if (!Number.isFinite(value)) return;
      const key = item.code || item.name;
      if (!groups.has(key)) {
        groups.set(key, { code: item.code, name: item.name, unit: item.unit, values: [], abnormal: 0 });
      }
      const group = groups.get(key);
      group.values.push({
        value,
        date: String(entry.created_at || "").slice(0, 10),
        status: item.status,
      });
      if (item.status !== "normal") group.abnormal += 1;
    });
  });

  const trends = [...groups.values()]
    .filter((group) => group.values.length >= 1)
    .sort((a, b) => b.abnormal - a.abnormal || b.values.length - a.values.length)
    .slice(0, 4);

  if (!trends.length) return "";

  return `
    <div class="trend-board">
      ${trends.map(metricMiniChart).join("")}
    </div>
  `;
}

function metricMiniChart(group) {
  const values = group.values;
  const nums = values.map((x) => x.value);
  const min = Math.min(...nums);
  const max = Math.max(...nums);
  const span = max - min || 1;
  const width = 160;
  const height = 56;
  const points = values
    .map((item, idx) => {
      const x = values.length === 1 ? width / 2 : (idx / (values.length - 1)) * width;
      const y = height - ((item.value - min) / span) * (height - 12) - 6;
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");
  const latest = values[values.length - 1];
  return `
    <article class="trend-card">
      <header>
        <strong>${escapeHtml(group.code || group.name)}</strong>
        <span>${escapeHtml(latest.value)}${escapeHtml(group.unit || "")}</span>
      </header>
      <svg viewBox="0 0 ${width} ${height}" role="img" aria-label="${escapeHtml(group.name)}趋势">
        <polyline points="${points}" fill="none" stroke="currentColor" stroke-width="2.5" />
        ${values
          .map((item, idx) => {
            const x = values.length === 1 ? width / 2 : (idx / (values.length - 1)) * width;
            const y = height - ((item.value - min) / span) * (height - 12) - 6;
            return `<circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="3" class="${escapeHtml(item.status || "unknown")}" />`;
          })
          .join("")}
      </svg>
      <small>${escapeHtml(values[0].date)} 至 ${escapeHtml(latest.date)}；范围 ${escapeHtml(min)}-${escapeHtml(max)}${escapeHtml(group.unit || "")}</small>
    </article>
  `;
}

async function loadDatasets() {
  const datasets = await api("/api/datasets");
  $("dataset-list").innerHTML = datasets
    .map(
      (item) => `
      <article class="dataset">
        <strong>${escapeHtml(item.name)}</strong>
        <span class="tag">${escapeHtml(item.kind)}</span>
        <div>${escapeHtml(item.fit_for_agent)}</div>
        <small class="muted">${escapeHtml(item.access_status)}</small>
        <a href="${escapeHtml(item.source_url)}" target="_blank" rel="noreferrer">${escapeHtml(item.source_url)}</a>
        <small>${escapeHtml(item.notes)}</small>
      </article>
    `
    )
    .join("");
  state.datasetsLoaded = true;
}

async function loadAudit() {
  const events = await api("/api/audit");
  $("audit-list").innerHTML =
    events.length === 0
      ? '<div class="empty-state">暂无审计事件。完成 OCR、报告解读或医生复核后会出现在这里。</div>'
      : events
          .map(
            (item) => `
        <article class="audit-event">
          <strong>${escapeHtml(item.action)}</strong>
          <span>${escapeHtml(item.time)} · ${escapeHtml(item.actor)}</span>
          <div>${escapeHtml(item.target)} ${item.detail ? "· " + escapeHtml(item.detail) : ""}</div>
        </article>
      `
          )
          .join("");
  state.auditLoaded = true;
}

async function openSettings() {
  $("settings-backdrop").classList.remove("hidden");
  $("settings-panel").classList.remove("hidden");
  if (!state.datasetsLoaded) await loadDatasets();
  if (!state.auditLoaded) await loadAudit();
}

function closeSettings() {
  $("settings-backdrop").classList.add("hidden");
  $("settings-panel").classList.add("hidden");
}

function switchSettingsView(view) {
  document.querySelectorAll(".settings-view").forEach((el) => el.classList.remove("active"));
  document.querySelectorAll(".settings-tab").forEach((el) => el.classList.remove("active"));
  $(`settings-${view}`).classList.add("active");
  document.querySelector(`[data-settings-view="${view}"]`).classList.add("active");
  if (view === "audit") loadAudit();
}

function clearPatientInput() {
  setTableRows([]);
  $("risk-summary").className = "empty-state";
  $("risk-summary").textContent = "等待分析结果";
  $("handoff-summary").classList.add("hidden");
  $("handoff-summary").innerHTML = "";
  $("explanations").innerHTML = "";
  $("safety-boundary").classList.add("hidden");
  $("task-id").textContent = "待分析";
}

function bindEvents() {
  document.querySelectorAll("[data-enter-role]").forEach((btn) => {
    btn.addEventListener("click", () => enterRole(btn.dataset.enterRole));
  });
  $("switch-role-btn").addEventListener("click", showPortal);
  $("settings-btn").addEventListener("click", openSettings);
  $("settings-close-btn").addEventListener("click", closeSettings);
  $("settings-backdrop").addEventListener("click", closeSettings);
  document.querySelectorAll(".settings-tab").forEach((btn) => {
    btn.addEventListener("click", () => switchSettingsView(btn.dataset.settingsView));
  });

  $("sample-select").addEventListener("change", () => {
    fillSample(state.samples.find((sample) => sample.id === $("sample-select").value));
  });
  $("sample-fill-btn").addEventListener("click", () => {
    fillSample(state.samples.find((sample) => sample.id === $("sample-select").value));
  });
  $("report-image-input").addEventListener("change", (event) => {
    const file = event.target.files?.[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      state.currentImage = { name: file.name, dataUrl: reader.result };
      const isPdf = file.type === "application/pdf" || file.name.toLowerCase().endsWith(".pdf");
      $("image-preview").innerHTML = isPdf
        ? `<strong>已选择 PDF 报告</strong><span>${escapeHtml(file.name)}</span>`
        : `<img src="${reader.result}" alt="报告图片预览" />`;
      $("ocr-status").textContent = "已上传";
      $("ocr-detail").textContent = `已选择文件：${file.name}。`;
    };
    reader.readAsDataURL(file);
  });
  $("ocr-btn").addEventListener("click", runOcr);
  $("apply-ocr-text-btn").addEventListener("click", applyOcrText);
  $("add-row-btn").addEventListener("click", () => {
    $("metric-table-body").insertAdjacentHTML("beforeend", rowTemplate());
  });
  $("metric-table-body").addEventListener("click", (event) => {
    if (event.target.classList.contains("remove-row")) {
      event.target.closest("tr").remove();
      if (!document.querySelector("#metric-table-body tr")) setTableRows([]);
    }
  });
  $("analyze-btn").addEventListener("click", analyze);
  $("clear-btn").addEventListener("click", clearPatientInput);
  $("refresh-reviews").addEventListener("click", loadReviews);
  $("detail-close-btn").addEventListener("click", () => {
    $("patient-detail-panel").classList.add("hidden");
  });
}

async function init() {
  bindEvents();
  state.samples = await api("/api/sample-reports");
  $("sample-select").innerHTML = state.samples.map((sample) => `<option value="${sample.id}">${escapeHtml(sample.name)}</option>`).join("");
  fillSample(state.samples[1] || state.samples[0]);
  refreshOcrStatus();
  loadHistory($("patient-name").value);
}

init().catch((err) => {
  console.error(err);
  $("portal-screen").insertAdjacentHTML("beforeend", '<div class="empty-state">系统初始化失败，请确认本地服务已启动。</div>');
});
