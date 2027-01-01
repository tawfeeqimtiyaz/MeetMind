/* Approvals: what the AI agents prepared (edit, approve, reject), history, agent settings and team memory. */
(async function () {
  "use strict";
  const M = window.MeetMind;
  const { h, replace, api, toast, plural, formatDateTime, empty } = M;
  const $ = (id) => document.getElementById(id);

  await M.requireUser({ admin: true });

  /* ---------- tabs ---------- */
  const loaders = { waiting: loadWaiting, history: loadHistory, agents: loadAgents, memory: loadMemory };
  function showTab(name) {
    document.querySelectorAll("#tabs .mtab").forEach((t) => t.setAttribute("aria-selected", String(t.dataset.tab === name)));
    Object.keys(loaders).forEach((k) => { $("panel-" + k).hidden = k !== name; });
    history.replaceState(null, "", "#" + name);
    loaders[name]();
  }
  $("tabs").addEventListener("click", (e) => { const t = e.target.closest(".mtab"); if (t) showTab(t.dataset.tab); });

  /* ---------- small form helpers ---------- */
  const field = (label, control, help) => h("label", { class: "field" }, h("span", { class: "label" }, label), control,
    help ? h("span", { class: "help" }, help) : null);
  const input = (value, attrs) => h("input", Object.assign({ class: "input", value: value || "" }, attrs || {}));
  const area = (value, rows) => { const t = h("textarea", { class: "textarea", rows: rows || 3 }); t.value = value || ""; return t; };
  const lines = (t) => t.value.split("\n").map((x) => x.replace(/^[-•*]\s*/, "").trim()).filter(Boolean);

  function recipientsPicker(list, describe) {
    const boxes = list.map((r) => ({ r, box: h("input", { type: "checkbox", checked: true }) }));
    const el = h("fieldset", { class: "recipients" }, h("legend", { class: "label" }, "Send to"),
      boxes.map(({ r, box }) => h("label", { class: "checkbox-label" }, box, r.name ? `${r.name} (${r.email})` : r.email,
        describe ? h("span", { class: "muted small" }, " · " + describe(r)) : null)));
    return { el, read: () => boxes.filter((b) => b.box.checked).map((b) => ({ email: b.r.email })) };
  }

  /* ---------- editors per kind (read() returns the payload sent on approve) ---------- */
  function recapEditor(p) {
    const subject = input(p.subject, { maxlength: 120 });
    const intro = area(p.intro, 3);
    const highlights = area((p.highlights || []).join("\n"), 4);
    const closing = input(p.closing, { maxlength: 300 });
    const people = recipientsPicker(p.recipients || [], (r) => plural((r.tasks || []).length, "task"));
    return {
      el: h("div", { class: "editor" }, field("Subject", subject), field("Intro", intro),
        field("Decisions", highlights, "One per line"), field("Closing", closing), people.el,
        h("p", { class: "small muted" }, "Each person's own tasks are added below the text automatically.")),
      read: () => ({ subject: subject.value, intro: intro.value, highlights: lines(highlights), closing: closing.value,
        recipients: people.read() }),
    };
  }

  function nudgeEditor(p) {
    const subject = input(p.subject, { maxlength: 100 });
    const message = area(p.message, 4);
    const note = p.note != null ? area(p.note, 2) : null;
    return {
      el: h("div", { class: "editor" },
        h("p", { class: "small" }, h("strong", {}, "To: "), p.name ? `${p.name} (${p.to})` : p.to),
        field("Subject", subject), field("Message", message), note ? field("Note from the admin", note) : null,
        h("ul", { class: "mini-list" }, (p.tasks || []).map((t) => h("li", {}, t.priority === "urgent" ? "🔴 " : "", t.title,
          h("span", { class: "muted" }, " · " + t.when))))),
      read: () => Object.assign({ subject: subject.value, message: message.value }, note ? { note: note.value } : {}),
    };
  }

  function escalationEditor(p) {
    const t = p.task || {};
    const radios = ["reassign", "extend", "check_in"].map((value) => h("input", { type: "radio", name: "opt-" + t.id, value, checked: p.option === value }));
    const labels = { reassign: "Give it to someone else", extend: "Set a new deadline", check_in: "Check in with the owner" };
    const owner = h("select", { class: "input" }, (p.candidates || []).map((c) => h("option", { value: c.email, selected: c.email === p.new_owner_email },
      `${c.name || c.email} · ${plural(c.open_tasks, "open task")}${c.usually_handles && c.usually_handles.length ? " · usually " + c.usually_handles.join(", ") : ""}`)));
    const due = input(p.new_due || "", { type: "date" });
    const message = area(p.message, 3);
    const ownerField = field("New owner", owner, p.memory_suggestion ? `Team memory suggests ${p.memory_suggestion.name || p.memory_suggestion.email} (${p.memory_suggestion.topics.join(", ")})` : null);
    const dueField = field("New due date", due);
    const sync = () => {
      const opt = (radios.find((r) => r.checked) || {}).value;
      ownerField.hidden = opt !== "reassign";
      dueField.hidden = opt === "check_in";
    };
    radios.forEach((r) => r.addEventListener("change", sync));
    sync();
    return {
      el: h("div", { class: "editor" },
        h("p", { class: "small" }, h("strong", {}, t.title), ` · ${t.owner_name || t.owner_email || "unassigned"} · `,
          h("span", { class: "text-danger" }, `${t.overdue_days} days overdue`), ` · reminded ${plural(t.nudges, "time")}`),
        p.reason ? h("p", { class: "small muted" }, "AI suggestion: " + p.reason) : null,
        h("fieldset", { class: "options" }, h("legend", { class: "label" }, "What should happen?"),
          radios.map((r) => h("label", { class: "checkbox-label" }, r, labels[r.value]))),
        ownerField, dueField, field("Message", message, "Sent to the new owner, or to the current owner")),
      read: () => ({ option: (radios.find((r) => r.checked) || {}).value, new_owner_email: owner.value || null,
        new_due: due.value || null, message: message.value }),
    };
  }

  function agendaEditor(p) {
    const goal = input(p.goal, { maxlength: 300 });
    const people = p.recipients || [];
    const rows = h("div", { class: "agenda-rows" });
    function row(item) {
      const title = input(item.title, { maxlength: 200, "aria-label": "Point" });
      const minutes = input(item.minutes || 5, { type: "number", min: 1, max: 60, "aria-label": "Minutes" });
      const owner = h("select", { class: "input", "aria-label": "Leads this point" }, h("option", { value: "" }, "Nobody in particular"),
        people.map((r) => h("option", { value: r.email, selected: r.email === item.owner_email }, r.name || r.email)));
      const el = h("div", { class: "agenda-row" }, title, minutes, owner,
        h("button", { class: "btn btn-ghost btn-icon btn-sm", type: "button", "aria-label": "Remove point", onclick: () => el.remove() }, "✕"));
      el.read = () => ({ title: title.value, minutes: Number(minutes.value) || 5, owner_email: owner.value || null,
        owner_name: owner.value ? (people.find((r) => r.email === owner.value) || {}).name || owner.value.split("@")[0] : null, why: item.why || "" });
      rows.append(el);
    }
    (p.items || []).forEach(row);
    const notes = area((p.prep_notes || []).join("\n"), 3);
    const who = recipientsPicker(people);
    return {
      el: h("div", { class: "editor" }, field("Goal", goal),
        h("div", { class: "field" }, h("span", { class: "label" }, "Points (title · minutes · who leads)"), rows,
          h("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: () => row({ title: "", minutes: 5 }) }, "+ Add a point")),
        field("Before the meeting", notes, "One per line"), who.el),
      read: () => ({ goal: goal.value, items: [...rows.children].map((r) => r.read()).filter((i) => i.title.trim()),
        prep_notes: lines(notes), recipients: who.read() }),
    };
  }

  const EDITORS = { recap_email: recapEditor, nudge_email: nudgeEditor, escalation: escalationEditor, agenda: agendaEditor };
  const shortModel = (name) => String(name || "AI").split(/[:/]/).pop();

  /* ---------- waiting ---------- */
  function card(a) {
    const editor = (EDITORS[a.kind] || (() => ({ el: h("pre", {}, JSON.stringify(a.payload, null, 2)), read: () => null })))(a.payload || {});
    const approveBtn = h("button", { class: "btn btn-primary", type: "button" }, a.kind === "escalation" ? "Approve" : "Approve & send");
    const rejectBtn = h("button", { class: "btn btn-ghost", type: "button" }, "Reject");
    const el = h("article", { class: "card approval", id: "action-" + a.id },
      h("div", { class: "approval-head" },
        h("span", { class: "badge badge-ai" }, a.agent_label),
        h("span", { class: "muted small" }, formatDateTime(a.created_at)),
        a.meeting_id ? h("a", { class: "small", href: "meeting.html?id=" + encodeURIComponent(a.meeting_id) }, a.meeting_title || "Meeting") : null),
      h("h2", { class: "approval-title" }, a.title),
      a.warnings.length ? h("div", { class: "alert alert-warning" }, h("div", {}, a.warnings.map((w) => h("div", {}, "⚠ " + w)))) : null,
      editor.el,
      h("div", { class: "row approval-actions" }, approveBtn, rejectBtn, h("span", { class: "spacer" }),
        h("span", { class: "small muted" }, "Drafted by " + shortModel(a.ai_model))));
    approveBtn.addEventListener("click", async () => {
      approveBtn.disabled = rejectBtn.disabled = true;
      try {
        const { action } = await api.post(`/agents/actions/${a.id}/approve`, { payload: editor.read() });
        if (action.status === "done") toast(resultText(action) || "Done.", "success");
        else toast(action.error || "That didn't work.", "error");
        refresh();
      } catch (err) { toast(err.message, "error"); approveBtn.disabled = rejectBtn.disabled = false; }
    });
    rejectBtn.addEventListener("click", async () => {
      if (!(await M.confirmDialog({ title: "Reject this?", body: "Nothing is sent. The agent won't prepare it again.", confirmLabel: "Reject", danger: true }))) return;
      try { await api.post(`/agents/actions/${a.id}/reject`); toast("Rejected."); refresh(); }
      catch (err) { toast(err.message, "error"); }
    });
    return el;
  }

  function resultText(a) {
    const r = a.result || {};
    if (a.kind === "escalation") return { reassign: `Reassigned to ${r.owner}.`, extend: `New due date ${r.due}.`, check_in: "Check-in sent." }[r.option];
    if (r.sent != null) return `Sent to ${plural(Number(r.sent), "person")}.` + (r.agenda_saved ? " Agenda saved on the meeting." : "");
    return "";
  }

  async function loadWaiting() {
    const panel = $("panel-waiting");
    if (!panel.children.length) replace(panel, M.skeleton(3));
    try {
      const { items, pending } = await api.get("/agents/actions?status=pending");
      setCount(pending);
      replace(panel, items.length ? items.map(card)
        : h("section", { class: "card" }, empty("Nothing waiting.", "When an agent prepares a recap, reminder, agenda or a fix for an overdue task, it appears here.", { icon: "i-shield" })));
    } catch (err) { M.showPageError(panel, err); }
  }

  function setCount(n) {
    $("count-waiting").hidden = !n;
    $("count-waiting").textContent = n || "";
    if (M.refreshApprovalsBadge) M.refreshApprovalsBadge(n);
  }

  /* ---------- history ---------- */
  const STATUS = { done: ["Done", "badge-completed"], rejected: ["Rejected", "badge-scheduled"], failed: ["Failed", "badge-failed"], working: ["Working", "badge-processing"] };
  async function loadHistory() {
    const panel = $("panel-history");
    replace(panel, M.skeleton(4));
    try {
      const { items } = await api.get("/agents/actions?status=history&limit=100");
      replace(panel, h("section", { class: "card" }, items.length ? h("div", { class: "list" }, items.map((a) => {
        const [label, cls] = STATUS[a.status] || [a.status, ""];
        return h("div", { class: "list-item list-item-static history-row" },
          h("span", { class: "badge badge-ai" }, a.agent_label),
          h("div", {}, h("div", { class: "title" }, a.title),
            h("div", { class: "meta" },
              h("span", {}, a.auto ? "Sent automatically" : a.decided_by ? (a.status === "rejected" ? "Rejected by " : "Approved by ") + a.decided_by : ""),
              h("span", {}, formatDateTime(a.decided_at || a.created_at)),
              a.status === "done" ? h("span", {}, resultText(a)) : null,
              a.error ? h("span", { class: "text-danger" }, a.error) : null)),
          h("span", { class: "badge " + cls }, label));
      })) : empty("No history yet.", null, { icon: "i-clock" })));
    } catch (err) { M.showPageError(panel, err); }
  }

  /* ---------- agent settings ---------- */
  async function loadAgents() {
    const box = $("agents");
    replace(box, M.skeleton(3));
    try {
      const { items } = await api.get("/agents/settings");
      replace(box, h("div", { class: "agent-list" }, items.map((s) => {
        const on = h("input", { type: "checkbox", role: "switch", checked: s.enabled });
        const auto = h("input", { type: "checkbox", role: "switch", checked: s.auto, disabled: !s.can_auto || !s.enabled });
        const save = async (body, el) => {
          el.disabled = true;
          try {
            const { setting } = await api.patch(`/agents/settings/${s.name}`, body);
            on.checked = setting.enabled; auto.checked = setting.auto; auto.disabled = !s.can_auto || !setting.enabled;
            toast(`${s.label}: saved.`, "success");
          } catch (err) { toast(err.message, "error"); } finally { el.disabled = el === auto ? (!s.can_auto || !on.checked) : false; }
        };
        on.addEventListener("change", () => save({ enabled: on.checked }, on));
        auto.addEventListener("change", () => save({ auto: auto.checked }, auto));
        return h("div", { class: "agent-row" },
          h("div", {}, h("div", { class: "title" }, s.label), h("p", { class: "small muted" }, s.description)),
          h("div", { class: "agent-switches" },
            h("label", { class: "switch-label" }, on, "On"),
            h("label", { class: "switch-label", title: s.can_auto ? "" : "This agent always waits for an admin" }, auto,
              s.can_auto ? "Send without approval" : "Always waits for approval")));
      })));
    } catch (err) { M.showPageError(box, err); }
  }

  /* ---------- team memory ---------- */
  async function loadMemory() {
    const box = $("memory");
    replace(box, M.skeleton(3));
    try {
      const { people } = await api.get("/agents/memory");
      replace(box, people.length ? h("div", { class: "list" }, people.map((p) => h("div", { class: "list-item list-item-static" },
        h("span", { class: "avatar", "aria-hidden": "true" }, M.initials(p.name || p.email)),
        h("div", {}, h("div", { class: "title" }, p.name || p.email),
          h("div", { class: "meta" }, h("span", {}, p.email), h("span", {}, plural(p.tasks, "approved task"))),
          h("div", { class: "topic-chips" }, p.topics.map((t) => h("span", { class: "chip chip-static" }, t.topic, h("span", { class: "muted" }, " ×" + t.count))))),
        h("button", { class: "btn btn-ghost btn-sm text-danger", type: "button", onclick: async () => {
          if (!(await M.confirmDialog({ title: `Forget ${p.name || p.email}?`, body: "What the agents learned about this person is deleted.", confirmLabel: "Forget", danger: true }))) return;
          try { await api.del(`/agents/memory/${encodeURIComponent(p.email)}`); toast("Forgotten."); loadMemory(); } catch (err) { toast(err.message, "error"); }
        } }, "Forget")))) : empty("Nothing learned yet.", "Memory grows as you approve tasks with owners.", { icon: "i-users" }));
    } catch (err) { M.showPageError(box, err); }
  }

  function refresh() { loadWaiting(); if (!$("panel-history").hidden) loadHistory(); }

  const start = location.hash.slice(1);
  showTab(loaders[start] ? start : "waiting");
})();
