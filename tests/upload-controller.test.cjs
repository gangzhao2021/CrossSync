const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const { createHash } = require('node:crypto');

const read = name => fs.readFileSync(path.join(__dirname, '../app/static/js', name), 'utf8');
const core = read('core.js');
const upload = read('upload.js');
function part(src, start, end) {
  const a = src.indexOf(start);
  const b = src.indexOf(end, a + 1);
  assert.ok(a >= 0 && b > a);
  return src.slice(a, b);
}

function controller(fetch, verify = false) {
  const noop = () => {};
  const button = { addEventListener: noop };
  const context = {
    fetch, AbortController, performance, taskSeq: 0, tasks: [], ownUploadIds: new Set(),
    MAX_CONCURRENCY: 4, DEFAULT_CHUNK: 8388608, navigator: { userAgent: 'iPhone' },
    window: { setTimeout, clearTimeout }, delay: async () => {},
    storeGet: key => verify && key === 'crosssync_verify_chunks' ? '1' : '',
    createTaskItem: () => ({
      item: { dataset: {}, remove: noop }, pauseBtn: button, resumeBtn: button,
      retryBtn: button, cancelBtn: button, hashLine: {},
    }),
    updateSummary: noop, renderTask: noop, refreshArea: noop, browserClientId: () => 'test',
    wakeKeeper: { requestForTransfer: noop, releaseIfIdle: noop },
    rememberPendingUpload: async file => ({ id: file.name, resumeKey: file.name }),
    forgetPendingUpload: noop, releasePendingUpload: noop, reportNetworkFailure: noop,
  };
  vm.createContext(context);
  vm.runInContext([
    part(core, 'const THEME_KEY', 'const els ='),
    part(core, 'async function digestHex', '// Whole-file'),
    part(core, 'class UploadLanePool', 'function formatBytes'),
    part(core, '// --- Pure helpers', '// --- End of pure helpers ---'),
    part(core, 'async function fetchJson', '// Connection to the computer'),
    part(core, 'function isAppleMobile', 'function isStandaloneMode'),
    part(upload, 'function buildRelName', 'function createTaskItem'),
    part(upload, 'async function uploadChunkWithRetry', 'function uploadFileStream'),
    part(upload, 'async function findExistingCopy', 'let selectionObjectUrls'),
  ].join('\n'), context);
  return context;
}

const photo = name => ({ name, size: 3, slice: () => new Blob(['abc']) });
const response = (body, status = 200) => ({ ok: status === 200, status, json: async () => body });
const init = { upload_id: 'id', missing: [0], chunk_size: 16777216, total_chunks: 1 };

test('100 photos keep bounded sessions and four active lanes', async () => {
  let open = 0, peak = 0, lanes = 0, peakLanes = 0;
  const c = controller(async (url, options) => {
    if (url === '/api/duplicates') return response({ possible: false });
    if (url === '/api/init-upload') {
      peak = Math.max(peak, ++open);
      return response({ ...init, upload_id: JSON.parse(options.body).name });
    }
    peakLanes = Math.max(peakLanes, ++lanes);
    await new Promise(resolve => setImmediate(resolve));
    open--;
    lanes--;
    return response({ finished: {} });
  });
  await Promise.all(Array.from({ length: 100 }, (_, i) => c.startUpload(photo(String(i)), 'downloads')));
  assert.equal(c.tasks.filter(t => t.state === 'completed').length, 100);
  assert.ok(peak <= 6);
  assert.equal(peakLanes, 4);
});

test('expired sessions restart once, forbidden uploads stop immediately', async () => {
  for (const status of [404, 403]) {
    let attempts = 0;
    const c = controller(async url => {
      if (url === '/api/duplicates') return response({});
      if (url === '/api/init-upload') return response(init);
      attempts++;
      return response({ detail: 'invalid' }, status);
    });
    assert.equal((await c.startUpload(photo('x'), 'downloads')).state, 'failed');
    assert.equal(attempts, status === 404 ? 2 : 1);
  }
});

test('iPhone sends verification and proves resumed chunks without Web Crypto', async () => {
  let requests = 0, proof, put;
  const c = controller(async (url, options) => {
    if (url === '/api/duplicates') return response({});
    if (url === '/api/init-upload') {
      if (++requests === 1) return response({}, 503);
      if (requests === 2) return response({ candidate: 'old', verify: [0], chunk_size: 3 });
      proof = JSON.parse(options.body).proof;
      return response({ ...init, generation: 2 });
    }
    put = { url, headers: options.headers };
    return response({ finished: {} });
  }, true);
  assert.equal((await c.startUpload(photo('x'), 'downloads')).state, 'completed');
  const hash = createHash('sha256').update('abc').digest('hex');
  assert.equal(proof[0], hash);
  assert.equal(put.headers['x-sha256'], hash);
  assert.match(put.url, /checksum=1/);
  assert.match(put.url, /generation=2/);
});
