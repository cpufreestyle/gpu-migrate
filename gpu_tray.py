# -*- coding: utf-8 -*-
"""
gpu_tray.py — 托盘模式：系统托盘图标 + 后台监控 + 实时占用面板。

由 gpu_monitor.py --tray 调起。托盘图标实时显示核显总占用（颜色区分），
右键菜单可打开实时面板、暂停/恢复监控、退出。
"""
import ctypes
import os
import queue
import threading
import time
from collections import deque
import tkinter as tk
import winreg
from tkinter import font as tkfont
from tkinter import ttk

import pystray

os_name = os.name
from PIL import Image, ImageDraw, ImageFont

from gpu_monitor import (activity_key, cmd_monitor, clear_gpu_preference,
                         COL_LABELS, MIB,
                         _lum, _ratio,
                         COL_LABELS,
                         empty_row_text, get_gpu_preference,
                         gpu_where_text, heat_class, _HDR_TIPS,
                         hidden_noise_count, is_high_performance, load_config,
                         mode_text, panel_summary, PREF_HIGH_TEXT,
                         pid_to_name, policy_text,
                         read_json_dict, row_is_noise, save_exclude_process,
                         set_gpu_preference, spark_corner_text,
                         spark_geometry, spark_points, spark_y_of,
                         spark_ymax,
                         _utf16_len,
                         SETTINGS_LABELS,
                         _ellipsize, write_json_dict)

import sys
_DIR = (os.path.dirname(os.path.abspath(sys.executable))
        if getattr(sys, "frozen", False)
        else os.path.dirname(os.path.abspath(__file__)))

_UI_FILE = os.path.join(_DIR, "panel_ui.json")
_CONFIG_PATH = os.path.join(_DIR, "config.json")
_APP_ICON = os.path.join(
    getattr(sys, "_MEIPASS", _DIR), "app.ico")


def _dbg(msg):
    """托盘自身的排查日志。

    静默退出过一次的话, 没有这一行就只能靠"日志最后一行"猜; stop 标志
    把"用户点了退出"和"消息循环被外力打断"分开。
    """
    try:
        with open(os.path.join(_DIR, "tray_debug.log"), "a",
                  encoding="utf-8") as f:
            f.write(time.strftime("[%H:%M:%S] ") + msg + "\n")
    except OSError:
        pass


# ========================================================= Windows 11 Fluent
# 两套 Fluent 配色(浅色/深色), 启动时跟着系统"应用/深色"偏好选一套 —— 这是
# WinUI 应用的标准行为, 也是目前 Windows 上最流行的界面风格: Mica 背景、
# 8px 圆角卡片、1px 低对比描边、Segoe UI Variable 字体、强调色只给焦点。
# 与 Web 面板的 _PANEL_STYLE 一一对应, 两个界面看起来是一家。
# 每个色值都按 WCAG AA 小字 4.5:1 选过, TrayPaletteLegibility /
# WebPanelLegibility 两套用例把契约钉死, 换色请先跑测试。
_FLUENT_LIGHT = {
    "bg": "#f3f3f3",        # 桌面底(Fluent layer fill alt / Mica 之上的底)
    "card": "#ffffff",      # 卡片底(Fluent card background fill default)
    "alt": "#f1f1f1",       # 隔行底: 比卡片暗一档, 30 行扫读不串行
    "line": "#e4e4e4",      # 卡片描边(Fluent card stroke)
    "fg": "#1a1a1a",        # 正文(Fluent text fill primary)
    "muted": "#5d5d5d",     # 次要文字(Fluent text fill secondary)
    "hover": "#ebebeb",     # 悬停行底
    "head": "#f9f9f9",      # 表头底
    "accent": "#0078d4",    # Windows 强调色: 焦点框 / 主按钮
    "accent_press": "#0067c0",
    "save_fg": "#ffffff",     # 强调色按键上的字(4.53:1)
    "btn": "#ffffff",       # 普通按钮底
    "btn_hover": "#f1f1f1", # 悬停按钮底
    "sel": "#cfe4f7",       # 选中底(强调色提亮一档)
    "hot": "#b02a1a",       # 热度三档: Win11 自己的红/黄/绿文字色
    "warm": "#8a5200",
    "cool": "#0b5d08",
    "spark_fill": "#dff5df",
}
_FLUENT_DARK = {
    "bg": "#202020",
    "card": "#2d2d2d",
    "alt": "#343434",
    "line": "#404040",
    "fg": "#ffffff",
    "muted": "#b4b4b4",
    "hover": "#3d3d3d",
    "head": "#272727",
    "accent": "#4cc2ff",
    "accent_press": "#2fb6f5",
    "save_fg": "#1a1a1a",      # 深色强调色很亮, 得配深字
    "btn": "#2d2d2d",
    "btn_hover": "#383838",
    "sel": "#2a3f52",
    "hot": "#ff99a4",
    "warm": "#ffce4e",
    "cool": "#6ccb5b",
    "spark_fill": "#1c3a28",
}


def _fluent_scheme():
    """读系统的"应用模式"偏好: 1=浅色(默认), 0=深色。

    关机后再开机、或在设置里切换深浅, 这一份偏好会变; 键读不到(Win10
    之前的版本 / 精简系统)就当浅色 —— 猜错只是配色不跟系统, 功能无影响。
    """
    try:
        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion"
                r"\Themes\Personalize") as key:
            value, _kind = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return "dark" if not int(value) else "light"
    except (OSError, ValueError):
        return "light"


def _hex_to_rgb(color):
    return (int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16))


def _darken_hex(color, amount=0.12):
    r, g, b = _hex_to_rgb(color)
    k = 1.0 - amount
    return "#%02x%02x%02x" % (int(r * k), int(g * k), int(b * k))


def _readable_fg(bg_hex):
    bg = _hex_to_rgb(bg_hex)
    white = (255, 255, 255)
    black = (0, 0, 0)
    if _contrast_ratio(bg, white) >= _contrast_ratio(bg, black):
        return "#ffffff"
    return "#000000"


# WCAG 相对亮度与对比度: 判据只有一个出处(gpu_monitor._lum / _ratio),
# 这里只做别名。托盘、Web、测试三方各抄一遍公式的时代过去了 ——
# 抄出来的三份今天数值一致, 但谁改了公式另外两个不知道, 而 legibility
# 守卫用的正是同一个判据: 测试那把尺和生产这把尺一旦分叉, 守的就
# 不再是生产代码了。
_luminance = _lum
_contrast_ratio = _ratio



_DWM_ACCENT_KEY = (r"Software\Microsoft\Windows\DWM", "AccentColor")

_PERSONALIZE_ACCENT_KEY = (
    r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
    "AccentColor")


def _accent_from_registry():
    for path, name in (_PERSONALIZE_ACCENT_KEY, _DWM_ACCENT_KEY):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
                value, kind = winreg.QueryValueEx(key, name)
        except (OSError, ValueError):
            continue
        if kind != winreg.REG_DWORD:
            continue
        v = int(value)
        r, g, b = v & 0xFF, (v >> 8) & 0xFF, (v >> 16) & 0xFF
        hexed = "#%02x%02x%02x" % (r, g, b)
        if hexed.lower() in ("#000000", "#ffffff"):
            continue
        return hexed
    return None


def _fluent_accent(base_accent=None):
    found = _accent_from_registry()
    if found:
        return found
    if base_accent:
        return base_accent
    return _PALETTE["accent"]


_FLUENT_SCHEME = _fluent_scheme()
_PALETTE = _FLUENT_DARK if _FLUENT_SCHEME == "dark" else _FLUENT_LIGHT


def _use_palette(pal):
    """把全套派生色值换到指定 palette 上; 返回换过没有。

    打开面板时调(见面板构建): 用户在设置里切换深浅后不用重启程序, 下次
    打开就跟着换。测试也靠它强制两套主题 —— 开发机是深色的, 浅色那套
    否则一次都没被跑到过。
    """
    global _PALETTE, _BG, _PANEL_BG, _LINE, _FG, _MUTED, _ACCENT
    global _BTN_BG, _BTN_HOVER, _SEL_BG, _SAVE_FG, _HEAT_COLOR
    global _ROW_ALT_BG, _SPARK_FILL
    accent = _fluent_accent(pal.get("accent"))
    if pal is _PALETTE and accent == _PALETTE.get("accent"):
        return False
    pal = dict(pal)
    pal["accent"] = accent
    pal["accent_press"] = _darken_hex(accent)
    pal["save_fg"] = _readable_fg(accent)
    _PALETTE = pal
    _BG = pal["bg"]
    _PANEL_BG = pal["card"]
    _LINE = pal["line"]
    _FG = pal["fg"]
    _MUTED = pal["muted"]
    _ACCENT = pal["accent"]
    _BTN_BG = pal["btn"]
    _BTN_HOVER = pal["btn_hover"]
    _SEL_BG = pal["sel"]
    _SAVE_FG = pal["save_fg"]
    _HEAT_COLOR = {"hot": pal["hot"], "warm": pal["warm"],
                   "cool": pal["cool"], "": _FG}
    _ROW_ALT_BG = pal["alt"]
    _SPARK_FILL = pal["spark_fill"]
    return True


_use_palette(_PALETTE)   # 导入时就按系统偏好定好一套

# 之后全文件都用这几个名字 —— 换肤只改上面的字典, 不用挨个改控件。
_BG = _PALETTE["bg"]
_PANEL_BG = _PALETTE["card"]
_LINE = _PALETTE["line"]
_FG = _PALETTE["fg"]
_MUTED = _PALETTE["muted"]
_ACCENT = _PALETTE["accent"]
_BTN_BG = _PALETTE["btn"]
_BTN_HOVER = _PALETTE["btn_hover"]
_SEL_BG = _PALETTE["sel"]
_SAVE_FG = _PALETTE["save_fg"]
_HEAT_COLOR = {"hot": _PALETTE["hot"], "warm": _PALETTE["warm"],
               "cool": _PALETTE["cool"], "": _FG}
# 隔行浅色(zebra striping): 偶数行用卡片底, 奇数行垫一层暗一档的浅底, 30
# 行的长列表横向扫读时不串行。和 Web 面板的 alt 同一个值。
# 热度 tag 只设 foreground, 隔行 tag 只设 background, 叠在同一行不互覆盖。
_ROW_ALT_BG = _PALETTE["alt"]
# 趋势图折线下面的填充: 浅色下几乎融进卡片, 只作"有面积"的暗示
_SPARK_FILL = _PALETTE["spark_fill"]
# 趋势图高度。Web 面板那边 .sparkwrap 写死 46px, 两边不同高的话同一个
# "近 30 分钟"在托盘和浏览器里是两个长相。
_SPARK_H = 46
# 趋势图与下方区块的间距, 和 Web 面板 .sparkwrap 的 margin:0 0 10px 对齐。
_SPARK_GAP = 10
# 汇总卡里标签与数值之间的间距, 和 Web 面板 .card b{margin-top:2px} 对齐。
# 原来是 0: 标签底边直接贴上数值顶边, 而浏览器里那两个数之间空着 2px。
_CARD_LABEL_GAP = 2
# 汇总卡的纵向内边距, 上下取同一个数, 和 Web 面板 .card{padding:9px 16px}
# 的上 9 / 下 9 对齐。原来是 5/3: 加起来 8, 比浏览器里少 10px, 而且上下
# 不对称 —— 标签离卡顶 5px、数值离卡底 3px, 同一张卡两种留白。
#
# 这两处原来的注释写着"早就按 9px 对齐了", 与实际代码不符: 数值那行当时
# 写的是 pady=(0, 5 - _CARD_LABEL_GAP) —— 一个"总纵向 padding 恒为 8"
# 的装置, 它把 9 这个意图吃成了 5/3, 而且改 _CARD_LABEL_GAP 会让不对称
# 加剧(改成 3 就变 5/2)。§159 把这个装置拆掉, 上下都落回 9, 注释与代码
# 重新对上。
#
# 上下取对称有外部样本撑着: 反编译 AIDA64 Engineer 5.20 的窗体资源
# (Delphi 二进制 DFM, 见 §159)里, 那个 790x503 的结果窗体内容区四边
# 内边距是同一个数(7px), 没有哪一边是另算的。
_CARD_PAD_Y = 9
# 汇总卡实测高度, 只服务于 _PANEL_MIN_H 的账面:
#   上下各 1px highlightthickness + 上下 _CARD_PAD_Y + 标签 22
#   + _CARD_LABEL_GAP + 数值 22 = 66
# 22 是 _FONT_UI 下 Label 的实测高度(§158)。字号或内边距一改就要同步,
# TrayPanelCardGeometry.test_the_card_height_matches_its_parts 量着盯。
_CARD_H = 66
# 汇总卡与汇总卡之间的横向间距, 和 Web 面板 .cards{gap:8px} 同数。原来是
# 裸 8: pack 那句写作 padx=(0, 0 if i == last else 8), 既没有名字也说不出
# 来历, 而浏览器里 .cards{display:flex;gap:8px} 是明写的。两边一个改一个
# 不改, 六张卡的疏密会悄悄分家, 而没有任何测试看得见 —— 标签间距、上下内
# 边距、左右内边距都各有跨面对照的守卫, 横向 gap 这条一直没有。
# 外部参照: 反编译 AIDA64 Engineer 5.20 的窗体里按钮与按钮横向 gap 是 6px,
# 同一类"控件之间才分松紧"的间距, 见 §159。
_CARD_GAP = 8
# 底部状态区两行 Label 之间的间距, 和 Web 面板 #hidden / #counters 的
# margin:2px 0 0 对齐。原来是 1px: 两行灰字几乎贴在一起, 而浏览器
# 里空着 2px。
_STATUS_LINE_GAP = 2
_STATUS_BOTTOM_PAD = 6   # 状态区最下面那行 Label 与窗口底边的距离
# 底部状态区(刷新节奏/快捷键 + 会话累计)的保底高度: 两行 Label 各 22px
# (字号 9 的 linespace 是 16px, 上下各留 3px) + 行间 _STATUS_LINE_GAP
# + 底部 _STATUS_BOTTOM_PAD。两行必须是 22px 而不是 23px: 默认字体
# (TkDefaultFont)的 Label 是 23px, 那 1px x 2 会把第二行压掉 2px ——
# 所以这两个 Label 必须带 font=_FONT_UI, 见 _panel_build 里那段。
# 行间 2px 与 Web 面板 #hidden / #counters 的 margin:2px 0 0 对齐。
# 这个高度会被 Frame 锁死, 详见 _panel_build 里 spark_box / bottom 那段。
_STATUS_H = 52
# 面板的外层内边距: 四个区块的左右都用它; 汇总卡是 _panel_build 里第一个
# pack 的区块, 它顶上那 8px 同样是它(窗口上沿, 不是区块间距)。唯一的例外
# 是窗口下沿 —— 归 _STATUS_BOTTOM_PAD 管, 见那段注释。
# Web 面板那边是 body{padding:16px 20px}, 所有区块共用同一个外层内边距,
# 左右边缘是对齐的; 托盘这边原来是 8/6/0 三套值, 表格比汇总卡左右各宽出
# 2px, 边缘对不齐。统一成一个数: 区块的左右边都在同一条竖线上, 和 Web 一
# 个做法。(表格列宽合计 722px, 而窗口可以任意拖窄, 表格自己有横向滚动条,
# 所以这个内边距不构成任何宽度约束。)
# 别把汇总卡顶上这个数拿去对 Web 的 .cards{margin:10px 0 12px}: Web 面板
# 卡片上方还有 h2 / #policy / #conn / #gpuinfo 四段, 那个 10px 是从
# #gpuinfo 底边量的; 托盘的汇总卡是第一个区块, 顶上就是窗口上沿。两个数
# 量的参照物不同, 对不上是应该的(§160 里那句"数值也对不上"是错的, §161
# 改正)。
_PANEL_PAD = 8

# 表格行高。表格字体(_FONT_UI, Segoe UI Variable Text 9)的
# linespace 实测 16px, 28px 行高只给文字上下各 6px 留白; Win11
# Fluent 的表格行在这个字号下宽得多, 而托盘这张表是要盯着看的
# —— 提到 32, 文字上下各 8px, 和任务管理器列表一个密度。(17px
# 那个数是 TkDefaultFont/Microsoft YaHei UI 的 linespace, 表格
# 不用它; §153 当时量错了字体, 留白数跟着差了 0.5px。)
# 代价是纵向预算: 12 行从 336 涨到 384(+48),
# _PANEL_MIN_H 跟着提到 630, 否则 pack 会反过来把趋势图和底部
# 状态行压扁。窗口位置不变(_onscreen_geometry 只提高度不动
# 位置), 768 高屏幕上 y=55 时底部到 685, 距屏底还有 83px。
_ROW_H = 32

# 表格列宽。原来是一个裸字典 {"name":180, "pid":55, ... "pref":160},
# 没有任何守卫, 也没按内容量过 —— 真渲染实测(§189)两处错配:
#   pref 列默认 160px, 而它唯一可能的文案 PREF_HIGH_TEXT 只有 104px,
#     多数行还是空字符串(只有设过独显首选项的进程才有字);
#   dmem/smem 各 75px, 而内容是整数 MiB, 七位数也只要 41px;
#   name 列拿剩下的, 长进程名(实测 232px)在 1040/900/722/650 四档窗宽下
#     **全部被裁**。
# 固定列按"列头与内容上界取大 + 左右留白"算, 省下的 103px 全给 name。
# 内容上界不是猜的: pid 七位、百分比最宽 "100.0%"、显存七位整数、
# pref 就是 PREF_HIGH_TEXT 那一句(面板/Web 共用同一份文案)。
_COL_PAD_X = 12             # 单元格文字离列边界的左右留白合计
_COL_W_PID = 53
_COL_W_PCT = 48             # gpu / igpu / dgpu 三列同宽
_COL_W_MEM = 57             # dmem / smem 两列同宽
_COL_W_PREF = 116
# name 列的初始宽度。它是唯一 stretch=True 的列, 窗口一拉宽余量全归它,
# 所以这个数只在"表格刚好装得下"那一档起作用。
_COL_W_NAME = 180

# panel_ui.json 里存档的列宽(用户拖过的)必须夹在区间里(§190)。
# 原来只过滤"正整数", 于是一个 name=5000 就能把列宽合计推到 5427 ——
# 而表格实占只有 1024, **八列全部推到视口外**(实测 bbox: pid 起 x=5001,
# 表格实占 1040)。用户看到的是一张空表, 得横着拖很久才找得到数据。
# 反过来 all=1 会把七列全压成 1px, 内容一个字都看不见。
# 下限 = 装得下该列的列头与最宽可能内容(见 §189 的样本), 再加 4px 呼吸;
# 上限 = 表格实占减去其余固定列的下限合计, 保证**每一列都还看得见**。
_COL_W_MIN_PAD = 4          # 存档列宽的下限余量
# Treeview 单元格里文字离列边界的留白(像素)。ttk 把单元格 padding 藏
# 在 style 里, 没有公开常量(style.lookup("Treeview","padding") 实测是
# 空串), 只能量: 按正确顺序建面板(root -> _apply_fluent_theme ->
# Treeview)之后抓屏量墨迹起点, 文字左内边距实测 **10.7 逻辑 px**
# (墨迹起点 x=12.74, 单元格外框 x=2)。
#
# 右边没有对称的留白 —— Treeview 自己会把超宽文字**裁在列界内**
# (实测 "M"*40 量宽 440px, 墨迹止于 x=191.8, 列右界 202), 所以右边
# 只需要留一点安全余量, 防最后一个字贴着列边被切掉半笔。
_TREE_CELL_PAD_X = 12
_TREE_CELL_PAD_RIGHT = 2
# 量不出像素时按显示列宽估: 9pt 的 Segoe UI 里一个拉丁列约 7px,
# 中文(全角)算两列(约 14px)。只用于**退化路径**, 真有 Tk 实例时
# 一律走 Font.measure 的真值。
_COL_PX_EST = 7


def _col_width_limits():
    """存档列宽的 (下限, 上限) 表, 按**当前字体**现算。

    下限不是写死的像素: 列头是中文("核显%"), 宽度随字体而变 —— §187 的
    教训(回退字族下写死的数字全都不准)在列宽这一维同样成立。

    上下限的取法:

    - 下限 = max(列头, 该列最宽可能内容) + _COL_W_MIN_PAD。
      样本与 §189 同款(pid 七位 / "100.0%" / 七位整数 / PREF_HIGH_TEXT)。
    - 固定列(除 name 外)的上限 = 下限 + _COL_W_DRAG_QUOTA。它们的内容宽度
      恒定, 再宽只是空白; 但也不该把用户的拖动整个作废, 所以留一份配额。
    - name 的上限 = 表格实占减去其余固定列的下限, 再加上所有配额 ——
      它是唯一没有上界的列(进程名可以很长), 富余本来就该归它。

    总量因此恒不超过表格实占, **每一列都还看得见**(§190)。
    """
    import tkinter.font as tkfont
    try:
        font = tkfont.Font(font=_FONT_UI)
    except Exception:
        return {}, {}
    sample = {"pid": "1234567", "gpu": "100.0%", "igpu": "100.0%",
              "dgpu": "100.0%", "dmem": "1048576", "smem": "1048576",
              "pref": PREF_HIGH_TEXT}
    lo = {}
    for cid, text in sample.items():
        need = max(font.measure(_COL_LABELS[cid]), font.measure(text))
        lo[cid] = need + _COL_W_MIN_PAD
    # name 的下限: 至少装得下"进程"这个列头(名字长度无上限)
    lo["name"] = font.measure(_COL_LABELS["name"]) + _COL_W_MIN_PAD
    hi = {c: lo[c] + _COL_W_DRAG_QUOTA for c in sample}
    # 表格实占按默认窗宽算(1040 - 2*_PANEL_PAD - 4)
    tree_w = 1040 - 2 * _PANEL_PAD - 4
    others_lo = sum(v for c, v in lo.items() if c != "name")
    hi["name"] = max(lo["name"],
                     tree_w - others_lo + len(sample) * _COL_W_DRAG_QUOTA)
    return lo, hi


def _fit_name_column(tree, cols, want=None):
    """把 name 列撑到「表格实占减去其余列」或「用户存的那个数」(取小)。

    §189 的原意是「余量全归进程名」: name 是唯一没有上界的列(进程名可以
    很长), 富余本来就该归它。但那要 name 跟着窗口宽窄变 —— 于是所有列都
    `stretch=False`(§190: stretch 列的 width 会被容器改写, 用户的拖动就
    永远不生效), 宽度就变成建窗那一刻定死的数。

    **只定死的后果实测很严重**: 面板按默认 1040 打开, 用户把窗口拖到
    650 宽 —— name 仍是 593, 七列全被推出视口(pid/gpu/igpu/dgpu/dmem/
    smem/pref 的 bbox 右缘都超过表格实占 634), 用户只看得见进程名,
    PID / GPU% / 内存全部消失。

    所以这段要能在**窗口尺寸变化时**重跑, 不只是建窗时算一次。
    `want` 是用户存的 name 宽度(None = 没有存档, 填满可用空间)。

    返回实际设上的宽度, 便于调用方判断有没有变。
    """
    try:
        tree_w = int(tree.winfo_width())
    except Exception:
        return 0
    if tree_w <= 1:
        return 0
    lo, _hi = _col_width_limits()
    floor = lo.get("name", 28) if lo else 28
    try:
        fixed = {c: int(tree.column(c, "width"))
                 for c in cols if c != "name"}
    except Exception:
        return 0
    total_fixed = sum(fixed.values())
    # 其余七列先守恒: 存档可能把它们拖到装不下(§190 夹过一次, 但那按
    # 默认窗宽算的 —— 这个窗可能只有 650 宽)。
    #
    # 给 name 先留出它的下限(floor: 至少装得下"进程"这个列头), 剩下的
    # 预算 tree_w - 4 - floor 由七列分。七列超出自己下限的那部分按比例
    # **重新分配**预算, 而不是从现值里减 —— 减法遇到整除会剩下零头,
    # 总量就仍然超预算(实测 all=5000 在 650 宽下 658 > 630)。
    budget = tree_w - 4 - floor
    if lo and total_fixed > budget:
        lo_sum = sum(lo.get(c, 1) for c in fixed)
        slack = {c: max(0, fixed[c] - lo.get(c, 1)) for c in fixed}
        tot = sum(slack.values())
        room = budget - lo_sum
        if tot > 0 and room > 0:
            for c in fixed:
                new_w = lo.get(c, 1) + slack[c] * room // tot
                try:
                    tree.column(c, width=new_w)
                except Exception:
                    pass
        try:
            fixed = {c: int(tree.column(c, "width"))
                     for c in cols if c != "name"}
        except Exception:
            return 0
        total_fixed = sum(fixed.values())
    avail = tree_w - 4 - total_fixed
    try:
        width = avail if want is None else min(int(want), avail)
    except Exception:
        width = avail
    # name 的下限是"列头看得见", 但窗口真窄到那份都放不下时, 就拿
    # avail —— 宁可列头窄一点, 也不让总量超出表格实占。
    width = max(width, min(floor, avail))
    try:
        cur = int(tree.column("name", "width"))
    except Exception:
        return 0
    if cur != width:
        try:
            tree.column("name", width=width)
        except Exception:
            return 0
    return width


