// CrossSync web client: Transfer direction, runtime config, upload queue (chunked and streamed),
// file selection and drag-and-drop.
// Loaded as ordered classic scripts that share one global scope; see app.html.

const isMobileApple = isAppleMobile();
let currentDirection = 'downloads';

function currentTarget() {
  return els.dirToPC?.checked ? 'downloads' : 'outbox';
}

function setDirection(target) {
  currentDirection = target;
  if (els.dirToPC) els.dirToPC.checked = target === 'downloads';
  if (els.dirToIphone) els.dirToIphone.checked = target === 'outbox';

  if (target === 'downloads') {
    if (els.transferTitle) els.transferTitle.textContent = '手机照片，直接保存到电脑';
    if (els.directionCopy) {
      els.directionCopy.textContent = runtimeConfig.isHostDevice
        ? '手机上传会直接落到下方保存位置，无需在电脑再次下载。'
        : '选好后会自动传到电脑的接收文件夹，无需再让电脑下载一遍。';
    }
    if (els.dropTitle) els.dropTitle.textContent = '发送到电脑';
    if (els.dropSubtitle) els.dropSubtitle.textContent = '返回本页后立即上传，常亮守护会从这时开始。';
  } else {
    if (els.transferTitle) els.transferTitle.textContent = '把电脑文件放进 iPhone 共享箱';
    if (els.directionCopy) els.directionCopy.textContent = '选择电脑文件，放入 iPhone 共享箱。';
    if (els.dropTitle) els.dropTitle.textContent = '发送到 iPhone';
    if (els.dropSubtitle) els.dropSubtitle.textContent = 'iPhone 打开本页后可在共享箱下载。';
    if (els.pickerNote) els.pickerNote.hidden = true;
  }
}

function renderRuntimeConfig() {
  document.documentElement.classList.toggle('host-device', runtimeConfig.isHostDevice);
  document.documentElement.classList.toggle('config-error', runtimeConfig.configError);
  if (els.downloadsPath) {
    const pathLabel = runtimeConfig.configError
      ? '无法读取保存位置'
      : runtimeConfig.isHostDevice
        ? (runtimeConfig.downloadsDir || '电脑接收文件夹')
        : '由电脑端设置';
    els.downloadsPath.textContent = pathLabel;
    els.downloadsPath.title = runtimeConfig.isHostDevice && !runtimeConfig.configError
      ? (runtimeConfig.downloadsDir || '')
      : '';
  }
  if (els.downloadsPathStatus) {
    els.downloadsPathStatus.textContent = runtimeConfig.configError
      ? '配置请求失败。点击“重新读取”即可重试。'
      : runtimeConfig.isHostDevice
        ? '手机传完后会直接出现在这个文件夹。'
        : '保存位置只能在运行 CrossSync 的电脑上更改。';
  }
  if (els.downloadsFree) {
    els.downloadsFree.textContent = Number.isFinite(runtimeConfig.downloadsFreeBytes)
      ? `可用空间 ${formatBytes(runtimeConfig.downloadsFreeBytes)}`
      : '可用空间暂时无法读取';
  }
  if (els.computerName) {
    const displayName = runtimeConfig.computerName || '这台电脑';
    els.computerName.textContent = displayName;
    els.computerName.title = runtimeConfig.hostname ? `系统名称：${runtimeConfig.hostname}` : '运行 CrossSync 的电脑';
    if (els.computerNameHeading) els.computerNameHeading.textContent = displayName;
  }
  if (els.btnRenameComputer) {
    els.btnRenameComputer.textContent = runtimeConfig.hasDisplayName ? '重命名' : '起个好记的名字';
  }
  if (els.btnChooseDownloads) {
    els.btnChooseDownloads.hidden = !runtimeConfig.configError && !runtimeConfig.canChooseDownloadsDir;
    els.btnChooseDownloads.textContent = runtimeConfig.configError ? '重新读取' : '更改保存位置…';
  }
  renderEnvironmentStatus();
  setDirection(currentDirection);
  renderArea('downloads');
}

async function refreshRuntimeConfig() {
  try {
    const data = await fetchJson('/api/config');
    runtimeConfig.configError = false;
    runtimeConfig.downloadsDir = data.downloads_dir || '';
    runtimeConfig.isHostDevice = Boolean(data.is_host_device);
    runtimeConfig.canChooseDownloadsDir = Boolean(data.can_choose_downloads_dir);
    runtimeConfig.downloadsFreeBytes = Number.isFinite(data.downloads_free_bytes) ? data.downloads_free_bytes : null;
    runtimeConfig.computerName = data.computer_name || '';
    runtimeConfig.hostname = data.hostname || '';
    runtimeConfig.hasDisplayName = Boolean(data.has_display_name);
    runtimeConfig.lanIp = data.lan_ip || '';
    runtimeConfig.requestScheme = data.request_scheme || '';
    runtimeConfig.caCertificateAvailable = Boolean(data.ca_certificate_available);
    renderRuntimeConfig();
  } catch (err) {
    runtimeConfig.configError = true;
    runtimeConfig.isHostDevice = false;
    runtimeConfig.canChooseDownloadsDir = false;
    console.error('[CrossSync] 无法读取运行配置', err);
    renderRuntimeConfig();
  }
}

function showRenameForm(open) {
  if (!els.renameForm) return;
  els.renameForm.hidden = !open;
  if (els.renameError) els.renameError.hidden = true;
  if (open && els.renameInput) {
    els.renameInput.value = runtimeConfig.hasDisplayName ? runtimeConfig.computerName : '';
    els.renameInput.focus();
  }
}

