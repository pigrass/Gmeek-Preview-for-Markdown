#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gmeek_preview.py —— Gmeek 博文渲染预览 / 语法体检工具

用法:
    python3 gmeek_preview.py --md 文章.md --config config.json --static static
    python3 gmeek_preview.py                       # 打开后再选文件
    python3 gmeek_preview.py --port 8765 --no-browser

原理（与 Gmeek 生成器对齐，见 Gmeek.py / templates/post.html / templates/base.html）:
    1. markdown2html: POST https://api.github.com/markdown  mode=gfm   ← 与 Gmeek 同一个引擎
    2. 后处理: 剥离 <math-renderer> 并按需注入 MathJax、alert CSS、Gmeek-html 反转义
    3. 外壳: 复刻 base.html + post.html 的 CSS/DOM，并注入 config.json 的
       allHead / head / style / script 以及单篇文章的自定义参数
    4. 本地 HTTP 服务把 config 里的根相对路径(如 /GmeekTOC.js)映射到 --static 目录
    5. lint 规则来自同目录 gmeek_rules.json，可持续追加
"""

import argparse
import html as html_lib
import json
import os
import re
import sys
import threading
import urllib.error
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
RULES_FILE = os.path.join(HERE, "gmeek_rules.json")


def read_text(path):
    """读出文本文件并返回 (内容, 编码说明)。兼容 Windows 记事本另存的 UTF-16 BOM / UTF-8 BOM / ANSI。"""
    raw = open(path, "rb").read()
    if raw.startswith(b"\xff\xfe"):
        return raw.decode("utf-16"), "utf-16 LE (BOM)"
    if raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16"), "utf-16 BE (BOM)"
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig"), "utf-8 (BOM)"
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        for enc in ("gb18030", "gbk", "big5"):
            try:
                return raw.decode(enc), enc
            except UnicodeDecodeError:
                pass
    return raw.decode("utf-8", errors="replace"), "utf-8 (容错)"


def resolve_path(p):
    """相对路径优先按脚本所在目录解析，保证双击 .py 运行时也能找到同目录文件。"""
    if not p or os.path.isabs(p):
        return p
    cand = os.path.join(HERE, p)
    return cand if os.path.exists(cand) else p

# Gmeek.py defaultConfig() 的默认项（用于补 config.json 未写的键）
DCONFIG = {
    "singlePage": [], "startSite": "", "filingNum": "", "onePageListNum": 15,
    "commentLabelColor": "#006b75", "yearColorList": ["#bc4c00", "#0969da", "#1f883d", "#A333D0"],
    "i18n": "CN", "themeMode": "manual", "dayTheme": "light", "nightTheme": "dark",
    "urlMode": "pinyin", "script": "", "style": "", "head": "",
    "indexScript": "", "indexStyle": "", "bottomText": "", "showPostSource": 1,
    "iconList": {}, "UTC": 8, "rssSplit": "sentence", "exlink": {},
    "needComment": 1, "allHead": "",
    "title": "本地预览", "subTitle": "", "avatarUrl": "", "GMEEK_VERSION": "last",
    "primerCSS": "<link href='https://mirrors.sustech.edu.cn/cdnjs/ajax/libs/Primer/21.0.7/primer.css' rel='stylesheet' />",
}

ICON_HOME = "M6.906.664a1.749 1.749 0 0 1 2.187 0l5.25 4.2c.415.332.657.835.657 1.367v7.019A1.75 1.75 0 0 1 13.25 15h-3.5a.75.75 0 0 1-.75-.75V9H7v5.25a.75.75 0 0 1-.75.75h-3.5A1.75 1.75 0 0 1 1 13.25V6.23c0-.531.242-1.034.657-1.366l5.25-4.2Zm1.25 1.171a.25.25 0 0 0-.312 0l-5.25 4.2a.25.25 0 0 0-.094.196v7.019c0 .138.112.25.25.25H5.5V8.25a.75.75 0 0 1 .75-.75h3.5a.75.75 0 0 1 .75.75v5.25h2.75a.25.25 0 0 0 .25-.25V6.23a.25.25 0 0 0-.094-.195Z"
ICON_GITHUB = "M8 0c4.42 0 8 3.58 8 8a8.013 8.013 0 0 1-5.45 7.59c-.4.08-.55-.17-.55-.38 0-.27.01-1.13.01-2.2 0-.75-.25-1.23-.54-1.48 1.78-.2 3.65-.88 3.65-3.95 0-.88-.31-1.59-.82-2.15.08-.2.36-1.02-.08-2.12 0 0-.67-.22-2.2.82-.64-.18-1.32-.27-2-.27-.68 0-1.36.09-2 .27-1.53-1.03-2.2-.82-2.2-.82-.44 1.1-.16 1.92-.08 2.12-.51.56-.82 1.28-.82 2.15 0 3.06 1.86 3.75 3.64 3.95-.23.2-.44.55-.51 1.07-.46.21-1.61.55-2.33-.66-.15-.24-.6-.83-1.23-.82-.67.01-.27.38.01.53.34.19.73.9.82 1.13.16.45.68 1.31 2.69.94 0 .67.01 1.3.01 1.49 0 .21-.15.45-.55.38A7.995 7.995 0 0 1 0 8c0-4.42 3.58-8 8-8Z"

# ----------------------------------------------------------------------------
# 1. Markdown → HTML：与 Gmeek.markdown2html 完全一致
# ----------------------------------------------------------------------------
_CACHE = {}
_CACHE_LOCK = threading.Lock()


def github_markdown(md, token):
    key = (md, token or "")
    with _CACHE_LOCK:
        if key in _CACHE:
            return _CACHE[key], True
    payload = json.dumps({"text": md, "mode": "gfm"}).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/vnd.github+json",
        "User-Agent": "gmeek-preview",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request("https://api.github.com/markdown", data=payload, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        out = r.read().decode("utf-8")
    with _CACHE_LOCK:
        _CACHE[key] = out
    return out, False


def local_markdown(md):
    """API 限流/离线时的低保真降级（仅标准库能做的近似，不冒充 GFM）。"""
    try:
        import mistune
        md_engine = mistune.create_markdown(plugins=["table", "strikethrough", "task_lists", "url"])
        return md_engine(md)
    except Exception:
        out = []
        for line in md.split("\n"):
            if not line.strip():
                out.append("")
                continue
            m = re.match(r"^(#{1,6})\s+(.*)$", line)
            if m:
                n = len(m.group(1))
                out.append("<h%d>%s</h%d>" % (n, html_lib.escape(m.group(2)), n))
            else:
                out.append("<p>" + html_lib.escape(line) + "</p>")
        return "\n".join(out)


# ----------------------------------------------------------------------------
# 2. Gmeek 后处理（复刻 createPostHtml 中的 if 分支）
# ----------------------------------------------------------------------------
ALERT_BASE_CSS = (
    "<style>.markdown-alert{padding:0.5rem 1rem;margin-bottom:1rem;border-left:.25em solid "
    "var(--borderColor-default,var(--color-border-default));}.markdown-alert .markdown-alert-title "
    "{display:flex;font-weight:var(--base-text-weight-medium,500);align-items:center;line-height:1;}"
    ".markdown-alert>:first-child {margin-top:0;}.markdown-alert>:last-child {margin-bottom:0;}</style>"
)
ALERT_MAP = {"note": "accent", "tip": "success", "important": "done", "warning": "attention", "caution": "danger"}
MATHJAX_JS = ("<script>MathJax = {tex: {inlineMath: [[\"$\", \"$\"]]}};</script>"
              "<script async src=\"https://cdn.jsdelivr.net/npm/mathjax@3/es5/tex-mml-chtml.js\"></script>")


def gmeek_postprocess(body, force_mathjax=False):
    flags = {"math_renderer": False, "mathjax": False, "alerts": [],
             "gmeek_html": False, "highlight": 0}
    extra_script, extra_style = "", ""

    if "<math-renderer" in body:
        flags["math_renderer"] = True
        body = re.sub(r"<math-renderer.*?>", "", body)
        body = re.sub(r"</math-renderer>", "", body)
    if flags["math_renderer"] or force_mathjax:
        extra_script += MATHJAX_JS
        flags["mathjax"] = True

    if '<p class="markdown-alert-title">' in body:
        extra_style += ALERT_BASE_CSS
        for alert, style in ALERT_MAP.items():
            if "markdown-alert-" + alert in body:
                flags["alerts"].append(alert)
                extra_style += (
                    "<style>.markdown-alert.markdown-alert-%s {border-left-color:var(--borderColor-%s-emphasis, "
                    "var(--color-%s-emphasis));background-color:var(--color-%s-subtle);}"
                    ".markdown-alert.markdown-alert-%s .markdown-alert-title {color: var(--fgColor-%s, "
                    "var(--color-%s-fg));}}</style>" % (alert, style, style, style, alert, style, style)
                )

    if '<code class="notranslate">Gmeek-html' in body:
        flags["gmeek_html"] = True
        body = re.sub(r'<code class="notranslate">Gmeek-html(.*?)</code>',
                      lambda m: html_lib.unescape(m.group(1)), body, flags=re.DOTALL)

    if '<pre class="notranslate">' in body:
        flags["highlight"] = 1 if '<div class="highlight' in body else 2
    return body, extra_script, extra_style, flags


# ----------------------------------------------------------------------------
# 3. 外壳：复刻 templates/base.html + templates/post.html
# ----------------------------------------------------------------------------
def build_gmeek_page(cfg, post_body, extra_script, extra_style, flags, title):
    c = dict(DCONFIG)
    c.update(cfg or {})
    c.setdefault("faviconUrl", c.get("avatarUrl", ""))
    manual = c.get("themeMode") == "manual"
    lang = {"CN": "zh-CN", "RU": "ru"}.get(c.get("i18n"), "en")

    head = [
        c.get("primerCSS", ""), c.get("allHead", ""),
        '<link rel="icon" href="%s">' % c.get("faviconUrl", ""),
    ]
    if manual:
        head.append('<script>let theme=localStorage.getItem("meek_theme")||"light";'
                    'document.documentElement.setAttribute("data-color-mode",theme);</script>')
    head.append('<meta name="description" content="">')
    head.append("<title>%s</title>" % html_lib.escape(title))
    if flags["highlight"] == 1:
        head.append('<link href="//unpkg.com/@wooorm/starry-night@2.1.1/style/both.css" rel="stylesheet" />')
    head.append(c.get("head", ""))

    style = [
        "body{box-sizing: border-box;min-width: 200px;max-width: 900px;margin: 20px auto;padding: 45px;"
        "font-size: 16px;font-family: sans-serif;line-height: 1.25;}",
        "#header{display:flex;padding-bottom:8px;border-bottom: 1px solid var(--borderColor-muted, "
        "var(--color-border-muted));margin-bottom: 16px;}",
        "#footer {margin-top:64px; text-align: center;font-size: small;}",
        ".postTitle{margin: auto 0;font-size:40px;font-weight:bold;}",
        ".title-right{display:flex;margin:auto 0 0 auto;}",
        ".title-right .circle{padding: 14px 16px;margin-right:8px;}",
        "#postBody{border-bottom: 1px solid var(--color-border-default);padding-bottom:36px;}",
        "#postBody hr{height:2px;} #cmButton{height:48px;margin-top:48px;} #comments{margin-top:64px;}",
        ".g-emoji{font-size:24px;}",
        "@media (max-width: 600px) { body {padding: 8px;} .postTitle{font-size:24px;} }",
    ]
    if flags["highlight"] != 0:
        style.append(".copy-feedback{display:none;position:absolute;top:10px;right:50px;"
                     "color:var(--color-fg-on-emphasis);background-color:var(--color-fg-muted);"
                     "border-radius:3px;padding:5px 8px;font-size:12px;}")
    style.append(c.get("style", ""))
    style.append(extra_style)

    theme_js = (
        'let themeSettings={"dark":["dark","moon","#00f0ff","dark-blue"],'
        '"light":["light","sun","#ff5000","github-light"],"auto":["auto","sync","","preferred-color-scheme"]};'
        'function changeTheme(mode,icon,color,utheme){document.documentElement.setAttribute("data-color-mode",mode);'
        'document.getElementById("themeSwitch").setAttribute("d",value=IconList[icon]);'
        'document.getElementById("themeSwitch").parentNode.style.color=color;}'
        'function modeSwitch(){let c=document.documentElement.getAttribute("data-color-mode");'
        'let n=c==="light"?"dark":c==="dark"?"auto":"light";localStorage.setItem("meek_theme",n);'
        'if(themeSettings[n]){changeTheme(...themeSettings[n]);}}'
        'if(themeSettings[theme]){changeTheme(...themeSettings[theme]);}'
    ) if manual else ""

    header = [
        '<h1 class="postTitle">%s</h1>' % html_lib.escape(title),
        '<div class="title-right">',
        '<a href="#" class="btn btn-invisible circle" title="Home"><svg class="octicon" width="16" height="16">'
        '<path id="pathHome" fill-rule="evenodd"></path></svg></a>',
    ]
    if int(c.get("showPostSource", 1)) == 1:
        header.append('<a href="#" class="btn btn-invisible circle" title="Issue"><svg class="octicon" width="16" height="16">'
                      '<path id="pathIssue" fill-rule="evenodd"></path></svg></a>')
    header.append('<a class="btn btn-invisible circle" onclick="modeSwitch();" title="Switch" %s>'
                  '<svg class="octicon" width="16" height="16"><path id="themeSwitch" fill-rule="evenodd"></path>'
                  '</svg></a></div>' % ('style="display:none;"' if c.get("themeMode") == "fix" else ""))

    script = [
        "<script>var IconList=%s;</script>" % json.dumps({"home": ICON_HOME, "github": ICON_GITHUB,
                                                            "sun": "", "moon": "", "sync": ""}),
        "<script>document.getElementById('pathHome').setAttribute('d',IconList['home']);"
        "var pi=document.getElementById('pathIssue');if(pi)pi.setAttribute('d',IconList['github']);"
        "%s</script>" % theme_js,
    ]
    # 代码复制按钮（复刻 post.html）
    if flags["highlight"] != 0:
        script.append("<script>document.addEventListener('DOMContentLoaded',()=>{"
                      "document.querySelectorAll('div.highlight > pre.notranslate, pre.notranslate').forEach(p=>{"
                      "var d=document.createElement('div');d.className='snippet-clipboard-content position-relative overflow-auto';"
                      "p.parentNode.insertBefore(d,p);d.appendChild(p);});});</script>")
    script.append(c.get("script", ""))
    script.append(extra_script)

    return """<!DOCTYPE html>