def _resolve_col_widths(widths, tree_w, defaults=None):
    """存档列宽 -> 一组**总量不超过 tree_w**的列宽。

    三步:
    1. 每列夹在自己的区间里(缺档的按下限, 下限就是它的内容需求)。
    2. 总量超了先砍 name —— 它的富余最多, 而且 name 短一点只是名字被
       截短, 不影响别的列可读性。
    3. 还超就按各自"超出下限的量"比例削其余列, 但不许削到下限以下。

    §190 的实测: 存档 name=5000 时列宽合计 5427 而表格实占 1024,
    **八列全部推到视口外**(pid 起 x=5001)—— 用户看到一张空表。
    """
    lo, hi = _col_width_limits()
    if not lo:
        return {}
    # **只处理有存档的列**: 没存档的列交给 defaults(§189 那套按内容量
    # 算出来的宽度)。早先一版把没存档的列也填成下限, 结果 defaults
    # 整个失效 —— 没有存档时 name 拿到的是下限 28 而不是 593。
    known = {c: int(v) for c, v in widths.items() if c in lo}
    if not known:
        return {}
    # 先按各自区间夹一遍
    w = {c: min(max(v, lo[c]), hi[c]) for c, v in known.items()}
    # 没存档的列按 defaults 算(调用方把 defaults 传进来当 base),
    # 否则"总量"的分母不对 —— 少算了七列的宽度, 就会放行一个其实
    # 装不下的组合。
    base = dict(defaults)
    base.update(w)
    total = sum(base.values())
    if total <= tree_w:
        return w
    over = total - tree_w
    # 先砍 name: 它的富余最多, 而且名字短一点只是名字被截短,
    # 不影响别的列可读性。
    name_now = base.get("name", lo["name"])
    cut = min(over, name_now - lo["name"])
    base["name"] = name_now - cut
    over -= cut
    if over > 0:
        slack = {c: base[c] - lo[c] for c in base
                 if c != "name" and c in lo}
        tot = sum(slack.values())
        if tot > 0:
            for cid in slack:
                base[cid] = max(lo[cid],
                                base[cid]
                                - int(over * slack[cid] / tot))
    return {c: base[c] for c in known}


# 每列固定列允许拖出自己下限的配额: 用户拖宽固定列只能换来空白, 但
# 也不该把拖动整个作废, 所以留一份空间; 富余不够时按比例削回去。
_COL_W_DRAG_QUOTA = 40

# 默认列宽表(§189)。放模块级是因为读档处也要用: 校验存档列宽时,
# "总量守恒"的分母必须包含**没有存档的那些列**的默认值, 否则少算
# 七列宽度, 会放行一个其实装不下的组合。
_DEFAULT_COL_WIDTHS = {"name": _COL_W_NAME, "pid": _COL_W_PID,
                        "gpu": _COL_W_PCT, "igpu": _COL_W_PCT,
                        "dgpu": _COL_W_PCT, "dmem": _COL_W_MEM,
                        "smem": _COL_W_MEM, "pref": _COL_W_PREF}

# 设置窗/详情窗里 grid 每一行的目标行距, 也是全程序那一把尺:
# 主面板表格行高 _ROW_H、这两个窗的每一行, 都是这个数。
#
# 原来这三处是四套值: 主面板表格 28px、设置窗输入行 25px(裸 pady=2
# + Entry 21)、设置窗勾选行 31px、详情窗 27px。§155 用 ipady 把设置窗
# 和详情窗统一到 31, 但 31 与表格的 32 差 1px —— 当时只能迁就: 这两个
# 窗的控件没带 font=, 落在 TkDefaultFont 上, 自然高度 Label 23 /
# Checkbutton 27 都是奇数, 只有奇数行距才补得出整数 ipady。
#
# §158 把这两个窗的文本统一换成 _FONT_UI(与主面板同一套字体, 见
# _settings_build / _detail_build 里的注释), 自然高度随之变成
# Label 22 / Entry 20 / Checkbutton 26 / Button 28 —— 全是偶数,
# 于是偶数行距 32 也能给每种控件都补出整数 ipady:
#     22 + 2*5 = 32     20 + 2*6 = 32
#     26 + 2*3 = 32     28 + 2*2 = 32
# 32 正好等于 _ROW_H, 表格与表单不再有那 1px 的缝, 取偶数的理由
# (奇数高度)也跟着消失了。名单 Text 三行 52px 比行距高, ipady 给 0。
_FORM_ROW_PITCH = 32

# 表单里区块之间的间距: 设置窗的"勾选区 -> 游戏名单 -> 排除名单"两处,
# 每处 _FORM_BLOCK_GAP。
#
# §176 从 4 提到 16。4 是个缺陷: 表单自己的视觉行间隙(行距
# _FORM_ROW_PITCH 减控件自然高度 —— §155 把全部松弛都挪进了 ipady,
# 所以控件的框是 32px 一个挨一个的, 看得见的间隙在框里头)实测
# Entry 12 / Label 10 / Checkbutton 6, 而段落边界只有 4px, 比最窄的
# 行边界(6px)还窄。真渲染量出来「最后一个勾选底边 -> 游戏名单顶边」
# 是 4px, 相邻两个勾选之间反而是 6px —— 用户读到的是一个稍微松了一
# 点的勾选行, 没有人会把它当成一个新段落的开始。段落间隙的活就是比
# 行间隙大, 不是更小。
#
# 为什么是 16: 行距的一半(_FORM_ROW_PITCH // 2)。外部参照是反编译
# AIDA64 Engineer 5.20 的二进制 DFM(UPX 脱壳后 Preferences 一个窗体
# 1435 个对象): 那里行间隙 7px 是全程序最高频的结构性数值(429 例),
# 段落间隙 15px(107 例), 15/28 ≈ 0.54, 也就是半个行距。我们的行间隙
# 本来就比它松(12 vs 7), 所以段落间隙取同一个绝对量级、不取同一个
# 比例(2.14x 会给 26px, 460 宽的这个窗装不下, 见 _settings_build 里那
# 笔纵向账)。16 > 12, 两道边界因此分得开。
#
# 为什么不再和 _BLOCK_GAP 取同一个数: 两个数量的活不一样。表单里一个
# "区块"是几行 32px 的 grid 行, 行与行之间一个像素的内部 padding 都
# 没有, 段落间隙是唯一的分界物, 必须赢过行间隙; 面板那边一个区块是
# 28~390px 高的一条横带, 4px 在它身上的比例是 1%, 读起来是另一回事。
# 而且"两边一个数"这个约定从来就没成立过: Web 面板的区块间隙是
# .cards{margin:10px 0 12px} / .sparkwrap{margin:0 0 10px}, 量出来
# 10~12px, 托盘表单这边 4px 才是少数。面板那 4px 与它自己的表格行
# 间隙 16px 是同一处毛病(比例比这里还难看), 记在 HANDOFF 的待办里,
# 不在这轮顺手改 —— 它要动 _PANEL_MIN_H 与整套面板纵向账。
#
# 它必须由 rowconfigure(minsize=) 显式声明: 空 grid 行不产间距, 跳过
# 几行当间隙是行不通的(见 _settings_build 里那段长注释)。
# 改这个数会同时改动设置窗的纵向预算: 内容每涨 2px, _SETTINGS_MIN_H
# 就得跟着涨 2px(窗高按内容现算, 但保底那个数是写死的账面), 而保存键
# 从 28px 开始掉的那条线在 gap=20。
_FORM_BLOCK_GAP = 16

# 设置窗与详情窗的外层内边距: 左右 _DIALOG_PAD_X, 上下 _DIALOG_PAD_Y。
# 这两个窗原来各写一套 —— 设置窗 padx=12/pady=8, 详情窗 padx=14/pady=10,
# 而且都是同一个提交里带进来的, 没有任何理由。两个对话框差 2px, 用户在
# 两个窗之间来回时看得见: 左边缘不在同一条竖线上。
# 取设置窗那一套(较小的): 设置窗因此一个像素都不动, 只有详情窗每边收
# 2px —— 而它是吃宽度的那一个(要显示没空格的长路径, 见 _detail_build 里
# wraplength 那段账), 收 2px 正好多给它 4px 内容宽。
# 它比 _PANEL_PAD(主面板 8)宽是故意的: 对话框比监控面板更该透口气, 而
# 主面板那边要对齐的是表格 8 列的左右边, 是另一件事。
# 改这个数必须是有意识的决定: 它同时进两个窗的高度账(设置窗
# _SETTINGS_MIN_H、详情窗 _DETAIL_MIN_H 都是按它算出来的账面高度,
# 改了它这两个保底数必须跟着重算)和详情窗右列的折行宽度账。
_DIALOG_PAD_X = 12
_DIALOG_PAD_Y = 8

# 面板四个区块之间的间距: 汇总卡 -> 筛选栏 -> 表格 -> 趋势图, 每处都是
# _BLOCK_GAP。Web 面板那边区块顺序不同(卡片 -> 趋势图 -> 筛选框 -> 表格), 没有
# 一一对应的 margin 可对齐, 所以这里取一个自己的统一值: 三处同一个数,
# 区块之间节奏才匀。改这个数会同时改动三处, 测试 _budget() 跟着走。
#
# §177 从 4 提到 16。4 是缺陷, 而且缺陷得比表单改前更明显: 表格自己的
# 视觉行间隙是 16px —— 行高 _ROW_H=32, 而表格字体(_FONT_UI, Segoe UI
# Variable Text 9)的 linespace 实测 16px, 文字在行里垂直居中, 于是相邻
# 两行**文字**之间空着 16px; 区块边界只有 4px, 是最窄那条行边界的四分之
# 一。用户把「表格 -> 趋势图」读成表格又多了几行, 没有人会把它当成另一
# 个区块的开始 —— 而那里确实换了控件类型(表格 -> 画布)。
#
# 为什么是 16: 行距的一半(_ROW_H // 2), 与 _FORM_BLOCK_GAP 同一个数。
# 两处不是"不巧相等", 是同一把尺的同一个输出: 表格行高 _ROW_H 与表单行距
# _FORM_ROW_PITCH 都是 32(§155/§158 定下的"全程序一把尺"), 一半就是 16。
# 写成 15 或 17 都是按感觉调数 —— 行高一改这个数必须跟着走。
#
# 外部参照(反编译 AIDA64 Engineer 5.20 的二进制 DFM: 脱壳后 63 个窗体、
# 1986 个对象, 兄弟间隙全量统计见 HANDOFF §177): 窗体根级子控件之间的
# 区块间隙与**同一窗体自己的行间隙相等**(比例 1.0)是常态而不是例外 ——
# Form_CPUID 9/9、Form_CacheMemBenchSuite 25/25、Form_GPGPUBenchSuite
# 15/15、Form_DRAMTimings 15/15; 唯一成规模的"内容区 -> 按钮行"形态
# (TTabControl -> TButton)量到 6px, 而那个程序的行间隙是 7px。也就是
# 说 AIDA64 没有任何一处区块间隙小于自己的行间隙。我们改前是 4/16 =
# 0.25, 是全程序最难看的一处。
#
# 代价是纵向预算: 三处区块间隙各涨 12px, 账面 640 -> 676,
# _PANEL_MIN_H 跟着 644 -> 680(账面与保底之间那 4px 的差不变)。
# 趋势图与状态区之间那一处仍是 _SPARK_GAP(10): 它对着 Web 面板的
# .sparkwrap{margin:0 0 10px}, 有自己的跨面参照, 不并进这个数。
_BLOCK_GAP = 16
# 同一行里相邻控件之间的横向间隙: 筛选栏的"筛选:" -> 输入框 ->
# "显示 N/T 行" -> 两个按钮, 以及详情窗底部那三个按钮。Web 面板没有这
# 样的一行(它的筛选器只有一个 #q 输入框), 没有一一对应的 margin 可对齐,
# 所以和 _BLOCK_GAP 一样取托盘自己的统一值; 外部参照是反编译 AIDA64
# Engineer 5.20 量到的按钮<->按钮 gap 6px(§159)。
# 每个间隙只许有一个属主: 左边的元素不声明自己的右边距, 右边的元素用
# padx=(_CTL_GAP, 0) 声明它左边那一份。原来筛选栏的输入框写的是
# padx=6(左右都声明), 与右边 Label 的 (6, 0) 叠成了 12px —— 同一行四个
# 间隙实测 6/12/6/6; 详情窗三个按钮更干脆, 12/12。§162 收成一律 6,
# TrayPanelStatusFloor.test_the_filter_row_gaps_are_all_one_number 量着盯。
_CTL_GAP = 6
# 汇总卡内部左右内边距, 和 Web 面板 .card{padding:9px 16px} 的左右 16px
# 对齐。原来左右是 9, 而浏览器里文字离卡的左右边缘是 16px —— 托盘这边
# 标签贴着卡边, 显得挤。(这句注释从前还写着"上下那半边早就按 9px 对齐了",
# 那是假的: 纵向当时是 5/3, §159 才真对齐。)
# 卡片横向余量足: 六张卡等分, 最窄 650px 窗口下每张仍有
# 99px, 减去 2x16 还剩 67px, 而最宽的标签("GPU 进程")只要 53px。
_CARD_PAD_X = 16
_ROW_ALT_TAG = "rowalt"
# Win11 的 UI 字体是 Segoe UI Variable Text; 老系统只有 Segoe UI。都缺
# (精简安装 / 远程桌面会话)退 Tahoma —— 比 Tk 默认那身更像原生控件。
# 机器上到底装了哪个, 由 _rebuild_fonts() 在 Tk 就绪后查出来填上。
_FONT_UI_SPEC = ("Segoe UI Variable Text", 9)
_FONT_UI = _FONT_UI_SPEC
_FONT_UI_BOLD = (_FONT_UI_SPEC[0], _FONT_UI_SPEC[1], "bold")
_FONT_NUM = ("Consolas", 12)
_FILTER_HINT = "筛选进程名或 PID (/ 聚焦, Esc 清空)"
# 列名只有一份, 在 gpu_monitor.COL_LABELS: 托盘 / Web / CLI 三个界面
# 一起用它。这里以前自己抄了一份字典, 改列名漏一处就三张脸。
_COL_LABELS = COL_LABELS


def sort_button_text(state):
    """面板"复原排序"按钮的文案。

    默认档(auto)没有对应表头, 点过某列后就回不来; 这个按钮就是回头
    路。默认档时说明当前就是三面同序的活动量排序, 单列档时提示能
    一键复原。
    """
    col = (state or {}).get("col")
    if col == "auto":
        return "排序: 活动量(默认)"
    return "复原到自动(%s)" % _COL_LABELS.get(col, col)


def pause_button_text(paused):
    """托盘菜单"暂停/恢复"项的文案, 跟着当前是否暂停翻转。

    静态写死"暂停监控"会指错: 用热键停过之后, 悬停已显示 [已暂停],
    菜单却还写"暂停监控", 用户不确定当前状态, 再点一下还以为是"暂停",
    其实是"恢复"。和下面"模式: X"那行一样用动态文案, 让这一项变成
    "点了会发生什么"的准确提示。
    """
    return "恢复监控" if paused else "暂停监控"


# Shell_NotifyIcon 的 szTip 是 TCHAR[128]: 超过 127 个字符的话,
# 整条悬停提示会直接不显示, 而不是被截断。用户看到的就是
# "鼠标停上去什么都没有", 还以为监控挂了。
_TIP_MAX = 127


def fit_tip_title(base, suffix=""):
    """把悬停提示压进 127 个 UTF-16 码元, 优先砍显卡名那一行。

    超长时先砍最后一行(显卡名最长也最不要紧), 占用率和生效策略
    两行必须留住; 砍到放不下再做硬截断。
    """
    title = base + suffix
    if _utf16_len(title) <= _TIP_MAX:
        return title
    head, sep, tail = base.rpartition("\n")
    if sep and tail:
        room = _TIP_MAX - _utf16_len(head) - _utf16_len(sep) \
            - _utf16_len(suffix)
        if room >= 4:
            title = head + sep + _ellipsize(tail, room) + suffix
            if _utf16_len(title) <= _TIP_MAX:
                return title
    # 硬截断也按码元砍: 从中间折断代理对会单留一个孤子代理,
    # Windows 端只看得到一个无效字符
    out, used = "", 0
    for ch in title:
        w = _utf16_len(ch)
        if used + w > _TIP_MAX:
            break
        out += ch
        used += w
    return out


def _row_pid(vals):
    """从一行渲染好的 values 里取 PID, 取不到给 None。

    占位行("还没有采样到数据"那一行)的 PID 列是 "-", 前端 UI 上它和
    真行长得一样。不挡这一下, "回车进详情"会拿 "-" 去建详情窗,
    "永不迁移"会把 "-" 写进 config.json 的排除名单。
    """
    if not vals:
        return None
    try:
        text = str(vals[1]).strip()
    except (TypeError, IndexError):
        return None
    return int(text) if text.isdigit() else None


def _sel_item(tree):
    """当前选中行的 item id; 没有选中或控件不返回序列时给 None。

    ttk.Treeview 的 selection() 在真 Tk 下返回 tuple; 测试替身与
    MagicMock 不一定有这个方法, 所以不许它把调用方带崩。
    """
    try:
        sel = tree.selection()
    except (AttributeError, TypeError):
        return None
    if not isinstance(sel, (tuple, list)) or not sel:
        return None
    return sel[0]


def _reselect_pid(tree, pid):
    """重新渲染后把选中项还给 pid 那一行。

    刷新是每秒一次的 tree.delete + tree.insert, 选中态每次都跟着被
    清空 —— 于是用键盘上下键选择时, 光标每秒被踢回起点, 键盘导航
    根本用不了。这里按进程身份(PID)而不是行号找回选中项: 排序一变
    行号就全变, PID 才是用户心里盯着的那个东西。
    """
    if pid is None:
        return False
    try:
        kids = tree.get_children()
        if not isinstance(kids, (tuple, list)):
            return False
    except (AttributeError, TypeError):
        return False
    for iid in kids:
        try:
            vals = tree.item(iid, "values")
        except (AttributeError, TypeError):
            return False
        if _row_pid(vals) == pid:
            tree.selection_set(iid)
            try:
                tree.focus(iid)
                tree.see(iid)
            except (AttributeError, TypeError):
                pass
            return True
    return False


def _row_num(vals, idx, bad=0.0):
    """把表格单元格("45.2%" / "120")还原成 float, 缺列或脏值一律 0.0。

    详情窗要的是"点击那一行"的读数, 而行是以渲染好的字符串存着的;
    直接 float() 会把 "45.2%" 和缺列两种情况一起抛, 详情窗就开不出来。

    排序那一侧原来自己写了一份 `str(v).replace("%","").replace(" MB","")`,
     .rstrip("%") 管不了嵌在中间的单位。口径只有一份: 这里既服务详情窗,
    也服务点表头排序 —— 两处对同一列给出两种读数的规矩不可接受。
    """
    try:
        return float(str(vals[idx]).strip().rstrip("%").replace("MiB", "")
                     .replace("MB", ""))
    except (IndexError, ValueError, AttributeError):
        return bad


# clam 是 Windows 内置主题里唯一肯整体改色的一个
_DARK_THEME = "clam"


def _heat_color(cls):
    """热度类 -> 颜色。空类用正文色, 免得汇总数一排三种灰。"""
    return _HEAT_COLOR.get(cls, _FG)


_TIP_DELAY_MS = 500        # 停多久才弹: 一扫而过不该弹泡
_TEXT_PX_FONT = [None]


def _ctl_h(master, cls, **kw):
    u"""控件在**当前字体/主题**下的自然高度。

    _row_ipady 要按控件高度反推行距, 而控件没建出来之前量不到 ——
    winfo_reqheight 得有一个真窗口。这里在调用方给的 master 上建一个
    量完就收掉, 不进事件循环也不显示。

    master 必须由调用方传进来, 不能自己 tk.Tk(): 整个进程只允许有
    一个 Tcl 解释器(见 _ui_main 与 TraySingleInterpreter), 每次量
    高度都新建一个 root 会把那条契约打破, 还会真的多开解释器。

    字体是运行时才知道的(_rebuild_fonts 按系统主题换), 所以不能
    写成常量表: 硬编码 21/27 会在换主题后悄悄对不上。
    """
    w = cls(master, **kw)
    w.grid()
    master.update_idletasks()
    h = int(w.winfo_reqheight())
    w.destroy()
    return h

def _row_ipady(widget_h):
    u"""控件自然高度 -> grid 的 ipady, 让这一行正好 _FORM_ROW_PITCH 高。

    行距对不上是因为控件自然高度各不一样(Label 23 / Entry 21 /
    Checkbutton 27 / 名单 Text 43), 而以前给 grid 的是裸 pady=2。

    pady 不行、必须用 ipady: grid 里相邻两行的间距 = 上一行的 pady
    下 + 下一行的 pady 上。控件高不一时这个和算不出来统一值 ——
    实测按控件各算一份 pad 之后, 输入行 -> 勾选行那道交界仍然是
    29px, 比两边都窄 2px(§155 的遗留粗糙点)。

    ipady 是控件自己的内边距, 长在控件身上: Entry 21 + ipady 5 =
    31px, Checkbutton 27 + ipady 2 = 31px。行高因此由控件直接
    决定, 不依赖邻居, 交界处也不会差。文字仍在控件里居中。

    控件本身就比目标行距高时(名单 Text 三行 43px)返回 0 ——
    压不动, 也不该压; 那一行由控件自己的高度说话。
    """
    slack = _FORM_ROW_PITCH - int(widget_h)
    if slack <= 0:
        return 0
    return slack // 2


def _fit_text(text, avail_px):
    u"""放不下就二分截断加省略号; 放得下原样返回。

    底部状态行和筛选栏的 "显示 N/T 行" 都用它: 两处都是每秒刷一次的
    长文本, 而 Tk 的 Label 不会自己截 —— side=left 下超宽被 pack 压缩
    (右边的内容直接看不见), fill=x 下超宽被右沿切掉。二分而不是逐字符
    退: 这两处每秒各跑一次, O(n^2) 的逐字量宽度是白烧 CPU。
    """
    if avail_px <= 0 or _text_px(text) <= avail_px:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _text_px(text[:mid] + u"…") <= avail_px:
            lo = mid
        else:
            hi = mid - 1
    return (text[:lo] + u"…") if lo else u"…"


def _text_px(text):
    u"""字符串在面板正文字号下占多少像素。

    底部状态行要知道自己放不放得下, 而 Tk 的 Label 只会闷头画到被
    裁为止 —— 问不出"你需要多宽"以外的信息。拿 Font.measure 量一遍
    比事后再看截没截靠谱。

    Font 对象缓存起来: 这一行每秒刷一次, 而 ttk 的字体在主题切换时
    会整个换掉(_rebuild_fonts 里 theme_use), 所以缓存的是"当前字体
    对应的那个 Font", 换主题时靠 _FONT_UI 这个 spec 变了来自动作废。
    量不了(没有 Tk 实例: 导入期 / 单测替身环境)时返回 0, 让调用方走
    "不截断"那条路 —— 宁可少截一次, 也不能抛出来把刷新链打断。
    """
    global _TEXT_PX_FONT
    font = _TEXT_PX_FONT[0]
    if font is None:
        try:
            font = tkfont.Font(font=_FONT_UI)
        except Exception:
            return 0
        _TEXT_PX_FONT[0] = font
    try:
        return font.measure(text)
    except Exception:
        return 0


def _clip_to_px(text, max_px):
    """把字符串裁到 max_px 像素宽, 裁不动的地方用省略号收尾。

    §189 把列宽按内容量重排之后, 长进程名(实测 232px)在 1040/900/722/650
    四档窗宽下**全部被裁** —— 列宽本身是够的(所有列都在视口内, §191),
    裁的是**文字**。

    更正上一轮的判断: 按正确顺序建面板(root -> _apply_fluent_theme ->
    Treeview)之后抓屏量墨迹, Treeview **不会**把超宽文字画到隔壁列里
    —— 它自己在列界内硬切("M"*40 量宽 440px, 墨迹止于 x=191.8, 列右界
    202; pid 列一个像素都没被改动)。上一轮"两列叠字"的结论是探针把
    _apply_fluent_theme 跑在 tk.Tk() 之前、字体没落到真 root 上造成的
    假象。真缺陷是**硬切**: 名字齐刷刷断在一个字中间, 没有任何提示说
    它被截过 —— 用户看到的进程名是半个, 却查不出是哪半个。

    Tk 的 Treeview 没有 text-overflow 这类东西, 省略号只能自己拼。
    这里按像素量, 不按字符数: 中文一个字两个列宽, 拉丁一个(见
    _ellipsize_disp 的同一把尺), 拿字符数裁会差一倍。

    量不出来时(没有 Tk 实例)返回原文 —— 宁可多画一截, 也不能把整列
    名字清空。
    """
    if not text:
        return text
    if max_px <= 0:
        return ""
    text_px = _text_px(text)
    if text_px:
        # 量得出来: 按像素裁。
        if text_px <= max_px:
            return text
    else:
        # 量不出来(没有 Tk 实例): 走按显示列宽估的退化路径。
        # 这一步也得先判"装不装得下" —— 否则短名字(装得下的)也会被
        # 裁上省略号, 反而比不裁更糟。
        return _clip_to_cols(text, max_px)
    # 省略号本身占位。用 U+2026(单个 …), 与 _fit_text 同一个字形:
    # ASCII 的三个点要 3 个字符宽(实测 11px), … 只占一个(~5px) ——
    # 同样预算下能多留一倍的名字。
    ell = u"…"
    ell_px = _text_px(ell)
    if not ell_px:
        return _clip_to_cols(text, max_px)
    budget = max_px - ell_px
    if budget <= 0:
        return ell
    out = ""
    used = 0
    for ch in text:
        w = _text_px(ch)
        if used + w > budget:
            break
        out += ch
        used += w
    return out + ell


