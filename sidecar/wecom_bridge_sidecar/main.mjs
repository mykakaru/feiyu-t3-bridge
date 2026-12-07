import http from 'node:http';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { fileURLToPath } from 'node:url';

const execFileAsync = promisify(execFile);

const MAX_BODY_BYTES = 2 * 1024 * 1024;
const BIND_HOST = '127.0.0.1';

const lsAddress = (process.env.ANTIGRAVITY_LS_ADDRESS || '').trim();
const csrfToken = (process.env.ANTIGRAVITY_CSRF_TOKEN || '').trim();
const configuredAgentApiExe = (process.env.ANTIGRAVITY_AGENTAPI_EXE || '').trim();
function resolveAppDataDir() {
  const explicit = (process.env.ANTIGRAVITY_SIDECAR_APP_DATA_DIR || '').trim();
  if (explicit) {
    return explicit;
  }
  const execData = (process.env.ANTIGRAVITY_EXECUTABLE_DATA_DIR || '').trim();
  if (execData) {
    let cur = path.resolve(execData);
    for (let i = 0; i < 6; i += 1) {
      if (path.basename(cur).toLowerCase() === 'sidecar_data') {
        const parent = path.dirname(cur);
        if (parent && parent !== cur) {
          return parent;
        }
      }
      if (fs.existsSync(path.join(cur, 'brain')) && fs.existsSync(path.join(cur, 'sidecar_data'))) {
        return cur;
      }
      const next = path.dirname(cur);
      if (!next || next === cur) {
        break;
      }
      cur = next;
    }
    return execData;
  }
  return path.join(os.homedir(), '.gemini', 'antigravity');
}

const appDataDir = resolveAppDataDir();

const rawPort = (process.env.WECOM_BRIDGE_SIDECAR_PORT || '').trim();
const parsedPort = rawPort === '' ? 0 : Number(rawPort);
const bindPort =
  Number.isInteger(parsedPort) && parsedPort >= 0 && parsedPort <= 65535
    ? parsedPort
    : 0;

const hasLs = Boolean(lsAddress && csrfToken);
const hasAgentApi = Boolean(configuredAgentApiExe);

const authToken = crypto.randomBytes(32).toString('hex');
const authTokenBuffer = Buffer.from(authToken, 'utf8');

const sidecarDataDir = path.join(appDataDir, 'sidecar_data', 'wecom_bridge_sidecar');
const endpointFile = path.join(sidecarDataDir, 'bridge_endpoint.json');

class HttpError extends Error {
  constructor(statusCode, message) {
    super(message);
    this.name = 'HttpError';
    this.statusCode = statusCode;
  }
}

function redactSecrets(text) {
  let out = String(text ?? '');
  if (csrfToken) {
    out = out.split(csrfToken).join('[REDACTED_CSRF]');
  }
  if (lsAddress) {
    out = out.split(lsAddress).join('[REDACTED_LS]');
  }
  return out;
}

function sendJson(res, statusCode, data, extraHeaders = {}) {
  const body = JSON.stringify(data);
  res.writeHead(statusCode, {
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-store',
    ...extraHeaders,
  });
  res.end(body);
}

function isAuthorized(req) {
  const header = req.headers.authorization;
  if (typeof header !== 'string') {
    return false;
  }
  const match = /^Bearer\s+(.+)$/i.exec(header.trim());
  if (!match) {
    return false;
  }
  const providedBuffer = Buffer.from(match[1].trim(), 'utf8');
  if (providedBuffer.length !== authTokenBuffer.length) {
    return false;
  }
  return crypto.timingSafeEqual(providedBuffer, authTokenBuffer);
}

