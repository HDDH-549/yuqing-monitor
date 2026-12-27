# -*- coding: utf-8 -*-
"""生成《星核科技舆情监测系统 · 开发进度报告》docx（business-report 模板）。"""
import os
from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.oxml import OxmlElement
from docx.shared import Cm, Pt

BODY_FONT = "微软雅黑"
HEAD_FONT = "SimHei"
OUT = r"C:\Users\YourName\.workbuddy\workspace\yuqing-v2\docs\星核科技舆情监测系统_开发进度报告_20260914.docx"


def mm(value):
    return Cm(value / 10.0)


def set_fonts(style, name):
    style.font.name = name
    rPr = style.element.find(qn("w:rPr"))
    if rPr is None:
        rPr = OxmlElement("w:rPr")
        style.element.append(rPr)
    rFonts = rPr.find(qn("w:rFonts"))
    if rFonts is None:
        rFonts = OxmlElement("w:rFonts")
        rPr.insert(0, rFonts)
    for attr in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
        rFonts.set(qn(attr), name)


def add_run(para, text, size=10.5, bold=False, font=BODY_FONT):
    run = para.add_run(text)
    run.font.name = font
    run.font.size = Pt(size)
    run.bold = bold
    rPr = run._r.get_or_add_rPr()
    rFonts = rPr.find(qn("w:rFonts"))
    if rFonts is None:
        rFonts = OxmlElement("w:rFonts")
        rPr.insert(0, rFonts)
    for attr in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
        rFonts.set(qn(attr), font)
    return run


def para(doc, text, size=10.5, bold=False, align=None, space_after=6):
    p = doc.add_paragraph()
    if align is not None:
        p.alignment = align
    p.paragraph_format.space_after = Pt(space_after)
    add_run(p, text, size=size, bold=bold)
    return p


def bullet(doc, text, size=10.5):
    p = doc.add_paragraph(style="List Bullet")
    p.paragraph_format.space_after = Pt(4)
    add_run(p, text, size=size)
    return p


def table(doc, headers, rows, widths=None):
    t = doc.add_table(rows=1, cols=len(headers))
    t.style = "Table Grid"
    hdr = t.rows[0].cells
    for i, h in enumerate(headers):
        hdr[i].text = ""
        p = hdr[i].paragraphs[0]
        add_run(p, h, size=10.5, bold=True, font=HEAD_FONT)
    for row in rows:
        cells = t.add_row().cells
        for i, v in enumerate(row):
            cells[i].text = ""
            add_run(cells[i].paragraphs[0], v, size=10.5)
    if widths:
        for r in t.rows:
            for i, w in enumerate(widths):
                r.cells[i].width = Cm(w)
    return t


