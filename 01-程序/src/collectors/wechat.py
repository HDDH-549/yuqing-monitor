# -*- coding: utf-8 -*-
"""微信公众号 / 视频号「搜一搜」采集器（2026-09-17 新建，微信 4.x 桌面端）

背景（实测，见 tools/_wx_scan.py / _wx_tree.py）
------------------------------------------------
微信 4.x 主窗口类名 `mmui::MainWindow`，标题「微信」；右侧内容区是**内嵌 Chromium**
（子窗口 `Chrome_WidgetWin_0` → `Chrome_RenderWidgetHostHWND`）。普通 UIA 读不到里面
文字，**但可访问性树可以激活**：激活后整页文本 / 控件 / 坐标全部可读可点可滚，
所以这条线用 uiautomation 驱动，**不需要截图 OCR、不需要浏览器**。

搜索流程：把关键词写进页面顶部的输入框 → 回车 → 文档名变成「{关键词} - 搜一搜」
→ 结果页是**混排 feed**（账号 / 股票 / 划线 / 视频号 / 公众号文章 / 问一问 / 百科 / 官网）。

结果页结构（实测，「知源」关键词）
--------------------------------
feed 容器 = 一个 460 宽、几千像素高的 GroupControl；**它的每个直接子 GroupControl 就是一张卡**
（视频号行是 460x398 里并排两张 226x390 的卡）。卡片类型判定靠内容特征：
  · 视频号   ：卡片名以 `MM:SS [播放量] 播放 ` 开头，内含「播放」按钮
               → 时长 / 播放量 / 描述 / 作者 / 相对时间 全都有（时间窗可用）
  · 公众号文章：460x~127 的 ButtonControl，**只有标题**（无作者/时间/摘要）
  · 划线     ：`{词} - 划线` 段标题 + 大段 ButtonControl（原文节选，无标题）
  · 账号/问一问/百科/官网/股票：各自特征明显，本线只做记录

口径（用户 2026-09-17）：关键词与遍历规则跟小红书一致 —— 同关键词 → 结果页从上到下取前 N
→ 1 天时间窗 → 看过的也重看、只推【新增】负面。微信搜一搜没有「综合 / 最新」排序，
所以「从上到下」即等价于「综合」。
"""
import logging
import re
import time
from typing import Dict, List, Optional

import uiautomation as auto

try:
    import config as cfg
except Exception:      # 允许单独调试本模块
    cfg = None

log = logging.getLogger(__name__)

def walk(ctrl, max_depth: int = 30):
    """安全的 WalkControl。

    ⚠ 2026-09-17：页面切换 / 重载的瞬间，控件句柄会失效 →
    `ctrl.ControlTypeName` 直接抛 `COMError: 事件无法调用任何订户`，把整轮采集搞崩。
    这里在**生成器层面**吞掉异常，让遍历提前结束而不报错。
    """
    try:
        it = auto.WalkControl(ctrl, maxDepth=max_depth)
    except Exception:
        return
    while True:
        try:
            item = next(it)
        except StopIteration:
            return
        except Exception:
            return
        yield item



WIN_TITLE = "微信"
WIN_CLASS = "mmui::MainWindow"
SEARCH_SUFFIX = " - 搜一搜"

VIDEO_NAME_RE = re.compile(r"^(\d{1,2}:\d{2})\s+(\d+)?\s*播放\s*(.*)$", re.S)
DURATION_RE = re.compile(r"^\d{1,2}:\d{2}$")
TIME_RE = re.compile(
    r"(刚刚|今天|昨天|前天|\d+\s*(分钟|小时|天|周)前|\d+月\d+日|"
    r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}|\d{4}/\d{1,2}/\d{1,2}\s*\d{1,2}:\d{2})")
STOCK_TIME_RE = re.compile(r"\d{4}/\d{2}/\d{2}\s+\d{1,2}:\d{2}:\d{2}")


# ── 窗口定位 ──────────────────────────────────────────────────
def _top_windows():
    """[(hwnd, 进程名, 类名, 标题)] —— 只列可见顶层窗口。"""
    import ctypes
    import ctypes.wintypes as wt
    u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
    out = []

    def _pname(pid):
        h = k32.OpenProcess(0x1000, False, pid)
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(512)
            size = wt.DWORD(512)
            if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return buf.value.rsplit("\\", 1)[-1]
        finally:
            k32.CloseHandle(h)
        return ""

    def _cb(hwnd, lp):
        if not u32.IsWindowVisible(hwnd):
            return True
        pid = wt.DWORD()
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        n = u32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(n + 2)
        u32.GetWindowTextW(hwnd, buf, n + 2)
        cb2 = ctypes.create_unicode_buffer(256)
        u32.GetClassNameW(hwnd, cb2, 256)
        out.append((hwnd, _pname(pid.value), cb2.value, buf.value))
        return True

    u32.EnumWindows(ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)(_cb), 0)
    return out


def _enum_weixin(include_hidden: bool = False):
    """[(hwnd, 类名, 标题, 是否可见)] —— Weixin.exe 的顶层窗口。"""
    import ctypes
    import ctypes.wintypes as wt
    u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
    out = []

    def _cb(hwnd, lp):
        pid = wt.DWORD()
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        h = k32.OpenProcess(0x1000, False, pid.value)
        if not h:
            return True
        try:
            buf = ctypes.create_unicode_buffer(512)
            size = wt.DWORD(512)
            if not k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return True
            pn = buf.value.rsplit("\\", 1)[-1].lower()
        finally:
            k32.CloseHandle(h)
        if pn not in ("weixin.exe", "wechat.exe"):
            return True
        vis = bool(u32.IsWindowVisible(hwnd))
        if not vis and not include_hidden:
            return True
        n = u32.GetWindowTextLengthW(hwnd)
        b = ctypes.create_unicode_buffer(n + 2)
        u32.GetWindowTextW(hwnd, b, n + 2)
        c = ctypes.create_unicode_buffer(256)
        u32.GetClassNameW(hwnd, c, 256)
        out.append((hwnd, c.value, b.value, vis))
        return True

    u32.EnumWindows(ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)(_cb), 0)
    return out


def _ensure_shown(hwnd) -> bool:
    """窗口被最小化/隐藏时还原；**被最大化时取消最大化**。返回是否做了调整。

    2026-10-26：微信窗口最小化后，UIA 树会整棵塌掉（只剩空的 MMUIRenderSubWindowHW、
    0 个 Document）→ 四条微信线判定池 0。实测还原后 Document 立即恢复。
    2026-10-27：**总纲 §「微信 UIA」第 1 条明确要求窗口不要最大化** ——
    最大化后左侧导航在可访问性树里是 0×0，页面重置必然失败、整轮退化。
    实测：取消最大化后页面立刻回到干净的「搜一搜」首页，左侧导航恢复可点。
    """
    try:
        import ctypes
        u32 = ctypes.windll.user32
        changed = False
        if u32.IsIconic(hwnd) or not u32.IsWindowVisible(hwnd):
            u32.ShowWindow(hwnd, 9)              # SW_RESTORE
            time.sleep(0.8)
            changed = True
            log.info("微信窗口原来被最小化/隐藏 → 已还原 (0x%08X)", hwnd)
        if u32.IsZoomed(hwnd) and cfg is not None and cfg.get_int("WX_UNMAXIMIZE", 0) == 1:
            u32.ShowWindow(hwnd, 9)              # SW_RESTORE：取消最大化
            time.sleep(0.8)
            changed = True
            log.info("微信窗口处于最大化 → 已取消最大化（WX_UNMAXIMIZE=1）")
        # ⚠ 2026-10-27 实测：这台机器上「取消最大化」反而更糟——窗口缩成 759×648 后
        #   搜索框写不进、后退按钮找不到；设成 1600×1000 后整棵 UIA 树直接空掉。
        #   所以默认**不动**窗口尺寸（只有被最小化/隐藏时才还原），开关置 WX_UNMAXIMIZE=1 才启用。
        return changed
    except Exception as e:
        log.debug("还原微信窗口失败: %s", e)
    return False


def find_window(restore: bool = True):
    """找到微信主窗口（Weixin.exe / mmui::MainWindow）。没开微信返回 None。

    `restore=True` 时：若窗口**被隐藏/最小化**（最小化后 UIA 树会塌），
    自动 ShowWindow(SW_RESTORE) + 拉到前台再返回。
    """
    vis = [t for t in _top_windows() if t[1].lower() in ("weixin.exe", "wechat.exe")]
    for hwnd, pn, cls, ttl in vis:
        if cls == WIN_CLASS or ttl == WIN_TITLE:
            if restore:
                _ensure_shown(hwnd)
            return auto.ControlFromHandle(hwnd)
    if vis:
        if restore:
            _ensure_shown(vis[0][0])
        return auto.ControlFromHandle(vis[0][0])
    if not restore:
        return None
    for hwnd, cls, ttl, visible in _enum_weixin(include_hidden=True):
        if cls not in (WIN_CLASS, "Qt51514QWindowIcon"):
            continue
        try:
            import ctypes
            ctypes.windll.user32.ShowWindow(hwnd, 9)          # SW_RESTORE
            ctypes.windll.user32.SetForegroundWindow(hwnd)
            time.sleep(0.8)
            if ctypes.windll.user32.IsWindowVisible(hwnd):
                log.info("微信窗口原来被隐藏/最小化了 → 已恢复 (0x%08X)", hwnd)
                return auto.ControlFromHandle(hwnd)
        except Exception as e:
            log.debug("恢复微信窗口失败: %s", e)
    return None




def activate(win) -> None:
    """把微信窗口提到前台（截图 / 点击前必须做）。"""
    try:
        win.SetActive()
    except Exception:
        pass
    try:
        win.SetTopmost(True)
        time.sleep(0.2)
        win.SetTopmost(False)
    except Exception:
        pass


def all_documents(win) -> List:
    """窗口里所有页面控件。

    ⚠ 微信 4.x 是**多标签窗口**：点开一篇文章会在同一窗口里**新开一个渲染标签**
    （两个 DocumentControl 并排）。所以不能只取「第一个」——第一个可能是文章标签，
    会把采集带跑偏（实测踩过：主文档变成文章标题，采集直接报「不在搜一搜页面」）。
    """
    out = []
    for ctrl, _ in walk(win, 30):
        try:
            if ctrl.ControlTypeName == "DocumentControl":
                out.append(ctrl)
        except Exception:
            continue
    return out


def document(win, timeout: float = 8.0, want: str = ""):
    """拿页面控件（DocumentControl）。

    `want` 非空时优先返回名字含 `want` 的那个标签（默认调用方给「搜一搜」）。
    页面没加载出来返回 None。
    """
    end = time.time() + timeout
    first, t0 = None, 0.0
    while time.time() < end:
        docs = all_documents(win)
        if docs:
            if want:
                for d in docs:
                    if want in (d.Name or ""):
                        return d
            if first is None:
                first, t0 = docs[0], time.time()
            elif time.time() - t0 > 2.0:
                return first
        time.sleep(0.3)
    return first if first is not None else (all_documents(win) or [None])[0]


def page_title(doc) -> str:
    try:
        return (doc.Name or "").strip()
    except Exception:
        return ""


# ── 搜索 ──────────────────────────────────────────────────────
def _search_edit(doc):
    for ctrl, _ in walk(doc, 20):
        try:
            if ctrl.ControlTypeName == "EditControl":
                return ctrl
        except Exception:
            continue
    return None