<html data-color-mode="light" data-dark-theme="{night}" data-light-theme="{day}" lang="{lang}">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1.0">
{head}</head>
<style>{style}</style>
<body>
<div id="header">{header}</div>
<div id="content">
<div class="markdown-body" id="postBody">{body}</div>
<div style="font-size:small;margin-top:8px;float:right;">{bottom}</div>
{comments}
</div>
<div id="footer"><span>Gmeek local preview</span></div>
{script}
</html>""".format(
        night=c.get("nightTheme", "dark"), day=c.get("dayTheme", "light"), lang=lang,
        head="\n".join(head), style="\n".join(style), header="\n".join(header),
        body=post_body, bottom=c.get("bottomText", ""),
        comments=('<button class="btn btn-block" type="button" id="cmButton">Comments</button>'
                  '<div class="comments" id="comments"></div>') if int(c.get("needComment", 1)) == 1 else "",
        script="\n".join(script),
    )


def build_github_page(gfm_html):
    """近似 GitHub issue 预览：GFM HTML + github-markdown-css"""
    return """<!DOCTYPE html><html><head><meta charset="utf-8">
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/github-markdown-css/5.5.1/github-markdown-light.min.css">
<style>body{box-sizing:border-box;min-width:200px;max-width:980px;margin:0 auto;padding:45px}
.markdown-body{padding:24px}</style></head>
<body><article class="markdown-body">%s</article></body></html>""" % gfm_html


# ----------------------------------------------------------------------------
# 4. Lint 规则（检测函数；元信息/开关在 gmeek_rules.json）
# ----------------------------------------------------------------------------
MATH_SEG = re.compile(r"\$\$[^$]*?\$\$|\$[^$]*?\$")
CELLS = lambda l: l.count("|") - 1


def _math_segments(line):
    return [m.group() for m in MATH_SEG.finditer(line)]


def check_R01(ctx):  # 公式内裸 < > & → Misplaced &
    out = []
    for i, l in enumerate(ctx["lines"], 1):
        for s in _math_segments(l):
            if "<" in s or ">" in s or "&" in s:
                out.append((i, "公式 %s 含裸 < > &，浏览器转义后 & 被当作 TeX 对齐符" % _short(s)))
    return out


def check_R02(ctx):  # 行内/表格内 $$
    out = []
    for i, l in enumerate(ctx["lines"], 1):
        s = l.strip()
        is_block = s.startswith("$$") and s.endswith("$$") and "|" not in s
        if "$$" in l and not is_block:
            out.append((i, "行内/表格单元格里用了 $$ 块级定界符，应改成 $"))
    return out


def check_R03(ctx):  # 块级 $$ 前后空行
    out = []
    L = ctx["lines"]
    for i, l in enumerate(L):
        if l.strip().startswith("$$") and "|" not in l:
            for j, lab in ((i - 1, "前"), (i + 1, "后")):
                if 0 <= j < len(L) and L[j].strip():
                    out.append((i + 1, "块级公式%s没有空行，部分渲染器会把它吞进段落" % lab))
    return out


def check_R04(ctx):  # 表格列数
    out, blocks, cur = [], [], []
    for i, l in enumerate(ctx["lines"], 1):
        if l.strip().startswith("|"):
            cur.append((i, CELLS(l)))
        else:
            if cur:
                blocks.append(cur)
                cur = []
    if cur:
        blocks.append(cur)
    for b in blocks:
        cs = set(c for _, c in b)
        if len(cs) > 1:
            out.append((b[0][0], "表格区块(第 %d–%d 行)列数不一致：%s，表格会错位" %
                        (b[0][0], b[-1][0], "/".join(map(str, sorted(cs))))))
    return out


def check_R05(ctx):  # 表格行前导空格
    return [(i, "表格行带前导空格，会被 Markdown 当成普通文本、中断表格")
            for i, l in enumerate(ctx["lines"], 1) if l.strip().startswith("|") and l.startswith(" ")]


def check_R06(ctx):  # 公式内 LaTeX 环境 / 换行
    out = []
    for i, l in enumerate(ctx["lines"], 1):
        for s in _math_segments(l):
            if "\\begin" in s or "\\\\" in s or "&" in s:
                out.append((i, "公式内含 \\begin{cases}/&/\\\\，Markdown 会先吃掉反斜杠与 &，导致 Misplaced &"))
    return out


def check_R07(ctx):  # ** 与 $ 紧贴/交错（正常"加粗句内含公式"不算）
    out = []
    for i, l in enumerate(ctx["lines"], 1):
        if "**" in l and "$" in l and re.search(r"\*\*\$", l):
            out.append((i, "加粗标记 ** 后紧跟 $（加粗段被公式切断），解析会错乱，应整句一次加粗"))
    return out


def check_R08(ctx):
    return [(i, "该行 $ 数量为奇数，公式定界符不配对")
            for i, l in enumerate(ctx["lines"], 1) if l.count("$") % 2]


def check_R09(ctx):
    return [(i, "该行 ** 数量为奇数，加粗标记不配对")
            for i, l in enumerate(ctx["lines"], 1) if l.count("**") % 2]


def check_R10(ctx):
    out = []
    t = ctx["text"]
    for tag in ("details", "summary", "div", "table", "span"):
        a = len(re.findall(r"<%s[\s>]" % tag, t))
        b = t.count("</%s>" % tag)
        if a != b and tag != "div":
            out.append((1, "<%s> 开标签 %d 个、闭标签 %d 个，可能未闭合" % (tag, a, b)))
    return out


def check_R11(ctx):  # MathJax 注入状态（gmeek 特有）
    has_math = bool(_math_segments(ctx["text"]))
    if ctx["flags"]["math_renderer"]:
        return []
    if has_math and not ctx["flags"]["mathjax"]:
        return [(1, "md 里有 $ 公式，但 GFM 输出没有 <math-renderer>：Gmeek 不会注入 MathJax，公式将显示为原文")]
    return []


def check_R12(ctx):
    return [(i, "Gmeek-html 代码块会反转义成原生 HTML，确认内容可信且标签闭合")
            for i, l in enumerate(ctx["lines"], 1) if "Gmeek-html" in l]


def check_R13(ctx):  # 单篇自定义参数 ##{...}
    out = []
    last = ctx["lines"][-1] if ctx["lines"] else ""
    if "##" in last and last.strip().startswith("##"):
        raw = last.split("##", 1)[1].strip()
        try:
            json.loads(raw)
        except Exception:
            out.append((len(ctx["lines"]), "最后一行像是单篇自定义参数(##{...})但不是合法 JSON，Gmeek 会静默忽略"))
    return out


def check_R14(ctx):  # 正文裸 >（更新日志提到过相关 BUG）
    out = []
    for i, l in enumerate(ctx["lines"], 1):
        if l.lstrip().startswith(">"):
            continue
        covered = "".join(_math_segments(l))
        rest = l
        for s in _math_segments(l):
            rest = rest.replace(s, "")
        if ">" in rest and not re.search(r"<[^>]*>", rest) and "http" not in rest:
            out.append((i, "正文里有裸 >（非公式、非 HTML 标签、非引用），曾导致 Gmeek 页面渲染异常"))
    return out


def check_R15(ctx):
    out = []
    for i, l in enumerate(ctx["lines"], 1):
        for s in _math_segments(l):
            if "\u200b" in s or re.search(r"[\u3000\uff08\uff09\uff0c]", s):
                out.append((i, "公式里混入零宽空格/全角字符，可能导致公式解析失败"))
    return out


def check_R16(ctx):
    out = []
    for i, l in enumerate(ctx["lines"], 1):
        s = l.strip()
        if s.startswith("$$") and s.endswith("$$") and "|" not in s and re.search(r"<[a-zA-Z/]", s[2:-2]):
            out.append((i, "独立块级公式行里混有 HTML 标签，公式与 HTML 混排容易被转义"))
    return out


def _short(s, n=60):
    return s if len(s) <= n else s[:n] + "…"


CHECKS = {k[len("check_"):]: v for k, v in globals().items() if k.startswith("check_R")}


def load_rules():
    if os.path.exists(RULES_FILE):
        try:
            return json.loads(read_text(RULES_FILE)[0])
        except Exception as e:
            print("[warn] 规则表读取失败: %s" % e, file=sys.stderr)
    return []


def lint(text, gfm_html, flags, rules):
    ctx = {"text": text, "lines": text.split("\n"), "gfm_html": gfm_html, "flags": flags}
    meta = {r["id"]: r for r in rules}
    issues = []
    for rid, fn in sorted(CHECKS.items()):
        r = meta.get(rid)
        if not r or not r.get("enabled", True):
            continue
        try:
            for line, detail in fn(ctx):
                issues.append({
                    "id": rid, "level": r.get("level", "warn"),
                    "title": r.get("title", rid), "line": line,
                    "detail": detail, "fix": r.get("fix", ""),
                })
        except Exception as e:
            issues.append({"id": rid, "level": "info", "title": r.get("title", rid),
                           "line": 0, "detail": "规则执行异常: %s" % e, "fix": ""})
    order = {"error": 0, "warn": 1, "info": 2}
    issues.sort(key=lambda x: (order.get(x["level"], 3), x["line"]))
    return issues


# ----------------------------------------------------------------------------
# 5. 渲染入口
# ----------------------------------------------------------------------------
class App:
    def __init__(self, args):
        self.args = args
        self.token = args.token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
        self.config = {}
        self.config_encoding = ""
        self.config_path = resolve_path(args.config)
        self.static_dir = resolve_path(args.static)
        self.rules = load_rules()
        self.load_config()

    def load_config(self):
        if self.config_path and os.path.exists(self.config_path):
            try:
                text, enc = read_text(self.config_path)
                self.config = json.loads(text)
                self.config_encoding = enc
            except Exception as e:
                print("[warn] config.json 解析失败: %s" % e, file=sys.stderr)
                self.config = {}
        else:
            print("[info] 未找到 config.json，仅使用 Gmeek 默认外壳", file=sys.stderr)

    def render(self, md, use_config=True, force_mathjax=False):
        degraded, api_err = False, ""
        try:
            gfm_html, cached = github_markdown(md, self.token)
        except Exception as e:
            degraded, api_err = True, "%s: %s" % (type(e).__name__, e)
            gfm_html, cached = local_markdown(md), False
            # 降级模式补一个 math-renderer 标记以便 MathJax 分支可观测
            if force_mathjax and "<math-renderer" not in gfm_html:
                gfm_html = '<math-renderer data-gmeek-preview="fallback"></math-renderer>' + gfm_html

        cfg = self.config if use_config else {}
        # 单篇文章自定义参数（最后一行 ##{...}），复刻 addOnePostJson
        post_cfg = {}
        lines = md.split("\n")
        if lines and "##" in lines[-1]:
            try:
                post_cfg = json.loads(lines[-1].split("##")[1])
            except Exception:
                post_cfg = {}
        merged = dict(cfg)
        for k in ("style", "script", "head"):
            if k in post_cfg:
                merged[k] = str(merged.get(k, "")) + str(post_cfg[k])

        body, extra_script, extra_style, flags = gmeek_postprocess(gfm_html, force_mathjax)
        title = self.config.get("title", "本地预览") if use_config else "本地预览"
        gmeek_html = build_gmeek_page(merged, body, extra_script, extra_style, flags, title)
        github_html = build_github_page(gfm_html)
        issues = lint(md, gfm_html, flags, self.rules)
        return {
            "gmeekHtml": gmeek_html, "githubHtml": github_html, "gfmHtml": gfm_html,
            "issues": issues,
            "stats": {
                "degraded": degraded, "apiError": api_err, "cached": cached,
                "mathRenderer": flags["math_renderer"], "mathjax": flags["mathjax"],
                "alerts": flags["alerts"], "gmeekHtmlTag": flags["gmeek_html"],
                "highlight": flags["highlight"],
                "pluginScripts": len(re.findall(r"<script", merged.get("script", ""))),
                "rules": len([r for r in self.rules if r.get("enabled", True)]),
                "hasConfig": bool(self.config), "token": bool(self.token),
                "lines": len(lines),
            },
        }


# ----------------------------------------------------------------------------
# 6. HTTP 服务
# ----------------------------------------------------------------------------
UI_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>Gmeek 渲染预览 / 语法体检</title>
<style>
*{box-sizing:border-box}
body{margin:0;font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
     background:#f6f8fa;color:#1f2328;height:100vh;display:flex;flex-direction:column}
#bar{display:flex;align-items:center;gap:10px;padding:8px 14px;background:#fff;border-bottom:1px solid #d0d7de;flex-wrap:wrap}
#bar h1{font-size:15px;margin:0 8px 0 0;white-space:nowrap}
button,select,input[type=text]{font:inherit;padding:5px 10px;border:1px solid #d0d7de;border-radius:6px;background:#f6f8fa;cursor:pointer}
button:hover{background:#eef1f4} button.on{background:#0969da;color:#fff;border-color:#0969da}
#file{display:none} .chip{font-size:12px;padding:2px 8px;border-radius:10px;background:#eaeef2;white-space:nowrap}
.chip.bad{background:#ffebe9;color:#cf222e} .chip.good{background:#dafbe1;color:#1a7f37}
#main{flex:1;display:flex;min-height:0}
#side{width:350px;min-width:260px;background:#fff;border-right:1px solid #d0d7de;display:flex;flex-direction:column}
#side .hd{padding:10px 12px;border-bottom:1px solid #d0d7de;font-weight:600;display:flex;justify-content:space-between}
#issues{overflow:auto;flex:1;padding:6px 0}
.issue{padding:8px 12px;border-bottom:1px solid #f0f2f4;cursor:pointer}
.issue:hover{background:#f6f8fa}
.issue .t{font-weight:600;font-size:13px}
.issue .m{font-size:12px;color:#57606a;margin-top:2px}
.issue .f{font-size:12px;color:#0969da;margin-top:4px}
.lv{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px}
.lv.error{background:#cf222e}.lv.warn{background:#bf8700}.lv.info{background:#0969da}
#srcbox{height:200px;border-top:1px solid #d0d7de;overflow:auto;background:#fff;font:12px/1.55 ui-monospace,Consolas,monospace}
.srcrow{display:flex;white-space:pre-wrap;word-break:break-all}
.srcrow .n{width:44px;flex:none;text-align:right;padding-right:8px;color:#8c959f;user-select:none;border-right:1px solid #eaeef2}
.srcrow .c{padding-left:8px;flex:1}.srcrow.hit{background:#ffebe9}
#stage{flex:1;display:flex;flex-direction:column;min-width:0}
#tabs{display:flex;gap:4px;padding:6px 12px;background:#fff;border-bottom:1px solid #d0d7de;align-items:center}
#frames{flex:1;display:flex;min-height:0}
iframe{flex:1;border:0;background:#fff;width:100%}
#drop{position:fixed;inset:0;background:rgba(9,105,218,.12);border:4px dashed #0969da;z-index:99;
      display:none;align-items:center;justify-content:center;font-size:30px;color:#0969da;font-weight:700}
.empty{margin:auto;padding:40px;color:#57606a;text-align:center}
#status{padding:4px 14px;background:#fff;border-top:1px solid #d0d7de;font-size:12px;color:#57606a}
</style></head><body>
<div id="bar">
  <h1>Gmeek 渲染预览</h1>
  <button onclick="document.getElementById('file').click()">打开 .md</button>
  <input type="file" id="file" accept=".md,.markdown,.txt">
  <input type="text" id="path" placeholder="或输入服务器上的 md 路径" style="width:230px">
  <button onclick="openPath()">按路径打开</button>
  <button id="recheck" onclick="render()">重新检查</button>
  <label style="font-size:12px"><input type="checkbox" id="usecfg" checked> 套用 config.json</label>
  <label style="font-size:12px"><input type="checkbox" id="forcemath"> 强制注入 MathJax</label>
  <span id="chips"></span>
</div>
<div id="main">
  <div id="side">
    <div class="hd"><span>检查结果</span><span id="count" class="chip">—</span></div>
    <div id="issues"><div class="empty">打开一个 Markdown 文件开始检查</div></div>
    <div id="srcbox"></div>
  </div>
  <div id="stage">
    <div id="tabs">
      <button class="on" data-m="gmeek" onclick="setMode('gmeek')">Gmeek 渲染</button>
      <button data-m="github" onclick="setMode('github')">GitHub Issue 预览</button>
      <button data-m="both" onclick="setMode('both')">并排对比</button>
      <span id="modeTip" style="font-size:12px;color:#57606a;margin-left:8px"></span>
    </div>
    <div id="frames"><div class="empty" id="placeholder">左侧打开 .md 后，这里显示按 Gmeek 规则生成的博文页面</div></div>
    <div id="status">就绪</div>
  </div>
</div>
<div id="drop">拖入 .md 文件</div>
<script>
let MD='', DATA=null, MODE='gmeek';
const $=s=>document.querySelector(s);
function setMode(m){MODE=m;document.querySelectorAll('#tabs button').forEach(b=>b.classList.toggle('on',b.dataset.m===m));draw()}
function draw(){
  if(!DATA){return}
  let f=$('#frames');f.innerHTML='';
  const mk=(html,label)=>{const d=document.createElement('div');d.style.cssText='flex:1;display:flex;flex-direction:column;min-width:0';
    if(label){const h=document.createElement('div');h.style.cssText='font-size:12px;padding:3px 10px;background:#eaeef2;border-bottom:1px solid #d0d7de';h.textContent=label;d.appendChild(h)}
    const i=document.createElement('iframe');i.srcdoc=html;d.appendChild(i);f.appendChild(d);return i};
  if(MODE==='gmeek'){mk(DATA.gmeekHtml,'');$('#modeTip').textContent='GFM HTML + Gmeek 外壳 + config 注入 + 插件脚本'}
  else if(MODE==='github'){mk(DATA.githubHtml,'');$('#modeTip').textContent='同一份 GFM HTML，仅换成 GitHub 的 markdown 样式'}
  else{mk(DATA.githubHtml,'GitHub Issue 预览');mk(DATA.gmeekHtml,'Gmeek 渲染');$('#modeTip').textContent='两侧内容 HTML 相同，差异来自外壳 CSS 与注入脚本'}
}
async function render(){
  if(!MD){$('#status').textContent='还没有打开文档';return}
  $('#status').textContent='正在调用 GitHub Markdown API（与 Gmeek 同一引擎）…';
  try{
    const r=await fetch('/api/render',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({md:MD,useConfig:$('#usecfg').checked,forceMathjax:$('#forcemath').checked})});
    DATA=await r.json();
    if(DATA.error){$('#status').textContent='渲染失败: '+DATA.error;return}
    showIssues();showChips();draw();
    const s=DATA.stats;
    $('#status').textContent=(s.degraded?'⚠ GitHub API 不可用，已降级为本地近似解析（保真度低）: '+s.apiError
      :'✓ GitHub Markdown API mode=gfm'+(s.cached?'（命中缓存）':''))+' · '+
      (s.mathjax?'已注入 MathJax(仅 $...$ 行内)':'未注入 MathJax')+' · '+s.pluginScripts+' 个插件脚本 · '+s.lines+' 行';
  }catch(e){$('#status').textContent='请求失败: '+e}
}
function showChips(){
  const s=DATA.stats,cs=DATA.issues;
  const e=cs.filter(x=>x.level==='error').length,w=cs.filter(x=>x.level==='warn').length,i=cs.filter(x=>x.level==='info').length;
  $('#chips').innerHTML='<span class="chip bad">错误 '+e+'</span> <span class="chip">提醒 '+w+'</span> <span class="chip">提示 '+i+'</span> '+
    '<span class="chip '+(s.degraded?'bad':'good')+'">'+(s.degraded?'降级':'GitHub API')+'</span> '+
    (s.token?'<span class="chip good">token</span>':'<span class="chip">匿名(60次/时)</span>')+
    ' <span class="chip">'+s.rules+' 条规则</span>';
  $('#count').textContent=cs.length+' 项';
}
function esc(s){return String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
function showIssues(){
  const box=$('#issues');
  if(!DATA.issues.length){box.innerHTML='<div class="empty">✓ 没有发现规则表内的问题</div>'}
  else box.innerHTML=DATA.issues.map((x,j)=>'<div class="issue" onclick="gotoLine('+x.line+')">'+
    '<div class="t"><span class="lv '+x.level+'"></span>['+x.id+'] '+esc(x.title)+(x.line?' · 第 '+x.line+' 行':'')+'</div>'+
    '<div class="m">'+esc(x.detail)+'</div>'+(x.fix?'<div class="f">建议：'+esc(x.fix)+'</div>':'')+'</div>').join('');
  const lines=MD.split('\n'),hits=new Set(DATA.issues.filter(x=>x.level!=='info').map(x=>x.line));
  $('#srcbox').innerHTML=lines.map((l,i)=>'<div class="srcrow'+(hits.has(i+1)?' hit':'')+'" id="L'+(i+1)+'">'+
    '<span class="n">'+(i+1)+'</span><span class="c">'+esc(l)+'</span></div>').join('');
}
function gotoLine(n){const el=document.getElementById('L'+n);if(el)el.scrollIntoView({block:'center',behavior:'smooth'})}
async function openPath(){const p=$('#path').value.trim();if(!p)return;
  const r=await fetch('/api/open?path='+encodeURIComponent(p));const d=await r.json();
  if(d.error){$('#status').textContent=d.error;return} MD=d.md;$('#path').value=d.path;render()}
$('#file').addEventListener('change',e=>{const f=e.target.files[0];if(!f)return;const r=new FileReader();
  r.onload=()=>{MD=r.result;$('#path').value=f.name;render()};r.readAsText(f,'utf-8')});
let drag=0;document.addEventListener('dragenter',e=>{e.preventDefault();drag++;$('#drop').style.display='flex'});
document.addEventListener('dragover',e=>e.preventDefault());
document.addEventListener('dragleave',e=>{if(--drag<=0){drag=0;$('#drop').style.display='none'}});
document.addEventListener('drop',e=>{e.preventDefault();drag=0;$('#drop').style.display='none';
  const f=e.dataTransfer.files[0];if(!f)return;const r=new FileReader();
  r.onload=()=>{MD=r.result;$('#path').value=f.name;render()};r.readAsText(f,'utf-8')});
(async()=>{const r=await fetch('/api/initial');const d=await r.json();
  if(d.md!==null){MD=d.md;$('#path').value=d.path||'';render()}})();
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    app = None

    def log_message(self, fmt, *args):
        if "--quiet" not in sys.argv:
            super().log_message(fmt, *args)

    def _send(self, code, body, ctype="text/html; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/":
            return self._send(200, UI_HTML)
        if path == "/api/initial":
            a = self.app.args
            md, p = None, ""
            fp = resolve_path(a.md) if a.md else ""
            if fp and os.path.isfile(fp):
                md = read_text(fp)[0]
                p = fp
            return self._send(200, json.dumps({"md": md, "path": p}), "application/json; charset=utf-8")
        if path == "/api/open":
            from urllib.parse import parse_qs, unquote
            q = parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            p = unquote(q.get("path", [""])[0])
            fp = resolve_path(p)
            if not fp or not os.path.isfile(fp):
                return self._send(200, json.dumps({"error": "路径不存在: " + p}), "application/json; charset=utf-8")
            return self._send(200, json.dumps({"md": read_text(fp)[0], "path": fp}),
                              "application/json; charset=utf-8")
        # 根相对脚本：先查 --static 目录，再回退到脚本同目录（本地只有几个文件时也够用）
        rel = path.lstrip("/")
        roots = []
        for root in (self.app.static_dir, HERE):
            if root and os.path.isdir(root) and os.path.abspath(root) not in roots:
                roots.append(os.path.abspath(root))
        for root in roots:
            fp = os.path.join(root, rel)
            if not (os.path.isfile(fp) and os.path.abspath(fp).startswith(root)):
                continue
            ext = os.path.splitext(fp)[1].lower()
            ct = {".js": "application/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
                  ".json": "application/json; charset=utf-8", ".png": "image/png",
                  ".svg": "image/svg+xml", ".html": "text/html; charset=utf-8"}.get(ext, "application/octet-stream")
            # 文本类静态文件统一转成无 BOM 的 UTF-8 再发出，避免插件脚本被 BOM 破坏
            body = read_text(fp)[0].encode("utf-8") if ext in (".js", ".css", ".json", ".html", ".svg") \
                else open(fp, "rb").read()
            return self._send(200, body, ct)
        return self._send(404, "Not Found", "text/plain; charset=utf-8")

    def do_POST(self):
        if self.path != "/api/render":
            return self._send(404, "Not Found", "text/plain; charset=utf-8")
        n = int(self.headers.get("Content-Length", 0))
        try:
            data = json.loads(self.rfile.read(n).decode("utf-8"))
            out = self.app.render(data.get("md", ""), data.get("useConfig", True), data.get("forceMathjax", False))
        except Exception as e:
            out = {"error": "%s: %s" % (type(e).__name__, e)}
        return self._send(200, json.dumps(out, ensure_ascii=False), "application/json; charset=utf-8")


def main():
    ap = argparse.ArgumentParser(description="Gmeek 博文渲染预览 / 语法体检工具")
    ap.add_argument("--md", help="启动时直接打开的 .md 文件")
    ap.add_argument("--config", default="config.json", help="config.json 路径（默认脚本同目录）")
    ap.add_argument("--static", default="static", help="static 目录（默认脚本同目录），映射 config 里的 /xxx.js")
    ap.add_argument("--token", help="GitHub token；也可用 GITHUB_TOKEN / GH_TOKEN 环境变量")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--quiet", action="store_true", help="不打印 HTTP 访问日志")
    a = ap.parse_args()

    Handler.app = App(a)
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    url = "http://127.0.0.1:%d/" % a.port
    print("=" * 62)
    print("Gmeek 渲染预览 / 语法体检：%s" % url)
    print("  config : %s (%s%s)" % (Handler.app.config_path,
          "已加载" if Handler.app.config else "未找到，用默认外壳",
          "，编码 " + Handler.app.config_encoding if Handler.app.config_encoding else ""))
    print("  static : %s (%s；根相对文件可回退到脚本同目录)" %
          (Handler.app.static_dir, "存在" if os.path.isdir(Handler.app.static_dir) else "不存在"))
    print("  token  : %s" % ("已设置" if Handler.app.token else "匿名（GitHub API 60 次/小时）"))
    print("  规则   : %d 条（%s）" % (len(Handler.app.rules), RULES_FILE))
    print("  md     : %s" % (a.md or "打开后在页面里选择"))
    print("按 Ctrl+C 退出")
    print("=" * 62)
    if not a.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")


if __name__ == "__main__":
    main()
