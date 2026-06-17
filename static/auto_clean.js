// ═══════════════════════ 自动清洗前端 ═══════════════════════

const S = {
    analysis: null,          // 分析结果 {summary, items, features, ...}
    reviewItems: [],         // 所有待审核项 (从 analysis.items 复制)
    approvedItems: [],       // 已审核通过的项
    rejectedIndices: new Set(), // 已拒绝的项索引
    currentStep: 1,          // 当前步骤
    selectedItemIdx: -1,     // 当前预览的项
    chart: null,             // 预览图表实例
    applied: false,          // 是否已应用
};

const TYPE_LABELS = { idle: '停顿', jitter: '抖动', failure: '失败 Ep' };
const TYPE_BADGES = { idle: 'idle', jitter: 'jitter', failure: 'failure' };

// ═══════════════════════ Helpers ═══════════════════════

function $(id) { return document.getElementById(id); }

async function post(url, data) {
    const resp = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(data),
    });
    return resp.json();
}

async function get(url) {
    const resp = await fetch(url);
    return resp.json();
}

function toast(msg, type = 'info') {
    const el = document.createElement('div');
    el.className = `toast ${type}`;
    el.textContent = msg;
    $('toast-container').appendChild(el);
    setTimeout(() => el.remove(), 3000);
}

// ═══════════════════════ Step Navigation ═══════════════════════

function setStep(n) {
    S.currentStep = n;
    ['step1', 'step2', 'step3'].forEach((id, i) => {
        const el = $(id + '-label');
        el.classList.remove('active', 'done');
        if (i + 1 < n) el.classList.add('done');
        else if (i + 1 === n) el.classList.add('active');
        $('panel-' + id).style.display = (i + 1 === n) ? '' : 'none';
    });
}

function goToStep1() { setStep(1); }
function goToStep2() { setStep(2); renderReviewList(); }
function goToStep3() { setStep(3); renderApplySummary(); }

// ═══════════════════════ Step 1: Analysis ═══════════════════════

async function runAnalysis() {
    const btn = $('btn-analyze');
    btn.disabled = true;
    btn.textContent = '分析中...';
    $('analyze-status').textContent = '正在分析全部 episode...';
    $('analyze-progress-bar').style.display = '';
    $('analyze-progress-fill').style.width = '30%';

    try {
        const scope = $('analyze-scope').value;
        const body = {};
        if (scope === 'selected') {
            // 从 sessionStorage 获取已选中的 episode (跨页面)
            const selEps = JSON.parse(sessionStorage.getItem('auto_clean_sel_eps') || '[]');
            if (selEps.length > 0) body.episode_indices = selEps;
        }

        $('analyze-progress-fill').style.width = '60%';
        const result = await post('/api/auto/analyze', body);
        $('analyze-progress-fill').style.width = '100%';

        if (result.error) {
            toast(result.error, 'error');
            $('analyze-status').textContent = '分析失败: ' + result.error;
            return;
        }

        S.analysis = result;
        S.reviewItems = result.items.map((item, i) => ({ ...item, _idx: i, _status: null }));
        S.approvedItems = [];
        S.rejectedIndices = new Set();

        // Display summary
        const s = result.summary;
        $('sum-idle').textContent = s.idle || 0;
        $('sum-jitter').textContent = s.jitter || 0;
        $('sum-failure').textContent = s.failure || 0;

        const total = (s.idle || 0) + (s.jitter || 0) + (s.failure || 0);
        $('analyze-status').textContent =
            `分析完成: ${result.total_episodes_analyzed} 个 episode, 发现 ${total} 个问题`;
        $('analyze-results').style.display = '';
        $('model-used').textContent =
            `检测模式: ${result.model_used === 'supervised' ? '监督学习模型' : '规则+无监督'}`;

        if (total === 0) {
            toast('未发现需要处理的问题', 'success');
        } else {
            toast(`发现 ${total} 个问题, 请进入审核`, 'info');
        }
    } catch (e) {
        toast('分析失败: ' + (e.message || e), 'error');
        $('analyze-status').textContent = '分析失败';
    } finally {
        btn.disabled = false;
        btn.textContent = '开始自动分析';
        setTimeout(() => {
            $('analyze-progress-bar').style.display = 'none';
            $('analyze-progress-fill').style.width = '0%';
        }, 1000);
    }
}