def build():
    doc = Document()

    set_fonts(doc.styles["Normal"], BODY_FONT)
    doc.styles["Normal"].font.size = Pt(10.5)
    doc.styles["Normal"].paragraph_format.line_spacing = 1.3
    doc.styles["Normal"].paragraph_format.space_after = Pt(6)
    for name, size in (("Title", 20), ("Heading 1", 15), ("Heading 2", 12.5), ("Heading 3", 11)):
        if name in [s.name for s in doc.styles]:
            set_fonts(doc.styles[name], HEAD_FONT if name != "Title" else BODY_FONT)
            doc.styles[name].font.size = Pt(size)

    sec = doc.sections[0]
    sec.page_width, sec.page_height = Cm(21.0), Cm(29.7)
    sec.top_margin, sec.bottom_margin = mm(25), mm(25)
    sec.left_margin, sec.right_margin = mm(28), mm(28)

    # 封面标题区
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    add_run(p, "星核科技舆情监测系统 · 开发进度报告", size=20, bold=True, font=HEAD_FONT)
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    add_run(p, "yuqing-v2 自动舆情预警流水线（版本 v4.0.4）", size=11)
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    add_run(p, "汇报日期：2026 年 9 月 14 日　|　编制：舆情技术组", size=10.5)
    doc.add_paragraph()

    # 一、摘要
    doc.add_heading("一、摘要", level=1)
    bullet(doc, "系统目标：把「云舆初筛 → 进原文页抓真实互动与评论 → 判定负面 → 生成通报文案 → 企业微信推送」整条链路自动化，实现 7×24 无人值守监测。")
    bullet(doc, "当前状态：主线（抖音）、微博、小红书三条采集线已稳定运行并开始持续推送；小红书线同时覆盖「星核科技」与「知源AI」两个品牌。")
    bullet(doc, "试运行结果（9 月 14 日）：每轮可从云舆拉取约 440–500 篇负面信息，实际进入原页面抓取 157 篇，累计推送通报 17 条，全程 0 次风控拦截、0 次异常退出。")
    bullet(doc, "未完成项：快手线尚未跑通（7 天内负面以直播回放为主，当前自动跳过不影响运行）；微信（公众号/视频号）为二期，现仅记录不推送。")

    # 二、业务背景
    doc.add_heading("二、业务背景与目标", level=1)
    para(doc, "公司为客户提供舆情预警服务：需要在各大平台检索客户相关信息，进入原文页面查看互动量（点赞、收藏、转发、评论）与评论区内容，"
              "对负面评论组织处置（安排正面评论、投诉负面评论），并按统一模板出具通报。")
    para(doc, "原流程高度依赖人工逐条点开、逐条判断，存在两个突出问题：一是舆情发现时效受人工在岗时间限制；"
              "二是负面信息量极大（单日负面稿件可达数百篇），人工无法全量覆盖。为此立项开发自动化监测与预警系统。")
    para(doc, "客户范围：主线客户为「星核科技」（全平台监测）；支线客户为「知源AI」（当前覆盖小红书）。")

    # 三、系统架构
    doc.add_heading("三、系统架构与运行流程", level=1)
    para(doc, "系统由采集、判定、取证、推送四个环节组成，单条信息处理链路如下：")
    for i, s in enumerate([
        "从云舆系统按「负面」情感标签、近 3 天时间窗拉取信息列表；",
        "按平台分级筛选：核心平台（抖音、快手、小红书、微博、微信）直接进入原文页；其它平台仅在内容严重异常时抓取；财经类平台整体忽略；",
        "进入原文页抓取真实互动数据与评论区内容（登录态复用本机浏览器档案）；",
        "判定评论是否为需要通报的负面（规则门槛 + 大模型语义判定），并过滤单纯情绪化吐槽；",
        "命中后自动生成通报文案与企业微信推送内容，同时截取评论区红框证据图一并发送；",
        "全部处理结果落库去重，低互动内容进入待观察队列定时复查。",
    ], 1):
        p = doc.add_paragraph()
        p.paragraph_format.space_after = Pt(4)
        add_run(p, "%d）%s" % (i, s))
    para(doc, "为避免多个采集线同时占用浏览器导致冲突，三条线采用互斥调度：小红书优先级最高、微博次之、主线最低，"
              "低优先级线路在条目边界主动让位，保证同一时刻只有一条线在运行。")

    # 四、已完成模块
    doc.add_heading("四、已完成开发内容", level=1)
    table(doc, ["模块", "主要内容", "状态"], [
        ["云舆取数", "服务端按「负面」筛选 + 近 3 天时间窗，约 27 秒取回 430+ 篇", "已完成"],
        ["原文页采集", "抖音、微博、小红书的真实互动量与评论区抓取", "已完成"],
        ["判定引擎", "规则门槛（必须有评论且评论含负面）+ 大模型逐条判定负面", "已完成"],
        ["证据取证", "评论区红框标注截图（含用户昵称、头像、时间、点赞）", "已完成"],
        ["通报与推送", "星核科技 10 字段模板、知源 6 字段模板（含当日序号），企业微信图文推送", "已完成"],
        ["去重与队列", "按链接与同题去重，低互动内容进入待观察队列（每 4 小时复查，24 小时无负评自动丢弃）", "已完成"],
        ["定时调度", "主线每 5 分钟、微博每 30 分钟、小红书每 6 小时自动执行", "已完成"],
        ["快手线", "视频页互动与评论抓取", "进行中"],
        ["微信线", "公众号、视频号采集", "二期（仅记录）"],
    ], widths=[2.4, 10.2, 2.4])

    # 五、试运行数据
    doc.add_heading("五、试运行数据（截至 9 月 14 日 14:30）", level=1)
    table(doc, ["指标", "数值"], [
        ["云舆每轮拉取负面信息", "约 440–500 篇"],
        ["实际进入原页面抓取", "157 篇"],
        ["推送通报条数", "17 条（小红书 12、微博 3、抖音 2）"],
        ["风控拦截 / 登录异常", "0 次"],
        ["单条抓取耗时", "抖音约 9 秒；小红书每条间隔 10–20 秒（频控）"],
        ["待观察队列", "48 条复查中"],
        ["运行方式", "定时任务自动执行，无需人工干预"],
    ], widths=[5.5, 9.5])

    # 六、规则要点
    doc.add_heading("六、判定规则要点（规则书 v4.0.4）", level=1)
    bullet(doc, "只处理云舆标注为「负面」的信息，中性、正面不抓；时间窗统一为近 3 天。")
    bullet(doc, "通报门槛：必须先抓到评论、且评论中存在负面，才推送；未抓到评论或评论无负面一律不推。")
    bullet(doc, "本次新增：单纯股民情绪化吐槽（仅抱怨股价下跌、套牢等，不含辱骂与具体指控）不再通报；"
                "带脏话辱骂、质疑造假、维权举报、对公司经营与产品的具体指控，仍照常通报。")
    bullet(doc, "内容去重：链接级 + 同标题去重，重复内容不重复推送；找到一条即推一条，不攒批、不刷屏。")
    bullet(doc, "平台分级：核心平台优先处理，其它平台仅在内容严重异常时抓取，财经类平台整体忽略。")

    # 七、关键问题与解决
    doc.add_heading("七、关键技术问题与解决", level=1)
    table(doc, ["问题", "影响", "解决方式"], [
        ["抖音原文页弹出验证码中间页", "抓取失败且存在账号风险",
         "改用站内评论数据接口，单条约 9 秒，一次可取回 19 条评论，绕开验证码页面"],
        ["财经类「基金通稿」水文刷屏（同一篇按基金数量裂变上百条）", "占满单轮抓取额度，真正内容被挤压",
         "增加通稿特征识别，单轮拦截约 30 条，并改为核心平台优先排序"],
        ["微博线一旦与主线重叠即整轮跳过", "每轮白等 30 分钟，覆盖率下降",
         "改为先占位、再等主线让位（最长 2 分钟），实测 33 秒即可接上"],
        ["云舆接口取数慢", "单轮耗时偏高",
         "改用服务端情感筛选，取数由数分钟缩短至约 27 秒"],
        ["小红书曾抓到数周前的旧帖", "通报时效不符业务口径",
         "增加 3 天发布时间窗，边界内容保留 12 小时容差"],
    ], widths=[4.6, 4.2, 6.2])

    # 八、下一步计划
    doc.add_heading("八、下一步计划", level=1)
    table(doc, ["事项", "说明", "计划"], [
        ["快手线跑通", "近 7 天负面以直播回放链接为主，当前自动跳过，不影响其它线路", "本周内评估"],
        ["微信线（二期）", "公众号、视频号评论与互动采集，完成后并入通报", "排期"],
        ["通报准确率复盘", "抽取近期通报由人工复核，统计误报率与漏报率并迭代判定规则", "本周内启动"],
        ["知源覆盖扩展", "当前仅覆盖小红书，评估是否纳入微信渠道", "待确认"],
    ], widths=[3.0, 8.4, 3.6])

    # 九、风险控制
    doc.add_heading("九、风险控制与合规", level=1)
    bullet(doc, "系统仅做监测、取证与通报，不含自动举报、删帖等任何操作，处置动作仍由人工决策执行。")
    bullet(doc, "频控策略：小红书每 6 小时一轮并随机延后启动，单条间隔 10–20 秒；无新增内容时不启动浏览器。")
    bullet(doc, "账号安全：各平台使用独立浏览器登录档案，命中验证码或登录失效时立即退避停手并推送告警（今日 0 次触发）。")
    bullet(doc, "数据安全：云舆账号凭据与企业微信推送地址仅保存在本地配置文件，不随本报告外发。")

    # 十、结论
    doc.add_heading("十、结论", level=1)
    para(doc, "主线（抖音）、微博、小红书三条采集线已完成开发并进入持续运行，"
              "实现从舆情发现到企业微信通报的全流程自动化，试运行当天累计推送 17 条，"
              "期间未发生风控拦截与异常退出。剩余快手线与微信二期按计划推进，"
              "下一步将通过人工复核评估通报准确率，进一步降低误报与漏报。")

    doc.save(OUT)
    print("Saved: %s (%d bytes)" % (OUT, os.path.getsize(OUT)))


if __name__ == "__main__":
    build()