def _wait_title(doc, want: str, timeout: float = 12.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if page_title(doc) == want:
            return True
        time.sleep(0.3)
    return False


def _clear_edit(edit):
    try:
        pat = edit.GetValuePattern()
        pat.SetValue("")
        return True
    except Exception:
        pass
    try:
        edit.Click(simulateMove=False)
        time.sleep(0.2)
        auto.SendKeys("{Ctrl}a")
        auto.SendKeys("{Del}")
        return True
    except Exception:
        return False


def scroll_to_top(doc, times: int = 5) -> None:
    """回到结果页顶部（否则结果项会被虚拟化掉，取不到「从上到下前 N」）。"""
    r = doc.BoundingRectangle
    cx, cy = (r.left + r.right) // 2, (r.top + r.bottom) // 2
    auto.SetCursorPos(cx, cy)
    for _ in range(max(0, times)):
        auto.WheelUp(wheelTimes=10, waitTime=0.1)
        time.sleep(0.35)


def _title_ok(title: str, keyword: str) -> bool:
    """页面标题是不是「关键词 - 搜一搜」。

    ⚠ 搜一搜有**子页页签**：点错卡片 / 筛选项会进到「关键词 - 视频 - 搜一搜」这种状态，
    那不是正常结果页（没有综合混排 feed），必须退回去。
    """
    return title == f"{keyword}{SEARCH_SUFFIX}"


def _in_sub_tab(title: str) -> bool:
    return title.endswith(SEARCH_SUFFIX) and title.count(" - ") >= 2


def _back_button(doc):
    """内容区左上角的「后退」按钮（名字里带「后退」）。

    ⚠ 2026-10-26 修复（微信 4.x）：这个按钮有两个变化，导致原来永远找不到 ——
      1. 无障碍名字变成了长句「点按该按钮可后退，点按上下文菜单可查看历史记录」
         （仍然是 ButtonControl，名字里也仍含「后退」，所以匹配条件不用改）；
      2. **它不在 DocumentControl 内部**，而在页面外层的浏览器 chrome 里
         （实测 doc 矩形 (386,33) / 按钮 (402,43)，是 doc 的兄弟节点）。
    原来只在 doc 里 walk → 必然找不到 → 子页退不出去 → 每个关键词都「搜索失败」
    → 判定池 0。现在：先在 doc 里找，找不到再上溯顶层窗口，按「名字含后退 +
    位于内容区左上角」定位，避免误点其它窗口的按钮。
    """
    for c, _ in walk(doc, 25):
        try:
            if c.ControlTypeName != "ButtonControl" or "后退" not in (c.Name or ""):
                continue
            r = c.BoundingRectangle
            if r.width() > 0 and r.height() > 0:
                return c
        except Exception:
            continue

    # 兜底：按钮在页面外层（chrome）里
    try:
        root = doc.GetTopLevelControl()
        dr = doc.BoundingRectangle
        best = None
        for c, _ in walk(root, 25):
            try:
                if c.ControlTypeName != "ButtonControl" or "后退" not in (c.Name or ""):
                    continue
                r = c.BoundingRectangle
                if r.width() <= 0 or r.height() <= 0:
                    continue
                if abs(r.left - dr.left) > 90 or abs(r.top - dr.top) > 90:
                    continue
                if best is None or r.left < best[0]:
                    best = (r.left, c)
            except Exception:
                continue
        if best is not None:
            log.debug("后退按钮在外层 chrome 里找到：(%d,%d)", best[1].BoundingRectangle.left,
                      best[1].BoundingRectangle.top)
            return best[1]
    except Exception as e:
        log.debug("上溯查找后退按钮失败: %s", e)
    return None


def reset_view(doc, tries: int = 3) -> bool:
    """从搜一搜的子页（如「视频」）退回普通搜索结果页。"""
    for _ in range(tries):
        t = page_title(doc)
        if t.endswith(SEARCH_SUFFIX) and not _in_sub_tab(t):
            return True
        b = _back_button(doc)
        if b is None:
            log.warning("在子页「%s」里找不到后退按钮", t)
            return False
        try:
            b.Click(simulateMove=False)
        except Exception as e:
            log.warning("点后退失败: %s", e)
            return False
        log.info("  从子页返回：%s", t)
        time.sleep(1.2)
    return not _in_sub_tab(page_title(doc))


def search_page(doc, keyword: str) -> bool:
    """在搜一搜页面里换关键词（不动左侧导航）。成功 = 文档名变成「关键词 - 搜一搜」。"""
    want = f"{keyword}{SEARCH_SUFFIX}"
    if _title_ok(page_title(doc), keyword):
        scroll_to_top(doc)
        return True
    if _in_sub_tab(page_title(doc)):          # 子页（如「视频」）→ 先退回来
        reset_view(doc)
    edit = _search_edit(doc)
    if edit is None:
        log.warning("找不到搜索输入框")
        return False
    # ⚠ 2026-09-17：直接 SendKeys 打关键词会**吃掉头一个字**（实测「沈国栋」变成「建中」）→
    #   改成「写值 → 读回校验 → 不对就重试」，最多 3 次。
    for _ in range(3):
        _clear_edit(edit)
        time.sleep(0.25)
        try:
            edit.SetFocus()
        except Exception:
            pass
        try:
            edit.GetValuePattern().SetValue(keyword)
        except Exception:
            auto.SendKeys(keyword)
        time.sleep(0.4)
        cur = ""
        try:
            cur = (edit.GetValuePattern().Value or "").strip()
        except Exception:
            pass
        if cur == keyword:
            break
        log.info("  输入框现值 %r ≠ %r → 重填", cur, keyword)
    else:
        log.warning("输入框写不进「%s」", keyword)
    auto.SendKeys("{Enter}")
    if _wait_title(doc, want, timeout=15):
        return True
    # 有些情况下输入框没吃回车 → 补一枪：点「搜索」按钮
    for ctrl, _ in walk(doc, 20):
        try:
            if ctrl.ControlTypeName == "ButtonControl" and (ctrl.Name or "").strip() == "搜索":
                ctrl.Click(simulateMove=False)
                break
        except Exception:
            continue
    if _wait_title(doc, want, timeout=10):
        return True
    if _in_sub_tab(page_title(doc)):          # 又进子页了 → 退回来再确认
        reset_view(doc)
        return _wait_title(doc, want, timeout=8)
    log.warning("搜索「%s」后页面仍是：%s", keyword, page_title(doc))
    return False


def _video_tab_chips(win) -> List[tuple]:
    """点搜一搜结果页顶部的**一级标签行**（AI搜索/全部/文章/账号/划线/视频…，无名字的 ListItemControl，按 x 排）。

    ⚠ 2026-09-18 实测：子栏条上的 item **Name/AutomationId/LegacyIAccessible 全为空**
    （ClassName 是 `unit__item ...`），只能按位置点、用页面标题验证点到了哪一栏。
    条子布局在同一个 session 里稳定（不会因为点击而漂），但**不同页面状态（综合页 / 子页）
    的第一项可能不同 → 扫描时下标会在 1~2 位内浮动**。

    ⚠ 2026-09-24 修正：「这一行在页面顶部」原来写死成 `top 100~145`——那只在**窗口最大化**
    时成立；窗口普通尺寸时同一行跑到 y≈370 → 扫描结果全空、**视频栏永远打不开**。
    现改为「取同一 y 上 item 最多的那一行」＝一级标签行，不再依赖窗口尺寸。
    """
    rows = []
    for c, _ in walk(win, 30):
        try:
            if c.ControlTypeName != "ListItemControl":
                continue
            if "unit__item" not in (getattr(c, "ClassName", "") or ""):
                continue
            r = c.BoundingRectangle
            if r.width() < 20 or r.height() < 12:
                continue
            if r.left < 300:
                continue
            rows.append((r.left, r.top, r.right, r.bottom))
        except Exception:
            continue
    rows = sorted(set(rows))
    if not rows:
        return []
    by_y = {}
    for x in rows:
        by_y.setdefault(x[1], []).append(x)
    return sorted(max(by_y.values(), key=len))


def _wait_tab_row(win, timeout: float = 8.0) -> List[tuple]:
    """等一级标签行**渲染出来**再返回。

    2026-10-27 修复：搜索刚成功时页面标题先变、标签行还没渲染，此时
    `_video_tab_chips()` 返回空 → 循环体一次都没跑 → 2 秒就判「文章栏没打开」
    （日志里「跳过综合页解析，直接进「文章」子栏」后 2 秒即失败，就是这原因）。
    """
    end = time.time() + timeout
    while True:
        chips = _video_tab_chips(win)
        if chips:
            return chips
        if time.time() >= end:
            return []
        time.sleep(0.4)


def _tab_order(n: int, cache_idx=None, limit: int = 12) -> List[int]:
    """生成点一级标签的顺序：**跳过第 0 项**（「AI搜索」）。

    ⚠ 2026-10-26 修复：微信 4.x 一级标签条第 0 项是「AI搜索」。点它会把整页切成
    AI搜索页、原来的搜一搜 Document 直接消失 → 之后每个下标都点在错的页面上，
    表现为「页面漂到表情/听一听」「文章栏永远打不开」「判定池 0」。
    实测元素：17 项、y=111、x 从 360 到 1361；文章=2、视频=3 的旧结论仍然成立，
    变的只是「不要从 0 开始点」。缓存里若记着 0 也一并剔掉。
    """
    order: List[int] = []
    if cache_idx is not None:
        try:
            i = int(cache_idx)
            if i != 0:
                order.append(i)
        except Exception:
            pass
    order += [i for i in range(1, n) if i not in order]
    return order[:limit]


def _click_top_tab_home(win, tries: int = 2):
    """把页面拉回「{关键词} - 搜一搜」综合结果页（左侧导航不可用时的兜底）。

    2026-10-26/27 实测与修复记录：
      · 旧实现写死点**第 2 项**（旧版「全部」固定第 2 位）→ 新版下标漂移后必失败；
      · 改成「挨个试前 4 项」后，在「视频」子页能成功（实测 [1]=综合 [2]=文章 [3]=视频
        [4]=划线 [5]=账号），但在「听一听」子页点击**完全没反应**（0/1/2 点完标题不变）；
      · 所以现在做三段式，每种手段都验标题，谁成功用谁：
          ① 先点后退按钮（有历史时最快，退一到两步即可）；
          ② 再挨个点标签行（0~11，覆盖各种漂移后的下标）；
          ③ 都不行就返回 None，由调用方决定跳过本轮。
    总耗时上限 `timeout` 秒，避免把一轮采集拖死。
    """
    t0 = time.time()
    timeout = 45.0

    def _home_doc():
        for d in all_documents(win):
            t = page_title(d)
            if t.endswith(SEARCH_SUFFIX) and not _in_sub_tab(t):
                return d
        return None

    d = _home_doc()
    if d is not None:
        return d

    # ① 后退按钮（2026-10-27 实测：能退，但**永远退不到综合页** —— 历史里只有
    #    「换标签」的记录，综合页不是一条历史。连退 60 次仍在「xx - 新闻」。
    #    所以只试 3 次，当作轻度纠偏，别把时间耗在这上面）
    for _ in range(3):
        doc = None
        for x in all_documents(win):
            if (page_title(x) or "").endswith(SEARCH_SUFFIX):
                doc = x
                break
        if doc is None:
            break
        b = _back_button(doc)
        if b is None:
            break
        try:
            b.Click(simulateMove=False)
        except Exception:
            _phys_click(b)
        time.sleep(1.2)
        d = _home_doc()
        if d is not None:
            log.info("  点后退按钮回到综合结果页（%s）", page_title(d))
            return d
        if time.time() - t0 > timeout:
            return None

    # ② 挨个点标签行
    for round_i in range(max(1, tries)):
        n = len(_video_tab_chips(win))
        if n == 0:
            break
        for i in range(min(12, n)):
            chips = _video_tab_chips(win)
            if i >= len(chips):
                break
            _click_rect(chips[i])
            for _ in range(4):
                time.sleep(0.6)
                d = _home_doc()
                if d is not None:
                    log.info("  左侧导航不可用 → 点标签行第 %s 项回综合结果页（%s）", i, page_title(d))
                    return d
            if time.time() - t0 > timeout:
                log.warning("  复位超时（标签行点不动？）")
                return None
        time.sleep(0.5)
    return None


def _click_rect(rc) -> None:
    cx, cy = (rc[0] + rc[2]) // 2, (rc[1] + rc[3]) // 2
    auto.SetCursorPos(cx, cy)
    time.sleep(0.2)
    auto.Click(cx, cy)


# ── 「视频」子栏的排序筛选行（最新 / 最热）2026-09-24 新增 ──────────────
# 用户口径（2026-09-24 15:12）：「微信的搜一搜打开视频栏后，下一栏有个最热与最新
# 两个选项，从这里面找」→ 视频子栏顶部还有一行筛选：不限 | 账号 ‖ 最新 | 最热 ‖ 时长 ‖ 范围。
# 实测（2026-09-24，微信 4.x）：
#   * `最新` / `最热` 是 **ButtonControl（Name 就叫「最新」「最热」）**，rect ≈ (752,154,804,190)
#     / (804,154,856,190)，y 在 150~190（页面顶部第一行子栏在 y≈111、搜一搜首页则没有这一行）。
#   * 当前选中项靠 **ClassName 里的 `tab__option--selected`** 判断（未选中有 `tab__option--last`）。
#   * ⚠ **物理点击（SetCursorPos + Click）无效**——点了选中态不变、卡片列表也不变；
#     必须走 **InvokePattern**（`c.GetInvokePattern().Invoke()`，实测 Invoke 后 selected 真的
#     从「最新」移到「最热」，卡片也从 9 张「最新」换成 11 张「最热」）。

def _video_sort_btn(win, name: str):
    """找「视频」子栏筛选行上的「最新 / 最热」按钮（ButtonControl，Name 就叫「最新」「最热」）。

    ⚠ 2026-09-24 修正：**不写死 y**。窗口最大化时这一行在 y≈154，但**窗口普通尺寸时会到
    y≈400+**（原来写死 130~205 导致「切排序失败：当前选中未知」、功能等于没生效）。
    现取**最上面**的那个同名按钮（一级标签行是 ListItemControl，不会混淆）。
    """
    cands = []
    for c, _ in walk(win, 30):
        try:
            if c.ControlTypeName != "ButtonControl":
                continue
            if (c.Name or "").strip() != name:
                continue
            r = c.BoundingRectangle
            if r.width() < 10 or r.height() < 10:
                continue
            cands.append((r.top, r.left, c))
        except Exception:
            continue
    if not cands:
        return None
    return sorted(cands, key=lambda x: (x[0], x[1]))[0][2]


def video_sort_active(win) -> str:
    """当前选中的排序（`最新` / `最热`），读不到返回 ""。"""
    for nm in ("最新", "最热"):
        c = _video_sort_btn(win, nm)
        if c is not None:
            try:
                if "tab__option--selected" in (getattr(c, "ClassName", "") or ""):
                    return nm
            except Exception:
                pass
    return ""


def click_video_sort(win, name: str, tries: int = 3, wait: float = 6.0) -> bool:
    """把视频子栏的排序切到 `name`（最新 / 最热）。返回是否成功（以选中态验证）。

    ⚠ 这两个按钮**物理点击无效**（2026-09-24 实测：窗口置前也不生效）→ 优先用
    **InvokePattern**，失败才退回物理点击；点击后等选中态真的变过去（最多 `wait` 秒）。
    """
    if video_sort_active(win) == name:
        return True
    for _ in range(max(1, tries)):
        c = _video_sort_btn(win, name)
        if c is None:
            log.debug("找不到视频栏排序按钮「%s」", name)
            return False
        done = False
        try:
            p = c.GetInvokePattern()
            if p is not None:
                p.Invoke()
                done = True
        except Exception as e:
            log.debug("Invoke 排序按钮「%s」失败：%s", name, e)
        if not done:
            try:
                r = c.BoundingRectangle
                auto.SetCursorPos((r.left + r.right) // 2, (r.top + r.bottom) // 2)
                time.sleep(0.3)
                auto.Click((r.left + r.right) // 2, (r.top + r.bottom) // 2)
            except Exception as e:
                log.debug("点击排序按钮「%s」失败：%s", name, e)
        end = time.time() + wait
        while time.time() < end:
            time.sleep(0.4)
            if video_sort_active(win) == name:
                return True
    return video_sort_active(win) == name


def open_video_tab(win, doc, keyword: str, cache: Optional[Dict] = None,
                   cache_path=None, tries: int = 2):
    """打开「{keyword} - 视频 - 搜一搜」子栏。返回 (ok, doc)。

    ⚠ 子栏条上的 item **Name/AutomationId 全为空**（见 `_video_tab_chips`），只能按位置点、
    用页面标题验证点到了哪一栏；而且**不同页面状态下同一下标对应的栏目会漂**（2026-09-23
    实测：缓存里 4 = 视频，实际点出来是「微信指数」/「划线」）→ 缓存只当**提示**，必须验证后采用。
    实测（2026-09-23，微信 4.x，从综合页起）：子栏条 18 项，`视频` = 第 4 项（下标 3），
    相邻：文章(2) / 视频(3) / 划线(4) / 问一问(5) / 百科(6,7) / 账号(8) / 表情(9) / 听一听(10)。
    """
    want = f"{keyword} - 视频 - {SEARCH_SUFFIX.strip(' - ')}"      # 「知源 - 视频 - 搜一搜」
    home = f"{keyword}{SEARCH_SUFFIX}"
    for _ in range(max(1, tries)):
        if page_title(doc) == want:
            return True, doc
        if page_title(doc) != home:            # 在子页 / 别的页 → 左侧导航重置回首页
            nd = nav_reset(win, keyword=keyword)
            if nd is not None:
                doc = nd
            # ⚠ 2026-10-26 修复：同 open_article_tab —— 重置失败不再提前 continue，
            #   直接靠标签行点到「视频」（实测从任意子页都可切）。
            if page_title(doc) != home and not search_page(doc, keyword):
                log.info("  不在综合页且重搜没成功 → 直接在标签行里找「视频」")
            time.sleep(0.8)
        # ⚠ 右侧「视频号」面板开着时，结果页被挤窄、子栏条 x 会整体漂 → 先关掉再扫
        #   （2026-09-23 实测：面板开着时按缓存下标点会点到「微信指数」这类别的栏）
        #   ⚠ 2026-10-08：ESC 关不掉这条面板（实测每轮都关不掉）→ 改走 close_video_pane（标签「关闭」）
        if video_pane(win) is not None:
            close_video_pane(win)
            time.sleep(0.8)
        order = []
        if cache is not None and cache.get(keyword) is not None:
            try:
                order.append(int(cache[keyword]))
            except Exception:
                pass
        chips = _wait_tab_row(win)
        order = _tab_order(len(chips), cache.get(keyword) if cache is not None else None,
                           limit=12)   # 跳过第 0 项「AI搜索」，见 _tab_order 注释
        for i in order:
            if i >= len(chips):
                continue
            # 页面一旦变成别的子页，子栏条布局会漂 → 每次点之前重新枚举一次（便宜、稳）
            fresh = _video_tab_chips(win)
            if i < len(fresh):
                chips = fresh
            before = page_title(doc) or ""
            _click_rect(chips[i])
            t = before
            end = time.time() + 2.5          # 标题是异步更新的：等它真的变（最多 2.5s）
            while time.time() < end:
                time.sleep(0.35)
                t = page_title(doc) or ""
                if t != before:
                    break
            if t == want:
                log.info("  视频栏：第 %s 个子栏（缓存已更新）", i)
                if cache is not None:
                    cache[keyword] = i
                    if cache_path:
                        try:
                            import json
                            cache_path.parent.mkdir(parents=True, exist_ok=True)
                            cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=1),
                                                  encoding="utf-8")
                        except Exception as e:
                            log.debug("写视频栏缓存失败: %s", e)
                return True, doc
            if t == home:
                log.debug("  视频栏：第 %s 个是「综合」", i)
            elif t.endswith(SEARCH_SUFFIX):
                log.debug("  视频栏：第 %s 个是「%s」，继续", i, t[:26])
    return False, doc


# ── 「文章」子栏（公众号）2026-09-30 新增 ──────────────────────
# 用户口径（2026-09-30 08:51）：「公众号的搜索……搜索关键词后『文章』栏下面有最新和最热，
# 照旧看前 15 张卡。视频号的逻辑也一样，切换到视频栏看最新和最热。」
# 实测（2026-09-30，微信 4.x，从搜一搜首页起）：一级栏目行里 `文章` = 第 3 项（下标 2），
#   相邻：`全部`(1) / `文章`(2) / `视频`(3) / `划线`(4) / `账号`(5) / `问一问`(6) / `百科`(7)。
#   文章子栏顶部同样有一行筛选：`不限 | 最新 | 最热 | 已关注 | 互动`，
#   `最新` / `最热` 的 Name 与 class（`tab__option active__item`，选中有 `tab__option--selected`）
#   与视频子栏**完全一致** → 直接复用 `_video_sort_btn` / `video_sort_active` / `click_video_sort`。
def open_article_tab(win, doc, keyword: str, cache: Optional[Dict] = None,
                     cache_path=None, tries: int = 2):
    """打开「{keyword} - 文章 - 搜一搜」子栏。返回 (ok, doc)。

    与 `open_video_tab` 同构：一级标签行的 item **没有名字**，只能按位置点、用页面标题验证；
    缓存只当**提示**，必须验证后采用。
    """
    want = f"{keyword} - 文章 - {SEARCH_SUFFIX.strip(' - ')}"      # 「知源 - 文章 - 搜一搜」
    home = f"{keyword}{SEARCH_SUFFIX}"

    def _sorts_ready(timeout: float = 6.0) -> bool:
        """筛选行（最新/最热 按钮）是否真的出来（防止「标题变了但内容还没切」）。"""
        end = time.time() + timeout
        while True:
            if _video_sort_btn(win, "最新") is not None or _video_sort_btn(win, "最热") is not None:
                return True
            if time.time() >= end:
                return False
            time.sleep(0.4)

    for _ in range(max(1, tries)):
        if page_title(doc) == want:
            if _sorts_ready(6.0):
                return True, doc
            log.info("  文章栏标题到位但筛选行还没出来 → 再点一次")
        if page_title(doc) != home:            # 在别的子页 → 左侧导航重置回首页
            nd = nav_reset(win, keyword=keyword)
            if nd is not None:
                doc = nd
            # ⚠ 2026-10-26 修复：原来「重置不到综合页 且 重搜失败」就直接 `continue`
            #   放弃本轮 —— 但实测（微信 4.x）左侧导航在 UIA 里是 0×0、nav_reset 必失败，
            #   于是每轮都在这里提前退出，标签行根本没被点过。
            #   现在：重置失败也**继续往下点标签行**，从任意子页（划线/账号/表情）
            #   直接点子栏同样能切到「文章」（实测映射：1=综合 2=账号 3=文章 5=视频）。
            if page_title(doc) != home and not search_page(doc, keyword):
                log.info("  不在综合页且重搜没成功 → 直接在标签行里找「文章」")
            time.sleep(0.8)
        # 右侧「视频号」面板开着时结果页会被挤窄 → 先关掉再扫
        # ⚠ 2026-10-08：ESC 关不掉这条面板 → 改走 close_video_pane（标签「关闭」）
        if video_pane(win) is not None:
            close_video_pane(win)
            time.sleep(0.8)
        order = []
        if cache is not None and cache.get(keyword) is not None:
            try:
                order.append(int(cache[keyword]))
            except Exception:
                pass
        chips = _wait_tab_row(win)
        order = _tab_order(len(chips), cache.get(keyword) if cache is not None else None,
                           limit=10)   # 跳过第 0 项「AI搜索」，见 _tab_order 注释
        for i in order:
            if i >= len(chips):
                continue
            fresh = _video_tab_chips(win)
            if i < len(fresh):
                chips = fresh
            before = page_title(doc) or ""
            _click_rect(chips[i])
            t = before
            end = time.time() + 2.5
            while time.time() < end:
                time.sleep(0.35)
                t = page_title(doc) or ""
                if t != before:
                    break
            if t == want:
                # ⚠ 2026-09-30 实测：标题会**先**变成「{kw} - 文章 - 搜一搜」，
                #   而列表内容还停在「综合」页（此时筛选行没有 最新/最热 按钮）→
                #   必须等**筛选行真的出现**才算进栏成功。
                if not _sorts_ready(6.0):
                    log.info("  文章栏标题到位但筛选行还没出来（第 %s 个）→ 再试", i)
                    break
                log.info("  文章栏：第 %s 个子栏（缓存已更新）", i)
                if cache is not None:
                    cache[keyword] = i
                    if cache_path:
                        try:
                            import json
                            cache_path.parent.mkdir(parents=True, exist_ok=True)
                            cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=1),
                                                  encoding="utf-8")
                        except Exception as e:
                            log.debug("写文章栏缓存失败: %s", e)
                return True, doc
            if t == home:
                log.debug("  文章栏：第 %s 个是「综合」", i)
            elif t.endswith(SEARCH_SUFFIX):
                log.debug("  文章栏：第 %s 个是「%s」，继续", i, t[:26])
    return False, doc