// ═══════════════════════ Step 2: Review ═══════════════════════

function renderReviewList() {
    const container = $('review-list');
    const items = S.reviewItems;

    if (!items.length) {
        container.innerHTML = '<div style="text-align:center;color:#aaa;padding:40px">没有检测到需要处理的问题</div>';
        return;
    }

    let html = '';
    const grouped = { idle: [], jitter: [], failure: [] };
    items.forEach((item, i) => {
        const type = item.type || 'unknown';
        if (grouped[type]) grouped[type].push({ ...item, _displayIdx: i });
    });

    for (const [type, group] of Object.entries(grouped)) {
        if (!group.length) continue;
        html += `<div style="font-size:11px;color:#999;padding:6px 0 4px">${TYPE_LABELS[type] || type} (${group.length})</div>`;
        for (const item of group) {
            const status = item._status;
            const statusHTML = status
                ? `<span class="rv-status ${status}">${status === 'approved' ? '已接受' : '已拒绝'}</span>`
                : '';
            const selCls = S.selectedItemIdx === item._displayIdx ? ' selected' : '';
            html += `<div class="rv-item${selCls}" id="rv-${item._displayIdx}" onclick="previewItem(${item._displayIdx})">
                <span class="rv-badge ${TYPE_BADGES[type] || ''}">${TYPE_LABELS[type] || type}</span>
                <div class="rv-info">
                    <div class="rv-title">Ep ${item.episode_index} ${item.start_frame !== undefined ? `帧 ${item.start_frame}-${item.end_frame}` : ''}</div>
                    <div class="rv-detail">${item.reason || ''} ${item.confidence !== undefined ? `(置信度 ${(item.confidence*100).toFixed(0)}%)` : ''}</div>
                </div>
                <div class="rv-actions">
                    ${statusHTML}
                    ${!status ? `<button class="btn btn-success btn-sm" onclick="event.stopPropagation();acceptItem(${item._displayIdx})">接受</button>
                    <button class="btn btn-danger btn-sm" onclick="event.stopPropagation();rejectItem(${item._displayIdx})">拒绝</button>` : ''}
                </div>
            </div>`;
        }
    }
    container.innerHTML = html;

    // Update progress
    const reviewed = items.filter(i => i._status).length;
    $('review-progress').textContent = `${reviewed}/${items.length} 已审核`;
}

function previewItem(idx) {
    S.selectedItemIdx = idx;
    const item = S.reviewItems[idx];
    if (!item) return;

    // Highlight in list
    document.querySelectorAll('.rv-item').forEach(el => el.classList.remove('selected'));
    const el = $('rv-' + idx);
    if (el) el.classList.add('selected');

    $('chart-placeholder').style.display = 'none';

    // Build preview chart
    buildPreviewChart(item);
}