async function renameComputer(name) {
  try {
    const data = await fetchJson('/api/config/display-name', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name }),
    });
    runtimeConfig.computerName = data.computer_name || runtimeConfig.computerName;
    runtimeConfig.hasDisplayName = Boolean(data.has_display_name);
    renderRuntimeConfig();
    showRenameForm(false);
  } catch (err) {
    if (els.renameError) {
      els.renameError.textContent = `没能保存：${describeError(err)}`;
      els.renameError.hidden = false;
    }
  }
}

// Leaving the name empty goes back to the system name.
els.btnRenameComputer?.addEventListener('click', () => showRenameForm(true));
els.btnRenameCancel?.addEventListener('click', () => showRenameForm(false));
els.renameInput?.addEventListener('keydown', (event) => {
  if (event.key === 'Escape') showRenameForm(false);
});
els.renameForm?.addEventListener('submit', (event) => {
  event.preventDefault();
  void renameComputer(els.renameInput?.value.trim() || '');
});

setDirection(currentDirection);
els.dirToPC?.addEventListener('change', () => setDirection('downloads'));
els.dirToIphone?.addEventListener('change', () => setDirection('outbox'));

if (els.chkOpen) {
  els.chkOpen.checked = storeGet(OPEN_KEY) === '1';
  els.chkOpen.addEventListener('change', () => storeSet(OPEN_KEY, els.chkOpen.checked ? '1' : '0'));
}

if (els.chkDateSubdir) {
  els.chkDateSubdir.checked = storeGet(DATE_SUBDIR_KEY) === '1';
  els.chkDateSubdir.addEventListener('change', () => storeSet(DATE_SUBDIR_KEY, els.chkDateSubdir.checked ? '1' : '0'));
}

if (els.chkVerify) {
  els.chkVerify.checked = storeGet(VERIFY_KEY) === '1';
  els.chkVerify.addEventListener('change', () => storeSet(VERIFY_KEY, els.chkVerify.checked ? '1' : '0'));
}

const summaryMeter = new RateMeter();

function summaryLine({ active, completed, failed, uploading, speed, eta }) {
  if (active > 0) {
    const parts = [`正在传输 ${active} 项`];
    if (uploading > 0 && speed > 0) {
      parts.push(`${formatBytes(speed)}/s`);
      if (eta >= 1) parts.push(`还要约 ${formatEta(eta)}`);
    } else {
      parts.push('等待中');
    }
    if (completed > 0) parts.push(`已完成 ${completed} 项`);
    return parts.join(' · ');
  }
  if (failed > 0) return `${failed} 项没传完${completed ? `，${completed} 项已完成` : ''}`;
  return completed > 0 ? `${completed} 项已传完` : '准备传输';
}

function updateSummary() {
  let active = 0;
  let completed = 0;
  let failed = 0;
  let preparing = 0;
  let waiting = 0;
  let uploading = 0;
  let total = 0;
  let uploaded = 0;

  tasks.forEach((task) => {
    if (task.state !== 'cancelled') {
      total += task.size || 0;
      uploaded += task.uploaded || 0;
    }
    if (['preparing', 'active', 'paused', 'finishing'].includes(task.state)) active += 1;
    if (task.state === 'completed') completed += 1;
    if (task.state === 'failed') failed += 1;
    if (task.state === 'preparing') preparing += 1;
    if (task.state === 'paused' || task.waiting) waiting += 1;
    if (['active', 'finishing'].includes(task.state) && !task.waiting) uploading += 1;
  });

  summaryMeter.add(uploaded);
  const speed = uploading > 0 ? summaryMeter.rate() : 0;
  const remaining = Math.max(0, total - uploaded);
  const eta = speed > 0 ? remaining / speed : 0;
  const speedText = uploading > 0 ? `${formatBytes(speed)}/s` : '—';

  if (els.sumActive) els.sumActive.textContent = String(active);
  if (els.sumCompleted) els.sumCompleted.textContent = String(completed);
  if (els.sumFailed) els.sumFailed.textContent = String(failed);
  if (els.sumSpeed) els.sumSpeed.textContent = speedText;
  if (els.sumEta) els.sumEta.textContent = uploading > 0 ? formatEta(eta) : '—';
  titleState.active = active;
  titleState.percent = total > 0 ? Math.min(100, (uploaded / total) * 100) : 0;
  updateDocumentTitle();
  const pct = total > 0 ? Math.min(100, (uploaded / total) * 100) : 0;
  if (els.sumBar) {
    els.sumBar.style.width = `${pct.toFixed(2)}%`;
  }
  if (els.liveSummaryText) els.liveSummaryText.textContent = summaryLine({ active, completed, failed, uploading, speed, eta });
  // Failures need a click, so show them without making people open the details.
  if (els.liveDetails && failed > 0) els.liveDetails.open = true;

  const pickerPreparing = currentWakeMode === 'picker';
  if (els.stagePreparingTitle) els.stagePreparingTitle.textContent = pickerPreparing ? 'iCloud 准备中' : '照片准备';
  if (els.stagePreparingCount) els.stagePreparingCount.textContent = pickerPreparing ? '…' : String(preparing);
  if (els.stagePreparingCopy) {
    els.stagePreparingCopy.textContent = pickerPreparing
      ? 'iOS 正在下载或导出所选原片'
      : preparing > 0 ? '正在建立高速续传任务' : '等待 iOS 返回所选文件';
  }
  if (els.stagePreparingBar) els.stagePreparingBar.style.width = pickerPreparing ? '42%' : preparing > 0 ? '72%' : '0%';
  if (els.stageWaitingCount) els.stageWaitingCount.textContent = String(waiting);
  if (els.stageWaitingCopy) els.stageWaitingCopy.textContent = waiting > 0 ? '网络等待或任务已暂停' : '就绪文件会自动进入高速通道';
  if (els.stageWaitingBar) els.stageWaitingBar.style.width = waiting > 0 ? '68%' : '0%';
  if (els.stageUploadCount) els.stageUploadCount.textContent = String(uploading);
  if (els.stageSpeedInline) els.stageSpeedInline.textContent = uploading > 0 ? ` · ${speedText}` : '';
  if (els.stageUploadCopy) els.stageUploadCopy.textContent = uploading > 0 ? '正在写入电脑保存位置' : completed > 0 ? `${completed} 项已安全保存` : '局域网直写电脑保存位置';
  if (els.stageUploadBar) els.stageUploadBar.style.width = `${pct.toFixed(2)}%`;
  if (els.lanePreparing) {
    els.lanePreparing.dataset.active = String(pickerPreparing || preparing > 0);
    els.lanePreparing.hidden = !(pickerPreparing || preparing > 0);
  }
  if (els.laneWaiting) {
    els.laneWaiting.dataset.active = String(waiting > 0);
    els.laneWaiting.hidden = waiting === 0;
  }
  if (els.laneUploading) els.laneUploading.dataset.active = String(uploading > 0);
  if (els.liveTransferRegion) els.liveTransferRegion.dataset.hasActive = String(active > 0 || pickerPreparing);
  if (els.wakeBar) els.wakeBar.hidden = runtimeConfig.isHostDevice || !(active > 0 || pickerPreparing);
  if (els.btnPauseAll) els.btnPauseAll.disabled = !tasks.some((task) => ['preparing', 'active'].includes(task.state));
  if (els.btnResumeAll) els.btnResumeAll.disabled = !tasks.some((task) => task.state === 'paused');
  if (els.btnClearFinished) {
    els.btnClearFinished.disabled = !tasks.some((task) => ['completed', 'failed', 'cancelled'].includes(task.state));
  }
}

