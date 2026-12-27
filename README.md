# Gmeek-Preview-for-Markdown
发布Gmeek博客前预览效果
---
虽然 Gmeek 渲染 和 GitHub issue 预览用的是同一个 Markdown 引擎——Gmeek.py 的 markdown2html() 就是 POST https://api.github.com/markdown + mode:"gfm"，没有自己的解析器，但是经常会发现 Gmeek 渲染 与 Github issue 预览 不一致。根因不在语法层，而在 Gmeek 拿到 HTML 之后的注入层（外壳 CSS、MathJax 分支、alert CSS、Gmeek-html 反转义、config 的 style/script/插件）。

## 这个工具做了什么
1. 调用同一个​ GitHub Markdown API（可带 token，同文本缓存），拿到与线上逐字节一致的 GFM HTML；
2. 逐条复刻 createPostHtml() 与 templates/base.html + post.html：剥离 <math-renderer> 并按需注入 MathJax（只开 $...$）、5 种 alert CSS、Gmeek-html 反转义、body{max-width:900px...} 外壳、allHead/head/style/script 注入位置、单篇 ##{...} 参数、代码复制按钮；
3. 读取你的 config.json，并把 /GmeekTOC.js 这类根相对脚本映射到本地 static/——你的宽度覆盖、TOC 副本、lightbox、Mermaid、分享按钮都会真跑起来；
4. 三个视图切换：Gmeek 渲染 / GitHub Issue 预览 / 并排对比（内容 HTML 相同，差异一眼看出来自外壳）；
5. 左侧检查结果面板 + 带行号的源码，点问题跳对应行。

## 使用方法
1. 新建一个文件夹，放入gmeek_preview.py和gmeek_rules.json文件，放入你的config.json，如有static文件夹，同样放入该文件夹
2. 双击gmeek_preview.py打开浏览器
3. 网页中点击“打开md”选择你的md文件
4. 切换效果显示，检查错误
5. gmeek_rules.json是独立可维护的规则文件，后续根据自己的踩坑经历补充规则

**（本工具使用AI辅助制作）**
