/* TicketTaker: small progressive enhancements. Every page works without them except the
   public forms, which need the proof-of-work check. */
(function () {
  "use strict";

  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

  /* ---------------------------------------------------------------- proof of work */

  async function sha256hex(text) {
    const buf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
    return Array.from(new Uint8Array(buf), (b) => b.toString(16).padStart(2, "0")).join("");
  }

  async function solve(ch) {
    for (let n = 0; n <= ch.maxnumber; n++) {
      if ((await sha256hex(ch.salt + n)) === ch.challenge) return n;
      if (n % 2000 === 0) await new Promise((r) => setTimeout(r, 0));
    }
    return null;
  }

  $$("form[data-challenge]").forEach((form) => {
    const input = $("input[name=pow]", form);
    const status = $("[data-pow-status]", form);
    const submit = $("button[type=submit]", form);
    let done = false;
    let waiting = false;
    const ch = JSON.parse(form.dataset.challenge);
    if (!window.crypto || !crypto.subtle) {
      if (status) status.textContent = "This form needs a secure (https) connection.";
      return;
    }
    solve(ch).then((n) => {
      if (n === null) return;
      input.value = btoa(JSON.stringify({ algorithm: ch.algorithm, salt: ch.salt, number: n,
        challenge: ch.challenge, signature: ch.signature }));
      done = true;
      if (status) status.textContent = "";
      if (waiting) form.requestSubmit ? form.requestSubmit(submit) : form.submit();
    });
    form.addEventListener("submit", (e) => {
      if (!done) {
        e.preventDefault();
        waiting = true;
        if (submit) submit.disabled = true;
        if (status) status.textContent = "Verifying your browser…";
        return;
      }
      if (submit) submit.disabled = true;
    });
  });

  /* ---------------------------------------------------------------- KB suggestions */

  $$("[data-kb-suggest]").forEach((input) => {
    const box = document.getElementById(input.dataset.kbSuggest);
    if (!box) return;
    let timer = null;
    let last = "";
    const run = async () => {
      const q = input.value.trim();
      if (q === last) return;
      last = q;
      if (q.length < 4) { box.hidden = true; return; }
      try {
        const r = await fetch("/api/kb/suggest?q=" + encodeURIComponent(q), { headers: { Accept: "application/json" } });
        const data = await r.json();
        const list = $(".items-out", box);
        list.textContent = "";
        (data.results || []).forEach((a) => {
          const link = document.createElement("a");
          link.href = a.url;
          link.target = "_blank";
          link.rel = "noopener";
          link.textContent = a.title;
          if (a.summary) {
            const s = document.createElement("span");
            s.textContent = a.summary;
            link.appendChild(s);
          }
          list.appendChild(link);
        });
        box.hidden = !(data.results || []).length;
      } catch (e) { box.hidden = true; }
    };
    input.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(run, 350); });
  });

  /* ---------------------------------------------------------------- show/hide by a select's value */

  $$("[data-reveal-for]").forEach((el) => {
    const [name, values] = el.dataset.revealFor.split("=");
    const wanted = values.split(",");
    const controls = $$(`[name="${name}"]`);
    const sync = () => {
      const c = controls.find((x) => x.type === "radio" ? x.checked : true);
      el.hidden = !(c && wanted.includes(c.value));
    };
    controls.forEach((c) => c.addEventListener("change", sync));
    sync();
  });

  /* ---------------------------------------------------------------- misc */

  $$("[data-confirm]").forEach((el) => {
    el.addEventListener("click", (e) => { if (!confirm(el.dataset.confirm)) e.preventDefault(); });
  });

  $$("select[data-autosubmit]").forEach((s) => s.addEventListener("change", () => s.form.submit()));

  $$("[data-copy]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const src = document.getElementById(btn.dataset.copy);
      try {
        await navigator.clipboard.writeText(src.value || src.textContent);
        const old = btn.textContent;
        btn.textContent = "Copied";
        setTimeout(() => { btn.textContent = old; }, 1500);
      } catch (e) { src.select && src.select(); }
    });
  });

  /* a form that came back with problems: tie each message to its field for screen readers, and put the cursor in
     the first one so nobody has to hunt for it (on a phone the first problem is often off-screen) */
  $$(".field.has-err").forEach((f, i) => {
    const msg = $(".err", f), ctl = $("input:not([type=hidden]), select, textarea", f);
    if (!msg || !ctl) return;
    msg.id = msg.id || "err-" + i;
    ctl.setAttribute("aria-invalid", "true");
    ctl.setAttribute("aria-describedby", ((ctl.getAttribute("aria-describedby") || "") + " " + msg.id).trim());
    if (i === 0) ctl.focus();
  });

  $$("input[type=file][data-names]").forEach((inp) => {
    const out = document.getElementById(inp.dataset.names);
    inp.addEventListener("change", () => {
      if (!out) return;
      out.textContent = Array.from(inp.files).map((f) => f.name).join(", ");
    });
  });

  /* ---------------------------------------------------------------- catalog field builder (admin) */

  const fb = $("#field-builder");
  if (fb) {
    const store = $("#fields_json");
    const types = JSON.parse(fb.dataset.types);
    let fields = [];
    try { fields = JSON.parse(store.value || "[]"); } catch (e) { fields = []; }

    const el = (tag, attrs, kids) => {
      const n = document.createElement(tag);
      Object.entries(attrs || {}).forEach(([k, v]) => {
        if (k === "text") n.textContent = v; else if (k in n && k !== "list") n[k] = v; else n.setAttribute(k, v);
      });
      (kids || []).forEach((k) => n.appendChild(k));
      return n;
    };
    /* each label is tied to its control, so a screen reader says which box "Type" or "Hint" belongs to */
    let uid = 0;
    const field = (label, input, help) => {
      input.id = "fb-" + (++uid);
      const f = el("div", { className: "field" }, [el("label", { text: label, htmlFor: input.id }), input]);
      if (help) {
        f.appendChild(el("div", { className: "help", text: help, id: input.id + "-help" }));
        input.setAttribute("aria-describedby", input.id + "-help");
      }
      return f;
    };

    function draw() {
      fb.textContent = "";
      if (!fields.length) fb.appendChild(el("p", { className: "muted", text: "No extra fields. The form will only ask for details." }));
      fields.forEach((f, i) => {
        const label = el("input", { type: "text", value: f.label || "", placeholder: "Question shown on the form" });
        label.addEventListener("input", () => { f.label = label.value; save(); });
        const type = el("select", {}, Object.entries(types).map(([k, v]) => el("option", { value: k, text: v, selected: f.type === k })));
        type.addEventListener("change", () => { f.type = type.value; save(); draw(); });
        const help = el("input", { type: "text", value: f.help || "", placeholder: "Optional hint under the field" });
        help.addEventListener("input", () => { f.help = help.value; save(); });
        const req = el("input", { type: "checkbox", checked: !!f.required });
        req.addEventListener("change", () => { f.required = req.checked; save(); });
        const kids = [
          el("div", { className: "row" }, [field("Question", label), field("Type", type)]),
          field("Hint", help),
        ];
        if (["select", "radio", "multi"].includes(f.type)) {
          const opts = el("textarea", { value: (f.options || []).join("\n"), rows: 3, placeholder: "One choice per line" });
          opts.addEventListener("input", () => { f.options = opts.value.split("\n").map((s) => s.trim()).filter(Boolean); save(); });
          kids.push(field("Choices", opts, "One per line."));
        }
        const what = f.label ? "\u201c" + f.label + "\u201d" : "question " + (i + 1);
        const up = el("button", { type: "button", className: "btn small", text: "Move up", disabled: i === 0, "aria-label": "Move " + what + " up" });
        up.addEventListener("click", () => { [fields[i - 1], fields[i]] = [fields[i], fields[i - 1]]; save(); draw(); });
        const down = el("button", { type: "button", className: "btn small", text: "Move down", disabled: i === fields.length - 1, "aria-label": "Move " + what + " down" });
        down.addEventListener("click", () => { [fields[i + 1], fields[i]] = [fields[i], fields[i + 1]]; save(); draw(); });
        const del = el("button", { type: "button", className: "btn small danger", text: "Remove", "aria-label": "Remove " + what });
        del.addEventListener("click", () => { fields.splice(i, 1); save(); draw(); });
        const reqLabel = el("label", { className: "check" }, [req, document.createTextNode("Required")]);
        kids.push(el("div", { className: "fb-tools" }, [reqLabel, up, down, del]));
        fb.appendChild(el("div", { className: "fb-row" }, kids));
      });
    }
    function save() { store.value = JSON.stringify(fields); }
    $("#fb-add").addEventListener("click", () => { fields.push({ label: "", type: "text", required: false, options: [] }); save(); draw(); });
    $("#fb-raw").addEventListener("click", () => { store.hidden = !store.hidden; });
    store.addEventListener("change", () => { try { fields = JSON.parse(store.value); draw(); } catch (e) { /* keep */ } });
    draw();
  }
})();

/* refresh a page while a background action runs, unless the user is typing */
(function () {
  const el = document.querySelector("[data-reload-after]");
  if (!el) return;
  const secs = parseInt(el.dataset.reloadAfter, 10) || 5;
  setTimeout(function tick() {
    const typing = Array.from(document.querySelectorAll("textarea, input[type=text]")).some((x) => x === document.activeElement || (x.tagName === "TEXTAREA" && x.value.trim()));
    if (typing) { setTimeout(tick, secs * 1000); return; }
    location.reload();
  }, secs * 1000);
})();

/* show that the assistant is thinking while a chat message is sent (the request takes a few seconds) */
(function () {
  const f = document.querySelector("form[data-busy-label]");
  if (!f) return;
  f.addEventListener("submit", () => {
    const b = f.querySelector("button[type=submit]");
    if (b) { b.disabled = true; b.textContent = f.dataset.busyLabel; }
  });
})();
