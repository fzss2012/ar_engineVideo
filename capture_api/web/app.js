const $ = (selector) => document.querySelector(selector);
const views = { library: "全部采集", diagnostics: "中止诊断", uploads: "上传任务", trash: "回收站" };
const states = { pending: "待上传", uploading: "上传中", finalizing: "校验中", received: "已接收",
  failed: "失败", canceled: "已取消", expired: "已过期" };
const previewLabels = { pending: "预览生成中", failed: "预览待重试", none: "无图像", ready: "封面暂不可用" };
const modes = { object: "物体", portrait: "人像", room: "房间", free: "自由" };
let token = "";
let refreshToken = "";
let renewal;
let passwordLogin = true;
let subject = "";
let ds;
let view = "library";
let folder;
let activeDetail;
let cursor;
let gridVersion = 0;
let detailVersion = 0;
let treeVersion = 0;
let dialogAction;
const expanded = new Set();

class ApiError extends Error {
  constructor(response, info) {
    const description = info?.details?.path ? info.details.path + " · " : "";
    super(description + (info?.message ?? "请求失败 (" + response.status + ")"));
    this.status = response.status;
    this.code = info?.code;
    this.retryable = info?.retryable || response.status === 429 || response.status >= 500;
    const retry = response.headers.get("Retry-After") ?? "0";
    this.retryAfter = Math.max(0, Number.isFinite(Number(retry)) ? Number(retry) * 1000 : Date.parse(retry) - Date.now()) || 0;
  }
}
async function send(path, { method = "GET", json, bytes, version } = {}, bearer = token) {
  const headers = bearer ? { Authorization: "Bearer " + bearer } : {};
  if (json !== undefined) headers["Content-Type"] = "application/json";
  if (bytes !== undefined) headers["Content-Type"] = "application/octet-stream";
  if (version !== undefined) headers["If-Match"] = '"' + version + '"';
  if (!path.startsWith("/v1/")) throw new Error("采集接口地址无效");
  const endpoint = new URL(path.slice(1), import.meta.url);
  const res = await fetch(endpoint, { method, headers, redirect: "error", cache: "no-store",
    body: bytes !== undefined ? bytes : json === undefined ? undefined : JSON.stringify(json) });
  if (!res.ok) {
    const info = await res.json().catch(() => null);
    throw new ApiError(res, info);
  }
  return res;
}
function applySession(issued) {
  token = issued.access_token;
  refreshToken = issued.refresh_token;
}
async function renewSession() {
  if (!renewal) {
    renewal = (async () => {
      try {
        const result = await send("/v1/auth/refresh", { method: "POST", json: { refresh_token: refreshToken } }, "");
        applySession(await result.json());
      } catch (error) {
        if (error.status === 401) {
          refreshToken = token = "";
        }
        throw error;
      }
    })().finally(() => renewal = undefined);
  }
  return renewal;
}
async function request(path, options) {
  const usedToken = token;
  try {
    return await send(path, options, usedToken);
  } catch (error) {
    if (error.status !== 401 || !refreshToken) throw error;
    if (usedToken === token) await renewSession();
    return send(path, options);
  }
}
async function closeSession() {
  if (renewal) await renewal.catch(() => {});
  const active = refreshToken;
  token = refreshToken = "";
  if (active) {
    await send("/v1/auth/logout", { method: "POST", json: { refresh_token: active } }, "");
  }
}
async function api(path, options) {
  const res = await request(path, options);
  return res.status === 204 ? undefined : res.json();
}
function dsPath(suffix = "") {
  return "/v1/datasets/" + encodeURIComponent(ds.slug) + suffix;
}
function capturePath(id) {
  return "/v1/captures/" + id;
}
function el(tag, label, className) {
  const node = document.createElement(tag);
  if (label != null) node.textContent = label;
  if (className) node.className = className;
  return node;
}
function button(label, action, className = "") {
  const node = el("button", label, className);
  node.type = "button";
  node.addEventListener("click", action);
  return node;
}
function bytesLabel(count) {
  return new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 }).format(count / 1000000) + " MB";
}
function dateLabel(value) {
  return value ? new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "short" }).format(new Date(value)) : "未记录";
}
function setNotice(message = "") {
  $("#notice").textContent = message;
}
function fail(error) {
  setNotice(error.status === 401 ? "令牌已过期，请退出并重新登录。" : error.message);
}
function launch(action) {
  return () => Promise.resolve().then(action).catch(fail);
}
function mediaImage(target, url, alt) {
  if (!url) return;
  const observer = new IntersectionObserver(async (entries) => {
    if (!entries.some((entry) => entry.isIntersecting)) return;
    observer.disconnect();
    try {
      const res = await request(url);
      const data = await res.blob();
      if (!target.isConnected) return;
      const image = el("img");
      image.alt = alt;
      const objectUrl = URL.createObjectURL(data);
      image.onload = image.onerror = () => URL.revokeObjectURL(objectUrl);
      image.src = objectUrl;
      target.replaceChildren(image);
    } catch (_) {
      // The placeholder remains usable when a derived object is unavailable.
    }
  });
  observer.observe(target);
}
function showStats() {
  const stats = ds.stats;
  $("#dataset-title").textContent = ds.title;
  $("#dataset-info").textContent = ds.description;
  $("#stats").replaceChildren(...[[stats.capture_count, "个采集包"], [stats.frame_count, "帧"],
    [bytesLabel(stats.total_bytes), "原包"], [stats.diagnostic_count, "个诊断包"]].map(([value, label]) => {
    const row = el("span", null, "stat");
    row.append(el("strong", value), document.createTextNode(label));
    return row;
  }));
}
function setCommands() {
  const manager = ds.role === "manager";
  const uploader = ds.role !== "viewer";
  $("#edit-dataset").hidden = !manager;
  $("#add-folder").hidden = !manager;
  $("#folder-actions").hidden = !manager || !folder || view !== "library";
  $("#upload").hidden = !uploader;
  $("#filters").hidden = view === "uploads";
  for (const btn of $("#views").children) {
    const name = btn.dataset.view;
    btn.hidden = (name === "uploads" && !uploader) || (name === "trash" && !manager);
    btn.classList.toggle("active", name === view && folder === undefined);
  }
}
function clearDetail() {
  activeDetail = undefined;
  ++detailVersion;
  $("#detail").hidden = true;
  $("#detail").replaceChildren();
  for (const card of $("#items").children) card.classList.remove("active");
}
async function navigate(next, destination) {
  view = next;
  folder = destination;
  clearDetail();
  setCommands();
  await Promise.all([loadTree(), loadGrid()]);
}
async function loadTree() {
  const stamp = ++treeVersion;
  const list = [button("根目录", launch(() => navigate("library", null)), folder === null ? "active" : "")];
  async function walk(parent, depth) {
    const data = await api(dsPath("/folders?parent_id=" + (parent ?? "root")));
    for (const item of data.items) {
      const row = el("div", null, "tree-row");
      for (let level = 0; level < depth; level++) row.append(el("span", "　"));
      const open = expanded.has(item.folder_id);
      const toggle = button(open ? "▾" : "▸", launch(async () => {
        if (open) expanded.delete(item.folder_id);
        else expanded.add(item.folder_id);
        await loadTree();
      }));
      toggle.setAttribute("aria-label", (open ? "收起 " : "展开 ") + item.name);
      toggle.setAttribute("aria-expanded", String(open));
      const go = button(item.name, launch(() => navigate("library", item)), folder?.folder_id === item.folder_id ? "active" : "");
      row.append(toggle, go);
      list.push(row);
      if (open) await walk(item.folder_id, depth + 1);
    }
  }
  try {
    await walk(null, 0);
    if (stamp === treeVersion) $("#tree").replaceChildren(...list);
  } catch (error) {
    if (stamp === treeVersion) fail(error);
  }
}
function tile(item) {
  const card = button("", launch(() => showDetail(item.capture_id)), "card");
  card.dataset.capture = item.capture_id;
  const cover = el("div", previewLabels[item.preview_state] ?? "无预览", "cover");
  mediaImage(cover, item.cover_url, item.title);
  const body = el("div", null, "card-body");
  const bad = item.integrity_state === "damaged";
  const status = bad ? "原件异常" : item.deleted_at ? "已删除" : item.capture_status === "aborted" ? "中止诊断" : "已接收";
  const phaseLine = [schemaLabel(item.schema_version) ? schemaLabel(item.schema_version) + " 包" : null,
    detailBadge(item)].filter(Boolean).join(" · ");
  body.append(el("h3", item.title), el("p", [item.num_frames + " 帧", bytesLabel(item.total_bytes),
    item.grade ? "评级 " + item.grade : null].filter(Boolean).join(" · "), "muted"),
    ...(phaseLine ? [el("p", phaseLine, "muted")] : []),
    el("span", status, "status" + (bad ? " warn" : "")));
  card.append(cover, body);
  return card;
}
function taskTile(item) {
  const card = el("article", null, "task-card");
  const progress = el("progress");
  progress.value = item.verified_bytes;
  progress.max = item.total_bytes || 1;
  card.append(el("h3", states[item.state]), el("p", item.purpose === "diagnostic" ? "诊断" : "归档", "muted"),
    el("p", item.upload_id, "muted"), progress,
    el("p", bytesLabel(item.verified_bytes) + " / " + bytesLabel(item.total_bytes), "muted"));
  if (item.last_error) card.append(el("p", item.last_error.message, "status warn"));
  if (["pending", "uploading", "finalizing"].includes(item.state)) {
    const path = "/v1/uploads/" + item.upload_id;
    card.append(button("查询进度", launch(async () => {
      const current = await api(path);
      setNotice(states[current.state] + " · " + bytesLabel(current.verified_bytes) +
        (current.last_error ? " · " + current.last_error.message : ""));
    })));
    if (item.subject_id === subject && ["pending", "uploading"].includes(item.state)) {
      card.append(button("续传此任务", launch(() => uploadDialog(item.upload_id))));
    }
    if (["pending", "uploading"].includes(item.state)) {
      card.append(button("取消任务", launch(() => confirmDialog("取消此上传任务？", async () => {
        await api(path + "/cancel", { method: "POST" });
        await loadGrid();
      }))));
    }
  }
  return card;
}
async function loadGrid(append = false) {
  const stamp = ++gridVersion;
  setNotice();
  $("#more").hidden = true;
  if (!append) {
    cursor = undefined;
    $("#items").replaceChildren(el("p", "正在加载采集记录", "empty"));
  }
  const params = new URLSearchParams({ limit: "24" });
  if (view !== "uploads") {
    params.set("view", view);
    if (folder !== undefined) params.set("folder_id", folder?.folder_id ?? "root");
    for (const [name, value] of new FormData($("#filters"))) {
      if (!value) continue;
      params.set(name, name === "from" || name === "to" ? new Date(value).toISOString() : value);
    }
  }
  if (append && cursor) params.set("cursor", cursor);
  try {
    const result = await api(dsPath((view === "uploads" ? "/uploads?" : "/captures?") + params));
    if (stamp !== gridVersion) return;
    const crumbs = [button(ds.title, launch(() => navigate("library")), "quiet")];
    for (const part of result.breadcrumb ?? []) {
      crumbs.push(el("span", "/"), button(part.name, launch(() => navigate("library", part)), "quiet"));
    }
    $("#crumbs").replaceChildren(...crumbs);
    $("#view-name").textContent = view === "library" && folder !== undefined ? folder?.name ?? "根目录" : views[view];
    if (!append) $("#items").replaceChildren();
    for (const item of result.items) $("#items").append(view === "uploads" ? taskTile(item) : tile(item));
    if (!append && result.items.length === 0) {
      $("#items").append(el("p", view === "uploads" ? "暂无上传任务" : "当前范围没有采集包", "empty"));
    }
    cursor = result.next_cursor;
    $("#more").hidden = !cursor;
  } catch (error) {
    if (stamp !== gridVersion) return;
    if (!append) $("#items").replaceChildren();
    fail(error);
  }
}
async function download(path, filename) {
  const res = await request(path);
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  const link = el("a");
  link.href = url;
  link.download = filename;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}