# ── 视频号详情（右侧「视频号」面板）2026-09-19 新增 ──────────────
# 用户口径（2026-09-19 08:36 / 08:43）：「微信不要拿视频卡了，点进去后打开评论，
# 筛选逻辑跟小红的评论筛选逻辑一样。公众号和视频号都是，看评论为主；
# 文章如果是中性或者是正常财经新闻就不用推送。」「不用点击视频号这一栗，
# 直接搜一搜搜索关键词后，可以看到视频」（=不用「视频」子栗，综合页里就有视频卡）。
#
# 实测结构（2026-09-19）：点开综合页里的**视频卡** → 同窗口右侧多出一个
# DocumentControl「视频号」（宽度约 400~1500，结果页被挤到左侧）→ 面板底部有
# 「喜欢，N / <数字> / 点赞，N / 评论，N」四个 ButtonControl（op-item），
# 点「评论，N」→ 面板变成评论列表：
#     `评论` + 总数（表头）
#     `都在搜: …`（搜索建议）
#     昵称(x≈+408) 地区(x≈+470) 时间(x≈+504)   ← 同一行 3 个 TextControl
#     评论正文（下一行，x≈+408）
#     赞数 + `回复`
# 另：**每读完一条视频就 `close_video_pane()` 把面板关掉**（2026-10-08 修正：新版微信下
# 「点下一张卡自动切换」不成立，会堆 WeChatAppEx 视图 → 微信卡退）；关键词循环结束用 nav_reset 回首页。
# ⚠ 面板里也有一堆 `pane_head()` 推荐视频（往下滚能看到），从「评论」表头以后开始解析。
VIDEO_PANE_TITLE = "视频号"
# 视频号评论行的时间文本。2026-10-10 补：旧评论显示的是**绝对日期**（`2025年12月5日` /
# `2025-12-05`），原正则只认相对时间 → 整条评论都识别不出（parsed=0），当月热榜/旧视频
# 全被判成「无评论」。与文章留言用的 `_COMMENT_TIME_ONLY` 对齐。
_CMT_TIME_RE = re.compile(
    r"^(刚刚|今天|昨天|前天|\d+\s*(分钟|小时|天|周|月|年)前|"
    r"\d+月\d+日|\d{4}年\d{1,2}月\d{1,2}日|\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|"
    r"\d{1,2}:\d{2})$")


def video_pane(win):
    """当前窗口里的右侧「视频号」面板（没打开返回 None）。"""
    for d in all_documents(win):
        if (page_title(d) or "") == VIDEO_PANE_TITLE:
            return d
    return None


def _pane_rows(pane):
    """面板里的文本 → 按 y 聚成行：[(y, [(x, right, bottom, name), …]), …]。"""
    items = []
    for c, _ in walk(pane, 32):
        try:
            if c.ControlTypeName not in ("TextControl", "HyperlinkControl"):
                continue
            nm = (c.Name or "").strip()
            if not nm:
                continue
            r = c.BoundingRectangle
            if r.width() <= 0 or r.height() <= 0:
                continue
            items.append((r.top, r.left, r.right, r.bottom, nm))
        except Exception:
            continue
    items.sort()
    rows = []
    for t, l, rr, b, nm in items:
        hit = None
        for row in rows:
            if abs(row[0] - t) <= 6:
                hit = row
                break
        if hit is None:
            rows.append((t, [(l, rr, b, nm)]))
        else:
            hit[1].append((l, rr, b, nm))
    rows.sort(key=lambda r: r[0])
    return rows


_CMT_NUM_RE = re.compile(r"^评论[，,：:]?\s*(\d+(?:\.\d+)?)\s*(万|w|W)?$")


def _cmt_num_from(m) -> int:
    v = float(m.group(1))
    if m.group(2):
        v *= 10000
    return int(round(v))


def _cmt_candidates(pane):
    """面板里所有带数字的 `评论，N` 控件 → [(top, value), …]（按 y 从小到大）。"""
    out = []
    for c, _ in walk(pane, 32):
        try:
            nm = (c.Name or "").strip()
        except Exception:
            continue
        m = _CMT_NUM_RE.match(nm)
        if not m:
            continue
        try:
            r = c.BoundingRectangle
        except Exception:
            continue
        if r.width() <= 0:
            continue
        out.append((r.top, _cmt_num_from(m)))
    out.sort()
    return out


def _cmt_header_total(pane) -> int:
    """评论态表头：`评论` 旁边那个纯数字（实测：`评论`@y96 + `55`@y97，就在右边 ~36px）。

    2026-09-24 实测发现：**点开评论后**操作栏不在树里，但表头一直是
    `评论` + 紧跟右边的数字两条 TextControl → 这是评论态下唯一能拿到的「总数」。
    """
    heads, nums = [], []
    for c, _ in walk(pane, 32):
        try:
            if c.ControlTypeName != "TextControl":
                continue
            nm = (c.Name or "").strip()
            if not nm:
                continue
            r = c.BoundingRectangle
            if r.width() <= 0:
                continue
        except Exception:
            continue
        if nm == "评论":
            heads.append((r.top, r.left))
        elif re.match(r"^\d+(?:\.\d+)?\s*万?$", nm):
            nums.append((r.top, r.left, nm))
    for t, l in heads:
        best = None
        for t2, l2, nm2 in nums:
            if abs(t2 - t) > 12 or not (l < l2 <= l + 90):
                continue
            if best is None or l2 < best[0]:
                best = (l2, int(float(nm2.replace("万", "")) * (10000 if "万" in nm2 else 1)))
        if best:
            return best[1]
    return 0


def video_comment_total(pane) -> int:
    """**当前视频**的评论总数；读不到返回 0。

    两个来源（按顺序）：
      ① 详情态：底部操作栏 `评论，N`（取最上面那条 = 当前视频；推荐视频的在视口下方）
      ② 评论态：表头 `评论` 旁边那个数字（`_cmt_header_total`）
    ⚠ 详情态的 `max()` 是错的（2026-09-24 用户报障「实际评论数量与通报数量不准确，明明
      几十条，通报说只有 4 条和 6 条」）：面板里**推荐视频**也带自己的操作栏（实测 `评论，7868`，
      y≈1911）→ 原 `max()` 会把它当成当前视频的（一个 55 条评论的视频被读成 7868）。
    """
    cands = _cmt_candidates(pane)
    if cands:
        try:
            pr = _rect_of(pane)
        except Exception:
            pr = None
        if pr:
            for top, val in cands:
                if pr[1] - 20 <= top <= pr[3] + 60:     # 在面板可视区里的那条 = 当前视频
                    return val
            # 2026-10-10 修：面板里找不到当前视频的操作栏时，**不要回退到面板外（下方推荐视频）的计数**——
            #   实测会把推荐视频/常驻元素的「评论，N」（如 **42000 / 28000**）当成本视频的（用户报「评论总量读错」）。
            #   宁返回 0（未知），也不报错数。
            return 0
        return cands[0][1]
    return _cmt_header_total(pane)


def _pane_comment_mode(pane) -> bool:
    """面板是不是停在评论列表（有 `评论` 表头 或 `都在搜:` 行）。"""
    for c, _ in walk(pane, 32):
        try:
            nm = (c.Name or "").strip()
        except Exception:
            continue
        if nm == "评论" or nm.startswith("都在搜"):
            return True
    return False


def video_comments(pane) -> List[Dict]:
    """读「视频号」面板评论区的评论（[{user, region, time_text, text, ts, rect}]）。

    ⚠ 调用前必须先点「评论，N」（`open_video_detail` 已做了）。
    `rect` = 「昵称/地区/时间 + 正文」那一块的屏幕坐标（供红框截图）。
    """
    rows = _pane_rows(pane)
    start = 0
    for i, (_y, cells) in enumerate(rows):
        if any(nm.startswith("都在搜") for _l, _r, _b, nm in cells):
            start = i + 1
    out, cur = [], None
    first_block = True     # 「都在搜」后第一个「带作者徽标」的块＝视频头部（作者+标题/描述），不是评论
    for y, cells in rows[start:]:
        cells = sorted(cells)
        tcell = None
        for l, _r, _b, nm in cells:
            if _CMT_TIME_RE.match(nm):
                tcell = (l, nm)
                break
        if tcell is not None:                      # 新的一条评论（昵称 + [作者] + 地区 + 时间）
            if cur:
                out.append(cur)
            lefts = [c for c in cells if c[3] != tcell[1] and c[0] < tcell[0] - 2]
            names = [c[3] for c in lefts]
            # `作者` 是徽标：**作者自己发的评论也带**（2026-10-10 前把它当「地区」→ region=='作者'
            # → 整条丢掉 = 漏报）。这里把徽标从「地区」位挪开，保留真实地区。
            is_author = len(names) >= 2 and names[1] == "作者"
            if is_author:
                user = names[0]
                region = names[2] if len(names) > 2 else ""
            else:
                user = names[0] if names else ""
                region = names[1] if len(names) > 1 else ""
            if "发表评论" in region:      # 输入框占位文字混在同行时不要它
                region = ""
            # 视频头部块 = 「都在搜」之后第一个带作者徽标的块（`星核科技｜作者｜16小时前｜<视频描述>`）
            #   → 不是评论，跳过。⭐ 只跳【第一个】：作者本人的评论（置顶/回复）也带作者徽标，不能一起丢。
            if is_author and first_block:
                first_block = False
                cur = None
                continue
            first_block = False
            xs = [c[0] for c in cells]
            rs = [c[1] for c in cells]
            cur = {"user": user[:24], "region": region[:10], "time_text": tcell[1],
                   "text": "", "ts": card_ts({"time_text": tcell[1]}),
                   "rect": (min(xs) - 6, y - 8, max(rs) + 8, y + 60), "_x": tcell[0],
                   "_y": y}
            continue
        if cur is None:
            continue
        body = [c for c in cells if c[0] < cur["_x"] - 20 and c[3] not in ("回复",)
                and not re.match(r"^\d+$", c[3])]
        txt = " ".join(c[3] for c in body).strip()
        # 评论输入框占位文字（`Vicky 发表评论：`）会混进正文 → 截掉
        txt = re.sub(r"\s*[^\s，。！？]{0,20}发表评论：.*$", "", txt).strip()
        if txt:
            cur["text"] = (cur["text"] + " " + txt).strip()[:300]
            r = cur["rect"]
            cur["rect"] = (r[0], r[1], max(r[2], max(c[1] for c in body) + 8),
                            max(r[3], max(c[2] for c in body) + 6))
    if cur:
        out.append(cur)
    return [c for c in out if len(c["text"]) >= 2]