function buildPreviewChart(item) {
    const canvas = $('preview-canvas');
    if (!canvas) return;
    const ctx = canvas.getContext('2d');

    if (S.chart) { S.chart.destroy(); S.chart = null; }

    // For episode-level items (failure), show nothing on chart yet
    if (item.type === 'failure') {
        $('chart-placeholder').style.display = '';
        $('chart-placeholder').textContent = `Ep ${item.episode_index}\n综合评分: ${item.score}\n${item.reason}`;
        return;
    }

    // Fetch episode data for chart
    fetch(`/api/episode/${item.episode_index}`)
        .then(r => r.json())
        .then(data => {
            if (!data.frames || !data.frames.length) return;
            const frames = data.frames;
            const labels = frames.map(f => f.frame_index);
            const state = frames.map(f => f.state);
            if (!state.length || !state[0]) return;

            const nJoints = state[0].length;
            const datasets = [];
            const colors = ['#e6194b', '#3cb44b', '#4363d8', '#f58231', '#911eb4', '#42d4f4'];

            for (let j = 0; j < Math.min(4, nJoints); j++) {
                datasets.push({
                    label: `关节 ${j}`,
                    data: state.map(s => (s && j < s.length) ? s[j] : null),
                    borderColor: colors[j % colors.length],
                    backgroundColor: 'transparent',
                    borderWidth: 1.5,
                    pointRadius: 0,
                    tension: 0,
                });
            }

            S.chart = new Chart(ctx, {
                type: 'line',
                data: { labels, datasets },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    plugins: {
                        legend: { position: 'top', labels: { boxWidth: 12, font: { size: 10 } } },
                        annotation: {
                            annotations: {
                                highlightBox: {
                                    type: 'box',
                                    xMin: item.start_frame,
                                    xMax: item.end_frame,
                                    backgroundColor: item.type === 'jitter'
                                        ? 'rgba(231,76,60,0.15)' : 'rgba(243,156,18,0.15)',
                                    borderColor: item.type === 'jitter'
                                        ? 'rgba(231,76,60,0.5)' : 'rgba(243,156,18,0.5)',
                                    borderWidth: 1,
                                },
                            },
                        },
                    },
                    scales: {
                        x: { title: { display: true, text: '帧', font: { size: 10 } } },
                        y: { title: { display: true, text: '关节值', font: { size: 10 } } },
                    },
                },
            });
        })
        .catch(() => {
            $('chart-placeholder').style.display = '';
            $('chart-placeholder').textContent = '无法加载 episode 数据';
        });
}

function acceptItem(idx) {
    const item = S.reviewItems[idx];
    if (!item) return;
    item._status = 'approved';
    S.approvedItems.push(item);
    renderReviewList();
    toast(`已接受: ${TYPE_LABELS[item.type] || item.type} Ep ${item.episode_index}`, 'success');
}

function rejectItem(idx) {
    const item = S.reviewItems[idx];
    if (!item) return;
    item._status = 'rejected';
    S.rejectedIndices.add(idx);
    // Remove from approved if was there
    S.approvedItems = S.approvedItems.filter(a => a._idx !== idx);
    renderReviewList();
    toast(`已拒绝: ${TYPE_LABELS[item.type] || item.type} Ep ${item.episode_index}`, 'info');
}

function acceptAll() {
    S.reviewItems.forEach((item, i) => {
        if (!item._status) acceptItem(i);
    });
}

function rejectAll() {
    S.reviewItems.forEach((item, i) => {
        if (!item._status) rejectItem(i);
    });
}

// ═══════════════════════ Step 3: Apply ═══════════════════════

function renderApplySummary() {
    const approved = S.approvedItems;
    const summary = { idle: 0, jitter: 0, failure: 0 };
    approved.forEach(item => { summary[item.type] = (summary[item.type] || 0) + 1; });

    let html = `<strong>将执行以下操作:</strong><br>`;
    html += `· 删除停顿段: ${summary.idle || 0} 项<br>`;
    html += `· 平滑抖动段: ${summary.jitter || 0} 项<br>`;
    html += `· 删除失败 Ep: ${summary.failure || 0} 项<br>`;
    html += `<br>共 ${approved.length} 项操作`;
    $('apply-summary').innerHTML = html;

    $('apply-log').innerHTML = approved.map(item =>
        `<div class="log-entry"><span class="act">[${TYPE_LABELS[item.type] || item.type}]</span> Ep ${item.episode_index} ${item.start_frame !== undefined ? `帧 ${item.start_frame}-${item.end_frame}` : ''} — ${item.reason || ''}</div>`
    ).join('');

    $('apply-status').textContent = '';
    $('apply-errors').style.display = 'none';
    $('btn-apply').disabled = false;
}

