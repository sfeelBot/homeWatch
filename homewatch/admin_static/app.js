"use strict";
// All server data goes into the DOM through textContent only, never parsed as markup.
const TOKEN = document.querySelector('meta[name="admin-token"]').content;
const $ = (id) => document.getElementById(id);
const KIND = { person: "사람", voice: "음성" };
const SOURCE = { depth: "깊이", rgb: "일반 카메라", audio: "마이크" };
const FULL = [0, 0, 1, 1];
const REVEAL_MS = 30000;  // revealed secrets hide again after this long
let cfg = null;
let roi = FULL.slice();

// data-path -> label shown in error text
const LABEL = {
  "depth.min_area_px": "최소 크기 (깊이)", "depth.min_mm": "가까운 한계", "depth.max_mm": "먼 한계",
  "depth.delta_mm": "민감도", "depth.consecutive_frames": "연속 프레임 (깊이)",
  "rgb.min_area_frac": "최소 크기 (일반 카메라)", "rgb.consecutive_frames": "연속 프레임 (일반 카메라)",
  "alerts.cooldown_s": "쿨다운", "alerts.snapshot_keep": "보관할 이벤트", "alerts.armed": "시작할 때 감시",
  "ntfy.url": "푸시 주소", "ntfy.topic": "푸시 토픽", "depth.roi": "감지 구역", "rgb.roi": "감지 구역",
};
const RESTART_LABEL = [["camera.", "카메라"], ["server.", "폰 API 주소와 포트"], ["audio.", "마이크"]];

async function api(method, path, body) {
  const opt = { method, headers: { "X-Admin-Token": TOKEN } };
  if (body !== undefined) {
    opt.headers["Content-Type"] = "application/json";
    opt.body = JSON.stringify(body);
  }
  const r = await fetch(path, opt);
  let data = null;
  try { data = await r.json(); } catch (e) { /* empty body */ }
  if (!r.ok) throw Object.assign(new Error((data && data.detail) || r.statusText), { status: r.status, data });
  return data;
}

const getPath = (o, p) => p.split(".").reduce((a, k) => a[k], o);
function setPath(o, p, v) {
  const keys = p.split(".");
  const last = keys.pop();
  keys.reduce((a, k) => (a[k] = a[k] || {}), o)[last] = v;
}

/* ---- ROI ---- */
const frame = $("frame");
const box = $("roi");
const roiInputs = [...document.querySelectorAll("[data-roi]")];

function roiValid() { return roi[0] < roi[2] && roi[1] < roi[3]; }
function flagRoi() {
  const bad = !roiValid();
  roiInputs.forEach((el, i) => {
    const wrong = bad && (i % 2 === 0 ? roi[0] >= roi[2] : roi[1] >= roi[3]);
    if (wrong) { el.setAttribute("aria-invalid", "true"); el.setAttribute("aria-describedby", "roi-hint"); }
    else { el.removeAttribute("aria-invalid"); el.removeAttribute("aria-describedby"); }
  });
}
function drawBox() {
  box.hidden = roi.every((v, i) => v === FULL[i]);
  box.style.left = roi[0] * 100 + "%";
  box.style.top = roi[1] * 100 + "%";
  box.style.width = Math.max(0, roi[2] - roi[0]) * 100 + "%";
  box.style.height = Math.max(0, roi[3] - roi[1]) * 100 + "%";
}
function drawRoi() {
  drawBox();
  roiInputs.forEach((el, i) => { el.value = Math.round(roi[i] * 100); });
  flagRoi();
}
function setRoi(v) { roi = v.map((n) => Math.round(n * 1000) / 1000); drawRoi(); markDirty(); }

