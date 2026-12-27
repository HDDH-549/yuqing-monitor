/* 控制台交互层 */
(function () {
  var boot = null;
  var dirty = { crawl: {}, judge: {}, push: {}, ai: {} };

  var GROUPS = {
    crawl: ["ZHIPU_TARGET_KEYWORD", "TARGET_KEYWORD", "XHS_TOP_N", "XHS_SCROLLS", "XHS_SCROLLS_EXTRA",
            "XHS_KEYWORDS_ZHIPU", "XHS_KEYWORDS_MORE", "XHS_EXCLUDE_WORDS", "XHS_REQUIRE_KW_MATCH",
            "XHS_FETCH_DAYS",
            "XHS_GAP_MIN", "XHS_GAP_MAX", "XHS_ROUND_LIMIT", "XHS_JITTER_MINUTES",
            "COMMENT_FETCH_LIMIT", "FETCH_DAYS_BACK",
            "WEIBO_SEARCH_KEYWORDS", "WEIBO_SEARCH_PAGES", "WEIBO_SEARCH_PAGES_EXTRA", "WEIBO_SEARCH_LIMIT"],
    judge: ["ZHIPU_RELEVANCE_KEYWORDS", "XHS_EXCLUDE_ZHIPU",
            "BRAND_RELEVANCE_KEYWORDS", "OTHERS_BRAND_KEYWORDS", "XHS_EXCLUDE_MORE",
            "BRAND_RELEVANCE",
            "FETCH_SENTIMENTS", "REPORT_SENTIMENTS", "FETCH_WHEN_INLIST",
            "FETCH_OTHERS_IF_SEVERE", "OTHERS_RELAX_BRAND_NEG", "OTHERS_NEG_WORDS",
            "SKIP_MERE_GRUMBLE", "SEVERE_WORDS",
            "LOCAL_EMOTION_REJUDGE", "LOCAL_REJUDGE_LIMIT", "LOCAL_REJUDGE_MAX_PAGES",
            "LOCAL_REJUDGE_DAYS", "POST_MAX_AGE_DAYS", "COMMENT_MAX_AGE_DAYS",
            "BLOCK_COOLDOWN_SECONDS", "BLOCK_CIRCUIT_BREAKER",
            "OBSERVE_RECHECK_HOURS", "OBSERVE_LIFETIME_HOURS"],
    push: ["WECOM_WEBHOOK_URL", "ZHIPU_WECOM_WEBHOOK_URL", "WX_ZHIPU_WECOM_WEBHOOK_URL",
           "ZHIPU_ACTION_LINE", "PUSH_INTERVAL_SECONDS"],
    ai: ["LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY", "LLM_TIMEOUT"]
  };

  // 「判定口径」按品牌分小节（2026-09-17 用户：知源和星核科技分开可自定义关键词）
  var JUDGE_SECTIONS = [
    { title: "知源（小红书线 + 微信线）", hint: "只影响知源各线",
      keys: ["ZHIPU_RELEVANCE_KEYWORDS", "XHS_EXCLUDE_ZHIPU", "XHS_TEXT_RISK_REPORT",
             "ZHIPU_REPLY_MULT", "ZHIPU_REPLY_ADD"] },
    { title: "星核科技（主线 + 3 支线）", hint: "只影响星核科技各线",
      keys: ["BRAND_RELEVANCE_KEYWORDS", "OTHERS_BRAND_KEYWORDS", "XHS_EXCLUDE_MORE",
             "FINANCE_BLOCK_HOSTS", "FINANCE_BLOCK_PLATFORMS", "LOCAL_REJUDGE_OTHERS"] },
    { title: "共用口径（两个品牌都适用）", hint: "情感范围 / 时间闸门 / 重判 / 风控退避 / 待观察",
      keys: ["BRAND_RELEVANCE", "FETCH_SENTIMENTS", "REPORT_SENTIMENTS", "FETCH_WHEN_INLIST",
             "FETCH_OTHERS_IF_SEVERE", "OTHERS_RELAX_BRAND_NEG", "OTHERS_NEG_WORDS",
             "SKIP_MERE_GRUMBLE", "SEVERE_WORDS", "LOCAL_EMOTION_REJUDGE", "LOCAL_REJUDGE_LIMIT",
             "LOCAL_REJUDGE_MAX_PAGES", "LOCAL_REJUDGE_DAYS", "POST_MAX_AGE_DAYS",
             "COMMENT_MAX_AGE_DAYS", "BLOCK_COOLDOWN_SECONDS", "BLOCK_CIRCUIT_BREAKER",
             "OBSERVE_RECHECK_HOURS", "OBSERVE_LIFETIME_HOURS"] }
  ];

  var $ = function (s, r) { return (r || document).querySelector(s); };
  var $$ = function (s, r) { return Array.prototype.slice.call((r || document).querySelectorAll(s)); };
  var el = function (tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = text;
    return e;
  };

  var toastTimer = null;
  function toast(msg, bad) {
    var t = $("#toast");
    t.textContent = msg;
    t.className = "toast show" + (bad ? " bad" : "");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { t.className = "toast"; }, 2600);
  }

  function fmtTime(ms) {
    if (!ms) return "—";
    var d = new Date(ms);
    var p = function (n) { return n < 10 ? "0" + n : "" + n; };
    return p(d.getMonth() + 1) + "-" + p(d.getDate()) + " " + p(d.getHours()) + ":" + p(d.getMinutes());
  }

  function secsLeft(ms) {
    if (!ms) return "";
    var s = Math.round((ms - Date.now()) / 1000);
    if (s <= 0) return "（即将）";
    if (s < 3600) return "约 " + Math.round(s / 60) + " 分钟后";
    return "约 " + (s / 3600).toFixed(1) + " 小时后";
  }

  /* ── 概览 ── */
  function renderStats() {
    var s = boot.stats || {};
    var box = $("#statGrid");
    box.textContent = "";
    var items = [
      { k: "今日总推送", v: s.today || 0, u: "条", accent: true,
        hint: "累计 " + (s.total || 0) + " 条" },
      { k: "知源（今日）", v: s.zhipuToday || 0, u: "条", hint: "小红书线" },
      { k: "星核科技（今日）", v: s.mooreToday || 0, u: "条", hint: "主线 + 3 支线" },
      { k: "今日已筛", v: s.seenToday || 0, u: "条",
        hint: "今天进过去重表（看过就不重眍）的条数；累计 " + (s.seen || 0) + " 条" },
      { k: "待观察队列", v: s.obs || 0, u: "条", hint: "暂无新负评，复查中（今日新增 " + (s.obsToday || 0) + "）" }
    ];
    items.forEach(function (it) {
      var c = el("div", "stat" + (it.accent ? " accent" : ""));
      c.appendChild(el("div", "k", it.k));
      var v = el("div", "v", String(it.v));
      if (it.u) v.appendChild(el("span", "u", it.u));
      c.appendChild(v);
      if (it.hint) c.appendChild(el("div", "u", it.hint));
      box.appendChild(c);
    });
  }

  var FREQ = [["1h", "每 1 小时"], ["2h", "每 2 小时"], ["3h", "每 3 小时"],
              ["6h", "每 6 小时"], ["12h", "每 12 小时"], ["24h", "每 24 小时"]];

  function renderCron() {
    var tb = $("#cronTable").querySelector("tbody");
    tb.textContent = "";
    (boot.cron || []).forEach(function (job) {
      if (job.error) { tb.appendChild(errorRow(job.error)); return; }
      var tr = el("tr");
      var td1 = el("td");
      td1.appendChild(el("div", "name", job.name));
      td1.appendChild(el("div", "dim", (job.description || "").slice(0, 46)));
      tr.appendChild(td1);

      var td2 = el("td");
      if (job.hourly && job.minute !== null && job.minute !== undefined) {
        // 每小时固定第 N 分 —— 分钟可改（改完下一轮按新时刻跑）
        var row = el("div");
        row.style.display = "flex";
        row.style.alignItems = "center";
        row.style.gap = "6px";
        row.appendChild(el("span", "dim", "每小时第"));
        var mi = el("input", "input");
        mi.type = "number";
        mi.min = "0";
        mi.max = "59";
        mi.value = String(job.minute);
        mi.style.width = "62px";
        var ok = el("button", "btn btn-ghost btn-mini", "改");
        ok.type = "button";
        var doMin = function () { changeMinute(job, mi.value); };
        ok.addEventListener("click", doMin);
        mi.addEventListener("keydown", function (ev) { if (ev.key === "Enter") doMin(); });
        row.appendChild(mi);
        row.appendChild(el("span", "dim", "分"));
        row.appendChild(ok);
        td2.appendChild(row);
        td2.appendChild(el("div", "dim", "0~59，改完即按新时刻跑"));
        tr.appendChild(td2);
      } else if (job.fixed) {          // 其它固定时刻任务（面板不认识）：只读
        td2.appendChild(el("div", "name", job.cronText || job.everyText || "—"));
        td2.appendChild(el("div", "dim", "固定时刻 · 用 workbuddy cron 改"));
        tr.appendChild(td2);
      } else if (!job.every) {         // 没频率的旧任务（如已禁用的历史任务）：不显示可选项
        td2.appendChild(el("div", "dim", "—"));
        tr.appendChild(td2);
      } else {
        var sel = el("select", "input");
        sel.style.width = "132px";
        var matched = false;
        FREQ.forEach(function (f) {
          var o = el("option", null, f[1]);
          o.value = f[0];
          if (job.every === f[0].replace("h", "") * 3600000) { o.selected = true; matched = true; }
          sel.appendChild(o);
        });
        if (!matched && job.every) {
          var mins = Math.round(job.every / 60000);
          var o2 = el("option", null, mins < 60 ? "每 " + mins + " 分钟" : "每 " + (job.every / 3600000) + " 小时");
          o2.value = (job.every / 3600000) + "h";
          o2.selected = true;
          sel.insertBefore(o2, sel.firstChild);
        }
        sel.addEventListener("change", function () { changeFreq(job, sel.value); });
        td2.appendChild(sel);
        tr.appendChild(td2);
      }

      var td3 = el("td");
      td3.appendChild(el("span", "chip " + (job.enabled ? "chip-ok" : "chip-muted"),
                         job.enabled ? "运行中" : "已停用"));
      tr.appendChild(td3);

      var td4 = el("td", "mono");
      td4.appendChild(el("div", null, fmtTime(job.nextRunAtMs)));
      td4.appendChild(el("div", "dim", job.enabled ? secsLeft(job.nextRunAtMs) : ""));
      tr.appendChild(td4);

      var td5 = el("td", "right");
      var b = el("button", "btn btn-ghost btn-mini", job.enabled ? "停用" : "启用");
      b.type = "button";
      b.addEventListener("click", function () { toggleCron(job, !job.enabled); });
      td5.appendChild(b);
      tr.appendChild(td5);
      tb.appendChild(tr);
    });
    if (!tb.children.length) tb.appendChild(errorRow("没有任务"));
  }

  function errorRow(msg) {
    var tr = el("tr");
    var td = el("td");
    td.colSpan = 5;
    td.appendChild(el("div", "empty", String(msg)));
    tr.appendChild(td);
    return tr;
  }

  function errorRow4(msg) {
    var tr = el("tr");
    var td = el("td");
    td.colSpan = 4;
    td.appendChild(el("div", "empty", String(msg)));
    tr.appendChild(td);
    return tr;
  }

  async function changeFreq(job, every) {
    var r = await API.setCron(job.id, { every: every });
    if (r.ok) { toast("「" + job.name + "」已改为 " + every); refresh(false); }
    else toast("改频率失败：" + (r.msg || ""), true);
  }

  async function changeMinute(job, minute) {
    var m = String(minute).trim();
    if (!/^\d{1,2}$/.test(m) || Number(m) > 59) { toast("分钟要填 0~59 的整数", true); return; }
    var r = await API.setCron(job.id, { minute: Number(m) });
    if (r.ok) { toast("「" + job.name + "」已改为每小时 " + Number(m) + " 分"); refresh(false); }
    else toast("改时刻失败：" + (r.msg || ""), true);
  }

  async function toggleCron(job, enabled) {
    var r = await API.setCron(job.id, { enabled: enabled });
    if (r.ok) { toast("「" + job.name + "」已" + (enabled ? "启用" : "停用")); refresh(false); }
    else toast("操作失败：" + (r.msg || ""), true);
  }

  /* ── 表单 ── */
  function renderForms() {
    Object.keys(GROUPS).forEach(function (g) {
      var box = $("#form-" + g);
      box.textContent = "";
      var sections = g === "judge" ? JUDGE_SECTIONS
                                     : [{ title: "", hint: "", keys: GROUPS[g] }];
      sections.forEach(function (sec) {
        var grid = box;
        if (sec.title) {
          var head = el("div", "formsec");
          head.appendChild(el("h3", null, sec.title));
          if (sec.hint) head.appendChild(el("div", "hint", sec.hint));
          box.appendChild(head);
          grid = el("div", "formgrid");
          box.appendChild(grid);
        }
        (sec.keys || []).forEach(function (key) {
          var meta = boot.config[key];
          if (!meta) return;
          grid.appendChild(field(key, meta, g));
        });
      });
    });
    updateDirtyBadges();
    renderRoutes();
    renderPreview();
  }

  function field(key, meta, group) {
    var wrap = el("div", "field");
    wrap.dataset.key = key;
    var lab = el("label", null, meta.label || key);
    wrap.appendChild(lab);
    wrap.appendChild(el("div", "hint", meta.hint || ""));
    var keyLine = el("div", "key", key);

    var val = meta.value === undefined || meta.value === null ? "" : String(meta.value);

    if (meta.type === "bool") {
      var sw = el("label", "switch");
      var inp = el("input");
      inp.type = "checkbox";
      inp.checked = val === "1";
      var track = el("span", "track");
      var st = el("span", "state", inp.checked ? "开" : "关");
      inp.addEventListener("change", function () {
        st.textContent = inp.checked ? "开" : "关";
        markDirty(group, key, inp.checked ? "1" : "0", wrap);
      });
      sw.appendChild(inp); sw.appendChild(track); sw.appendChild(st);
      wrap.appendChild(sw);
    } else if (meta.type === "csv") {
      var ta = el("textarea", "input");
      ta.value = val;
      ta.rows = 3;
      var chips = el("div", "chips");
      var drawChips = function () {
        chips.textContent = "";
        splitCsv(ta.value).slice(0, 30).forEach(function (w) { chips.appendChild(el("span", null, w)); });
        chips.appendChild(el("span", null, "共 " + splitCsv(ta.value).length + " 个"));
      };
      ta.addEventListener("input", function () { drawChips(); markDirty(group, key, ta.value, wrap); });
      drawChips();
      wrap.appendChild(ta); wrap.appendChild(chips);
    } else if (meta.type === "secret") {
      var sp = el("input", "input");
      sp.type = "password";
      sp.autocomplete = "new-password";
      var configured = val && val !== "";
      sp.placeholder = configured ? "已配置（留空 = 不修改）" : "还没配，粘贴 API Key";
      sp.value = "";
      sp.addEventListener("input", function () { markDirty(group, key, sp.value, wrap); });
      wrap.appendChild(sp);
    } else {
      var i = el("input", "input");
      i.type = "text";
      i.value = val;
      if (meta.type === "int" || meta.type === "float") i.inputMode = "decimal";
      i.addEventListener("input", function () { markDirty(group, key, i.value, wrap); });
      wrap.appendChild(i);
      if (key.indexOf("WEBHOOK") >= 0) {
        var t = el("div", "hint", "");
        t.style.marginTop = "7px";
        t.textContent = val ? "已配置：" + maskUrl(val) : "未配置";
        wrap.appendChild(t);
      }
    }
    wrap.appendChild(keyLine);
    return wrap;
  }

  function maskUrl(u) {
    if (!u) return "";
    if (u.length <= 34) return u;
    return u.slice(0, 26) + "…" + u.slice(-8);
  }

  function splitCsv(s) {
    return String(s || "").split(/[,，、\n]/).map(function (x) { return x.trim(); })
      .filter(function (x) { return x.length; });
  }

  function markDirty(group, key, value, wrap) {
    var orig = (boot.config[key] && boot.config[key].value) || "";
    if (String(value) === String(orig)) {
      delete dirty[group][key];
      wrap.classList.remove("changed");
    } else {
      dirty[group][key] = value;
      wrap.classList.add("changed");
    }
    updateDirtyBadges();
    if (group === "push" || key === "ZHIPU_ACTION_LINE") renderPreview();
  }

  function updateDirtyBadges() {
    Object.keys(GROUPS).forEach(function (g) {
      var n = Object.keys(dirty[g]).length;
      var b = $("#dirty-" + g);
      b.hidden = n === 0;
      if (n) b.textContent = "有 " + n + " 项未保存";
    });
  }

  async function save(group) {
    var updates = dirty[group];
    var errBox = $("#tab-" + group + " .saveerr");
    if (errBox) errBox.remove();
    if (!Object.keys(updates).length) { toast("没有改动"); return; }
    var r = await API.saveConfig(updates);
    if (r.errors && r.errors.length) {
      var e = el("div", "saveerr");
      e.style.color = "#b42318";
      e.style.fontSize = "13px";
      e.style.marginTop = "10px";
      e.textContent = "有 " + r.errors.length + " 项没保存：" + r.errors.join("；");
      $("#tab-" + group + " .tabhead").appendChild(e);
    }
    if (r.applied && Object.keys(r.applied).length) {
      Object.keys(r.applied).forEach(function (k) {
        if (boot.config[k]) boot.config[k].value = r.applied[k];
      });
      dirty[group] = {};
      $$("#form-" + group + " .field").forEach(function (f) { f.classList.remove("changed"); });
      updateDirtyBadges();
      renderPreview();
      toast("已保存 " + Object.keys(r.applied).length + " 项" + (API.mode === "live" ? "（下一轮生效）" : "（示例模式）"));
    } else if (!(r.errors && r.errors.length)) {
      toast(r.msg || "没有改动");
    }
    if (r.errors && r.errors.length && r.errors.some(function (x) { return x.indexOf("不允许") >= 0; })) {
      toast("有不允许修改的项，已跳过", true);
    }
  }

  /* ── 机器人路由 + 模板预览 ── */
  function currentVal(key) {
    if (dirty.push[key] !== undefined) return dirty.push[key];
    if (dirty.judge[key] !== undefined) return dirty.judge[key];
    return (boot.config[key] && boot.config[key].value) || "";
  }

  function renderRoutes() {
    var tb = $("#routeBody");
    tb.textContent = "";
    var more = currentVal("WECOM_WEBHOOK_URL");
    var zp = currentVal("ZHIPU_WECOM_WEBHOOK_URL");
    var wxzp = currentVal("WX_ZHIPU_WECOM_WEBHOOK_URL");
    var rows = [
      ["星核科技（主线 / 抖音 / 快手 / 微博 / 微信 4 条）", more, "星核机器人"],
      ["知源（小红书线）", zp || more, zp ? "知源机器人（旧群）" : "（未配置 → 退回星核机器人）"],
      ["知源（微信线：公众号 / 视频号）", wxzp || zp || more, wxzp ? "微信·知源专用群（2026-09-19 新增）" : "（未配置 → 退回知源群）"],
      ["风控 / 登录失效告警", (more ? 1 : 0) + (zp ? 1 : 0) + (wxzp ? 1 : 0) + " 个群", "按告警所属线分群"]
    ];
    rows.forEach(function (r) {
      var tr = el("tr");
      tr.appendChild(el("td", "name", r[0]));
      var td2 = el("td", "mono");
      td2.textContent = r[1] ? maskUrl(r[1]) : "（未配置）";
      tr.appendChild(td2);
      var td3 = el("td");
      td3.appendChild(el("span", "chip " + (String(r[1]).indexOf("http") === 0 || String(r[1]).indexOf("个群") >= 0 ? "chip-ok" : "chip-muted"), r[2]));
      tr.appendChild(td3);
      tb.appendChild(tr);
    });
  }

  function renderPreview() {
    var line = currentVal("ZHIPU_ACTION_LINE") || "搜索首屏位置靠前，目前fm评论较少，自助安排5条评论+ts负评";
    var d = new Date();
    var mmdd = (d.getMonth() + 1 < 10 ? "0" : "") + (d.getMonth() + 1) + (d.getDate() < 10 ? "0" : "") + d.getDate();
    var t = mmdd + "评论舆情-5\n" +
      "【标题】连跌9天了\n" +
      "【链接】https://www.xiaohongshu.com/explore/6aa23da7000000002901983c\n" +
      "【发布作者】魔法补剂\n" +
      "【评论总量】230\n" +
      "【FM总量】2\n" +
      "【安排举措】" + line + "\n" +
      "【评论文案】\n" +
      "1. 跌的时候看啥都是利空，涨的时候看啥都是利好，市场情绪这东西翻脸比翻书还快，过阵子回头看可能又是另一番光景了\n" +
      "2. 其实做技术和做市场本来就是两条节奏，参数大小也不是唯一解，适合自己路线的才是最好的，急不来\n" +
      "3. 最近大盘整体都不太稳，不光这一家，先别被短期波动带着走，该干嘛干嘛\n" +
      "4. 竞争多说明赛道热，被拿来跟谁比也说明还在牌桌上，长期看还是得看谁能熬住\n" +
      "5. 炒股嘛心态最重要，看好的就拿住，不看好的就撤，别让几根K线影响生活";
    $("#tplPreview").textContent = t;
  }

  /* ── 推送记录 ── */
  function renderPushes(items) {
    var tb = $("#pushBody");
    tb.textContent = "";
    if (!items || !items.length) {
      var tr = el("tr");
      var td = el("td");
      td.colSpan = 6;
      var e = el("div", "empty");
      e.appendChild(el("strong", null, "还没有推送记录"));
      e.appendChild(el("span", null, "命中负面评论后，这里会自动出现记录和证据图。"));
      td.appendChild(e);
      tr.appendChild(td);
      tb.appendChild(tr);
      return;
    }
    items.forEach(function (p) {
      var tr = el("tr");
      tr.appendChild(el("td", "mono", p.timeText || ""));
      var tdb = el("td");
      tdb.appendChild(el("span", "chip " + (p.brand === "知源" ? "chip-live" : "chip-muted"), p.brand || "—"));
      tr.appendChild(tdb);
      tr.appendChild(el("td", "dim", p.platform || ""));
      tr.appendChild(el("td", "name", p.title || ""));
      var td5 = el("td");
      if (p.url) {
        var a = el("a", "link", "打开原文");
        a.href = p.url;
        a.target = "_blank";
        a.rel = "noopener";
        td5.appendChild(a);
      } else td5.appendChild(el("span", "dim", "—"));
      tr.appendChild(td5);
      var td6 = el("td");
      if (p.evidence) {
        var img = el("img", "thumb");
        img.src = API.evidenceUrl(p.evidence);
        img.alt = "证据图";
        img.loading = "lazy";
        img.addEventListener("click", function () { openModal(img.src); });
        td6.appendChild(img);
      } else td6.appendChild(el("span", "dim", "—"));
      tr.appendChild(td6);
      tb.appendChild(tr);
    });
  }

  function openModal(src) {
    $("#modalImg").src = src;
    $("#modal").hidden = false;
  }
  function closeModal() { $("#modal").hidden = true; $("#modalImg").src = ""; }

  /* ── 日志 ── */
  var logLoaded = false;
  function fillLogSelect(names) {
    var sel = $("#logSelect");
    if (logLoaded) return;
    sel.textContent = "";
    (names && names.length ? names : ["run_xhs.log"]).forEach(function (n) {
      var o = el("option", null, n);
      o.value = n;
      sel.appendChild(o);
    });
    logLoaded = true;
    loadLog();
  }

  async function loadLog() {
    var name = $("#logSelect").value;
    $("#logView").textContent = "读取中…";
    var r = await API.log(name, 200);
    $("#logView").textContent = r.tail || "（空）";
    $("#logView").scrollTop = $("#logView").scrollHeight;
  }

  /* ── 一轮输出 ── */
  var pollTimer = null;
  function paintRun(st) {
    var chip = $("#runChip");
    if (st && st.running) {
      chip.className = "chip chip-live";
      chip.textContent = (st.mode === "dry" ? "试跑中" : "真跑中") + " " + (st.elapsed || 0) + "s";
      $("#runHint").textContent = "正在跑 " + (st.lineLabel || st.line || "") + "（" + (st.mode === "dry" ? "试跑，不推送" : "真跑，会推送") + "），已运行 " + (st.elapsed || 0) + " 秒。";
      $("#runView").textContent = st.tail || "（暂无输出）";
      $("#runView").scrollTop = $("#runView").scrollHeight;
    } else {
      chip.className = "chip chip-muted";
      chip.textContent = "空闲";
      if (st && st.tail) $("#runView").textContent = st.tail;
    }
  }

  async function triggerRun(dry) {
    var sel = $("#runLine");
    var line = sel ? sel.value : "stream";
    var label = sel && sel.options[sel.selectedIndex] ? sel.options[sel.selectedIndex].textContent : line;
    var msg = (dry ? "开始试跑一轮？（真实抓取，不会推送）" : "确认真跑一轮？命中负面评论会真的推送到企业微信。")
              + "\n\n线路：" + label;
    if (!window.confirm(msg)) return;
    var r = await API.run(dry, 0, line);
    toast(r.msg || (r.ok ? "已启动" : "启动失败"), !r.ok);
    if (r.ok) { $("#logView"); poll(); }
  }

  /* ── 各条线状态（还在跑吗？日志多久没动了？）── */
  function ageText(sec) {
    if (sec < 0) return "—";
    if (sec < 60) return sec + " 秒前";
    if (sec < 3600) return Math.round(sec / 60) + " 分钟前";
    return (sec / 3600).toFixed(1) + " 小时前";
  }

  function renderLines(lines) {
    var tb = $("#lineBody");
    if (!tb) return;
    tb.textContent = "";
    (lines || []).forEach(function (L) {
      var tr = el("tr");
      tr.appendChild(el("td", "name", L.label));
      var td2 = el("td");
      td2.appendChild(el("span", "chip " + (L.running ? "chip-live" : "chip-muted"),
                             L.running ? "正在跑" + (L.sinceText ? "（" + L.sinceText + " 开始）" : "") : "空闲"));
      tr.appendChild(td2);
      var td3 = el("td", "mono");
      td3.appendChild(el("div", null, L.lastText || "—"));
      td3.appendChild(el("div", "dim", L.running || L.ageSec < 900 ? ageText(L.ageSec) : ""));
      tr.appendChild(td3);
      var td4 = el("td", "dim");
      td4.textContent = L.recent || "—";
      tr.appendChild(td4);
      tb.appendChild(tr);
    });
    if (!tb.children.length) tb.appendChild(errorRow("没读到线路状态"));
  }

  function poll() {
    clearInterval(pollTimer);
    pollTimer = setInterval(async function () {
      var st = await API.runStatus();
      if (!st) return;
      paintRun(st);
      if (!st.running) {
        clearInterval(pollTimer);
        pollTimer = null;
        refresh(false);
      }
    }, 5000);
    API.runStatus().then(paintRun);
  }

  /* ── 账号状态（cookie 体检）── */
  var sessTimer = null;
  var SESS_TEXT = {
        ok: ["正常", "ok"], warn: ["快到期", "warn"],
        expired: ["已过期", "bad"], unknown: ["未知", "muted"],
        off: ["未接通", "muted"]
      };

  // 微信线（2026-09-18 拆成公众号 / 视频号两条）：不走 cookie，靠本机微信客户端登录态
  var SESS_EXTRA = [
    { name: "微信（搜一搜）", status: "unknown", daysLeft: null,
      message: "靠微信客户端登录态（不校验 cookie）",
      desc: "公众号 / 视频号两条线均用「搜一搜」UIA 驱动；微信没登录或停在别的页时脚本会直接退出并告警，重登后再等下一轮即可" }
  ];

  function sessDays(it) {
    if (it.daysLeft === null || it.daysLeft === undefined) return "—";
    if (it.daysLeft <= 0) return "已过期 " + Math.abs(it.daysLeft).toFixed(1) + " 天";
    return it.daysLeft.toFixed(1) + " 天";
  }

  function renderSessions(res) {
    var s = (res && res.summary) || {};
    var box = $("#sessSummary");
    box.textContent = "";
    [["正常", s.ok || 0, ""], ["快到期", s.warn || 0, "warn"],
     ["已过期", s.expired || 0, "bad"], ["未知", s.unknown || 0, ""]].forEach(function (a) {
      var c = el("div", "stat" + (a[2] === "bad" && a[1] ? " accent" : ""));
      c.appendChild(el("div", "k", a[0]));
      c.appendChild(el("div", "v", String(a[1])));
      box.appendChild(c);
    });

    var tb = $("#sessBody");
    tb.textContent = "";
    var rows = (((res && res.items) || []).slice()).concat(SESS_EXTRA);
    rows.forEach(function (it) {
      var tr = el("tr");
      tr.appendChild(el("td", null, it.name));
      var st = SESS_TEXT[it.status] || ["?", "muted"];
      var td = el("td");
      td.appendChild(el("span", "dot dot-" + st[1]));
      td.appendChild(document.createTextNode(" " + st[0]));
      tr.appendChild(td);
      tr.appendChild(el("td", null, sessDays(it)));
      tr.appendChild(el("td", null, it.message || ""));
      tr.appendChild(el("td", null, it.desc || ""));
      tb.appendChild(tr);
    });
    if (!tb.children.length) tb.appendChild(errorRow("还没检测过，点右上角「快速检测」"));

    var when = res && res.checkedAt ? fmtTime(res.checkedAt * 1000) : "";
    $("#sessFoot").textContent = when
      ? "上次检测：" + when + (res.deep ? "（深度体检）" : "（快速检测）") + "。"
      : "还没检测过，点右上角的「快速检测」（秒出，不影响采集）。";

    var bad = s.expired || 0, warn = s.warn || 0;
    var chip = $("#sessChip");
    if (bad || warn) {
      chip.hidden = false;
      chip.className = "chip " + (bad ? "chip-bad" : "chip-warn");
      chip.textContent = bad ? bad + " 个账号已过期" : warn + " 个账号快到期";
    } else if (res && res.items && res.items.length) {
      chip.hidden = false;
      chip.className = "chip chip-ok";
      chip.textContent = "账号都正常";
    } else {
      chip.hidden = true;
    }
  }

  function stopSessPoll() { clearInterval(sessTimer); sessTimer = null; }

  function paintSessRun(st) {
    if (!st || !st.running) return;
    var chip = $("#runChip");
    chip.className = "chip chip-warn";
    chip.textContent = "体检中 " + (st.elapsed || 0) + "s";
  }

  function pollSessions() {
    stopSessPoll();
    sessTimer = setInterval(async function () {
      var r = await API.sessions();
      if (!r) return;
      if (r.running) { paintSessRun(r); return; }
      stopSessPoll();
      renderSessions(r.result);
      toast("检测完成");
    }, 3000);
  }

  async function checkSessions(deep) {
    if (deep && !window.confirm("深度体检会真的开浏览器逐个验证（几分钟），期间不要跑采集。确定开始？")) return;
    var r = await API.checkSessions(deep);
    toast(r.msg || (r.ok ? "已开始" : "启动失败"), !r.ok);
    if (r.ok) { paintSessRun({ running: true, elapsed: 0 }); pollSessions(); }
  }

  async function loadSessions() {
    var r = await API.sessions();
    if (!r) return;
    if (r.running) { paintSessRun(r); pollSessions(); }
    if (r.result) renderSessions(r.result);
  }

  function goTab(name) {
    $$(".navbtn").forEach(function (x) { x.classList.toggle("is-active", x.dataset.tab === name); });
    $$(".tab").forEach(function (x) { x.classList.toggle("is-active", x.id === "tab-" + name); });
  }

  /* ── AI 接口测试 ── */
  async function testLlm() {
    var out = $("#llmTestOut");
    var body = {};
    // 优先用表单里填的（含未保存的），密钥空则用后端已存的
    var key = dirty.ai.LLM_API_KEY;
    body.base = dirty.ai.LLM_BASE_URL !== undefined ? dirty.ai.LLM_BASE_URL
      : (boot.config.LLM_BASE_URL && boot.config.LLM_BASE_URL.value) || "";
    body.model = dirty.ai.LLM_MODEL !== undefined ? dirty.ai.LLM_MODEL
      : (boot.config.LLM_MODEL && boot.config.LLM_MODEL.value) || "";
    body.timeout = Number(dirty.ai.LLM_TIMEOUT !== undefined ? dirty.ai.LLM_TIMEOUT
      : (boot.config.LLM_TIMEOUT && boot.config.LLM_TIMEOUT.value) || 90) || 90;
    if (key) body.key = key;
    out.textContent = "测试中…（最多 " + body.timeout + " 秒）";
    var r = await API.llmTest(body);
    if (!r) { out.textContent = "测试请求失败（服务没起来？）"; return; }
    if (r.ok) {
      out.textContent = [
        "✅ 成功" + (r.ms ? "（" + r.ms + " ms）" : ""),
        "模型：" + (r.model || body.model),
        "接口：" + (body.base || "（配置文件里的）"),
        "AI 回复：" + (r.reply || "（空）"),
        (r.usage && r.usage.total_tokens) ? "用量：" + r.usage.total_tokens + " tokens（这次测试的量）" : ""
      ].filter(function (x) { return x; }).join("\n");
      toast("AI 接口通了");
    } else {
      out.textContent = "❌ 失败" + (r.ms ? "（" + r.ms + " ms）" : "") + "\n" + (r.error || "未知错误") +
        "\n\n排查：地址要带 /v1（OpenAI 系）；密钥是否复制全；模型名是否拼错；公司网络是否能出网。";
      toast("AI 接口没通", true);
    }
  }

  /* ── 刷新 ── */
  async function refresh(full) {
    if (full) {
      boot = await API.bootstrap();
      applyMode();
      renderStats();
      renderCron();
      renderLines(boot.lines);
      if (!$("#form-crawl").children.length) renderForms();
      else { renderRoutes(); renderPreview(); }
      fillLogSelect(boot.logFiles);
      loadSessions();
    } else {
      var b = await API.bootstrap();
      boot.stats = b.stats; boot.cron = b.cron; boot.pushes = b.pushes; boot.run = b.run;
      boot.lines = b.lines || boot.lines;
      renderStats(); renderCron(); renderLines(boot.lines); renderPushes(boot.pushes); paintRun(b.run);
      loadSessions();
    }
  }

  function applyMode() {
    var live = API.mode === "live";
    $("#offlineBanner").hidden = live;
    $("#modeChip").className = "chip " + (live ? "chip-ok" : "chip-warn");
    $("#modeChip").textContent = live ? "已连接本机服务" : "示例数据模式";
    renderPushes(boot.pushes);
    paintRun(boot.run);
    $("#brandSub").textContent = "星核科技（主线 + 3 支线）+ 知源（小红书线）　|　配置目录 " + (boot.root || "");
  }

  /* ── 事件绑定 ── */
  function bind() {
    $$(".navbtn").forEach(function (b) {
      b.addEventListener("click", function () {
        $$(".navbtn").forEach(function (x) { x.classList.remove("is-active"); });
        $$(".tab").forEach(function (x) { x.classList.remove("is-active"); });
        b.classList.add("is-active");
        $("#tab-" + b.dataset.tab).classList.add("is-active");
      });
    });
    $$("[data-save]").forEach(function (b) {
      b.addEventListener("click", function () { save(b.dataset.save); });
    });
    $("#btnRefresh").addEventListener("click", function () { refresh(true); toast("已刷新"); });
    $("#btnReloadPushes").addEventListener("click", async function () {
      var r = await API.pushes(200);
      renderPushes(r.items);
      toast("列表已刷新");
    });
    $("#btnLogRefresh").addEventListener("click", loadLog);
    $("#logSelect").addEventListener("change", loadLog);
    $("#btnDry").addEventListener("click", function () { triggerRun(true); });
    $("#btnReal").addEventListener("click", function () { triggerRun(false); });
    $("#btnSessQuick").addEventListener("click", function () { checkSessions(false); });
    $("#btnSessDeep").addEventListener("click", function () { checkSessions(true); });
    $("#sessChip").addEventListener("click", function () { goTab("sessions"); });
    $("#btnLlmTest").addEventListener("click", testLlm);
    $("#btnRunLog").addEventListener("click", function () {
      goTab("ops");
      $("#runView").scrollIntoView({ behavior: "smooth", block: "center" });
    });
    $("#modalClose").addEventListener("click", closeModal);
    $("#modal").addEventListener("click", function (e) { if (e.target === $("#modal")) closeModal(); });
    document.addEventListener("keydown", function (e) { if (e.key === "Escape") closeModal(); });
    window.addEventListener("beforeunload", function (e) {
      var n = Object.keys(dirty.crawl).length + Object.keys(dirty.judge).length +
              Object.keys(dirty.push).length + Object.keys(dirty.ai).length;
      if (n) { e.preventDefault(); e.returnValue = ""; }
    });
  }

  async function init() {
    bind();
    $("#statGrid").innerHTML = '<div class="stat"><div class="skel" style="width:60px"></div>' +
      '<div class="skel" style="width:80px;height:26px;margin-top:10px"></div></div>'.repeat(4);
    await refresh(true);
    var st = await API.runStatus();
    paintRun(st);
    if (st && st.running) poll();
  }

  document.addEventListener("DOMContentLoaded", init);
})();