setInterval(updateSummary, 1000);
updateSummary();

function buildRelName(file) {
  let relName = file.relativePath || file.webkitRelativePath || file.name;
  if (storeGet(DATE_SUBDIR_KEY) === '1') {
    const date = new Date(file.lastModified || Date.now());
    const y = date.getFullYear();
    const m = String(date.getMonth() + 1).padStart(2, '0');
    const d = String(date.getDate()).padStart(2, '0');
    relName = `${y}-${m}-${d}/${basename(relName)}`;
  }
  return relName;
}

function bytesAlreadyUploaded(totalChunks, missing, chunkSize, size) {
  let bytes = 0;
  for (let idx = 0; idx < totalChunks; idx += 1) {
    if (!missing.has(idx)) {
      const start = idx * chunkSize;
      bytes += Math.max(0, Math.min(chunkSize, size - start));
    }
  }
  return bytes;
}

function createTaskItem(file, target) {
  const barInner = h('div');
  const title = h('strong', { text: file.name || '未命名文件' });
  const route = h('span', { text: target === 'downloads' ? '到电脑接收区' : '到 iPhone 共享箱' });
  const sizeSpan = h('span', { text: `0 / ${formatBytes(file.size)}` });
  const speedSpan = h('span', { text: '' });
  const etaSpan = h('span', { text: '' });
  const stateSpan = h('span', { class: 'task-state', text: '准备中' });
  const hashLine = h('div', { class: 'hash-line' });
  const pauseBtn = h('button', { class: 'btn small', type: 'button', text: '暂停' });
  const resumeBtn = h('button', { class: 'btn small', type: 'button', text: '继续' });
  const retryBtn = h('button', { class: 'btn small', type: 'button', text: '重试' });
  const cancelBtn = h('button', { class: 'btn small ghost', type: 'button', text: '取消' });
  resumeBtn.disabled = true;
  retryBtn.disabled = true;

  const item = h('div', { class: 'task-item' },
    h('div', { class: 'task-top' },
      h('div', { class: 'task-title' }, title, route),
      stateSpan
    ),
    h('div', { class: 'bar' }, barInner),
    h('div', { class: 'task-meta' }, sizeSpan, speedSpan, etaSpan),
    h('div', { class: 'task-actions' }, pauseBtn, resumeBtn, retryBtn, cancelBtn),
    hashLine
  );

  els.listUpload?.prepend(item);
  const actions = item.querySelector('.task-actions');
  return { item, actions, barInner, sizeSpan, speedSpan, etaSpan, stateSpan, hashLine, pauseBtn, resumeBtn, retryBtn, cancelBtn };
}