def read_video_comments(pane, tries: int = 3) -> List[Dict]:
    """读「视频号」面板评论（带重试）。

    2026-09-23 修：实测出现过「`评论，N` 明明点了（面板已在评论模式），但评论列表还没渲染
    出来」的情况（线上日志里的 `评论=0条(共182)`）→ 把「有几百条评论的视频」当成「没评论」
    而漏报。现在：解析 0 条时**再点一次「评论」+ 多等一会**再重读。

    ⚠ **不要用滚轮强刷**（2026-09-23 实测）：在面板里下滚会让面板切到别的视频，
      拿回来的评论属于另一条视频（会误报），宁可不报。
    """
    def _poll(seconds: float) -> List[Dict]:
        """轮询等待评论列表渲染（最多 seconds 秒），拿到就立即返回。"""
        end = time.time() + seconds
        r: List[Dict] = []
        while time.time() < end:
            r = video_comments(pane)
            if r:
                return r
            time.sleep(0.6)
        return r

    cms: List[Dict] = _poll(2.0)
    for _ in range(max(1, tries)):
        if cms:
            return cms
        tot = video_comment_total(pane)
        in_cmt = _pane_comment_mode(pane)
        if in_cmt and not tot:
            break                      # 评论态、总数也是 0 → 真没评论
        # 2026-10-10：**已在评论态就别再点**（实测再点会把面板切回详情态 → 反而读不到）；
        #   只有「没进评论态」才点开。点/等都能容忍异步渲染。
        if not in_cmt:
            click_video_comment_tab(pane, tries=1)
        cms = _poll(4.0 if in_cmt else 3.0)
    if not cms:
        # 2026-10-27：区分「真的没评论」和「面板压根没打开」——原来两种情况都打同一句
        # 「共 0 条」，日志里看不出是漏报还是真空。评论态进不去 = 无法确认 → 打 WARNING。
        if not _pane_comment_mode(pane):
            log.warning("  ⚠ 视频评论面板没打开（总数也读不到）→ 这条可能漏报，按「无评论」处理")
        else:
            log.info("  视频评论一条都没解析出来（共 %s 条）→ 本轮按“无评论”处理",
                     video_comment_total(pane))
    return cms




def click_video_comment_tab(pane, tries: int = 3, want_total: bool = False):
    """悬停视频操作区（让按钮展开）→ 点「评论，N」。

    `want_total=True` 时返回 `(ok, total)`：total = **点之前**读到的当前视频评论总数
    （`video_comment_total()`；点开评论后面板变两栏就读不到了 → 必须趁早读）。
    """
    pr = _rect_of(pane)
    for _ in range(max(1, tries)):
        auto.SetCursorPos(pr[2] - 60, pr[3] - 110)
        time.sleep(0.45)
        tot = video_comment_total(pane)
        btn = None
        for c, _ in walk(pane, 32):
            try:
                if c.ControlTypeName != "ButtonControl":
                    continue
                nm = (c.Name or "").strip()
                if not nm.startswith("评论"):
                    continue
                r = c.BoundingRectangle
                if r.width() <= 0:
                    continue
                if btn is None or r.top < btn[0]:
                    btn = (r.top, c)
            except Exception:
                continue
        if btn is not None:
            r = btn[1].BoundingRectangle
            cx, cy = (r.left + r.right) // 2, (r.top + r.bottom) // 2
            auto.SetCursorPos(cx, cy)
            time.sleep(0.3)
            auto.Click(cx, cy)
            # 轮询是否进入了评论态（最多 ~5s）——别死等固定 2.2s，也别立刻再点（会切回详情态）
            end = time.time() + 5.0
            while time.time() < end:
                if _pane_comment_mode(pane):
                    break
                time.sleep(0.4)
            ok = _pane_comment_mode(pane)
            return (ok, tot) if want_total else ok
        time.sleep(0.6)
    return (False, 0) if want_total else False


# ── 复制链接（2026-09-22 用户口径）────────────────────────────
# 用户：「微信推送视频号和公众号没有地址，我来告诉你怎么获取地址：公众号点击上面三个点后
# 里面有复制链接的选项。视频号则是鼠标移动到下方分享键会弹出复制链接按钮」
# 实测（tmp/_wx_url_probe3/4/11/12，微信 4.x）：
#   · 公众号文章页：标签条右侧 `更多`（ButtonControl + AppMenuButton，矩形右边缘≈doc 右边缘）
#     → 弹 `MenuControl`，项 `MenuItemControl(FlueMenuItemView)`：刷新/复制链接/调整文字大小/
#     全文翻译/听全文/查找/打印/投诉/转发…/分享到朋友圈/收藏/浮窗/用默认浏览器打开/浏览记录/
#     下载内容 → 点「复制链接」→ 剪贴板 = https://mp.weixin.qq.com/s/xxxx
#   · 视频号面板：底部操作栏 `bottom-area flow-bottom-area-theme` 里 4 个 `op-item`
#     按钮 = `喜欢，N` / `N`（分享，无名、Name 只是数字）/ `点赞，N` / `评论，N`
#     → **悬停**第 2 个（分享）→ 弹 `ctl-popover`：转发给朋友 / 分享到朋友圈 / 收藏 /
#     复制链接 → 点「复制链接」→ 剪贴板 = https://weixin.qq.com/sph/xxxx
#     ⚠ 必须在**点开评论之前**取（点开评论后面板变两栏，操作栏不在可访问性树里）。
CLIP_SENTINEL = "__WX_CLIP_SENTINEL__"


def _clip_get() -> str:
    try:
        return (auto.GetClipboardText() or "").strip()
    except Exception as e:
        log.debug("读剪贴板失败: %s", e)
        return ""


def _clip_reset(tag: str = CLIP_SENTINEL) -> None:
    try:
        auto.SetClipboardText(tag)
    except Exception as e:
        log.debug("写剪贴板失败: %s", e)


def _named_ctl(root, name: str, types=("MenuItemControl", "ButtonControl",
                                      "GroupControl", "TextControl")):
    """root 子树里第一个 Name == name 的可见控件 → (rect, ctrl)；没有返回 None。"""
    best = None
    for c, _ in walk(root, 32):
        try:
            if c.ControlTypeName not in types:
                continue
            if (c.Name or "").strip() != name:
                continue
            r = c.BoundingRectangle
        except Exception:
            continue
        if r.width() <= 0 or r.height() <= 0:
            continue
        rect = (r.left, r.top, r.right, r.bottom)
        if best is None or rect[1] < best[0][1]:
            best = (rect, c)
    return best


