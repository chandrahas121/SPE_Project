"use strict";

const $ = (id) => document.getElementById(id);
const BADGE = {
  ok: "ok", invalid_sql: "warn", execution_error: "warn", timeout: "warn",
  unsafe_sql: "bad", model_error: "bad",
};

async function loadVersion() {
  try {
    const v = await (await fetch("/api/version")).json();
    $("v-app").textContent = v.app_version;
    $("v-adapter").textContent = v.adapter_version;
    $("v-revision").textContent = v.revision;
    $("v-pod").textContent = v.pod;
  } catch (_) { /* header stays as "…" */ }
}

function renderTable(columns, rows) {
  const table = $("table");
  table.replaceChildren();
  if (!columns.length) return;
  const head = table.createTHead().insertRow();
  for (const c of columns) {
    const th = document.createElement("th");
    th.textContent = c;
    head.appendChild(th);
  }
  const body = table.createTBody();
  for (const r of rows) {
    const tr = body.insertRow();
    for (const v of r) {
      const td = tr.insertCell();
      td.textContent = v === null ? "NULL" : String(v);
      if (typeof v === "number") td.className = "num";
    }
  }
}

async function ask(question) {
  $("submit").disabled = true;
  $("submit").textContent = "Thinking…";
  try {
    const res = await fetch("/api/query", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question }),
    });
    const data = await res.json();
    if (!res.ok && !data.status) throw new Error(JSON.stringify(data.detail || data));
    $("result").hidden = false;
    $("status").textContent = data.status.replace("_", " ");
    $("status").className = "badge " + (BADGE[data.status] || "warn");
    $("timing").textContent = `${data.timings_ms.total} ms total · ${data.timings_ms.inference} ms model`;
    $("sql").textContent = data.sql || "(no SQL)";
    $("error").hidden = !data.error;
    $("error").textContent = data.error || "";
    renderTable(data.columns, data.rows);
    const s = data.served_by;
    $("meta").textContent =
      `request ${data.request_id} · served by ${s.pod} (app ${s.app_version}, adapter ${s.adapter_version}, revision ${s.revision})` +
      (data.repaired ? " · self-repaired" : "") + (data.truncated ? " · rows truncated" : "");
  } catch (err) {
    $("result").hidden = false;
    $("status").textContent = "error";
    $("status").className = "badge bad";
    $("error").hidden = false;
    $("error").textContent = String(err);
  } finally {
    $("submit").disabled = false;
    $("submit").textContent = "Ask";
  }
}

$("ask").addEventListener("submit", (e) => {
  e.preventDefault();
  const q = $("question").value.trim();
  if (q.length >= 3) ask(q);
});
for (const chip of document.querySelectorAll(".chip")) {
  chip.addEventListener("click", () => { $("question").value = chip.textContent; ask(chip.textContent); });
}
loadVersion();