function renderTask(task, ui) {
  const pct = task.size > 0 ? Math.min(100, (task.uploaded / task.size) * 100) : task.state === 'completed' ? 100 : 0;
  ui.barInner.style.width = `${pct.toFixed(2)}%`;
  const moving = task.state === 'active' && !task.waiting;
  task.meter.add(task.uploaded);
  const speed = moving ? task.meter.rate() : 0;
  const remain = Math.max(0, task.size - task.uploaded);
  if (task.state === 'completed') {
    ui.sizeSpan.textContent = task.duplicate
      ? `${formatBytes(task.size)} · 电脑上已有（${task.savedPath}），未重复保存`
      : `${formatBytes(task.size)} · 已保存`;
  } else {
    ui.sizeSpan.textContent = `${formatBytes(task.uploaded)} / ${formatBytes(task.size)}`;
  }
  ui.speedSpan.textContent = moving && speed > 0 ? ` · ${formatBytes(speed)}/s` : '';
  ui.etaSpan.textContent = moving && speed > 0 ? ` · 剩余 ${formatEta(remain / speed)}` : '';

  const labels = {
    preparing: '准备中',
    active: '传输中',
    paused: '已暂停',
    finishing: '合并中',
    completed: '完成',
    failed: '失败',
    cancelled: '已取消',
  };
  if (task.checking) {
    const pct = task.size ? Math.floor(((task.checkedBytes || 0) / task.size) * 100) : 0;
    ui.stateSpan.textContent = `检查电脑上是否已有 ${pct}%`;
  } else if (task.state === 'active' && task.retrying) {
    ui.stateSpan.textContent = `重试中 ${task.retrying}/${MAX_CHUNK_ATTEMPTS}`;
  } else if (task.state === 'active' && task.waiting) {
    ui.stateSpan.textContent = connection.online ? '网络等待' : '等待重连';
  } else {
    ui.stateSpan.textContent = task.state === 'completed' && task.duplicate ? '已存在' : (labels[task.state] || task.state);
  }
  ui.item.classList.toggle('is-completed', task.state === 'completed');
  ui.item.classList.toggle('is-failed', task.state === 'failed');
  if (['completed', 'failed'].includes(task.state) && els.batchResult && !els.batchResult.hidden
      && els.batchResult.dataset.batch === String(task.batchId)) {
    showBatchResult(task.target, task.batchId);
  }

  // Only show the actions that make sense right now; finished cards stay quiet.
  ui.pauseBtn.hidden = !['active', 'preparing'].includes(task.state);
  ui.resumeBtn.hidden = task.state !== 'paused';
  ui.retryBtn.hidden = task.state !== 'failed';
  ui.cancelBtn.hidden = ['completed', 'cancelled'].includes(task.state);
  ui.actions.hidden = ['completed', 'cancelled'].includes(task.state);
  ui.cancelBtn.textContent = task.state === 'failed' ? '放弃续传' : '取消';
  if (task.lastError && ['active', 'failed'].includes(task.state)) {
    ui.hashLine.textContent = task.lastError;
  } else if (task.state !== 'completed') {
    ui.hashLine.textContent = '';
  }
  updateSummary();
}

function cancelServerUpload(uploadId, generation) {
  if (!uploadId) return Promise.resolve();
  return fetch(`/api/upload/${encodeURIComponent(uploadId)}?generation=${generation || 0}`, {
    method: 'DELETE',
    keepalive: true,
  }).catch(() => {});
}

async function uploadChunkWithRetry({ uploadId, idx, chunk, verify, task, controllers, render, query = '' }) {
  for (let attempt = 0; attempt < MAX_CHUNK_ATTEMPTS; attempt += 1) {
    while (task.state === 'paused') await delay(150);
    if (task.fatal || task.state === 'cancelled') throw new Error('cancelled');

    const releaseLane = await uploadLanePool.acquire();
    if (task.fatal || task.state === 'cancelled') {
      releaseLane();
      throw new Error('cancelled');
    }
    if (task.state === 'paused') {
      releaseLane();
      attempt -= 1;
      continue;
    }

    const controller = new AbortController();
    const timeoutId = window.setTimeout(() => {
      task.waiting = true;
      render?.();
      controller.abort();
    }, CHUNK_TIMEOUT_MS);
    controllers.add(controller);
    try {
      task.waiting = false;
      task.retrying = attempt > 0 ? attempt + 1 : 0;
      task.lastError = '';
      render?.();
      let body = chunk;
      const headers = {};
      if (verify) {
        const buf = await chunk.arrayBuffer();
        headers['x-sha256'] = await digestHex(buf);
        body = buf;
      }

      const res = await fetch(`/api/upload/${uploadId}/${idx}${query}`, {
        method: 'PUT',
        headers,
        body,
        signal: controller.signal,
      });
      if (!res.ok) {
        let detail = '';
        try {
          const data = await res.json();
          detail = data.detail || '';
        } catch (_) {}
        throw Object.assign(new Error(detail || `${res.status} ${res.statusText}`), { status: res.status });
      }
      task.retrying = 0;
      task.waiting = false;
      task.lastProgressAt = performance.now();
      render?.();
      return await res.json().catch(() => ({}));
    } catch (err) {
      if (task.state === 'cancelled') throw err;
      if (task.state === 'paused') {
        attempt -= 1;
        await delay(150);
        continue;
      }
      if (err.status && ![408, 429, 499, 500, 502, 503, 504].includes(err.status)) throw err;
      if (task.fatal) throw err;
      if (isNetworkError(err)) {
        // The computer is unreachable: wait for it instead of using up retries.
        reportNetworkFailure();
        task.waiting = true;
        task.retrying = 0;
        task.lastError = '与电脑的连接已断开，恢复后自动继续';
        render?.();
        releaseLane();
        await waitForConnection(() => task.fatal || ['cancelled', 'paused'].includes(task.state));
        attempt -= 1;
        continue;
      }
      task.waiting = false;
      task.retrying = attempt + 1;
      task.lastError = err?.name === 'AbortError' ? '当前分片超时，正在重试' : `${describeError(err)}，正在重试`;
      render?.();
      if (attempt === MAX_CHUNK_ATTEMPTS - 1) throw err;
      await delay(Math.min(5000, 300 * 2 ** attempt));
    } finally {
      window.clearTimeout(timeoutId);
      controllers.delete(controller);
      releaseLane();
    }
  }
}