def _click_pt(rect) -> None:
    cx, cy = (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2
    auto.SetCursorPos(cx, cy)
    time.sleep(0.3)
    auto.Click(cx, cy)


def _article_more_btn(win, doc):
    """文章 tab 右上角的「更多」（AppMenuButton）。

    2026-09-28 重写：原实现靠「右边缘 ≈ doc 右边缘 + 绝对 top ≤ 120」定位，只要
    微信窗口挪个位置 / 改个宽度就全废（09-24 10:26 微信重启登录后从 12:16 起公众号
    链接 100% 取不到，日志刷了 1000+ 条「找不到文章页的「更多」按钮」）。
    现在改成两条不依赖窗口位置/宽度的规则：
      ① 只认窗口**顶部那条带**里的 AppMenuButton「更多」（用**窗口相对** top）；
      ② 取里面**最靠右**的那个 —— 它永远是当前激活标签页自己的「更多」
         （紧挨着该标签的「关闭」，实测文章标签：更多≈x1391 / 关闭≈x1425）。
    只读不动鼠标；找不到返回 None。
    """
    wr = _rect_of(win)
    best = None
    cands = []
    for c, _ in walk(win, 30):
        try:
            if c.ControlTypeName != "ButtonControl":
                continue
            if (c.Name or "").strip() != "更多":
                continue
            if (c.ClassName or "") != "AppMenuButton":
                continue
            r = c.BoundingRectangle
        except Exception:
            continue
        if r.width() <= 0:
            continue
        rel_top = r.top - wr[1]
        cands.append((rel_top, (r.left, r.top, r.right, r.bottom)))
        if rel_top < 0 or rel_top > 120:
            continue
        if best is None or r.right > best[0]:
            best = (r.right, (r.left, r.top, r.right, r.bottom))
    if not cands:
        log.info("  [探测] 窗口里没有任何 AppMenuButton「更多」")
    else:
        log.info("  [探测] AppMenuButton「更多」候选: %s | 选中=%s",
                 [f"rel{rt}:{rc}" for rt, rc in cands], best and best[1])
    return best[1] if best else None


def article_link(win, doc, tries: int = 2) -> str:
    """公众号文章页：右上「更多」→「复制链接」→ 读剪贴板。失败返回 ""。"""
    n_tries = max(1, tries)
    for i in range(n_tries):
        rr = _article_more_btn(win, doc)
        if rr is None:
            if i + 1 < n_tries:
                time.sleep(0.8)      # 标签条/工具栏可能还没渲染完 → 等一下再找一次
                continue
            log.info("  找不到文章页的「更多」按钮 → 取不到链接")
            return ""
        try:
            _click_pt(rr)
        except Exception as e:
            log.debug("点「更多」失败: %s", e)
            return ""
        item, end = None, time.time() + 3.5
        while time.time() < end:
            item = _named_ctl(win, "复制链接", types=("MenuItemControl",))
            if item is not None:
                break
            time.sleep(0.35)
        if item is None:
            try:
                auto.SendKeys("{Esc}")
            except Exception:
                pass
            time.sleep(0.5)
            continue
        _clip_reset()
        try:
            _click_pt(item[0])
        except Exception as e:
            log.debug("点「复制链接」失败: %s", e)
            continue
        time.sleep(1.0)
        url = _clip_get()
        if url.startswith("http"):
            return url
        log.info("  点了复制链接但剪贴板不是链接（%r）", url[:40])
    return ""


def video_share_btn(pane):
    """视频号操作栏里的「分享」键：`op-item` 里去掉 喜欢/点赞/评论，取看得见的第一个。"""
    pr = _rect_of(pane)
    cands = []
    for c, _ in walk(pane, 34):
        try:
            if c.ControlTypeName != "ButtonControl" or "op-item" not in (c.ClassName or ""):
                continue
            nm = (c.Name or "").strip()
            r = c.BoundingRectangle
        except Exception:
            continue
        if r.width() <= 0 or not (pr[1] <= r.top <= pr[3]):
            continue
        if nm.startswith(("喜欢", "点赞", "评论")):
            continue
        cands.append((r.left, (r.left, r.top, r.right, r.bottom)))
    cands.sort()
    return cands[0][1] if cands else None


def video_link(pane, tries: int = 2) -> str:
    """视频号面板：悬停「分享」→ 弹层里点「复制链接」→ 读剪贴板。失败返回 ""。"""
    for _ in range(max(1, tries)):
        rr = video_share_btn(pane)
        if rr is None:
            log.info("  找不到视频号「分享」键 → 取不到链接")
            return ""
        cx, cy = (rr[0] + rr[2]) // 2, (rr[1] + rr[3]) // 2
        try:
            auto.SetCursorPos(cx, cy)
        except Exception:
            return ""
        item, end = None, time.time() + 3.0
        while time.time() < end:
            item = _named_ctl(pane, "复制链接", types=("TextControl", "GroupControl"))
            if item is not None:
                break
            time.sleep(0.4)
        if item is None:
            continue
        _clip_reset()
        try:
            _click_pt(item[0])
        except Exception as e:
            log.debug("点「复制链接」失败: %s", e)
            continue
        time.sleep(1.0)
        url = _clip_get()
        if url.startswith("http"):
            return url
        log.info("  点了复制链接但剪贴板不是链接（%r）", url[:40])
    return ""


def _links_on() -> bool:
    return (cfg is None) or cfg.get_int("WX_READ_LINKS", 1) == 1


def open_video_detail(win, doc, card, wait: float = 8.0, want_link: bool = False) -> tuple:
    """点开视频卡 → 等右侧「视频号」面板 →（可选）取分享链接 → 点「评论，N」。

    返回 (pane, ok, link, comment_total)。
    `comment_total` = **点开评论之前**从操作栏读到的当前视频评论总数（读不到为 0）。
    （2026-09-24：通报里的【评论总量】以前在点开评论后读 → 那时操作栏已不在可访问性树里，
     只能退化成「本轮渲染出来的评论条数」（实测一个 55 条评论的视频被写成 4 条）
     → 现在改成点之前读，并排除面板里推荐视频的操作栏。）

    ⚠ 2026-10-08 用户报障：**读完一条视频必须把面板关掉**（见 `close_video_pane`）——
    原来以为「再点另一张卡面板会自动切换」所以不关，实测新版微信下每开一条就多留一个
    WeChatAppEx 网络视图，一路点下去会把进程/窗口堆爆，微信变卡甚至卡退。
    ⚠ 分享链接必须在**点开评论之前**取（评论打开后面板变两栏，操作栏不在树里）。
    """
    rect = bring_into_view(win, doc, card)
    if not rect:
        return None, False, "", 0
    cx, cy = (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2
    auto.SetCursorPos(cx, cy)
    time.sleep(0.3)
    auto.Click(cx, cy)
    end, pane = time.time() + wait, None
    while time.time() < end:
        pane = video_pane(win)
        if pane is not None:
            break
        time.sleep(0.5)
    if pane is None:
        return None, False, "", 0
    time.sleep(1.6)
    link = ""
    if want_link and _links_on():
        try:
            link = video_link(pane)
            log.info("  视频链接：%s", link or "(没取到)")
        except Exception as e:
            log.warning("  取视频链接失败: %s", e)
    # 评论总数：**必须在点开评论之前**读（点开后操作栏不在可访问性树里）
    # ⚠ 刚打开的面板里操作栏可能要等一会儿才渲染（实测：同一窗口里第 2 张卡起就立刻有
    #   `评论，N`，第 1 张卡常常读不到）→ 最多等 ~4s，中途把光标移到操作栏位置促它渲染。
    total = 0
    for i in range(8):
        total = video_comment_total(pane)
        if _cmt_candidates(pane):
            break
        if i == 3:
            try:
                pr = _rect_of(pane)
                auto.SetCursorPos(pr[2] - 60, pr[3] - 110)
            except Exception:
                pass
        time.sleep(0.5)
    ok_c, tot2 = click_video_comment_tab(pane, want_total=True)
    total = total or tot2
    if not _pane_comment_mode(pane):          # 没点开评论 → 再给一点渲染时间再判定
        for _ in range(3):
            if _pane_comment_mode(pane):
                break
            time.sleep(0.4)
    if not _pane_comment_mode(pane):          # 仍没点开 → 再点一次
        log.info("  视频评论没打开 → 再点一次")
        _ok2, total2 = click_video_comment_tab(pane, tries=2, want_total=True)
        total = total or total2
    if total:
        log.info("  当前视频评论总数（操作栏）：%s", total)
    return pane, True, link, total


def shot_video_comment_evidence(pane, targets, out_path, win=None) -> Optional[str]:
    """把判为负面的视频评论框成证据图（截右侧「视频号」面板 + 红框）。"""
    bounds = window_rect_win32(win) if win is not None else None
    vis = _clip_rect(_rect_of(pane), bounds) or _rect_of(pane)
    img_path = shot_rect(vis, out_path, bounds=bounds)
    if not img_path:
        return None
    rows = [t.get("rect") for t in (targets or []) if t.get("rect")]
    if not rows:
        return img_path
    try:
        from PIL import Image, ImageDraw
        im = Image.open(img_path).convert("RGB")
        dr = ImageDraw.Draw(im)
        W, H = im.size
        for r in rows:
            x1, y1 = max(0, r[0] - vis[0] - 6), max(0, r[1] - vis[1] - 8)
            x2, y2 = min(W - 1, r[2] - vis[0] + 6), min(H - 1, r[3] - vis[1] + 8)
            if x2 - x1 < 30 or y2 - y1 < 12 or y1 > H - 20 or x1 > W - 40:
                continue
            for i in range(4):
                dr.rectangle([x1 - i, y1 - i, x2 + i, y2 + i], outline=(255, 0, 0))
        im.save(img_path, quality=88)
    except Exception as e:
        log.warning("  视频评论证据图红框失败: %s", e)
    return img_path


def close_video_pane(win, tries: int = 2) -> bool:
    """关掉右侧「视频号」面板（释放它占用的 WeChatAppEx 网络视图/窗口）。

    ⚠ 2026-10-08 用户报障：点开视频号后不关，一路点下一个 → 进程/窗口越积越多，
      微信变卡甚至卡退。原以为「点下一张卡面板会自动切成那条」不成立（新版微信会新开视图）。
    ⚠ 2026-10-08 实测：**ESC 关不掉这条面板**（每轮都「ESC 关不掉」，面板仍在）；
      真正有效的是 `close_tab`（点标签上的「关闭」按钮，`close_all_extra` 就是靠它，实测能关）。
    """
    had = False
    for _ in range(max(1, tries)):
        pane = video_pane(win)
        if pane is None:
            if had:
                log.info("  视频号面板已关闭")
            return True
        had = True
        try:
            close_tab(win, pane)
        except Exception as e:
            log.debug("close_tab 关视频号面板失败: %s", e)
        if video_pane(win) is None:
            log.info("  视频号面板已关闭")
            return True
        try:
            auto.SendKeys("{ESC}")
        except Exception:
            pass
        time.sleep(1.0)
    ok = video_pane(win) is None
    if not ok:
        log.warning("  视频号面板关不掉（仍开着）")
    return ok


def _phys_click(ctrl) -> bool:
    """物理点击（移动光标 + 真点击）。

    实测（2026-09-18）：某些页面状态下 `ctrl.Click(simulateMove=False)` **不生效**，
    只有物理点击才管用（左侧导航收起时尤其明显）。
    """
    try:
        r = _rect_of(ctrl)
        cx, cy = (r[0] + r[2]) // 2, (r[1] + r[3]) // 2
        auto.SetCursorPos(cx, cy)
        time.sleep(0.25)
        auto.Click(cx, cy)
        return True
    except Exception as e:
        log.debug("物理点击失败: %s", e)
        return False


def _nav_btn(win, name: str):
    """左侧导航里的按钮（取最靠左的那个，避开内容区同名控件）。"""
    best = None
    for c, _ in walk(win, 25):
        try:
            if c.ControlTypeName != "ButtonControl" or (c.Name or "").strip() != name:
                continue
            r = c.BoundingRectangle
            if r.width() > 0 and r.left < 1246:
                if best is None or r.left < best[0]:
                    best = (r.left, c)
        except Exception:
            continue
    return best[1] if best else None


def _wait_search_doc(win, timeout: float = 12.0):
    end = time.time() + timeout
    while time.time() < end:
        for d in all_documents(win):
            t = page_title(d)
            if t == SEARCH_SUFFIX.strip(" - ") or (t.endswith(SEARCH_SUFFIX) and not _in_sub_tab(t)):
                return d
        time.sleep(0.5)
    return None


def _research_keyword(win, keyword: str) -> bool:
    """用页面顶部的搜索框把关键词**重搜一遍** → 回到「{kw} - 搜一搜」综合页。

    2026-10-27 新增。为什么需要它：某些子页（实测「账号 / 贴图 / 听一听 / 表情」）
    的一级标签行**点不动**（点了标题不变），靠点 chip 复位不可靠；而搜索框一直可用
    （实测 `EditControl` 可写、右侧有「搜索」按钮）。复位一次 ~5 秒，比盲点 12 个 chip 稳得多。
    """
    doc = None
    for d in all_documents(win):
        if (page_title(d) or "").endswith(SEARCH_SUFFIX):
            doc = d
            break
    if doc is None:
        return False
    edit = _search_edit(doc)
    if edit is None:
        log.warning("找不到搜索输入框")
        return False
    try:
        r = edit.BoundingRectangle
        if r.width() > 0:
            _click_rect((r.left, r.top, r.right, r.bottom))
            time.sleep(0.5)
        _clear_edit(edit)
        time.sleep(0.3)
        # 写值 → **读回校验**（2026-10-27：ValuePattern 不支持时 SetValue 会静默失败，
        # 之前就直接点「搜索」，结果拿旧关键词搜了一遍，页面反而跑偏）
        got = ""
        try:
            edit.GetValuePattern().SetValue(keyword)
        except Exception:
            pass
        try:
            got = (edit.GetValuePattern().Value or "").strip()
        except Exception:
            got = ""
        if got != keyword:
            # 退路：点进输入框 → 全选 → 直接打字
            try:
                r2 = edit.BoundingRectangle
                _click_rect((r2.left, r2.top, r2.right, r2.bottom))
                time.sleep(0.3)
                edit.SetFocus()
                time.sleep(0.2)
                auto.SendKeys("{Ctrl}a")
                time.sleep(0.15)
                auto.SendKeys(keyword)
                time.sleep(0.4)
                got = (edit.GetValuePattern().Value or "").strip()
            except Exception:
                got = ""
        if got != keyword:
            log.warning("  搜索框写不进「%s」（读回 %r）→ 放弃重搜，避免用旧词搜索跑偏", keyword, got)
            return False
        time.sleep(0.4)
        # 点「搜索」按钮（比回车稳；回车在部分页面会被输入法/焦点吃掉）
        clicked = False
        for c, _ in walk(doc, 25):
            try:
                if c.ControlTypeName == "ButtonControl" and (c.Name or "").strip() == "搜索":
                    rr = c.BoundingRectangle
                    if rr.width() > 0 and rr.height() > 0:
                        _click_rect((rr.left, rr.top, rr.right, rr.bottom))
                        clicked = True
                        break
            except Exception:
                continue
        if not clicked:
            auto.SendKeys("{Enter}")
    except Exception as e:
        log.warning("重搜「%s」失败: %s", keyword, e)
        return False
    ok = _wait_title(doc, f"{keyword}{SEARCH_SUFFIX}", timeout=15)
    if ok:
        log.info("  用搜索框重搜「%s」→ 回综合结果页", keyword)
    else:
        log.warning("  用搜索框重搜「%s」后页面仍是：%s", keyword, page_title(doc))
    return ok


def _click_nav_shouyishou(win) -> bool:
    """点左侧「发现」面板里的「搜一搜」入口，把页面拉回干净的搜一搜首页。

    2026-10-27 用户标定（悬停读数）：**最大化窗口下「搜一搜」在 (207, 198)**，
    点一下立刻回到「搜一搜」首页、无障碍树同时恢复（实测 Document 0 → 1）。
    之前左侧导航在 UIA 里始终是 0×0 的 Label，按名字点不到；按这个坐标点是最可靠的一条。

    坐标可用 settings.env 的 `WX_NAV_SS_POS=x,y` 覆盖；**换窗口尺寸/分辨率后要重新标定**
    （标定方法：把鼠标悬停在「搜一搜」上，运行 tools\\calib_nav.py 读坐标）。
    """
    pos = (207, 198)
    if cfg is not None:
        raw = (cfg.get("WX_NAV_SS_POS", "") or "").strip()
        if "," in raw:
            try:
                x, y = [int(v.strip()) for v in raw.split(",", 1)]
                pos = (x, y)
            except Exception:
                pass
    # ⚠ 2026-10-27 实测「搜一搜」这个入口是 **toggle**：
    #   · 页面不存在 → 点一下 = 打开干净的「搜一搜」首页；
    #   · 页面已在（任何状态）→ 点一下 = **关掉**（Document 1 → 0），再点一下 = 新开首页。
    #   所以：首页别动；子页（听一听/贴图/账号…）「点两次」关掉再重建，正好回到干净首页。
    need_toggle = False
    try:
        d0 = document(win, timeout=2.0, want=SEARCH_SUFFIX.strip(" -"))
        if d0 is not None:
            t0 = page_title(d0) or ""
            if not _in_sub_tab(t0):
                log.info("  页面是干净首页（%s）→ 不动", t0)
                return True
            log.info("  页面卡在子页「%s」→ 关掉重开一个干净的", t0)
            need_toggle = True
    except Exception:
        pass
    try:
        # ① 先点最左侧「发现」图标，确保面板是展开的（收起时 (207,198) 会落到空处）
        fx = (17, 143)
        if cfg is not None:
            raw2 = (cfg.get("WX_NAV_FX_POS", "") or "").strip()
            if "," in raw2:
                try:
                    fx = tuple(int(v.strip()) for v in raw2.split(",", 1))
                except Exception:
                    pass
        _click_rect((fx[0] - 10, fx[1] - 10, fx[0] + 10, fx[1] + 10))
        time.sleep(1.2)
        # ② 再点「搜一搜」
        _click_rect((pos[0] - 12, pos[1] - 12, pos[0] + 12, pos[1] + 12))
        if need_toggle:
            time.sleep(1.8)          # 第一下是关掉，第二下才重建首页
            _click_rect((pos[0] - 12, pos[1] - 12, pos[0] + 12, pos[1] + 12))
        time.sleep(2.5)
        d = document(win, timeout=4.0, want=SEARCH_SUFFIX.strip(" -"))
        if d is not None:
            log.info("  点左侧「搜一搜」(%d,%d) → 已回到 %s", pos[0], pos[1], page_title(d))
            return True
        log.info("  点左侧「搜一搜」(%d,%d) 后没拿到页面", pos[0], pos[1])
    except Exception as e:
        log.warning("点左侧「搜一搜」失败: %s", e)
    return False


def nav_reset(win, timeout: float = 14.0, keyword: str = ""):
    """点左侧导航的「搜一搜」把搜一搜重置回默认页，返回新的 DocumentControl。

    用途：搜一搜进了子页（如「关键词 - 视频 - 搜一搜」）时**子页里没有后退按钮**，
    只能靠这个重置（实测：点完页面会重建，再搜关键词就回到默认综合结果页）。

    ⚠ 2026-09-18 实测两种新的卡法（窗口最大化 + 页面状态杂乱时）：
      · 点完「搜一搜」页面停在**「发现」页**（右侧空白）→ 后续 `all_documents()` 返回 []；
      · 左侧导航被**收起**时「搜一搜」根本不在树里（找不到按钮）。
    现口径：找不到按钮 → 先点「发现」展开二级导航；点完 12s 没等到页面 → 重试一次
    （并用物理点击兜底）。
    """
    for attempt in range(2):
        btn = _nav_btn(win, "搜一搜")
        if btn is None:
            fd = _nav_btn(win, "发现")
            if fd is None:
                log.warning("找不到左侧导航「发现」/「搜一搜」")
                # ⓪ 最可靠：按用户标定的坐标点左侧「搜一搜」（2026-10-27 实测有效）
                if _click_nav_shouyishou(win):
                    return document(win, timeout=3.0, want=SEARCH_SUFFIX.strip(" -"))
                # ① 搜索框重搜（实测不稳定，默认关闭）
                if (keyword and cfg is not None
                        and cfg.get_int("WX_RESEARCH_FALLBACK", 0) == 1
                        and _research_keyword(win, keyword)):
                    d = document(win, timeout=3.0, want=SEARCH_SUFFIX.strip(" -"))
                    if d is not None:
                        return d
                # ② 次选：点标签行
                d = _click_top_tab_home(win)
                if d is not None:
                    return d
                return None
            log.info("  左侧导航收起 → 先点「发现」再点「搜一搜」")
            try:
                fd.Click(simulateMove=False)
            except Exception:
                _phys_click(fd)
            time.sleep(1.8)
            btn = _nav_btn(win, "搜一搜")
            if btn is None:
                log.warning("点「发现」后仍找不到「搜一搜」")
                return None
        try:
            btn.Click(simulateMove=False)
        except Exception as e:
            log.warning("点左侧「搜一搜」失败: %s", e)
            _phys_click(btn)
        d = _wait_search_doc(win, timeout)
        if d is not None:
            log.info("  已重置搜一搜页（点左侧导航）")
            return d
        log.info("  点「搜一搜」后没等到页面 → 再试一次")
        time.sleep(1.0)
    return document(win, timeout=3.0, want=SEARCH_SUFFIX.strip(" -"))


def feed_container(doc, retries: int = 8):
    """结果页的 feed 容器。

    ⚠ 宽度 / 位置**随窗口大小变**：
      · 老口径（写死 `left>=1000` + 宽 250~620）在**非最大化**窗口（侧边栏占 0~1246）下能用；
      · 2026-09-18 用户把微信窗口**最大化**后全失效——实测结构变成
        `GroupControl(cls="search_result search_result_box_card_style") @(680,-1442) 658x3965`，
        而旧启发式只能回退到「最高的窄 GroupControl」，结果拿到的是一张**视频卡**
        （325x521）→ 解析出 1 张卡、整轮 0 候选。
    现口径：**优先按 class 认**（含 `search_result` 且不是 `search_result_block` 的、最高的那个），
    认不出再回退老几何启发式。
    """
    def _by_class():
        best, best_h = None, 0
        for ctrl, _ in walk(doc, 12):
            try:
                if ctrl.ControlTypeName != "GroupControl":
                    continue
                cls = ctrl.ClassName or ""
                h = ctrl.BoundingRectangle.height()
            except Exception:
                continue
            if "search_result" in cls and "search_result_block" not in cls and h > best_h:
                best, best_h = ctrl, h
        return best if best_h > 300 else None

    def _pick():
        c0 = _by_class()
        if c0 is not None:
            return c0
        cands = []
        for ctrl, _ in walk(doc, 12):
            try:
                if ctrl.ControlTypeName != "GroupControl":
                    continue
                r = ctrl.BoundingRectangle
            except Exception:
                continue
            w, h = r.width(), r.height()
            if 250 <= w <= 620 and h > 700 and r.left >= 1000:
                cands.append((w, -h, ctrl))
        if cands:
            cands.sort(key=lambda x: (x[0], x[1]))
            return cands[0][2]
        return None

    for _ in range(retries):
        c = _pick()
        if c is not None:
            return c
        time.sleep(0.8)
    # 兵底：feed 还没加载满时，取内容区里最高的那个 GroupControl
    best, best_h = _by_class(), 0
    if best is not None:
        return best
    for ctrl, _ in walk(doc, 12):
        try:
            if ctrl.ControlTypeName != "GroupControl":
                continue
            r = ctrl.BoundingRectangle
        except Exception:
            continue
        if 250 <= r.width() <= 620 and r.height() > best_h and r.left >= 1000:
            best, best_h = ctrl, r.height()
    return best


def scroll_feed(doc, times: int = 3, gap: float = 1.6) -> None:
    """在结果页里向下滚，触发懒加载。"""
    r = doc.BoundingRectangle
    cx, cy = (r.left + r.right) // 2, (r.top + r.bottom) // 2
    for _ in range(max(0, times)):
        auto.SetCursorPos(cx, cy)
        auto.WheelDown(wheelTimes=5, waitTime=0.15)
        time.sleep(gap)


def wait_loaded(doc, timeout: float = 20.0, min_h: int = 1200) -> None:
    """等「搜索中」消失 / feed 高度稳定下来。"""
    end = time.time() + timeout
    last, stable = -1, 0
    while time.time() < end:
        feed = feed_container(doc, retries=1)
        h = feed.BoundingRectangle.height() if feed else 0
        busy = False
        for ctrl, _ in walk(doc, 30):
            try:
                if ctrl.ControlTypeName == "TextControl" and (ctrl.Name or "").strip() in ("搜索中", "加载中"):
                    busy = True
                    break
            except Exception:
                break
        if not busy and h == last and h >= min_h:
            stable += 1
            if stable >= 2:
                return
        else:
            stable = 0
        last = h
        time.sleep(0.8)


# ── 卡片解析 ──────────────────────────────────────────────────
def _texts(ctrl) -> List[Dict]:
    """卡片内所有有名字的 Text / ListItem 文本，带坐标。"""
    out = []
    for c, _ in walk(ctrl, 20):
        t = c.ControlTypeName
        if t not in ("TextControl", "ListItemControl"):
            continue
        try:
            n = (c.Name or "").strip()
            if not n:
                continue
            r = c.BoundingRectangle
        except Exception:
            continue
        out.append({"name": n, "rect": r, "top": r.top, "left": r.left,
                    "depth": 0, "type": t})
    return out


def _rect_of(ctrl):
    try:
        r = ctrl.BoundingRectangle
        return (r.left, r.top, r.right, r.bottom)
    except Exception:
        return (0, 0, 0, 0)


def window_rect(win):
    """窗口矩形 (l, t, r, b)。uiautomation 的 Rect **不可迭代**，别用 tuple()。"""
    return _rect_of(win)


def window_rect_win32(win=None):
    """win32 `GetWindowRect` 取窗口矩形。

    ⚠ 2026-09-18：UIA 的 `BoundingRectangle` **偶尔会回旧坐标**（实测拿到过一个
    585x585 的假矩形，而窗口其实是最大化 1920x1040）→ 截图会被「超出窗口」拒掉。
    截图 / 点击的边界判断一律优先用这个。失败才回退到 UIA。
    """
    try:
        import ctypes
        from ctypes import wintypes
        hwnd = getattr(win, "NativeWindowHandle", None) if win is not None else None
        if hwnd:
            r = wintypes.RECT()
            if ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(r)):
                if r.right - r.left > 100 and r.bottom - r.top > 100:
                    return (int(r.left), int(r.top), int(r.right), int(r.bottom))
    except Exception as e:
        log.debug("GetWindowRect 失败: %s", e)
    return _rect_of(win) if win is not None else None


def _clip_rect(rect, bounds):
    """把 rect 裁到 bounds 里；裁完太小返回 None。"""
    try:
        l, t, r, b = [int(x) for x in rect]
        if bounds:
            bl, bt, br, bb = [int(x) for x in bounds]
            l, t, r, b = max(l, bl), max(t, bt), min(r, br), min(b, bb)
        if r - l < 40 or b - t < 40:
            return None
        return (l, t, r, b)
    except Exception:
        return None


def _parse_video(ctrl) -> Optional[Dict]:
    """视频号卡：名字形如 `01:24 1003 播放 描述… 作者 时间`。"""
    name = ctrl.Name or ""
    m = VIDEO_NAME_RE.match(name)
    if not m:
        return None
    duration, play_s, rest = m.group(1), m.group(2), m.group(3)
    l, t, r, b = _rect_of(ctrl)
    inner = _texts(ctrl)
    # 信息块 = 最后一个直接子 GroupControl（视频缩略图下面是描述，再下面是作者/时间）
    info = None
    try:
        for ch in ctrl.GetChildren():
            if ch.ControlTypeName == "GroupControl":
                info = ch
    except Exception:
        info = None
    info_texts = _texts(info) if info is not None else inner
    time_text, author = "", ""
    timed = [x for x in info_texts if TIME_RE.search(x["name"])]
    if timed:
        tt = max(timed, key=lambda x: x["top"])
        mm = TIME_RE.search(tt["name"])
        time_text = mm.group(0) if mm else ""
        row = [x for x in info_texts
               if abs(x["top"] - tt["top"]) <= 6 and x is not tt
               and not x["name"].isdigit() and not DURATION_RE.match(x["name"])
               and x["name"] != time_text]
        if row:
            author = min(row, key=lambda x: x["left"])["name"]
    play = int(play_s) if play_s else None
    if play is None:                       # 播放量没写进卡片名时，去缩略图区找纯数字文本
        for x in inner:
            if x["name"].isdigit() and x["top"] < b - 60:
                play = int(x["name"])
                break
    desc = re.sub(r"\s+", " ", rest).strip()
    for tail in (author, time_text):
        if tail and desc.endswith(tail):
            desc = desc[: -len(tail)].strip()
    title = desc.split("#")[0].strip() or desc
    return {"kind": "video", "ctrl": ctrl, "rect": (l, t, r, b),
            "title": title[:120], "desc": desc, "author": author,
            "time_text": time_text, "duration": duration, "play": play}


GRID_NAME_RE = re.compile(r"^(\d{1,2}:\d{2})\s+(\d+)?\s+(.*)$", re.S)


def _parse_video_grid(ctrl) -> Optional[Dict]:
    """搜一搜「视频」子栏里的卡：名字形如 `02:03 1104 标题… 作者 时间`

    ⚠ 与「综合」feed 里的视频号卡不同：这里名称里**没有「播放」二字**（`VIDEO_NAME_RE` 匹配不到）。
    """
    name = ctrl.Name or ""
    m = GRID_NAME_RE.match(name)
    if not m:
        return None
    duration, play_s, rest = m.group(1), m.group(2), m.group(3)
    l, t, r, b = _rect_of(ctrl)
    info = None
    try:
        for ch in ctrl.GetChildren():
            if ch.ControlTypeName == "GroupControl":
                info = ch
    except Exception:
        info = None
    info_texts = _texts(info) if info is not None else _texts(ctrl)
    time_text, author = "", ""
    timed = [x for x in info_texts if TIME_RE.search(x["name"])]
    if timed:
        tt = max(timed, key=lambda x: x["top"])
        mm = TIME_RE.search(tt["name"])
        time_text = mm.group(0) if mm else ""
        row = [x for x in info_texts
               if abs(x["top"] - tt["top"]) <= 8 and x is not tt
               and not x["name"].isdigit() and not DURATION_RE.match(x["name"])
               and x["name"] != time_text]
        # 标题里出现过的词（如品牌名“星核科技”）不是作者 → 先排掉；
        # 带「#」或过长的也不是作者（是标题/话题标签串到同一行）
        head = rest.split("#")[0]
        row2 = [x for x in row if x["name"] not in head and "#" not in x["name"]
                and len(x["name"]) <= 20]
        row = row2 or row
        if row:
            author = min(row, key=lambda x: x["left"])["name"]
    play = int(play_s) if play_s else None
    desc = re.sub(r"\s+", " ", rest).strip()
    # 状态小标签（“打开声音 / 最近看过”）会拼在卡片名最前面 → 剥掉，否则标题脏
    for _ in range(3):
        new = re.sub(r"^(打开声音|最近看过|静音播放|无声播放|无声)\s*[,，]?\s*", "", desc)
        if new == desc:
            break
        desc = new
    for tail in (author, time_text):
        if tail and desc.endswith(tail):
            desc = desc[: -len(tail)].strip()
    desc = re.sub(r"\s*[#\uff0c,]\s*$", "", desc).strip()
    title = desc.split("#")[0].strip() or desc
    # 作者/时间缺失时，退一步从整卡文本里再找一遍（行高不同会导致上下行不齐）
    if not time_text:
        timed2 = [x for x in _texts(ctrl) if TIME_RE.search(x["name"])]
        if timed2:
            time_text = TIME_RE.search(max(timed2, key=lambda x: x["top"])["name"]).group(0)
    return {"kind": "video", "ctrl": ctrl, "rect": (l, t, r, b),
            "title": title[:120], "desc": desc, "author": author,
            "time_text": time_text, "duration": duration, "play": play}


def parse_video_grid(doc) -> List[Dict]:
    """「{词} - 视频 - 搜一搜」子栏页 → 视频卡列表（按屏幕从上到下、从左到右）。

    该页结构（2026-09-18 实测）：`search_result` → `mixed-box` → 每行 3 个
    `rich-media-box mixed-box__item`（214x375），内含一个 `rich-media …` 的 ListItemControl。
    """
    feed = feed_container(doc)
    if feed is None:
        return []
    seen, cards = set(), []
    for c, _ in walk(feed, 14):
        try:
            if c.ControlTypeName != "ListItemControl":
                continue
            if "rich-media" not in (c.ClassName or ""):
                continue
            rc = _rect_of(c)
            if rc in seen:
                continue
            v = _parse_video_grid(c)
            if not v:
                continue
            seen.add(rc)
            v["key"] = card_key(v)
            v["from"] = "视频栏"
            cards.append(v)
        except Exception as e:
            log.debug("解析视频栏卡失败: %s", e)
            continue
    cards.sort(key=lambda x: (round(x["rect"][1] / 20), x["rect"][0]))
    return cards


ARTICLE_CARD_CLS = ("expose_log_elem", "article")


def parse_article_grid(doc) -> List[Dict]:
    """「{词} - 文章 - 搜一搜」子栏页 → 文章卡列表（按屏幕从上到下）。

    实测（2026-09-30）：「文章」子栏每篇 = 一个
    `ButtonControl(cls='expose_log_elem article active__mask …')`，**Name 就是标题**，
    rect ≈ 551x127~152。⚠ 卡片里**只有标题**在可访问性树里（来源 / 时间读不到）
    → 时间窗只能靠点开文章后读发布时间（与旧路径一致）。
    """
    feed = feed_container(doc)
    if feed is None:
        return []
    seen, cards = set(), []
    for c, _ in walk(feed, 12):
        try:
            if c.ControlTypeName != "ButtonControl":
                continue
            cls = c.ClassName or ""
            if not (ARTICLE_CARD_CLS[0] in cls and ARTICLE_CARD_CLS[1] in cls):
                continue
            nm = (c.Name or "").strip()
            rc = _rect_of(c)
            if len(nm) < 4 or rc in seen or (rc[2] - rc[0]) < 200:
                continue
            seen.add(rc)
            card = {"kind": "article", "ctrl": c, "rect": rc, "title": nm[:120],
                    "desc": "", "author": "", "time_text": "", "play": None,
                    "duration": "", "from": "文章栏"}
            card["key"] = card_key(card)
            cards.append(card)
        except Exception as e:
            log.debug("解析文章栏卡失败: %s", e)
            continue
    cards.sort(key=lambda x: (round(x["rect"][1] / 20), x["rect"][0]))
    return cards


def _parse_cards(node, brand_kw: str = "") -> List[Dict]:
    """把 feed 的一个直接子控件解析成 1~N 张卡（视频号一行并排两张）。"""
    name = (node.Name or "").strip()
    texts = _texts(node)
    blob = name + " " + " ".join(x["name"] for x in texts)
    plain = {"ctrl": node, "desc": "", "author": "", "time_text": "",
             "play": None, "duration": ""}
    # ① 段标题类（靠**后代**的名字判，卡片容器自己是无名的）
    for tag, kind in (("- 账号", "account"), ("- 划线", "underline"),
                      ("- 问一问", "qa"), ("- 百科", "baike")):
        if tag in blob:
            out = dict(plain)
            out.update({"kind": kind, "rect": _rect_of(node),
                        "title": (name or blob)[:120]})
            return [out]
    # ② 官网 / 股票
    if "官网" in blob:
        out = dict(plain)
        out.update({"kind": "site", "rect": _rect_of(node), "title": blob[:120]})
        return [out]
    if STOCK_TIME_RE.search(blob):
        out = dict(plain)
        out.update({"kind": "stock", "rect": _rect_of(node), "title": "股票卡"})
        return [out]
    # ③ 视频号（一行可能 2 张）
    vids = []
    for c, _ in walk(node, 8):
        if c.ControlTypeName == "ListItemControl" and VIDEO_NAME_RE.match(c.Name or ""):
            v = _parse_video(c)
            if v:
                vids.append(v)
    if vids:
        return vids
    # ④ 公众号文章卡：~460x127 的可点 ButtonControl，名字就是标题
    #   ⚠ 2026-09-17：「大家都在搜」里的推荐词也是 ButtonControl，但只有 ~144x42
    #   （实测点它会直接把搜索词换掉，不是文章）→ 用宽度≥300 挡住。
    for c, _ in walk(node, 6):
        if c.ControlTypeName == "ButtonControl":
            nm = (c.Name or "").strip()
            if len(nm) >= 6 and "官网" not in nm:
                l, t, r, b = _rect_of(c)
                if (r - l) < 300 or (b - t) < 60:
                    continue
                out = dict(plain)
                out.update({"kind": "article", "ctrl": c, "rect": (l, t, r, b),
                            "title": nm[:120]})
                return [out]
    out = dict(plain)
    out.update({"kind": "other", "rect": _rect_of(node), "title": name[:120]})
    return [out]


def parse_feed(doc, brand_kw: str = "") -> List[Dict]:
    """结果页 → 卡片列表（按屏幕从上到下、从左到右）。"""
    feed = feed_container(doc)
    if feed is None:
        return []
    cards = []
    try:
        children = feed.GetChildren()
    except Exception:
        children = []
    for ch in children:
        try:
            for c in _parse_cards(ch, brand_kw):
                if c["kind"] == "other" and not c["title"]:
                    continue
                c["key"] = card_key(c)      # 自描述指纹：页面重载后可用于重绑控件
                cards.append(c)
        except Exception as e:
            log.debug("解析卡片失败: %s", e)
            continue
    cards.sort(key=lambda x: (round(x["rect"][1] / 20), x["rect"][0]))
    return cards


# ── 时间 / 指纹 ───────────────────────────────────────────────
def card_ts(card: Dict) -> float:
    """卡片时间 → 时间戳（读不到返回 0 = 未知）。"""
    txt = card.get("time_text") or ""
    if not txt:
        return 0.0
    try:
        from collectors.xhs import parse_time
        t = float(parse_time(txt) or 0)
        if t:
            return t
    except Exception:
        pass
    m = re.search(r"(\d+)\s*天前", txt)
    if m:
        return time.time() - int(m.group(1)) * 86400
    if txt.startswith("昨天"):
        return time.time() - 86400
    if txt.startswith("今天"):
        return time.time() - 3600
    # 「9月12日」这种不带年份的（微信留言区常用）→ 按今年算，比现在晚的算去年
    m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日", txt)
    if m:
        mo, dd = int(m.group(1)), int(m.group(2))
        now = time.localtime()
        for y in (now.tm_year, now.tm_year - 1):
            try:
                t = time.mktime((y, mo, dd, 9, 0, 0, 0, 0, -1))
            except Exception:
                continue
            if t <= time.time() + 86400:
                return t
    return 0.0


def card_key(card: Dict) -> str:
    """去重指纹：载体 + 作者 + 标题（微信里拿不到 URL）。"""
    import hashlib
    raw = "|".join([card.get("kind", ""), card.get("author", ""),
                    re.sub(r"\s+", "", card.get("title", ""))[:80]])
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:16]