async function applyAll() {
    if (S.applied) {
        toast('已应用过，请重新分析', 'error');
        return;
    }
    if (!S.approvedItems.length) {
        toast('没有已接受的项', 'error');
        return;
    }

    const btn = $('btn-apply');
    btn.disabled = true;
    btn.textContent = '应用中...';
    $('apply-status').textContent = '正在应用操作...';

    // Build reviewed list for training data
    const reviewed = [];
    S.reviewItems.forEach((item, i) => {
        if (item._status) {
            reviewed.push({
                index: item._idx,
                decision: item._status,
                method: item.method || null,
            });
        }
    });

    try {
        const result = await post('/api/auto/apply', {
            items: S.approvedItems,
            reviewed: reviewed,
        });

        if (result.errors && result.errors.length) {
            $('apply-errors').style.display = '';
            $('apply-errors').innerHTML = '<strong>错误:</strong><br>' +
                result.errors.map(e => `· ${e}`).join('<br>');
        }

        S.applied = true;
        S.approvedItems = [];
        $('apply-status').textContent = `已完成: 成功 ${result.applied} 项`;
        toast(`成功应用 ${result.applied} 项操作`, 'success');

        // Check if we can train
        updateTrainButton();
    } catch (e) {
        toast('应用失败: ' + (e.message || e), 'error');
        $('apply-status').textContent = '应用失败';
    } finally {
        btn.disabled = false;
        btn.textContent = '应用全部操作';
    }
}

// ═══════════════════════ Log & Export ═══════════════════════

async function exportLog() {
    try {
        const fmt = arguments[0] === 'csv' ? 'csv' : 'json';
        const resp = await fetch(`/api/auto/log?format=${fmt}`);
        const text = await resp.text();
        const blob = new Blob([text], { type: fmt === 'csv' ? 'text/csv' : 'application/json' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = `operations_log.${fmt}`;
        a.click();
        URL.revokeObjectURL(url);
        toast(`日志已导出为 ${fmt.toUpperCase()}`, 'success');
    } catch (e) {
        toast('导出失败', 'error');
    }
}

// ═══════════════════════ Model Training ═══════════════════════

async function updateTrainButton() {
    try {
        const status = await get('/api/auto/model_status');
        const btn = $('btn-train');
        const count = status.labeled_count || 0;
        if (count >= 10) {
            btn.disabled = false;
            btn.textContent = `训练分类器 (${count} 条标注)`;
            $('train-status').textContent = status.model_exists
                ? `已有模型, 准确率将在训练后更新`
                : `可训练 (需 ≥10 条, 当前 ${count})`;
        } else {
            btn.disabled = true;
            btn.textContent = `训练分类器 (需 ≥10 条标注, 当前 ${count})`;
            $('train-status').textContent = `标注不足 (${count}/10)`;
        }
    } catch (e) { /* ignore */ }
}

async function trainModel() {
    const btn = $('btn-train');
    btn.disabled = true;
    btn.textContent = '训练中...';
    $('train-status').textContent = '正在训练模型...';

    try {
        const result = await post('/api/auto/train', {});
        if (result.error) {
            toast(result.error, 'error');
            $('train-status').textContent = result.error;
            return;
        }
        $('train-status').textContent =
            `训练完成! 交叉验证准确率: ${(result.accuracy * 100).toFixed(1)}% (${result.n_samples} 样本)`;
        if (result.feature_importance) {
            const top = result.feature_importance.slice(0, 3)
                .map(f => `${f.feature}(${(f.importance*100).toFixed(0)}%)`).join(', ');
            $('train-status').textContent += ` | 重要特征: ${top}`;
        }
        toast('模型训练完成!', 'success');
    } catch (e) {
        toast('训练失败: ' + (e.message || e), 'error');
        $('train-status').textContent = '训练失败';
    } finally {
        btn.disabled = false;
        btn.textContent = '训练分类器';
    }
}

// ═══════════════════════ Init ═══════════════════════

window.addEventListener('DOMContentLoaded', () => {
    // Enable chart annotation plugin if available
    // (For now, the annotation is done via Chart.register if needed)
    updateTrainButton();
});
