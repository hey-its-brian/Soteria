import { ICONS } from "./icons.js";

/* ---- Small helpers ------------------------------------------------------ */

const $ = (id) => document.getElementById(id);
const SVG = "http://www.w3.org/2000/svg";

/** h("div.panel.cut", {onclick}, child, ...) builds an element. Text is always text, never HTML. */
function h(spec, props, ...kids) {
  if (props instanceof Node || Array.isArray(props) || typeof props !== "object") { kids.unshift(props); props = null; }
  const [tag, ...cls] = spec.split(".");
  const el = document.createElement(tag || "div");
  if (cls.length) el.className = cls.join(" ");
  for (const [k, v] of Object.entries(props ?? {})) {
    if (v == null || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className += ` ${v}`;
    else if (k === "value" || k === "checked") el[k] = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  el.append(...kids.flat(3).filter((c) => c != null && c !== false && c !== ""));
  return el;
}

function icon(name) {
  const s = document.createElementNS(SVG, "svg"), p = document.createElementNS(SVG, "path");
  s.setAttribute("viewBox", "0 0 24 24"); s.setAttribute("class", "i"); s.setAttribute("aria-hidden", "true");
  p.setAttribute("d", ICONS[name] ?? ICONS.server);
  s.append(p);
  return s;
}

async function api(method, path, body) {
  let r;
  try {
    r = await fetch(`/api/${path}`, {
      method, headers: { "X-Soteria": "1", ...(body !== undefined && { "Content-Type": "application/json" }) },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch { throw new Error("Soteria is not answering. Is the container running?"); }
  const data = await r.json().catch(() => ({}));
  if (r.status === 401 && !["login", "session"].includes(path)) { gate(); throw new Error("Sign in again"); }
  if (!r.ok) throw new Error(typeof data.detail === "string" ? data.detail : `Something went wrong (HTTP ${r.status})`);
  return data;
}

function toast(text, kind = "ok") {
  const t = h("div.cut", { class: kind }, text);
  $("toast").append(t);
  setTimeout(() => t.remove(), kind === "bad" ? 9000 : 4500);
}

/** Run an action from a button: blocks double clicks and shows any error. */
async function act(btn, fn) {
  if (btn) btn.disabled = true;
  try { return await fn(); } catch (e) { toast(e.message, "bad"); } finally { if (btn) btn.disabled = false; }
}

const button = (text, onclick, cls = "", props = {}) =>
  h("button.btn.cut", { type: "button", class: cls, onclick: (e) => onclick(e.currentTarget), ...props }, text);

/** A button that must be pressed twice. */
function sureButton(text, sure, fn) {
  let armed = 0;
  return button(text, (b) => {
    if (armed) { clearTimeout(armed); armed = 0; act(b, fn); return; }
    b.textContent = sure; b.classList.add("sure");
    armed = setTimeout(() => { armed = 0; b.textContent = text; b.classList.remove("sure"); }, 4000);
  }, "sm no");
}

/* ---- Words for times and sizes (always in the server's time zone) ------- */

let TZ = "UTC";
const fmt = (ts, o) => new Intl.DateTimeFormat("en-US", { timeZone: TZ, hourCycle: "h23", ...o }).format(new Date(ts * 1000));
const clock = (ts) => fmt(ts, { hour: "2-digit", minute: "2-digit" });
const dayOf = (ts) => fmt(ts, { weekday: "short", month: "short", day: "numeric" });
const isoDay = (ts) => new Intl.DateTimeFormat("en-CA", { timeZone: TZ }).format(new Date(ts * 1000));

function when(ts) {
  if (!ts) return "never";
  const now = Date.now() / 1000, d = isoDay(ts);
  if (d === isoDay(now)) return `today ${clock(ts)}`;
  if (d === isoDay(now - 86400)) return `yesterday ${clock(ts)}`;
  if (d === isoDay(now + 86400)) return `tomorrow ${clock(ts)}`;
  return `${dayOf(ts)}, ${clock(ts)}`;
}
function span(s) {
  s = Math.max(0, Math.round(s));
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ${Math.floor((s % 3600) / 60)} min`;
  return `${Math.floor(s / 86400)} d ${Math.floor((s % 86400) / 3600)} h`;
}
const ago = (ts) => (ts ? `${span(Date.now() / 1000 - ts)} ago` : "never");
function size(n) {
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < 4) { n /= 1024; i++; }
  return `${n < 10 && i ? n.toFixed(1) : Math.round(n)} ${u[i]}`;
}
const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

const STATES = {
  ok: ["OK", "ok"], notice: ["OK, WITH A NOTICE", "warn"], unchanged: ["UNCHANGED", "ok"], failed: ["FAILED", "bad"], overdue: ["OVERDUE", "bad"],
  running: ["BACKING UP", "live"], queued: ["WAITING IN LINE", "live"], setup: ["NEEDS SETUP", "warn"], waiting: ["NO BACKUP YET", "warn"],
  off: ["OFF", "off"], cancelled: ["CANCELLED", "warn"],
};
const state = (s) => h("span.state", { class: STATES[s][1] }, STATES[s][0]);

/* ---- Shell -------------------------------------------------------------- */

let O = null;           // the last overview
let view = null;        // { refresh } of the page being shown
let stopDecode = () => {};
const NAV = [["", "DASHBOARD"], ["systems", "SYSTEMS"], ["log", "LOG"], ["settings", "SETTINGS"]];
const route = () => location.hash.replace(/^#\/?/, "").split("/").map(decodeURIComponent);
const go = (path) => { location.hash = `#/${path}`; };

function applyLook(o) {
  document.documentElement.dataset.accent = o.accent;
  document.documentElement.dataset.effects = o.effects ? "on" : "off";
}

function drawBar() {
  const here = route()[0];
  const busy = O.systems.filter((s) => s.active).length;
  const low = !O.disk.ok || !O.disk.mounted;
  $("bar").replaceChildren(h("div.in",
    h("a.brand", { href: "#/" }, "SOTERIA", h("b", "//")),
    h("nav", { "aria-label": "Pages" }, NAV.map(([p, t]) => h("a.btn.cut", { href: `#/${p}`, "aria-current": p === here ? "page" : null }, t))),
    h("div.stats",
      h("span.stat", { class: busy ? "" : "idle", title: "Backups running or waiting" }, icon("clock"), busy ? `${busy} RUNNING` : "IDLE"),
      h("a.stat", { href: "#/settings", class: low ? "bad" : "", title: O.disk.problem ?? "Free space in the backup folder" }, icon("disk"), O.disk.total ? size(O.disk.free) : "NO DISK"),
      h("a.stat", { href: "#/log/warning", class: O.warnings ? "bad" : "idle", title: "Warnings since you last opened the log" }, icon("alert"), String(O.warnings))),
  ));
}

function drawTicker() {
  const run = O.systems.find((s) => s.state === "running");
  const bad = O.systems.filter((s) => ["failed", "overdue"].includes(s.state));
  let text, cls = "", tag = "SYS>";
  if (O.disk.problem) { text = O.disk.problem; cls = "bad"; tag = "DISK>"; }
  else if (!O.disk.mounted) { text = `${O.disk.path} is not mapped to the server. Backups there are lost when the container is updated.`; cls = "bad"; tag = "DISK>"; }
  else if (run) text = `BACKING UP ${run.name}${run.step ? `  //  ${run.step}` : ""}  //  ${span(Date.now() / 1000 - run.active.started)}`;
  else if (bad.length) { text = `${bad.map((s) => s.name).join(", ")}: ${bad[0].last?.message ?? "no recent good backup"}`; cls = "bad"; tag = "WARNING>"; }
  else {
    const on = O.systems.filter((s) => s.enabled), next = nextUp()[0];
    text = [`${on.length} OF ${O.systems.length} SYSTEMS ON`, plural(O.backups, "BACKUP"), `${size(O.used)} USED`, `${size(O.disk.free)} FREE`,
      next && `NEXT ${next.name} ${when(next.next_run)}`].filter(Boolean).join("  //  ").toUpperCase();
  }
  const f = $("ticker");
  f.hidden = false; f.className = cls;
  const old = f.querySelector(".t");
  if (old && f.dataset.tag === tag) { if (f.dataset.text !== text) { stopDecode(); old.textContent = text; } }
  else { f.replaceChildren(h("div.in.cut", h("span.tag", tag), h("span.t", text))); if (!old) decode(f.querySelector(".t"), text); }
  f.dataset.tag = tag; f.dataset.text = text;
}

/** The home screen's scrambled line that locks in from left to right. */
function decode(el, text) {
  if (!O.effects || matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  const noise = "!<>-_/\\[]{}=+*^?#%&0123456789ABCDEFXZ", t0 = performance.now(), ms = 1400;
  const timer = setInterval(() => {
    const p = (performance.now() - t0 - ms / 3) / (ms * 2 / 3);
    if (p >= 1) { stopDecode(); el.textContent = text; return; }
    const lock = Math.max(0, p) * text.length;
    el.textContent = [...text].map((c, i) => (i < lock || c === " " ? c : noise[Math.floor(Math.random() * noise.length)])).join("");
  }, 40);
  stopDecode = () => clearInterval(timer);
}

const nextUp = () => O.systems.filter((s) => s.enabled && s.next_run && !s.missing.length).sort((a, b) => a.next_run - b.next_run);

const page = (...kids) => { $("main").replaceChildren(...kids.flat().filter(Boolean)); };
const section = (title) => h("div.sec", h("h2", `// ${title}`));

/* ---- Dashboard ---------------------------------------------------------- */

function verdict() {
  const n = (...st) => O.systems.filter((s) => st.includes(s.state)).length;
  const on = O.systems.filter((s) => s.enabled).length;
  if (O.disk.problem) return ["DISK PROBLEM", "bad", O.disk.problem];
  if (n("failed")) return [`${n("failed")} FAILED`, "bad", O.systems.filter((s) => s.state === "failed").map((s) => s.name).join(", ")];
  if (n("overdue")) return [`${n("overdue")} OVERDUE`, "bad", "The last good backup is too old"];
  if (!on) return ["NOTHING IS ON", "warn", "Open SYSTEMS and pick the first one to set up"];
  if (n("setup")) return [`${n("setup")} TO SET UP`, "warn", O.systems.filter((s) => s.state === "setup").map((s) => s.name).join(", ")];
  if (n("waiting")) return [`${n("waiting")} WITHOUT BACKUP`, "warn", O.systems.filter((s) => s.state === "waiting").map((s) => s.name).join(", ")];
  return ["ALL CLEAR", "ok", `${plural(on, "system")} backed up on schedule`];
}

function dashboard() {
  const time = h("div.clock"), date = h("div.day"), rest = h("div"), right = h("div");
  const tickClock = () => {
    const now = Date.now() / 1000;
    time.replaceChildren(clock(now), h("small", fmt(now, { second: "2-digit" }).padStart(2, "0")));
    date.textContent = fmt(now, { weekday: "long", day: "numeric", month: "short", year: "numeric" }).toUpperCase();
  };
  const refresh = () => {
    const [big, cls, small] = verdict(), d = O.day, used = O.disk.total ? 1 - O.disk.free / O.disk.total : 0;
    rest.replaceChildren(
      h("section", h("h2", "STATUS"), h("div.verdict", { class: cls }, big), h("p.label", small)),
      h("section", h("h2", "NEXT UP"),
        nextUp().slice(0, 3).map((s) => h("div.kv", h("span", s.name), h("span.label", when(s.next_run)))),
        !nextUp().length && h("p.label", "Nothing is scheduled")),
      h("section", h("h2", "LAST 24 HOURS"),
        h("div.kv", h("span", "Worked"), h("span", { class: "ok" }, String((d.ok ?? 0) + (d.unchanged ?? 0)))),
        h("div.kv", h("span", "With a notice"), h("span", { class: d.notice ? "warn" : "off" }, String(d.notice ?? 0))),
        h("div.kv", h("span", "Failed"), h("span", { class: d.failed ? "bad" : "off" }, String(d.failed ?? 0)))),
      h("section", h("h2", "BACKUP DISK"),
        h("div.meter", { class: used > 0.9 ? "warn" : "", role: "img", "aria-label": `${Math.round(used * 100)}% full` }, h("i", { style: `width:${used * 100}%` })),
        h("div.kv", h("span", "Free"), h("span.label", `${size(O.disk.free)} of ${size(O.disk.total)}`)),
        h("div.kv", h("span", "Used by Soteria"), h("span.label", size(O.used)))),
    );
    const rows = O.systems.map((s) => h("tr", { class: s.enabled ? "" : "dead" },
      h("td", h("a.sys", { href: `#/systems/${s.id}` }, icon(s.icon), s.name)),
      h("td", state(s.state)),
      h("td.wide", dayStrip(s)),
      h("td", s.last_good ? h("span", { title: when(s.last_good) }, ago(s.last_good)) : h("span.label", "never")),
      h("td.wide.next", s.enabled && s.next_run ? when(s.next_run) : "-"),
      h("td.num.wide", s.backups ? String(s.backups) : "-"),
      h("td.num", s.size ? size(s.size) : "-")));
    right.replaceChildren(
      h("div.panel.cut.tab", section("BACKUP STATUS"), h("div.scroll", h("table",
        h("thead", h("tr", h("th", "System"), h("th", "Status"), h("th.wide", "Last 14 days"), h("th", "Last good backup"), h("th.wide", "Next"), h("th.num.wide", "Kept"), h("th.num", "Size"))),
        h("tbody", rows)))),
      h("div.panel.cut.tab", section("RECENT NOTICES AND WARNINGS"),
        O.recent.length ? logLines(O.recent) : h("p.empty", "Nothing out of the ordinary has happened yet.")),
    );
  };
  page(
    h("div.head", h("h1", "// DASHBOARD"), h("span.grow"),
      button("BACK UP EVERYTHING NOW", (b) => act(b, async () => {
        const r = await api("POST", "run-all");
        toast(r.queued ? `${plural(r.queued, "backup")} started` : "Turn on a system first", r.queued ? "ok" : "bad");
        await poll();
      }))),
    h("div.dash", h("div.livep.cut.tab", time, date, rest), right));
  tickClock(); refresh();
  const timer = setInterval(tickClock, 1000);
  return { refresh, leave: () => clearInterval(timer) };
}

function dayStrip(s) {
  const cells = O.history.systems[s.id];
  const words = { ok: "worked", unchanged: "unchanged", notice: "with a notice", cancelled: "cancelled", failed: "failed" };
  const bad = cells.filter((c) => c === "failed").length;
  return h("div.days", { role: "img", "aria-label": `Last 14 days: ${cells.filter(Boolean).length} days with backups, ${bad} with failures` },
    cells.map((c, i) => h("i", { class: { ok: "ok", unchanged: "ok", notice: "notice", cancelled: "notice", failed: "failed" }[c] ?? "", title: `${O.history.dates[i]}: ${words[c] ?? "no backup"}` })));
}

/* ---- System tiles ------------------------------------------------------- */

function systems() {
  const grid = h("div.tiles");
  const line = (s) => ({
    ok: () => ago(s.last_good), notice: () => `${ago(s.last_good)}, with a notice`, off: () => "", setup: () => "needs setup",
    waiting: () => "no backup yet", failed: () => "last backup failed", overdue: () => `overdue, ${ago(s.last_good)}`,
    running: () => s.step || "backing up...", queued: () => "waiting in line",
  })[s.state]();
  const refresh = () => {
    const focus = document.activeElement?.dataset?.id;
    grid.replaceChildren(...O.systems.map((s) => {
      return h("a.tile.cut.tab", { href: `#/systems/${s.id}`, class: s.enabled ? s.state : "is-off", "data-id": s.id },
        h("span.key", { "aria-hidden": "true" }, s.enabled ? s.hotkey : "OFF"), icon(s.icon), h("h2", s.name),
        s.enabled ? h("span", { class: STATES[s.state][1] === "ok" ? "label" : STATES[s.state][1] }, line(s)) : h("span", "disabled"));
    }));
    if (focus) grid.querySelector(`[data-id="${focus}"]`)?.focus();
  };
  const on = O.systems.filter((s) => s.enabled).length;
  page(h("div.head", h("h1", "// SELECT SYSTEM"), h("span.label.grow", `${on} of ${O.systems.length} on. Open a grey one to turn it on.`),
    h("span.label.wide", "Press a tile's letter to open it")), grid);
  refresh();
  return { refresh };
}

/* ---- One system --------------------------------------------------------- */

const TABS = [["backups", "BACKUPS"], ["setup", "SETUP"], ["schedule", "SCHEDULE & RETENTION"], ["restore", "HOW TO RESTORE"], ["log", "LOG"]];

async function system(id, tab) {
  let S = await api("GET", `systems/${encodeURIComponent(id)}`);
  tab ||= S.missing.length || (!S.enabled && !S.backups) ? "setup" : "backups";
  const top = h("div.panel.cut.tab"), body = h("div");
  let tabView = null;

  const reload = async () => { S = await api("GET", `systems/${id}`); drawTop(); tabView?.refresh?.(); };
  const save = async (changes) => { S = await api("PUT", `systems/${id}`, changes); await poll(); drawTop(); };

  function drawTop() {
    const busy = S.active, last = S.last;
    top.replaceChildren(
      h("div.top", icon(S.icon),
        h("div.grow", h("h1", S.name), h("p.label", S.about)),
        h("label.switch", h("input", {
          type: "checkbox", role: "switch", checked: S.enabled,
          onchange: async (e) => {
            const on = e.target.checked;
            await act(e.target, () => save({ enabled: on }));
            if (S.enabled !== on) { e.target.checked = S.enabled; if (S.missing.length) go(`systems/${id}/setup`); }
          },
        }), S.enabled ? "ON" : "OFF")),
      h("div.top", { style: "margin-top:18px" },
        h("div.grow", h("div", state(S.state), busy && S.step ? h("span.label", `  ${S.step}`) : null),
          h("p.label.msg", busy ? "" : S.state === "setup" ? `Fill in first: ${S.missing.join(", ")}` : last ? `${when(last.finished)}: ${last.message}` : S.enabled ? `First backup ${when(S.next_run)}` : "Backups are off for this system")),
        busy
          ? button("CANCEL", (b) => act(b, async () => { await api("POST", `runs/${busy.id}/cancel`); toast("Cancelling"); await poll(); await reload(); }), "no")
          : button("BACK UP NOW", (b) => act(b, async () => { await api("POST", `systems/${id}/run`); await poll(); await reload(); }), "go", { disabled: S.missing.length > 0 })),
    );
  }

  const tabs = { backups: backupsTab, setup: setupTab, schedule: scheduleTab, restore: restoreTab, log: logTab };
  if (!tabs[tab]) tab = "backups";
  page(h("div.head", h("a.btn.cut", { href: "#/systems" }, icon("back"), "SYSTEMS")), top,
    h("div.tabs", TABS.map(([k, t]) => h("a.btn.cut", { href: `#/systems/${id}/${k}`, "aria-current": k === tab ? "page" : null }, t))), body);
  drawTop();
  tabView = tabs[tab]();

  function backupsTab() {
    const open = new Map();
    const refresh = () => {
      const kept = S.runs.filter((r) => r.dir), lost = S.runs.filter((r) => !r.dir && !["ok", "notice", "queued", "running"].includes(r.status)).slice(0, 12);
      const keep = S.keep_mode === "count" ? `the newest ${plural(S.keep_count, "backup")}` : `backups from the last ${plural(S.keep_days, "day")}`;
      body.replaceChildren(
        h("div.panel.cut.tab", section("KEPT BACKUPS"),
          h("p.label", `Keeping ${keep}, in ${S.folder}`),
          kept.length ? h("div.scroll", h("table", { style: "margin-top:12px" }, h("tbody", kept.map((r) => {
            const files = open.get(r.id);
            return [h("tr", h("td", { style: "white-space:nowrap" }, when(r.finished)), h("td", state(r.status)), h("td.num", size(r.size)), h("td.msg.wide", r.message),
              h("td", h("div.row", { style: "flex-wrap:nowrap;justify-content:flex-end" },
                button("FILES", (b) => act(b, async () => {
                  if (open.has(r.id)) open.delete(r.id); else open.set(r.id, await api("GET", `runs/${r.id}`));
                  refresh();
                }), "sm", { "aria-pressed": String(!!files) }),
                button("CHECK", (b) => act(b, async () => { const v = await api("POST", `runs/${r.id}/verify`); toast(v.message, v.ok ? "ok" : "bad"); }), "sm"),
                sureButton("DELETE", "SURE?", async () => { await api("DELETE", `runs/${r.id}`); toast("Backup deleted"); await poll(); await reload(); })))),
              files && h("tr", h("td", { colspan: 5 }, h("div.files", h("p.label", files.path),
                files.artifacts.map((a) => h("div.kv", h("a", { href: `/api/runs/${r.id}/files/${encodeURIComponent(a.name)}`, download: "" }, a.name), h("span.label", `${plural(a.files, "file")}, ${size(a.size)}`))))))];
          })))) : h("p.empty", "There are no backups yet.")),
        lost.length ? h("div.panel.cut", section("OTHER RUNS"), h("div.scroll", h("table", h("tbody", lost.map((r) =>
          h("tr", h("td", { style: "white-space:nowrap" }, when(r.finished)), h("td", state(r.status)), h("td.msg", r.message))))))) : "",
      );
    };
    refresh();
    return { refresh };
  }

  function setupTab() {
    const f = formFor(S.fields, S.config), out = h("div", { role: "status" });
    const store = async () => { const changed = f.changes(); if (Object.keys(changed).length) await save({ config: changed }); f.saved(S.config); };
    const say = (text, kind) => out.replaceChildren(h("div.say", { class: kind }, text));
    body.replaceChildren(h("div.panel.cut.tab", section("SETUP"),
      h("form", { onsubmit: (e) => { e.preventDefault(); act(e.submitter, async () => { await store(); toast("Saved"); }); } },
        f.el,
        h("div.row", h("button.btn.cut.go", { type: "submit" }, "SAVE"),
          button("SAVE AND TEST", (b) => act(b, async () => {
            await store();
            say("Testing...", "");
            const r = await api("POST", `systems/${id}/test`);
            say(r.message, r.ok ? "ok" : "bad");
          }))),
        out)));
    return {};
  }

  function scheduleTab() {
    const cron = cronEditor(S.cron);
    const count = h("input", { type: "number", min: 1, max: 3650, value: S.keep_count, id: "kc" }), days = h("input", { type: "number", min: 1, max: 3650, value: S.keep_days, id: "kd" });
    const skip = h("input", { type: "checkbox", role: "switch", checked: S.skip_unchanged });
    let mode = S.keep_mode;
    const modes = h("div.seg"), detail = h("div.f");
    const drawMode = () => {
      modes.replaceChildren(
        button("BY NUMBER", () => { mode = "count"; drawMode(); }, "", { "aria-pressed": String(mode === "count") }),
        button("BY AGE", () => { mode = "days"; drawMode(); }, "", { "aria-pressed": String(mode === "days") }));
      detail.replaceChildren(...(mode === "count"
        ? [h("label", { for: "kc" }, "How many backups to keep"), count]
        : [h("label", { for: "kd" }, "Remove backups older than this many days"), days]),
        h("p.help", "The newest backup, and the newest one without problems, are never removed."));
    };
    drawMode();
    body.replaceChildren(h("form", { style: "max-width:none;gap:0", onsubmit: (e) => {
      e.preventDefault();
      act(e.submitter, async () => {
        await save({ cron: cron.value(), keep_mode: mode, keep_count: count.value, keep_days: days.value, skip_unchanged: skip.checked });
        toast("Saved");
      });
    } },
      h("div.panel.cut.tab", section("SCHEDULE"), cron.el),
      h("div.panel.cut.tab", section("RETENTION"), h("div", { style: "display:grid;gap:18px" }, modes, detail,
        h("div.f", h("label.switch", skip, "Skip a backup when nothing changed"), h("p.help", "Your kept backups are then all different from each other, which reaches further back in time.")))),
      h("div", { style: "margin-top:18px" }, h("button.btn.cut.go", { type: "submit" }, "SAVE"))));
    return {};
  }

  function restoreTab() {
    body.replaceChildren(h("div.panel.cut.tab", section("HOW TO RESTORE"), markdown(S.restore),
      h("p.help", `These steps are also saved as HOW-TO-RESTORE.md in ${S.folder}, so you can read them without Soteria.`)));
    return {};
  }

  function logTab() { return logPanel(body, { system: id, level: "debug" }); }

  return {
    refresh: () => {
      const o = O.systems.find((s) => s.id === id);
      if (o && (o.state !== S.state || o.step !== S.step || o.last?.id !== S.last?.id || o.backups !== S.backups)) reload().catch(() => {});
      else if (tab === "log") tabView.refresh();
    },
    leave: () => tabView?.leave?.(),
  };
}

/** Soteria's public SSH key, with a button to copy it. */
function keyBox(key) {
  const box = h("pre.key", key);
  return [box, h("div", button("COPY", async () => {
    try { await navigator.clipboard.writeText(key); toast("Copied"); }
    catch { getSelection().selectAllChildren(box); toast("Selected. Press Cmd+C to copy."); }
  }, "sm"))];
}

/** A form built from the fields a module declares. */
function formFor(fields, config) {
  const values = { ...config }, touched = new Set(), el = h("div", { style: "display:grid;gap:20px" });
  let stored = { ...config };
  const boxes = fields.map((f) => {
    const id = `f-${f.key}`, set = (v) => { values[f.key] = v; touched.add(f.key); show(); };
    let input;
    if (f.type === "bool") {
      return [f, h("div.f", h("label.switch", h("input", { type: "checkbox", role: "switch", checked: !!values[f.key], onchange: (e) => set(e.target.checked) }), f.label), f.help && h("p.help", f.help))];
    }
    if (f.type === "select") {
      input = h("select", { id, onchange: (e) => set(e.target.value) }, f.options.map(([v, t]) => h("option", { value: v }, t)));
      input.value = values[f.key];
    } else if (f.type === "lines") {
      input = h("textarea", { id, spellcheck: "false", oninput: (e) => set(e.target.value), value: values[f.key] });
    } else if (f.type === "password") {
      input = h("input", { id, type: "password", autocomplete: "new-password", placeholder: stored[f.key] ? "Saved. Type to replace it." : "", oninput: (e) => { values[f.key] = e.target.value; touched.add(f.key); } });
      const clear = stored[f.key] && !f.required ? button("CLEAR", () => { input.value = ""; input.placeholder = "Will be removed when you save"; values[f.key] = ""; touched.add(f.key); }, "sm") : null;
      return [f, h("div.f", h("label", { for: id }, f.label), clear ? h("div.row", { style: "flex-wrap:nowrap" }, input, clear) : input, f.help && h("p.help", f.help))];
    } else if (f.type === "key") {
      return [f, h("div.f", h("span.lab", f.label), ...keyBox(values[f.key]), f.help && h("p.help", f.help))];
    } else {
      input = h("input", { id, type: f.type === "number" ? "number" : "text", spellcheck: "false", autocapitalize: "off", autocomplete: "off", value: values[f.key], oninput: (e) => { values[f.key] = e.target.value; touched.add(f.key); } });
    }
    return [f, h("div.f", h("label", { for: id }, f.label), input, f.help && h("p.help", f.help))];
  });
  const show = () => boxes.forEach(([f, box]) => { box.hidden = !Object.entries(f.when).every(([k, v]) => values[k] === v); });
  el.append(...boxes.map(([, box]) => box));
  show();
  return {
    el,
    changes: () => Object.fromEntries([...touched].map((k) => [k, values[k]])),
    saved: (config) => { stored = { ...config }; touched.clear(); },
  };
}

/* ---- Schedule editor ---------------------------------------------------- */

const WEEK = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];

function readCron(c) {
  const [m, hr, dom, mon, dow] = c.split(" "), num = (x) => /^\d+$/.test(x), time = `${hr.padStart(2, "0")}:${m.padStart(2, "0")}`;
  if (mon === "*" && num(m)) {
    if (dom === "*" && dow === "*" && (hr === "*" || /^\*\/\d+$/.test(hr))) return { kind: "hours", every: hr === "*" ? 1 : +hr.slice(2), m };
    if (num(hr) && dom === "*" && dow === "*") return { kind: "day", time };
    if (num(hr) && dom === "*" && /^[0-6]$/.test(dow)) return { kind: "week", time, dow };
    if (num(hr) && num(dom) && dow === "*") return { kind: "month", time, dom };
  }
  return { kind: "custom" };
}

function cronEditor(cron) {
  const p = readCron(cron);
  const kind = h("select.short", { id: "ck", onchange: draw }, [["hours", "Every few hours"], ["day", "Every day"], ["week", "Every week"], ["month", "Every month"], ["custom", "Custom (cron)"]].map(([v, t]) => h("option", { value: v }, t)));
  kind.value = p.kind;
  const every = h("select.short", { id: "ce", onchange: preview }, [1, 2, 3, 4, 6, 8, 12].map((n) => h("option", { value: n }, n === 1 ? "hour" : `${n} hours`)));
  if (p.every && ![1, 2, 3, 4, 6, 8, 12].includes(p.every)) { kind.value = "custom"; } else every.value = p.every ?? 6;
  const time = h("input", { type: "time", id: "ct", value: p.time ?? "03:00", onchange: preview });
  const dow = h("select.short", { id: "cw", onchange: preview }, WEEK.map((d, i) => h("option", { value: i }, d)));
  dow.value = p.dow ?? 0;
  const dom = h("select.short", { id: "cd", onchange: preview }, Array.from({ length: 28 }, (_, i) => h("option", { value: i + 1 }, String(i + 1))));
  if (p.dom && +p.dom > 28) kind.value = "custom"; else dom.value = p.dom ?? 1;
  const raw = h("input", { id: "cr", value: cron, spellcheck: "false", oninput: () => { clearTimeout(raw.t); raw.t = setTimeout(preview, 300); } });
  const parts = h("div.row"), next = h("p.label"), el = h("div", { style: "display:grid;gap:14px" }, parts, next);

  function value() {
    const [hh, mm] = (time.value || "03:00").split(":").map(Number);
    return {
      hours: () => `${p.m ?? 0} ${every.value === "1" ? "*" : `*/${every.value}`} * * *`, day: () => `${mm} ${hh} * * *`, week: () => `${mm} ${hh} * * ${dow.value}`,
      month: () => `${mm} ${hh} ${dom.value} * *`, custom: () => raw.value.trim(),
    }[kind.value]();
  }
  function draw() {
    const lab = (id, t, input) => [h("label", { for: id }, t), input];
    if (kind.value === "custom" && document.activeElement === kind) raw.value = raw.value || cron;
    parts.replaceChildren(h("label.sr", { for: "ck" }, "How often"), kind, ...{
      hours: () => lab("ce", "every", every), day: () => lab("ct", "at", time), week: () => [...lab("cw", "on", dow), ...lab("ct", "at", time)],
      month: () => [...lab("cd", "on day", dom), ...lab("ct", "at", time)], custom: () => lab("cr", "minute, hour, day, month, weekday", raw),
    }[kind.value]());
    preview();
  }
  async function preview() {
    const c = value();
    try {
      const r = await api("GET", `schedule?cron=${encodeURIComponent(c)}`);
      if (c !== value()) return;
      next.className = r.ok ? "label" : "bad";
      next.textContent = r.ok ? `Next runs: ${r.next.map(when).join("  //  ")} (${TZ})` : "That is not a valid cron expression. Example: 30 2 * * 1-5";
    } catch (e) { next.textContent = e.message; }
  }
  draw();
  return { el, value };
}

/* ---- Log ---------------------------------------------------------------- */

const nameOf = (id) => (id ? O.systems.find((s) => s.id === id)?.name ?? id : "SOTERIA");

function logLines(rows) {
  return h("div.log", rows.map((r) => h("div.l", { class: r.level },
    h("span", `${dayOf(r.ts)} ${fmt(r.ts, { hour: "2-digit", minute: "2-digit", second: "2-digit" })}`.replace(/^\w+, /, "")), h("span.lv", r.level.toUpperCase()),
    h("span", nameOf(r.system)), h("span.m", r.message))));
}

function logPanel(where, { system = "", level = "info" }) {
  const fixed = system;
  let rows = [], q = "", more = true, busy = false;
  const list = h("div"), foot = h("div", { style: "margin-top:14px" }), bar = h("div.row", { style: "margin-bottom:16px" });
  const query = (x) => new URLSearchParams({ level, system, q, ...x }).toString();
  const draw = () => {
    list.replaceChildren(rows.length ? logLines(rows) : h("p.empty", "Nothing in the log matches."));
    foot.replaceChildren(more && rows.length ? button("OLDER", (b) => act(b, older)) : "");
  };
  const load = async () => { rows = await api("GET", `logs?${query()}`); more = rows.length === 200; draw(); };
  const older = async () => { const r = await api("GET", `logs?${query({ before: rows.at(-1).id })}`); more = r.length === 200; rows.push(...r); draw(); };
  const newer = async () => {
    if (busy) return;
    busy = true;
    try {
      const r = await api("GET", `logs?${query({ after: rows[0]?.id ?? 0 })}`);
      if (r.length) { rows = [...r, ...rows]; draw(); }
    } catch { /* the next poll tries again */ } finally { busy = false; }
  };
  const levels = h("div.seg", { role: "group", "aria-label": "Show this level and everything above it" });
  const drawLevels = () => levels.replaceChildren(...[["warning", "WARNING"], ["notice", "NOTICE +"], ["info", "INFO +"], ["debug", "DEBUG (ALL)"]].map(([k, t]) =>
    button(t, () => { level = k; drawLevels(); act(null, load); }, "sm", { "aria-pressed": String(k === level) })));
  drawLevels();
  bar.append(levels,
    fixed ? "" : h("select.short", { "aria-label": "System", onchange: (e) => { system = e.target.value; act(null, load); } },
      h("option", { value: "" }, "All systems"), h("option", { value: "soteria" }, "Soteria itself"), O.systems.map((s) => h("option", { value: s.id }, s.name))),
    h("input", { type: "search", placeholder: "Search", "aria-label": "Search the log", style: "width:220px", oninput: (e) => { q = e.target.value; clearTimeout(bar.t); bar.t = setTimeout(() => act(null, load), 250); } }),
    h("span.grow"),
    button("DOWNLOAD", () => { location.href = `/api/logs/download?${query()}`; }, "sm"));
  where.replaceChildren(h("div.panel.cut.tab", section("LOG"), bar, list, foot));
  act(null, load);
  return { refresh: newer };
}

function log(level) {
  const el = h("div");
  page(h("div.head", h("h1", "// LOG"), h("span.label", "INFO is what worked. NOTICE is anything out of the ordinary. WARNING is every failure. DEBUG is everything.")), el);
  api("POST", "logs/seen").then(poll).catch(() => {});
  return logPanel(el, { level: ["debug", "info", "notice", "warning"].includes(level) ? level : "info" });
}

/* ---- Settings ----------------------------------------------------------- */

async function settings() {
  let C = await api("GET", "settings");
  const save = async (x, msg = "Saved") => { C = await api("PUT", "settings", x); await poll(); toast(msg); };
  const field = (label, input, help) => { input.id ||= `s-${label.replace(/\W/g, "")}`; return h("div.f", h("label", { for: input.id }, label), input, help && h("p.help", help)); };
  const pick = (value, options, onchange) => { const s = h("select.short", { onchange }, options.map(([v, t]) => h("option", { value: v }, t))); s.value = value; return s; };
  const toggle = (label, on, help) => { const i = h("input", { type: "checkbox", role: "switch", checked: on }); return [i, h("div.f", h("label.switch", i, label), help && h("p.help", help))]; };
  const form = (fn, ...kids) => h("form", { onsubmit: (e) => { e.preventDefault(); act(e.submitter, fn); } }, kids, h("div", h("button.btn.cut.go", { type: "submit" }, "SAVE")));
  const panel = (t, ...kids) => h("div.panel.cut.tab", section(t), kids);

  // Where backups go
  const dir = h("input", { value: C.backup_dir, spellcheck: "false" }), browser = h("div");
  const browse = async (path) => {
    const b = await api("GET", `browse?path=${encodeURIComponent(path)}`);
    browser.replaceChildren(h("div.files", h("p", b.path, " ", h("span", { class: b.mounted ? "ok" : "warn" }, b.path === "/" ? "" : b.mounted ? "(mapped to the server)" : "(only inside the container)")),
      h("div.seg", { style: "margin-top:10px" }, b.path !== "/" && button("UP", (x) => act(x, () => browse(b.parent)), "sm"),
        b.folders.map((n) => button(n, (x) => act(x, () => browse(`${b.path === "/" ? "" : b.path}/${n}`)), "sm")),
        b.path !== "/" && button("USE THIS FOLDER", () => { dir.value = b.path; browser.replaceChildren(); }, "sm go"))));
  };
  const comp = pick(C.compression, [["gzip", "gzip (opens anywhere)"], ["zstd", "zstd (faster and smaller, needs zstd to open)"], ["none", "None"]]);
  const [verify, verifyBox] = toggle("Read every backup back after writing it", C.verify, "Catches a bad disk at once. Takes a little longer.");
  const free = h("input", { type: "number", min: 0, step: "any", value: C.min_free_gb });

  // Log
  const [dbg, dbgBox] = toggle("Record debug messages", C.log_debug, "Everything Soteria does, including each web request and command. Passwords are never written to the log.");
  const dbgDays = h("input", { type: "number", min: 1, max: 365, value: C.log_debug_days }), logDays = h("input", { type: "number", min: 1, max: 3650, value: C.log_days });

  // Alerts
  const url = h("input", { value: C.notify.url, spellcheck: "false", placeholder: "https://" }), token = h("input", { type: "password", autocomplete: "new-password", placeholder: C.notify_token ? "Saved. Type to replace it." : "" });
  const lvl = pick(C.notify.level, [["warning", "Only failures"], ["notice", "Failures and notices"], ["info", "Every backup"]]);
  const alertRest = h("div", { style: "display:grid;gap:20px" }, field("Address", url, "ntfy: the topic, such as https://ntfy.sh/my-topic. Discord: the webhook of a channel."), field("Access token", token, "Only if the address needs one."), field("Send", lvl));
  const kind = pick(C.notify.kind, [["off", "Nowhere"], ["ntfy", "ntfy"], ["discord", "Discord"], ["webhook", "Another webhook (JSON)"]], () => { alertRest.hidden = kind.value === "off"; });
  alertRest.hidden = kind.value === "off";
  const saveAlerts = () => save({ notify: { kind: kind.value, url: url.value, level: lvl.value }, ...(token.value && { notify_token: token.value }) });

  // Password
  const cur = h("input", { type: "password", autocomplete: "current-password" }), neu = h("input", { type: "password", autocomplete: "new-password", minlength: 8 });

  const hosts = h("div");
  const drawHosts = () => hosts.replaceChildren(...(C.ssh_hosts.length ? C.ssh_hosts.map((x) => h("div.kv", h("span", x), sureButton("FORGET", "SURE?", async () => {
    await api("DELETE", `ssh-hosts/${encodeURIComponent(x)}`); C = await api("GET", "settings"); drawHosts();
  }))) : [h("p.label", "None yet")]));
  drawHosts();

  const colors = [["NETRUNNER", "#00f0ff"], ["ARASAKA", "#ff2a6d"], ["NOMAD", "#f3e600"], ["MILITECH", "#39ff14"]], look = h("div.seg");
  const drawLook = () => look.replaceChildren(...colors.map(([n, c], i) => button([h("span", { style: `width:14px;height:14px;background:${c}` }), n], (b) => act(b, async () => { await save({ accent: i }); drawLook(); }), "", { "aria-pressed": String(C.accent === i) })));
  drawLook();
  const fx = h("input", { type: "checkbox", role: "switch", checked: C.effects, onchange: (e) => act(e.target, () => save({ effects: e.target.checked })) });

  page(h("div.head", h("h1", "// SETTINGS"), h("span.label", `Soteria ${C.version}, time zone ${C.tz}`)),
    panel("BACKUPS", form(() => save({ backup_dir: dir.value, compression: comp.value, verify: verify.checked, min_free_gb: Number(free.value) }).then(() => { dir.value = C.backup_dir; }),
      h("div.f", h("label", { for: "s-dir" }, "Backup folder"), h("div.row", { style: "flex-wrap:nowrap" }, Object.assign(dir, { id: "s-dir" }), button("BROWSE", (b) => act(b, () => browse(dir.value || "/")))),
        h("p.help", "One folder for everything. Each system gets its own folder inside it. Earlier backups are not moved when you change this."), browser),
      !C.disk.mounted && h("div.say.bad", "This folder only exists inside the container. Map it to a folder on the server, or backups are lost when the container is updated."),
      field("Compression", comp), verifyBox, field("Stop when less than this many GB is free", free))),
    panel("LOG", form(() => save({ log_debug: dbg.checked, log_days: Number(logDays.value), log_debug_days: Number(dbgDays.value) }), dbgBox, field("Days to keep debug messages", dbgDays), field("Days to keep everything else", logDays))),
    panel("ALERTS", form(saveAlerts, field("Tell me on", kind), alertRest),
      h("div", { style: "margin-top:14px" }, button("SAVE AND SEND A TEST", (b) => act(b, async () => { await saveAlerts(); const r = await api("POST", "notify/test"); toast(r.message, r.ok ? "ok" : "bad"); })))),
    panel("SSH", h("div", { style: "display:grid;gap:14px;max-width:900px" },
      h("p", "Soteria can sign in to other machines with this key. For pfSense, the steps are on its SETUP tab. For the Mac, add this line to ", h("span", { class: "accent" }, "~/.ssh/authorized_keys"), " there:"),
      ...keyBox(C.ssh_key),
      h("p", "Machines Soteria remembers:"), hosts)),
    panel("STYLE", h("div", { style: "display:grid;gap:18px" }, look, h("label.switch", fx, "Scanlines and text effects"))),
    panel("ACCOUNT", form(async () => { await api("POST", "password", { current: cur.value, new: neu.value }); cur.value = neu.value = ""; toast("Password changed"); }, field("Current password", cur), field("New password", neu)),
      h("div", { style: "margin-top:18px" }, button("SIGN OUT", (b) => act(b, async () => { await api("POST", "logout"); gate(); })))));
  return {};
}

/* ---- Restore notes (a small part of Markdown) --------------------------- */

function markdown(text) {
  const inline = (s) => s.split(/(`[^`]+`|\*\*.+?\*\*)/).map((p) => (p.startsWith("`") ? h("code", p.slice(1, -1)) : p.startsWith("**") ? h("strong", ...inline(p.slice(2, -2))) : p));
  const root = h("div.md");
  let list = null, para = null, code = null;
  const flush = () => { if (para) { para.el.append(...inline(para.text)); para = null; } };
  const endCode = () => { if (code) { const cut = Math.min(...code.lines.filter((l) => l.trim()).map((l) => l.search(/\S/))); code.el.textContent = code.lines.map((l) => l.slice(cut)).join("\n").trim(); code = null; } };
  for (const line of text.split("\n")) {
    const item = line.match(/^(\d+\.|-) (.*)/);
    if (/^ {4,}\S/.test(line)) {
      flush();
      if (!code) { const c = h("code"); (list?.lastChild ?? root).append(h("pre", c)); code = { el: c, lines: [] }; }
      code.lines.push(line);
    } else if (!line.trim()) { flush(); if (code) code.lines.push(""); }
    else {
      endCode();
      if (item) {
        flush();
        const tag = item[1] === "-" ? "ul" : "ol";
        if (list?.localName !== tag) { list = h(tag); root.append(list); }
        const li = h("li"); list.append(li); para = { el: li, text: item[2] };
      } else if (para) para.text += ` ${line.trim()}`;
      else if (list && /^ /.test(line)) { const s = h("div"); list.lastChild.append(s); para = { el: s, text: line.trim() }; }
      else { list = null; const p = h("p"); root.append(p); para = { el: p, text: line }; }
    }
  }
  flush(); endCode();
  return root;
}

/* ---- Signing in --------------------------------------------------------- */

let polling = 0;

async function gate() {
  clearTimeout(polling); polling = 0;
  view?.leave?.(); view = null;
  const s = await api("GET", "session");
  applyLook(s);
  if (s.signed_in) return begin();
  $("ticker").hidden = true;
  $("bar").replaceChildren(h("div.in", h("span.brand", "SOTERIA", h("b", "//"))));
  const pw = h("input", { type: "password", id: "pw", autocomplete: s.setup ? "new-password" : "current-password", required: true, minlength: s.setup ? 8 : null });
  const again = h("input", { type: "password", id: "pw2", autocomplete: "new-password", required: true });
  const err = h("p.bad", { role: "alert" });
  page(h("div.gate", h("div.panel.cut.tab", section(s.setup ? "FIRST START" : "SIGN IN"),
    h("p", s.setup ? "Choose a password for Soteria. It will hold the logins of your other systems, so make it a good one." : "Enter the Soteria password."),
    h("form", { onsubmit: async (e) => {
      e.preventDefault(); err.textContent = "";
      if (s.setup && pw.value !== again.value) { err.textContent = "The two passwords are different"; return; }
      try { await api("POST", s.setup ? "setup" : "login", { password: pw.value }); await begin(); } catch (x) { err.textContent = x.message; pw.select(); }
    } },
      h("div.f", h("label", { for: "pw" }, "Password"), pw), s.setup && h("div.f", h("label", { for: "pw2" }, "Password again"), again), err,
      h("div", h("button.btn.cut.go", { type: "submit" }, s.setup ? "START" : "SIGN IN"))))));
  pw.focus();
}

/* ---- Running ------------------------------------------------------------ */

async function poll() {
  clearTimeout(polling);
  try {
    O = await api("GET", "overview");
    TZ = O.tz; applyLook(O); drawBar(); drawTicker(); view?.refresh?.();
  } catch (e) {
    if (!view) return;
    const f = $("ticker"); f.className = "bad"; f.dataset.tag = "";
    f.replaceChildren(h("div.in.cut", h("span.tag", "LINK>"), h("span.t", e.message)));
  }
  clearTimeout(polling);
  polling = setTimeout(poll, document.hidden ? 30000 : O?.systems.some((s) => s.active) ? 1500 : 5000);
}

let turn = 0;
async function show() {
  if (!O) return;
  const mine = ++turn, [a, b, c] = route();
  view?.leave?.(); view = null;
  drawBar();
  try {
    const next = a === "systems" && b ? await system(b, c) : a === "systems" ? systems() : a === "log" ? log(b) : a === "settings" ? await settings() : dashboard();
    if (mine === turn) view = next; else next.leave?.();
  } catch (e) { if (mine === turn) page(h("div.panel.cut", h("p.bad", e.message))); }
}

async function begin() { await poll(); if (O) { await show(); poll(); } }

addEventListener("hashchange", () => { scrollTo(0, 0); show(); });
document.addEventListener("visibilitychange", () => { if (!document.hidden && polling) poll(); });
addEventListener("keydown", (e) => {
  if (!view || e.metaKey || e.ctrlKey || e.altKey || e.target.closest("input, select, textarea")) return;
  const here = route();
  if (e.key === "Escape") { go(here[0] === "systems" && here[1] ? "systems" : ""); return; }
  if (here[0] !== "systems" || here[1]) return;
  const tiles = [...document.querySelectorAll(".tile")], at = tiles.indexOf(document.activeElement), cols = getComputedStyle(document.querySelector(".tiles")).gridTemplateColumns.split(" ").length;
  const step = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -cols, ArrowDown: cols }[e.key];
  if (step) { e.preventDefault(); tiles[at < 0 ? 0 : Math.min(Math.max(at + step, 0), tiles.length - 1)].focus(); return; }
  const s = O.systems.find((x) => x.hotkey === e.key.toUpperCase());
  if (s) go(`systems/${s.id}`);
});

gate().catch((e) => page(h("div.panel.cut", h("p.bad", e.message))));