function detailLine(dl, name, value) {
  dl.append(el("dt", name), el("dd", value ?? "未记录"));
}
const yes = (flag) => flag === true ? "是" : flag === false ? "否" : "未记录";
function schemaLabel(value) {
  const match = typeof value === "string" ? value.match(/^gsplat_arengine_capture_(v[0-9.]+)$/) : null;
  return match ? match[1] : null;
}
function detailBadge(item) {
  if (item.detail_started === true) {
    const frames = item.detail_frames == null ? "?" : item.detail_frames;
    const limit = item.detail_max_frames == null ? "" : "/" + item.detail_max_frames;
    return (item.detail_ready === true ? "细节已达标 " : "细节未达标 ") + frames + limit + " 帧";
  }
  return item.detail_started === false ? "细节阶段未进行" : null;
}
function detailSummary(item) {
  if (item.detail_started !== true) return item.detail_started === false ? "未进行" : "未记录";
  const state = item.detail_ready === true ? "已达标" : item.detail_ready === false ? "未达标" : "状态未知";
  const frames = (item.detail_frames ?? "未记录") + " 帧";
  const limits = item.detail_target_frames != null || item.detail_max_frames != null
    ? "（目标 " + (item.detail_target_frames ?? "?") + " / 上限 " + (item.detail_max_frames ?? "?") + "）" : "";
  const cells = item.detail_cells_hit != null && item.detail_cells_total != null
    ? "，覆盖 " + item.detail_cells_hit + "/" + item.detail_cells_total : "";
  return state + " " + frames + limits + cells;
}
async function showDetail(id) {
  const stamp = ++detailVersion;
  const item = await api(capturePath(id));
  if (stamp !== detailVersion) return;
  activeDetail = item;
  for (const card of $("#items").children) card.classList.toggle("active", card.dataset.capture === id);
  const panel = $("#detail");
  panel.hidden = false;
  const header = el("header");
  const close = button("关闭", clearDetail, "quiet");
  header.append(el("h2", item.title), close);
  const dl = el("dl");
  detailLine(dl, "源会话", item.source_session_id);
  detailLine(dl, "目录", item.breadcrumb.map((place) => place.name).join(" / ") || "根目录");
  detailLine(dl, "采集时间", dateLabel(item.captured_at));
  detailLine(dl, "接收时间", dateLabel(item.published_at));
  detailLine(dl, "设备", [item.device?.manufacturer, item.device?.model, item.device?.os_version].filter(Boolean).join(" ") || null);
  detailLine(dl, "模式", modes[item.mode] ?? item.mode);
  detailLine(dl, "原包", item.num_frames + " 帧 · " + bytesLabel(item.total_bytes));
  detailLine(dl, "包版本", schemaLabel(item.schema_version) ?? item.schema_version);
  detailLine(dl, "细节阶段", detailSummary(item));
  detailLine(dl, "评级", item.grade);
  const coverage = item.coverage;
  detailLine(dl, "覆盖格", coverage?.cells_hit != null ? coverage.cells_hit + " / " + (coverage.cells_total ?? "?") : null);
  detailLine(dl, "IMU", yes(item.imu_present));
  detailLine(dl, "深度", "支持 " + yes(item.depth_supported) + " · 启用 " + yes(item.depth_enabled) + " · 含深度 " + yes(item.depth_present));
  detailLine(dl, "完整性", item.integrity_state === "verified" ? "已核验" : "原件异常");
  const validationKind = item.validation?.kind;
  detailLine(dl, "接收校验", validationKind === "diagnostic" ? "诊断结构检查通过"
    : validationKind === "strict-v1-2" || validationKind === "strict-v1-3" ? "严格完整性检查通过（" + validationKind + "）"
      : validationKind === "unknown" ? "未识别格式" : "严格完整性检查通过");
  const audit = item.validation?.audit;
  if (audit) {
    const reasons = Array.isArray(audit.reasons) ? audit.reasons.slice(0, 3).join("；") : "";
    detailLine(dl, "训练就绪", audit.training_ready ? "是（全部 MUST KPI 通过）"
      : "否" + (reasons ? " · " + reasons : ""));
  }
  if (item.capture_status === "aborted") {
    detailLine(dl, "中止原因", item.error);
    detailLine(dl, "跟踪原因", item.stop_tracking_reason);
  }
  detailLine(dl, "清单摘要", item.receipt?.inventory_sha256);
  if (item.validation?.warnings?.length) detailLine(dl, "校验提示", item.validation.warnings.join(" · "));
  const actions = el("div", null, "actions");
  const readable = !item.deleted_at && item.integrity_state === "verified";
  if (readable) actions.append(button("下载原包", launch(() => download(capturePath(id) + "/download", id + ".zip")), "primary"));
  if (ds.role === "manager") {
    if (item.deleted_at) {
      actions.append(button("恢复", launch(() => editCapture(item, "/restore", "POST"))));
    } else {
      actions.append(button("编辑或移动", launch(() => captureDialog(item))),
        button("移到回收站", launch(() => confirmDialog("移动到回收站？", () => editCapture(item, "", "DELETE")))));
    }
  }
  panel.replaceChildren(header, dl, actions);
  if (!readable || item.preview_state === "none") return;
  const title = el("h3", "帧预览");
  const frames = el("div", null, "frame-strip");
  const original = el("div");
  const more = button("加载帧", launch(() => loadFrames()), "quiet");
  let next;
  async function loadFrames() {
    more.disabled = true;
    try {
      const params = new URLSearchParams({ limit: "18" });
      if (next) params.set("cursor", next);
      const result = await api(capturePath(id) + "/frames?" + params);
      for (const frame of result.items) {
        const pick = button("", launch(() => openFrame(frame)));
        const thumb = el("div", frame.thumb_url ? "…" : "无缩略图", "cover");
        mediaImage(thumb, frame.thumb_url, "帧 " + frame.frame_id);
        pick.append(thumb, el("span", "帧 " + frame.frame_id));
        frames.append(pick);
      }
      next = result.next_cursor;
      more.hidden = !next;
    } finally {
      more.disabled = false;
    }
  }
  async function openFrame(frame) {
    const path = capturePath(id) + "/files/";
    const image = el("div", "正在读取原图", "cover");
    const meta = el("p", frame.width + " × " + frame.height + " · " + frame.timestamp_ns + " ns", "muted");
    const sidecars = el("div", null, "actions");
    if (frame.depth_file_id) sidecars.append(button("下载深度", launch(() => download(path + frame.depth_file_id, "depth-" + frame.frame_id + ".png"))));
    if (frame.confidence_file_id) sidecars.append(button("下载置信度", launch(() => download(path + frame.confidence_file_id, "confidence-" + frame.frame_id + ".png"))));
    original.replaceChildren(meta, image, sidecars);
    image.className = "original";
    mediaImage(image, path + frame.image_file_id, "帧 " + frame.frame_id + " 原图");
  }
  panel.append(title, frames, more, original);
  await loadFrames();
}
function input(label, name, value, type = "text") {
  const node = el("input");
  node.type = type;
  node.name = name;
  node.value = value ?? "";
  return labelled(label, node);
}
function labelled(label, field) {
  const wrapper = el("label", label);
  wrapper.append(field);
  return wrapper;
}
function dialog(title, fields, action, submit = "保存") {
  $("#dialog-title").textContent = title;
  $("#dialog-fields").replaceChildren(...fields);
  $("#dialog-status").textContent = "";
  $("#submit-dialog").textContent = submit;
  dialogAction = action;
  $("#dialog").showModal();
}
function confirmDialog(title, action) {
  dialog(title, [], action, "确认");
}
async function refresh() {
  ds = await api(dsPath());
  showStats();
  await Promise.all([loadTree(), loadGrid()]);
}
async function editCapture(item, suffix, method, json) {
  try {
    const result = await api(capturePath(item.capture_id) + suffix, { method, json, version: item.version });
    if (result && view !== "trash") await showDetail(item.capture_id);
    else clearDetail();
    await refresh();
  } catch (error) {
    if (error.status === 412) {
      await refresh();
      await showDetail(item.capture_id).catch(fail);
      $("#dialog").close();
      setNotice("采集已被更新。已重新加载，请重试。");
      return;
    }
    throw error;
  }
}
async function folderOptions(selected) {
  const select = el("select");
  select.name = "folder";
  const root = el("option", "根目录");
  root.value = "";
  select.append(root);
  async function walk(parent, prefix) {
    const result = await api(dsPath("/folders?parent_id=" + (parent ?? "root")));
    for (const item of result.items) {
      const name = prefix + item.name;
      const option = el("option", name);
      option.value = item.folder_id;
      select.append(option);
      await walk(item.folder_id, name + " / ");
    }
  }
  await walk(null, "");
  select.value = selected ?? "";
  return labelled("目标目录", select);
}
async function captureDialog(item) {
  dialog("编辑采集", [input("标题", "title", item.title), await folderOptions(item.folder_id)],
    (data) => editCapture(item, "", "PATCH", { title: data.get("title"), folder_id: data.get("folder") || null }));
}
async function directoryAction(item, method, json) {
  try {
    const result = await api("/v1/folders/" + item.folder_id, { method, json, version: item.version });
    folder = result;
    await refresh();
  } catch (error) {
    if (error.status === 412) {
      await navigate("library");
      $("#dialog").close();
      setNotice("目录已被更新。已重新加载，请重试。");
      return;
    }
    throw error;
  }
}
async function directoryDialog() {
  const item = folder;
  const remove = button("删除空目录", () => {
    $("#dialog").close();
    confirmDialog("删除该目录？", () => directoryAction(item, "DELETE"));
  }, "quiet");
  dialog("管理目录", [input("名称", "name", item.name), await folderOptions(item.parent_id), remove],
    (data) => directoryAction(item, "PATCH", { name: data.get("name"), parent_id: data.get("folder") || null }));
}