function folderUriToPath(uri) {
  if (typeof uri !== 'string' || !uri.trim()) {
    return null;
  }
  const trimmed = uri.trim();
  if (!trimmed.startsWith('file://')) {
    return trimmed;
  }
  try {
    return fileURLToPath(trimmed);
  } catch {
    try {
      const decoded = decodeURIComponent(trimmed.replace(/^file:\/\//i, ''));
      if (/^\/[A-Za-z]:/.test(decoded)) {
        return decoded.slice(1);
      }
      return decoded;
    } catch {
      return trimmed;
    }
  }
}

function extractFirstFolderUri(obj) {
  const resources = obj?.projectResources?.resources;
  if (Array.isArray(resources)) {
    for (const item of resources) {
      if (item && typeof item === 'object') {
        if (typeof item.folderUri === 'string' && item.folderUri.trim()) {
          return item.folderUri;
        }
        if (typeof item.uri === 'string' && item.uri.trim()) {
          return item.uri;
        }
      }
    }
  }
  if (typeof obj?.folderUri === 'string' && obj.folderUri.trim()) {
    return obj.folderUri;
  }
  if (Array.isArray(obj?.workspaces)) {
    for (const ws of obj.workspaces) {
      if (typeof ws?.folderUri === 'string' && ws.folderUri.trim()) {
        return ws.folderUri;
      }
    }
  }
  return null;
}

function readProjects() {
  const projectsDir = path.join(os.homedir(), '.gemini', 'config', 'projects');
  let entries;
  try {
    entries = fs.readdirSync(projectsDir, { withFileTypes: true });
  } catch {
    return [];
  }

  const projects = [];
  for (const entry of entries) {
    if (!entry.isFile() || !entry.name.endsWith('.json')) {
      continue;
    }
    const filePath = path.join(projectsDir, entry.name);
    let obj;
    try {
      obj = JSON.parse(fs.readFileSync(filePath, 'utf8'));
    } catch {
      continue;
    }
    if (!obj || typeof obj !== 'object' || Boolean(obj.sidecar)) {
      continue;
    }
    const projectId = typeof obj.id === 'string' && obj.id.trim()
      ? obj.id.trim()
      : path.basename(entry.name, '.json');
    if (!projectId) {
      continue;
    }
    const title = typeof obj.name === 'string' && obj.name.trim() ? obj.name.trim() : projectId;
    const workspaceRoot = folderUriToPath(extractFirstFolderUri(obj));
    projects.push({
      project_id: projectId,
      title,
      workspace_root: workspaceRoot,
    });
  }
  return projects;
}

function unescapePbtxtString(raw) {
  return raw.replace(/\\([\\"'nrt])/g, (_, ch) => {
    switch (ch) {
      case 'n':
        return '\n';
      case 'r':
        return '\r';
      case 't':
        return '\t';
      default:
        return ch;
    }
  });
}

function readAnnotationTitle(baseAppDataDir, convId) {
  if (typeof convId !== 'string' || !/^[A-Za-z0-9._-]+$/.test(convId)) {
    return null;
  }
  const pbtxtPath = path.join(baseAppDataDir, 'annotations', `${convId}.pbtxt`);
  let content;
  try {
    content = fs.readFileSync(pbtxtPath, 'utf8');
  } catch {
    return null;
  }
  const match = /(?:^|\s)title\s*:\s*"((?:[^"\\]|\\.)*)"/.exec(content);
  if (!match) {
    return null;
  }
  return unescapePbtxtString(match[1]);
}

async function callConversationService(method, payload) {
  if (!lsAddress || !csrfToken) {
    throw new HttpError(503, 'Antigravity Language Server credentials are not available');
  }
  const url = `http://${lsAddress}/product.v1.ConversationService/${method}`;
  let res;
  try {
    res = await fetch(url, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Connect-Protocol-Version': '1',
        'x-antigravity-csrf-token': csrfToken,
      },
      body: JSON.stringify(payload ?? {}),
      signal: AbortSignal.timeout(15000),
    });
  } catch (err) {
    throw new HttpError(502, `ConversationService.${method} request failed: ${redactSecrets(err?.message || err)}`);
  }

  const rawText = await res.text();
  if (!res.ok) {
    const status = res.status >= 400 && res.status < 600 ? res.status : 502;
    throw new HttpError(
      status,
      `ConversationService.${method} failed with HTTP ${res.status}: ${redactSecrets(rawText.slice(0, 1000))}`,
    );
  }

  if (!rawText.trim()) {
    return {};
  }
  try {
    return JSON.parse(rawText);
  } catch (err) {
    throw new HttpError(502, `ConversationService.${method} returned invalid JSON: ${redactSecrets(err?.message || err)}`);
  }
}

async function execAgentApi(args, { projectId, timeoutMs = 15000 } = {}) {
  const command = configuredAgentApiExe || 'agentapi';
  const commandArgs = configuredAgentApiExe ? ['agentapi', ...args] : [...args];
  const env = { ...process.env };
  if (typeof projectId === 'string' && projectId.trim()) {
    env.ANTIGRAVITY_PROJECT_ID = projectId.trim();
  }

  try {
    const { stdout } = await execFileAsync(command, commandArgs, {
      shell: false,
      timeout: timeoutMs,
      maxBuffer: 4 * 1024 * 1024,
      env,
      windowsHide: true,
    });
    const trimmed = (stdout || '').trim();
    if (!trimmed) {
      return {};
    }
    try {
      return JSON.parse(trimmed);
    } catch {
      return { raw: trimmed };
    }
  } catch (err) {
    const detail = [err?.message, err?.stderr, err?.stdout]
      .filter((v) => typeof v === 'string' && v.trim())
      .join(' | ');
    throw new HttpError(502, `agentapi execution failed: ${redactSecrets(detail.slice(0, 1000) || 'unknown error')}`);
  }
}

function readJsonBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let totalBytes = 0;
    let settled = false;

    req.on('data', (chunk) => {
      if (settled) {
        return;
      }
      totalBytes += chunk.length;
      if (totalBytes > MAX_BODY_BYTES) {
        settled = true;
        req.destroy();
        reject(new HttpError(413, 'Request body exceeds 2 MB limit'));
        return;
      }
      chunks.push(chunk);
    });

    req.on('end', () => {
      if (settled) {
        return;
      }
      settled = true;
      const raw = Buffer.concat(chunks).toString('utf8').trim();
      if (!raw) {
        resolve({});
        return;
      }
      let parsed;
      try {
        parsed = JSON.parse(raw);
      } catch {
        reject(new HttpError(400, 'Malformed JSON request body'));
        return;
      }
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        reject(new HttpError(400, 'JSON request body must be an object'));
        return;
      }
      resolve(parsed);
    });

    req.on('error', (err) => {
      if (settled) {
        return;
      }
      settled = true;
      reject(new HttpError(400, `Request stream error: ${redactSecrets(err?.message || err)}`));
    });
  });
}

function enrichConversation(conv, projectTitleMap) {
  if (!conv || typeof conv !== 'object') {
    return conv;
  }
  const convId =
    (typeof conv.id === 'string' && conv.id) ||
    (typeof conv.conversationId === 'string' && conv.conversationId) ||
    '';
  const pid =
    (typeof conv.metadata?.projectId === 'string' && conv.metadata.projectId) ||
    (typeof conv.metadata?.project_id === 'string' && conv.metadata.project_id) ||
    (typeof conv.projectId === 'string' && conv.projectId) ||
    (typeof conv.project_id === 'string' && conv.project_id) ||
    '';
  return {
    ...conv,
    projectTitle: pid ? projectTitleMap.get(pid) ?? null : null,
    annotationTitle: convId ? readAnnotationTitle(appDataDir, convId) : null,
  };
}

function requireNonEmptyString(body, field) {
  const val = body[field];
  if (typeof val !== 'string' || !val.trim()) {
    throw new HttpError(400, `Missing or invalid required field: ${field}`);
  }
  return val.trim();
}

async function handleRequest(req, res) {
  if (!isAuthorized(req)) {
    sendJson(
      res,
      401,
      { ok: false, error: 'Unauthorized' },
      { 'WWW-Authenticate': 'Bearer' },
    );
    return;
  }

  const url = new URL(req.url || '/', `http://${BIND_HOST}`);
  const routeKey = `${req.method || 'GET'} ${url.pathname}`;

  if (routeKey === 'GET /health') {
    const projects = readProjects();
    sendJson(res, 200, {
      ok: true,
      pid: process.pid,
      uptime_sec: Math.floor(process.uptime()),
      app_data_dir: appDataDir,
      has_ls: hasLs,
      has_agentapi: hasAgentApi,
      projects_count: projects.length,
    });
    return;
  }

  if (routeKey === 'POST /api/list_projects') {
    await readJsonBody(req);
    sendJson(res, 200, {
      ok: true,
      projects: readProjects(),
    });
    return;
  }

  if (routeKey === 'POST /api/list_conversations') {
    const body = await readJsonBody(req);
    const pageSize = Math.min(Math.max(1, Number(body.pageSize) || 20), 50);
    const includeArchived = Boolean(body.includeArchived);
    const projectId = typeof body.projectId === 'string' && body.projectId.trim()
      ? body.projectId.trim()
      : undefined;

    const payload = {
      pageSize,
      includeArchived,
      ...(projectId ? { projectId } : {}),
    };
    const resp = await callConversationService('ListConversations', payload);
    const projects = readProjects();
    const projectTitleMap = new Map(projects.map((p) => [p.project_id, p.title]));
    const rawConversations = Array.isArray(resp.conversations) ? resp.conversations : [];
    const conversations = rawConversations.map((c) => enrichConversation(c, projectTitleMap));

    sendJson(res, 200, {
      ok: true,
      conversations,
      nextPageToken: resp.nextPageToken ?? '',
    });
    return;
  }

  if (routeKey === 'POST /api/get_conversation') {
    const body = await readJsonBody(req);
    const conversationId = requireNonEmptyString(body, 'conversationId');
    const resp = await callConversationService('GetConversation', { conversationId });
    const projects = readProjects();
    const projectTitleMap = new Map(projects.map((p) => [p.project_id, p.title]));
    const conversation = enrichConversation(resp.conversation || resp, projectTitleMap);
    sendJson(res, 200, {
      ok: true,
      conversation,
    });
    return;
  }

  if (routeKey === 'POST /api/create_conversation') {
    const body = await readJsonBody(req);
    const payload = {
      model: typeof body.model === 'string' && body.model.trim() ? body.model.trim() : 'pro',
    };
    if (typeof body.projectId === 'string' && body.projectId.trim()) {
      payload.projectId = body.projectId.trim();
    }
    if (typeof body.title === 'string' && body.title.trim()) {
      payload.title = body.title.trim();
    }
    if (typeof body.prompt === 'string' && body.prompt.length > 0) {
      payload.prompt = [{ text: String(body.prompt) }];
    }

    const resp = await callConversationService('CreateConversation', payload);
    sendJson(res, 200, {
      ok: true,
      conversation: resp.conversation || resp,
    });
    return;
  }

  if (routeKey === 'POST /api/send_as_user') {
    const body = await readJsonBody(req);
    const conversationId = requireNonEmptyString(body, 'conversationId');
    if (typeof body.message !== 'string' || !body.message.length) {
      throw new HttpError(400, 'Missing or invalid required field: message');
    }
    const args = ['send-message', '--as-user'];
    if (typeof body.model === 'string' && body.model.trim()) {
      args.push(`--model=${body.model.trim()}`);
    }
    args.push(conversationId, body.message);

    const projectId = typeof body.projectId === 'string' ? body.projectId : undefined;
    const result = await execAgentApi(args, { projectId, timeoutMs: 30000 });
    sendJson(res, 200, {
      ok: true,
      result,
    });
    return;
  }

  if (routeKey === 'POST /api/get_metadata') {
    const body = await readJsonBody(req);
    const conversationId = requireNonEmptyString(body, 'conversationId');
    const result = await execAgentApi(['get-conversation-metadata', conversationId], {
      timeoutMs: 15000,
    });
    sendJson(res, 200, {
      ok: true,
      metadata: result,
    });
    return;
  }

  sendJson(res, 404, { ok: false, error: 'Not Found' });
}