let anchor = null;
let startRoi = null;  // value at pointerdown: a click or an aborted drag restores this
const point = (e) => {
  const r = frame.getBoundingClientRect();
  return [Math.min(1, Math.max(0, (e.clientX - r.left) / r.width)),
          Math.min(1, Math.max(0, (e.clientY - r.top) / r.height))];
};
function abortDrag() {
  if (!anchor) return;
  anchor = null;
  roi = startRoi.slice();
  drawRoi();
}
frame.addEventListener("pointerdown", (e) => {
  if (!e.isPrimary || e.button !== 0) return;
  anchor = point(e);
  startRoi = roi.slice();
  frame.setPointerCapture(e.pointerId);
});
frame.addEventListener("pointermove", (e) => {
  if (!anchor) return;
  const p = point(e);
  roi = [Math.min(anchor[0], p[0]), Math.min(anchor[1], p[1]), Math.max(anchor[0], p[0]), Math.max(anchor[1], p[1])];
  drawRoi();
});
frame.addEventListener("pointerup", () => {
  if (!anchor) return;
  anchor = null;
  if (roi[2] - roi[0] < 0.02 || roi[3] - roi[1] < 0.02) roi = startRoi.slice();  // a click is not a zone
  setRoi(roi);
});
frame.addEventListener("pointercancel", abortDrag);
frame.addEventListener("lostpointercapture", abortDrag);  // after a normal pointerup anchor is already null
roiInputs.forEach((el, i) => el.addEventListener("input", () => {
  const v = Number(el.value) / 100;
  if (el.value !== "" && Number.isFinite(v)) { roi[i] = Math.min(1, Math.max(0, v)); markDirty(); drawBox(); flagRoi(); }
}));
$("roi-reset").addEventListener("click", () => setRoi(FULL));

const live = $("live");
const nosignal = $("nosignal");
let retry = null;
live.addEventListener("load", () => { nosignal.hidden = true; live.hidden = false; });
live.addEventListener("error", () => {
  live.hidden = true; nosignal.hidden = false;
  clearTimeout(retry);
  retry = setTimeout(() => { live.src = "/admin/live.mjpg?t=" + Date.now(); }, 5000);
});
live.src = "/admin/live.mjpg";

/* ---- config form ---- */
const fields = [...document.querySelectorAll("[data-path]")];
fields.forEach((el) => { el.name = el.dataset.path; });
roiInputs.forEach((el, i) => { el.name = "roi" + i; });
const msg = $("save-msg");
function say(text, err) { msg.textContent = text; msg.dataset.err = err ? "true" : "false"; }
function markDirty() { say("저장하지 않은 변경이 있습니다.", false); }
function clearInvalid() {
  fields.forEach((el) => { el.removeAttribute("aria-invalid"); el.removeAttribute("aria-describedby"); });
}
fields.forEach((el) => el.addEventListener("input", () => {
  el.removeAttribute("aria-invalid"); el.removeAttribute("aria-describedby"); markDirty();
}));

function fill() {
  fields.forEach((el) => {
    const v = getPath(cfg, el.dataset.path);
    if (el.type === "checkbox") el.checked = v; else el.value = v;
  });
  clearInvalid();
  roi = cfg.depth.roi.slice();
  drawRoi();
  $("topic").textContent = cfg.ntfy.topic ? "설정됨 (가려짐)" : "없음 (푸시 꺼짐)";
  frame.style.setProperty("--ar", cfg.camera.width + " / " + cfg.camera.height);
}

async function loadConfig() {
  const r = await api("GET", "/admin/config");
  cfg = r.config;
  fill();
  showRestart(r.restart_required);
}

function restartLabel(name) {
  if (LABEL[name]) return LABEL[name];
  const hit = RESTART_LABEL.find(([p]) => name.startsWith(p));
  return hit ? hit[1] : name;
}
function showRestart(list) {
  const n = $("restart");
  n.hidden = !list.length;
  const names = [...new Set(list.map(restartLabel))];
  n.textContent = list.length ? "다시 시작해야 적용되는 항목: " + names.join(", ") : "";
}

function collect() {
  const out = {};
  fields.forEach((el) => {
    let v;
    if (el.type === "checkbox") v = el.checked;
    else if (el.type === "number") v = el.value === "" ? NaN : Number(el.value);
    else v = el.value.trim();
    if (typeof v === "number" && Number.isNaN(v)) v = null;  // server rejects with the field path
    setPath(out, el.dataset.path, v);
  });
  const r = roi.map((n) => Math.round(n * 10000) / 10000);
  setPath(out, "depth.roi", r);
  setPath(out, "rgb.roi", r);
  return out;
}