function uploadFileStream({ file, target, relName, task, controllers, render }) {
  return new Promise((resolve, reject) => {
    const params = new URLSearchParams({
      name: relName,
      target,
      size: String(file.size),
      last_modified: String(file.lastModified || ''),
      open: storeGet(OPEN_KEY) === '1' ? '1' : '0',
      checksum: '0',
    });
    const xhr = new XMLHttpRequest();
    xhr.open('POST', `/api/upload-stream?${params.toString()}`);
    xhr.responseType = 'json';
    xhr.upload.onprogress = (event) => {
      if (!event.lengthComputable) return;
      task.uploaded = Math.min(task.size, event.loaded);
      task.lastProgressAt = performance.now();
      render?.();
    };
    xhr.onload = () => {
      controllers.delete(xhr);
      if (xhr.status >= 200 && xhr.status < 300) {
        resolve(xhr.response || {});
        return;
      }
      const detail = xhr.response?.detail || `${xhr.status} ${xhr.statusText}`;
      reject(new Error(detail));
    };
    xhr.onerror = () => {
      controllers.delete(xhr);
      reject(new Error('stream upload failed'));
    };
    xhr.onabort = () => {
      controllers.delete(xhr);
      reject(new Error('stream upload aborted'));
    };
    controllers.add(xhr);
    xhr.send(file);
  });
}

// Ask the computer before sending: if it already has these exact bytes, skip
// the upload. Only files whose size matches a saved file are hashed, so most
// uploads cost one small request. Any problem here just means "upload it".
async function findExistingCopy(file, target, task, render) {
  if (!file.size) return null;
  const ask = (extra) => fetchJson('/api/duplicates', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ target, size: file.size, ...extra }),
  });
  try {
    const first = await ask({});
    if (!first.possible) return null;
    task.checking = true;
    task.uploaded = 0;
    render();
    const sha256 = await hashFile(file, {
      onProgress: (done) => {
        task.checkedBytes = done;
        render();
      },
      cancelled: () => task.state === 'cancelled',
    });
    const answer = await ask({ sha256 });
    return answer.duplicate ? answer : null;
  } catch (_) {
    return null;
  } finally {
    task.checking = false;
  }
}

