// lms_plus SCORM player — hosts the scorm-again run-time (window.API for
// SCORM 1.2, window.API_1484_11 for SCORM 2004) for content loaded in #lpp-frame.
// The content finds the API by walking up from its frame to this window.
//
// Server side: lms_plus/api/scorm.py (get_sco_state / commit).

(function () {
    "use strict";

    var root = document.getElementById("lms-plus-player");
    var launch = JSON.parse(root.dataset.launch);
    var csrf = root.dataset.csrf;
    var frame = document.getElementById("lpp-frame");
    var tocEl = document.getElementById("lpp-toc");
    var statusEl = document.getElementById("lpp-status");
    var is2004 = launch.version === "2004";
    var COMMIT_URL = "/api/method/lms_plus.api.scorm.commit";

    var current = null; // { item, state, api, sessionId, terminated, navRequest }

    // ── helpers ──────────────────────────────────────────────────────────────

    function newSessionId() {
        if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
        return String(Date.now()) + "-" + Math.random().toString(16).slice(2);
    }

    function call(method, args) {
        var body = new URLSearchParams();
        Object.keys(args).forEach(function (k) { body.append(k, args[k]); });
        return fetch("/api/method/" + method, {
            method: "POST",
            credentials: "same-origin",
            headers: {
                "X-Frappe-CSRF-Token": csrf,
                "X-Requested-With": "XMLHttpRequest",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            body: body,
        }).then(function (r) {
            return r.json().then(function (j) {
                if (!r.ok) throw new Error(serverMessage(j) || r.statusText);
                return j.message;
            });
        });
    }

    function serverMessage(j) {
        try {
            var msgs = JSON.parse(j._server_messages || "[]");
            return msgs.map(function (m) { return JSON.parse(m).message; }).join(" ");
        } catch (e) { return ""; }
    }

    function setStatus(text) { statusEl.textContent = text || ""; }

    function itemById(id) {
        for (var i = 0; i < launch.items.length; i++) {
            if (launch.items[i].identifier === id) return launch.items[i];
        }
        return null;
    }

    function indexOf(item) { return launch.items.indexOf(item); }

    // ── table of contents ────────────────────────────────────────────────────

    function renderToc() {
        if (launch.items.length < 2) { tocEl.hidden = true; return; }
        tocEl.hidden = false;
        tocEl.innerHTML = "";
        var list = document.createElement("ol");
        launch.items.forEach(function (item) {
            var li = document.createElement("li");
            var btn = document.createElement("button");
            btn.type = "button";
            btn.style.paddingLeft = (12 + item.depth * 14) + "px";
            btn.className = "lpp-toc-item" + (current && current.item === item ? " is-current" : "");
            if (current && current.item === item) btn.setAttribute("aria-current", "true");
            var mark = document.createElement("span");
            mark.className = "lpp-mark" + (item.is_complete ? " is-done" : "");
            mark.setAttribute("aria-hidden", "true");
            mark.textContent = item.is_complete ? "✓" : "";
            var label = document.createElement("span");
            label.textContent = item.title;
            btn.appendChild(mark);
            btn.appendChild(label);
            if (item.is_complete) {
                var sr = document.createElement("span");
                sr.className = "lpp-sr";
                sr.textContent = " (completed)";
                btn.appendChild(sr);
            }
            btn.addEventListener("click", function () { open(item); });
            li.appendChild(btn);
            list.appendChild(li);
        });
        tocEl.appendChild(list);
    }

    // ── run-time ─────────────────────────────────────────────────────────────

    // csrf_token travels in the body as well as the header: when the content
    // terminates while the page is closing, scorm-again sends the final commit
    // with navigator.sendBeacon, which can't set headers. Frappe reads the token
    // from the body (form_dict) too.
    function commitPayload(attempt, sessionId, cmi, terminate) {
        return {
            attempt: attempt, session_id: sessionId, cmi: cmi,
            terminate: terminate ? 1 : 0, csrf_token: csrf,
        };
    }

    function makeApi(state, sessionId) {
        var settings = {
            lmsCommitUrl: state.tracked ? COMMIT_URL : false,
            autocommit: true,
            autocommitSeconds: 30,
            dataCommitFormat: "flattened",
            commitRequestDataType: "application/json;charset=UTF-8",
            // Beacon commits default to text/plain, which Frappe doesn't parse.
            // JSON is fine here because the commit URL is same-origin.
            terminationCommitContentType: "application/json;charset=UTF-8",
            xhrHeaders: { "X-Frappe-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest" },
            xhrWithCredentials: true,
            logLevel: 4,
            mastery_override: !is2004 && state.mastery_score != null,
            requestHandler: function (cmi, meta) {
                return commitPayload(state.attempt, sessionId, cmi, meta && meta.isTerminateCommit);
            },
            xhrResponseHandler: function (xhr) {
                try {
                    var j = JSON.parse(xhr.responseText || "{}");
                    if (xhr.status >= 200 && xhr.status < 300 && j.message) return j.message;
                } catch (e) { /* fall through */ }
                setStatus("Couldn't save progress — check your connection.");
                return { result: false, errorCode: 101 };
            },
            responseHandler: function (response) {
                return response.json().then(function (j) {
                    return response.ok && j.message ? j.message : { result: false, errorCode: 101 };
                });
            },
        };
        var api = is2004 ? new window.Scorm2004API(settings) : new window.Scorm12API(settings);
        api.loadFromFlattenedJSON(state.cmi);
        return api;
    }

    function bindEvents(ctx) {
        var api = ctx.api;
        var statusKeys = is2004
            ? ["SetValue.cmi.completion_status", "SetValue.cmi.success_status"]
            : ["LMSSetValue.cmi.core.lesson_status"];
        statusKeys.forEach(function (evt) {
            api.on(evt, function (el, value) {
                var v = String(value).toLowerCase();
                if (v === "completed" || v === "passed") setStatus("Completed");
            });
        });
        if (is2004) {
            api.on("SetValue.adl.nav.request", function (el, value) { ctx.navRequest = String(value); });
        }
        api.on(is2004 ? "Terminate" : "LMSFinish", function () {
            ctx.terminated = true;
            refreshStatus().then(function () { handleNavRequest(ctx); });
        });
    }

    function handleNavRequest(ctx) {
        if (current !== ctx || !ctx.navRequest) return;
        var req = ctx.navRequest;
        var idx = indexOf(ctx.item);
        var choice = /^\{target=([^}]+)\}(choice|jump)$/.exec(req);
        if (req === "continue" && launch.items[idx + 1]) open(launch.items[idx + 1]);
        else if (req === "previous" && idx > 0) open(launch.items[idx - 1]);
        else if (choice && itemById(choice[1])) open(itemById(choice[1]));
        else if (req === "exit" || req === "exitAll" || req === "suspendAll" || req === "abandonAll") {
            frame.src = "about:blank";
            setStatus(req === "suspendAll" ? "Saved — you can resume later." : "Module closed.");
        }
    }

    function refreshStatus() {
        return call("lms_plus.api.scorm.get_launch", { chapter: launch.chapter }).then(function (fresh) {
            fresh.items.forEach(function (f) {
                var item = itemById(f.identifier);
                if (item) { item.is_complete = f.is_complete; item.attempts = f.attempts; }
            });
            renderToc();
            if (launch.items.every(function (i) { return i.is_complete; })) setStatus("Chapter complete");
        }).catch(function () { /* status refresh is best-effort */ });
    }

    // Unload the content first so its own unload handler can set exit /
    // session_time and terminate; only terminate ourselves if it didn't.
    // (Terminating first makes well-behaved content hit "already terminated"
    // errors and show the learner an alert.)
    function unloadFrame() {
        return new Promise(function (resolve) {
            if (!frame.getAttribute("src") || frame.getAttribute("src") === "about:blank") return resolve();
            var done = false;
            function finish() { if (!done) { done = true; frame.removeEventListener("load", finish); resolve(); } }
            frame.addEventListener("load", finish);
            frame.src = "about:blank";
            setTimeout(finish, 3000);
        });
    }

    function closeCurrent() {
        var ctx = current;
        return unloadFrame().then(function () {
            if (!ctx || ctx.terminated || !ctx.api) return;
            try {
                if (ctx.api.isInitialized && ctx.api.isInitialized()) {
                    if (is2004) ctx.api.Terminate(""); else ctx.api.LMSFinish("");
                }
            } catch (e) { /* content may already have terminated */ }
            ctx.terminated = true;
        });
    }

    function open(item) {
        setStatus("Loading…");
        return closeCurrent().then(function () {
            return call("lms_plus.api.scorm.get_sco_state", { chapter: launch.chapter, sco_id: item.identifier })
            .then(function (state) {
                var ctx = { item: item, state: state, sessionId: newSessionId(), terminated: false, navRequest: null };
                current = ctx;
                if (state.scorm_type === "sco") {
                    ctx.api = makeApi(state, ctx.sessionId);
                    if (is2004) window.API_1484_11 = ctx.api; else window.API = ctx.api;
                    bindEvents(ctx);
                } else {
                    ctx.api = null; // assets have no run-time; launching counts as complete
                    refreshStatus();
                }
                renderToc();
                setStatus(state.attempt_no > 1 ? "Attempt " + state.attempt_no : "");
                frame.src = state.url;
                frame.focus();
            });
        }).catch(function (e) { setStatus(e.message || "Couldn't open this module."); });
    }

    // Final save when the tab closes or navigates away. scorm-again may fall back
    // to sendBeacon here, which can't carry Frappe's CSRF header, so send our own
    // keepalive fetch with the latest data.
    window.addEventListener("pagehide", function () {
        var ctx = current;
        if (!ctx || !ctx.api || ctx.terminated || !ctx.state.tracked) return;
        try {
            if (!(ctx.api.isInitialized && ctx.api.isInitialized())) return;
            fetch(COMMIT_URL, {
                method: "POST",
                keepalive: true,
                credentials: "same-origin",
                headers: {
                    "Content-Type": "application/json",
                    "X-Frappe-CSRF-Token": csrf,
                    "X-Requested-With": "XMLHttpRequest",
                },
                body: JSON.stringify(commitPayload(ctx.state.attempt, ctx.sessionId, ctx.api.getFlattenedCMI(), false)),
            });
        } catch (e) { /* nothing more we can do while unloading */ }
    });

    // ── start ────────────────────────────────────────────────────────────────

    var first = launch.items.filter(function (i) { return !i.is_complete && i.scorm_type === "sco"; })[0]
        || launch.items[0];
    renderToc();
    open(first);
}());