// server field names look like "depth.delta_mm", "depth.min_mm/max_mm", "depth.roi"
function invalidElements(field) {
  if (!field) return [];
  const names = field.split("/").map((p, i, a) => (p.includes(".") ? p : a[0].split(".")[0] + "." + p));
  if (names.some((n) => n.endsWith(".roi"))) return roiInputs;
  return fields.filter((el) => names.includes(el.dataset.path));
}
function failText(err) {
  if (err.status === 400) {
    const field = err.data && err.data.field;
    const label = field && (LABEL[field] || (field.split("/")[0] && LABEL[field.split("/")[0]]));
    return label ? "저장하지 못했습니다. '" + label + "' 값을 확인하세요." : "저장하지 못했습니다. 입력한 값을 확인하세요.";
  }
  if (err.status === 413) return "저장하지 못했습니다. 보낸 내용이 너무 큽니다.";
  if (err.status === 500) return "저장하지 못했습니다. 서버에서 설정을 적용하지 못해 이전 값으로 되돌렸습니다.";
  return "저장하지 못했습니다. 서버와 연결할 수 없습니다.";
}

$("form").addEventListener("submit", async (e) => {
  e.preventDefault();
  clearInvalid();
  try {
    const r = await api("PUT", "/admin/config", collect());
    await loadConfig();
    say(r.topic_cleared ? "푸시 주소가 바뀌어 푸시 토픽을 지웠습니다. '새로 만들기'로 다시 만드세요."
        : r.applied.length ? "저장했고 바로 적용했습니다." : "바뀐 값이 없습니다.", false);
    hidePairing();
  } catch (err) {
    const bad = invalidElements(err.data && err.data.field);
    bad.forEach((el) => { el.setAttribute("aria-invalid", "true"); el.setAttribute("aria-describedby", "save-msg"); });
    if (bad.length) bad[0].focus();
    say(failText(err), true);
  }
});
$("revert").addEventListener("click", () => { if (cfg) { fill(); say("", false); } });

$("topic-new").addEventListener("click", async () => {
  if (!window.confirm("새 푸시 토픽을 만들면 폰의 구독을 다시 설정해야 합니다. 계속할까요?")) return;
  try { await api("POST", "/admin/ntfy/topic"); await loadConfig(); hidePairing(); say("새 토픽을 만들었습니다. 폰 연결에서 확인하세요.", false); }
  catch (err) { say("토픽을 만들지 못했습니다. " + (err.status === 500 ? "이전 값으로 되돌렸습니다." : "서버와 연결할 수 없습니다."), true); }
});

/* ---- status, arm, relearn ---- */
async function refreshStatus() {
  try {
    const s = await api("GET", "/admin/status");
    $("arm-state").dataset.on = String(s.armed);
    $("arm-text").textContent = s.armed ? "감시 중" : "해제됨";
    $("arm-btn").textContent = s.armed ? "해제" : "감시 켜기";
    $("st-camera").textContent = s.camera === null ? "없음" : s.camera === "starting" ? "시작 중" : s.camera === "depth" ? "깊이 카메라" : "일반 카메라";
    $("st-mic").textContent = s.mic ? "켜짐" : "없음";
    $("st-fps").textContent = s.fps + " fps";
    const api_ = $("st-api");
    api_.textContent = s.api === "up" ? s.api_addr : "시작 실패 (포트 사용 중)";
    api_.dataset.bad = String(s.api !== "up");
    if (!pairing) $("pair-url").textContent = "http://" + s.api_addr;
    showRestart(s.restart_required);
  } catch (err) {
    $("arm-text").textContent = "연결 끊김";
    $("arm-state").dataset.on = "false";
  }
}
$("arm-btn").addEventListener("click", async () => {
  const want = $("arm-state").dataset.on !== "true";
  try { await api("POST", "/admin/arm", { armed: want }); } catch (err) { say("감시 상태를 바꾸지 못했습니다.", true); }
  refreshStatus();
});