function writeEndpointFile(port) {
  fs.mkdirSync(sidecarDataDir, { recursive: true });
  const payload = {
    version: 1,
    pid: process.pid,
    host: BIND_HOST,
    port,
    token: authToken,
    started_at: new Date().toISOString(),
    app_data_dir: appDataDir,
    has_ls: hasLs,
    has_agentapi: hasAgentApi,
  };
  const tmpPath = `${endpointFile}.${process.pid}.tmp`;
  fs.writeFileSync(tmpPath, `${JSON.stringify(payload, null, 2)}\n`, 'utf8');
  fs.renameSync(tmpPath, endpointFile);
}

let cleanedUp = false;
function cleanupEndpointFile() {
  if (cleanedUp) {
    return;
  }
  cleanedUp = true;
  try {
    if (!fs.existsSync(endpointFile)) {
      return;
    }
    const existing = JSON.parse(fs.readFileSync(endpointFile, 'utf8'));
    if (existing && existing.pid === process.pid) {
      fs.unlinkSync(endpointFile);
    }
  } catch {
    // Best-effort cleanup on exit
  }
}

const server = http.createServer((req, res) => {
  handleRequest(req, res).catch((err) => {
    const statusCode = err instanceof HttpError ? err.statusCode : 500;
    const msg = redactSecrets(err?.message || 'Internal Server Error');
    if (!res.headersSent) {
      sendJson(res, statusCode, { ok: false, error: msg });
    } else {
      res.end();
    }
  });
});

server.listen(bindPort, BIND_HOST, () => {
  const addr = server.address();
  const port = typeof addr === 'object' && addr ? addr.port : bindPort;
  writeEndpointFile(port);
  console.log(
    `[wecom_bridge_sidecar] listening on ${BIND_HOST}:${port} (pid=${process.pid}, has_ls=${hasLs}, has_agentapi=${hasAgentApi})`,
  );
});

let shuttingDown = false;
function shutdown(signal) {
  if (shuttingDown) {
    return;
  }
  shuttingDown = true;
  console.log(`[wecom_bridge_sidecar] received ${signal}, shutting down...`);
  cleanupEndpointFile();
  server.close(() => {
    process.exit(0);
  });
  setTimeout(() => {
    process.exit(0);
  }, 1500).unref();
}

process.on('SIGINT', () => shutdown('SIGINT'));
process.on('SIGTERM', () => shutdown('SIGTERM'));
process.on('SIGHUP', () => shutdown('SIGHUP'));
if (process.platform === 'win32') {
  process.on('SIGBREAK', () => shutdown('SIGBREAK'));
}