async function chooseDataset(slug) {
  const selected = await api("/v1/datasets/" + encodeURIComponent(slug));
  ds = selected;
  expanded.clear();
  $("#filters").reset();
  showStats();
  await navigate("library");
}
$("#switch-login").addEventListener("click", () => {
  passwordLogin = !passwordLogin;
  $("#password-fields").hidden = !passwordLogin;
  $("#token-fields").hidden = passwordLogin;
  $("#username").disabled = $("#password").disabled = !passwordLogin;
  $("#token").disabled = passwordLogin;
  $("#token").required = !passwordLogin;
  $("#token").value = $("#password").value = "";
  $("#switch-login").textContent = passwordLogin ? "使用短期令牌" : "使用密码";
});
$("#login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("#login-message").textContent = "";
  if ($("#submit-login").disabled) return;
  $("#submit-login").disabled = $("#switch-login").disabled = true;
  try {
    if (passwordLogin) {
      const response = await send("/v1/auth/login", {
        method: "POST", json: { username: $("#username").value.trim(), password: $("#password").value }
      }, "");
      applySession(await response.json());
    } else {
      token = $("#token").value.trim();
    }
    subject = (await api("/v1/me")).subject_id;
    const available = (await api("/v1/datasets")).items;
    if (!available.length) throw new Error("此身份没有可访问的数据集");
    $("#datasets").replaceChildren(...available.map((item) => {
      const option = el("option", item.title);
      option.value = item.slug;
      return option;
    }));
    await chooseDataset(available[0].slug);
    for (const id of ["workspace", "datasets", "sign-out"]) $("#" + id).hidden = false;
    $("#login").hidden = true;
  } catch (error) {
    await closeSession().catch(() => {});
    $("#login-message").textContent = error.message;
  } finally {
    $("#password").value = $("#token").value = "";
    $("#submit-login").disabled = $("#switch-login").disabled = false;
  }
});
$("#sign-out").addEventListener("click", async () => {
  $("#sign-out").disabled = true;
  await closeSession().catch(() => {});
  location.reload();
});
$("#datasets").addEventListener("change", launch(() => chooseDataset($("#datasets").value)));
$("#views").addEventListener("click", (event) => {
  if (event.target.dataset.view) launch(() => navigate(event.target.dataset.view))();
});
$("#filters").addEventListener("submit", (event) => {
  event.preventDefault();
  clearDetail();
  launch(() => loadGrid())();
});
$("#more").addEventListener("click", launch(() => loadGrid(true)));
$("#folder-actions").addEventListener("click", launch(directoryDialog));
$("#add-folder").addEventListener("click", () => {
  dialog("新建目录", [input("名称", "name", "")], async (data) => {
    await api(dsPath("/folders"), { method: "POST", json: { name: data.get("name"), parent_id: folder?.folder_id ?? null } });
    if (folder) expanded.add(folder.folder_id);
    await refresh();
  });
});
$("#edit-dataset").addEventListener("click", () => {
  dialog("编辑数据集", [input("标题", "title", ds.title), input("说明", "description", ds.description)], async (data) => {
    ds = await api(dsPath(), { method: "PATCH", json: { title: data.get("title"), description: data.get("description") } });
    $("#datasets").selectedOptions[0].textContent = ds.title;
    showStats();
    await loadGrid();
  });
});
$("#upload").addEventListener("click", launch(() => uploadDialog()));
$("#close-dialog").addEventListener("click", () => {
  if (!$("#submit-dialog").disabled) $("#dialog").close();
});
$("#dialog").addEventListener("cancel", (event) => {
  if ($("#submit-dialog").disabled) event.preventDefault();
});
$("#dialog-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const submit = $("#submit-dialog");
  if (submit.disabled) return;
  const fields = new FormData(event.currentTarget);
  submit.disabled = $("#close-dialog").disabled = true;
  $("#dialog-status").textContent = "";
  try {
    await dialogAction(fields);
    $("#dialog").close();
  } catch (error) {
    $("#dialog-status").textContent = error.message;
  } finally {
    submit.disabled = $("#close-dialog").disabled = false;
  }
});