# ── 打开详情（可选：公众号文章 / 视频号详情）──────────────────


# ── 打开文章（公众号文章卡：点开会弹**新窗口**，能读到正文/发布时间/作者）──


_ARTICLE_TIME_RE = re.compile(
    r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*(\d{1,2}:\d{2})?")
_GEO_RE = re.compile(r"^(上海|北京|广东|浙江|江苏|深圳|杭州|广州|福建|四川|湖北|湖南|山东|安徽|美国|香港)$")

# 留言区（公众号文章的「评论」）——2026-09-18 实测结构（**改变读法的关键发现**）：
#   ① 留言区在正文**最下面**，不把文章滚到底就**完全不在可访问性树里**
#      → 之前 30+ 篇样本全是「0 条留言」就是这么来的（不是文章没留言）。
#   ② 滚到底后的结构：`留言 N` 表头 → 每条留言是**一个 ButtonControl**，名字为
#      `昵称，地区，时间，内容`，例：`Donsing，广东，16分钟前，这一篇浓浓的AI味儿`；
#      每条下面还有 `赞` 按钮 + 点赞数；`已无更多数据` 表示到底。
#   ③ 没人留言时只有一行「暂无评论 / 写留言」。
COMMENT_TIME_RE = re.compile(
    r"(刚刚|今天|昨天|前天|\d+\s*(分钟|小时|天|周|月|年)前|\d+月\d+日)")
_CMT_STOP = ("写留言", "还没有留言", "暂无评论", "选择要提醒的账号", "写评论")
_COMMENT_TIME_ONLY = re.compile(
    r"^(刚刚|今天|昨天|前天|\d+\s*(?:分钟|小时|天|周|月|年)前|"
    r"\d+月\d+日|\d{4}年\d{1,2}月\d{1,2}日|\d{4}-\d{1,2}-\d{1,2}|"
    r"\d{1,2}:\d{2})$|^\d+月\d+日\s*\d{1,2}:\d{2}$")


def scroll_article_bottom(d, times: int = 12, settle: float = 0.8) -> None:
    """把文章页滚到底（留言区在正文最下面，不滚就不在树里，读不到）。"""
    try:
        sp = d.GetScrollPattern()
        if sp:
            sp.SetScrollPercent(-1, 100)
            time.sleep(settle)
    except Exception as e:
        log.debug("ScrollPattern 不可用: %s", e)
    r = _rect_of(d)
    if r[2] - r[0] < 20 or r[3] - r[1] < 20:
        return
    auto.SetCursorPos((r[0] + r[2]) // 2, (r[1] + r[3]) // 2)
    for _ in range(max(0, times)):
        auto.WheelDown(wheelTimes=6, waitTime=0.12)
        time.sleep(0.32)


def _parse_comment_name(nm: str):
    """`昵称，地区，时间，内容` → dict（不像留言返回 None）。"""
    parts = [p.strip() for p in re.split(r"[，,]", nm or "")]
    if len(parts) >= 4:
        user, region, t = parts[0], parts[1], parts[2]
        text = "，".join(parts[3:]).strip()
    elif len(parts) == 3:
        user, region, t = parts[0], "", parts[1]
        text = parts[2].strip()
    else:
        return None
    if not _COMMENT_TIME_ONLY.match(t):
        return None
    if len(text) < 2 or len(user) > 24:
        return None
    return {"user": user[:24], "region": region[:10], "time_text": t,
            "text": text[:300], "ts": card_ts({"time_text": t})}


def _comment_row_rect(ctrl) -> tuple:
    """留言「整行」的矩形。

    实测（2026-09-18）：昵称 ButtonControl 只是**行首的小块**（~22px），它的父 GroupControl
    `class="discuss_media js_reply_item discuss_media_user"` 才是整行（例：(936,107,1589,168)）
    → 红框要框这个，才看得出「哪条是负评」。找不到父节点就退回「昵称矩形 + 预估行高」。
    """
    r = _rect_of(ctrl)
    try:
        p = ctrl.GetParentControl()
    except Exception:
        p = None
    for _ in range(3):
        if p is None:
            break
        try:
            cls = p.ClassName or ""
            if "discuss_media" in cls or "js_reply_item" in cls:
                pr = _rect_of(p)
                if (pr[2] - pr[0] > r[2] - r[0]) and (pr[3] - pr[1] > r[3] - r[1]):
                    return pr
                break
            p = p.GetParentControl()
        except Exception:
            break
    return (r[0] - 10, r[1] - 8, r[2] + 430, r[1] + 70)


def article_comments(d) -> List[Dict]:
    """读文章页底部「留言区」的评论（返回 [{user, region, text, time_text, ts, rect}]）。

    ⚠ 调用前**必须**先 `scroll_article_bottom(d)`，否则留言区没渲染、只会得到 []。
    `rect` = 留言行的屏幕坐标（供红框截图用，见 `shot_comments_evidence`）。
    """
    out, seen = [], set()
    for c, _ in walk(d, 30):
        try:
            if c.ControlTypeName != "ButtonControl":
                continue
            nm = (c.Name or "").strip()
        except Exception:
            continue
        cm = _parse_comment_name(nm)
        if cm is None:
            continue
        k = (cm["user"], cm["text"][:40])
        if k in seen:
            continue
        seen.add(k)
        cm["rect"] = _comment_row_rect(c)
        out.append(cm)
        if len(out) >= 30:
            break
    return out


def _find_comment_row(d, comment):
    """在当前树里重新定位某条留言的整行矩形（虚拟列表会回收控件，必须每轮重找）。"""
    u = (comment.get("user") or "").strip()
    frag = re.sub(r"\s+", "", (comment.get("text") or ""))[:12]
    for c, _ in walk(d, 30):
        try:
            if c.ControlTypeName != "ButtonControl":
                continue
            nm = (c.Name or "").strip()
        except Exception:
            continue
        cm = _parse_comment_name(nm)
        if cm is None or cm["user"] != u:
            continue
        if frag and frag not in re.sub(r"\s+", "", cm["text"]):
            continue
        return _comment_row_rect(c)
    return None


def ensure_comment_visible(d, comment, max_steps: int = 18) -> Optional[tuple]:
    """把某条留言滚进可见视口，返回它的行矩形（怎么滚都进不来返回 None）。

    实测：`scroll_article_bottom()` 之后视口停在**留言区最后几条**，负评往往在**视口上方**
    （rect.top 小于可见 top）→ 必须往上滚，光往下滚永远看不到（2026-09-18 用户报障）。
    """
    vis = _rect_of(d)
    inside = lambda r: bool(r) and r[1] >= vis[1] + 4 and r[3] <= vis[3] - 4
    cx, cy = (vis[0] + vis[2]) // 2, (vis[1] + vis[3]) // 2
    r = None
    for _ in range(max_steps):
        r = _find_comment_row(d, comment)
        if inside(r):
            return r
        up = (r is None) or (r[1] < vis[1])      # 找不到（没渲染）→ 先往上试
        try:
            auto.SetCursorPos(cx, cy)
        except Exception:
            pass
        for _i in range(2):
            if up:
                auto.WheelUp(wheelTimes=3, waitTime=0.1)
            else:
                auto.WheelDown(wheelTimes=3, waitTime=0.1)
            time.sleep(0.28)
        time.sleep(0.45)
    r = _find_comment_row(d, comment)
    return r if inside(r) else None


def shot_comments_evidence(d, targets, out_path, win=None) -> Optional[str]:
    """把指定的几条留言滚进视口 → 截图 → **红框圈出**（证据图）。

    2026-09-18 用户：「微信的截图不对呀，没有截到负评」——老证据图只拍文章页当前视口，
    既可能停在别的位置、也没有红框，看不出哪条是负评。
    """
    rows = []
    for c in targets or []:
        r = ensure_comment_visible(d, c)
        if r:
            rows.append(r)
            log.info("  证据图：留言「%s」已滚入视口 %s", (c.get("user") or "")[:12], r)
        else:
            log.warning("  证据图：留言「%s」滚不进视口（改截当前视口）", (c.get("user") or "")[:12])
    bounds = window_rect_win32(win) if win is not None else None
    vis = _clip_rect(_rect_of(d), bounds) or _rect_of(d)
    img_path = shot_rect(vis, out_path, bounds=bounds)
    if not img_path:
        return None
    if rows:
        try:
            from PIL import Image, ImageDraw
            im = Image.open(img_path).convert("RGB")
            dr = ImageDraw.Draw(im)
            W, H = im.size
            for r in rows:
                x1, y1 = max(0, r[0] - vis[0] - 6), max(0, r[1] - vis[1] - 8)
                x2, y2 = min(W - 1, r[2] - vis[0] + 6), min(H - 1, r[3] - vis[1] + 8)
                if x2 - x1 < 30 or y2 - y1 < 12:
                    continue
                for i in range(4):
                    dr.rectangle([x1 - i, y1 - i, x2 + i, y2 + i], outline=(255, 0, 0))
            im.save(img_path, quality=88)
            log.info("  证据图已画红框 %s 处 → %s", len(rows), img_path)
        except Exception as e:
            log.warning("  证据图红框失败: %s", e)
    return img_path


def find_text_rect(d, frag: str, max_depth: int = 30):
    """在当前树里找**含某段文字**的控件矩形（正文风险证据图用；比留言行宽松）。"""
    key = re.sub(r"\s+", "", (frag or ""))[:14]
    if len(key) < 6:
        return None
    for c, _ in walk(d, max_depth):
        try:
            if c.ControlTypeName not in ("TextControl", "ButtonControl", "ListItemControl"):
                continue
            nm = re.sub(r"\s+", "", (c.Name or ""))
        except Exception:
            continue
        if key and key in nm:
            return _rect_of(c)
    return None


def shot_text_evidence(d, frag: str, out_path, win=None) -> Optional[str]:
    """正文风险证据图：滚到正文那段 → 截图 → **红框圈出**（2026-09-23 用户口径）。

    与 `shot_comments_evidence()` 同思路，但目标是**正文**而不是留言行：
    文章在读完留言后视口停在留言区，所以先往上滚找正文，找不到再往下试。
    """
    vis = _rect_of(d)
    cx, cy = (vis[0] + vis[2]) // 2, (vis[1] + vis[3]) // 2
    try:
        auto.SetCursorPos(cx, cy)
    except Exception:
        pass
    inside = lambda rr: bool(rr) and rr[1] >= vis[1] + 4 and rr[3] <= vis[3] - 4
    r = None
    for step in range(14):
        r = find_text_rect(d, frag)
        if inside(r):
            break
        for _i in range(2):
            if step < 9:
                auto.WheelUp(wheelTimes=3, waitTime=0.1)
            else:
                auto.WheelDown(wheelTimes=3, waitTime=0.1)
            time.sleep(0.2)
        time.sleep(0.35)
    if not inside(r):
        # 2026-09-23 15:10 实测：正文在列表深处/被虚拟化，滚到后面控件坐标跑飞
        # （日志出现过「正文红框太小（624x-3712）」）→ 强拉回顶部再找一次
        try:
            for _i in range(3):
                auto.WheelUp(wheelTimes=10, waitTime=0.1)
                time.sleep(0.3)
        except Exception:
            pass
        r2 = find_text_rect(d, frag)
        if r2 is not None:
            r = r2
    if not inside(r):
        r = None                               # 不在视口内 → 不画框（避免画出飞掉的矩形）
    bounds = window_rect_win32(win) if win is not None else None
    vis = _clip_rect(_rect_of(d), bounds) or _rect_of(d)
    img_path = shot_rect(vis, out_path, bounds=bounds)
    if not img_path:
        return None
    if r:
        try:
            from PIL import Image, ImageDraw
            im = Image.open(img_path).convert("RGB")
            dr = ImageDraw.Draw(im)
            W, H = im.size
            x1, y1 = max(0, r[0] - vis[0] - 6), max(0, r[1] - vis[1] - 8)
            x2, y2 = min(W - 1, r[2] - vis[0] + 6), min(H - 1, r[3] - vis[1] + 8)
            if x2 - x1 >= 30 and y2 - y1 >= 12 and y2 - y1 <= int(H * 0.9):
                for i in range(4):
                    dr.rectangle([x1 - i, y1 - i, x2 + i, y2 + i], outline=(255, 0, 0))
                im.save(img_path, quality=88)
                log.info("  证据图已画正文红框 → %s", img_path)
            else:
                log.warning("  正文红框尺寸异常（%sx%s）→ 只留截图", x2 - x1, y2 - y1)
        except Exception as e:
            log.warning("  正文证据图红框失败: %s", e)
    else:
        log.warning("  正文文字没定位到（滚动区外）→ 证据图只拍当前视口")
    return img_path


def comment_count(d) -> int:
    """留言总数（`留言 N` 表头 / 底部工具栏），读不到返回 0。"""
    best = 0
    for c, _ in walk(d, 30):
        try:
            if c.ControlTypeName != "TextControl":
                continue
            m = re.match(r"^留言\s*(\d+)$", (c.Name or "").strip())
        except Exception:
            continue
        if m:
            best = max(best, int(m.group(1)))
    return best


def _read_article_window(w, d) -> Dict:
    rows = []
    for c, _ in walk(d, 30):
        if c.ControlTypeName != "TextControl":
            continue
        nm = (c.Name or "").strip()
        if nm:
            r = c.BoundingRectangle
            rows.append((r.top, r.left, nm))
    rows.sort()
    texts = [r[2] for r in rows]
    time_text, ts = "", 0.0
    for i, t in enumerate(texts):
        m = _ARTICLE_TIME_RE.search(t)
        if m:
            time_text = t.strip()[:24]
            try:
                y, mo, dd = int(m.group(1)), int(m.group(2)), int(m.group(3))
                hh, mi = (m.group(4) or "00:00").split(":")
                ts = time.mktime((y, mo, dd, int(hh), int(mi), 0, 0, 0, -1))
            except Exception:
                ts = 0.0
            # 作者：时间行上方最近的一条短文本（排除地区/按钮类）
            author = ""
            for j in range(i - 1, max(-1, i - 8), -1):
                t2 = texts[j].strip()
                if t2 and 1 < len(t2) <= 22 and not _GEO_RE.match(t2) \
                        and not re.search(r"(听全文|关注|原创|分享|在看|点赞)", t2):
                    author = t2
                    break
            return {"ok": True, "page_title": page_title(d), "author": author,
                    "time_text": time_text, "ts": ts, "comments": article_comments(d),
                    "text": " ".join(x for x in texts if len(x) > 8)[:2500],
                    "n_texts": len(texts)}
    return {"ok": True, "page_title": page_title(d), "author": "", "time_text": "",
            "ts": 0.0, "comments": article_comments(d),
            "text": " ".join(x for x in texts if len(x) > 8)[:2500],
            "n_texts": len(texts)}


def _open_article_tab(win, doc, card, wait: float = 9.0):
    """点卡片 → 等新标签（返回 DocumentControl）。被带进子页 / 没等到 → None。"""
    rect = bring_into_view(win, doc, card)
    if not rect:
        return None
    # ⚠ 2026-09-30：从「文章」子栏点卡片时，**doc 自己的标题就是**「{kw} - 文章 - 搜一搜」
    #   （它也含两个「 - 」）——不能拿 `_in_sub_tab` 当错误，否则一进就判「被带进子页」
    #   而全部中止。只有**标题变了**且变成子页才算是被带跑。
    base = page_title(doc) or ""
    cx, cy = (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2
    auto.SetCursorPos(cx, cy)
    time.sleep(0.3)
    auto.Click(cx, cy)
    want = (card.get("title") or "")[:10]
    end, t0 = time.time() + wait, time.time()
    while time.time() < end:
        # 点错到视频/问一问卡会把页面带到子页 → 立刻退回，否则后面全废（实测踩过）
        cur = page_title(doc) or ""
        if cur != base and _in_sub_tab(cur):
            log.info("  点开时被带进子页（%s）→ 退回", cur)
            if not reset_view(doc):
                nav_reset(win)
            return None
        cands = [d for d in all_documents(win)
                 if "搜一搜" not in (page_title(d) or "")]
        pick = None
        for d in cands:
            if want and want in (page_title(d) or ""):
                pick = d
                break
        if pick is None and cands and time.time() - t0 > 6.0:
            pick = cands[0]
        if pick is not None:
            return pick
        time.sleep(0.5)
    return None


def open_article(win, doc, card, wait: float = 9.0, judge_cmt=None,
                 judge_text=None) -> Dict:
    """点开文章卡 → 读新标签里的正文/发布时间/作者 → 关掉那个标签。失败返回 {}。

    微信 4.x 的行为：文章在**同一窗口里新开一个标签**（不是新窗口）。

    ⚠⚠ 实验性（2026-09-17）：标签的「关闭」按钮定位不可靠（实测误点到别的窗口、
    甚至把主窗口关到托盘），所以**默认关闭**（settings.env 的 WX_READ_ARTICLES=0）。
    """
    got, target = {}, _open_article_tab(win, doc, card, wait)
    if target is None:
        # 重试一次（2026-09-18：窗口最大化后偶发点到别的卡 → 被带进子页/没等到标签）
        kw = card.get("keyword") or ""
        if kw:
            log.info("  点开失败 → 重搜「%s」再点一次", kw)
            if search_page(doc, kw):
                wait_loaded(doc, timeout=20)
                scroll_feed(doc, times=3)
                wait_loaded(doc, timeout=15, min_h=2500)
                target = _open_article_tab(win, doc, card, wait)
    if target is not None:
        # ⚠ 2026-09-18：新标签的 DocumentControl 可能**先以空 Name / 半渲染状态出现**，
        #   读早了会「点开没读到时间」（日志里 `读到文章页： | 留言=25条/27` 就是这么来的）→
        #   等到读到发布时间（或正文行数够多）再往下走。
        got = {}
        title_key = (card.get("title") or "")[:8]
        end_r = time.time() + 8
        while time.time() < end_r:
            got = _read_article_window(None, target)
            pt = got.get("page_title") or ""
            if pt and title_key and title_key not in pt:
                # 拿到的不是这篇文章（选到了陈旧标签）→ 再等；Name 为空则视为「还没渲染完」
                log.info("  文章页标题对不上（%s ≠ %s）→ 再等", pt[:20], title_key)
                time.sleep(1.0)
                continue
            if got.get("time_text") or int(got.get("n_texts") or 0) >= 60:
                break
            time.sleep(1.0)
        # 先把**文章页本身**拍成证据图（能同时证明：标题 / 发布时间 / 作者），
        # 这比拍列表卡片更可靠（列表是虚拟滚动，读完文章后卡片控件常被回收 → 找不到）。
        image = None
        try:
            from paths import OUT_DIR
            time.sleep(0.4)
            image = shot_rect(_rect_of(target),
                              OUT_DIR / f"evidence_wx_{card.get('key', 'x')}.jpg",
                              bounds=window_rect(win))
        except Exception as e:
            log.debug("文章页截图失败: %s", e)
        # ② 留言区（2026-09-18：**必须先滚到底**，否则留言根本不在可访问性树里）
        cms, n_cmt = [], 0
        if (cfg is None) or cfg.get_int("WX_READ_COMMENTS", 1) == 1:
            try:
                scroll_article_bottom(target)
                cms = article_comments(target)
                n_cmt = comment_count(target)
                if cms:                       # 有留言 → 证据图换成留言区（能证明负面评论）
                    img2 = shot_rect(_rect_of(target),
                                     OUT_DIR / f"evidence_wx_{card.get('key', 'x')}_cmt.jpg",
                                     bounds=window_rect(win))
                    if img2:
                        image = img2
            except Exception as e:
                log.warning("  读留言区失败: %s", e)
        got["comments"] = cms
        got["comment_total"] = n_cmt
        got["image"] = image
        # ③ 读文章时就把留言判掉（知源）→ 有负面就**现场**把那条留言滚进视口 + 红框截图
        if judge_cmt is not None and cms:
            try:
                negs = judge_cmt(card, got, cms)
            except Exception as e:
                log.warning("  读留言时判负面失败: %s", e)
                negs = None
            if negs is not None:          # None = 没判（超窗/失败）→ 留给 find_hits 兜底
                got["cmt_judged"] = True
                got["neg_comments"] = negs
            if negs:
                tgt = []
                for n in negs:
                    hit = None
                    for x in cms:
                        if x.get("user") == n.get("user") and \
                                re.sub(r"\s+", "", (n.get("text") or ""))[:10] in \
                                re.sub(r"\s+", "", x.get("text") or ""):
                            hit = x
                            break
                    if hit:
                        tgt.append(hit)
                if tgt:
                    try:
                        from paths import OUT_DIR
                        img3 = shot_comments_evidence(
                            target, tgt,
                            OUT_DIR / ("evidence_wx_%s_neg.jpg" % card.get("key", "x")),
                            win=win)
                        if img3:
                            image = img3
                            got["image"] = img3
                    except Exception as e:
                        log.warning("  负面留言证据图失败: %s", e)
        # ③b 正文风险（2026-09-23 用户：「知源的小红书和微信恢复之前那样，正文和评论都抓」）
        #    **评论区没判出负面**时，再判一次正文本身；判出主观负面 → 趁文章标签还开着
        #    把正文那段滚进视口 + 红框截图（关掉标签就补不了图了，见 §7.1.3）。
        if judge_text is not None and not (got.get("neg_comments") or []):
            try:
                rt = judge_text(card, got, target)
                if rt:
                    got["body_risk_text"] = rt
                    log.info("  正文主观负面（评论无负面）→ %s", str(rt)[:30])
            except Exception as e:
                log.warning("  正文风险判定失败: %s", e)
        # ④ 取文章链接（2026-09-22 用户：公众号点右上「三个点」→ 复制链接）
        #    ⚠ 放在最后（评论证据图拍完之后）—— 复制链接会弹菜单、鼠标会离开文章区，
        #    而评论证据图需要把留言滚进视口，顺序反了会截不到。
        if _links_on():
            try:
                link = article_link(win, target)
                if link:
                    got["url"] = link
                    log.info("  文章链接：%s", link)
            except Exception as e:
                log.warning("  取文章链接失败: %s", e)
        ok = close_tab(win, target)
        log.info("  读到文章页：%s | 留言=%s条/%s | 链接=%s | 关闭标签=%s | 图=%s",
                 got.get("page_title", "")[:24], len(cms), n_cmt or "?",
                 got.get("url") or "-", ok, bool(image))
    else:
        log.info("  点开文章没等到新标签（%s）", (card.get("title") or "")[:24])
    return got


def _tab_close_cands(win, doc):
    """标签条带里、贴在本标签 doc.left 附近的「关闭」按钮（按距离排序）。"""
    r = _rect_of(doc)
    wr = _rect_of(win)
    band_top, band_bottom = wr[1] + 20, wr[1] + 85     # 标签条带（实测按钮 y=264..303）
    cands = []
    for c, _ in walk(win, 30):
        try:
            if c.ControlTypeName != "ButtonControl" or (c.Name or "").strip() != "关闭":
                continue
            br = c.BoundingRectangle
        except Exception:
            continue
        if br.width() <= 0 or br.height() <= 0:
            continue
        if not (band_top <= br.top and br.bottom <= band_bottom):
            continue
        if not (r[0] - 40 <= br.right <= r[0] + 40):
            continue
        if br.left < r[0] - 60:
            continue
        cands.append((abs(br.right - r[0]), br, c))
    cands.sort(key=lambda x: x[0])
    return cands


def activate_tab(win, doc) -> None:
    """把某个标签切到前台。

    ⚠ 2026-09-17：**多标签状态下，非激活标签的「关闭」按钮不在可访问性树里**
    （实测：脏了 4~6 个标签时 close_tab 找不到任何候选）→ 关之前必须先激活它。
    """
    r = _rect_of(doc)
    cx = r[0] + max(30, min(120, max(60, (r[2] - r[0]) // 4)))
    cy = r[1] - 30
    try:
        auto.SetCursorPos(cx, cy)
        time.sleep(0.4)
        auto.Click(cx, cy)
        time.sleep(0.7)
    except Exception as e:
        log.debug("激活标签失败: %s", e)


def close_tab(win, doc, wait: float = 1.5, verify: bool = True) -> bool:
    """关掉某个标签 → 成功返回 True。

    微信 4.x 标签条：每个标签的**关闭按钮就贴在该标签文档左上角**。
    实测真关闭按钮 = `(1485,264,1531,303)`（**右边缘 == doc.left**，宽 ~46px）；
    干扰项：搜索框自己的关闭 `(1517,273,1541,297)`、上一标签的关闭 `(1121,264,1167,303)`。

    ⚠ 踩过的坑（2026-09-17）：
      ① 只认「完全在 doc.left 左边」→ 匹配到搜索框关闭，白点；
      ② **多标签时非激活标签的关闭按钮不在树里** → 先 activate_tab 再找；
      ③ 物理点击会飘 → 首选 **UIA InvokePattern**（实测一击即中），
         每次操作后都用「标签数是否减少」校验，最多试 3 轮。
    """
    title = page_title(doc)
    before_n = len(all_documents(win))
    for rnd in range(3):
        cands = _tab_close_cands(win, doc)
        for _, br, c in cands[:3]:                      # ① InvokePattern
            try:
                c.GetInvokePattern().Invoke()
            except Exception as e:
                log.debug("Invoke 关闭失败 %s: %s", br, e)
                continue
            time.sleep(wait)
            n = len(all_documents(win))
            if n < before_n:
                log.info("  标签已关闭（%s → %s，Invoke %s）", before_n, n, br)
                return True
        if rnd == 0:                                    # ② 激活后再试
            activate_tab(win, doc)
            cur = [d for d in all_documents(win) if page_title(d) == title]
            if cur:
                doc = cur[0]
            time.sleep(0.4)
        elif rnd == 1:                                  # ③ 物理点击退路
            r = _rect_of(doc)
            pts = [(br.left + br.right) // 2 for _, br, _ in cands[:2]] + [r[0] - 14, r[0] + 4]
            for cx in pts:
                auto.SetCursorPos(cx, r[1] - 30)
                time.sleep(0.3)
                auto.Click(cx, r[1] - 30)
                time.sleep(wait)
                n = len(all_documents(win))
                if n < before_n:
                    log.info("  标签已关闭（%s → %s，点击 %s）", before_n, n, (cx, r[1] - 30))
                    return True
    log.warning("  关闭标签没生效（仍是 %s 个标签）", before_n)
    return False


def close_all_extra(win, keep: str = SEARCH_SUFFIX.strip(" -"), limit: int = 20) -> int:
    """把非 keep 的标签全关掉（每个先激活再关）。返回成功关闭的个数。

    采集流程里每读完一个详情页就关一个，**不要累积**（多标签会让关闭失效、也会拖慢解析）。
    """
    closed = 0
    for _ in range(limit):
        strays = [d for d in all_documents(win) if keep not in (page_title(d) or "")]
        if not strays:
            break
        if close_tab(win, strays[0]):
            closed += 1
        else:
            break
    return closed




# ── 截图（证据图）────────────────────────────────────────────
def bring_into_view(win, doc, card, max_steps: int = 50, margin: int = 30) -> Optional[tuple]:
    """把卡片滚进可视区，返回刷新后的屏幕坐标。

    ⚠ 2026-09-17 踩坑：结果页是**长列表**，卡片常常在可视区外（y 为负或远超窗口底部）。
    UIA 的 `ScrollIntoView` 在这个内嵌 Chromium 上**不生效**，直接点击/截图会把
    鼠标和截图落到别的窗口上（实测点到过 EasyClaw 窗口）。所以这里自己滚：
    按方向一档档滚，每档重新读一次坐标，直到整张卡落在页面可视矩形内。
    """
    try:
        activate(win)
    except Exception:
        pass
    ctrl = card.get("ctrl")
    if ctrl is None:
        return None
    dr = doc.BoundingRectangle

    def _valid(rr):
        return rr[2] - rr[0] > 5 and rr[3] - rr[1] > 5

    def _rebind():
        """页面重载/滚动后旧的 ctrl 会失效（坐标全 0）→ 重解析一次按 key 重绑。

        ⚠ 2026-09-23：「搜一搜 → 视频」子栏的卡是 `rich-media-box` 网格，`parse_feed` 认不到
        → 在子栏页里改用 `parse_video_grid` 重绑。
        """
        key = card.get("key")
        if not key:
            return None
        try:
            t = page_title(doc) or ""
            if " - 视频 - " in t:
                pool = parse_video_grid(doc)
            elif " - 文章 - " in t:
                pool = parse_article_grid(doc)      # 2026-09-30：「文章」子栏的卡
            else:
                pool = parse_feed(doc)
            for c in pool:
                if card_key(c) == key:
                    card["ctrl"] = c["ctrl"]
                    card["rect"] = c["rect"]
                    return c["ctrl"]
        except Exception as e:
            log.debug("重绑卡片失败: %s", e)
        return None

    if not _valid(_rect_of(ctrl)):
        ctrl = _rebind() or ctrl
    for _ in range(max_steps):
        l, t, r, b = _rect_of(ctrl)
        if not _valid((l, t, r, b)):
            ctrl = _rebind() or ctrl
            l, t, r, b = _rect_of(ctrl)
            if not _valid((l, t, r, b)):
                log.warning("卡片控件失效且重绑失败（%s）", card.get("title", "")[:24])
                return None
        card["rect"] = (l, t, r, b)
        # ⚠ 2026-09-17 修正：视口高 ~603px、卡片高 ~389px，而滑轮一档就跳 ~400px，
        #   原来要求「离视口边缘 30px 以内」根本落不进去 → 死循环。现在：
        #   边缘只留 4px 容差 + 每步 wheelTimes=2（≈267px）小步靠逼。
        if t >= dr.top + 4 and b <= dr.bottom - 4:
            # ⚠ 2026-09-18：滚动过程中卡片控件可能被虚拟列表**回收**（坐标还在，但不指向本卡）
            #   → 返回前用**重新解析**的坐标再确认一次，否则会点到别的卡
            #   （实测：点到了「问一问」→ 被带进子页、整张卡丢掉）。
            fresh = _rebind()
            if fresh is not None:
                l2, t2, r2, b2 = _rect_of(fresh)
                if _valid((l2, t2, r2, b2)) and t2 >= dr.top + 4 and b2 <= dr.bottom - 4:
                    card["rect"] = (max(l2, dr.left), t2, min(r2, dr.right), b2)
                    return card["rect"]
                l, t, r, b = l2, t2, r2, b2
                time.sleep(0.4)
                continue
            vl, vr = max(l, dr.left), min(r, dr.right)
            card["rect"] = (vl, max(t, dr.top), vr, min(b, dr.bottom))
            return card["rect"]
        cx, cy = (dr.left + dr.right) // 2, (dr.top + dr.bottom) // 2
        auto.SetCursorPos(cx, cy)
        if b > dr.bottom - 4:            # 底边超出 → 往下滚
            auto.WheelDown(wheelTimes=2, waitTime=0.06)
        else:                            # 顶边超出 → 往上滚
            auto.WheelUp(wheelTimes=2, waitTime=0.06)
        time.sleep(0.5)
    log.warning("卡片滚不进可视区（%s）", card.get("title", "")[:24])
    return None


def shot_rect(rect, path, bounds=None) -> Optional[str]:
    """按屏幕坐标裁剪截图（需要微信窗口在前台）。

    `bounds` = 允许的边界（一般传微信主窗口矩形）；超出边界直接拒绝，
    免得把别的窗口截进来当「证据图」（2026-09-17 踩过）。
    """
    try:
        from PIL import ImageGrab
        l, t, r, b = [int(x) for x in rect]
        if r - l < 10 or b - t < 10:
            return None
        if bounds is not None:
            bl, bt, br, bb = [int(x) for x in bounds]
            if l < bl or t < bt or r > br or b > bb:
                log.warning("截图区域 %s 超出窗口 %s → 拒接", (l, t, r, b), (bl, bt, br, bb))
                return None
        img = ImageGrab.grab(bbox=(l, t, r, b))
        path = str(path)
        img.save(path, quality=88)
        return path
    except Exception as e:
        log.warning("截图失败: %s", e)
        return None