async function initializeFile(file, payload, task) {
  const request = async () => {
    for (let retry = 0; ; retry++) {
      while (task.state === 'paused') await delay(150);
      if (task.state === 'cancelled') throw new Error('cancelled');
      try {
        return await fetchJson('/api/init-upload', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
      } catch (err) {
        if (err.status !== 503 || retry >= 4) throw err;
        await delay(500 * 2 ** retry);
      }
    }
  };
  const init = await request();
  if (!init.verify) return init;
  payload.candidate = init.candidate;
  payload.proof = {};
  for (const index of init.verify) {
    while (task.state === 'paused') await delay(150);
    if (task.state === 'cancelled') throw new Error('cancelled');
    const start = index * init.chunk_size;
    payload.proof[index] = await digestHex(await file.slice(start, start + init.chunk_size).arrayBuffer());
  }
  return request();
}

async function startUpload(file, target, batchId = 0, recovered = false) {
  const relName = buildRelName(file);
  let pendingUpload = null;
  let pendingUploadId = null;
  const ui = createTaskItem(file, target);
  const controllers = new Set();
  let fatalError = null;
  let uploadId = null;

  const task = {
    id: ++taskSeq,
    batchId,
    target,
    pendingUploadId: null,
    meter: new RateMeter(),
    networkFailed: false,
    size: file.size,
    uploaded: 0,
    state: 'preparing',
    startedAt: performance.now(),
    lastProgressAt: performance.now(),
    retrying: 0,
    waiting: false,
    lastError: '',
    pause() {
      if (!['preparing', 'active'].includes(this.state)) return;
      this.state = 'paused';
      controllers.forEach((controller) => controller.abort());
      renderTask(this, ui);
    },
    resume() {
      if (this.state !== 'paused') return;
      this.state = 'active';
      wakeKeeper.requestForTransfer();
      renderTask(this, ui);
    },
    cancel() {
      if (['completed', 'cancelled'].includes(this.state)) return;
      this.state = 'cancelled';
      controllers.forEach((controller) => controller.abort());
      void cancelServerUpload(uploadId, task.generation);
      forgetPendingUpload(pendingUploadId);
      renderTask(this, ui);
      wakeKeeper.releaseIfIdle();
    },
    retry(recovering = false) {
      if (this.state !== 'failed') return;
      const index = tasks.indexOf(this);
      if (index >= 0) tasks.splice(index, 1);
      ui.item.remove();
      releasePendingUpload(pendingUploadId);
      updateSummary();
      return startUpload(file, target, batchId, recovering);
    },
  };

  ui.item.dataset.taskId = String(task.id);
  ui.pauseBtn.addEventListener('click', () => task.pause());
  ui.resumeBtn.addEventListener('click', () => task.resume());
  ui.retryBtn.addEventListener('click', () => task.retry());
  ui.cancelBtn.addEventListener('click', () => task.cancel());
  tasks.push(task);
  renderTask(task, ui);

  const releasePrepare = await preparePool.acquire();
  try {
    if (task.state === 'cancelled') return task;
    pendingUpload = await rememberPendingUpload(file, target, relName);
    pendingUploadId = pendingUpload.id;
    task.pendingUploadId = pendingUploadId;
    await wakeKeeper.requestForTransfer();
    const existingCopy = await findExistingCopy(file, target, task, () => renderTask(task, ui));
    if (task.state === 'cancelled') return task;
    if (existingCopy) {
      task.uploaded = task.size;
      task.duplicate = true;
      task.savedPath = existingCopy.path || '';
      task.state = 'completed';
      forgetPendingUpload(pendingUploadId);
      renderTask(task, ui);
      refreshArea(target);
      return task;
    }
    if (shouldUseStreamUpload(file)) {
      try {
        task.state = 'active';
        task.lastError = '';
        renderTask(task, ui);
        const streamRes = await uploadFileStream({
          file,
          target,
          relName,
          task,
          controllers,
          render: () => renderTask(task, ui),
        });
        if (task.state === 'cancelled') return task;
        task.uploaded = task.size;
        task.state = 'completed';
        forgetPendingUpload(pendingUploadId);
        if (streamRes?.sha256) ui.hashLine.textContent = `SHA-256: ${streamRes.sha256}`;
        renderTask(task, ui);
        refreshArea(target);
        return task;
      } catch (err) {
        if (task.state === 'cancelled') return task;
        while (task.state === 'paused') await delay(150);
        task.uploaded = 0;
        task.state = 'preparing';
        task.lastError = '高速通道中断，切换到续传模式';
        renderTask(task, ui);
      }
    }
    const initRes = await initializeFile(file, {
      name: relName, size: file.size, chunk_size: uploadChunkSize(), adaptive_chunks: true,
      last_modified: file.lastModified, client_id: browserClientId(),
      resume_key: pendingUpload.resumeKey, sample_signature: pendingUpload.assetSignature || '',
      verify_resume: true, target,
    }, task);

    uploadId = initRes.upload_id;
    task.generation = initRes.generation || 0;
    ownUploadIds.add(String(uploadId).toLowerCase());
    if (task.state === 'cancelled') {
      void cancelServerUpload(uploadId, task.generation);
      return task;
    }
    while (task.state === 'paused') await delay(150);
    if (task.state === 'cancelled') {
      void cancelServerUpload(uploadId, task.generation);
      return task;
    }

    const chunkSize = initRes.chunk_size;
    const totalChunks = initRes.total_chunks;
    const missing = new Set(initRes.missing || []);
    const missingQueue = [...missing].sort((a, b) => a - b);
    let nextQueueIndex = 0;
    task.uploaded = bytesAlreadyUploaded(totalChunks, missing, chunkSize, file.size);
    task.state = 'active';
    renderTask(task, ui);

    const open = storeGet(OPEN_KEY) === '1';
    const checksum = shouldVerifyUploadChunks();
    const finishQuery = `generation=${task.generation}&open=${open ? 1 : 0}&checksum=${checksum ? 1 : 0}`;
    // Most photos are a single chunk: ask the server to finish in the same request.
    const finishInline = totalChunks === 1;
    let finishRes = null;

    const claimNext = () => {
      if (nextQueueIndex >= missingQueue.length) return null;
      const idx = missingQueue[nextQueueIndex];
      nextQueueIndex += 1;
      return idx;
    };

    async function worker() {
      while (!fatalError && task.state !== 'cancelled') {
        while (task.state === 'paused') await delay(150);
        const idx = claimNext();
        if (idx === null) return;

        const start = idx * chunkSize;
        const end = Math.min(start + chunkSize, file.size);
        const chunk = file.slice(start, end);

        try {
          const chunkRes = await uploadChunkWithRetry({
            uploadId,
            idx,
            chunk,
            verify: checksum,
            task,
            controllers,
            render: () => renderTask(task, ui),
            query: finishInline ? `?finish=1&${finishQuery}` : `?generation=${task.generation}`,
          });
          if (chunkRes?.finished) finishRes = chunkRes.finished;
          task.uploaded += end - start;
          renderTask(task, ui);
        } catch (err) {
          if (task.state === 'cancelled') return;
          fatalError ||= err;
          task.fatal = true;
          controllers.forEach((controller) => controller.abort());
          return;
        }
      }
    }

    const concurrency = uploadConcurrency(missingQueue.length);
    await Promise.all(Array.from({ length: concurrency }, () => worker()));

    if (task.state === 'cancelled') return task;
    if (fatalError) throw fatalError;

    if (!finishRes) {
      task.state = 'finishing';
      renderTask(task, ui);
      finishRes = await fetchJson(`/api/finish-upload/${uploadId}?${finishQuery}`, { method: 'POST' });
    }

    task.uploaded = task.size;
    task.duplicate = Boolean(finishRes?.duplicate);
    task.savedPath = finishRes?.path || '';
    task.state = 'completed';
    forgetPendingUpload(pendingUploadId);
    if (finishRes?.sha256) ui.hashLine.textContent = `SHA-256: ${finishRes.sha256}`;
    renderTask(task, ui);
    refreshArea(target);
  } catch (err) {
    if (task.state !== 'cancelled') {
      task.state = 'failed';
      if (uploadId && !recovered && [404, 410].includes(err.status)) {
        releasePrepare();
        return task.retry(true);
      }
      task.networkFailed = isNetworkError(err);
      if (task.networkFailed) reportNetworkFailure();
      task.lastError = task.networkFailed
        ? '与电脑的连接已断开，恢复后会自动重试'
        : `失败：${describeError(err)}`;
      releasePendingUpload(pendingUploadId);
      renderTask(task, ui);
    }
  } finally {
    releasePrepare();
    wakeKeeper.releaseIfIdle();
  }
  return task;
}

let selectionObjectUrls = [];

function renderSelection(files) {
  selectionObjectUrls.forEach((url) => URL.revokeObjectURL(url));
  selectionObjectUrls = [];
  const selected = [...files].filter(Boolean);
  const imageCount = selected.filter((file) => file.type?.startsWith('image/')).length;
  const videoCount = selected.filter((file) => file.type?.startsWith('video/')).length;

  if (els.selectedCount) els.selectedCount.textContent = String(selected.length);
  if (els.selectedMeta) {
    els.selectedMeta.textContent = selected.length
      ? `${imageCount} 张照片 · ${videoCount} 个视频`
      : '选择照片或视频后会立即回到 CrossSync';
  }
  if (!els.selectedMediaGrid) return;
  els.selectedMediaGrid.innerHTML = '';
  if (!selected.length) {
    els.selectedMediaGrid.append(h('div', { class: 'media-empty', text: '照片准备完成后会在这里预览' }));
    return;
  }

  // Browsers that cannot decode a format (HEIC outside Safari, some videos)
  // show an icon and the full file name instead of a broken image.
  const showFallback = (tile, file) => {
    tile.classList.add('fallback');
    tile.replaceChildren(
      h('img', { class: 'media-fallback-icon', src: fileIconPath(file.name || ''), alt: '' }),
      h('span', { class: 'media-name', title: file.name || '', text: file.name || '文件' }),
    );
  };

  selected.slice(0, 8).forEach((file) => {
    const isVideo = file.type?.startsWith('video/');
    const tile = h('div', { class: `media-tile${isVideo ? ' video' : ''}`, title: file.name || '' });
    if (file.type?.startsWith('image/')) {
      const url = URL.createObjectURL(file);
      selectionObjectUrls.push(url);
      tile.append(h('img', { src: url, alt: file.name || '所选照片', onerror: () => showFallback(tile, file) }));
    } else if (isVideo) {
      const url = URL.createObjectURL(file);
      selectionObjectUrls.push(url);
      // #t=0.1 asks Safari to paint the first frame instead of a black box.
      tile.append(h('video', {
        src: `${url}#t=0.1`, muted: true, playsinline: true, preload: 'metadata',
        'aria-label': file.name || '所选视频', onerror: () => showFallback(tile, file),
      }));
    } else {
      showFallback(tile, file);
    }
    els.selectedMediaGrid.append(tile);
  });

  if (selected.length > 8) {
    els.selectedMediaGrid.append(h('div', { class: 'media-tile more', text: `+${selected.length - 8}` }));
  }
}

let batchSeq = 0;

// Counts come from the live task list, so a batch card updates when an
// interrupted upload is retried automatically and finishes later.
function showBatchResult(target, batchId) {
  if (!els.batchResult) return;
  const batch = tasks.filter((task) => task.batchId === batchId && task.state !== 'cancelled');
  const completed = batch.filter((task) => task.state === 'completed').length;
  const duplicates = batch.filter((task) => task.state === 'completed' && task.duplicate).length;
  const failed = batch.length - completed;
  if (!batch.length) return;
  els.batchResult.dataset.batch = String(batchId);
  const where = target === 'downloads' ? '电脑' : '共享箱，iPhone 可以下载了';
  const allDone = failed === 0;
  els.batchResult.dataset.tone = allDone ? 'success' : 'warning';
  els.batchResult.dataset.target = target;
  if (els.batchResultIcon) {
    els.batchResultIcon.src = allDone ? '/static/icons/tabler/circle-check.svg' : '/static/icons/tabler/clock.svg';
  }
  if (els.batchResultTitle) {
    const onlyDuplicates = allDone && duplicates === completed;
    els.batchResultTitle.textContent = onlyDuplicates
      ? `${completed} 项电脑上已有，无需再存`
      : allDone
        ? `${completed} 项已保存到${where}`
        : `已保存 ${completed} 项，${failed} 项未完成`;
  }
  if (els.batchResultCopy) {
    const location = target === 'downloads'
      ? (runtimeConfig.isHostDevice && runtimeConfig.downloadsDir ? `保存在 ${runtimeConfig.downloadsDir}` : '可以在电脑的接收文件夹里找到。')
      : 'iPhone 打开 CrossSync，点“从电脑接收”就能看到。';
    const skipped = duplicates && duplicates < completed ? `其中 ${duplicates} 项电脑上已有，没有重复保存。` : '';
    els.batchResultCopy.textContent = allDone
      ? `${skipped}${location}`
      : `${skipped}连接恢复后会自动接着传，也可以在“查看每个文件”里手动重试。`;
  }
  if (els.btnBatchOpen) els.btnBatchOpen.hidden = !runtimeConfig.isHostDevice;
  els.batchResult.hidden = false;
}

function hideBatchResult() {
  if (els.batchResult) els.batchResult.hidden = true;
}

els.btnBatchAgain?.addEventListener('click', () => {
  hideBatchResult();
  if (els.batchResult?.dataset.target === 'outbox') {
    els.inputOutbox?.click();
  } else {
    wakeKeeper.suspendForPicker();
    els.inputUpload?.click();
  }
});
els.btnBatchOpen?.addEventListener('click', async () => {
  const area = els.batchResult?.dataset.target || 'downloads';
  try {
    await fetchJson(`/api/open/${area}`, { method: 'POST' });
  } catch (err) {
    alert(`没能打开文件夹：${describeError(err)}`);
  }
});
els.btnBatchView?.addEventListener('click', () => {
  const area = els.batchResult?.dataset.target === 'outbox' ? 'outbox' : 'downloads';
  showView(area);
  const view = area === 'outbox' ? els.viewOutbox : els.viewDownloads;
  view?.querySelector('.recent-transfers')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
});

// When the computer comes back, retry uploads that failed only because it was unreachable.
connection.listeners.add(() => {
  tasks.filter((task) => task.state === 'failed' && task.networkFailed).forEach((task) => task.retry());
});

function handleFiles(files, target) {
  wakeKeeper.resumeAfterPicker();
  const selected = Array.from(files || []).filter(Boolean);
  if (!selected.length) {
    if (els.pickerNote) {
      els.pickerNote.hidden = false;
      els.pickerNote.dataset.tone = 'error';
      els.pickerNote.textContent = '没有收到所选照片。请重新打开照片图库，选择后点击右上角“添加”。';
    }
    wakeKeeper.releaseIfIdle();
    return;
  }
  hideBatchResult();
  if (els.pickerNote) {
    els.pickerNote.hidden = false;
    els.pickerNote.dataset.tone = 'success';
    els.pickerNote.textContent = `已收到 ${selected.length} 项，正在上传…`;
  }
  try {
    renderSelection(selected);
  } catch (error) {
    if (els.pickerNote) {
      els.pickerNote.dataset.tone = 'error';
      els.pickerNote.textContent = `已收到照片，但预览失败；仍将继续传输。${error?.message || ''}`;
    }
  }
  wakeKeeper.requestForTransfer();
  const batchId = ++batchSeq;
  const started = selected.map((file) => startUpload(file, target, batchId));
  Promise.allSettled(started).then(() => {
    renderSelection([]);
    if (els.pickerNote) els.pickerNote.hidden = true;
    showBatchResult(target, batchId);
  });
  if (els.inputUpload) els.inputUpload.value = '';
  window.setTimeout(() => {
    els.liveTransferRegion?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }, 120);
}

function preventDefaults(event) {
  event.preventDefault();
  event.stopPropagation();
}

if (els.dzUpload && els.inputUpload) {
  // Files can be dropped anywhere on the window. The computer itself only ever
  // sends to the iPhone; a phone or another computer sends to this computer.
  const dropTarget = () => (runtimeConfig.isHostDevice ? 'outbox' : 'downloads');
  const carriesFiles = (event) => [...(event.dataTransfer?.types || [])].includes('Files');
  let dragDepth = 0;
  document.addEventListener('dragenter', (event) => {
    if (!carriesFiles(event)) return;
    preventDefaults(event);
    dragDepth += 1;
    document.body.classList.add('is-dragging');
    document.body.dataset.dropTarget = dropTarget();
  });
  document.addEventListener('dragover', (event) => {
    if (carriesFiles(event)) preventDefaults(event);
  });
  document.addEventListener('dragleave', (event) => {
    if (!carriesFiles(event)) return;
    dragDepth = Math.max(0, dragDepth - 1);
    if (!dragDepth) document.body.classList.remove('is-dragging');
  });
  document.addEventListener('drop', async (event) => {
    if (!carriesFiles(event)) return;
    preventDefaults(event);
    dragDepth = 0;
    document.body.classList.remove('is-dragging');
    const target = dropTarget();
    if (target === 'outbox') showView('outbox');
    const files = await extractDroppedFiles(event.dataTransfer);
    handleFiles(files.length ? files : [...event.dataTransfer.files], target);
  });
  els.btnChooseUpload?.addEventListener('click', (event) => {
    event.stopPropagation();
    els.inputUpload.setAttribute('accept', 'image/*,video/*');
    els.inputUpload.click();
  });
  els.btnChooseAnyFile?.addEventListener('click', (event) => {
    event.stopPropagation();
    els.inputUpload.removeAttribute('accept');
    els.inputUpload.click();
  });
  els.inputUpload.addEventListener('click', () => wakeKeeper.suspendForPicker());
  els.inputUpload.addEventListener('cancel', () => wakeKeeper.resumeAfterPicker());
  els.inputUpload.addEventListener('change', (event) => {
    const files = Array.from(event.currentTarget.files || []);
    event.currentTarget.value = '';
    handleFiles(files, 'downloads');
  });
}

els.btnPickToResume?.addEventListener('click', () => {
  wakeKeeper.suspendForPicker();
  els.inputUpload?.click();
});
renderPendingUploads();

if (els.btnSendToIphone && els.inputOutbox) {
  // The computer sends files to the iPhone; the iPhone receives them. Both open the share box.
  els.btnSendToIphone.addEventListener('click', () => openShareBox());
  els.btnOutboxAdd?.addEventListener('click', () => els.inputOutbox.click());
  els.inputOutbox.addEventListener('change', (event) => {
    handleFiles(event.target.files, 'outbox');
    els.inputOutbox.value = '';
  });
}