const webJobs = "capture-upload-v1";
function localWebJobs() {
  try { return JSON.parse(localStorage.getItem(webJobs) || "{}"); } catch (_) { return {}; }
}
function saveWebJob(id, job) {
  const jobs = localWebJobs();
  jobs[id] = job;
  localStorage.setItem(webJobs, JSON.stringify(jobs));
}
function sha256(bytes) {
  return crypto.subtle.digest("SHA-256", bytes).then((hash) =>
    Array.from(new Uint8Array(hash), (value) => value.toString(16).padStart(2, "0")).join(""));
}
async function browserInventory(selection, purpose) {
  const local = new Map();
  let root;
  for (const file of selection) {
    const parts = file.webkitRelativePath.split("/");
    if (!root) root = parts[0];
    if (parts.length < 2 || parts[0] !== root || parts.some((part) => part === "" || part === "." || part === "..")) {
      throw new Error("请选择单个采集包目录");
    }
    const path = parts.slice(1).join("/");
    if (local.has(path)) throw new Error("本地目录含重名路径");
    local.set(path, file);
  }
  const decoder = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
  async function localText(path) {
    const file = local.get(path);
    if (!file || file.size > 32 * 1024 * 1024) throw new Error(path + " 缺失或超出大小限制");
    return decoder.decode(await file.arrayBuffer());
  }
  const manifest = JSON.parse(await localText("manifest.json"));
  const status = purpose === "archive" ? "completed" : "aborted";
  if (manifest.status !== status || manifest.capture_profile !== "single_source_v2" ||
      (manifest.schema_version !== "gsplat_arengine_capture_v1.2" &&
       manifest.schema_version !== "gsplat_arengine_capture_v1.3")) {
    throw new Error("采集包格式或状态与所选用途不一致");
  }
  const journal = await localText("frames.jsonl");
  if (journal && !journal.endsWith("\n")) throw new Error("frames.jsonl 最后一行没有换行");
  const frames = journal ? journal.slice(0, -1).split("\n") : [];
  if (frames.length > 3000 || manifest.num_frames !== frames.length || manifest.capture_stats?.frames !== frames.length ||
      (purpose === "archive" && (!frames.length || manifest.error !== null ||
        manifest.capture_stats.frames_enqueued !== frames.length || manifest.capture_stats.writer_discarded !== 0))) {
    throw new Error("采集包帧数不一致、超出限制或尚未收尾");
  }
  const paths = ["manifest.json", "frames.jsonl"];
  for (const [index, line] of frames.entries()) {
    try {
      const frame = JSON.parse(line);
      const name = "frame_" + String(index).padStart(6, "0");
      if (frame.frame_id !== index || frame.image_path !== "images/" + name + ".jpg") throw new Error();
      paths.push(frame.image_path);
      if (frame.depth_path != null) {
        if (frame.depth_path !== "depth/" + name + ".png") throw new Error();
        paths.push(frame.depth_path);
      }
      if (frame.confidence_path != null) {
        if (!frame.depth_path || frame.confidence_path !== "confidence/" + name + ".png") throw new Error();
        paths.push(frame.confidence_path);
      }
    } catch (_) {
      throw new Error("frames.jsonl 第 " + (index + 1) + " 行的帧号或文件引用无效");
    }
  }
  if (typeof manifest.imu_spec?.present !== "boolean") throw new Error("IMU 声明无效");
  if (manifest.imu_spec.present) {
    if (manifest.imu_spec.path !== "imu.csv") throw new Error("IMU 路径无效");
    paths.push("imu.csv");
  }
  if (paths.length > 3000) throw new Error("采集包文件数超过限制");
  const files = [];
  let total = 0;
  for (const path of paths) {
    const file = local.get(path);
    if (!file) throw new Error("缺少 " + path);
    if (file.size > 32 * 1024 * 1024 || (!file.size && !(purpose === "diagnostic" && path === "frames.jsonl"))) {
      throw new Error(path + " 的大小超出限制");
    }
    total += file.size;
    if (total > 512 * 1024 * 1024) throw new Error("采集包总大小超过限制");
    files.push({ path, size_bytes: file.size, sha256: await sha256(await file.arrayBuffer()) });
  }
  const canonical = [...files].sort((a, b) => a.path < b.path ? -1 : a.path > b.path ? 1 : 0)
    .map((file) => file.path + "\t" + file.size_bytes + "\t" + file.sha256 + "\n").join("");
  return { local, files, total, digest: await sha256(new TextEncoder().encode(canonical)) };
}
function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}
async function transferBrowser(jobKey, job, inventory, progress, stop) {
  let current;
  let failures = 0;
  const body = { client_upload_id: job.client, purpose: job.purpose, folder_id: job.folder, files: inventory.files };
  while (!stop()) {
    const path = job.upload ? "/v1/uploads/" + job.upload : undefined;
    try {
      if (!current) {
        current = path ? await api(path) : await api(dsPath("/uploads"), { method: "POST", json: body });
        if (current.total_bytes !== inventory.total || current.files.length !== inventory.files.length ||
            (job.capture && current.capture_id !== job.capture) || (job.upload && current.upload_id !== job.upload)) {
          throw new Error("远端任务与本地清单不一致");
        }
        job.upload = current.upload_id;
        job.capture = current.capture_id;
        saveWebJob(jobKey, job);
      }
      progress.value = current.verified_bytes;
      if (current.state === "received") {
        const receipt = current.receipt;
        if (receipt?.state !== "received" || receipt.upload_id !== job.upload || receipt.capture_id !== job.capture ||
            receipt.file_count !== inventory.files.length || receipt.total_bytes !== inventory.total ||
            receipt.inventory_sha256 !== inventory.digest || receipt.dataset !== ds.slug ||
            receipt.capture_status !== (job.purpose === "archive" ? "completed" : "aborted")) {
          throw new Error("回执与本地清单不一致");
        }
        job.receipt = receipt;
        saveWebJob(jobKey, job);
        return receipt;
      }
      if (current.state === "finalizing") {
        $("#dialog-status").textContent = current.last_error?.message ?? "原文件已上传，正在校验。";
        current = undefined;
        await sleep(1800);
        continue;
      }
      if (!["pending", "uploading"].includes(current.state)) {
        job.terminal = current.state;
        saveWebJob(jobKey, job);
        throw new Error(current.last_error?.message ?? states[current.state]);
      }
      const next = current.files.find((file) => !file.verified);
      if (!next) {
        await api("/v1/uploads/" + job.upload + "/complete", { method: "POST" });
        current = undefined;
      } else {
        const original = inventory.local.get(next.path);
        const expected = inventory.files.find((file) => file.path === next.path);
        if (!original || !expected) throw new Error("任务包含清单之外的文件");
        const content = await original.arrayBuffer();
        if (expected.size_bytes !== content.byteLength || expected.sha256 !== await sha256(content)) {
          job.terminal = "local_changed";
          saveWebJob(jobKey, job);
          throw new Error(next.path + " 已变化，请重新建立上传清单");
        }
        const result = await api("/v1/uploads/" + job.upload + "/files/" + next.file_id, { method: "PUT", bytes: content });
        next.verified = true;
        current.verified_bytes = result.verified_bytes;
        $("#dialog-status").textContent = "服务端已核验 " + bytesLabel(result.verified_bytes);
      }
      failures = 0;
    } catch (error) {
      if (error.code === "UPLOAD_EXPIRED") {
        job.terminal = "expired";
        saveWebJob(jobKey, job);
      }
      const queryAgain = ["FILES_MISSING", "UPLOAD_STATE_CONFLICT"].includes(error.code);
      if (!(error instanceof TypeError || error.retryable || queryAgain) || ++failures > 7) throw error;
      current = undefined;
      $("#dialog-status").textContent = "正在查询任务并重试";
      await sleep(Math.max(error.retryAfter || 0, Math.min(30000, 600 * 2 ** failures)) + Math.random() * 600);
    }
  }
  return undefined;
}
async function uploadDialog(resumeId) {
  setNotice();
  if (!crypto.subtle) throw new Error("通过 HTTPS 打开页面后可以计算上传摘要");
  const jobs = localWebJobs();
  const existing = resumeId ? Object.entries(jobs).find(([, job]) =>
    job.upload === resumeId && job.subject === subject && job.dataset === ds.slug) : undefined;
  if (resumeId && !existing) throw new Error("请在创建此任务的客户端继续上传");
  const select = el("input");
  select.type = "file";
  select.webkitdirectory = true;
  select.required = true;
  const purposeLabel = labelled("用途", el("select"));
  const purpose = purposeLabel.querySelector("select");
  for (const [value, label] of [["archive", "正常归档"], ["diagnostic", "上传诊断"]]) {
    const option = el("option", label);
    option.value = value;
    purpose.append(option);
  }
  const directory = await folderOptions(existing ? existing[1].folder : folder?.folder_id ?? null);
  const destination = directory.querySelector("select");
  const progress = el("progress");
  progress.hidden = true;
  let paused = false;
  const pause = button("暂停", () => {
    paused = true;
    $("#dialog-status").textContent = "正在暂停";
  });
  pause.hidden = true;
  if (existing) {
    purpose.value = existing[1].purpose;
    purpose.disabled = destination.disabled = true;
  }
  dialog(existing ? "继续上传" : "上传采集包", [labelled("采集包目录", select), directory, purposeLabel, progress, pause],
    async () => {
      $("#dialog-status").textContent = "正在计算原文件摘要";
      const inventory = await browserInventory(select.files, purpose.value);
      const fingerprint = JSON.stringify([subject, ds.slug, destination.value, purpose.value, inventory.digest]);
      if (existing && existing[0] !== fingerprint) throw new Error("所选目录与已保存的任务清单不一致");
      let job = existing?.[1] ?? localWebJobs()[fingerprint];
      if (!job || job.terminal || job.receipt) {
        job = { subject, dataset: ds.slug, client: crypto.randomUUID(), folder: destination.value || null, purpose: purpose.value };
        saveWebJob(fingerprint, job);
      }
      progress.max = inventory.total;
      progress.value = 0;
      progress.hidden = pause.hidden = false;
      paused = false;
      try {
        const receipt = await transferBrowser(fingerprint, job, inventory, progress, () => paused);
        await refresh();
        setNotice(receipt ? "已接收 · " + receipt.capture_id : "已暂停，可从上传任务继续。");
      } finally {
        pause.hidden = true;
      }
    }, "开始上传");
}