def _clip_to_cols(text, max_px):
    """量不出像素时按显示列宽裁(中文 2 列, 其余 1 列)。

    这是 _clip_to_px 的退化路径, 只在**没有 Tk 实例**时走(单测替身、
    导入期)。1 列按 7px 估(9pt 的 Segoe UI 拉丁字母宽约 6~7px),
    中文 2 列按 14px 估。
    """
    import unicodedata
    ell = u"…"
    # 先判"装不装得下": 装得下就原样返回, 不加省略号 ——
    # 否则短名字(本来好好的)也会被裁, 反而比不裁更糟。
    cols = 0
    for ch in text:
        if unicodedata.category(ch) in ("Mn", "Me", "Cf"):
            continue
        cols += 2 if unicodedata.east_asian_width(ch) in "WF" else 1
    if cols * _COL_PX_EST <= max_px:
        return text
    # 省略号占 1 列(U+2026 是单个字符)。
    budget_cols = max(0, int(max_px // _COL_PX_EST) - 1)
    if budget_cols <= 0:
        return ell
    out = ""
    used = 0
    for ch in text:
        if unicodedata.category(ch) in ("Mn", "Me", "Cf"):
            out += ch
            continue
        w = 2 if unicodedata.east_asian_width(ch) in "WF" else 1
        if used + w > budget_cols:
            break
        out += ch
        used += w
    return out + ell


def _tree_col_px(tree, col):
    """某一列的**文字可用**像素宽 (列宽减去单元格内边距)。

    Treeview 的 column width 是整个单元格宽, 文字实际能用的还要减掉
    左边那道内边距。**两侧不对称**: 左边实测 10.7px(见
    _TREE_CELL_PAD_X 的注释), 右边没有对称留白 —— Treeview 自己会把
    超宽文字裁在列界内, 只留 2px 防最后一个字贴边被切半笔。按对称
    算会白扔 10px 的名字。减不下就当 0 —— 调用方据此"不裁"。
    """
    try:
        width = int(tree.column(col, "width"))
    except Exception:
        return 0
    if width <= 1:
        return 0
    # 左内边距 + 右侧安全余量。左边是实测的 10.7px(取 12 留一点富余),
    # 右边 Treeview 自己会裁, 只留 2px 防最后一个字贴边被切半笔。
    # 不把左右当成对称留白: 实测右边没有那个留白(墨迹可以画到列右界
    # 前 1px), 按对称算会白扔 10px 的名字。
    pad = _TREE_CELL_PAD_X + _TREE_CELL_PAD_RIGHT
    avail = width - pad
    return avail if avail > 0 else 0


def _reclip_tree_names(tree, full_names):
    """按**当前** name 列宽重新裁一遍已插入的行(§192)。

    列宽会随窗口变(§191 的 <Configure>), 而插入时裁过的名字是按
    **那一刻**的列宽算的: 窗口拖窄之后列宽小了一圈, 行里的名字还是
    按老宽度裁出来的结果 —— 装不下, Treeview 就在列界内再硬切一刀,
    于是省略号也没了(§192 修的那个症状)。拖宽也一样: 名字还是那个
    短名, 白白浪费一截。

    所以原始名字要留着(按 pid 索引), 列宽一变就重裁一次。
    问不到列宽就什么都不做(裁不动比裁错好)。
    """
    name_px = _tree_col_px(tree, "name")
    if not name_px:
        return
    for iid in tree.get_children():
        try:
            vals = tree.item(iid, "values")
        except Exception:
            continue
        if not vals or len(vals) < 2:
            continue
        full = full_names.get(str(vals[1]))
        if not full:
            continue
        new = _clip_to_px(full, name_px)
        if new and new != vals[0]:
            try:
                # **不能用 tree.set(iid, "values", ...)**: ttk 的 set 把
                # 第二参当**列名**传下去("values" 不是列名) —— 抛
                # TclError: Invalid column index "values"。而 except
                # 把异常吞了, 于是重裁看着跑了, 其实一个字都没改:
                # 名字还是按老宽度裁的, 装不下就画到隔壁列里去。
                # 改 item(values=...): 整行值一起写回去。
                tree.item(iid, values=(new,) + tuple(vals[1:]))
            except Exception:
                pass


_TIP_WRAP_PX = 320          # 弹泡内容折行宽度, 比面板还宽就没意义了
# 弹泡内容的内边距, 以及它离宿主控件/屏幕右缘的间隙。汇总卡 tooltip
# 与表头列头 tooltip 是同一套视觉, 却各写了一份裸数字(8/6/4/8):
# 两处副本早就漂开也不会有人发现, 因为没有一条守卫同时看这两份。
_TIP_PAD_X = 8              # 弹泡内容左右内边距
_TIP_PAD_Y = 6              # 弹泡内容上下内边距
_TIP_GAP_Y = 4              # 弹泡与所属控件之间的纵向间隙
_TIP_EDGE_GAP = 8           # 弹泡离屏幕右缘的最小间隙
_DETAIL_WRAP_PX = 345        # 详情窗右列折行宽度, 见 _detail_build 注释
# 详情窗窗高下限: 8 行的常规形态。gone 分支多插一行, 窗高改成按内容
# 现算(见 _detail_build 收尾), 这个数只是"常规形态别比现在更矮"。
# 取 316 而不是 320: 316 就是常规形态的账面高度(8x32 + pady 8x2 +
# 按钮行 8x2 + 28)。写 320 的话多出的 4px 没有去处 —— 表单框不
# expand, 松弛沉到按钮行下方, 下边距变成 12 而上边距是 8。与设置窗
# 那 20px 是同一处毛病, 只是小一号(§184 一起修)。
# 详情窗按钮行上下的留白。必须等于 _DIALOG_PAD_Y(§169): 「表单内容底 ->
# 按钮行顶」这段视觉间隙, 设置窗那边就是 _DIALOG_PAD_Yx2(两个表单框
# 都不 expand, 窗高保底的松弛改落按钮下方, 见两处 pack 的注释), 这里
# 写 6 就比设置窗窄 2px, 两个对话框来回切换时看得见。顺带把上下边距
# 修成 8/8 对称(原来是上 8 下 6)。
_DETAIL_BTN_PAD_Y = 8       # 详情窗按钮行上下的留白
_DETAIL_MIN_H = 316
# 设置窗窗高下限, 与 _DETAIL_MIN_H 同一套语义: 常规形态的账面高度,
# 真实窗高按内容现算(见 _settings_build 收尾)。原来这里没有常量,
# geometry 直接写死 "460x536" —— 而内容是 516, 多出来的 20px 全落在
# 保存键下方: 上边距 _DIALOG_PAD_Y=8、下边距 28, 同一个窗上下差
# 20px。详情窗那边早就改成按内容现算(§169), 设置窗没跟上。
_SETTINGS_MIN_H = 516


def _bind_tip(widget, text):
    """给 Tk 控件挂原生 tooltip (Enter 弹 / Leave 收)。

    Tk 的 Label 没有 tooltip 属性, 汇总卡又是"标签 + 数字"两个 Label
    拼的, 光看那两样分不清"占用取最忙进程"和"显存取跨适配器求和"
    的区别。Web 端用 title 属性就有了, 托盘这边自己实现一个, 两边
    文案从 panel_summary 同一份取。
    """
    if not text:
        return
    state = {"win": None, "after": None}

    def _hide(_event=None):
        if state["after"] is not None:
            try:
                widget.after_cancel(state["after"])
            except Exception:
                pass
            state["after"] = None
        win = state["win"]
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass
            state["win"] = None

    def _show(_event=None):
        if state["win"] is not None or not widget.winfo_exists():
            return
        win = tk.Toplevel(widget)
        state["win"] = win
        try:
            win.wm_overrideredirect(True)
            win.wm_attributes("-topmost", True)
            win.configure(bg=_LINE)
            lab = tk.Label(win, text=text, bg=_PANEL_BG, fg=_FG,
                           font=_FONT_UI, justify="left",
                           wraplength=_TIP_WRAP_PX,
                           padx=_TIP_PAD_X, pady=_TIP_PAD_Y)
            lab.pack()
            widget.update_idletasks()
            x = widget.winfo_rootx()
            y = (widget.winfo_rooty() + widget.winfo_height()
                 + _TIP_GAP_Y)
            # 弹泡超出屏幕右缘时收回内侧: 汇总卡在窗口右侧, 面板又常
            # 常贴着屏幕右边放, 不收敛的话 tooltip 整个开在视口外。
            w = win.winfo_reqwidth()
            sw = win.winfo_screenwidth()
            if x + w + _TIP_EDGE_GAP > sw:
                x = max(0, sw - w - _TIP_EDGE_GAP)
            win.wm_geometry("+%d+%d" % (x, y))
        except Exception:
            _hide()

    def _schedule(_event=None):
        if state["win"] is not None:
            return
        _hide()
        state["after"] = widget.after(_TIP_DELAY_MS, _show)

    widget.bind("<Enter>", _schedule)
    widget.bind("<Leave>", _hide)
    widget.bind("<ButtonPress>", _hide)
    return state


def _bind_tree_tip(tree, col, text, cell_of=None):
    """给 ttk.Treeview 的某一列挂悬停解释(表头) / 全名(数据格)。

    Treeview 的列头不是独立 widget, 拿不到可以直接绑 Enter 的东西;
    heading 名称之外的整个表头区都要经过一次 Motion 分发。鼠标移进
    列头时才弹, 移开即收, 与卡片 tooltip 同一套延迟。

    原来的版本只查 identify_column, **不查区域**: 鼠标停在数据行上
    (同一列的格子) 也会弹列头那句解释 —— 用户想看某个数字是什么
    意思, 弹出来的却是"进程名"的解释, 而真正想要的信息(被省略号
    截掉的全名)反而没有。所以这里按 identify_region 分流:
    表头 -> 列头解释; 数据格 -> cell_of(row_values) 的返回文本。

    cell_of 收的是**整行 values**(不是单元格文本): 名字列存的是裁过的
    短名, 全名只有调用方按 pid 查得到(见 _refresh_tree 的 _full_names)。
    """
    if not text and cell_of is None:
        return
    state = {"win": None, "after": None, "col": col, "pending": None}

    def _hide(_event=None):
        if state["after"] is not None:
            try:
                tree.after_cancel(state["after"])
            except Exception:
                pass
            state["after"] = None
        win = state["win"]
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass
            state["win"] = None

    def _show(_event=None):
        if state["win"] is not None or not tree.winfo_exists():
            return
        body = state["pending"] or text
        if not body:
            return
        try:
            win = tk.Toplevel(tree)
            state["win"] = win
            win.wm_overrideredirect(True)
            win.wm_attributes("-topmost", True)
            win.configure(bg=_LINE)
            tk.Label(win, text=body, bg=_PANEL_BG, fg=_FG,
                     font=_FONT_UI, justify="left",
                     wraplength=_TIP_WRAP_PX,
                     padx=_TIP_PAD_X, pady=_TIP_PAD_Y).pack()
            # 列头没有现成 bbox: 取列在表内的 x 偏移, y 贴表格顶边。
            # 数据格有 bbox(单元格矩形), 用它定位到光标所在行。
            box = state.get("box")
            if box:
                x = tree.winfo_rootx() + box[0]
                y = tree.winfo_rooty() + box[1] + box[3] + _TIP_GAP_Y
            else:
                x = tree.winfo_rootx() + (tree.column(col, "width") or 0)
                y = tree.winfo_rooty()
            w = win.winfo_reqwidth()
            sw = win.winfo_screenwidth()
            sh = win.winfo_screenheight()
            if x + w + _TIP_EDGE_GAP > sw:
                x = max(0, sw - w - _TIP_EDGE_GAP)
            if y + win.winfo_reqheight() + _TIP_EDGE_GAP > sh:
                y = max(0, sh - win.winfo_reqheight() - _TIP_EDGE_GAP)
            win.wm_geometry("+%d+%d" % (x, y))
        except Exception:
            _hide()

    def _motion(event):
        ident = tree.identify_column(event.x)
        if not ident.startswith("#"):
            state["pending"] = None
            _hide()
            return
        try:
            idx = int(ident[1:]) - 1
        except ValueError:
            state["pending"] = None
            _hide()
            return
        if idx < 0 or idx >= len(cols_all):
            state["pending"] = None
            _hide()
            return
        cid = cols_all[idx]
        if cid != col:
            state["pending"] = None
            _hide()
            return
        # 区域分流: 列头区弹解释, 数据行弹全名/单元格释义, 别的一概不弹。
        region = tree.identify_region(event.x, event.y)
        body, box = None, None
        if region == "heading":
            body = text
        elif region == "cell" and cell_of is not None:
            iid = tree.identify_row(event.y)
            if iid:
                try:
                    vals = tree.item(iid, "values")
                except Exception:
                    vals = None
                if vals:
                    body = cell_of(vals)
                    box = tree.bbox(iid, ident)
        if not body:
            state["pending"] = None
            _hide()
            return
        # 已经在弹同一行的同一个提示就不重来(每秒重画会把 after 冲掉)
        if state["win"] is not None and state["pending"] == body:
            return
        if state["after"] is not None and state["pending"] == body:
            return
        state["pending"] = body
        state["box"] = box
        if state["after"] is not None:
            try:
                tree.after_cancel(state["after"])
            except Exception:
                pass
        state["after"] = tree.after(_TIP_DELAY_MS, _show)

    cols_all = tuple(tree.cget("columns"))
    tree.bind("<Motion>", _motion, add=True)
    # 窗口一关, 弹泡不能留在屏幕上: 面板 destroy 时 Toplevel 子窗会
    # 跟着走, 但 after 链不会, 这里补一次兜底。
    tree.bind("<Leave>", _hide, add=True)
    state["hide"] = _hide
    return state


def _rebuild_fonts():
    """按机器上真装了的字体挑 UI 字族(没有 Tk 解释器时保持首选值)。

    模块导入阶段就有一堆代码引用 _FONT_UI, 那时还没有 Tk 实例; 这个函数
    只在 _apply_fluent_theme() 里被调用(面板窗口已经建出来了), 所以查询
    失败只需保持首选值, 不能崩 —— 首选值 Tk 自己会替换, 最多字形不同。
    """
    global _FONT_UI, _FONT_UI_BOLD
    try:
        have = {f.lower() for f in tkfont.families()}
    except Exception:
        return
    # 字体换了, _text_px 缓存的那个 Font 也跟着作废: 不然底部状态行
    # 拿旧字体的度量去截新字体的文本, 截多截少都是错的。
    _TEXT_PX_FONT[0] = None
    fam = next((c for c in ("Segoe UI Variable Text", "Segoe UI", "Tahoma")
                if c.lower() in have), None)
    if fam and fam != _FONT_UI[0]:
        _FONT_UI = (fam, _FONT_UI[1])
        _FONT_UI_BOLD = (fam, _FONT_UI_BOLD[1], _FONT_UI_BOLD[2])


def _apply_fluent_theme():
    """给 ttk 刷 Fluent(Windows 11)皮肤; 主题不可用就保持默认。

    clam 是 ttk 内置主题里唯一肯整体换色的一个, 别的主题只吃几个属性,
    刷完一半新一半旧。配色全部来自 _PALETTE, 深浅两套通用。
    """
    _rebuild_fonts()
    style = ttk.Style()
    try:
        style.theme_use(_DARK_THEME)
    except tk.TclError:
        return
    style.configure(".", background=_BG, foreground=_FG,
                    fieldBackground=_PANEL_BG, troughColor=_BG,
                    selectBackground=_SEL_BG, selectForeground=_FG,
                    bordercolor=_LINE, lightcolor=_PANEL_BG,
                    darkcolor=_PANEL_BG, insertcolor=_FG)
    # Win11 的行高点: 12px 数字留出上下呼吸, 也够着触摸目标的高度
    style.configure("Treeview", background=_PANEL_BG, foreground=_FG,
                    fieldbackground=_PANEL_BG, borderwidth=0,
                    rowheight=_ROW_H, font=_FONT_UI)
    style.configure("Treeview.Heading", background=_PALETTE["head"],
                    foreground=_MUTED, relief="flat",
                    padding=(_HEAD_PAD_X, _HEAD_PAD_Y),
                    font=_FONT_UI)
    style.map("Treeview.Heading",
              background=[("active", _PALETTE["hover"])])
    style.configure("TEntry", fieldbackground=_PANEL_BG, foreground=_FG,
                    bordercolor=_LINE, insertcolor=_FG)
    # Fluent 按钮: 扁平、留白大、悬停/聚焦才换色
    style.configure("TButton", background=_BTN_BG, foreground=_FG,
                    bordercolor=_LINE, focusthickness=0, padding=(10, 6))
    style.map("TButton", background=[("active", _BTN_HOVER)],
              focuscolor=[("focus", _ACCENT)])
    # 行按占用上色: 一眼看出谁在顶阈值
    for cls, color in _HEAT_COLOR.items():
        if cls:
            style.configure(f"heat.{cls}", foreground=color)


# DWM: Windows 11 的 Mica 背景 + 圆角窗口 + 深色标题栏。都是"能用就用":
# Win10 / 精简系统上 DwmSetWindowAttribute 直接失败, 界面照常是 Fluent 实心
# 配色 —— 材质是加分项, 不是可用性的前提。
_DWMWA_USE_IMMERSIVE_DARK_MODE = 20        # Win10 1809+: 深色标题栏
_DWMWA_WINDOW_CORNER_PREFERENCE = 33       # Win11 22000+: 圆角窗口
_DWMWA_SYSTEMBACKDROP_TYPE = 38            # Win11 22621+: Mica
_DWMWCP_ROUND = 2
_DWMSBT_MAINWINDOW = 2


def _apply_win11_chrome(root):
    """让窗口按 Win11 的形状 / 标题栏 / 材质亮出来。

    圆角: Tk 画不出圆角控件, 但窗口本身圆了, 整框一眼就是 Win11 的形。
    标题栏深浅: 深色主题下不给深色标题栏, 客户区和标题栏会割裂成两半。
    Mica 如实说: Tk 的客户区是不透明的, 墙纸透不出来, 所以这条只是向
    Windows 声明窗口材质类型; 真正看得见的是下面那张 Fluent 桌面底。
    留着它是为了将来不铺满的窗口(托盘气泡/详情窗)能直接吃到 Mica。
    """
    try:
        root.update_idletasks()
        hwnd = int(root.winfo_id())
        dwm = ctypes.windll.dwmapi
    except Exception:
        return

    def _put(attr, value):
        try:
            dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(value),
                                      ctypes.sizeof(value))
        except Exception:
            pass

    _put(_DWMWA_SYSTEMBACKDROP_TYPE, ctypes.c_int(_DWMSBT_MAINWINDOW))
    _put(_DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.c_int(_DWMWCP_ROUND))
    _put(_DWMWA_USE_IMMERSIVE_DARK_MODE,
         ctypes.c_int(1 if _PALETTE is _FLUENT_DARK else 0))
# 经典(tk)控件不吃 ttk 主题: 不显式配色, 设置窗/详情窗就是系统默认的
# 浅色窗, 和深色面板并排像两个程序。按 winfo_class 分类配色, 认不出的
# 类只给底/前景, 不猜它支持什么选项 —— 硬塞不支持的选项真 tk 会 TclError。
_CLASSIC_BASE = {"bg": _BG, "fg": _FG}
_CLASSIC_FLUENT = {
    "Frame": {"bg": _BG},
    "Label": {"bg": _BG, "fg": _FG},
    # Fluent 按钮: 扁平、白底, 悬停才换浅一档(深色主题由 palette 决定)
    "Button": {"bg": _BTN_BG, "fg": _FG,
               "activebackground": _BTN_HOVER, "activeforeground": _FG},
    "Checkbutton": {"bg": _BG, "fg": _FG, "activebackground": _BG,
                    "activeforeground": _FG, "selectcolor": _PANEL_BG},
    "Entry": {"bg": _PANEL_BG, "fg": _FG, "insertbackground": _FG,
              "selectbackground": _SEL_BG, "selectforeground": _FG},
    "Text": {"bg": _PANEL_BG, "fg": _FG, "insertbackground": _FG,
             "selectbackground": _SEL_BG, "selectforeground": _FG},
    "Menu": {"bg": _PANEL_BG, "fg": _FG, "activebackground": _SEL_BG,
             "activeforeground": _FG},
}


def _darken_tree(root):
    """把经典 tk 窗口连同子孙刷成面板的深色 Palette。

    面板 (_panel_build) 是一个控件一个控件显式配色的; 设置窗和详情窗
    走的是同一条 UI 线程、同一个深色审美, 逐个再写一遍既啰嗦又会漏,
    所以按类统一刷。单个控件 configure 失败(个别 Tk 版本选项集不同)
    只跳过它, 不能带崩整窗。
    """
    stack = [root]
    while stack:
        w = stack.pop()
        stack.extend(w.winfo_children())
        try:
            w.configure(**_CLASSIC_FLUENT.get(w.winfo_class(),
                                            _CLASSIC_BASE))
        except tk.TclError:
            pass


def _icon_rgba(cls):
    """热度类 -> PIL 要的 RGBA 元组。

    图标原来自己存了一套 RGB, 和表格/汇总卡的十六进制色对不上, 同一个数
    在托盘和面板里会显出两种热度; 现在都从 _HEAT_COLOR 换算。
    """
    hexed = _heat_color(cls).lstrip("#")
    return (int(hexed[0:2], 16), int(hexed[2:4], 16),
            int(hexed[4:6], 16), 255)


def _bold_font(size):
    """按可用性挑一个粗体字模; 都没装才退 PIL 内置位图字。

    只认 arialbd 的机器(精简版/部分英文版 Windows 可能没装)会落到 load_default(),
    那是个 11px 左右的位图字, 缩到 16x16 任务栏后数字糊成一团。
    依次试 Segoe UI Bold(系统自带)和微软雅黑粗体, 再退内置。
    """
    for name in ("arialbd.ttf", "segoeuib.ttf", "msyhbd.ttc"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _load_ui_state():
    """读 panel_ui.json, 任何不对都退回"没存过"。

    这文件是人也能改的: 存成 `[]` / `"abc"` / `123` 都是合法 JSON,
    `widths` 写成列表、`geometry` 写成数字也同样合法。老代码拿到手就
    `.get(...)`, 顶层不是对象当场 AttributeError, 被 _panel_build 的总
    except 吞掉之后 —— 窗口建一半扔下, 且每次点"打开实时面板"都照样炸,
    用户看到的就是"菜单点了没反应"。与其猜用户存了什么, 不如校验型状,
    不对就当没存过: 丢一次布局能忍, 面板从此打不开不能忍。
    """
    try:
        import json as _json
        with open(_UI_FILE, "r", encoding="utf-8") as f:
            ui = _json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(ui, dict):
        _dbg(f"panel_ui.json 顶层不是对象({type(ui).__name__}), 按默认布局打开")
        return {}
    if not isinstance(ui.get("geometry"), str):
        # 470 装不下: 卡片 68 + 筛选栏 32 + 表格 370(12 行) + 趋势图 46 +
        # 状态区 51 = 567, 缺口 97px。老默认值下 pack 把趋势图和底部两行
        # 压成 1px 高 —— 用户看不见, 而代码里 height=46 写得明明白白。
        # 实测临界值 585(趋势图底部还要留 10px 间距, 见 _SPARK_GAP):
        # 到这个高度底部两个 Label 才各拿到 23/21px 完整可见, 趋势图
        # 46px, 表格 12 行一行不少。取 590 留 5px 余量。
        ui["geometry"] = "1040x590"
    widths = ui.get("widths")
    if isinstance(widths, dict):
        # 列宽只收得下正数: 字符串和 None 会让 tree.column 抛 TclError
        ui["widths"] = {c: w for c, w in widths.items()
                        if isinstance(w, int) and not isinstance(w, bool)
                        and w > 0}
        # 还要夹住区间(§190): 正整数里 5000 与 1 都是"合法"的, 但前者
        # 把其余七列全推出视口, 后者把内容压成一个像素。越界的那些
        # 退回默认, 而不是整个存档丢掉 —— 丢掉会连用户拖得合理的
        # 那些列一起丢。
        # 夹住区间并守总量(§190)。存档的列宽是用户拖出来的, 但人也能
        # 手改这文件 —— 一个 name=5000 就能把八列全推出视口。
        ui["widths"] = _resolve_col_widths(
            ui["widths"], 1040 - 2 * _PANEL_PAD - 4,
            _DEFAULT_COL_WIDTHS)
    else:
        ui["widths"] = {}
    sort = ui.get("sort")
    if not isinstance(sort, dict):
        ui["sort"] = {}
    return ui


def _parse_geometry(text):
    """把 "1040x470+100+200" 拆成 (宽, 高, x, y); 形状不对返回 None。

    Tcl 只认这一种形状。手里这份是人也能够手改的文件, 存成 "abc" /
    "1040x" / "-10x-10" 一点都不奇怪; 直接喂给 root.geometry() 就是
    TclError, 被 _panel_build 的总 except 吞掉之后窗口建一半扔下 ——
    用户看到的是"打开面板点了没反应", 和崩溃长得一模一样。
    没有位置的那一半("1040x470")按 +0+0 算。
    """
    if not isinstance(text, str):
        return None
    head, sep, rest = text.strip().partition("x")
    if not sep or not head.isdigit() or not rest:
        return None
    cut = 0
    while cut < len(rest) and rest[cut].isdigit():
        cut += 1
    if not cut:
        return None
    w, h = int(head), int(rest[:cut])
    tail = rest[cut:]
    offsets = []
    while tail:
        sign = -1 if tail[0] == "-" else 1
        if tail[0] in "+-":
            tail = tail[1:]
        digits = ""
        while tail and tail[0].isdigit():
            digits += tail[0]
            tail = tail[1:]
        if not digits or len(offsets) == 2:
            return None
        offsets.append(sign * int(digits))
    return w, h, offsets[0] if offsets else 0, offsets[1] if len(offsets) > 1 else 0


# 表头高度。ttk.Treeview 的表头由 Treeview.Heading 的 padding 纵向值
# 线性决定: 实测 22 + 2 * padding_y, padding=(6,5) 时是 32px。
# (§141 记的“表头定死 38px、padding 改动无效”是错的: 那次量的
#  是 clam 主题没生效时的默认值。改 padding 表头高度会跟着变。)
# Web 的 th 实测 31px(§170 起 padding 8 + line-height 15 + 半条 border),
# 差 1px —— ttk 布局的底噪, 不追。
_TREE_HEAD_H = 32
# 表头的 padding(横向, 纵向)。纵向这个数就是表头高度的一半来源:
# 实测表头高 = 22 + 2 * _HEAD_PAD_Y, 所以改它等于改 _TREE_HEAD_H,
# 而 _PANEL_MIN_H 的账面上按 _TREE_HEAD_H 算 —— 三个数要么一起改,
# 要么有人盯着测试 test_the_window_floor_covers_the_table_header。
_HEAD_PAD_X = 6
_HEAD_PAD_Y = 5

# 面板的保底高度, 按各区块的**实测**请求高度加出来:
#   卡片 90 (pad _PANEL_PAD 8 + 内容 _CARD_H 66 + 间距 _BLOCK_GAP 16)
#   筛选栏 44 (28 + 间距 16)
#   表格 422 (12 行 x 32 + 表头 _TREE_HEAD_H + ttk 多留的 2px)
#   趋势图 46 + 间距 _SPARK_GAP 10
#   状态区 52
# 账面上是 676, 保底高度按老规矩留 4px(账面 640 时是 644), 所以 680。
# 那 4px 的来历: ttk.Treeview 在 12 行全展开时的请求高是 418 而不是
# 416(12x32+32), 多出 2px, 窗体自身再吃 2px, 账面与实测之间恒定差 4px。
# 这笔差 §14391ee 记过: 630 这个数就是少了这 4px, 底部状态区实测被 pack
# 压成 48px(需求 52), 第二行“会话累计”的下半截被切掉。
# 低于这个高度趋势图和底部两行会被 pack 压扁(老默认 470 实测压成
# 1px, 用户根本看不见); 行高 28 -> 32 之后 12 行从 336 涨到 384,
# 这个数必须跟着涨 —— TrayPanelStatusFloor.
# test_the_row_height_and_the_window_floor_move_together 钉死等式。
# §159 卡片纵向内边距 5/3 -> 9/9(对齐 Web .card{padding:9px 16px}), 卡片
# 56 -> 66, 账面 630 -> 640, 这个数跟着 634 -> 644。
# §177 _BLOCK_GAP 4 -> 16(为什么见那段注释), 三处间隙各涨 12px,
# 账面 640 -> 676, 这个数跟着 644 -> 680。
_PANEL_MIN_H = 680

# 窗口高度的上限: 用**真实工作区**(SPI_GETWORKAREA)的底边, 不再拿
# "屏幕高 - 固定预留"估。_PANEL_MIN_H 管"太矮挤爆内容", 这一条管
# "太高底部搬出屏幕" —— 同一处毛病的两个方向。
#
# 上一版写死 _PANEL_TASKBAR_RESERVE = 80(照着 48px 任务栏 + 32 余量),
# 两个方向都会错, 实测:
#   任务栏 60px(本机 120dpi): 上限比真实工作区少 20px —— 白白矮一截
#   任务栏 48px(800x600 小屏):  少 32px
#   任务栏 96px(平板模式):      多 16px —— 面板底部 16px 压到任务栏下面
#   任务栏 120px(超大图标):      多 40px
# 任务栏高度本身就随 DPI 缩放变(120dpi 下 60px, 175% 下约 84px), 任何
# 写死的"屏幕高 - N"都会在某个缩放下错。工作区是系统算好的那个数:
# 任务栏停在上/下/左/右、自动隐藏、多显示器, 都由它兜住。
#
# 没有这道上限时的老毛病: 用户在小屏上把窗口拉高过一次, panel_ui.json
# 就存下一个比屏幕还高的 geometry(现网实例存的是 1636x1050, 屏只有
# 1707x960), 之后每次开面板, 趋势图和底部两行状态整块在屏幕外 ——
# 和矮窗口被 pack 压扁是用户看得见的同一种"面板少了一半", 只是一个
# 向上一个向下。
_PANEL_TASKBAR_RESERVE = 80   # 只在**取不到**工作区时的退化预留
# 读档时判断"这个窗口还能不能抓回来"的最小可见宽/高(像素)。低于这个
# 尺寸, 用户在屏上既看不到标题栏也拖不动它 —— 和整个在屏幕外一样,
# 该退回默认位置。取 48 是按 Windows 标题栏按钮(最小 32px)再留一点
# 余量: 48px 的条带足够点到、也足够拖。
_MIN_GRAB_PX = 48


def _screen_work_area():
    """主屏工作区 (左, 上, 右, 下), 单位与 Tk 一致; 取不到返回 None。

    SPI_GETWORKAREA 给的是**主**显示器的工作区(多屏时不是并集, 这一点
    和 _screen_size 的虚拟桌面不同): 面板只开在主屏, 用主屏工作区收
    它的下界才对。任务栏停在哪一边都由系统扣掉。

    调用前必须已经 DPI aware —— 进程在 main() 里就设了
    SetProcessDpiAwarenessContext, 否则这里拿到的是缩放后的假坐标,
    和 Tk 的 winfo_screenheight 差一个系数(§192 的探针就栽在这上面)。
    非 Windows / 调用失败一律返回 None, 调用方退回固定预留。
    """
    try:
        import ctypes.wintypes as wt
        rect = wt.RECT()
        if not ctypes.windll.user32.SystemParametersInfoW(
                0x0030, 0, ctypes.byref(rect), 0):
            return None
        left, top = int(rect.left), int(rect.top)
        right, bottom = int(rect.right), int(rect.bottom)
    except Exception:
        return None
    if right - left <= 0 or bottom - top <= 0:
        return None
    return left, top, right, bottom


def _physical_screen_h():
    """物理屏幕高(像素); 拿不到返回 0。

    取 GetSystemMetrics(SM_CYSCREEN) 而不是工作区: 工作区会被任务栏
    扣掉, 而这里要的是"整块屏"用来和 Tk 的屏高对齐。
    """
    try:
        return int(ctypes.windll.user32.GetSystemMetrics(1))
    except Exception:
        return 0


def _work_area_in_tk(screen_h):
    """工作区换算到 Tk 的坐标系 (top, bottom); 拿不到返回 None。

    **两套坐标不是一回事**: SPI_GETWORKAREA 给的是 Win32 物理像素, 而
    Tk 的 winfo_screenheight 给的是它自己的像素。进程若真按每显示器
    DPI 声明了(run_tray 在第一个 Tk 窗口之前就调), 两者相等(本机实测
    都是 1080); 但只要声明晚了一步(被拒/老系统), Tk 报的屏高就会小于
    物理屏高, 直接拿物理工作区当上限, 面板会被压矮一大截 —— 实测差
    0.8 倍时 1020 的上限被当成 1020 而 Tk 世界里屏只有 864。

    所以按"screen_h / 物理屏高"换一次, 只在两者明显不等时才换(1px
    以内当相等, 免得缩放取整来回抖)。screen_h 由调用方传进来而不是
    在这里问 Tk: 这一层是纯函数, 才测得动。
    """
    area = _screen_work_area()
    if area is None:
        return None
    _left, top, _right, bottom = area
    phys_h = _physical_screen_h()
    if phys_h > 0 and screen_h > 0:
        ratio = float(screen_h) / float(phys_h)
        if abs(ratio - 1.0) > 1e-3:
            top = int(round(top * ratio))
            bottom = int(round(bottom * ratio))
    if bottom <= 0 or bottom <= top:
        return None
    return top, bottom


def _panel_ceiling(screen_h):
    """面板高度上限(窗口底边不得越过它)。工作区优先, 拿不到才退化。

    退化值 = 屏幕高 - _PANEL_TASKBAR_RESERVE: 上一版的算法, 在任务栏
    特别高时会少算, 但总比"完全没有上限"好。
    """
    area = _work_area_in_tk(screen_h)
    if area is not None:
        return area[1]
    return screen_h - _PANEL_TASKBAR_RESERVE


def _panel_top(screen_h):
    """面板上边不得越过的线: 任务栏停在屏幕顶部时它就是任务栏底边。

    不是 0 而是工作区的 top —— 上一版只收下界, 任务栏移到顶上时
    (Windows 11 允许, 且有些用户就这么用)窗口 y=0 会压在任务栏下面。
    取不到工作区就退回 0(等于不加上界, 与老行为一致)。
    """
    area = _work_area_in_tk(screen_h)
    if area is not None and 0 <= area[0] < screen_h:
        return area[0]
    return 0


# 默认几何**必须带坐标**: 不带的话 `_onscreen_geometry` 对"整窗在外"的
# 输入返回 "1040x680", 而再筛一次这个默认值会解析成 +0+0 并输出
# "1040x680+0+0" —— 同一个函数对同一个窗口给出两种写法, 存盘与读档
# 就永远对不上(§194 的幂等性用例抓到的)。
_DEFAULT_GEOMETRY = "1040x%d+0+0" % _PANEL_MIN_H


def _onscreen_geometry(text, screen_w, screen_h, default=_DEFAULT_GEOMETRY):
    """拿得出手的 geometry: 形状不对或整窗在屏幕外, 就还给默认值。

    Tcl 对"窗口开在看不见的地方"一声不吭: 面板上次拖到副屏, 副屏拔了
    之后 geometry 还是 +1920+300 那一串, 窗口每次都开在屏幕外 —— 用户
    看到的还是"点了菜单什么都没发生"。所以位置要按当前虚拟屏收一遍:
    标题栏至少得留 120x30 在屏内, 否则当越界。

    窗口**矮**也要收: panel_ui.json 是人也能改的文件, 而老版本存下来的
    是 1046x470 那种装不下一屏内容的高度。直接把矮窗口原样还回去, 趋势图
    和底部两行状态就被压扁 —— 所以低于 _PANEL_MIN_H 的一律提到保底高度。
    "用户故意把窗口拖矮了"这个场景不存在: 拖矮的过程中内容是被挤掉的,
    没有人在追求那个结果, 而下次打开时他看到的还是挤成一团的面板。
    """
    parsed = _parse_geometry(text)
    if parsed is None:
        return default
    w, h, x, y = parsed
    # 只有"根本抓不住"的窗口才丢弃。判据不是"有没有 1px 重叠", 而是
    # **屏幕里还剩一个能下手的宽度**:
    #   横向: 可见宽 < _MIN_GRAB_PX, 或 x 已经整块在右边外面
    #   纵向: 可见高 < _MIN_GRAB_PX, 或 y 已经整块在下边外面
    # 一个窗口若只在屏幕角上露出指甲盖大小, 用户既点不到标题栏也拖不动
    # 它 —— 和完全在屏幕外是一回事, 留着等于"面板打不开"。
    # 上一版用的是"标题栏至少留 120x30 在屏内", 比这个还严: 1020x360
    # 的窗口在 1280 屏上 x=1200(可见 80px, 能抓到边)也被丢弃。
    vis_w = min(screen_w, x + w) - max(0, x)
    vis_h = min(screen_h, y + h) - max(0, y)
    if (vis_w < _MIN_GRAB_PX or vis_h < _MIN_GRAB_PX
            or x >= screen_w or y >= screen_h):
        return default
    # 保底高度: 矮窗口提到 _PANEL_MIN_H, 位置不动(用户摆的地方算数)
    if h < _PANEL_MIN_H:
        h = _PANEL_MIN_H
    # 高度上限: 比"屏幕减任务栏保留"还高就收。用户拉高窗口是为了多看
    # 几行表格, 不是为了让趋势图和状态行搬出屏幕。屏幕比保底高度还矮的
    # 极端情况(_PANEL_MIN_H 已经赢了这个上限)不收: 内容被挤掉比底部
    # 压任务栏严重, 保底高度永远优先。
    ceiling = _panel_ceiling(screen_h)
    if ceiling > _PANEL_MIN_H and h > ceiling:
        h = ceiling
    # 宽度上限: 宽过虚拟屏就收到虚拟屏。右边没有任务栏这回事, 不用留。
    if w > screen_w:
        w = screen_w
    # 位置跟着收: 只收高度不收位置, y 贴着屏幕底时底部照样溢出(现网
    # 实例正是 y=271 + 收完的高度仍然越过屏幕底)。
    # 上界不是 0 而是工作区 top: 任务栏停在屏幕顶部时, y=0 会压住它。
    # 屏幕装不下整个窗口时仍以"顶部可见"优先 —— 底部压任务栏比顶部
    # 被顶出屏幕轻。
    floor = _panel_top(screen_h)
    if y + h > ceiling:
        y = max(floor, min(y, ceiling - h))
    if y < floor:
        y = floor
    # 左缘**不收**: 往左探出半截是用户自己摆的(一边靠墙、一边露出
    # 正文), 硬拉回 0 等于把他摆的位置改掉 —— 老用例
    # `test_a_partially_offscreen_window_is_kept` 正是钉这个的。
    # 只有右缘越过屏幕才收(那是"看不见的部分", 收回来能多显示一点)。
    if x + w > screen_w:
        x = max(0, screen_w - w)
    return "%dx%d%+d%+d" % (w, h, x, y)


def _screen_size(root):
    """虚拟桌面尺寸(多屏取并集), 拿不到就退回主屏, 再不行给个常见桌面。

    两个 winfo_* 都可能返回不是数字的东西(替身窗口、还没映射的根窗口、
    平台不实现), 拿不到尺寸不该让面板打不开 —— 越界判定退化成"不判"
    也只是少一层保险, 而抛异常会让整个 _panel_build 半路死掉。
    """
    for probe in (lambda: (root.winfo_vrootwidth(), root.winfo_vrootheight()),
                  lambda: (root.winfo_screenwidth(), root.winfo_screenheight())):
        try:
            w, h = int(probe()[0]), int(probe()[1])
        except Exception:
            continue
        if w > 0 and h > 0:
            return w, h
    return 1280, 800


def _make_icon_image(pct):
    """按核显占用画托盘图标: 凉<30 <温<60 <热, 配色与表格同一份。"""
    pct = max(0, min(100, pct))
    color = _icon_rgba(heat_class(pct))
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse([2, 2, 61, 61], fill=color)
    font = _bold_font(26)
    text = str(int(round(pct)))
    bbox = d.textbbox((0, 0), text, font=font)
    w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
    d.text(((64 - w) / 2 - bbox[0], (64 - h) / 2 - bbox[1]), text,
           fill=(255, 255, 255, 255), font=font)
    return img


# 托盘采样率菜单的预设(秒)。反编译 AIDA64 Engineer 5.20 的二进制见闻: 它的
# 实时监测窗(PStatesMonitor / CPUClockMonitor)各有一条 Poll Rate 菜单,
# 100/200/300/400/500 msec 五档随点随换 —— 常驻监控程序把"采样多快"当成
# 用户当场能拧的旋钮, 而不是写进配置文件就钉死。我们这边 interval_seconds
# 虽然能热重载(cmd_monitor 每轮查 mtime), 但改它要手开 config.json, 用户
# 想"这会儿看细一点"没有路。预设全部落在 _NUMBER_RULES 的合法区间
# (0.5 ~ _INTERVAL_MAX=60)内, 不需要另设一套校验。
_POLL_RATES = (1, 2, 5, 10)


def _rate_label_text(secs):
    """采样率菜单项的文案; 读到的值不是数(手改坏的 config)时给"默认"。"""
    try:
        v = float(secs)
    except (TypeError, ValueError):
        return "默认"
    if v == int(v):
        return "%d 秒" % int(v)
    return "%g 秒" % v


class TrayApp:
    def __init__(self, config_path):
        self.config_path = config_path
        self.cfg = load_config(config_path)
        self.paused = False
        self.stop = False
        self.panel_open = False
        self.monitor_dead = False
        self.panel_request = False
        self.lock = threading.Lock()
        self.snapshot = None
        self._name_cache = {}       # pid -> 名字, 10 秒过期
        self._name_ts = 0.0
        self._title_base = "GPU 监控 (启动中...)"
        self._settings_open = False
        # 所有 tkinter 窗口共用的那一个 Tcl 解释器, 由 _ui_main 线程持有
        self._ui_queue = queue.Queue()
        self._ui_thread = None
        self._ui_root = None
        self._ui_windows = 0
        self._pref_cache = {}       # exe -> 迁移状态, 10 秒过期
        self._pref_ts = 0.0
        self.history = deque(maxlen=600)   # (ts, 核显总占用%) 每 10 秒一点
        self.sort_state = {"col": "auto", "desc": True}
        self.filter_text = ""      # 面板筛选框的子串 (空 = 全显)
        # 面板周期刷新闸的上次签名(见 _panel_render_due): 已经这个签名就不再整树重画
        self._last_render_sig = None
        self._root_ref = None

        self.icon = pystray.Icon(
            "GPUMigrate",
            icon=_make_icon_image(0),
            title="GPU 监控 (启动中...)",
            menu=self._build_menu())

    def _build_menu(self):
        """托盘菜单。抽成方法是为了能单测: 菜单项的动态文案/选中态都是
        callable, 要是非得建一棵真的 pystray.Icon 才能验, 验的就是托盘而
        不是菜单了(和 _panel_build / _settings_build 同一个取舍)。

        采样率那一区(头一行 + 每个预设一项)见 _POLL_RATES: AIDA64 的
        Poll Rate 菜单随点随换, 我们这边写 config.json 让监控线程热重载。
        """
        # pystray 的 _assert_action 数 action 的位置参数: 带默认值的
        # lambda(icon, item, s=secs)是 3 个, 当场 ValueError。所以每项用
        # 闭包工厂造, 动作与选中态各拿各的 secs。
        def rate_item(secs):
            def act(icon=None, item=None):
                self._apply_rate(secs)

            return pystray.MenuItem(
                lambda item: _rate_label_text(secs),
                act,
                radio=True,
                checked=lambda item: self._rate_is(secs))

        rate_items = [rate_item(secs) for secs in _POLL_RATES]
        return pystray.Menu(
            pystray.MenuItem("打开实时面板", self._on_open_panel,
                             default=True),
            pystray.MenuItem(
                lambda item: pause_button_text(self.paused),
                self._on_toggle_pause),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(lambda item: "模式: " + self._mode_text(),
                             None, enabled=False),
            pystray.MenuItem("性能模式 (阈值10%)", self._on_mode_perf),
            pystray.MenuItem("智能模式 (恢复配置)", self._on_mode_smart),
            pystray.MenuItem("省电模式 (阈值40%+自动切回)",
                             self._on_mode_saver),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(lambda item: "采样率: " + self._rate_text(),
                             None, enabled=False),
            *rate_items,
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("打开设置", self._on_open_settings),
            pystray.MenuItem("退出", self._on_quit),
        )

    # ---- 托盘菜单回调 ----

    def _on_open_panel(self, icon=None, item=None):
        if self.panel_open:
            return
        self.panel_open = True
        self._ui_post(self._panel_build)

    def _on_toggle_pause(self, icon=None, item=None):
        self.paused = not self.paused
        self._refresh_title()

    def _refresh_title(self):
        """标题 = 最近一次采样的内容 + 暂停后缀; 内容没变就不动托盘。

        暂停既可能来自菜单也可能来自热键, 两处都走这里。热键轮询线程每 0.2s
        调一次, 而 Windows 上每次改 title 都要重建托盘图标 —— 所以必须先比一下。
        """
        if self.monitor_dead:
            return
        title = fit_tip_title(self._title_base or "GPU 监控",
                              "  [已暂停]" if self.paused else "")
        if title == getattr(self, "_title_shown", None):
            return
        self._title_shown = title
        try:
            self.icon.title = title
        except Exception:
            pass

    def _on_quit(self, icon=None, item=None):
        self.stop = True
        icon.stop()

    # ---- 模式切换 (写 config.json, 热重载生效) ----

    def _mode_text(self):
        """菜单上那行是"选中的模式"(直接读 config.json), 生效值看 tooltip。"""
        return mode_text((read_json_dict(self.config_path) or {}).get("mode"))

    def _apply_mode(self, mode, threshold, ps_auto):
        cfg = read_json_dict(self.config_path)
        if cfg is None:          # 半截 JSON: 覆盖写会把用户剩余设置冲掉
            return
        cfg["mode"] = mode
        if threshold is not None:
            cfg["threshold_percent"] = threshold
        if ps_auto is not None:
            cfg["power_saver_auto"] = ps_auto
        if not write_json_dict(self.config_path, cfg):
            # 写不进还录一行: 否则菜单点完没反应, 下次拉起菜单时才发现模式没切
            _dbg(f"模式切换写入失败: {self.config_path}")

    def _on_mode_perf(self, icon=None, item=None):
        self._apply_mode("performance", 10, False)

    def _on_mode_smart(self, icon=None, item=None):
        self._apply_mode("smart", None, None)

    def _on_mode_saver(self, icon=None, item=None):
        self._apply_mode("saver", 40, True)

    # ---- 采样率切换 (写 config.json, 热重载生效; AIDA64 Poll Rate 启示) ----

    def _rate_text(self):
        """菜单头一行: 当前采样率。和 _mode_text 一个道理 —— 直接读
        config.json, 那是用户唯一能改的地方, 也是监控线程热重载的源。"""
        return _rate_label_text(
            (read_json_dict(self.config_path) or {}).get("interval_seconds"))

    def _rate_is(self, secs):
        """这个预设是不是当前生效的那个(菜单上的单选点)。"""
        cur = (read_json_dict(self.config_path) or {}).get("interval_seconds")
        try:
            return float(cur) == float(secs)
        except (TypeError, ValueError):
            return False

    def _apply_rate(self, secs):
        """切采样率: 写 config.json, 监控线程下一轮热重载(cmd_monitor 的
        mtime 检查)。和 _apply_mode 共用一套读写规矩: 半截 JSON 不许覆盖,
        写不进要留痕 —— 菜单点完没反应是最难查的一种坏。
        """
        cfg = read_json_dict(self.config_path)
        if cfg is None:          # 半截 JSON: 覆盖写会把用户剩余设置冲掉
            return
        cfg["interval_seconds"] = secs
        if not write_json_dict(self.config_path, cfg):
            _dbg(f"采样率切换写入失败: {self.config_path}")

    # ---- 设置窗口 ----

    def _on_open_settings(self, icon=None, item=None):
        if self._settings_open:
            return
        self._settings_open = True
        self._ui_post(self._settings_build)

    # ---- 唯一一个 Tcl 解释器 (所有窗口都活在这里) ----
    #
    # tkinter 的规矩: 每一个 Tk 调用都必须发生在创建解释器的那一个线程里。
    # 老实现给面板、设置、详情各开一个 tk.Tk() 且各跑一个 mainloop(), 三个
    # 解释器并发进出 Tcl, 偶发把整个进程带崩 (而且崩了连 tray_error.log 都没)。
    # 现在只有 UI 线程创建一个隐藏的宿主 root, 所有窗口都是它的 Toplevel,
    # 整个进程只有一个 mainloop; 别的线程一律通过 _ui_post 递请求。
    _UI_POLL_MS = 50
    # 类级默认: 只有实例属性的话, 跳过 __init__ 的工具
    # (旧版本迁移剪贴、测试具的 object.__new__)会在 _refresh_tree
    # 里面向一个不存在的属性 —— 面板当场白屏。
    monitor_dead = False

    def _ui_post(self, fn, *args):
        """把函数排进 UI 线程执行; 任何线程都能调。"""
        self._ui_queue.put((fn, args))
        if self._ui_thread is None or not self._ui_thread.is_alive():
            self._ui_thread = threading.Thread(target=self._ui_main,
                                               daemon=True)
            self._ui_thread.start()

    def _ui_main(self):
        try:
            root = tk.Tk()
        except Exception:
            return
        self._ui_root = root
        root.withdraw()          # 宿主不显示, 只为持有这一个解释器

        def pump():
            while True:
                try:
                    fn, args = self._ui_queue.get_nowait()
                except queue.Empty:
                    break
                try:
                    fn(*args)
                except Exception:
                    pass          # 一个请求炸了不能带走消息循环
            root.after(self._UI_POLL_MS, pump)

        root.after(self._UI_POLL_MS, pump)
        root.mainloop()

    def _settings_build(self):
        """在 UI 线程里建设置窗口 (Toplevel, 不新建解释器)。"""
        if self._ui_root is None:
            self._settings_open = False
            return
        counted = False
        try:
            root = tk.Toplevel(self._ui_root)
            counted = True
            self._ui_windows += 1
            root.title("GPU 监控设置")
            # 纵向预算(实测, 按 _FORM_ROW_PITCH=32 算):
            #   6 行输入 x 32 + 4 个勾选 x 32 + 2 段名单 x 52
            #   + 2 处区块间隙 x _FORM_BLOCK_GAP
            #   = 192 + 128 + 104 + 32 = 456
            # 加 grid 的 pady _DIALOG_PAD_Yx2 与保存键 28 +
            # pady _DIALOG_PAD_Yx2 = 516, 这就是 _SETTINGS_MIN_H。
            # 窗高不再写死比它大一截: 多的那些像素没有去处, 表单框
            # 不 expand(见下面 pack 那段), 于是全部沉到保存键下方,
            # 把下边距撑成上边距的两三倍。收尾按 reqheight 现算。
            # 460 那个老尺寸装不下: expand 的
            # grid 一超预算, pack 就把后声明的保存键压成 1px 高 ——
            # 与主面板 470 那个坑同款。实测:
            #     420 -> 按钮 1px   460 -> 30px 满血(行距 25px)
            #     520 -> 按钮 28px 满血, 行距 32px 与主面板 32px 同密度
            # §176 把区块间隙从 4 提到 16(为什么见 _FORM_BLOCK_GAP 那段
            # 注释), 内容跟着长 24px, 窗高当时从 520 提到 536 兜住。
            # 那一版注释写着"键下方 20px", 实测是 28px —— 它把
            # "窗高减内容"(20)当成了"键到窗底"(20 + _DIALOG_PAD_Y),
            # 漏了保存键自己那份下 pady。两个数都不对: 上边距 8、
            # 下边距 28。现在窗高按内容现算, 上下都是 _DIALOG_PAD_Y。
            # SettingsWindowFitsItsOwnFrame 替身按同一套参数重建,
            # 保存键不满血就当场红。
            root.geometry("460x%d" % _SETTINGS_MIN_H)
            root.attributes("-topmost", True)
            cfg = load_config(self.config_path)
            rows = []
            grid = tk.Frame(root)
            # 不写 expand(§169): expand 的 grid 会吞掉窗高保底的松弛,
            # 而 grid 的行没有 weight, 松弛全落在表单框底部 —— 正好落
            # 在「最后一行 -> 保存键」那一段里, 536 那一版实测把视觉间
            # 隙撑到 44px(= 28 松弛 + _DIALOG_PAD_Yx2)。去掉之后间隙
            # 回到 16px, 与详情窗同一把尺。fill="both" 照样撑满宽度
            # (Tk 的 fill 不依赖 expand), 输入框一个像素都不动。
            # §184 又把窗高本身改成按内容现算: 不 expand 只是把松弛从
            # 「按钮上方」挪到「按钮下方」, 并没有消掉它 —— 上 8 下 28
            # 的不对称正是那么来的。两件事都要做。
            grid.pack(fill="both",
                      padx=_DIALOG_PAD_X, pady=_DIALOG_PAD_Y)

            # 行的目标高度直接写在控件上(ipady), 不给 grid pady:
            # grid 的行距 = 上一行 pady 下 + 下一行 pady 上, 控件高
            # 不一时这个和算不出统一值(§155 实测交界处仍是 29px)。
            # ipady 长在控件自己身上: Label 22+5、Entry 20+6、
            # Checkbutton 26+3 都正好 32px, 行高不依赖邻居。
            # 每个控件按自己的高度算 —— 用同一份会让矮的控件差一截
            # (Entry 吃 Label 的 5 只有 30px)。
            # 探针必须带 font=: 量的是**当前字体**下的自然高度, 而控件
            # 本身也带同一个字体 —— 两边不一致的话, 算出来的 ipady
            # 补不出目标行距。这两个窗的文本以前一个 font= 都不带, 落在
            # TkDefaultFont 上(Label 23 / Checkbutton 27 都是奇数, 所以
            # 行距只能取奇数 31); §158 统一换成 _FONT_UI 之后高度变成
            # 偶数, 32 才给每种控件都补得出整数。
            _lbl_ipady = _row_ipady(_ctl_h(grid, tk.Label, text="x",
                                           anchor="w", font=_FONT_UI))
            _entry_ipady = _row_ipady(_ctl_h(grid, tk.Entry, width=10,
                                         font=_FONT_UI))
            def add_entry(label, key, width=10):
                lb = tk.Label(grid, text=label, anchor="w",
                              font=_FONT_UI)
                lb.grid(row=len(rows), column=0, sticky="w",
                        ipady=_lbl_ipady)
                var = tk.StringVar(value=str(cfg.get(key, "")))
                e = tk.Entry(grid, textvariable=var, width=width,
                             font=_FONT_UI)
                # §178: padx 与两个名单 Text 同一把尺(_CTL_GAP, 0)。改之前
                # 这里一个 padx 都没写, 于是值列左缘有两个: 六个 Entry 落在
                # 列左缘(默认字体实测 110), 两个 Text 落在列左缘 + 6(实测
                # 116) —— 同一列三种控件、两条左缘, 表单读起来输入框比名单框
                # 凸出 6px; 宽字体下同样差 6px(195 / 201)。§175 只补了 Text
                # 那一份, 留下"上面六个输入行看着没问题是因为键名短"当理由,
                # 那句话描述的是键名字数的巧合, 不是设计, 本轮把它变成声明。
                # 属主规矩不变: padx 只长在值列自己身上, 键名列不写。
                e.grid(row=len(rows), column=1, sticky="w",
                        ipady=_entry_ipady, padx=(_CTL_GAP, 0))
                # Enter 直接保存: 六个格子 Tab 走完再摸鼠标去点那个按钮,
                # 键盘用户的手要在键盘和鼠标之间来回搬一趟。save 定义在
                # 下面, lambda 调用时才查名, 赶得上(与面板 refresh 同款)。
                e.bind("<Return>", lambda _e=None: save())
                rows.append(var)
                return var

            v_thr = add_entry("迁移阈值 %", "threshold_percent")
            v_vram = add_entry("显存阈值 MiB", "vram_threshold_mb")
            v_bthr = add_entry("电池阈值 %", "battery_threshold_percent")
            v_temp = add_entry("温度提醒 °C", "temp_limit")
            v_int = add_entry("采样周期 秒", "interval_seconds")
            v_port = add_entry("Web 端口(0关)", "web_port")

            v_ar = tk.BooleanVar(value=bool(cfg.get("auto_restart")))
            v_cm = tk.BooleanVar(value=bool(cfg.get("confirm_mode")))
            v_pa = tk.BooleanVar(value=bool(cfg.get("power_saver_auto")))
            v_ed = tk.BooleanVar(value=bool(cfg.get("exclude_defaults", True)))
            r = len(rows)
            for i, (text, var) in enumerate((
                    ("自动重启迁移的进程", v_ar), ("迁移前弹窗确认", v_cm),
                    ("低负载自动切回核显", v_pa), ("启用内置排除名单", v_ed))):
                cb = tk.Checkbutton(grid, text=text, variable=var,
                                    font=_FONT_UI)
                cb.grid(row=r + i, column=0, columnspan=2, sticky="w",
                        ipady=_row_ipady(_ctl_h(grid, tk.Checkbutton,
                                              text=text,
                                              font=_FONT_UI)))

            # 名单段: Label 与 Text 同行, 而 Text 三行就有 52px ——
            # 比 _FORM_ROW_PITCH 还高, _row_ipady 给 0, 这一行由 Text
            # 自己的高度说话。这是有意的: 三行文本压到 32px 会读不成行。
            # Label 照样吃自己的 ipady, 与 Text 顶对齐(sticky="nw")。
            #
            # 三段之间各留一行空行当区块间隙, 而**空 grid 行不产间距**:
            # 没有控件、也没有 rowconfigure(minsize=) 的行高度是 0。原来的
            # 写法是 r2 = r + 4 之后 r2 += 5, 指望着跳过 4 个空行就出来 4px
            # —— 实测两段名单贴在一起("排除名单" Label 顶边减游戏名单 Text
            # 底边 = 0), 那 4 行从头到尾没生效过。git log -S 证明这两个偏移
            # 量都来自最初提交 9bc4de0: 当时每一行都带 pady=2, 间隙是控件
            # 自己的 2+2 凑出来的; §155 把 pady 换成 ipady 之后那 4px 消失,
            # 是本轮行距工作自己引入的回退, 不是历史遗留。现在每一处间隙都
            # 占一整行, 由 rowconfigure(minsize=_FORM_BLOCK_GAP) 钉死 ——
            # 不占行的话(比如给 Text 加 pady)会改名单自己的 52px, 而它是
            # 有意高于 _FORM_ROW_PITCH 的。
            r2 = r + 4
            grid.rowconfigure(r2, minsize=_FORM_BLOCK_GAP)
            r2 += 1
            tk.Label(grid, text="游戏名单(每行一个)", anchor="w",
                     font=_FONT_UI).grid(
                row=r2, column=0, sticky="nw", ipady=_lbl_ipady)
            t_games = tk.Text(grid, width=30, height=3, font=_FONT_UI)
            # 键名列 -> 值列这 6px 是 §175 补上的: 与详情窗 §173 是同一处
            # 毛病、同一把尺(_CTL_GAP)。改之前这两行一个 padx 都没写,
            # 而键名列是左对齐的, 列宽由最宽的键名"游戏名单(每行一个)"
            # (实测 110px)撑满 —— 于是这两行的键名右缘正好落在列右缘,
            # 值列左缘就是列右缘, 视觉间隙 0px, "游戏名单(每行一个)"与
            # Text 框磨在一起(实测两行全是 0)。
            # §175 当时只补了这两行, 上面六个输入行仍不声明: 它们看着没磨
            # 在一起是因为键名短(67~83px), 后面自然空 27~43px —— 同一处
            # 代码两种结果, 靠的是键名字数巧合, 不是设计。§178 把六个 Entry
            # 也补上同一个 padx, 值列这才只有一条左缘(改前实测两条: Entry
            # 110 / Text 116, 宽字体 195 / 201)。
            # 外部参照与 §162 同一份: 反编译 AIDA64 Engineer 5.20 的二进制
            # DFM 里, 按钮<->按钮横向 gap 6px、标签<->字段 5px, 没有一处
            # 相邻控件是 0px 贴在一起的; 兄弟控件横向间隙的全量直方图(1734
            # 例)里结构性数值就是 6px(非标签->非标签 62 例, 仅次于贴附用的
            # 0px), 而"值列"这种一列多种控件的地方在 AIDA64 里也只有一条
            # 左缘。
            # padx 声明在值列自己身上(只管左边那一份), 键名列不写: 每个
            # 间隙只许一个属主, 两边都写就叠成 12px(§162 同款坑)。
            t_games.grid(row=r2, column=1, sticky="w",
                         padx=(_CTL_GAP, 0))
            t_games.insert("1.0", "\n".join(cfg.get("game_processes", [])))
            r2 += 1
            grid.rowconfigure(r2, minsize=_FORM_BLOCK_GAP)
            r2 += 1
            tk.Label(grid, text="排除名单(每行一个)", anchor="w",
                     font=_FONT_UI).grid(
                row=r2, column=0, sticky="nw", ipady=_lbl_ipady)
            t_excl = tk.Text(grid, width=30, height=3, font=_FONT_UI)
            # 键名列 -> 值列这 6px 是 §175 补上的: 与详情窗 §173 是同一处
            # 毛病、同一把尺(_CTL_GAP)。改之前这两行一个 padx 都没写,
            # 而键名列是左对齐的, 列宽由最宽的键名"游戏名单(每行一个)"
            # (实测 110px)撑满 —— 于是这两行的键名右缘正好落在列右缘,
            # 值列左缘就是列右缘, 视觉间隙 0px, "游戏名单(每行一个)"与
            # Text 框磨在一起(实测两行全是 0)。
            # §175 当时只补了这两行, 上面六个输入行仍不声明: 它们看着没磨
            # 在一起是因为键名短(67~83px), 后面自然空 27~43px —— 同一处
            # 代码两种结果, 靠的是键名字数巧合, 不是设计。§178 把六个 Entry
            # 也补上同一个 padx, 值列这才只有一条左缘(改前实测两条: Entry
            # 110 / Text 116, 宽字体 195 / 201)。
            # 外部参照与 §162 同一份: 反编译 AIDA64 Engineer 5.20 的二进制
            # DFM 里, 按钮<->按钮横向 gap 6px、标签<->字段 5px, 没有一处
            # 相邻控件是 0px 贴在一起的; 兄弟控件横向间隙的全量直方图(1734
            # 例)里结构性数值就是 6px(非标签->非标签 62 例, 仅次于贴附用的
            # 0px), 而"值列"这种一列多种控件的地方在 AIDA64 里也只有一条
            # 左缘。
            # padx 声明在值列自己身上(只管左边那一份), 键名列不写: 每个
            # 间隙只许一个属主, 两边都写就叠成 12px(§162 同款坑)。
            t_excl.grid(row=r2, column=1, sticky="w",
                         padx=(_CTL_GAP, 0))
            t_excl.insert("1.0", "\n".join(cfg.get("exclude_processes", [])))

            def save():
                cfg2 = read_json_dict(self.config_path)
                if cfg2 is None:
                    root.title("保存失败: config.json 无法解析，已保留原文件")
                    return

                bad = []
                cfg2["threshold_percent"] = self._settings_num(
                    v_thr, cfg, "threshold_percent", float, bad)
                cfg2["vram_threshold_mb"] = self._settings_num(
                    v_vram, cfg, "vram_threshold_mb", float, bad)
                cfg2["battery_threshold_percent"] = \
                    self._settings_num(v_bthr, cfg,
                                       "battery_threshold_percent", float, bad)
                cfg2["temp_limit"] = self._settings_num(
                    v_temp, cfg, "temp_limit", float, bad)
                cfg2["interval_seconds"] = self._settings_num(
                    v_int, cfg, "interval_seconds", float, bad)
                cfg2["web_port"] = self._settings_num(
                    v_port, cfg, "web_port", int, bad)
                cfg2["auto_restart"] = v_ar.get()
                cfg2["confirm_mode"] = v_cm.get()
                cfg2["power_saver_auto"] = v_pa.get()
                cfg2["exclude_defaults"] = v_ed.get()
                cfg2["game_processes"] = [x.strip() for x in
                                          t_games.get("1.0", "end").splitlines()
                                          if x.strip()]
                cfg2["exclude_processes"] = [x.strip() for x in
                                             t_excl.get("1.0", "end").splitlines()
                                             if x.strip()]
                if not write_json_dict(self.config_path, cfg2):
                    root.title("保存失败: 配置文件不可写")
                    return
                # 采样率子菜单的选中点现取 config.json: 设置窗刚改了这个
                # 值, 托盘菜单不重建的话勾号还停在旧率上(pystray 的菜单是
                # 右键时才建的, 动态值变了要主动 update_menu)。
                try:
                    self.icon.update_menu()
                except Exception:
                    pass
                # 有格子没吃进输入就得说出来: 只说"已保存"等于宣称
                # 那些值生效了, 而它们还是旧值。窗口会自己关掉,
                # 不说一声用户连哪一格白填了都不知道。
                notes = []
                if bad:
                    notes.append("/".join(SETTINGS_LABELS.get(k, k)
                                          for k in bad)
                                 + " 不是数字, 仍用原值")
                if cfg2.get("web_port") != cfg.get("web_port"):
                    # web_port 只在启动时注册一次, 热重载改不动它: 
                    # 这时说"已生效"是谎话, 用户会去刷新一个根本没变的端口
                    notes.append("Web 端口已改, 需重启监控后生效")
                if notes:
                    root.title("已保存, 但 " + "; ".join(notes))
                    delay = 2500
                else:
                    root.title("已保存, 配置热重载生效")
                    delay = 1200
                root.after(delay, close)

            def close():
                self._settings_open = False
                self._ui_windows -= 1
                root.destroy()

            saver = tk.Button(root, text="保存 (热重载立即生效)",
                              command=save, bg=_ACCENT, fg=_FG,
                              font=_FONT_UI)
            saver.pack(pady=_DIALOG_PAD_Y)
            root.protocol("WM_DELETE_WINDOW", close)
            # Esc = 取消, 和面板 / 详情窗同一个键。填到一半按错一下会丢掉
            # 没保存的输入 —— 这是对话框的通行语义, 比"每个键都关不掉"
            # 一致得多; 真想留着的值用户本来就会去点保存。
            root.bind("<Escape>", lambda _e=None: close())
            _darken_tree(root)
            # 保存键是这个窗唯一想留住的强调色: 用 Windows 强调色而不是
            # 自造的高饱和绿 —— 白色按键字压 4.53:1, 比暗底压亮绿清楚。
            # 深色主题里强调的是 #4cc2ff, 得配深色字才够 4.5:1。
            saver.configure(bg=_ACCENT, fg=_SAVE_FG,
                            activebackground=_PALETTE["accent_press"],
                            activeforeground=_SAVE_FG)
            # 窗高按内容现算, 与 _detail_build 收尾同一套。写死一个
            # 比内容大的数, 多出来的像素不会均分到上下两边: 表单框
            # 不 expand, pack 把松弛全留给最后声明的那个控件下方,
            # 于是下边距 = _DIALOG_PAD_Y + 松弛, 上边距还是
            # _DIALOG_PAD_Y。536 那一版实测上 8 下 28。
            # **两个方向都要跟**: §184 第一版只做了"内容比保底大就涨",
            # 内容比保底小时把窗高顶回 _SETTINGS_MIN_H —— 那等于把
            # 保底当成硬地板, 松弛照样沉到保存键下方。实测回退字族下
            # (Segoe UI 9 是 _rebuild_fonts 的第二候选, Win10 没有
            # Variable 字体时必走它)内容 498 < 保底 516, 上 8 下 26;
            # Tahoma 9 上 8 下 23; MS Sans Serif 9 上 8 下 37。
            # 保底常量只是**初始** geometry 与账面参照, 不是下限:
            # reqheight 已经把控件自己的请求算进去了, 按它设窗高
            # 不会压平任何东西(压平只发生在窗高 < 内容时)。
            # 循环到量稳(最多三遍): 第一遍 update_idletasks 之后 Tk
            # 才把名单 Text 的折行算完, reqheight 可能当场长一截。
            need = -1
            for _ in range(3):
                root.update_idletasks()
                got = int(root.winfo_reqheight())
                root.geometry("460x%d" % got)
                if got == need:
                    break
                need = got
        except Exception:
            if counted:
                self._ui_windows -= 1
            self._settings_open = False

    # ---- 监控线程 ----

    def _before_cycle(self):
        if self.stop:
            return False
        while self.paused and not self.stop:
            time.sleep(0.5)
        return not self.stop

    @staticmethod
    def _normalize_snapshot(snap):
        """把监控线程给的快照补成_ refresh_tree 需要的完整形状。

        只补**缺失的类型化默认值**, 不动已有的值: 缺 igpu_luids 补空集合,
        缺 util_by_pid 补空 dict, 缺 snap_ts 补 0。这样面板渲染一条都
        不缺键, 代价是那一轮显示"暂无数据"而不是整棵表不画。

        为什么防守在托盘这一侧: 监控侧的 hooks 字典本来就该带全键(有
        契约测试钉), 但"该带"不等于"一定带" —— 监控刚启动、热重载
        读到半份配置、以后有人改 hook 的 dict, 任何一条都会让托盘拿着
        残缺快照永久停在一张空表上, 而日志里只有一行 KeyError。
        """
        if snap is None:
            return snap
        out = dict(snap)
        for key in ("util_by_pid", "gpu_all_by_pid", "dgpu_util_by_pid",
                    "shared_by_pid", "dedicated_by_pid", "kind_cache",
                    "pid_names", "pid_prefs"):
            if key not in out:
                out[key] = {}
        for key in ("igpu_luids", "dgpu_luids"):
            if key not in out:
                out[key] = set()
        for key in ("snap_ts", "threshold", "rounds", "hits", "migrations"):
            if key not in out:
                out[key] = 0
        if "history" not in out:
            out["history"] = []
        return out

    def _on_sample(self, snap):
        # 走类上的静态方法而不是 self.: 托盘的单测替身未必带全方法表,
        # 而这里补键的行为与实例状态无关。
        snap = TrayApp._normalize_snapshot(snap)
        with self.lock:
            self.snapshot = snap
        with self.lock:
            self.snapshot = snap
        total = max(snap["util_by_pid"].values()) if snap["util_by_pid"] else 0.0
        names = {l: self._gpu_name(l) for l in
                 snap["igpu_luids"] | snap["dgpu_luids"]}
        ig = " + ".join(names.get(l, l) for l in snap["igpu_luids"]) or "-"
        # 悬停就能看到监控这一轮真正在用的参数, 不必点开面板或翻日志
        policy = policy_text(snap.get("mode"), snap.get("threshold") or 0,
                             snap.get("power_saver_auto"),
                             snap.get("on_battery"))
        # 悬停占用与汇总卡逐字同数(都 .1f): %.0f 会把 62.7% 收成 63%,
        # 卡片却写 62.7%, 悬停一数和卡片就对不上, 用户以为看错。
        # Web 面板的卡片有"独显温度", 悬停也带上: 同一份快照同一个
        # 文案, 不必为了看一度温度去点面板。读不到就整行不出现,
        # 别让 0°C 或 None 占掉 szTip 里宝贵的字数。
        # 排在卡名那一行之前: 超长时 fit_tip_title 砍的是最后一行,
        # 名字一长也该砍名字, 不能把跟着名字尾巴的温度一起带走。
        temp = snap.get("dgpu_temp")
        temp_line = f"独显温度: {temp}°C\n" if temp else ""
        self._title_base = (f"GPU 监控  核显占用 {total:.1f}%\n{policy}\n"
                            f"{temp_line}核显: {ig}")
        self._refresh_title()
        # 图标也加一道同款闸: 数字没变就别重设 self.icon.icon。Windows 上每次
        # 设图标都重建托盘图标(和 _refresh_title 里那条注释同一个理), 空闲时占
        # 用率不动, 没理由每秒重画那颗圆点。
        icon_num = int(round(max(0.0, min(100.0, total))))
        if icon_num != getattr(self, "_icon_num_shown", None):
            self._icon_num_shown = icon_num
            self.icon.icon = _make_icon_image(icon_num)

    @staticmethod
    def _status_line(core, keys, widget):
        u"""底部状态行: 放不下就二级截断, 不许被右沿切成半句话。

        这一行同时扛着显卡名、刷新节奏和一串快捷键, 而 Label 是
        fill=x 的: 没有 anchor 之外的任何截断机制, 超宽就是直接从
        右边切掉。实测两块真卡的名字加满快捷键要 728px, 而表格 8 列
        默认宽合计 722px —— 窗口一拖窄, "Del 永不迁移 / 筛选 右键同
        菜单"这半句就没了, 而那正是告诉键盘/右键用户入口在哪的文字。

        二级截断的顺序按信息价值排: 先整段丢掉快捷键(显卡名和刷新
        节奏说明"这是什么"), 还不够才二分砍核心串并补省略号。二分
        而不是逐字符退: 这一行每秒刷一次, O(n^2) 的逐字量宽度在长
        名字上会白烧 CPU。
        """
        # winfo_width() 在替身控件上回来的是 MagicMock 而不是 int:
        # 拿它减 2*_PANEL_PAD 得到一个 MagicMock, 再拿 MagicMock 和 0 比较
        # 当场 TypeError。所以先问是不是 int, 不是就当成量不到 —— 量不到时
        # 原样返回, 至少快捷键那半句还在(老行为)。
        try:
            width = widget.winfo_width()
        except Exception:
            width = 0
        if not isinstance(width, int) or isinstance(width, bool):
            return core + keys
        # 可用宽度 = Label 实占宽度 - 它自己的 padx 两侧。这个 Label 在
        # _panel_build 里是 padx=_PANEL_PAD pack 的(左右同一个数), 所以是
        # 2*_PANEL_PAD。原来这里写死 16, 只在行尾挂一句"padx=8 两侧":
        # _PANEL_PAD 一改, 注释不会报错, 而账目当场说谎 —— 算出来的可用宽度
        # 比真实的大 8px, 文字就会被右沿切成半句话(这条用例本来要防的正是
        # 那个)。测试按真渲染量 root 与 Label 的宽度差来钉这件事。
        avail = width - 2 * _PANEL_PAD
        if avail <= 0:
            return core + keys
        if _text_px(core + keys) <= avail:
            return core + keys
        if _text_px(core) <= avail:
            return core
        return _fit_text(core, avail)

    def _gpu_name(self, luid):
        with self.lock:
            snap = self.snapshot
        if snap:
            entry = snap["kind_cache"].get(luid)
            if entry:
                return entry[1]  # (kind, name)
        return "LUID ..." + luid[-4:]

    def _on_hotkey_panel(self):
        """热键回调跑在监控线程的热键线程里, 不能直接碰 tkinter。"""
        self.panel_request = True

    def _on_hotkey_pause(self):
        self.paused = not self.paused

    def _monitor_thread(self):
        _dbg("monitor enter")
        failed = False
        try:
            cmd_monitor(self.cfg, self.config_path,
                        hooks={"before_cycle": self._before_cycle,
                               "on_sample": self._on_sample,
                               "is_paused": lambda: self.paused,
                               "on_history_point": self._on_history_point,
                               "hotkey_panel": self._on_hotkey_panel,
                               "hotkey_pause": self._on_hotkey_pause})
        except Exception:  # 后台线程兜底，错误落盘便于排查
            failed = True
            import traceback
            _dbg("monitor error")
            try:
                with open(os.path.join(_DIR, "tray_error.log"), "w",
                          encoding="utf-8") as f:
                    f.write(traceback.format_exc())
            except OSError:
                pass
        _dbg("monitor exit")
        if failed:
            self._monitor_failed()

    def _monitor_failed(self):
        """监控线程已经死了: 别让托盘继续装作还在监控。

        老代码只写 tray_error.log 就返回, 图标停在上一次的占用数字上,
        菜单照旧写没人读的 config.json, 用户完全看不出监控早就停了。
        """
        self.monitor_dead = True
        self.stop = True                 # before_cycle 的等待循环要能退出
        try:
            self.icon.icon = _make_icon_image(0)
            self.icon.title = ("GPU 监控已停止（详见托盘目录 tray_error.log），"
                               "右键可退出")
        except Exception:
            pass
        try:
            from gpu_monitor import notify
            notify("GPU 监控已停止",
                   "监控线程已退出，详见托盘目录 tray_error.log。"
                   "重启 GPUMigrate 后恢复。")
        except Exception:
            pass

    def _on_history_point(self, ts, total):
        # 只写队列; 严禁从监控线程调用 tkinter (跨线程会让面板消息循环卡死)
        self.history.append((ts, total))

    _SORT_NUM_COLS = {"pid", "gpu", "igpu", "dgpu", "dmem", "smem"}

    def _toggle_sort(self, col):
        st = self.sort_state
        if st["col"] == col:
            st["desc"] = not st["desc"]
        else:
            st["col"], st["desc"] = col, True

    def _sort_rows(self, rows):
        col = self.sort_state["col"]
        desc = self.sort_state["desc"]
        if col == "auto":
            # 与 --list / Web 面板同口径: 主键为三面共用的活动量
            # (GPU%、专用MiB、共享MiB 取最大), 并列按 pid 升序, 三面
            # 逐行相同。
            if desc:
                return sorted(rows, key=lambda r: (-r[0], r[1][1]))
            return sorted(rows, key=lambda r: (r[0], r[1][1]))
        idx = {"name": 0, "pid": 1, "gpu": 2, "igpu": 3, "dgpu": 4,
               "dmem": 5, "smem": 6, "pref": 7}.get(col, 2)
        numeric = col in self._SORT_NUM_COLS

        def key(row):
            if numeric:
                # 与详情窗共用 _row_num: 以前这里自己 replace 一遍,
                # 对带单位的写法会给错值。解析失败要沉底而不是和 0 并列,
                # 所以 bad 传 -1.0 (详见 test_unparsable_numbers_sink_to_the_bottom)
                return _row_num(row[1], idx, -1.0)
            # 进程名按大小写不敏感排: 大写码位全排在小写前面, 按 str()
            # 直接排会把 "Zebra.exe" 排到 "adc.exe" 前头, 同名的大小写
            # 变体(chrome/Chrome)也被拆到桌子两头 —— 资源管理器从不这么排。
            return str(row[1][idx]).lower()

        # 先按 pid 升序打底再排主键(稳定排序): rows 是拿 set 迭代攒出来的,
        # 主键并列时不定个序, 同一份快照两次刷新就能给出两种行序 ——
        # 表格每秒自己抖。pid 口径与 auto 档一致, 并且和 --list / Web 同向。
        ordered = sorted(rows, key=lambda r: r[1][1])
        ordered.sort(key=key, reverse=desc)
        return ordered

    # ---- 实时面板 (tkinter, 独立线程) ----

    def _pid_name(self, pid):
        """pid -> 进程名, 带 10 秒过期。

        Windows 会回收 pid: 同一个数字, 十分钟前可能是 chrome, 现在住着
        game。缓存原来只按 2000 条上限整体清一次, 托盘开一整天都不散架,
        复用 pid 的行就一直顶着上个进程的名字 —— 那一行的 GPU% 是新进程
        的, 名字是旧进程的, 面板当面指鹿为马。过期时间与 _pref_cache 对齐。
        """
        now = time.time()
        if now - getattr(self, "_name_ts", 0.0) > 10:
            self._name_cache.clear()
            self._name_ts = now
        if pid not in self._name_cache:
            info = pid_to_name(pid)
            self._name_cache[pid] = info[0] if info else f"pid {pid}"
            if len(self._name_cache) > 2000:
                self._name_cache.clear()
        return self._name_cache[pid]

    def _pref_of(self, full_path):
        now = time.time()
        if now - self._pref_ts > 10:   # 缓存 10 秒, 避免每秒批量查注册表
            self._pref_cache.clear()
            self._pref_ts = now
        if full_path not in self._pref_cache:
            self._pref_cache[full_path] = \
                is_high_performance(get_gpu_preference(full_path))
        return self._pref_cache[full_path]

    @staticmethod
    def _settings_num(var, cfg, key, cast, bad=None):
        """设置窗口数字项: 填不是数字就延用当前生效值。

        旧代码的兜底是写死的 20/1024/40/85/0:
        threshold_percent 默认早就是 50, 兜底却还写 20
        —— “没配这项的用户填错一次”会被存成一个和输入框里显示的
        生效值不一样的数字。改用 merged cfg 的当前值:
        和预填内容一致, 也不会跟默认值漂移。

        延用旧值不能让用户以为存进去了: 输入框清空或填了文字,
        旧代码标题照样说"已保存", 而那一格还是旧值 —— 又一次
        "说了不算"。bad 是可选列表, 被拒的键名往里丢,
        由 save() 在标题里点名。
        """
        try:
            return cast(var.get())
        except ValueError:
            if bad is not None:
                bad.append(key)
            return cfg[key]

    def _pref_status(self, full):
        """详情窗的"GPU 首选项"行: 注册表里给这块 exe 设的到底是什么。

        详情窗有"立即设为独显 / 撤销独显设置"两个按钮, 却不显示当前是
        哪一态, 用户只能点了看结果; 面板有"迁移状态"列, 这里补同一口径。
        拿不到完整路径就说清楚, 不假装查过注册表。
        """
        if not full or not os.path.isfile(full):
            return "未知 (拿不到完整路径)"
        return ("已设为独显 (重启该程序后生效)"
                if self._pref_of(full) else "未设置 (按系统默认/自动)")

    def _pref_apply(self, full, clear=False):
        """写(或清)注册表首选项, 写完立刻作废这一条的缓存。
        返回是否写成功。

        _pref_of 有 10 秒缓存, 而"迁移状态"列每秒刷一次: 在详情窗点过按钮
        之后, 面板还要按旧答案讲最多十秒 —— 注册表里已经是独显, 列上还写
        着没设。同一处信息两处说着反话, 所以写完就把它踢出缓存, 下一帧即
        对齐。抽成方法是为了能连"写"带"作废"一起验。

        失败也得说清楚: clear_gpu_preference 失败返回 False
        (本来就没设置),
        set_gpu_preference 失败抛 OSError。详情窗的按钮按这个返回值决定提示词
        —— "已清除"不能是空话, 写失败也不能只给 stderr 留一条
        看不见的 traceback。

        返回值仍然是布尔(成功/失败), 但失败或空清除的原因写在
        self._pref_err 上: 干净成功=None, 空清除="noop", 失败=一句人话。
        没有它, 详情窗只能对所有失败念同一句"可能本来就没有独显设置" ——
        权限被策略挡掉时那句话是反的, 用户会以为一切正常。
        """
        self._pref_err = None
        try:
            if clear:
                res = clear_gpu_preference(full)
                if res is False:
                    self._pref_err = "注册表没有答应(权限被限制?)"
                    return False
                # 回读确认: 删除 API 说不算数, 注册表里真没有了才算。
                # 杀软/策略拦在半路时调用可能不报错却什么都没改。
                if is_high_performance(get_gpu_preference(full)):
                    self._pref_err = "删完了, 回读却还在独显上"
                    return False
                if res is None:
                    self._pref_err = "noop"      # 本来就没有, 不是失败
            else:
                set_gpu_preference(full)
                # 同上: 写完必须回读。写入"成功"但值没落地时, 弹
                # "已设为独显"会让用户白重启一次程序, 比当场说失败糟糕得多。
                if not is_high_performance(get_gpu_preference(full)):
                    self._pref_err = "写入了却没落地(被杀软/策略拦下?)"
                    return False
        except OSError as exc:
            self._pref_err = str(exc) or "写入失败"
            return False
        self._pref_cache.pop(full, None)
        return True

    def _pref_err_text(self):
        """把 self._pref_err 变成一句能给人看的话。

        tk 回调里取一个不存在的属性会抛 AttributeError, 而那个异常只会
        冒号后打一条 stderr —— pythonw 下直接丢, 表现为"点了没反应"。
        所以这里一律 getattr, 并且永远返回非空字符串。
        """
        err = getattr(self, "_pref_err", None)
        return err if err and err != "noop" else "原因未知"

    def _pref_refresh_label(self, lb, full):
        """把详情窗那一行 GPU 首选项换成此刻的答案。

        点过按钮之后注册表已经变了, 窗体里那一行却还写着打开时的旧
        状态(通常是"未设置"), 用户对着窗里最后一眼判断成败, 会以为
        没生效。抽成方法而不是在 do_set/do_unset 里直接 config, 是为
        了能在没有 tk 的情况下连它一起验。
        """
        try:
            lb.config(text=self._pref_status(full))
        except Exception:
            pass          # 窗口已经在回调前被关掉, 没什么可刷的

    def _never_migrate(self, pname, tip):
        """右键"永不迁移": 写进了 config.json 才算数, 写不进要说写不进。

        写入失败(config.json 解析不了/只读时write_json_dict 返回 False)
        旧代码照样弹"已加入, 立即生效":用户以为排除了, 下一轮监控照旧把进程判成候选。
        成功与失败都落到同一行 tip 上, 和设置窗口的保存反馈一致。
        """
        if save_exclude_process(self.config_path, pname):
            tip.config(text=f"已把 {pname} 加入永不迁移名单 "
                            f"(写入 config.json, 立即生效)")
        else:
            _dbg(f"永不迁移写入失败: {pname} "
                 f"({self.config_path})")
            tip.config(text="加入永不迁移名单失败: config.json 写不进")

    def _excluded_name(self, vals):
        u"""行 values -> 该写进 exclude_processes 的进程名(全名)。

        §192 之后单元格第 0 列存的是裁过的**显示名**("chrome.exe…"),
        直接写进名单就是一条永远匹配不上的假名字: 监控侧拿它和真
        进程名做 x.lower() 精确匹配, 省略号不在真名里, 下一轮照样把
        该进程判成候选; 用户在设置窗里也只会看到一条从没见过的名字。

        所以按 pid 从 _full_names(渲染时留下的原文)取; 取不到才退回
        单元格文本 —— 退回值是"至少能写点什么", 但宁可写原文。

        返回 None 表示这行不是进程(占位行/没有 pid), 调用方不许写名单。
        """
        pid = _row_pid(vals)
        if pid is None:
            return None
        full = getattr(self, "_full_names", {}).get(str(pid))
        return full or vals[0]

    @staticmethod
    def _pick_row(tree, event_y):
        """右键定位并选中光标所在行, 返回 item; 空白/空行返回 None。

        ttk 的右键(<Button-3>)不改选中项, 而"永不迁移"菜单按
        tree.selection() 取进程。若右键时不把选中项移到光标这一行,
        右键 B 行就会作用到上次左键选中的 A 行 —— 把 A 加进名单,
        排除了错的程序。所以右键先选中光标这一行, 和资源管理器/
        进程管理器右键即选中的行为一致。
        """
        item = tree.identify_row(event_y)
        if not item or not tree.item(item, "values"):
            return None
        tree.selection_set(item)
        return item

    def _panel_build(self):
        """在 UI 线程里建实时面板 (Toplevel, 不新建解释器)。"""
        if self._ui_root is None:
            self.panel_open = False
            return
        counted = False
        try:
            root = tk.Toplevel(self._ui_root)
            counted = True
            self._ui_windows += 1
            root.title("GPU 占用监控")
            try:
                root.iconbitmap(_APP_ICON)
            except Exception:
                pass
            self._root_ref = root
            root.configure(bg=_BG)
            # 每次打开都重读一次系统偏好: 用户在设置里切换深浅后, 不用
            # 重启程序, 下一次打开面板就跟着换。
            _use_palette(_FLUENT_DARK if _fluent_scheme() == "dark"
                         else _FLUENT_LIGHT)
            _apply_fluent_theme()
            _apply_win11_chrome(root)

            # 恢复上次窗口位置/大小/列宽
            ui = _load_ui_state()
            # geometry 是人也能够手改的: 形状不合法会 TclError, 位置越界则
            # 窗口开在屏幕外, 两种都表现为"面板打不开"。过一遍筛子再喂。
            _sw, _sh = _screen_size(root)
            root.geometry(_onscreen_geometry(ui.get("geometry"), _sw, _sh))
            # 筛选词和排序列也记住: Web 面板的筛选词存在 localStorage,
            # 托盘一关就忘的话, 两边又是两张脸。注意要在建 Entry 之前
            # 把值喂给 self.filter_text, 否则第一帧刷的是全量。
            self.filter_text = str(ui.get("filter") or "")
            saved_sort = ui.get("sort") or {}
            if saved_sort.get("col") in ("auto", "name", "pid",
                                         "gpu", "igpu", "dgpu",
                                         "dmem", "smem", "pref"):
                self.sort_state = {"col": saved_sort["col"],
                                   "desc": bool(saved_sort.get("desc",
                                                               True))}
            # 置顶默认开 (这窗口就是拿来盯着看的), 但得能关掉:
            # 全屏游戏时一个置顶小窗正好挡在画面中间。
            # 上次的选择要记住, 不然每次开面板都得重新关一次。
            top_on = [bool(ui.get("topmost", True))]
            root.attributes("-topmost", top_on[0])

            cols = tuple(_COL_LABELS)
            widths = dict(ui.get("widths", {}))
            defaults = dict(_DEFAULT_COL_WIDTHS)
            # 顶部汇总条: 口径与 Web 面板共用一份 (panel_summary)
            cards = tk.Frame(root, bg=_BG)
            cards.pack(fill="x", padx=_PANEL_PAD,
                        pady=(_PANEL_PAD, _BLOCK_GAP))
            card_labels = {}
            last = len(panel_summary(self.snapshot or {})) - 1
            tips = {}
            for i, (label, text, cls, tip) in enumerate(
                    panel_summary(self.snapshot or {})):
                cell = tk.Frame(cards, bg=_PANEL_BG, highlightthickness=1,
                                highlightbackground=_LINE)
                # pack(expand=True) 等分一行: 窗口拉窄时六张卡一起缩短,
                # 而不是把右边几张直接切到视口外。grid 做不到这一点 ——
                # 列的请求宽度有下限, uniform 也只是分多余空间。
                cell.pack(side="left", fill="x", expand=True,
                          padx=(0, 0 if i == last else _CARD_GAP))
                tk.Label(cell, text=label, bg=_PANEL_BG, fg=_MUTED,
                         font=_FONT_UI).pack(anchor="w", padx=_CARD_PAD_X,
                                            pady=(_CARD_PAD_Y, _CARD_LABEL_GAP))
                val = tk.Label(cell, text=text, bg=_PANEL_BG,
                               fg=_heat_color(cls),
                               font=_FONT_UI_BOLD)
                val.pack(anchor="w", padx=_CARD_PAD_X,
                          pady=(0, _CARD_PAD_Y))
                card_labels[label] = val
                tips[label] = tip
                _bind_tip(val, tip)

            # 筛选框: 进程多的时候这一栏比表格本身更有用
            fbar = tk.Frame(root, bg=_BG)
            fbar.pack(fill="x", padx=_PANEL_PAD,
                       pady=(0, _BLOCK_GAP))
            # 这一行的行高由按钮定(28px, 最高的控件), Entry 靠
            # fill="y" 被拉齐, 而 Label 没有 fill —— 它按自己的 22px
            # 顶对齐, 底边停在 25, 比 Entry/按钮矮 3px, 一行看着是歪的。
            # 用 ipady 把 Label 补到行高: 与设置窗/详情窗同一招
            # (见 _row_ipady), 长在控件自己身上, 不依赖邻居。
            # ipady 是**单侧**内边距, 上下各加一次: 补 3 才让 22 长到 28。
            _fbar_ipady = (max(_ctl_h(fbar, tk.Button, text="置顶: 开",
                                      font=_FONT_UI),
                                 _ctl_h(fbar, tk.Entry, width=24,
                                      font=_FONT_NUM))
                           - _ctl_h(fbar, tk.Label, text="x",
                                    font=_FONT_UI)) // 2
            _filter_hint = tk.Label(fbar, text=_FILTER_HINT, bg=_BG,
                                    fg=_MUTED, font=_FONT_UI)
            _filter_hint.pack(side="left", ipady=_fbar_ipady)
            fvar = tk.StringVar(value=self.filter_text)
            entry = tk.Entry(fbar, textvariable=fvar, width=24, relief="flat",
                             bg=_PANEL_BG, fg=_FG, insertbackground=_FG,
                             highlightthickness=1, highlightbackground=_LINE,
                             highlightcolor=_ACCENT, font=_FONT_NUM)
            # fill="y": 不带它, Entry 按自己请求的 21px 顶对齐, 而右
            # 边两个按钮是 30px —— 输入框比按钮矮 9px、底边差 5px,
            # 这一行看着是歪的。实测 entry y=4/h=21 vs 按钮 y=0/h=30;
            # 带上它 Entry 拉到 30px, 三者底边齐(Tk 会把 Entry 的文字
            # 垂直居中在额外空间里, 视觉正常)。
            # padx 只声明左边那一份: 右边的间隙归后面的 hint 管
            # (padx=(_CTL_GAP, 0))。左右都写的话两边叠加成 12px,
            # 同一行四个间隙就成了 6/12/6/6。
            entry.pack(side="left", padx=(_CTL_GAP, 0), fill="y")
            # fill=x + expand=True: 不带这两个, Label 在 side=left 下
            # 只拿文本请求宽度, 而筛选栏右边还压着两个按钮 —— 空间一紧
            # pack 先压后声明的元素, 实测窗口 800 宽时这行 417px 的
            # "显示 59/59 行 (还有 29 行未显示)..."只剩 352px, 722 宽时
            # 只剩 274px, 右边的内容(包括"按 Esc 关闭窗口")直接看不见。
            # 截断由 _refresh_tree 里做, 这里只负责把地盘要过来。
            hint = tk.Label(fbar, text="", anchor="w", bg=_BG, fg=_MUTED,
                            font=_FONT_UI)
            # 只占位, 真正 pack 在下面两个按钮之后: side=right 组的最前面
            # 加 expand=True。这样空间一紧, pack 压的是 expand 的这个
            # Label, 两个按钮的请求宽度始终被满足 —— 放在 left 组里试过,
            # 实测窗口 900 宽时 "置顶: 开" 先被切掉一半(53px -> 29px)。
            fvar.trace_add("write",
                           lambda *_a: self._set_filter(fvar.get()))

            def _toggle_top():
                top_on[0] = not top_on[0]
                root.attributes("-topmost", top_on[0])
                pin.config(text="置顶: 开" if top_on[0]
                           else "置顶: 关")

            pin = tk.Button(fbar, relief="flat", bg=_BTN_BG, fg=_FG,
                            activebackground=_BTN_HOVER, activeforeground=_FG,
                            font=_FONT_UI, cursor="hand2",
                            text="置顶: 开" if top_on[0]
                            else "置顶: 关",
                            command=_toggle_top)
            pin.pack(side="right", padx=(_CTL_GAP, 0))

            def _sort_btn_label():
                sort_btn.config(text=sort_button_text(self.sort_state))

            def _reset_sort():
                # 默认档(auto)没有表头, 点过某列后没了回头路; 这个
                # 按钮就是那条回头路, 一键回到三面同序的活动量排序。
                self.sort_state = {"col": "auto", "desc": True}
                _sort_btn_label()
                refresh()

            sort_btn = tk.Button(fbar, relief="flat", bg=_BTN_BG,
                                 fg=_MUTED, activebackground=_BTN_HOVER,
                                 activeforeground=_FG, font=_FONT_UI,
                                 cursor="hand2", command=_reset_sort)
            sort_btn.pack(side="right", padx=(_CTL_GAP, 0))
            _sort_btn_label()
            # 在两个按钮之后 pack: side=right 组的最前一个 + expand=True,
            # 空间一紧先压它, 按钮的请求宽度始终被满足。
            # ipady 与左边的"筛选:"同一个数: 两个 Label 都要补到行高,
            # 不然底边比 Entry/按钮矮 3px。
            hint.pack(side="right", fill="x", expand=True,
                      padx=(_CTL_GAP, 0),
                      ipady=_fbar_ipady)

            tree = ttk.Treeview(root, columns=cols, show="headings", height=12)
            for cid, text in _COL_LABELS.items():
                # 列头悬停解释跟在 Web 面板用同一份 _HDR_TIPS: 光看
                # "专用MiB" 也看不出是不是跨进程求和 —— 列名写清了单位
                # (字节 / 1048576 = MiB), 口径还要靠悬停讲。
                # Web 那边 title 属性自带, 托盘这边没有等价物, 挂到
                # Enter/Leave 上自己弹。
                # 点列头要当场重排: 只改 sort_state 的话要等下一轮 1 秒
                # 刷新才见效, 而"复原排序"按钮是立即的 —— 同一种操作两种
                # 手感。refresh 定义在下面, lambda 调用时才查名, 赶得上。
                tree.heading(
                    cid, text=text,
                    command=lambda c=cid: (self._toggle_sort(c),
                                           _sort_btn_label(),
                                           refresh()))
                # **所有列都不 stretch**, 余量由收尾按表格实占现算。
                # §189 原来让 name 独占 stretch(True), 那时余量归它是
                # 对的办法; 但 §190 发现 stretch 列的 width 会被容器
                # **改写**(实测: 请求 200 -> 实占 748), 于是用户拖动
                # 存下来的 name 宽度**从来没生效过** —— 存了, 记了,
                # 下次开面板就被容器改回去。
                # 现在 width 全部按请求值固定, 收尾再把 name 撑到
                # "表格实占减去其余列"或者"用户存的那个数"(取小)。
                # name 左对齐: 进程名是文字, 居中会让长短名字的首字母
                # 参差不齐, 扫一列名字时眼睛要来回跳。
                tree.column(cid, width=widths.get(cid, defaults[cid]),
                            anchor="w" if cid == "name" else "center",
                            stretch=False)
                if cid == "name":
                    # 名字列的数据格悬停给**全名**: 单元格里是裁过的
                    # 短名(§192), 而用户悬停恰恰是为了看被裁掉的那截。
                    # 全名按 pid 从 _full_names 取, 取不到就不弹。
                    _bind_tree_tip(
                        tree, cid, _HDR_TIPS.get(cid, ""),
                        cell_of=lambda vals: _full_name_of(vals))
                else:
                    _bind_tree_tip(tree, cid, _HDR_TIPS.get(cid, ""))
            def _full_name_of(vals):
                """行 values -> 该进程的**原始**名字(裁切前)。

                单元格第 0 列是裁过的短名, 拿它当全名就等于把省略号
                写进名单; 第 1 列是 pid, 用它去 _full_names 查原文。
                查不到(占位行/刚被筛掉)返回空串, 调用方据此不弹。
                """
                pid = _row_pid(vals)
                if pid is None:
                    return ""
                return getattr(self, "_full_names", {}).get(str(pid), "")

            for cls, color in _HEAT_COLOR.items():
                if cls:
                    tree.tag_configure(cls, foreground=color)
            # 前景归热度 tag 管, 背景归隔行 tag 管, 两个 tag 各管一头
            tree.tag_configure(_ROW_ALT_TAG, background=_ROW_ALT_BG)
            # pady 只写下边: grid 那条教训在 pack 上一样成立 —— 相邻两
            # 个区块的间距 = 上一个的 pady 下 + 下一个的 pady 上。表格原
            # 来写裸 pady=_BLOCK_GAP(上下各 4), 与筛选栏底部的 4 叠成
            # 8px, 而汇总卡->筛选栏、表格->趋势图两处都是 4px: 区块间距
            # 成了 4/8/4, 疏密不匀(实测筛选栏底边 96, 表格顶边 104)。
            # 改成 (0, _BLOCK_GAP) 之后三处一样。约定: 每个区块只声明
            # 自己的下边距, 上边距一律 0(汇总卡顶部那 8 是窗口上沿)。
            tree.pack(fill="both", expand=True, padx=_PANEL_PAD,
                      pady=(0, _BLOCK_GAP))

            # Esc: 有筛选词先清空, 已经空了才关窗 (和常见工具的套路一致)
            def _on_escape(_event=None):
                # 清完筛选词顺手把键盘还给表格。不还的话用户按完 Esc 按
                # 方向键, 动的还是输入框里的光标, 表格一动不动 —— 键盘
                # 导航在最常用的那个出口上断掉, 而且看不出是为什么。
                if fvar.get():
                    fvar.set("")
                    try:
                        tree.focus_set()
                    except Exception:
                        pass
                    return "break"
                on_close()
                return "break"

            entry.bind("<Escape>", _on_escape)
            root.bind("<Escape>", _on_escape)
            root.bind("<Control-f>", lambda _e: entry.focus_set())

            # 趋势图与底部两行状态各自装进"尺寸不向外传播"的 Frame 里。
            # 以前它们直接 pack 在 root 上, 而 Treeview 是 fill=both +
            # expand=True: 纵向预算一旦不够(470px 的默认窗口实测缺口 89px),
            # pack 就把这两个部件按剩余空间压扁 —— 趋势图 Canvas 实测只有
            # 1px 高, 底部那两行"刷新节奏/快捷键"和"采样 N 轮"同样 1px,
            # 用户根本看不见, 而代码里 height=46 写得明明白白。
            # 表格少了可以滚动, 趋势图和状态行少了没有任何补救, 所以这里
            # 让它们保底: Frame 高度锁死, 不许被邻居挤掉。
            spark = tk.Canvas(root, height=_SPARK_H, bg=_PANEL_BG,
                              highlightthickness=0)
            spark_box = tk.Frame(root, bg=_PANEL_BG, height=_SPARK_H)
            spark_box.pack_propagate(False)
            # 下方留 10px, 与 Web 面板 .sparkwrap 的 margin:0 0 10px 同一个
            # 数。原来是 pady=(0,0): 趋势图底边直接贴住底部状态行, 折线和
            # 那两行灰字之间一点空隙都没有, 而 Web 面板那边是 10px。
            spark_box.pack(fill="x", padx=_PANEL_PAD,
                            pady=(0, _SPARK_GAP))
            spark.pack(in_=spark_box, fill="x")

            # 和 Web 面板同一把尺: 弱化色在卡片底上必须过 AA。
            # 这行(核显/独显名 + 刷新节奏 + 键盘/右键入口)是面板底部唯一
            # 的状态说明, 读不出来等于没有。快捷键不说出来就等于没有 ——
            # 键盘用户看不见菜单, 只有这一行告诉他们回车能干什么。
            # 会话累计: 采了多少轮、抓到多少超标、迁走几个。btop / bottom
            # 把这类数摆在台面上 —— 只报"刷新: 1 秒"的话, 监控是不是真在
            # 干活只能靠猜, 而"0 轮"和"3000 轮 0 命中"是两个完全不同的状态。
            # 两行各 22px(字号 9 的 linespace 是 16, 上下留 3px)+ 行间 2px
            # + 底部 6px: 合计 52px —— 这是**默认缩放**下的账面。
            # tk scaling 一变 Label 的请求高就跟着变(§188 实测:
            # 150% 25px / 175% 27px / 200% 30px / 250% 36px), 框锁死
            # 52 的话里面那两行照样被裁 —— 窗高够了也没用, 这是第二层。
            # 所以按当前字体真量一遍, 与账面取大: 低 DPI 下仍是 52
            # (账面比实测宽裕), 高 DPI 下跟着长。
            # 探针用 pack 而不是 _ctl_h: 后者内部是 w.grid(), 而面板
            # 这个 root 已经在用 pack —— 同一个容器混用两种几何管理器
            # 会 TclError("pack is already managing its content"),
            # 整个面板建不出来。量完就 destroy, 不留痕。
            _probe = tk.Label(root, text="x", anchor="w", fg=_MUTED,
                              font=_FONT_UI)
            _probe.pack()
            root.update_idletasks()
            _status_need = (2 * int(_probe.winfo_reqheight())
                            + _STATUS_LINE_GAP + _STATUS_BOTTOM_PAD)
            _probe.destroy()
            bottom = tk.Frame(root, bg=_BG,
                              height=max(_STATUS_H, _status_need))
            bottom.pack_propagate(False)
            # 底部状态区不带外层内边距: 它里面的两行 Label 各自有
            # padx=_PANEL_PAD, 外层再来一次就成了 16px, 会比其他区块
            # 多缩进一半。
            bottom.pack(fill="x", padx=0, pady=(0, 0))
            # font=_FONT_UI 不能省: 这两行是全面板唯一没带字体的文本,
            # 不带的后果有两个 —— 一是它们用 TkDefaultFont(Microsoft
            # YaHei UI), 与同窗其余文字(Segoe UI Variable Text)不是
            # 一张脸; 二是它的行高 23px, 而下面这笔账按 22px 算,
            # 少算的 1px x 2 行正好把第二行压掉 2px(实测 23 -> 21)。
            tip = tk.Label(bottom, text="", anchor="w", fg=_MUTED,
                           font=_FONT_UI)
            tip.pack(fill="x", padx=_PANEL_PAD,
                     pady=(0, _STATUS_LINE_GAP))
            count = tk.Label(bottom, text="", anchor="w", fg=_MUTED,
                             font=_FONT_UI)
            count.pack(fill="x", padx=_PANEL_PAD,
                       pady=(0, _STATUS_BOTTOM_PAD))

            # 右键菜单: 永不迁移
            menu = tk.Menu(root, tearoff=0)

            def _never(event):
                # 右键先把选中项移到光标这一行, 否则下面的"永不迁移此程序"
                # 会按上次左键选中的那行行事 —— 右键 B 行却把 A 加了名单。
                if self._pick_row(tree, event.y) is not None:
                    menu.tk_popup(event.x_root, event.y_root)

            def _never_add():
                sel = tree.selection()
                if not sel:
                    return
                vals = tree.item(sel[0], "values")
                # 名字解析在 _excluded_name 里: 见它文档, 这里只用
                # 结果 —— None 就是占位行, 不写名单(也不弹"已加入")。
                pname = self._excluded_name(vals)
                if pname is None:
                    return
                self._never_migrate(pname, tip)

            menu.add_command(label="永不迁移此程序", command=_never_add)
            tree.bind("<Button-3>", _never)
            tree.bind("<Double-1>",
                      lambda e: self._open_detail(tree, e))

            # 键盘导航, 参照 htop / nvtop / 任务管理器的表格交互:
            # ↑↓ 移动选中(这条 ttk.Treeview 自己就会, 不用重造, 缺的是
            # "选中项要活着跨过每秒一次的重渲染", 见 _refresh_tree 的
            # keep_pid), 回车进详情, Del 永不迁移, "/" 或 Ctrl-F 回筛选框。
            def _never_key(_event=None):
                _never_add()
                return "break"

            def _focus_filter(_event=None):
                if entry.focus_get() is not entry:
                    entry.focus_set()
                return "break"

            def _seed_selection(last=False):
                """空选中态下按方向键: 先把光标放到第一行/最后一行。

                ttk.Treeview 实测(见 .tmptest/probe_tk.py): 选中集为空时
                按 Down 什么都不会发生 —— 键盘用户必须先拿鼠标点一行, 方向
                键才认。htop / nvtop 这类工具不这样, 它们永远有个光标。
                这里补上“播种”。已经选中的话什么都不做 —— 移动交给 ttk
                自己的绑定。
                """
                if _sel_item(tree) is not None:
                    return False
                kids = tree.get_children()
                if not kids:
                    return False
                iid = kids[-1] if last else kids[0]
                tree.selection_set(iid)
                try:
                    tree.focus(iid)
                    tree.see(iid)
                except (AttributeError, TypeError):
                    pass
                # 已经替用户落了脚, 就得拦住 ttk 自己的上下键绑定: 不拦的
                # 话它会把光标再推一格, 第一次按 Down 直接跳到第二行。
                return True

            def _seed_down(_event=None):
                return "break" if _seed_selection() else None

            def _seed_up(_event=None):
                return "break" if _seed_selection(last=True) else None

            # 面板一开就把键盘交给表格: 否则第一次按方向键没人理, 用户
            # 会以为这个面板没有键盘支持。窗口还没映射时 focus_set 会抛
            # TclError, 那也只是一次焦点变故, 不该把整个面板搭到一半。
            try:
                tree.focus_set()
            except Exception:
                pass

            tree.bind("<Return>", lambda _e=None: self._open_detail(tree))
            tree.bind("<KP_Enter>", lambda _e=None: self._open_detail(tree))
            tree.bind("<Delete>", _never_key)
            tree.bind("<Down>", _seed_down)
            tree.bind("<Up>", _seed_up)
            root.bind("<Return>", lambda _e=None: self._open_detail(tree))
            root.bind("<slash>", _focus_filter)

            # 排序也要能用键盘使: 以前只有点表头一条路, 而这张表默认就是
            # 按活动量排的, 想改成"按专用显存看"非得摸鼠标。参照 nvtop 的
            # s / r 两个键: s 循环换列, r 反转方向。
            _SORT_CYCLE = ("auto", "name", "pid", "gpu", "igpu",
                           "dgpu", "dmem", "smem", "pref")

            def _not_typing(_event=None):
                # 筛选框里按 s/r 是打字, 不是命令。回车同理 —— 输入框拿
                # 着焦点时这些键一概不劫走。
                return entry.focus_get() is not entry

            def _sort_cycle(_event=None):
                if not _not_typing():
                    return
                cur = self.sort_state.get("col", "auto")
                try:
                    nxt = _SORT_CYCLE[(_SORT_CYCLE.index(cur) + 1)
                                      % len(_SORT_CYCLE)]
                except ValueError:
                    nxt = "auto"
                self._toggle_sort(nxt)
                _sort_btn_label()
                refresh()
                return "break"

            def _sort_reverse(_event=None):
                if not _not_typing():
                    return
                self.sort_state["desc"] = not self.sort_state["desc"]
                _sort_btn_label()
                refresh()
                return "break"

            tree.bind("<s>", _sort_cycle)
            tree.bind("<r>", _sort_reverse)
            root.bind("<s>", _sort_cycle)
            root.bind("<r>", _sort_reverse)
            # 快捷键不说出来就等于没有。底部状态行已经很长, 塞进去会被
            # 窗口右沿切掉; 挂在"复原到自动"按钮上 —— 用户找排序入口时
            # 鼠标本来就会划过它。
            _bind_tip(sort_btn, "点击表头或按 s 循环切换排序列, r 反转方向; "
                                "Esc 之后方向键回到表格")

            def refresh():
                # 任何异常都不允许中断 after 链, 否则面板从此不再刷新;
                # 但也不能一声不吭, 详见 _safe_refresh
                # 值没变就跳过整树重画(见 _panel_render_due); after 照续, 链不断。
                if self._panel_render_due():
                    self._safe_refresh(tree, tip, card_labels, hint, spark,
                                       count)
                if self.panel_open and not self.stop:
                    root.after(1000, refresh)

            def on_close():
                self.panel_open = False
                self._ui_windows -= 1
                try:
                    # geometry 过一遍**和读档同一道筛子**再存(§194)。
                    # 不过筛子的话, 用户把窗口拖出屏幕/拖到已拔掉的副屏
                    # 之后关窗, panel_ui.json 里就落下一个越界坐标 ——
                    # 下次靠读档时再筛, 用户看到的是"位置没记住", 而且
                    # 文件里的人眼读数也是错的。写的时候就是合法值,
                    # 读的那一侧就只剩兜底作用。
                    _gsw, _gsh = _screen_size(root)
                    ui = {"geometry": _onscreen_geometry(
                              root.geometry(), _gsw, _gsh),
                          "topmost": top_on[0],
                          "filter": self.filter_text,
                          "sort": dict(self.sort_state),
                          "widths": {c: tree.column(c, width=None)
                                     for c in cols}}
                    # 和 config.json 同一个道理: 直接 open("w")
                    # 会先清空再 dump, 关窗时被杀就留下半截
                    # JSON —— 下次开面板全部布局回默认。
                    write_json_dict(_UI_FILE, ui)
                except (OSError, ValueError):
                    pass
                root.destroy()

            root.protocol("WM_DELETE_WINDOW", on_close)
            # 保底高度按**当前 DPI** 现算一遍(§188)。_PANEL_MIN_H=680
            # 是默认缩放下的账面, 而 tk scaling 一变各块的请求高就跟着
            # 变: 实测 scaling 1.75(175% 缩放, Win 笔记本常见档)状态区
            # 被 pack 压到 49/52, 第二行"会话累计"只剩 19px; 2.0 时
            # 42/52, 那行剩 12px; 2.5 时 28/52, 那行剩 **1px** ——
            # 与 §14391ee 记的 630 那一档同一个症状, 只是触发条件从
            # "保底数字写小了"换成"缩放放大了内容"。
            # 只涨不收: 面板可以拖大, 用户摆的尺寸算数(与两个对话框
            # 不同 —— 那两个不可拖, 窗高就该等于内容)。也不越过
            # §182 那道屏幕上界: 宁可少几行表格, 不把底部搬出屏幕。
            # name 列的宽度: 取「表格实占减去其余列」与「用户存的那个数」
            # 的小者, 两者都没有就填满可用空间。stretch=False 之后
            # width 就是实占宽度, 所以这里算完就是最终布局。
            # 必须在 update_idletasks 之后算 —— 表格实占那会儿才知道。
            try:
                root.update_idletasks()
            except Exception:
                pass
            _fit_name_column(tree, cols, widths.get("name"))
            # 窗口尺寸变了要重算 name 列(§191): stretch=False 之后列宽
            # 是定死的, 不重算的话用户把窗口拖窄, 七列会被推出视口。
            # 上次的 name 列宽。**必须记住**: <Configure> 在拖动过程中
            # 会连发几十次, 每次都在整表上逐行重写 values 是白烧主线程;
            # 也更不能每来一次就清渲染闸 —— 那等于把 §181 的闸整个废掉,
            # 面板在拖动时每秒整树重画一次。
            _last_name_w = [None]

            def _on_tree_resize(_event=None):
                _fit_name_column(tree, cols, widths.get("name"))
                # 列宽变了, 行里的名字也得按新宽度重裁(§192): 名字是
                # 按**插入那一刻**的列宽裁的, 窗口拖窄之后它就长了,
                # Treeview 会在列界内再硬切一刀 —— 省略号没了, 又退回
                # "看不出被截过"的老样子(它不会画到隔壁列里, 实测)。
                try:
                    cur_w = int(tree.column("name", "width"))
                except Exception:
                    return
                if cur_w == _last_name_w[0]:
                    return
                _last_name_w[0] = cur_w
                _reclip_tree_names(tree, getattr(self, "_full_names", {}))
                # 重裁只改了名字列, 其余列的数字/热度还是上一帧的。让
                # 下一轮周期刷新跑一次完整 _refresh_tree, 把痕迹抹平:
                # 清掉闸的签名即可, 不必在这里直接重画(这回调可能在
                # 布局中间被调用, 当场 delete/insert 会抖动)。
                self._last_render_sig = None
            tree.bind("<Configure>", _on_tree_resize, add=True)
            # 循环到量稳(最多三遍): Treeview 的行高与折行要等
            # update_idletasks 之后才算得准。
            need = -1
            for _ in range(3):
                root.update_idletasks()
                got = int(root.winfo_reqheight())
                cur = _parse_geometry(root.geometry())
                if cur and got > cur[1]:
                    _w, _h, _x, _y = cur
                    _ceil = _panel_ceiling(_sh)
                    _new = min(got, max(_ceil, _PANEL_MIN_H))
                    if _new > _h:
                        root.geometry("%dx%d%+d%+d"
                                      % (_w, _new, _x, max(0, _y)))
                if got == need:
                    break
                need = got
            refresh()
        except Exception:
            if counted:
                self._ui_windows -= 1
            self.panel_open = False
            # 这一条以前是彻底静默的: 异常吞掉、不记一行、窗口也不收。
            # 于是面板打不开时用户看到的是"菜单点了没反应", 而
            # tray_debug.log / tray_error.log 里一个字都没有 —— 想排查
            # 都没有抓手。与 _safe_refresh 一个道理: 罪证要留下。
            import traceback
            _dbg("面板建立失败:\n" + traceback.format_exc())
            # 半建的窗口得收掉: root/控件已经建了一半, 不 destroy 的话
            # 每点一次"打开实时面板"就漏一个看不见的窗口, 越漏越多。
            try:
                root.destroy()
            except Exception:
                pass

    @staticmethod
    def _canvas_label(canvas, x, y, anchor, text, color):
        u"""在 Canvas 上写一行带底垫的小字, 折线从底下穿过也读得出来。

        create_text 的锚点四周留不下间隙, 而角标钉在 (w-6, 6)、
        spark_y_of 峰值时的 y 也正好是 6(顶部余量就 6px): 占用冲到顶
        的那天, 折线末段会直接穿过"近30分钟 峰值xx%"那行字 —— 实测
        末段 11 个点全落在角标的 bbox 里, 字被线切成两半。
        Web 侧同样: .corner 是 top:3px, 也撞。

        角标放哪个角都躲不开: 折线首点在左、末点在右, 固定在一角总有
        一半序列会撞上; 把折线可绘高度砍一半去躲它又太贵(拿起伏换
        不穿字)。所以给文字垫一块与画布同色的底: 线从字底下过, 字
        照样是完整的。底色必须先画 —— Canvas 按创建顺序叠。
        """
        item = canvas.create_text(x, y, anchor=anchor, fill=color,
                                   font=_FONT_UI, text=text)
        try:
            box = canvas.bbox(item)
        except Exception:
            return item
        if not box:
            return item
        # 底垫比文字大 2px, 免得字的边缘正贴着折线
        canvas.create_rectangle(box[0] - 2, box[1] - 1,
                                 box[2] + 2, box[3] + 1,
                                 fill=_PANEL_BG, outline="")
        # 矩形盖住了刚才那行字, 重新画一遍让它回到最上层
        canvas.tag_raise(item)
        return item

    def _draw_sparkline(self, canvas, threshold=0):
        """画趋势线 + 阈值线。没这条线, 就看不出什么时候会被判成高占用。"""
        try:
            canvas.delete("all")
            # 窗口与 x 轴与 Web 面板共用同一套: 老代码取最后 180 点、
            # 按序号等距, 休眠唤醒后几小时的空白会被画成一段连续曲线,
            # 和角标上的"近 2.0 小时"当场对不上
            pts = spark_points(self.history)
            w = int(canvas.winfo_width() or 860)
            h = int(canvas.winfo_height() or 46)
            # 阈值线在空态时也要画。老代码在这里直接 return, 只留一句
            # "无采样数据" —— 而空态恰恰是最需要参考基准的时候: 用户想
            # 知道"阈值在哪、我离它多远", 却只有一句干巴巴的提示。
            # btop 在数据不足时同样保留参考线, 这里跟着学。
            if len(pts) < 2:
                canvas.create_text(
                    w / 2, h / 2, fill=_MUTED,
                    text="核显占用趋势 (每 10 秒一点)"
                    if len(self.history) < 2 else
                    "最近 30 分钟无采样数据 (暂停监控或休眠后会出现)")
                if threshold:
                    y = spark_y_of(threshold, h,
                                   max(30.0, float(threshold) * 1.15))
                    canvas.create_line(0, y, w, y,
                                       fill=_HEAT_COLOR["hot"],
                                       dash=(3, 3))
                    self._canvas_label(canvas, 5, y - 7, "nw",
                                        f"迁移阈值 {threshold:g}%",
                                        _HEAT_COLOR["hot"])
                return
            ymax = spark_ymax(pts, threshold)
            coords, x_last, x_first = spark_geometry(pts, w, h, ymax)
            # 先铺填充, 再画阈值线, 最后画折线。
            # 阈值线得在填充上面: 折线翻到阈值上方时,
            # 先画的那半截会被填充整块盖掉, 阈值就时有时无了。
            canvas.create_polygon(coords + [x_last, h, x_first, h],
                                  fill=_SPARK_FILL, outline="")
            if threshold:
                y = spark_y_of(threshold, h, ymax)
                canvas.create_line(0, y, w, y, fill=_HEAT_COLOR["hot"],
                                   dash=(3, 3))
            canvas.create_line(coords, fill=_HEAT_COLOR["cool"], width=2,
                               smooth=True)
            if threshold:
                self._canvas_label(canvas, 5, y - 7, "nw",
                                   f"迁移阈值 {threshold:g}%",
                                   _HEAT_COLOR["hot"])
            self._canvas_label(canvas, w - 6, 6, "ne",
                               spark_corner_text(pts), _MUTED)
        except Exception:
            pass

    def _open_detail(self, tree, event=None):
        """进详情: 鼠标双击给坐标, 键盘给当前选中行, 两条路同一去处。

        以前只认 event: 于是"回车看详情"在键盘上没有任何入口,
        而这个面板的正文就是一张表, 键盘用户只能看不能用。
        """
        item = None
        if event is not None:
            item = tree.identify_row(event.y)
        else:
            item = _sel_item(tree)
        if not item:
            return
        vals = tree.item(item, "values")
        pid = _row_pid(vals)
        if pid is None:
            return
        self._ui_post(self._detail_build, pid, list(vals))

    def _detail_build(self, pid, vals):
        """进程详情窗: 同样挂在 UI 线程那一个解释器上。"""
        if self._ui_root is None:
            return
        counted = False
        try:
            root = tk.Toplevel(self._ui_root)
            counted = True
            self._ui_windows += 1
            root.title(f"进程详情 - pid {pid}")
            # 纵向预算(实测, 按 _FORM_ROW_PITCH=32 算): 8 行 x 32
            # + pady _DIALOG_PAD_Yx2 = 272, 按钮行 _DETAIL_BTN_PAD_Y
            # x2 + 28 = 44, 合计 316 —— _DETAIL_MIN_H=320 留得出余量。
            # 原来是 300: 行距 27px 时刚好, 提到 31 之后 reqheight
            # 310, 底边那行会被裁掉一半。
            # 这个 geometry 只是初始尺寸(也是下限), 收尾按内容现算。
            root.geometry("520x%d" % _DETAIL_MIN_H)
            root.attributes("-topmost", True)
            try:
                root.iconbitmap(_APP_ICON)
            except Exception:
                pass
            info = pid_to_name(pid)
            # 系统/受保护进程 OpenProcess 被拒, 快照只给得出名字: 完整路径
            # 是注册表首选项的键, 拿不到就只能显示"未知", 按钮也点不得
            full = info[1] if info and info[1] else "未知 (需要管理员权限)"
            name = info[0] if info else "?"

            # 启动时间 (GetProcessTimes)
            start_str = "未知"
            k32 = ctypes.WinDLL("kernel32")
            k32.OpenProcess.restype = ctypes.c_void_p
            h = k32.OpenProcess(0x1000, False, pid)   # QUERY_LIMITED
            if h:
                class FT2(ctypes.Structure):
                    _fields_ = [("dw", ctypes.c_ulonglong * 2)]
                ct_, et_, kt_, ut_ = FT2(), FT2(), FT2(), FT2()
                if k32.GetProcessTimes(h, ctypes.byref(ct_),
                                       ctypes.byref(et_), ctypes.byref(kt_),
                                       ctypes.byref(ut_)):
                    # dw 是 c_ulonglong 数组, 下标取出来就是 int(注意别再
                    # 包一层 ctypes 类型, 那种实例不能参与浮点除法)
                    ft = ct_.dw[0] | (ct_.dw[1] << 32)
                    if ft:
                        ts = ft / 1e7 - 11644473600
                        start_str = time.strftime(
                            "%Y-%m-%d %H:%M:%S", time.localtime(ts))
                k32.CloseHandle(ctypes.c_void_p(h))

            snap = self.snapshot or {}
            # 双击落在两次刷表之间时, 进程可能正好退出、pid 被复用,
            # 或者从"真在算"掉成噪声行。这个窗口里每个数都得是点击
            # 那一行的同一刻(行里带齐了 GPU%/核显%/独显%/两份显存),
            # 不能 GPU% 读行、显存读快照 —— 那样会冒出"45.2% 却是 0MB"
            # 这种自己打自己的读数。pid 不在快照里更要说明白, 不然
            # 用户会把这一排 0 当成"现在就是这么闲"。
            gone = bool(snap) and not any(
                pid in (snap.get(k) or {})
                for k in ("pid_names", "util_by_pid", "gpu_all_by_pid",
                          "dgpu_util_by_pid"))
            ig = _row_num(vals, 3)
            dg = _row_num(vals, 4)
            de = _row_num(vals, 5)
            sh = _row_num(vals, 6)
            # 判定抽去 gpu_monitor.gpu_where_text: 两侧噪声地板要和
            # row_is_noise 同一档, 详情窗不能跟面板说两样话
            where = gpu_where_text(ig, dg)

            frm = tk.Frame(root)
            # 不写 expand(§169), 与设置窗同一个理由: expand 的 frm 吞掉窗高
            # 保底的松弛(320 比内容多 8px), 而 grid 行没有 weight, 松弛
            # 全落在「最后一行 -> 按钮行」那一段里, 实测把视觉间隙撑到
            # 22px。去掉之后回到 _DIALOG_PAD_Y + _DETAIL_BTN_PAD_Y =
            # 16, 与设置窗同值。
            frm.pack(fill="both",
                     padx=_DIALOG_PAD_X, pady=_DIALOG_PAD_Y)
            lines = [
                ("进程名", name), ("PID", str(pid)),
                ("完整路径", full), ("启动时间", start_str),
                ("当前所在", where),
                ("GPU 首选项", self._pref_status(full)),
                ("GPU% / 核显% / 独显%",
                 f"{vals[2]} / {vals[3]} / {vals[4]}"),
                ("专用/共享内存", f"{de:.0f} MiB / {sh:.0f} MiB"),
            ]
            if gone:
                lines.insert(0, ("注意",
                                   "该进程已不在本轮采样中(可能已退出或 pid 被复用), "
                                   "下面是点击那一行的读数"))
            pref_label = None
            # 行距与设置窗同一把尺(_FORM_ROW_PITCH): 详情窗 8 行原来
            # 也是裸 pady=2, Label 23px 加 2 是 27px 行距, 比设置窗
            # 输入行的 25px 宽、比主面板表格的 32px 窄 —— 三个窗口
            # 三种疏密。现在两窗都带 font=_FONT_UI, Label 22px, 与
            # 表格 32px 同一密度。
            det_ipady = _row_ipady(_ctl_h(frm, tk.Label, text="x",
                                           anchor="ne", font=_FONT_UI))
            for i, (k, v) in enumerate(lines):
                tk.Label(frm, text=k + ":", anchor="ne", fg=_MUTED,
                         font=_FONT_UI).grid(
                    row=i, column=0, sticky="ne", ipady=det_ipady)
                # wraplength 不能比右列真能用的宽度大: 520 宽窗减掉
                # padx _DIALOG_PAD_Xx2 之后, 键名列多宽看字体 —— 本行
                # Label 带 font=_FONT_UI, 实测 132, 右列可用 364; 换
                # 成更宽的字体(默认 Tk 字体量同一批键名是 141)只剩
                # 355。值 Label 自己左边还有 §173 补的 6px 间隙
                # (padx=(_CTL_GAP, 0)), 折行真正能用的宽度是 358 /
                # 349: 345 两份都进得去(余量 13 / 4), 窄的那份就是
                # 留给字体差异的余量: 换台机器 _FONT_UI 的度量变了,
                # 先报警的是它。写 380 的话 Tk 直接把这一行画到窗外
                # (它只保证折到 wraplength, 不保证折得进窗)。
                # 键名列 -> 值列这 6px 是 §173 补上的。原来一个 padx 都
                # 没写, 而键名列是右对齐的(anchor="ne"), 列宽由最宽的
                # 那个键("GPU% / 核显% / 独显%:")撑满 —— 于是每一行键的
                # 冒号都正好落在列右缘, 值列左缘就是列右缘, 视觉间隙
                # 0px: "进程名:" 与 "chrome.exe" 磨在一起(实测改前
                # 八行全是 0)。§162 立的规矩是"同一行相邻控件之间的横向
                # 间隙 = _CTL_GAP", 可那两个对话框的 grid 列从头到尾没
                # 被这条规矩覆盖到: 设置窗的键是左对齐的, 短键后面自然空
                # 27~43px, 一眼看不出有问题; 详情窗的键右对齐, 空的部分
                # 全落在键的左边, 右边正好贴死。
                # 外部参照与 §162 同一份: 反编译 AIDA64 Engineer 5.20 的
                # 二进制 DFM 里, 按钮<->按钮横向 gap 6px、标签<->字段 5px,
                # 没有任何一处相邻控件是 0px 贴在一起的。
                # padx 声明在值列自己身上(只管左边那一份), 键名列不写:
                # 每个间隙只许一个属主, 两边都写就叠成 12px(§162 同款坑)。
                lb = tk.Label(frm, text=v, anchor="w",
                              wraplength=_DETAIL_WRAP_PX,
                              justify="left", font=_FONT_UI)
                lb.grid(row=i, column=1, sticky="w", ipady=det_ipady,
                        padx=(_CTL_GAP, 0))
                if k == "GPU 首选项":
                    pref_label = lb
            frm.columnconfigure(1, weight=1)

            def do_set():
                if not os.path.isfile(full):
                    self._detail_msg(root, "拿不到完整路径, 写不了 GPU 首选项")
                    return
                if self._pref_apply(full):
                    self._pref_refresh_label(pref_label, full)
                    self._detail_msg(root, f"已设为独显: 重启 {name} 后生效")
                else:
                    self._detail_msg(root, "写入注册表失败, 首选项未改变: "
                                           f"{self._pref_err_text()}")

            def do_unset():
                if not os.path.isfile(full):
                    self._detail_msg(root, "拿不到完整路径, 写不了 GPU 首选项")
                    return
                if self._pref_apply(full, clear=True):
                    self._pref_refresh_label(pref_label, full)
                    if getattr(self, "_pref_err", None) == "noop":
                        self._detail_msg(root,
                                         f"{name} 本来就没有独显设置")
                    else:
                        self._detail_msg(root, f"已清除 GPU 设置: {name}")
                else:
                    self._detail_msg(root, "未能清除: "
                                           f"{self._pref_err_text()}")

            def close():
                self._ui_windows -= 1
                root.destroy()

            btns = tk.Frame(root)
            btns.pack(pady=_DETAIL_BTN_PAD_Y)
            # 第一个按钮不带 padx: 它左边没有邻居, 这一份 6px 是孤儿声明
            # —— §162 立的规矩是"每个间隙只许有一个属主": 左边的元素不
            # 声明自己的右边距, 右边的元素用 padx=(_CTL_GAP, 0) 声明它
            # 左边那一份, 而最左这个元素的左边根本没有间隙可归属。带着它,
            # 三个按钮的视觉组在 btns 里是左 6 / 右 0, 而 btns 按窗心居中
            # (pack 默认 anchor=center) —— 整组偏离窗心 2.5px(实测 520 宽窗:
            # 视觉组中心 262.5, 窗心 260)。筛选栏那一行同规矩: 最左的
            # _filter_hint 不带 padx, 由它右边的输入框声明那一份。
            tk.Button(btns, text="立即设为独显", command=do_set,
                      font=_FONT_UI).pack(side="left")
            tk.Button(btns, text="撤销独显设置", command=do_unset,
                      font=_FONT_UI).pack(
                side="left", padx=(_CTL_GAP, 0))
            tk.Button(btns, text="关闭", command=close,
                      font=_FONT_UI).pack(side="left",
                                        padx=(_CTL_GAP, 0))
            root.protocol("WM_DELETE_WINDOW", close)
            # Esc 关窗: 面板那边 Esc 已经是"收起键盘面板"的通用键, 详情窗
            # 不认它的话, 键盘用户得把手挪回鼠标去点那个"关闭"按钮 ——
            # 而这个窗存在的全部理由就是让键盘用户少碰鼠标。
            root.bind("<Escape>", lambda _e=None: close())
            _darken_tree(root)
            # 窗高按内容现算, 不认死 _DETAIL_MIN_H: gone 分支会多插
            # 一行, 折行的"注意"还占两行, 9 行实测 reqheight 364 ——
            # 写死 320 的话 pack 从后声明的按钮行身上扣, 三个按钮实测
            # 被压成 1px(与 §154 主面板 470、§157 设置窗 460 同一个
            # 坑: 保底尺寸的账对不上真实请求)。
            #
            # **两个方向都要跟**(§187): 原来只在 got > 保底时才设,
            # 内容比保底小时窗高停在初始值上, 松弛沉到按钮行下方 ——
            # 回退字族下实测 Segoe UI 9 内容 306 < 保底 316, 上 8 下 18;
            # Tahoma 9 上 8 下 11; MS Sans Serif 9 上 8 下 21。保底常量
            # 只是初始 geometry 与账面参照, 不是下限: reqheight 已经
            # 把控件自己的请求算进去了, 按它设不会压平任何东西。
            #
            # 必须循环到量稳为止(最多三遍): 第一遍 update_idletasks
            # 之后 Tk 才把折行那一行算完, reqheight 当场长一截
            # (实测 316 -> 364), 只量一遍会按旧值设窗高, 按钮照样
            # 被压平 —— 而第二遍之后就不再变了。
            need = -1
            for _ in range(3):
                root.update_idletasks()
                got = int(root.winfo_reqheight())
                root.geometry("520x%d" % got)
                if got == need:
                    break
                need = got
        except Exception:
            if counted:
                self._ui_windows -= 1

    @staticmethod
    def _detail_msg(root, text):
        root.title(text)

    def _set_filter(self, text):
        """筛选框写入口。子串匹配, 大小写不敏感, 空 = 全显。"""
        self.filter_text = text or ""

    def _matches_filter(self, name, pid):
        """进程名子串 / PID 匹配, 大小写不敏感, 空词全显。

        与 Web 面板同一个口径: 那边匹配 `td.n` 与 `td.pid` 两个单元格,
        这里对应名字与 PID。整行 textContent 匹配的老写法会把百分比列
        也算进去 —— 输入 "12" 留下独显% 12.3 的行, 还让人以为它真在 12%。
        """
        needle = self.filter_text.strip().lower()
        if not needle:
            return True
        return needle in str(name).lower() or needle in str(pid)

    def _refresh_tree(self, tree, tip, card_labels=None, hint=None,
                       count=None):
        with self.lock:
            snap = self.snapshot
        if card_labels is not None:
            for label, text, cls, _tip in panel_summary(snap or {}):
                widget = card_labels.get(label)
                if widget is not None:
                    widget.config(text=text, fg=_heat_color(cls))
        rows = []
        shown = total = 0
        if snap:
            pids = (set(snap["util_by_pid"]) | set(snap["gpu_all_by_pid"])
                    | set(snap["dgpu_util_by_pid"])
                    | set(snap["shared_by_pid"])
                    | set(snap["dedicated_by_pid"]))
            for pid in pids:
                gpu_all = snap["gpu_all_by_pid"].get(pid, 0.0)
                ig = snap["util_by_pid"].get(pid, 0.0)
                dg = snap["dgpu_util_by_pid"].get(pid, 0.0)
                de = snap["dedicated_by_pid"].get(pid, 0.0) / MIB
                sh = snap["shared_by_pid"].get(pid, 0.0) / MIB
                if row_is_noise(gpu_all, de, sh):
                    continue
                total += 1
                name = self._pid_name(pid)
                if not self._matches_filter(name, pid):
                    continue
                shown += 1
                pref = ""
                info = pid_to_name(pid)
                if info and info[1] and self._pref_of(info[1]):
                    pref = PREF_HIGH_TEXT
                # 一位小数: 取整会把 0.4% 显示成 0%, 与 --list / Web 面板
                # 的 %.1f 对不上, 同一台机器三个界面三种读数的观感。
                # 整行热度跟着"GPU%"列(gpu_all)走, 不再只看核显%:
                # 独显吃满、核显闲着的进程, 以前整行是绿的却因复合键
                # 排在最前, 自相矛盾; 现在跟它 GPU% 格的 Web 上色一致。
                rows.append((activity_key(gpu_all, de, sh),
                             (name, pid, f"{gpu_all:.1f}%", f"{ig:.1f}%",
                              f"{dg:.1f}%", f"{de:.0f}", f"{sh:.0f}", pref),
                             heat_class(gpu_all)))
        rows = self._sort_rows(rows)
        # 进程名按 name 列的实际宽度裁成省略号(§192)。裁在这里做, 而不是
        # 写进 rows 之前: 列宽会随窗口变(§191 的 <Configure>), 同一个
        # 名字在宽窗口下要能完整显示, 窄窗口下才裁。
        #
        # 原始名字按 pid 留一份: 列宽变了要能重裁(见 _reclip_tree_names),
        # 裁完的名字再裁就找不回原文了。
        name_px = _tree_col_px(tree, "name")
        full_names = {str(r[1][1]): r[1][0] for r in rows}
        # 原始名字按 pid 存一份在实例上: 列宽变了要能重裁(见
        # _reclip_tree_names), 裁过一遍的名字再裁就找不回原文了。
        self._full_names = full_names
        if name_px:
            rows = [(_k, (_clip_to_px(r[0], name_px),) + r[1:],
                     h) for (_k, r, h) in rows]
        # 每秒一次 delete + insert 会把选中态一起清掉。先把选中行的
        # PID 记下来, 渲染完再还回去: 否则键盘上下键每秒被踢回起点。
        sel = _sel_item(tree)
        keep_pid = _row_pid(tree.item(sel, "values")) if sel else None
        tree.delete(*tree.get_children())
        hidden = max(0, len(rows) - 30)
        for idx, (_ig, row, heat) in enumerate(rows[:30]):
            # 隔行跟着"第几行"走, 不跟数据内容走: 排序或筛选一变整表重排
            # 条纹, 不会出现同一个热度一会儿有条纹一会儿没有。
            tags = (heat, _ROW_ALT_TAG) if idx % 2 else (heat,)
            tree.insert("", "end", values=row, tags=tags)
        _reselect_pid(tree, keep_pid)
        if hint is not None:
            # 表格只放得下 30 行。静默截断会让人以为机器上只有这些进程
            # 在占显卡, 所以多出来多少行要说出来。
            # 汇总卡的 "GPU 进程" 是真 union 数, 这里是不含零占用的行数,
            # 两个数对不上也得说, 不然用户以为自己看漏了。
            noise = hidden_noise_count(snap) if snap else 0
            # 这行最长能到 417px, 而筛选栏右边还压着"复原排序"和"置顶"
            # 两个按钮: 窗口一拖窄, 右边的内容(包括"按 Esc 关闭窗口"这个
            # #唯一的关窗提示)就被压没了。按 hint 自己的可用宽度截。
            hint_text = (f"显示 {shown}/{total} 行"
                         + (f" (还有 {hidden} 行未显示)"
                            if hidden else "")
                         + (f"  (已隐藏 {noise} 个 0.0% / 0MiB)"
                            if noise else "")
                         + ("   (按 Esc 关闭窗口)" if shown or total
                            else ""))
            # 可用宽度不能问 hint.winfo_width(): 不带 expand 的 Label 在
            # side=left 下只拿文本请求宽度, 量出来的是"我现在多宽"而不是
            # "我能有多宽" —— 于是永远按当前宽度截, 越截越短, 最后只剩
            # 一个省略号(实测就是这样)。要问父容器还剩多少:
            #   fbar 宽 - 左组固定元素 - 右组两个按钮的请求宽度
            # hint 是 side=right 组第一个 + expand=True, 所以它拿的就是
            # 剩下的全部空间: fbar 宽 - 左组固定元素 - 右组两个按钮。
            # 注意这里量的是 reqwidth(请求宽度)而不是 winfo_width:
            # 后者是"我现在多宽", 而 hint 的宽度正是我们要算的东西。
            # 可用宽度从 hint 的父容器算: 这个方法是独立方法, 拿不到
            # _panel_build 里的那些局部变量(试过, 走 except 静默变 0,
            # 于是永远不截)。问 master 要:
            #   fbar 宽 - 同行其他元素的请求宽度 - 各自的 padx
            # 注意是 reqwidth(请求)不是 winfo_width(现值): 后者的 hint
            # 那一项正是要算的东西, 拿它减自己会越截越短。
            try:
                siblings = [w for w in hint.master.winfo_children()
                            if w is not hint]
                hint_px = (hint.master.winfo_width()
                           - sum(w.winfo_reqwidth() + 12 for w in siblings))
            except Exception:
                hint_px = 0
            hint.config(text=_fit_text(hint_text, hint_px)
                         if isinstance(hint_px, int) and hint_px > 0
                         else hint_text)
        if not rows:
            # "筛选中没匹配上"不等于"没有进程占 GPU": 前者明明有进程在跑,
            # 只是被筛选词挡住了, 说成空闲会让人先怀疑筛选坏了。
            # 一份都还没采到 / 监控已经死了, 也各有各的说法 —— 三种都
            # 不是"没人用 GPU"。
            tree.insert("", "end", values=(
                empty_row_text(total, sampled=bool(snap),
                               stopped=self.monitor_dead),
                "-", "-", "-", "-", "-", "-", "-"))
        if snap:
            ig_luids = ", ".join(self._gpu_name(l)
                                 for l in snap["igpu_luids"]) or "-"
            dg_luids = ", ".join(self._gpu_name(l)
                                 for l in snap["dgpu_luids"]) or "-"
            # 监控线程死了以后, 这张表停在最后一份快照上
            # 不会再动: 那时候写"刷新: 1 秒"是在承诺一件不会再发生的事
            beat = ("监控已停止(见托盘目录 tray_error.log)"
                    if self.monitor_dead else "刷新: 1 秒")
            tip.config(text=self._status_line(
                f"核显: {ig_luids}    独显: {dg_luids}    {beat}",
                "    ↑↓ 选择  回车详情  Del 永不迁移  / 筛选  右键同菜单",
                tip))
        # 会话计数单独一行, 不并进上面那行: 显卡名本来就长, 再摞三个计数
        # 会超出窗口宽度, 被右沿切掉等于什么都没说。这一行不放在上面的
        # if snap 里 —— 一份都还没采到时更要说明白是"还没开始", 而不是
        # 把上一轮的字留着, 让人以为监控已经采了 0 轮。
        if count is not None:
            # 用 .get 而不是下标: 老快照(别的调用方自己攒的 dict)可能没有
            # 这三个键, 下标会 KeyError, 而 _safe_refresh 一次异常就少刷一帧
            count.config(text=(
                f"本次启动: 采样 {snap.get('rounds') or 0} 轮 · 命中阈值"
                f" {snap.get('hits') or 0} 次 · 已迁移"
                f" {snap.get('migrations') or 0} 个" if snap
                else "本次启动: 还没有采到数据"))

    def _panel_render_due(self):
        """周期刷新闸: 快照/排序/筛选都没变就跳过整树重画。

        面板每秒跑一次 refresh, 而 _refresh_tree 是整树
        delete + 逐行 insert 的 O(N) 重画。采样周期默认 5s, 于
        一秒一刷里 4/5 是同一份快照的重复重画, 白占 tkinter 主
        线程, 面板开着时和交互抢帧。反编译 AIDA64 的通例是"值没变就不重绘"
        (它的托盘图标/传感器都按值变化才更新), 这释照做: 只朅快照版本
        (snap_ts)、排列或筛选真的变了才重画, 否则只续约 after。

        闸只挥"周期空刷", 不挥交互: 新样本/排序/筛选都会改签名从而放行;
        事件驱动的 _safe_refresh 也照常(它目前只被本周期链调用)。返回 True 表示这一次该重画
        (并记住新签名)。
        """
        with self.lock:
            ts = (self.snapshot or {}).get("snap_ts")
        sig = (ts, self.sort_state.get("col"), self.sort_state.get("desc"),
               self.filter_text)
        if sig == self._last_render_sig:
            return False
        self._last_render_sig = sig
        return True

    def _safe_refresh(self, tree, tip, card_labels, hint, spark,
                      count=None):
        """面板定时刷新: 异常只记账, 不抛给 after 链, 也不装作没事发生。

        老代码 except 后直接 pass: _refresh_tree / _draw_sparkline 每个
        周期都抛的话(快照契约变了、控件已被销毁), 面板就永远停在最后一次
        成功的样子, 用户以为监控卡了, 而 tray_debug.log 里一个字都没有。
        这里把 traceback 落盘: 刷新链照活, 罪证留下。同一个错只记第一次 ——
        刷新是每秒一轮, 每次都写会把 tray_debug.log 冲成刷屏。
        """
        try:
            self._refresh_tree(tree, tip, card_labels, hint, count)
            with self.lock:
                thr = (self.snapshot or {}).get("threshold") or 0
            self._draw_sparkline(spark, thr)
            self._refresh_err = None
        except Exception:
            import traceback
            sig = traceback.format_exc()
            if sig != getattr(self, "_refresh_err", None):
                self._refresh_err = sig
                _dbg("面板刷新失败(同错不再重复记):\n" + sig)

    def _hotkey_actions(self):
        """把热键线程置的标志位变成实际动作。

        热键回调跑在 RegisterHotKey 的消息循环线程里, 那边碰 tkinter 会炸,
        所以只置位; 这里轮询后再开面板 / 改标题。
        """
        while not self.stop:
            if self.panel_request:
                self.panel_request = False
                self._on_open_panel()
            self._refresh_title()
            time.sleep(0.2)

    def run(self):
        threading.Thread(target=self._monitor_thread, daemon=True).start()
        threading.Thread(target=self._hotkey_actions, daemon=True).start()
        self.icon.run()
        _dbg(f"tray loop end stop={self.stop}")


# 显示缩放。进程不声明 DPI 感知的话, Windows 按 100% 渲染再由系统拉伸,
# 高分屏上整个托盘界面都是糊的, 固定 1040x470 的面板还会被切掉一截。
# PyInstaller 默认 manifest 不带 dpiAware(产物里逐字节确认过), 所以只能
# 在进程内声明; 必须赶在第一个窗口之前 —— 晚了 Windows 直接拒绝。
_DPI_AWARE_V2 = -4            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
_DPI_AWARE = 2                # PROCESS_PER_MONITOR_DPI_AWARE
_SYSTEM_DPI_AWARE = 1         # PROCESS_SYSTEM_DPI_AWARE


def enable_dpi_awareness():
    """声明本进程按每显示器 DPI 渲染; 老系统/异常都安静退回。

    返回是否真的设上了(只用于日志和测试, 调用方不该因为它失败就退出)。
    Win10 1703+ 有 SetProcessDpiAwarenessContext, Win8.1 有
    SetProcessDpiAwareness, Win7 只剩 SetProcessDPAware。
    """
    if os_name != "nt":
        return False
    try:
        user32 = ctypes.windll.user32
    except (AttributeError, OSError):
        # 非 Windows / 非 nt 内核: ctypes 上没有 windll 这个属性
        return False
    try:
        fn = getattr(user32, "SetProcessDpiAwarenessContext", None)
        if fn is not None and fn(ctypes.c_void_p(_DPI_AWARE_V2)):
            return True
    except (AttributeError, OSError):
        pass
    try:
        shcore = ctypes.windll.shcore
        if shcore.SetProcessDpiAwareness(_DPI_AWARE) == 0:
            return True
    except (AttributeError, OSError):
        pass
    try:
        return bool(user32.SetProcessDPIAware())
    except (AttributeError, OSError):
        return False


def run_tray(config_path=None):
    if config_path is None:
        config_path = _CONFIG_PATH
    enable_dpi_awareness()      # 必须早于 TrayApp: 建窗口之后再设会被拒
    try:
        TrayApp(config_path).run()
    except Exception:  # --noconsole 下主线程错误也要能排查
        import traceback
        try:
            with open(os.path.join(_DIR, "tray_error.log"), "a",
                      encoding="utf-8") as f:
                f.write(traceback.format_exc())
        except OSError:
            pass
        raise