let cd = null;
$("relearn").addEventListener("click", async () => {
  if (cd) return;
  try { await api("POST", "/admin/relearn"); } catch (err) {
    $("relearn-msg").textContent = err.status === 429 ? "방금 요청했습니다. 잠시 뒤에 다시 시도하세요." : "요청하지 못했습니다.";
    return;
  }
  let left = 10;
  $("relearn").disabled = true;
  const tick = () => {
    if (left <= 0) { clearInterval(cd); cd = null; $("relearn").disabled = false; $("relearn-msg").textContent = "학습을 마쳤습니다."; return; }
    $("relearn-msg").textContent = "학습 중, 화면 밖으로 비켜 주세요 (" + left + "초)";
    left -= 1;
  };
  tick(); cd = setInterval(tick, 1000);
});

/* ---- pairing (secrets only shown on demand, auto-hidden) ---- */
let pairing = null;
let hideTimer = null;
function hidePairing() {
  clearTimeout(hideTimer);
  pairing = null;
  $("pair-token").textContent = "숨김";
  $("pair-ntfy").textContent = "숨김";
  $("tok-show").textContent = "보기";
  $("tok-show").setAttribute("aria-pressed", "false");
  $("tok-copy").disabled = true;
}
document.addEventListener("visibilitychange", () => { if (document.hidden) hidePairing(); });
$("tok-show").addEventListener("click", async () => {
  if (pairing) { hidePairing(); return; }
  try {
    pairing = await api("GET", "/admin/pairing");
    $("pair-url").textContent = pairing.url;
    $("pair-token").textContent = pairing.token;
    $("pair-ntfy").textContent = pairing.ntfy_topic ? pairing.ntfy_url + "/" + pairing.ntfy_topic : "푸시 꺼짐";
    $("tok-show").textContent = "숨기기";
    $("tok-show").setAttribute("aria-pressed", "true");
    $("tok-copy").disabled = false;
    $("tok-msg").textContent = "30초 뒤에 자동으로 숨깁니다.";
    hideTimer = setTimeout(hidePairing, REVEAL_MS);
  } catch (err) { $("tok-msg").textContent = "불러오지 못했습니다."; }
});
$("tok-copy").addEventListener("click", async () => {
  try { await navigator.clipboard.writeText(pairing.token); $("tok-msg").textContent = "복사했습니다."; }
  catch (err) { $("tok-msg").textContent = "복사하지 못했습니다. 직접 선택해 복사하세요."; }
});

/* ---- events ---- */
const fmt = new Intl.DateTimeFormat("ko-KR", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false });
function row(ev) {
  const li = document.createElement("li");
  const parts = [["when", fmt.format(new Date(ev.ts))], ["what", KIND[ev.kind] || ev.kind]];
  const d = [SOURCE[ev.source] || ev.source];
  if (ev.detail && ev.detail.distance_mm) d.push((ev.detail.distance_mm / 1000).toFixed(1) + " m");
  if (ev.has_snapshot) d.push("스냅샷 있음");
  parts.push(["more", d.join(" · ")]);
  parts.forEach(([cls, text]) => { const s = document.createElement("span"); s.className = cls; s.textContent = text; li.appendChild(s); });
  return li;
}
async function refreshEvents() {
  try {
    const list = await api("GET", "/admin/events?limit=20");
    const ol = $("events");
    ol.replaceChildren();
    if (!list.length) {
      const li = document.createElement("li");
      li.className = "empty"; li.style.display = "block"; li.textContent = "아직 감지된 이벤트가 없습니다.";
      ol.appendChild(li);
    } else list.forEach((ev) => ol.appendChild(row(ev)));
  } catch (err) { /* keep the last list */ }
}

loadConfig().catch(() => say("설정을 불러오지 못했습니다. 서버와 연결할 수 없습니다.", true));
refreshStatus(); refreshEvents();
setInterval(refreshStatus, 2000);
setInterval(refreshEvents, 5000);
