/* 数据访问层：连到本机服务就用真数据，否则退回示例数据 */
window.API = (function () {
  var state = { mode: "unknown" };   // live | mock

  function mockBootstrap() {
    var m = window.MOCK;
    return {
      ok: true, demo: true, config: m.config, envExtra: m.envExtra, cron: m.cron,
      pushes: m.pushes, stats: m.stats, logFiles: m.logFiles, run: m.run, root: "（示例数据）",
      lines: m.lines || []
    };
  }

  async function req(path, options) {
    var res = await fetch(path, Object.assign({ headers: { "Content-Type": "application/json" } }, options || {}));
    if (!res.ok) throw new Error("HTTP " + res.status);
    return await res.json();
  }

  async function bootstrap() {
    try {
      var data = await req("/api/bootstrap");
      state.mode = "live";
      return data;
    } catch (e) {
      state.mode = "mock";
      return mockBootstrap();
    }
  }

  async function saveConfig(updates) {
    if (state.mode !== "live") {
      Object.keys(updates).forEach(function (k) {
        if (window.MOCK.config[k]) window.MOCK.config[k].value = String(updates[k]);
      });
      return { ok: true, demo: true, msg: "示例模式：已假装保存 " + Object.keys(updates).length + " 项", applied: updates, errors: [] };
    }
    return await req("/api/config", { method: "POST", body: JSON.stringify({ updates: updates }) });
  }

  async function setCron(id, opts) {
    if (state.mode !== "live") {
      return { ok: true, demo: true, msg: "示例模式：已假装更新任务", jobs: window.MOCK.cron };
    }
    return await req("/api/cron", { method: "POST", body: JSON.stringify(Object.assign({ id: id }, opts || {})) });
  }

  async function pushes(limit) {
    if (state.mode !== "live") return { ok: true, items: window.MOCK.pushes };
    return await req("/api/pushes?limit=" + (limit || 200));
  }

  async function log(name, lines) {
    if (state.mode !== "live") {
      return { ok: true, name: name, tail: (window.MOCK.logs && window.MOCK.logs[name]) || "（示例数据里没有这个日志）" };
    }
    return await req("/api/log?name=" + encodeURIComponent(name) + "&lines=" + (lines || 200));
  }

  async function run(dry, limit, line) {
    if (state.mode !== "live") return { ok: false, msg: "示例模式不能真的跑采集；请通过本机服务打开。" };
    return await req("/api/run", { method: "POST", body: JSON.stringify({ dry: !!dry, limit: limit || 0, line: line || "stream" }) });
  }

  async function runStatus() {
    if (state.mode !== "live") return { ok: true, running: false, tail: "", elapsed: 0 };
    return await req("/api/run/status");
  }

  async function sessions() {
    if (state.mode !== "live") return { ok: true, running: false, result: window.MOCK.sessions };
    return await req("/api/sessions");
  }

  async function checkSessions(deep) {
    if (state.mode !== "live") return { ok: false, msg: "示例模式不能真检测；请通过本机服务打开本页。" };
    return await req("/api/sessions", { method: "POST", body: JSON.stringify({ deep: !!deep }) });
  }

  async function llmTest(payload) {
    if (state.mode !== "live") {
      return { ok: true, ms: 320, model: (payload && payload.model) || "deepseek-chat",
               reply: "正常", usage: { total_tokens: 12 }, msg: "示例模式：假装通了" };
    }
    try {
      return await req("/api/llm/test", { method: "POST", body: JSON.stringify(payload || {}) });
    } catch (e) {
      return { ok: false, error: "请求失败：" + e.message };
    }
  }

  return {
    get mode() { return state.mode; },
    bootstrap: bootstrap,
    saveConfig: saveConfig,
    setCron: setCron,
    pushes: pushes,
    log: log,
    run: run,
    runStatus: runStatus,
    sessions: sessions,
    checkSessions: checkSessions,
    llmTest: llmTest,
    evidenceUrl: function (file) { return "/evidence/" + encodeURIComponent(file); }
  };
})();
