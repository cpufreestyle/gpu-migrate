"""gpu_monitor 的回归测试: 纯标准库, 不碰注册表/真实 PDH/真实进程。

跑法: python -X utf8 -m unittest discover -s tests
(-X utf8 只为让失败信息里的中文在 GBK 控制台上不糊, 与测试结果无关)
锁定的是"重构不能改变的行为": 实例路径解析、显卡分类、通配展开的三段式
协议、迁移判定门槛与排除优先级、省电与游戏模式、日志节奏、面板数据契约。
"""

import ast
import atexit
import contextlib
import ctypes
import faulthandler
import inspect
import io
import re
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unicodedata
import time
import types
import unittest
from collections import defaultdict
from html.parser import HTMLParser
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import gpu_monitor as gm  # noqa: E402
# gpu_tray 顶层是 `from gpu_monitor import pid_to_name` 这种绑定, 绑的是
# import 那一刻的值。谁第一个 import 它, 那些共用名字就绑到谁身上:
# 放进用例里 import, 正好撞上某条用例正拿着 gm.pid_to_name 的替身,
# 托盘就永久拿住那份替身, 而替身的还原只发生在 gm 那一侧。顶层 import
# 保证绑定发生在任何替身出现之前。
import gpu_tray  # noqa: E402

# 托盘的排查日志路径是 `os.path.join(_DIR, ...)` **调用时**才拼的, 而只有
# TrayLifecycleLog 那几条用例自己隔离了 _DIR: 其余用例一碰 _dbg/托盘错误分支,
# 就往仓库里那份真实的 tray_debug.log 写字(实测整套跑一次, 现网日志里多出
# `RuntimeError: 起不来` 和一串 unittest.mock 的 traceback)。顶层把 _DIR 指到
# 套件临时目录, 于是"没隔离"的用例也只会写进临时目录; 守卫见
# TrayDebugLogIsolation。注意只动 gpu_tray._DIR —— gm._DIR 被用来读仓库里的
# README/.gitignore/config.json, 改了那一半守卫就全瞎。
# 套件临时目录按 pid 定名, 不用 mkdtemp: `python tests/test_gpu_monitor.py`
# 会以 `__main__` 跑一遍本文件, 而倒序守卫内部又 discover 出同名的第二份模块
# 实例 —— mkdtemp 会让两份各拿一个目录, 断言"模块上的 _DIR 就是我这份额"必然
# 红。定名后两份指向同一个目录, 这条不变量在任何跑法下都成立。
_SUITE_TMP = os.path.join(tempfile.gettempdir(),
                          "gpumig-suite-%d" % os.getpid())
os.makedirs(_SUITE_TMP, exist_ok=True)
gpu_tray._DIR = _SUITE_TMP
# 真实"exe 所在目录": 不读 gpu_tray._DIR(上面那句已经把它换掉, 而第二份模块
# 实例读到的就是那个临时目录), 而是照 gpu_tray.py 里的同一段算法重算一遍 ——
# 这样"默认状态文件与 exe 同目录"这条不变量在任何跑法下都判得准。
_EXE_DIR = (os.path.dirname(os.path.abspath(sys.executable))
            if getattr(sys, "frozen", False)
            else os.path.dirname(os.path.abspath(gpu_tray.__file__)))
atexit.register(shutil.rmtree, _SUITE_TMP, ignore_errors=True)

IGPU_LUID = "00000000_000149DA"
DGPU_LUID = "00000000_00013897"
IGPU_NAME = "Intel(R) UHD Graphics 630"
DGPU_NAME = "NVIDIA GeForce RTX 4060 Ti"

# pid 100 核显高占用(该迁移) / 101 已在独显上 / 1 dwm(内置排除名单) / 102 游戏
PID_NAMES = {
    100: ("heavy.exe", r"D:\app\heavy.exe"),
    101: ("dgpuapp.exe", r"D:\app\dgpuapp.exe"),
    102: ("game.exe", r"D:\app\game.exe"),
    1: ("dwm.exe", r"C:\Windows\System32\dwm.exe"),
}
HEAVY_PID = 100          # heavy.exe 的 pid, 采样字典用它当键
HEAVY = r"D:\app\heavy.exe"
DGPUAPP = r"D:\app\dgpuapp.exe"
GAME = r"D:\app\game.exe"

# 热重载测试用的 config.json: 关掉一切会起线程/落盘的开关, 只留判定逻辑
TEST_CFG_BASE = {
    "threshold_percent": 50.0, "sustain_samples": 1,
    "power_aware": False, "vram_threshold_mb": 0, "history": False,
    "log_to_file": False, "web_port": 0, "notify": False,
    "nvml_temp": False, "hotkeys": {}, "exclude_defaults": False,
    "game_processes": [], "power_saver_notify": False}


def write_test_config(path, **over):
    with open(path, "w", encoding="utf-8") as f:
        json.dump({**TEST_CFG_BASE, **over}, f)


def engine_path(pid, luid, phys, eng, engtype, machine=None):
    hi, lo = luid.split("_")
    head = f"\\{machine}\\" if machine else "\\"
    return (f"{head}GPU Engine(pid_{pid}_luid_0x{hi}_0x{lo}_phys_{phys}"
            f"_eng_{eng}_engtype_{engtype})\\Utilization Percentage")


def _deref(ref):
    """取 ctypes.byref() 背后的对象: 3.14 起叫 _obj, 旧版是 _b_base_。

    不能用 `or` 串联: DWORD(0) 是假值, 而出参初值恰恰是 0。
    """
    for attr in ("_obj", "_b_base_"):
        target = getattr(ref, attr, None)
        if target is not None:
            return target
    return ref


def _set_out(ref, value):
    """写穿 ctypes.byref() 传出的 DWORD。"""
    _deref(ref).value = value


def _get_out(ref):
    return _deref(ref).value


class AggregateRules(unittest.TestCase):
    """aggregate_usage 的任务管理器口径。循环夹具每 pid 只有一个引擎,
    多引擎/跨适配器这些最容易"改回去就虚高"的规则只能直接测。"""

    @staticmethod
    def agg(usage, shared=None, dedicated=None):
        return gm.aggregate_usage(usage, shared or {}, dedicated or {},
                                  {IGPU_LUID}, {DGPU_LUID})

    def unpack(self, usage, shared=None, dedicated=None):
        util, gpu_all, dgpu_util, shr, ded, igpu_mem = self.agg(
            usage, shared, dedicated)
        return dict(util), dict(gpu_all), dict(dgpu_util), dict(shr), \
            dict(ded), dict(igpu_mem)

    def test_igpu_utilization_is_strongest_engine_not_sum(self):
        # 同一进程在核显的两个引擎上分别 50% / 30%
        usage = {(7, IGPU_LUID, 1): 50.0, (7, IGPU_LUID, 2): 30.0}
        util, gpu_all, _d, _s, _e, _m = self.unpack(usage)
        self.assertEqual(util, {7: 50.0}, "求和会虚高到 80%, 任务管理器显示 50%")
        self.assertEqual(gpu_all, {7: 50.0})

    def test_gpu_all_column_spans_adapters(self):
        usage = {(7, IGPU_LUID, 0): 20.0, (7, DGPU_LUID, 0): 75.0}
        util, gpu_all, dgpu_util, _s, _e, _m = self.unpack(usage)
        self.assertEqual((util[7], dgpu_util[7], gpu_all[7]), (20.0, 75.0, 75.0))

    def test_memory_sums_across_adapters_but_igpu_gate_only(self):
        mb = 1024 * 1024
        shared = {(7, IGPU_LUID, 0): 5 * mb, (7, DGPU_LUID, 0): 7 * mb}
        dedicated = {(7, IGPU_LUID, 0): 3 * mb, (7, DGPU_LUID, 0): 11 * mb}
        _u, _g, _d, shr, ded, igpu_mem = self.unpack(
            {}, shared, dedicated)
        self.assertEqual(shr, {7: 12 * mb})
        self.assertEqual(ded, {7: 14 * mb})
        self.assertEqual(igpu_mem, {7: 8 * mb},
                         "vram_threshold 只看核显上的 Shared+Dedicated")

    def test_unclassified_adapter_counts_only_in_gpu_all(self):
        usage = {(7, "00000000_00000001", 0): 90.0}
        util, gpu_all, dgpu_util, _s, _e, igpu_mem = self.unpack(usage)
        self.assertEqual((dict(util), dict(dgpu_util), dict(igpu_mem)),
                         ({}, {}, {}), "虚拟/未知显卡不该参与迁移判定")
        self.assertEqual(gpu_all, {7: 90.0})

    def test_missing_pids_default_to_zero(self):
        util, _g, _d, _s, _e, igpu_mem = self.agg({})
        self.assertEqual(util.get(999, 0.0), 0.0)
        self.assertEqual(igpu_mem[999], 0.0, "defaultdict: 缺键不报错")


class SampleEngineFold(unittest.TestCase):
    """collect_gpu_sample 交给聚合层的读数, 也必须是"最强引擎"。

    AggregateRules 只钉住了 aggregate_usage 自己取 max —— 但它拿到的每个键
    早已是逐引擎求和后的数, 虚高发生在它之前。本机实测一个进程核显读数
    101.8% (3D 3.7% + Copy 80.8%), 于是"只有 Copy 在动"的进程被当成高占用
    送去迁移。
    """

    def collect(self, pct_by_path):
        """假 PDH 驱动一次真采样: 每计数器第一读 (0, 1e7)、第二读
        (pct*1e5, 2e7), 差值口径正好还原成 pct。"""

        class FakePdh:
            def __init__(self):
                self.pct = {}      # id(handle) -> 该引擎利用率
                self.reads = {}    # id(handle) -> 已读次数

            def PdhOpenQueryW(self, machine, ctx, out):
                return 0

            def PdhAddCounterW(self, query, path, reserved, out):
                self.pct[id(out._obj)] = pct_by_path[path]
                return 0

            def PdhCollectQueryData(self, query):
                return 0

            def PdhCloseQuery(self, query):
                return 0

        fake = FakePdh()

        def fake_read_raw(handle):
            key = id(handle)
            if key not in fake.pct:
                return None
            fake.reads[key] = fake.reads.get(key, 0) + 1
            if fake.reads[key] == 1:
                return (0, 10_000_000)
            return (int(fake.pct[key] * 100_000), 20_000_000)

        saved = (gm.pdh, gm.expand_counter_paths, gm._pdh_read_raw,
                 gm.time.sleep)
        try:
            gm.pdh = fake
            gm.expand_counter_paths = (
                lambda spec: list(pct_by_path)
                if spec.startswith("GPU Engine") else [])
            gm._pdh_read_raw = fake_read_raw
            gm.time.sleep = lambda _s: None
            usage, _shared, _dedicated, _index = gm.collect_gpu_sample()
        finally:
            (gm.pdh, gm.expand_counter_paths, gm._pdh_read_raw,
             gm.time.sleep) = saved
        return usage

    def test_engines_on_one_adapter_take_the_strongest(self):
        usage = self.collect({
            engine_path(7, IGPU_LUID, 0, 0, "3D"): 3.7,
            engine_path(7, IGPU_LUID, 0, 4, "Copy"): 80.8,
            engine_path(7, DGPU_LUID, 0, 0, "3D"): 89.4})
        self.assertEqual(usage[(7, IGPU_LUID, 0)], 80.8,
                         "3D 3.7% + Copy 80.8% 是并发引擎, 任务管理器读 80.8%")
        self.assertEqual(usage[(7, DGPU_LUID, 0)], 89.4)

    def test_no_process_can_read_above_100_percent(self):
        usage = self.collect({
            engine_path(7, DGPU_LUID, 0, 0, "3D"): 89.4,
            engine_path(7, DGPU_LUID, 0, 4, "Copy"): 12.4,
            engine_path(8, DGPU_LUID, 0, 0, "3D"): 60.0,
            engine_path(8, DGPU_LUID, 0, 3, "VideoDecode"): 45.0})
        for pid in (7, 8):
            with self.subTest(pid=pid):
                self.assertLessEqual(usage[(pid, DGPU_LUID, 0)], 100.0)

    def test_a_tenth_of_a_percent_is_not_wiped_out(self):
        """0.4% 这种真实活动不能被 0.5% 的门槛扎平。

        本机实测: 一个 1 秒窗口里 633 个引擎完全空闲
        (n 精确为 0), 另多个引擎有 0.01%~0.41% 的真实活动,
        任务管理器照常显示 0.4% —— 原先的 0.5% 门槛
        把它们整块抹成 0%, 面板上"看着没人用"其实有人在用。
        """
        usage = self.collect({
            engine_path(7, IGPU_LUID, 0, 0, "3D"): 0.4,
            engine_path(8, IGPU_LUID, 0, 0, "3D"): 0.0})
        self.assertEqual(usage[(7, IGPU_LUID, 0)], 0.4)
        self.assertNotIn((8, IGPU_LUID, 0), usage,
                         "精确空闲的引擎还是不进表")


class InstancePathParsing(unittest.TestCase):
    """INSTANCE_RE 必须吃下 PDH 实际返回的各种实例名形状。"""

    def test_plain_and_machine_prefixed(self):
        for pfx in (None, r"\\MY-PC"):
            with self.subTest(machine=pfx):
                m = gm.INSTANCE_RE.search(
                    engine_path(1234, IGPU_LUID, 0, 3, "3D", pfx))
                self.assertIsNotNone(m)
                self.assertEqual(int(m.group(1)), 1234)
                self.assertEqual((m.group(2).upper(), m.group(3).upper()),
                                 ("00000000", "000149DA"))
                self.assertEqual(int(m.group(4)), 0)

    def test_engtype_variants_and_bare_phys(self):
        for engtype in ("3D", "Copy", "VideoDecode", "Compute_0"):
            with self.subTest(engtype=engtype):
                self.assertIsNotNone(gm.INSTANCE_RE.search(
                    engine_path(9, DGPU_LUID, 1, 0, engtype)))
        self.assertIsNotNone(gm.INSTANCE_RE.search(
            r"\GPU Engine(pid_7_luid_0x00000000_0x00013502_phys_0)\x"))

    def test_non_gpu_instance_rejected(self):
        self.assertIsNone(gm.INSTANCE_RE.search(
            r"\GPU Process Memory(pid_7_luid_bogus)\Dedicated Usage"))


class GpuClassification(unittest.TestCase):
    """classify_gpu 判定表。AdapterRAM 只在名称启发式打架时作 tiebreak。"""

    TABLE = [
        (IGPU_NAME, None, "igpu"),
        (DGPU_NAME, None, "dgpu"),
        ("Intel(R) Arc A770 Graphics", None, "unknown"),   # intel 与 arc 都中
        ("Intel(R) Arc A770 Graphics", 16384, "dgpu"),     # 靠显存判独显
        ("Intel(R) Iris(R) Xe Graphics", None, "igpu"),
        ("AMD Radeon RX 7600", None, "dgpu"),
        ("Microsoft Basic Render Driver", None, "virtual"),
        ("NVIDIA Virtual GPU", None, "virtual"),
        ("", None, "virtual"),
        ("Some Mystery GPU", 8192, "dgpu"),
        ("Some Mystery GPU", 512, "igpu"),
        ("Some Mystery GPU", None, "unknown"),
    ]

    def test_table(self):
        for name, mb, want in self.TABLE:
            with self.subTest(name=name, mb=mb):
                self.assertEqual(gm.classify_gpu(name, mb), want)

    def test_integrated_intel_arc_is_igpu_without_ram(self):
        """整合 Intel Arc (Core Ultra 集显)不带 A/B 型号, 直接判核显。

        独显 Arc 带型号且名字里的 intel 也让 IGPU_PAT 命中, 按设计交给
        RAM 定夺(见上面的 TABLE); 但整合的 "Intel Arc Graphics" 没有
        型号, 不该也被拖着: WMI 失败时它变 unknown, 拿不准还会被共享
        内存里那个大 aperture 推成 dgpu —— 等于把集显当成了迁移目标。
        """
        for name in ("Intel Arc Graphics", "Intel(R) Arc(TM) Graphics"):
            self.assertEqual(gm.classify_gpu(name, None), "igpu", name)

    def test_discrete_arc_model_still_defers_to_ram(self):
        """带 A/B 型号(含 Arc Pro)是独显: 无 RAM 仍按既有设计留 unknown,
        有 RAM 才判 dgpu。锁住「改整合 Arc 别顺手把独显也一起改掉」。
        """
        self.assertEqual(gm.classify_gpu("Intel Arc A770", None),
                         "unknown")
        self.assertEqual(gm.classify_gpu("Intel Arc A770", 16384),
                         "dgpu")
        self.assertEqual(gm.classify_gpu("Intel Arc Pro A60M", 8192),
                         "dgpu")

    def test_real_world_display_name_forms(self):
        """真机上报的名字带 (TM), 核显 APU 还常不带 Graphics 后缀。

        §29 一度把独显 Arc 判死成核显: 找名字时要求 arc 后紧跟型号, 而
        Intel 真名是 "Intel(R) Arc(TM) A770 Graphics" —— arc 和型号之间
        隔着 (TM), 匹配不上就只剩 IGPU 的 intel 单中, 反而判了 igpu。
        这里用带 (TM) 的真名把独显/整合两种都钉住; 顺带补 AMD 集显 APU
        去掉 Graphics 后缀时(610M/680M/890M)不再漏判成 unknown。
        """
        self.assertEqual(
            gm.classify_gpu("Intel(R) Arc(TM) A770 Graphics", None),
            "unknown")
        self.assertEqual(
            gm.classify_gpu("Intel(R) Arc(TM) A770 Graphics", 16384),
            "dgpu")
        self.assertEqual(
            gm.classify_gpu("Intel(R) Arc(TM) B580 Graphics", 12288),
            "dgpu")
        self.assertEqual(
            gm.classify_gpu("Intel(R) Arc(TM) Pro A60M", 8192), "dgpu")
        self.assertEqual(gm.classify_gpu("AMD Radeon 610M", None),
                         "igpu")
        self.assertEqual(gm.classify_gpu("AMD Radeon 680M", None),
                         "igpu")
        self.assertEqual(gm.classify_gpu("AMD Radeon 890M", None),
                         "igpu")
        self.assertEqual(gm.classify_gpu("AMD Radeon RX 6600", None),
                         "dgpu")

    def test_software_fallback_adapters_are_virtual(self):
        u"""驱动失效或远程会话的回退适配器不是真显卡, 不能落进 igpu。

        驱动起不来时 Windows 会换成软件回退适配器: Win10 是
        "Microsoft Basic Display Adapter", Win11 是 "Microsoft Basic
        Display Driver", 老机器是 "Standard VGA Graphics Adapter",
        RDP 会话里是 "Microsoft Remote Display Adapter"。它们
        AdapterRAM 都是 0, 旧规则下连 IGPU_PAT 都不中, 会靠 RAM 兜底
        判成 igpu —— 于是进程被往这块假"核显"迁移, 迁移就丢了。
        """
        for name in ("Microsoft Basic Display Adapter",
                     "Microsoft Basic Display Driver",
                     "Standard VGA Graphics Adapter",
                     "Microsoft Remote Display Adapter"):
            self.assertEqual(gm.classify_gpu(name), "virtual", name)
            self.assertEqual(gm.classify_gpu(name, 0), "virtual", name)

    def test_force_igpu_names_overrides(self):
        orig = gm.luid_to_name
        gm.luid_to_name = lambda _l: "Some Mystery GPU"
        try:
            got = gm.kind_of_luid("x", {}, {"some mystery gpu"})[0]
        finally:
            gm.luid_to_name = orig
        self.assertEqual(got, "igpu")

    def test_cache_prevents_repeated_lookup(self):
        calls = []

        def fake(luid):
            calls.append(luid)
            return DGPU_NAME
        orig = gm.luid_to_name
        gm.luid_to_name = fake
        try:
            cache = {}
            gm.kind_of_luid("L1", cache, set())
            gm.kind_of_luid("L1", cache, set())
        finally:
            gm.luid_to_name = orig
        self.assertEqual(len(calls), 1)


class DedicatedMemoryLookup(unittest.TestCase):
    """WMI 查询: 进程内只起一次 powershell, 结果按名称缓存。"""

    PS_OUT = (f"{IGPU_NAME}|134217728\n"
              f"{DGPU_NAME}|8589934592\n"
              "Some Mystery GPU|8589934592\n"
              "Malformed Line Without Delimiter\n"
              f"{DGPU_NAME}|not-a-number\n")

    def setUp(self):
        gm._DEDICATED_MB = None
        self.calls = []
        self._orig = gm.subprocess.run

        def fake_run(cmd, *a, **k):
            self.calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=self.PS_OUT,
                                               stderr="")
        gm.subprocess.run = fake_run

    def tearDown(self):
        gm.subprocess.run = self._orig
        gm._DEDICATED_MB = None

    def test_parses_and_caches_single_launch(self):
        self.assertEqual(gm.query_dedicated_mb(IGPU_NAME), 128)
        self.assertEqual(gm.query_dedicated_mb(DGPU_NAME), 8192)
        self.assertEqual(len(self.calls), 1, "只应启动一次 powershell")

    def test_case_and_whitespace_insensitive_match(self):
        self.assertEqual(gm.query_dedicated_mb(IGPU_NAME.lower()), 128)
        self.assertEqual(gm.query_dedicated_mb(f"  {DGPU_NAME}  "), 8192)

    def test_missing_name_and_unparsable_lines(self):
        self.assertIsNone(gm.query_dedicated_mb("Nonexistent GPU"))
        self.assertIsNone(gm.query_dedicated_mb(None))
        self.assertIsNone(gm.query_dedicated_mb(""))
        self.assertEqual(gm.query_dedicated_mb(DGPU_NAME), 8192,
                         "无法解析的 AdapterRAM 不该覆盖已有的有效值")

    def test_failure_is_cached_and_not_retried(self):
        def boom(cmd, *a, **k):
            self.calls.append(cmd)
            raise OSError("powershell 不存在")
        gm.subprocess.run = boom
        self.assertIsNone(gm.query_dedicated_mb(IGPU_NAME))
        self.assertIsNone(gm.query_dedicated_mb(DGPU_NAME))
        self.assertEqual(len(self.calls), 1,
                         "失败后不该反复重试拖住监控线程")

    def test_wmi_not_consulted_when_name_decides(self):
        orig = gm.luid_to_name
        gm.luid_to_name = lambda _l: DGPU_NAME
        try:
            self.assertEqual(gm.kind_of_luid("a", {}, set())[0], "dgpu")
        finally:
            gm.luid_to_name = orig
        self.assertEqual(self.calls, [], "名称能判时不该起 powershell")

    def test_wmi_consulted_only_for_ambiguous_name(self):
        orig = gm.luid_to_name
        gm.luid_to_name = lambda _l: "Some Mystery GPU"
        try:
            self.assertEqual(gm.kind_of_luid("a", {}, set())[0], "dgpu")
        finally:
            gm.luid_to_name = orig
        self.assertEqual(len(self.calls), 1)

    def test_a_wrapped_adapter_ram_is_read_as_unsigned(self):
        """AdapterRAM 是 uint32: 4GB 以上的卡会被输成负数。

        PowerShell 把 2147483648 以上输成 -2147483648 这样的负数, 直接
        int() 拿去除得到负 MB, classify_gpu 的 ">=1500" 就不成立 ——
        独显被判成核显, 于是反把进程往集显上赶。
        """
        def wrapped(cmd, *a, **k):
            self.calls.append(cmd)
            return subprocess.CompletedProcess(
                cmd, 0, stdout="Mystery 8GB Card|-2147483648\n", stderr="")

        gm.subprocess.run = wrapped
        gm._DEDICATED_MB = None      # 换的是 stdout, 缓存得先清掉
        self.assertEqual(gm.query_dedicated_mb("Mystery 8GB Card"), 2048)
        self.assertEqual(gm.classify_gpu("Mystery 8GB Card", 2048), "dgpu")


class WildcardExpansion(unittest.TestCase):
    """expand_counter_paths 的三段式: 探长度 -> PDH_MORE_DATA -> 取数据。"""

    class FakePDH:
        def __init__(self, ret_first, size, final_paths=None):
            self.ret_first, self.size = ret_first, size
            self.final_paths = final_paths or []
            self.calls = 0
            self.paths_seen = []

        def PdhExpandWildCardPathW(self, _q, path, buf, ref, _flags):
            self.calls += 1
            self.paths_seen.append(path)
            if buf is None:
                _set_out(ref, self.size)
                return self.ret_first
            payload = "\0".join(self.final_paths) + "\0\0"
            if len(payload) > _get_out(ref):
                # 缓冲区不够时装不下, 真实 PDH 也是再次报 MORE_DATA
                return gm.PDH_MORE_DATA
            for i, ch in enumerate(payload):
                buf[i] = ch
            _set_out(ref, len(payload))
            return 0

    def setUp(self):
        self._pdh, self._sleep = gm.pdh, gm.time.sleep
        gm.time.sleep = lambda _s: None

    def tearDown(self):
        gm.pdh = self._pdh
        gm.time.sleep = self._sleep

    def test_no_instances_returns_empty(self):
        gm.pdh = self.FakePDH(0, 0)
        self.assertEqual(gm.expand_counter_paths(r"GPU Engine(*)\X"), [])

    def test_more_data_then_paths(self):
        paths = [engine_path(1, IGPU_LUID, 0, 0, "3D"),
                 engine_path(2, IGPU_LUID, 0, 0, "3D")]
        fake = self.FakePDH(gm.PDH_MORE_DATA, 64, paths)
        gm.pdh = fake
        self.assertEqual(gm.expand_counter_paths(r"GPU Engine(*)\X"), paths)
        self.assertEqual(fake.calls, 2)

    def test_buffer_grown_for_instances_appearing_between_calls(self):
        # 探长度只报 64 字符, 实际回传 ~280 字符: 全靠代码里的 +1024 余量。
        # 去掉余量后 FakePDH 会因装不下而报 MORE_DATA, 最终抛 OSError。
        paths = [engine_path(i, IGPU_LUID, 0, 0, "3D") for i in range(3)]
        gm.pdh = self.FakePDH(gm.PDH_MORE_DATA, 64, paths)
        self.assertEqual(gm.expand_counter_paths(r"GPU Engine(*)\X"), paths)

    def test_absurd_reported_length_is_refused_not_allocated(self):
        # 缓冲区是照 PDH 报回的字符数现分配的。没有上界时这里会真的
        # create_unicode_buffer(2**30+1024): 采到 MemoryError 而不是 OSError,
        # 采样线程硬死。现在要在分配之前就拒绝, 一次都不重试。
        fake = self.FakePDH(gm.PDH_MORE_DATA, 1 << 30)
        gm.pdh = fake
        with self.assertRaises(OSError) as ctx:
            gm.expand_counter_paths(r"GPU Engine(*)\X")
        self.assertIn("拒绝分配", str(ctx.exception))
        self.assertEqual(fake.calls, 1, "荒谬长度不该重试五次, 每次照分配")

    def test_a_length_at_the_limit_still_expands(self):
        # 上限要拦得住荒谬值, 也要够不着真实用量(本机实测 507 条 / 5.5 万字符)。
        paths = [engine_path(1, IGPU_LUID, 0, 0, "3D")]
        gm.pdh = self.FakePDH(gm.PDH_MORE_DATA,
                              gm._EXPAND_CHARS_MAX - 1, paths)
        self.assertEqual(gm.expand_counter_paths(r"GPU Engine(*)\X"), paths)

    def test_retries_five_times_then_raises(self):
        fake = self.FakePDH(0xC0000BB8, 0)   # 既不是 0 也不是 MORE_DATA
        gm.pdh = fake
        with self.assertRaises(OSError):
            gm.expand_counter_paths(r"GPU Engine(*)\X")
        self.assertEqual(fake.calls, 5)

    def test_leading_backslash_normalized(self):
        fake = self.FakePDH(0, 0)
        gm.pdh = fake
        gm.expand_counter_paths("GPU Engine(*)\\X")
        gm.expand_counter_paths(r"\GPU Engine(*)\X")
        self.assertEqual(set(fake.paths_seen), {r"\GPU Engine(*)\X"})


class ReadmeConfigTable(unittest.TestCase):
    """README 配置表必须逐键覆盖 DEFAULT_CONFIG。

    加配置键忘写文档, 用户照 README 手改 config.json 时就少一个可调的
    旋钮; 表里写了代码里没有的键, 照着填了也不生效 —— 两个方向都要查。
    文档也是交付物, 和代码一样要有测试看着。
    """

    def _table_keys(self):
        import re
        readme = io.open(os.path.join(gm._DIR, "README.md"),
                         encoding="utf-8").read()
        sec = readme.split("## 配置（config.json）", 1)[1]
        sec = sec.split("\n## ", 1)[0]
        return set(re.findall(r"^\| `([A-Za-z_]+)` \|", sec, re.M))

    def test_every_default_config_key_is_documented(self):
        missing = set(gm.DEFAULT_CONFIG) - self._table_keys()
        self.assertEqual(missing, set(),
                         "DEFAULT_CONFIG 有这些键, README 配置表没写")

    def test_the_table_documents_no_unknown_keys(self):
        extra = self._table_keys() - set(gm.DEFAULT_CONFIG)
        self.assertEqual(extra, set(),
                         "README 配置表有这些键, DEFAULT_CONFIG 里没有")


class ReadmeDefaultsMatchCode(unittest.TestCase):
    """README 配置表里的默认值必须和 DEFAULT_CONFIG 对得上。

    ReadmeConfigTable 只查了"键两边都在", 没查**默认值**: 代码把
    threshold_percent 默认从 50 改成 40、README 忘了改, 键两边都还在, 没人报错,
    但照 README 手改 config.json 的用户拿到的是另一套起点。这里把可比的默认值
    (布尔 / 数字 / 空列表)钉死; dict(hotkeys) 与非空容器只求键在(ReadmeConfigTable
    已覆盖), 不逐字节比 README 的散文式写法。
    """

    def _rows(self):
        import re
        readme = io.open(os.path.join(gm._DIR, "README.md"),
                         encoding="utf-8").read()
        sec = readme.split("## 配置（config.json）", 1)[1]
        sec = sec.split("\n## ", 1)[0]
        out = {}
        for line in sec.splitlines():
            m = re.match(r"^\| `([A-Za-z_]+)` \| ([^|]*) \|", line)
            if m:
                out[m.group(1)] = m.group(2).strip()
        return out

    def _as_doc_default(self, value):
        # 把代码默认值折算成 README 表格里的写法; None=无法/不宜逐字比, 只查键在
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, list):
            return "[]" if not value else None
        if isinstance(value, dict):
            return None
        if isinstance(value, int):
            return str(value)
        if isinstance(value, float):
            return str(int(value)) if value.is_integer() else repr(value)
        return str(value)

    def test_documented_defaults_match_code(self):
        rows = self._rows()
        checked = 0
        for key, default in gm.DEFAULT_CONFIG.items():
            want = self._as_doc_default(default)
            if want is None:
                continue
            self.assertIn(key, rows, "README 配置表缺键 %s" % key)
            self.assertEqual(rows[key], want,
                             "README 里 %s 的默认值和 DEFAULT_CONFIG 不一致" % key)
            checked += 1
        self.assertGreater(checked, 15,
                           "比中的行少得可疑, README 表格/抽取逻辑该修了")


class RuntimeConfigIsNotTracked(unittest.TestCase):
    """config.json 是本机运行期文件, 不该被 git 跟踪。

    它一度被提交进仓库, 而托盘/设置窗每次保存都重写它 —— 于是每一台
    跑过程序的机器上, `git status` 都永久挂着一个 modified
    config.json, 顺手 `git add -A` 还会把个人设置(阈值/端口/名单)
    提交出去。其余运行期产物(log/history/report/panel_ui)早就在
    .gitignore 里, 只有它漏了。
    """

    def test_gitignore_covers_config_json(self):
        ignores = io.open(os.path.join(gm._DIR, ".gitignore"),
                          encoding="utf-8").read().splitlines()
        self.assertIn("config.json", [l.strip() for l in ignores],
                      "config.json 要进 .gitignore")

    def test_config_json_is_not_tracked(self):
        try:
            out = subprocess.run(
                ["git", "-C", gm._DIR, "ls-files", "--", "config.json"],
                capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            self.skipTest("这台机器上没有 git, 跳过")
        self.assertEqual(out.strip(), "",
                         "config.json 还在版本控制里, 运行期改动会污染工作树")


class ConfigLoading(unittest.TestCase):
    def test_defaults_merged_and_overridable(self):
        cfg = gm.load_config(os.path.join(gm._DIR, "config.json"))
        for key in gm.DEFAULT_CONFIG:
            self.assertIn(key, cfg)
        self.assertGreater(cfg["interval_seconds"], 0)
        self.assertGreater(cfg["sustain_samples"], 0)

    def test_missing_file_gives_pure_defaults(self):
        self.assertEqual(
            gm.load_config(os.path.join(gm._DIR, "__no_such__.json")),
            gm.DEFAULT_CONFIG)


class ConfigPersistence(unittest.TestCase):
    """config.json 的读写: 坏文件不能带走好设置, 写失败不能留下半截文件。

    起因: config.json 由 5 处代码写、4 处代码读, 之前全是 open(path,"w")
    先清空再写 —— 写一半失败正好制造出损坏文件, 而 load_config 又会为它
    抛异常, 两个毛病会互相放大。
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="gpumig-cfg-")
        self.path = os.path.join(self.dir, "config.json")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def write_raw(self, text):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(text)

    def read_raw(self):
        with open(self.path, encoding="utf-8") as f:
            return f.read()

    def test_corrupt_file_falls_back_to_defaults_instead_of_raising(self):
        self.write_raw('{"threshold_percent": 40, "mode": "sav')
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(gm.load_config(self.path), gm.DEFAULT_CONFIG)
        self.assertIn("配置无法解析", buf.getvalue())

    def test_non_object_json_is_not_a_config(self):
        for text in ('[1, 2]', '"nope"', 'null', '3'):
            self.write_raw(text)
            self.assertIsNone(gm.read_json_dict(self.path),
                              f"{text} 不是配置对象")

    def test_missing_file_is_empty_not_broken(self):
        self.assertEqual(gm.read_json_dict(self.path), {})

    def test_adding_an_exclusion_preserves_unrelated_keys(self):
        self.write_raw(json.dumps({"threshold_percent": 40, "mode": "saver",
                                   "hotkeys": {"panel": "ctrl+alt+g"}}))
        self.assertTrue(gm.save_exclude_process(self.path, "chrome.exe"))
        cfg = gm.read_json_dict(self.path)
        self.assertEqual(cfg["exclude_processes"], ["chrome.exe"])
        self.assertEqual(cfg["mode"], "saver")
        self.assertEqual(cfg["hotkeys"], {"panel": "ctrl+alt+g"})

    def test_writer_refuses_to_overload_a_corrupt_config(self):
        broken = '{"threshold_percent": 40, "hotkeys": '
        self.write_raw(broken)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertFalse(gm.save_ignore_process(self.path, "game.exe"))
        self.assertEqual(self.read_raw(), broken, "解析失败时不该覆盖原文件")
        self.assertIn("已放弃写入", buf.getvalue())

    def test_failed_replace_keeps_the_original_and_leaves_no_temp(self):
        original = json.dumps({"threshold_percent": 40})
        self.write_raw(original)
        with mock.patch("os.replace", side_effect=OSError(28, "no space")):
            self.assertFalse(gm.write_json_dict(self.path, {"a": 1}))
        self.assertEqual(self.read_raw(), original)
        self.assertEqual(os.listdir(self.dir), ["config.json"],
                         "写失败要把临时文件清掉, 不然目录里全是垃圾")

    def test_each_write_gets_its_own_temp_file(self):
        """托盘线程和监控线程会并发写配置, 共用一个临时名会互相截断。"""
        seen = []
        real_replace = os.replace

        def spy(src, dst):
            seen.append(src)
            return real_replace(src, dst)

        with mock.patch("os.replace", side_effect=spy):
            self.assertTrue(gm.write_json_dict(self.path, {"a": 1}))
            self.assertTrue(gm.write_json_dict(self.path, {"b": 2}))
        self.assertEqual(len(set(seen)), 2, "两次写用了同一个临时文件")
        self.assertEqual(gm.read_json_dict(self.path), {"b": 2})
        self.assertEqual(os.listdir(self.dir), ["config.json"])

    def test_adding_to_hand_written_string_list_keeps_the_name_whole(self):
        """名单写成单个字符串时, 右键"永不迁移"不能把它炸成单字母。

        set("chrome.exe") 得到的是一串字符, 写回去连用户原来那一项一起
        抹掉 —— 排除名单静默失效正是这么来的。
        """
        self.write_raw(json.dumps({"exclude_processes": "chrome.exe",
                                   "threshold_percent": 40}))
        self.assertTrue(gm.save_exclude_process(self.path, "notepad.exe"))
        cfg = gm.read_json_dict(self.path)
        self.assertEqual(cfg["exclude_processes"],
                         ["chrome.exe", "notepad.exe"])
        self.assertEqual(cfg["threshold_percent"], 40,
                         "顺带别把别的设置冲掉")

    def test_adding_to_a_non_list_value_does_not_explode(self):
        """42 / null / true 也不能把右键菜单炸掉, 更不能写回一串垃圾。"""
        for bad in (42, None, True):
            self.write_raw(json.dumps({"ignore_processes": bad}))
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertTrue(gm.save_ignore_process(self.path, "game.exe"))
            self.assertEqual(
                gm.read_json_dict(self.path)["ignore_processes"],
                ["game.exe"], f"{bad!r} 没被重写成正列表")
            self.assertIn("已重写为列表", buf.getvalue())
            self.assertNotIn("Traceback", buf.getvalue())

    def test_adding_a_name_when_the_key_is_absent_logs_nothing(self):
        """键不存在是正常状态, 不该报一句"不是列表"吓用户。"""
        self.write_raw(json.dumps({"threshold_percent": 40}))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertTrue(gm.save_exclude_process(self.path, "a.exe"))
        self.assertEqual(buf.getvalue(), "")
        self.assertEqual(gm.read_json_dict(self.path)["exclude_processes"],
                         ["a.exe"])

class HotkeySpec(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(gm._parse_hotkey("ctrl+alt+g"), (0x2 | 0x1, ord("G")))
        self.assertEqual(gm._parse_hotkey("  SHIFT +F"), (0x4, ord("F")))
        for bad in ("g", "ctrl+", "ctrl+delete", ""):
            with self.subTest(bad=bad):
                self.assertIsNone(gm._parse_hotkey(bad))


# ==================================================== 监控主循环 (假采样驱动)

STUBS = ("collect_gpu_sample", "pid_to_name", "set_gpu_preference",
         "get_gpu_preference", "notify_cfg", "notify",
         "is_foreground_fullscreen", "restart_process", "luid_to_name",
         "on_battery", "nvml_gpu_temp", "save_ignore_process", "ask_migrate",
         "log")


class LoopHarness(unittest.TestCase):
    """用假采样 + 假注册表驱动 cmd_monitor 的公共夹具; 本类不含用例。"""

    def setUp(self):
        self.prefs = {}
        self.notes = []
        self.log_lines = []
        # 周期对齐的 time.sleep 不是被测行为, 50ms/轮会把测试拖到十几秒
        self._sleep = gm.time.sleep
        gm.time.sleep = lambda _s: None
        # 把 _DIR 换到临时目录: 循环里会往 _DIR 写 history.jsonl / report.csv,
        # 不能让测试污染仓库里真实的运行数据
        self._tmp = tempfile.mkdtemp(prefix="gpumig-test-")
        self._orig_dir = gm._DIR
        gm._DIR = self._tmp
        self.saved = {name: getattr(gm, name) for name in STUBS}
        gm.pid_to_name = PID_NAMES.get
        gm.luid_to_name = {IGPU_LUID: IGPU_NAME, DGPU_LUID: DGPU_NAME}.get
        gm.get_gpu_preference = self.prefs.get
        gm.set_gpu_preference = self._set_pref
        gm.notify_cfg = lambda cfg, t, m: self.notes.append((t, m))
        gm.notify = lambda t, m: self.notes.append((t, m))
        gm.is_foreground_fullscreen = lambda: False
        gm.restart_process = lambda pid, full: None
        gm.on_battery = lambda: False
        gm.nvml_gpu_temp = lambda index=0: None
        gm.save_ignore_process = lambda path, pname: None
        gm.ask_migrate = lambda pname, reason: True
        gm.log = lambda msg, logfile=None: self.log_lines.append(msg)
        gm._GAME_RUNNING = False

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(gm, name, value)
        gm.time.sleep = self._sleep
        gm._DIR = self._orig_dir
        gm._GAME_RUNNING = False
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _set_pref(self, exe_path, value="GpuPreference=2;"):
        self.prefs[exe_path] = value

    @staticmethod
    def write_and_bump(path, **over):
        """改写 config.json 并把 mtime 往后推 100ms。

        NTFS 的时间戳按系统 tick (~15.6ms) 更新, 实测紧邻两次写入有约 22%
        落在同一个 tick 里 -> mtime 一模一样, 循环里的 `mtime != last_mtime`
        发现不了改动, 热重载用例就会偶发失败。真人用编辑器保存不会撞上,
        所以修在测试侧而不是改产品代码。
        """
        later = int((os.path.getmtime(path) + 0.1) * 1e9)
        write_test_config(path, **over)
        os.utime(path, ns=(later, later))

    @staticmethod
    def rewrite_once(path, **over):
        """on_sample 钩子: 第一轮采样后改写 config.json, 触发热重载。"""
        done = []

        def hook(_snapshot):
            if not done:
                done.append(1)
                LoopHarness.write_and_bump(path, **over)
        return hook

    @staticmethod
    def collector(samples, vram=None):
        """samples: [{pid: 核显%}] 或 ({pid: 核显%}, {pid: 独显%}) 序列。

        序列耗尽后重复最后一轮。vram: {pid: 核显专用显存 MB}。
        """
        vram = vram or {}
        state = {"i": 0}

        def fake_collect(allowed_luids=None, normalize=False, window=None):
            fake_collect.windows.append(window)
            item = samples[min(state["i"], len(samples) - 1)]
            state["i"] += 1
            igpu, dgpu = item if isinstance(item, tuple) else (item, {})
            usage = {(pid, IGPU_LUID, 0): v for pid, v in igpu.items()}
            usage.update({(pid, DGPU_LUID, 0): v for pid, v in dgpu.items()})
            dedicated = {(pid, IGPU_LUID, 0): mb * 1024 * 1024
                         for pid, mb in vram.items()}
            return usage, {}, dedicated, {(IGPU_LUID, 0): None,
                                          (DGPU_LUID, 0): None}

        fake_collect.windows = []
        return fake_collect

    def run_monitor(self, samples, cycles=None, vram=None, cfg_overrides=None,
                    exclude=(), config_path=None, hooks=None):
        gm.collect_gpu_sample = self.collector(samples, vram)
        cfg = dict(gm.DEFAULT_CONFIG)
        cfg.update({"threshold_percent": 50.0, "sustain_samples": 3,
                    "interval_seconds": 0.001, "vram_threshold_mb": 0,
                    "history": False, "log_to_file": False, "web_port": 0,
                    "notify": False, "nvml_temp": False, "power_aware": False,
                    "hotkeys": {}, "power_saver_notify": False,
                    "exclude_defaults": False,
                    "exclude_processes": list(exclude)})
        cfg.update(cfg_overrides or {})
        limit = cycles if cycles is not None else len(samples)
        done = [0]

        def before_cycle():
            done[0] += 1
            return done[0] <= limit
        all_hooks = dict(hooks or {})
        all_hooks["before_cycle"] = before_cycle
        gm.cmd_monitor(cfg, config_path, hooks=all_hooks)
        return done[0] - 1        # 返回 False 的那一轮没有执行采样


class MigrationVerification(unittest.TestCase):
    """重启后的迁移验证: 确认/否认/超时三种结局都要有回执。"""

    def _run(self, pending, usage, igpu_luids, dgpu_luids, now):
        lines, notes = [], []
        saved = (gm.log, gm.notify_cfg)
        gm.log = lambda msg, logfile=None: lines.append(msg)
        gm.notify_cfg = lambda cfg, t, m: notes.append((t, m))
        try:
            gm.verify_pending(pending, usage, igpu_luids, dgpu_luids, now,
                              {"notify": True})
        finally:
            gm.log, gm.notify_cfg = saved
        return lines, notes

    def test_confirms_when_the_restarted_process_lands_on_the_dgpu(self):
        pending = {HEAVY: {"pid": 200, "since": 1000.0, "name": "heavy.exe"}}
        lines, notes = self._run(pending, {(200, DGPU_LUID, 0): 30.0},
                                 {IGPU_LUID}, {DGPU_LUID}, 1005.0)
        self.assertEqual(pending, {}, "确认过就该移出跟踪")
        self.assertTrue(any("已确认运行在独显" in l for l in lines), lines)
        self.assertEqual(notes[0][0], "迁移验证成功")

    def test_denies_when_it_is_still_on_the_igpu_after_the_grace_period(self):
        pending = {HEAVY: {"pid": 200, "since": 1000.0, "name": "heavy.exe"}}
        lines, notes = self._run(pending, {(200, IGPU_LUID, 0): 30.0},
                                 {IGPU_LUID}, {DGPU_LUID}, 1030.0)
        self.assertEqual(pending, {})
        self.assertTrue(any("仍在核显" in l for l in lines), lines)
        self.assertEqual(notes[0][0], "迁移未生效")

    def test_stays_pending_while_the_igpu_sighting_is_still_fresh(self):
        """刚重启 5 秒就看到它在核显上: 可能只是还没切过去, 别急着判失败。"""
        pending = {HEAVY: {"pid": 200, "since": 1000.0, "name": "heavy.exe"}}
        lines, notes = self._run(pending, {(200, IGPU_LUID, 0): 30.0},
                                 {IGPU_LUID}, {DGPU_LUID}, 1005.0)
        self.assertIn(HEAVY, pending, "宽限期内不该下结论")
        self.assertEqual(lines, [])
        self.assertEqual(notes, [])

    def test_speaks_up_when_the_restarted_process_never_touches_the_gpu(self):
        """90 秒内一次 GPU 活动都没有时, 老代码静静把这条验证删掉。

        用户那头"迁移成功, 进程已自动重启"刚看完, 然后什么都没有 ——
        既没说生效也没说没生效。这种情况确实无法确认, 但"无法确认"
        本身就得说出来, 否则和 §40/§45/§49 修的沉默失败是同一类病。
        """
        pending = {HEAVY: {"pid": 200, "since": 1000.0, "name": "heavy.exe"}}
        lines, notes = self._run(pending, {}, {IGPU_LUID}, {DGPU_LUID},
                                 1200.0)
        self.assertEqual(pending, {}, "超时还是要移出跟踪")
        self.assertTrue(any("无法确认" in l for l in lines),
                        f"超时要留痕: {lines}")
        self.assertEqual(notes[0][0], "迁移未确认")
        self.assertIn("heavy.exe", notes[0][1], "通知里要点名是哪个程序")


class MigrationRules(LoopHarness):
    """迁移判定的对外可见行为。拆分那个 397 行函数之后必须仍然全绿。"""

    def test_migrates_after_sustained_over_threshold(self):
        self.run_monitor([{100: 80.0}] * 3)
        self.assertEqual(self.prefs.get(HEAVY), "GpuPreference=2;")

    def test_below_sustain_count_never_migrates(self):
        self.run_monitor([{100: 80.0}] * 2)
        self.assertEqual(self.prefs, {})

    def test_streak_resets_when_usage_drops(self):
        self.run_monitor([{100: 80.0}, {100: 80.0}, {100: 1.0},
                          {100: 80.0}, {100: 80.0}])
        self.assertEqual(self.prefs, {}, "中断的连续超标不该累计触发")

    def test_under_threshold_never_migrates(self):
        self.run_monitor([{100: 49.9}] * 10)
        self.assertEqual(self.prefs, {})

    def test_excluded_process_is_not_migrated(self):
        self.run_monitor([{100: 80.0}] * 6, exclude=["heavy.exe"])
        self.assertEqual(self.prefs, {})

    def test_default_exclusions_cover_dwm(self):
        self.run_monitor([{1: 99.0}] * 6,
                         cfg_overrides={"exclude_defaults": True})
        self.assertEqual(self.prefs, {}, "dwm.exe 在内置排除名单里")

    def test_exclude_full_paths_prefix(self):
        self.run_monitor([{100: 80.0}] * 6,
                         cfg_overrides={"exclude_full_paths": [r"D:\app"]})
        self.assertEqual(self.prefs, {})

    def test_ignored_process_is_not_migrated(self):
        self.run_monitor([{100: 80.0}] * 6,
                         cfg_overrides={"ignore_processes": ["heavy.exe"]})
        self.assertEqual(self.prefs, {})

    def test_already_migrated_process_stays_quiet(self):
        self.prefs[HEAVY] = "GpuPreference=2;"
        self.run_monitor([{100: 80.0}] * 8)
        self.assertEqual(self.prefs, {HEAVY: "GpuPreference=2;"})
        self.assertEqual(self.notes, [], "已迁移的进程不该反复通知")

    def test_bare_value_without_semicolon_counts_as_migrated(self):
        """`GpuPreference=2` (缺尾分号) 也是已迁移。

        本机注册表实测有 3 条这种写法(其他工具写的), 整串相等会判成未迁移,
        于是本该安静的进程被重写一遍并弹"迁移成功"。
        """
        self.prefs[HEAVY] = "GpuPreference=2"
        self.run_monitor([{100: 80.0}] * 8)
        self.assertEqual(self.prefs, {HEAVY: "GpuPreference=2"})
        self.assertEqual(self.notes, [])

    def test_dgpu_only_load_is_not_migrated(self):
        """已经跑在独显上的负载不该再触发迁移。"""
        self.run_monitor([({}, {101: 80.0})] * 8)
        self.assertEqual(self.prefs, {})

    def test_a_write_that_never_lands_is_not_reported_as_success(self):
        """主循环迁移也得回读: 不抵错 != 值落了地。

        §54 给托盘详情窗补了回读, 但监控循环这条主路径一直是裸的:
        RegSetValueExW 返回 0 就播"迁移成功", 并把这条记进 done
        (本轮不再重试)和日报的 migrated(多算一个)。杀软/策略
        拦在半路时用户看到的就是一句假成功。
        """
        saved_set = gm.set_gpu_preference
        gm.set_gpu_preference = lambda full, value="GpuPreference=2;": None
        try:
            self.run_monitor([{100: 80.0}] * 3)
        finally:
            gm.set_gpu_preference = saved_set
        self.assertEqual(self.prefs, {}, "没落地就不该记进 done")
        self.assertEqual([t for t, _m in self.notes],
                         ["GPU 迁移未生效"], self.notes)
        self.assertIn("heavy.exe", self.notes[0][1],
                      "失败也得点名是哪个程序")
        # 日志是用户事后排查的主路径: 写错别字("注内表")会让排查的人
        # 以为自己看错了行, 这句话必须逐字可读。
        self.assertIn("  -> 回读确认失败: 注册表里仍不是独显",
                      self.log_lines, self.log_lines)

    def test_successful_migration_is_still_reported(self):
        """反向一面: 回读确认落地时该报成功。

        只写失败方案的测试会把"永远不知可"当成能用的改法。
        """
        self.run_monitor([{100: 80.0}] * 3)
        self.assertEqual(self.prefs.get(HEAVY), "GpuPreference=2;")
        self.assertEqual([t for t, _m in self.notes], ["GPU 迁移成功"])

    def test_migration_notifies_once(self):
        self.run_monitor([{100: 80.0}] * 3)
        self.assertEqual([t for t, _m in self.notes], ["GPU 迁移成功"])

    def test_vram_alone_triggers_migration(self):
        """利用率始终为 0, 仅核显显存超阈也要迁移。"""
        self.run_monitor([{}] * 3, vram={100: 2048},
                         cfg_overrides={"vram_threshold_mb": 1024})
        self.assertEqual(self.prefs.get(HEAVY), "GpuPreference=2;")

    def test_vram_reason_says_shared_plus_dedicated(self):
        """文案必须说清口径: 阈值比的是专用+共享合计, 不是单"专用"。

        核显的专用显存只是 BIOS 划的那一小块, 写"专用"会让人以为 1GB
        专用显存才会触发, 从而误判这条规则为什么从来不响。
        """
        self.assertEqual(gm.hot_reason(0.0, 2048.0, 50.0, 1024),
                         "核显显存(专用+共享) 2048.0 MiB")

    def test_utilization_reason_keeps_one_decimal(self):
        self.assertEqual(gm.hot_reason(50.4, 0.0, 50.0, 0),
                         "核显利用率 50.4%",
                         "弹窗/通知里的读数要跟 --list 一致, 不能四舍五入到 50%")

    def test_candidate_without_a_full_path_is_skipped(self):
        """只有名字没有路径的进程当不了候选: 注册表拿路径当键。"""
        cfg = dict(gm.DEFAULT_CONFIG)
        cfg["exclude_defaults"] = False
        saved = gm.pid_to_name
        gm.pid_to_name = lambda pid: ("mystery.exe", None)
        try:
            hot = gm.select_hot_candidates(cfg, {100: 90.0}, {}, 50.0, 0,
                                           set(), set())
        finally:
            gm.pid_to_name = saved
        self.assertEqual(hot, [], "没有完整路径就写不了首选项, 不该进候选")

    def test_vram_threshold_zero_disables_the_rule(self):
        self.run_monitor([{}] * 3, vram={100: 2048},
                         cfg_overrides={"vram_threshold_mb": 0})
        self.assertEqual(self.prefs, {})

    def test_confirm_mode_reject_persists_ignore(self):
        """确认模式下拒绝 -> 不写注册表, 且把忽略记进 config.json。

        必须给 config_path: 循环里 `if _CONFIG_PATH` 才决定要不要持久化。
        文件内容要与 cfg_overrides 一致, 否则写入触发热重载会改掉行为。
        """
        path = os.path.join(gm._DIR, "__confirm__.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"threshold_percent": 50.0, "sustain_samples": 3,
                       "confirm_mode": True}, f)
        gm.ask_migrate = lambda pname, reason: False
        gm.save_ignore_process = self.saved["save_ignore_process"]  # 用真实现
        try:
            self.run_monitor([{100: 80.0}] * 6, config_path=path,
                             cfg_overrides={"confirm_mode": True})
            self.assertEqual(self.prefs, {}, "拒绝后不该写入独显设置")
            with open(path, encoding="utf-8") as f:
                self.assertEqual(json.load(f).get("ignore_processes"),
                                 ["heavy.exe"])
        finally:
            os.remove(path)

    def test_confirm_mode_accept_migrates(self):
        self.run_monitor([{100: 80.0}] * 3,
                         cfg_overrides={"confirm_mode": True})
        self.assertEqual(self.prefs.get(HEAVY), "GpuPreference=2;")

    def test_auto_restart_logs_new_pid(self):
        gm.restart_process = lambda pid, full: 4321
        self.run_monitor([{100: 80.0}] * 3,
                         cfg_overrides={"auto_restart": True})
        self.assertEqual(self.prefs.get(HEAVY), "GpuPreference=2;")
        self.assertTrue(any("已自动重启" in m for m in self.log_lines))

    def test_auto_restart_skips_processes_not_in_the_list(self):
        gm.restart_process = lambda pid, full: 4321
        self.run_monitor([{100: 80.0}] * 3,
                         cfg_overrides={"auto_restart": True,
                                        "auto_restart_processes": ["other.exe"]})
        self.assertFalse(any("已自动重启" in m for m in self.log_lines),
                         "名单外的进程不该被自动重启")

    def test_verification_runs_after_a_real_restart(self):
        """重启成功之后的验证闭环要能真的跑起来, 不能把监控循环掀翻。

        这条曾因 `for (pid2, luid, _ph) in usage.items()` 把 (键,值) 二元组
        按三元组解包, 在真机上一进这段就 ValueError —— 托盘直接显示"监控
        已停止"。夹具的 restart_process 默认返回 None, 迁移之后往往没有
        后续周期, 所以这个分支从来没被跑到过。
        """
        gm.restart_process = lambda pid, full: 4321
        # 重启后的新 pid 落在独显上: (核显%, 独显%) 二元组
        samples = [{100: 80.0}] * 3 + [({4321: 0.0}, {4321: 60.0})] * 3
        self.run_monitor(samples, cfg_overrides={"auto_restart": True})
        self.assertEqual(self.prefs.get(HEAVY), "GpuPreference=2;")
        self.assertTrue(any("已自动重启" in m for m in self.log_lines))
        self.assertTrue(any("迁移验证" in m for m in self.log_lines),
                        f"重启之后的验证闭环没跑起来: {self.log_lines[-5:]}")

    def test_config_file_path_does_not_break_the_loop(self):
        path = os.path.join(gm._DIR, "__test_hotreload__.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write('{"threshold_percent": 50.0, "sustain_samples": 3}')
        try:
            self.run_monitor([{100: 80.0}] * 4, config_path=path,
                             cfg_overrides={"sustain_samples": 4})
            self.assertEqual(self.prefs.get(HEAVY), "GpuPreference=2;")
        finally:
            os.remove(path)


class LogChatter(LoopHarness):
    """日志节奏: 不每轮刷屏, 但仍要能看到计数在推进。"""

    def chatter(self):
        return [l for l in self.log_lines if l.startswith("检测到 ")]

    def test_only_boundary_lines_within_a_long_streak(self):
        cycles = self.run_monitor([{100: 80.0}] * 20,
                                  cfg_overrides={"sustain_samples": 20})
        self.assertEqual(cycles, 20)
        got = self.chatter()
        self.assertEqual(len(got), 2, f"应只有起头与临近触发两行, 实际 {got}")
        self.assertIn("(1/20)", got[0])
        self.assertIn("(19/20)", got[1])

    def test_far_below_one_line_per_cycle(self):
        self.run_monitor([{100: 80.0}] * 18,
                         cfg_overrides={"sustain_samples": 20})
        self.assertLessEqual(
            len(self.chatter()), 2,
            "18 轮若每轮一行就是 18 行, 那正是控制台模式 CPU 的大头")

    def test_final_trigger_line_still_logged(self):
        self.run_monitor([{100: 80.0}] * 3)
        self.assertTrue(any("连续 3 次超标" in l for l in self.log_lines))


class PowerSaver(LoopHarness):
    """独显长期低负载 -> 提醒或自动切回核显。"""

    IDLE = [({100: 0.0}, {101: 2.0})]

    def _cfg(self, **over):
        cfg = {"power_saver_notify": True, "power_saver_samples": 2,
               "power_saver_idle_percent": 10.0}
        cfg.update(over)
        return cfg

    def test_idle_dgpu_process_reverted_when_auto(self):
        self.prefs[DGPUAPP] = "GpuPreference=2;"
        self.run_monitor(self.IDLE * 6,
                         cfg_overrides=self._cfg(power_saver_auto=True))
        self.assertEqual(self.prefs.get(DGPUAPP), "GpuPreference=1;")

    def test_idle_dgpu_process_only_notified_when_not_auto(self):
        self.prefs[DGPUAPP] = "GpuPreference=2;"
        self.run_monitor(self.IDLE * 6,
                         cfg_overrides=self._cfg(power_saver_auto=False))
        self.assertEqual(self.prefs.get(DGPUAPP), "GpuPreference=2;")
        # 6 个周期只该提醒一次: ps_notified 原来只在 auto
        # 切回核显成功后才登记, 纯提醒模式下谁都不记,
        # 于是每个采样周期都把同一句提醒重弹一遍。
        self.assertEqual([t for t, _m in self.notes], ["省电提醒"],
                         "提醒过一次就记账, 不该每轮都弹")

    def test_active_dgpu_process_not_reverted(self):
        self.prefs[DGPUAPP] = "GpuPreference=2;"
        self.run_monitor([({100: 0.0}, {101: 80.0})] * 6,
                         cfg_overrides=self._cfg(power_saver_auto=True))
        self.assertEqual(self.prefs.get(DGPUAPP), "GpuPreference=2;")

    def test_unmigrated_process_left_alone(self):
        self.run_monitor(self.IDLE * 6,
                         cfg_overrides=self._cfg(power_saver_auto=True))
        self.assertEqual(self.prefs, {}, "没迁移到独显的进程不该被写入设置")

    def test_power_saver_does_not_claim_switchback_that_never_landed(self):
        """省电切回也得回读: 不抵错 != 值落了地。

        和主迁移路径(§63)、命令行(§61)同一把尺子。
        报了"已切回核显省电"而注册表里还是 GpuPreference=2,
        用户会继续白跑在独显上。
        """
        self.prefs[DGPUAPP] = "GpuPreference=2;"
        saved_set = gm.set_gpu_preference
        gm.set_gpu_preference = lambda full, value="GpuPreference=2;": None
        try:
            self.run_monitor(self.IDLE * 6,
                             cfg_overrides=self._cfg(power_saver_auto=True))
        finally:
            gm.set_gpu_preference = saved_set
        self.assertEqual(self.prefs.get(DGPUAPP), "GpuPreference=2;",
                         "没落地就该还是独显首选项")
        titles = [t for t, _m in self.notes]
        self.assertIn("省电切换未生效", titles, titles)
        self.assertNotIn("已切回核显省电", titles,
                         "回读还在独显上, 不能报已切回")
        self.assertIn("  -> 回读确认失败: 注册表里仍是独显首选项",
                      self.log_lines, self.log_lines)

    def test_power_saver_retries_after_a_failed_switchback(self):
        """切换没落地时, 稍后再次符合条件时该再试一次。

        ps_notified 若在确认落地前就记上, 这一条会被当成
        "已提醒过"跳过, 永远回不到核显。
        """
        self.prefs[DGPUAPP] = "GpuPreference=2;"
        calls = []
        saved_set = gm.set_gpu_preference

        def flaky(full, value="GpuPreference=2;"):
            calls.append(value)
            if len(calls) == 1:
                return None            # 第一次写"成功"但不落地
            self.prefs[full] = value   # 第二次真写

        gm.set_gpu_preference = flaky
        try:
            self.run_monitor(self.IDLE * 12,
                             cfg_overrides=self._cfg(power_saver_auto=True))
        finally:
            gm.set_gpu_preference = saved_set
        self.assertEqual(self.prefs.get(DGPUAPP), "GpuPreference=1;")
        self.assertEqual(len(calls), 2, "未生效后应该重试到落地为止")
        self.assertIn("已切回核显省电", [t for t, _m in self.notes])

    def test_bare_value_process_is_still_reverted(self):
        """缺尾分号的已迁移标记, 省电模式也该认。"""
        self.prefs[DGPUAPP] = "GpuPreference=2"
        self.run_monitor(self.IDLE * 6,
                         cfg_overrides=self._cfg(power_saver_auto=True))
        self.assertEqual(self.prefs.get(DGPUAPP), "GpuPreference=1;")


class GameMode(LoopHarness):
    """游戏名单进程: 自动确保独显 + 通知静音。"""

    def _cfg(self, **over):
        cfg = {"game_processes": ["game.exe"]}
        cfg.update(over)
        return cfg

    def test_game_running_on_igpu_is_forced_to_dgpu(self):
        self.run_monitor([{102: 5.0}] * 2, cfg_overrides=self._cfg())
        self.assertEqual(self.prefs.get(GAME), "GpuPreference=2;")

    def test_migration_notifications_muted_while_game_runs(self):
        """游戏在跑: 迁移照做, 通知静音。

        GAME 预先置为已迁移, 排除掉"游戏模式自身那条动作通知",
        这样 notes 里出现的任何一项都只能是本应被静音的通知。
        用真的 notify_cfg 才有意义 —— 静音闸门就在那个函数里。
        """
        gm.notify_cfg = self.saved["notify_cfg"]
        self.prefs[GAME] = "GpuPreference=2;"
        self.run_monitor([{100: 60.0, 102: 5.0}] * 4,
                         cfg_overrides=self._cfg(threshold_percent=1.0,
                                                 sustain_samples=1,
                                                 notify=True))
        self.assertTrue(gm._GAME_RUNNING)
        self.assertEqual(self.prefs.get(HEAVY), "GpuPreference=2;",
                         "静音不等于停止迁移")
        self.assertEqual(self.notes, [], "游戏运行期间不弹迁移通知")

    def test_same_migration_notifies_when_no_game_runs(self):
        """上一条的对照: 没有游戏时同样的场景要弹通知, 否则静音测的是空转。"""
        gm.notify_cfg = self.saved["notify_cfg"]
        self.run_monitor([{100: 60.0}] * 4,
                         cfg_overrides={"threshold_percent": 1.0,
                                        "sustain_samples": 1, "notify": True})
        self.assertEqual([t for t, _m in self.notes], ["GPU 迁移成功"])

    def test_first_game_cycle_mutes_its_own_notice(self):
        """免打扰要盖住"游戏模式"自己那条通知。

        _GAME_RUNNING 原先在游戏块跑完之后才赋值, 首次发现游戏的那一轮闸门
        还停在上一轮的 False —— 游戏刚启动恰恰是最不该弹 Toast 的时刻。
        """
        gm.notify_cfg = self.saved["notify_cfg"]
        self.run_monitor([{102: 5.0}] * 2, cfg_overrides=self._cfg(notify=True))
        self.assertEqual(self.prefs.get(GAME), "GpuPreference=2;",
                         "静音不等于不迁移")
        self.assertEqual(self.notes, [], "首轮的游戏模式动作通知也要静音")

    def test_clearing_game_list_unmutes_later_notifications(self):
        """热重载把 game_processes 清空后, 通知必须恢复。

        归零点原先写在 `if cfg["game_processes"]:` 里面: 名单一空整块就被跳过,
        标记永久停在 True, 之后所有通知都不再弹, 只能重启监控进程才能恢复。
        第 1 轮只有游戏, 重载后第 2 轮起名单为空, heavy 到第 3 轮才超标 ——
        这样那条迁移通知只在标记真的归零时才可能出现。
        """
        gm.notify_cfg = self.saved["notify_cfg"]
        path = os.path.join(gm._DIR, "__reload_game__.json")
        write_test_config(path, notify=True, threshold_percent=1.0,
                          game_processes=["game.exe"])
        self.run_monitor([{102: 5.0}, {102: 5.0}, {100: 60.0}, {100: 60.0}],
                         config_path=path,
                         cfg_overrides=self._cfg(notify=True,
                                                 threshold_percent=1.0),
                         hooks={"on_sample": self.rewrite_once(
                             path, game_processes=[], notify=True,
                             threshold_percent=1.0)})
        self.assertFalse(gm._GAME_RUNNING, "名单清空后不该继续静音")
        self.assertIn("GPU 迁移成功", [t for t, _m in self.notes])

    def test_game_already_on_dgpu_not_rewritten(self):
        self.prefs[GAME] = "GpuPreference=2;"
        self.run_monitor([{102: 5.0}] * 2,
                         cfg_overrides=self._cfg(sustain_samples=99))
        self.assertEqual(self.prefs, {GAME: "GpuPreference=2;"})

    def test_game_already_on_dgpu_bare_value_not_rewritten(self):
        self.prefs[GAME] = "GpuPreference=2"
        self.run_monitor([{102: 5.0}] * 2,
                         cfg_overrides=self._cfg(sustain_samples=99))
        self.assertEqual(self.prefs, {GAME: "GpuPreference=2"})

    def test_game_time_counted_once_per_name_per_cycle(self):
        """同名多进程(启动器+主程序)不能让日报的游戏时长翻倍。

        老代码在按 pid 遍历的循环里给 game_secs[pname] 加"每轮耗时":
        一个游戏开 N 个同名进程, 一轮就记 N 份, 日报里"游戏约 N 分钟"
        按进程数翻倍; 加的 elapsed_prev 又只是上一轮采样耗时, 不含间隔,
        墙上过了一分钟只记进去零点几秒。两个方向都错, 这里按墙上时钟跨度
        一次性记满。时钟打桩: 每次 time.time() 前进 15s, 一轮两次调用,
        每轮跨度即 30s。
        """
        gm.pid_to_name = {**PID_NAMES, 103: ("game.exe", GAME)}.get
        seen = []
        real_append, real_time = gm.append_history, gm.time.time
        clock = [1_000_000.0]

        def fake_time():
            clock[0] += 15.0
            return clock[0]

        def spy(now_ts, total, daily, game_secs, cfg):
            seen.append(dict(game_secs))
            return real_append(now_ts, total, daily, game_secs, cfg)

        gm.time.time = fake_time
        gm.append_history = spy
        try:
            self.run_monitor([{102: 5.0, 103: 5.0}] * 4,
                             cfg_overrides=self._cfg(history=True))
        finally:
            gm.time.time = real_time
            gm.append_history = real_append
        # 每轮循环里 time.time() 被调用 5 次(周期起点/取了两次 now_ts/
        # 末尾算 elapsed/迁移验证问一次当前时间), 打桩时钟每次 +15s,
        # 故每轮跨度 75s: 首轮 0.2s 兜底 + 3 轮 x 75s, 同名只记一份
        self.assertAlmostEqual(seen[-1].get("game.exe", 0.0), 225.2, places=1)

    def test_game_time_credit_floor_and_additivity(self):
        """记账直接单测: 每轮一份跨度, 极小跨度有 0.2s 下限。"""
        secs = defaultdict(float)
        gm.game_time_credit({"a.exe"}, 0.01, secs)   # 低于下限按 0.2s
        gm.game_time_credit({"a.exe"}, 30.0, secs)   # 正常累加
        gm.game_time_credit({"a.exe", "b.exe"}, 30.0, secs)
        self.assertAlmostEqual(secs["a.exe"], 60.2, places=6)
        self.assertAlmostEqual(secs["b.exe"], 30.0, places=6)


class NotifyGating(unittest.TestCase):
    """notify_cfg 的免打扰闸门: 游戏运行中 / 全屏前台 / 总开关, 一条不漏。

    游戏静音那条早有测试(GameMode); 但全屏免打扰那条此前没人守 ——
    is_foreground_fullscreen 在 LoopHarness 里被固定 stub 成 False, 真实分支
    一进就静默, 从来没用真值驱动过(全库对它的真实调用 0 次)。全屏打游戏/放
    视频时弹一条"迁移成功"很打扰; 反之有人显式关掉全屏免打扰时又得收得到。
    这里用打桩的 is_foreground_fullscreen + 偷看 gm.notify 把整张门控矩阵钉死。
    """

    def setUp(self):
        self.calls = []
        self.addCleanup(setattr, gm, "notify", gm.notify)
        self.addCleanup(setattr, gm, "is_foreground_fullscreen",
                        gm.is_foreground_fullscreen)
        self.addCleanup(setattr, gm, "_GAME_RUNNING", gm._GAME_RUNNING)
        gm.notify = lambda t, m: self.calls.append((t, m))
        gm.is_foreground_fullscreen = lambda: False
        gm._GAME_RUNNING = False

    def _cfg(self, **over):
        cfg = {"notify": True, "notify_fullscreen_ignore": True}
        cfg.update(over)
        return cfg

    def test_fullscreen_foreground_mutes_the_notification(self):
        gm.is_foreground_fullscreen = lambda: True
        gm.notify_cfg(self._cfg(), "t", "m")
        self.assertEqual(self.calls, [])

    def test_fullscreen_still_leaks_when_ignore_is_off(self):
        # 显式关掉全屏免打扰, 全屏下也该收得到
        gm.is_foreground_fullscreen = lambda: True
        gm.notify_cfg(self._cfg(notify_fullscreen_ignore=False), "t", "m")
        self.assertEqual(self.calls, [("t", "m")])

    def test_not_fullscreen_lets_it_through(self):
        gm.is_foreground_fullscreen = lambda: False
        gm.notify_cfg(self._cfg(), "t", "m")
        self.assertEqual(self.calls, [("t", "m")])

    def test_game_running_mutes_even_when_notify_is_on(self):
        gm._GAME_RUNNING = True
        gm.is_foreground_fullscreen = lambda: False
        gm.notify_cfg(self._cfg(), "t", "m")
        self.assertEqual(self.calls, [])

    def test_master_switch_off_mutes_everything(self):
        gm.is_foreground_fullscreen = lambda: False
        gm.notify_cfg(self._cfg(notify=False), "t", "m")
        self.assertEqual(self.calls, [])


class PowerSaverAdvance(LoopHarness):
    """直接调用 advance_power_saver: 每轮只推进一个进程的语义只有多进程才看得见,
    而循环夹具里同时只有一个独显进程。"""

    def cycle(self, dgpu_util, streak, notified, need=2, auto=True):
        cfg = dict(gm.DEFAULT_CONFIG)
        cfg.update({"power_saver_notify": True, "power_saver_samples": need,
                    "power_saver_idle_percent": 10.0})
        gm.advance_power_saver(cfg, dgpu_util, streak, notified,
                                auto, None)

    def test_only_one_process_advances_per_cycle(self):
        self.prefs[HEAVY] = "GpuPreference=2;"
        self.prefs[DGPUAPP] = "GpuPreference=2;"
        streak, notified = defaultdict(int), set()
        for _ in range(3):
            self.cycle({100: 2.0, 101: 3.0}, streak, notified)
        self.assertEqual(self.prefs[HEAVY], "GpuPreference=1;", "先推进 pid 100")
        self.assertEqual(self.prefs[DGPUAPP], "GpuPreference=2;",
                         "3 轮里 pid 101 只被推进 1 次, 不该跟着改设置")
        self.assertEqual(dict(streak), {101: 1},
                         "pid 100 已改回核显不再跟踪, 101 只数了一轮")
        self.assertEqual(notified, set(),
                         "切回核显后要清掉提醒记录, 以后重迁才能再提醒")

    def test_streak_resets_when_process_goes_active_again(self):
        streak, notified = defaultdict(int), set()
        self.prefs[HEAVY] = "GpuPreference=2;"
        self.cycle({100: 2.0}, streak, notified)
        self.assertEqual(streak[100], 1)
        self.cycle({100: 80.0}, streak, notified)
        self.assertEqual(streak[100], 0, "重新忙起来就该从零再数")

    def test_silent_process_absent_from_samples_still_counts(self):
        """挂在独显上闲着的进程不产生 GPU Engine 实例, 缺席必须算低负载。

        老实现是"不在 dgpu_util_by_pid 里就把 streak 清零", 于是真正占着
        独显又什么都不干的程序永远攒不满 power_saver_samples, 省电提醒对它
        永远不触发 —— 而它正是最该被提醒的那一个。
        """
        streak, notified = defaultdict(int), set()
        self.prefs[DGPUAPP] = "GpuPreference=2;"
        self.cycle({101: 2.0}, streak, notified, need=3)   # 还在动, 低负载
        self.cycle({}, streak, notified, need=3)           # 彻底安静: 没有实例了
        self.cycle({}, streak, notified, need=3)
        self.assertEqual(streak[101], 3, "没有 GPU 活动的轮次也要算低负载")
        self.assertEqual(self.prefs[DGPUAPP], "GpuPreference=1;")
        self.assertEqual(notified, {DGPUAPP}, "处理过一次就登记, 不会每轮重复")

    def test_notify_only_mode_registers_the_reminder(self):
        """只提醒不切回时, 也要把 exe 记进 ps_notified。

        ps_notified 原来只在 auto 切回核显确认落地后才 add;
        提醒分支什么都不记, 结果 streak 一直 >= need,
        下一轮还得到同一句提醒 —— 托盘上就是
        每个采样周期一来一来的 toast。
        """
        streak, notified = defaultdict(int), set()
        self.prefs[DGPUAPP] = "GpuPreference=2;"
        for _ in range(4):
            self.cycle({101: 2.0}, streak, notified, need=2, auto=False)
        self.assertEqual(len(self.notes), 1, f"只该提醒一次: {self.notes}")
        self.assertEqual(self.notes[0][0], "省电提醒")
        self.assertEqual(notified, {DGPUAPP},
                         "提醒完就得登记, 否则下一轮还会弹")
        self.assertEqual(streak[101], 2, "登记后不该再往上积")
        self.assertEqual(self.prefs[DGPUAPP], "GpuPreference=2;",
                         "不自动切回时不该改注册表")

    def test_the_reminder_rearms_after_the_pref_is_dropped(self):
        """只提醒也不是一锤定音: 用户 --unset 后重新迁,

        再度闲置时该再提醒一次。清理时机与 auto
        路径同一个地方: 首选项不再是高性能。
        """
        streak, notified = defaultdict(int), set()
        self.prefs[DGPUAPP] = "GpuPreference=2;"
        self.cycle({101: 2.0}, streak, notified, need=2, auto=False)
        self.cycle({101: 2.0}, streak, notified, need=2, auto=False)
        del self.prefs[DGPUAPP]          # 用户手动 unset
        self.cycle({101: 2.0}, streak, notified, need=2, auto=False)
        self.assertEqual(notified, set(),
                         "不再拥有高性能首选项时要清空记账")
        self.assertEqual(list(streak), [], "同时也不再跟踪")

    def test_dead_process_leaves_the_bookkeeping(self):
        streak, notified = defaultdict(int), set()
        self.prefs[HEAVY] = "GpuPreference=2;"
        self.cycle({100: 2.0}, streak, notified, need=5)
        self.assertEqual(streak[100], 1)
        saved = gm.pid_to_name
        gm.pid_to_name = {k: v for k, v in PID_NAMES.items()
                          if k != 100}.get      # pid 100 退出了
        try:
            self.cycle({}, streak, notified, need=5)
        finally:
            gm.pid_to_name = saved
        self.assertEqual(dict(streak), {}, "进程退出后计数作废, 不留下幽灵条目")

    def test_reverted_preference_leaves_the_bookkeeping(self):
        streak, notified = defaultdict(int), set()
        self.prefs[HEAVY] = "GpuPreference=2;"
        self.cycle({100: 2.0}, streak, notified, need=5)
        self.cycle({100: 2.0}, streak, notified, need=5)
        self.assertEqual(streak[100], 2)
        self.prefs[HEAVY] = "GpuPreference=1;"    # 用户自己改回了核显
        self.cycle({100: 2.0}, streak, notified, need=5)
        self.assertEqual(dict(streak), {},
                         "首选项已不是高性能, 省电逻辑不该再接管它")


class HistoryAndDailyReport(LoopHarness):
    """append_history: history.jsonl 落盘、1MB 滚动、跨日日报与峰值。"""

    def read(self, name):
        path = os.path.join(gm._DIR, name)
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as f:
            return f.read()

    def test_point_appended_and_peak_kept(self):
        daily = {"date": time.strftime("%Y-%m-%d"), "peak": 0.0, "peak_ts": "",
                 "migrated": []}
        secs = defaultdict(float)
        daily = gm.append_history(1000.0, 42.0, daily, secs, {})
        gm.append_history(1010.0, 30.0, daily, secs, {})
        rows = [json.loads(l) for l in self.read("history.jsonl").splitlines()]
        self.assertEqual([r["total"] for r in rows], [42.0, 30.0])
        self.assertEqual(daily["peak"], 42.0, "峰值只升不降")
        self.assertEqual(self.notes, [], "同日不该发日报")

    def test_day_rollover_reports_then_resets(self):
        daily = {"date": "2000-01-01", "peak": 77.7, "peak_ts": "12:00",
                 "migrated": ["a.exe", "b.exe"]}
        secs = defaultdict(float, {"game.exe": 120.0})
        gm.append_history(1000.0, 10.0, daily, secs, {})
        title, msg = self.notes[0]
        self.assertEqual(title, "GPU 日报")
        self.assertIn("2000-01-01", msg)
        self.assertIn("峰值 77.7%", msg)
        self.assertIn("迁移 2 个程序", msg)
        self.assertIn("游戏约 2 分钟", msg)
        self.assertEqual(self.read("report.csv").strip(),
                         "2000-01-01,77.7,12:00,2,2")
        self.assertEqual(dict(secs), {}, "跨日要清游戏时长")

    def test_sub_minute_game_time_is_not_reported_as_zero(self):
        """玩了 20 秒不该报"游戏约 0 分钟"。

        那一句读起来就是"今天没玩游戏", 而事实是玩了半分钟。
        和趋势图角标那句"近1分钟按秒说"同一个道理: 数字得说人话。
        """
        for secs, present, absent in (
                (20.0, "不到 1 分钟", "约 0 分钟"),
                (30.0, "不到 1 分钟", "约 0 分钟"),
                (90.0, "约 2 分钟", "不到 1 分钟")):
            with self.subTest(secs=secs):
                self.notes.clear()
                daily = {"date": "2000-01-01", "peak": 77.7,
                         "peak_ts": "12:00", "migrated": ["a.exe"]}
                gm.append_history(1000.0, 10.0, daily,
                                  defaultdict(float, {"g.exe": secs}), {})
                _title, msg = self.notes[0]
                self.assertIn(present, msg, msg)
                self.assertNotIn(absent, msg,
                                 "%s 秒不该被说成那个意思" % secs)

    def test_an_empty_day_does_not_report_a_fake_zero_peak(self):
        """一整天没采到峰值时不能报 "核显峰值 0.0%()"。

        空括号加假的 0.0% 把"没测"说成了"测了是 0": 刚装上、
        全天休眠、监控没跑, 三种完全不同的日子长得一模一样。
        """
        daily = {"date": "2000-01-01", "peak": 0.0, "peak_ts": "",
                 "migrated": []}
        gm.append_history(1000.0, 0.0, daily, defaultdict(float), {})
        _title, msg = self.notes[0]
        self.assertIn("未采到核显占用数据", msg)
        self.assertNotIn("()", msg, msg)
        self.assertNotIn("0.0%", msg, msg)
        # CSV 还是机器口径: 空时间戳写空字段, 不往数据文件里塞汉字
        self.assertEqual(self.read("report.csv").strip(),
                         "2000-01-01,0.0,,0,0")

    def test_daily_report_csv_keeps_machine_readable_minutes(self):
        """通知文案改了, CSV 里的分钟数不能跟着变。

        report.csv 是给人回头分析的, 写"不到 1 分钟"这种汉字
        就没法求和了。
        """
        daily = {"date": "2000-01-01", "peak": 77.7, "peak_ts": "12:00",
                 "migrated": ["a.exe"]}
        gm.append_history(1000.0, 10.0, daily,
                          defaultdict(float, {"game.exe": 20.0}), {})
        self.assertEqual(self.read("report.csv").strip(),
                         "2000-01-01,77.7,12:00,1,0")
        self.assertIn("不到 1 分钟", self.notes[0][1])

    def test_a_report_csv_that_cannot_be_written_is_logged(self):
        """日报写不进 report.csv 时不能一声不响。

        通知说"2000-01-01: 核显峰值 77.7%, 迁移 2 个程序", 用户去翻
        report.csv 却没有那一行。老代码 except OSError: pass —— 既不
        知道 файл被占用/只读, 也不知道到底写没写。和 §45 修 Web 面板
         bind 失败同一个道理: 起不来可以, 起不来还装成成功了不行。
        """
        daily = {"date": "2000-01-01", "peak": 77.7, "peak_ts": "12:00",
                 "migrated": ["a.exe", "b.exe"]}
        secs = defaultdict(float, {"game.exe": 120.0})
        doomed = os.path.join(gm._DIR, "report.csv")
        with open(doomed, "w", encoding="utf-8") as f:
            f.write("2026-09-01,1.0,09:00,0,0\n")
        os.chmod(doomed, 0o444)          # 只读: 追加必失败
        try:
            gm.append_history(1000.0, 10.0, daily, secs, {})
        finally:
            os.chmod(doomed, 0o644)
        after = self.read("report.csv")
        self.assertNotIn("2000-01-01", after or "", "只读文件不该被写进去")
        self.assertTrue(
            any("report.csv" in l for l in self.log_lines),
            f"日报落盘失败却零日志: {self.log_lines}")
        self.assertTrue(
            any("日报" in l for l in self.log_lines),
            f"日志要点明是日报这一路: {self.log_lines}")
        # 通知已经发了, 所以日志必须说清"通知发了但没落盘"
        self.assertEqual(len(self.notes), 1, "通知照发, 只是没落盘")

    def test_history_rotates_beyond_1mb(self):
        with open(os.path.join(gm._DIR, "history.jsonl"), "w",
                  encoding="utf-8") as f:
            f.write("x" * 1_000_001)
        daily = {"date": time.strftime("%Y-%m-%d"), "peak": 0.0,
                 "peak_ts": "", "migrated": []}
        gm.append_history(1000.0, 5.0, daily, defaultdict(float), {})
        self.assertEqual(len(self.read("history.jsonl.1")), 1_000_001)
        self.assertEqual(self.read("history.jsonl").splitlines(),
                         [json.dumps({"ts": 1000, "total": 5.0})])


class DailyReportSurvivesShutdown(LoopHarness):
    u"""日报不能只在跨日时结算: 进程退出那天的数据也得落盘。

    现网实测: report.csv 最后一行停在 2026-10-05, 而 history.jsonl 里
    2026-10-19~11-07 连续 19 天、每天 1207~4052 个采样点, 一行日报都没有。
    根因是 daily["date"] 只在 cmd_monitor 启动时初始化成当天, 而这台机器
    的用法是每天开机启动、睡前休眠 —— 一个进程从来没跨过午夜, daily 就随
    进程退出被丢掉, 白天采到的峰值/迁移数全部作废。

    这里钉两件事: 受控退出要结算当天; 没采到数据的一天不许结出一条假日报。
    """

    def _run_until_stop(self, samples, cycles, cfg_overrides=None):
        u"""跑 cycles 轮后让 before_cycle 返回 False, 即受控退出。"""
        return self.run_monitor(samples, cycles=cycles,
                                cfg_overrides=cfg_overrides)

    def test_a_stopped_monitor_settles_the_day_it_saw(self):
        u"""退出时要写 report.csv, 哪怕今天还没过完。"""
        self._run_until_stop([{100: 80.0}, {100: 60.0}], cycles=2,
                            cfg_overrides={"history": True})
        rows = self.read_csv()
        self.assertTrue(rows, "受控退出后 report.csv 是空的: 当天的数据丢了")
        self.assertEqual(rows[-1]["date"], time.strftime("%Y-%m-%d"),
                         "结算的必须是当天, 不是别的日子")
        self.assertAlmostEqual(rows[-1]["peak"], 80.0, places=1,
                               msg="峰值得是当天真正采到的那个")

    def test_a_day_with_no_samples_settles_nothing(self):
        u"""一整天没采到数据时, 退出也不该结出一条假日报。

        同 append_history 里那条: 把"没测"说成"测了是 0"是在报假数。
        """
        self._run_until_stop([{}, {}], cycles=2,
                            cfg_overrides={"history": True})
        self.assertEqual(self.read_csv(), [],
                         "没有采样数据却写出了日报")

    def test_settling_twice_does_not_duplicate_the_row(self):
        u"""结算要重置 daily: 不然退出时每调一次就多写一行同一天的。"""
        daily = {"date": "2000-01-01", "peak": 77.7, "peak_ts": "12:00",
                 "migrated": ["a.exe"]}
        fresh = gm._settle_daily(daily, defaultdict(float), {})
        self.assertEqual(fresh["peak"], 0.0, "结算后峰值要清零")
        self.assertEqual(fresh["peak_ts"], "", "结算后时间戳要清空")
        self.assertEqual(fresh["migrated"], [], "结算后迁移名单要清空")
        self.assertNotEqual(fresh["date"], "2000-01-01",
                           "结算后要换到今天: 否则同一天会被再结算一次")
        rows = self.read_csv()
        self.assertEqual([r["date"] for r in rows].count("2000-01-01"), 1,
                         "同一天被结算了多次")

    def test_history_off_means_no_settlement_on_exit(self):
        u"""history 关掉时退出也不该写日报: 那一档是整体关掉历史记录。"""
        self._run_until_stop([{100: 80.0}], cycles=1,
                            cfg_overrides={"history": False})
        self.assertEqual(self.read_csv(), [],
                         "history=False 却写出了日报")

    def read_csv(self):
        path = os.path.join(gm._DIR, "report.csv")
        if not os.path.exists(path):
            return []
        out = []
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                parts = line.split(",")
                out.append({"date": parts[0],
                            "peak": float(parts[1]) if parts[1] else 0.0,
                            "peak_ts": parts[2],
                            "migrated": parts[3], "games": parts[4]})
        return out

class ConfigHotReload(LoopHarness):
    """README 承诺"改 config.json 保存即生效": 逐个旋钮验证, 别只信注释。"""

    def test_threshold_change_takes_effect(self):
        path = os.path.join(gm._DIR, "__reload_thr__.json")
        write_test_config(path)
        self.run_monitor([{100: 5.0}] * 6, config_path=path,
                         cfg_overrides={"sustain_samples": 1},
                         hooks={"on_sample": self.rewrite_once(
                             path, threshold_percent=1.0)})
        self.assertEqual(self.prefs.get(HEAVY), "GpuPreference=2;",
                         "阈值 50→1 之后 5% 的占用就该被迁移; "
                         "没迁移说明 eff_threshold 一直停在旧值")

    def test_corrupt_config_on_reload_neither_crashes_nor_resets(self):
        """半截 config.json 既不能弄死循环, 也不能把运行中的策略悄悄换成默认值。

        实测过的原始故障: 热重载外只有 except OSError, 而 JSONDecodeError 是
        ValueError 的子类 —— 配置文件一坏, 整个监控循环当场崩掉。
        sustain_samples 故意只在文件里给 3: 退回默认值的话是 5, 4 轮跑不满,
        于是不崩溃但悄悄改策略的回归同样会被这条断言抓住。
        """
        path = os.path.join(gm._DIR, "__reload_corrupt__.json")
        write_test_config(path, sustain_samples=3)
        broken = []

        def hook(_snap):
            if not broken:
                broken.append(1)
                later = int((os.path.getmtime(path) + 0.1) * 1e9)
                with open(path, "w", encoding="utf-8") as f:
                    f.write('{"threshold_percent": 50.0, "sustain_sam')
                os.utime(path, ns=(later, later))

        try:
            self.run_monitor([{100: 80.0}] * 4, config_path=path,
                             hooks={"on_sample": hook})
        finally:
            os.remove(path)
        self.assertEqual(self.prefs.get(HEAVY), "GpuPreference=2;",
                         "第 3 轮就该迁移; 没迁移说明配置被换回默认值了")
        self.assertIn("配置无法解析，沿用当前配置", self.log_lines)

    def test_log_to_file_toggle_takes_effect(self):
        """logfile 在循环外只算一次, 关掉开关后必须真的不再落盘。

        触发热重载两次: 第一次把 log_to_file 改成 false, 第二次只推后 mtime
        (内容不变, 免得依赖写文件的时间差)。文件里该有的只有重载前的启动行,
        两条"已热重载"都只出现在控制台。
        """
        path = os.path.join(gm._DIR, "__reload_log__.json")
        write_test_config(path, log_to_file=True)
        gm.log = self.saved["log"]
        stage = []

        def hook(_snap):
            if not stage:
                stage.append(1)
                self.write_and_bump(path, log_to_file=False)
            elif len(stage) == 1:
                stage.append(2)
                later = os.stat(path).st_mtime_ns + 10_000_000_000
                os.utime(path, ns=(later, later))

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.run_monitor([{100: 5.0}] * 8, config_path=path,
                             cfg_overrides={"log_to_file": True},
                             hooks={"on_sample": hook})
        with open(os.path.join(gm._DIR, "gpu_monitor.log"),
                  encoding="utf-8") as f:
            body = f.read()
        self.assertIn("启动监控", body, "重载前该照常写文件")
        self.assertEqual(body.count("已热重载"), 0,
                         "log_to_file 已关, 连重载提示本身也不该再进文件")
        self.assertEqual(buf.getvalue().count("已热重载"), 2, "控制台两次都要有")

    def test_changing_port_or_hotkeys_asks_for_a_restart(self):
        """web_port / hotkeys 在启动时一次性注册, 热重载改不动。

        改这两项时至少要留下一行提示, 而不是静默接受后让人以为已经生效。
        """
        for i, over in enumerate(({"web_port": 8788},
                                 {"hotkeys": {"panel": "ctrl+alt+j"}})):
            with self.subTest(**over):
                path = os.path.join(gm._DIR, f"__reload_hk{i}__.json")
                write_test_config(path)
                self.log_lines.clear()
                self.run_monitor([{100: 5.0}] * 3, config_path=path,
                                 hooks={"on_sample": self.rewrite_once(
                                     path, **over)})
                self.assertTrue(
                    any("需重启" in line for line in self.log_lines),
                    f"改了 {over} 该提示重启")

    def test_restart_hint_only_for_those_two_keys(self):
        """对照: 只改阈值时不该出现重启提示, 否则提示是无条件打印的。"""
        path = os.path.join(gm._DIR, "__reload_hk_ctl__.json")
        write_test_config(path)
        self.run_monitor([{100: 5.0}] * 3, config_path=path,
                         hooks={"on_sample": self.rewrite_once(
                             path, threshold_percent=1.0)})
        self.assertEqual([line for line in self.log_lines
                          if "需重启" in line], [])

    def test_vram_threshold_change_takes_effect(self):
        path = os.path.join(gm._DIR, "__reload_vram__.json")
        write_test_config(path, vram_threshold_mb=0)
        self.run_monitor([{}] * 6, vram={100: 2048}, config_path=path,
                         cfg_overrides={"vram_threshold_mb": 0},
                         hooks={"on_sample": self.rewrite_once(
                             path, vram_threshold_mb=1024)})
        self.assertEqual(self.prefs.get(HEAVY), "GpuPreference=2;",
                         "显存阈值 vram_mb 是 nonlocal 的, 该生效")

    def test_reload_log_shows_the_effective_values(self):
        """热重载那行要带上生效值: 选了模式后日志得能证明参数真的换了。

        只写"已热重载"时, 菜单上的"模式: 省电"是直接从 config.json 读的,
        监控有没有吃进去无从判断 —— 重载失败时界面照样显示新模式。
        """
        path = os.path.join(gm._DIR, "__reload_mode__.json")
        write_test_config(path, threshold_percent=20.0)
        self.run_monitor([{100: 5.0}] * 4, config_path=path,
                         cfg_overrides={"threshold_percent": 20.0,
                                        "sustain_samples": 1},
                         hooks={"on_sample": self.rewrite_once(
                             path, threshold_percent=40.0, mode="saver",
                             power_saver_auto=True)})
        line = [l for l in self.log_lines if "已热重载" in l][-1]
        self.assertIn("40", line, "阈值要从日志里读得出来")
        self.assertIn("省电", line, "模式名也要在")


class PowerAwarePolicy(LoopHarness):
    """power_aware: 用电池时换阈值。apply_config 里的"重算"要真能重算。"""

    def test_battery_switch_uses_battery_threshold(self):
        gm.on_battery = lambda: True
        self.run_monitor([{100: 45.0}] * 6,
                         cfg_overrides={"power_aware": True,
                                        "battery_threshold_percent": 40.0,
                                        "sustain_samples": 1})
        self.assertEqual(self.prefs.get(HEAVY), "GpuPreference=2;",
                         "电池下阈值应是 40%, 45% 就该迁移")

    def test_reload_on_battery_reapplies_battery_threshold(self):
        """热重载先按新配置直取交流阈值, 下一轮必须由电源块改回电池阈值。

        30s 的重算闸门 (ps_check) 得被 apply_config 推开, 否则
        "电池 + 改配置"会让交流阈值一直用到下次拔插电源。
        """
        path = os.path.join(gm._DIR, "__reload_batt__.json")
        write_test_config(path)
        gm.on_battery = lambda: True
        self.run_monitor([{100: 5.0}] * 6, config_path=path,
                         cfg_overrides={"power_aware": False,
                                        "threshold_percent": 50.0,
                                        "sustain_samples": 1},
                         hooks={"on_sample": self.rewrite_once(
                             path, power_aware=True,
                             battery_threshold_percent=3.0)})
        self.assertEqual(self.prefs.get(HEAVY), "GpuPreference=2;",
                         "重载后应回到电池阈值 3%, 5% 的占用要迁移")

    def test_snapshot_reports_the_battery_threshold(self):
        """电池覆盖之后, 快照里的阈值必须是电池值。

        界面若去读 config.json, 拔着电源就会显示交流阈值 —— 那恰好是用户
        想确认"现在到底按哪个数在判"的时候。
        """
        gm.on_battery = lambda: True
        self.run_monitor([{100: 5.0}] * 2,
                         cfg_overrides={"power_aware": True,
                                        "threshold_percent": 20.0,
                                        "battery_threshold_percent": 55.0,
                                        "sustain_samples": 1})
        self.assertEqual(gm._LAST_SNAPSHOT["threshold"], 55.0)
        self.assertTrue(gm._LAST_SNAPSHOT["on_battery"])


class SnapshotContract(LoopHarness):
    """面板/托盘靠 hooks 与 _LAST_SNAPSHOT 取数, 键名是跨文件契约。"""

    def test_on_sample_snapshot_keys(self):
        seen = {}
        self.run_monitor([{100: 80.0}], cycles=1,
                         hooks={"on_sample": seen.update})
        self.assertEqual(
            set(seen),
            {"util_by_pid", "gpu_all_by_pid", "dgpu_util_by_pid",
             "shared_by_pid", "dedicated_by_pid", "igpu_luids",
             "dgpu_luids", "kind_cache", "pid_names", "pid_prefs",
             "dgpu_temp", "history", "snap_ts", "stale_after",
             "mode", "threshold", "power_saver_auto", "on_battery",
             "rounds", "hits", "migrations"})
        self.assertEqual(seen["util_by_pid"], {100: 80.0})
        self.assertEqual(seen["gpu_all_by_pid"], {100: 80.0})
        self.assertIn(IGPU_LUID, seen["igpu_luids"])
        self.assertIn(DGPU_LUID, seen["dgpu_luids"])

    def test_the_trend_is_fed_even_when_the_jsonl_is_switched_off(self):
        """关掉 history.jsonl 只是不落盘, 界面上的趋势图不该跟着消失。

        老代码把 "记一个点" 整段塞在 cfg["history"] 里,
        于是关掉落盘的人面板上永远只有那句
        "每 10 秒一点"。
        """
        seen = []
        self.run_monitor([{100: 42.0}], cycles=1,
                         cfg_overrides={"history": False},
                         hooks={"on_sample":
                                lambda s: seen.append(s.get("history"))})
        self.assertEqual(len(seen), 1)
        self.assertEqual([v for _t, v in seen[0]], [42.0])

    def test_snapshot_carries_the_effective_policy(self):
        """面板和 tooltip 用的模式/阈值必须来自循环里的生效值。

        _LAST_SNAPSHOT 原先只装逐进程指标, 界面拿不到"现在按什么在判",
        只能回头读 config.json —— 那等于只能证明"我选了", 证明不了"生效了"。
        """
        self.run_monitor([{100: 5.0}], cycles=1,
                         cfg_overrides={"mode": "saver",
                                        "threshold_percent": 40.0,
                                        "power_saver_auto": True})
        snap = gm._LAST_SNAPSHOT
        self.assertEqual(snap["mode"], "saver")
        self.assertEqual(snap["threshold"], 40.0)
        self.assertTrue(snap["power_saver_auto"])

    def test_history_point_uses_strongest_engine_semantics(self):
        pts = []
        self.run_monitor([{100: 42.0}], cycles=1,
                         cfg_overrides={"history": True,
                                        "interval_seconds": 10},
                         hooks={"on_history_point":
                                lambda ts, total: pts.append(total)})
        self.assertEqual(pts, [42.0], "总量口径=最强引擎, 不该超过 100%")

    def test_snapshot_exposes_same_aggregates(self):
        self.run_monitor([{100: 80.0}], cycles=1)
        snap = gm._LAST_SNAPSHOT
        self.assertEqual(snap["util_by_pid"], {100: 80.0})
        self.assertEqual(snap["dedicated_by_pid"], {})

    def test_published_kind_cache_is_a_private_copy(self):
        """发布给别的线程的 dict 必须是副本 —— web 线程会拿着它一直遍历。

        真实现场: 睡眠唤醒/驱动重置后冒出一个新 LUID, 监控线程往 kind_cache
        里插; 同一刻面板刷新, 用 {luid: v[1] for ... in kind_cache.items()}
        遍历那个活 dict, 当场 RuntimeError: dictionary changed size during
        iteration, 浏览器拿到空白页。实测过这个表达式确实会炸。
        """
        extra = "00000000_00009999"
        held = []
        seen = {"i": 0}

        def collector(allowed_luids=None, normalize=False, window=None):
            seen["i"] += 1
            index = {(IGPU_LUID, 0): None, (DGPU_LUID, 0): None}
            if seen["i"] >= 3:            # 第 3 轮才冒出第二块新显卡
                index[(extra, 0)] = None
            return {(100, IGPU_LUID, 0): 5.0}, {}, {}, index

        def on_sample(_snap):
            held.append(gm._LAST_SNAPSHOT["kind_cache"])

        gm.collect_gpu_sample = collector
        gm.luid_to_name = {IGPU_LUID: IGPU_NAME, DGPU_LUID: DGPU_NAME,
                           extra: "Virtual Display Adapter"}.get
        cfg = dict(gm.DEFAULT_CONFIG)
        cfg.update(TEST_CFG_BASE)
        cfg.update({"threshold_percent": 50.0, "sustain_samples": 99,
                    "interval_seconds": 0.001})
        done = {"n": 0}

        def before_cycle():
            done["n"] += 1
            return done["n"] <= 5
        try:
            gm.cmd_monitor(cfg, None,
                           hooks={"before_cycle": before_cycle,
                                  "on_sample": on_sample})
        finally:
            gm.luid_to_name = self.saved["luid_to_name"]
        self.assertGreater(done["n"], 3, "没跑到插新 LUID 的那一轮, 测试无效")
        first = held[0]
        self.assertNotIn(extra, first,
                         "第 1 轮发布出来的 dict 被后面的新显卡插进了条目: "
                         "发布的还是循环在用的那个活对象")
        self.assertEqual(len({id(h) for h in held}), len(held),
                         "每轮发布的都是同一个 dict 对象")

    def test_dgpu_temp_survives_the_snapshot_rebuild(self):
        """温度写进的是"上一轮"的快照, 本轮末尾整字典重建会把它抹掉。

        面板上那条 独显温度 因此永远不出现 —— 看着像 NVML 坏了, 其实是被
        自己的重建覆盖。
        """
        gm.nvml_gpu_temp = lambda index=0: 61.0
        self.run_monitor([{100: 5.0}], cycles=1,
                         cfg_overrides={"nvml_temp": True})
        self.assertEqual(gm._LAST_SNAPSHOT.get("dgpu_temp"), 61.0)


class NvmlProbeIsolation(unittest.TestCase):
    u"""NVML 读取的子进程隔离: 探针炸了不许带走监控。

    本机 gpu_monitor_crash.log 里 165 段 access violation 的首帧全落在
    nvmlDeviceGetTemperature 那一行上(见 install_fault_dump)。C 级段错误
    Python 层接不住, 进程被内核直接干掉 —— 而那正是监控线程自己。把这一
    次原生调用搬到子进程, 抖的时候死的是子进程。

    这里钉隔离本身的契约, 不钉温度暂留(那是 DgpuTempOutage 的事):
    探针能读到就用它、探针崩/超时/起不来都当没隔离、任何失败都不许把
    异常外抛、探针自己不许再生子进程。
    """

    def setUp(self):
        import gpu_monitor as gm
        self.gm = gm
        self.saved_run = gm.subprocess.run
        self.saved_read = gm._nvml_read_in_process
        self.saved_probe = gm._nvml_probe_in_subprocess

    def tearDown(self):
        self.gm.subprocess.run = self.saved_run
        self.gm._nvml_read_in_process = self.saved_read
        # 探针分支也得还原: 有一条用例会整体替换它, 不还原就污染后面的用例
        self.gm._nvml_probe_in_subprocess = self.saved_probe

    class _Result(object):
        def __init__(self, rc, out):
            self.returncode = rc
            self.stdout = out
            self.stderr = ""

    def _stub_run(self, result=None, exc=None):
        def fake_run(cmd, **kw):
            if exc is not None:
                raise exc
            return result
        self.gm.subprocess.run = fake_run

    def test_a_reading_from_the_probe_wins(self):
        u"""探针读到了就用探针的数, 不再碰进程内那份。"""
        self._stub_run(result=self._Result(0, "44\n"))
        def boom(index=0):
            raise AssertionError("探针成功时不该回退进程内直读")
        self.gm._nvml_read_in_process = boom
        self.assertEqual(self.gm.nvml_gpu_temp(0), 44)

    def test_a_killed_probe_falls_back_instead_of_raising(self):
        u"""探针被内核干掉(rc!=0): 回退进程内, 不把异常外抛。

        这正是隔离要治的场景: 子进程死了, 父进程必须活着。
        """
        self._stub_run(result=self._Result(3, ""))
        self.gm._nvml_read_in_process = lambda index=0: 61
        self.assertEqual(self.gm.nvml_gpu_temp(0), 61)

    def test_a_probe_timeout_does_not_take_the_monitor_down(self):
        u"""探针起不来/超时: 隔离白做, 但监控循环不许被带走。"""
        self._stub_run(exc=subprocess.TimeoutExpired(cmd="x", timeout=1))
        self.gm._nvml_read_in_process = lambda index=0: 61
        self.assertEqual(self.gm.nvml_gpu_temp(0), 61)

    def test_a_probe_that_cannot_start_is_not_an_outage(self):
        u"""sys.executable 不存在/被拦: 当没隔离, 不报故障。"""
        self._stub_run(exc=OSError("access denied"))
        self.gm._nvml_read_in_process = lambda index=0: None
        self.assertIsNone(self.gm.nvml_gpu_temp(0))

    def test_garbage_probe_output_is_not_a_temperature(self):
        u"""探针 stdout 不是数字: 当没读到, 别把字符串塞进温度行。"""
        self._stub_run(result=self._Result(0, "not-a-number"))
        self.gm._nvml_read_in_process = lambda index=0: None
        self.assertIsNone(self.gm.nvml_gpu_temp(0))

    def test_the_probe_itself_does_not_spawn_a_probe(self):
        u"""--nvml-probe 那一层必须 isolate=False, 否则子进程生孙进程。"""
        seen = []

        def fake_probe(index):
            seen.append(index)
            return 44

        self.gm._nvml_probe_in_subprocess = fake_probe
        # 直接走 isolate=False 那条: 探针分支不该被碰
        self.assertEqual(self.gm.nvml_gpu_temp(2, isolate=False), None)
        self.assertEqual(seen, [], "探针层又去起探针了")

    def test_the_probe_runs_the_same_file_it_came_from(self):
        u"""子进程得跑同一个源文件, 不然探针读的逻辑会和父进程漂移。"""
        cmds = []

        def fake_run(cmd, **kw):
            cmds.append((cmd, kw))
            return self._Result(0, "44")

        self.gm.subprocess.run = fake_run
        self.gm.nvml_gpu_temp(0)
        cmd, kw = cmds[0]
        joined = " ".join(str(c) for c in cmd)
        self.assertIn("--nvml-probe", joined, "没走隐藏探针子命令")
        self.assertIn("gpu_monitor.py", joined, "探针没跑同一个源文件")
        self.assertEqual(kw.get("creationflags"),
                         getattr(subprocess, "CREATE_NO_WINDOW", 0),
                         "无窗口模式下探针会闪一个控制台")

    def test_the_probe_budget_is_generous_but_bounded(self):
        u"""超时必须给够(起进程+nvmlInit+读一次实测 ~0.3s), 又不能无限等。"""
        self.assertGreaterEqual(self.gm._NVML_PROBE_TIMEOUT, 2.0)
        self.assertLessEqual(self.gm._NVML_PROBE_TIMEOUT, 30.0)

class DgpuTempOutage(LoopHarness):
    """NVML 一次读不到温度时, 上一读数怎么办。

    本机 nvmlDeviceGetTemperature 有过访问冲突现场(见 install_fault_dump),
    单次失败是真会发生的事。原代码 `dgpu_temp = t` 无条件赋值: 抖一下就把
    上一好读数冲成 None, 面板/托盘那条温度行整行消失, 下轮才回来 —— 看着像
    NVML 彻底坏了, 而日志里一个字都没有。9e9f604 修的是“被快照重建抹掉”,
    这条是“被失败读数抹掉”: 同一个症状, 两个来源。

    钉四件事: 失败保住上一读数、失败与恢复各写一行(不是每 10s 刷一行)、
    长期失败到期把冻住的读数收回(一直显示一个不再更新的数字是页面在说谎,
    见 panel_html 里“HTML 自己不能说着谎”那条)、从没读到过温度的机器不报
    故障(没独显/没驱动是常态, 不该每次启动都留一行告警)。
    """

    def _clock(self, step=3.0):
        """每轮 time.time() 被调 5 次, 每次 +step → 每轮跨 15s。

        15s 刚好越过温度块那道 `now_ts - temp_check[0] > 10` 的闸门, 于是
        每轮都真去读一次 NVML; 又比 60s 的宽限小得多, 才能在几轮里同时看到
        “宽限期内保住”和“到期收回”两种行为。
        """
        clock = [1_000_000.0]

        def fake_time():
            clock[0] += step
            return clock[0]

        self.addCleanup(setattr, gm.time, "time", gm.time.time)
        gm.time.time = fake_time

    def _temps(self, readings):
        """按轮次发牌, 列表耗尽后重复最后一个值。"""
        state = {"i": 0}

        def fake_nvml(index=0):
            v = readings[min(state["i"], len(readings) - 1)]
            state["i"] += 1
            return v

        gm.nvml_gpu_temp = fake_nvml

    def _collect(self, cycles):
        """跑 cycles 轮, 回收每轮发布到快照里的 dgpu_temp。"""
        seen = []
        self._clock()
        self.run_monitor([{100: 5.0}] * cycles, cycles=cycles,
                         cfg_overrides={"nvml_temp": True},
                         hooks={"on_sample": lambda _s: seen.append(
                             gm._LAST_SNAPSHOT.get("dgpu_temp"))})
        return seen

    def _lines(self, needle):
        return [l for l in self.log_lines if needle in l]

    def test_a_single_failed_read_keeps_the_last_good_temperature(self):
        self._temps([61.0, None])
        seen = self._collect(3)
        self.assertEqual(seen[0], 61.0)
        self.assertEqual(seen[1], 61.0,
                         "一次抖动就把上一读数冲成 None: 面板温度行会闪断")
        self.assertEqual(gm._LAST_SNAPSHOT.get("dgpu_temp"), 61.0)

    def test_the_outage_is_logged_once_not_every_ten_seconds(self):
        self._temps([61.0, None])
        self._collect(6)
        hits = self._lines("读取失败")
        self.assertEqual(len(hits), 1,
                         f"要么完全静默, 要么每轮刷一行: {hits}")
        self.assertIn("61", hits[0], "该行要带上被暂留的读数, 否则无从对照")

    def test_a_machine_that_never_had_nvml_is_not_an_outage(self):
        self._temps([None])
        seen = self._collect(3)
        self.assertEqual(seen, [None, None, None])
        self.assertEqual(self._lines("读取失败"), [],
                         "从没读到过温度的机器(无独显/无驱动)不该报故障")

    def test_a_long_outage_takes_the_frozen_reading_back(self):
        self._temps([61.0, None])
        seen = self._collect(8)
        self.assertEqual(seen[0], 61.0)
        self.assertEqual(seen[1], 61.0, "宽限期内要保住上一读数")
        self.assertIsNone(seen[-1],
                          "长期读不到还冻着一个数字, 就是页面在说谎")
        self.assertEqual(len(self._lines("已收回暂留")), 1, self.log_lines)

    def test_the_reading_comes_back_and_says_so(self):
        self._temps([61.0, None, 58.0])
        seen = self._collect(4)
        self.assertEqual(seen[-1], 58.0)
        self.assertEqual(len(self._lines("读取恢复")), 1, self.log_lines)


class ListCommand(unittest.TestCase):
    """--list 连着采两次样, 两次之间冒出来的新 LUID 不能把它打死。"""

    NEW_LUID = "00000000_00009BBB"

    def setUp(self):
        self.saved = (gm.collect_gpu_sample, gm.luid_to_name,
                      gm.pid_to_name)

    def tearDown(self):
        (gm.collect_gpu_sample, gm.luid_to_name,
         gm.pid_to_name) = self.saved

    def _run(self, extra=None):
        seen = {"i": 0}

        def fake_collect(allowed_luids=None, normalize=False,
                         window=None):
            seen["i"] += 1
            index = {(IGPU_LUID, 0): None, (DGPU_LUID, 0): None}
            usage = {(100, IGPU_LUID, 0): 40.0}
            if seen["i"] == 2 and extra:   # 第二次采样时才冒出来
                index[(extra, 0)] = None
                usage[(100, extra, 0)] = 12.5
            return usage, {}, {}, index

        gm.collect_gpu_sample = fake_collect
        gm.luid_to_name = {IGPU_LUID: IGPU_NAME, DGPU_LUID: DGPU_NAME,
                           self.NEW_LUID: DGPU_NAME}.get
        gm.pid_to_name = PID_NAMES.get
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            gm.cmd_list()
        return out.getvalue()

    def test_the_kind_tag_lands_on_the_same_column(self):
        """%-42s 只给最小宽度, 不截断; 又按字符数补空格。

        名字一长, [核显]/[独显] 就被推到不知道哪儿去; 中文名字则
        相反会短一截。几张卡并排看的时候类型标签不在同一列, 扫不动。
        """
        long_name = ("Intel(R) Iris(R) Xe Graphics "
                     "(Alder Lake-P, extra)")
        cjk_name = "中文显卡名字很长的显卡名字"
        cards = [
            gm._gpu_card_line("00000000_00000001",
                              {"name": "short", "kind": "igpu"}),
            gm._gpu_card_line("00000000_00000002",
                              {"name": long_name, "kind": "dgpu"}),
            gm._gpu_card_line("00000000_00000003",
                              {"name": cjk_name, "kind": "dgpu"}),
        ]
        # 前缀 22 列 + 名字列封顶 + 分隔空格
        want = 22 + gm._GPU_NAME_COL_MAX + 1
        for line in cards:
            at = line.index("[", 3)
            self.assertEqual(gm._disp_len(line[:at]), want,
                             f"类型标签没落在同一列: {line!r}")
        # 截断得真的发生过, 否则这条测试没在测什么
        for line in (cards[1], cards[2]):
            self.assertIn("...", line,
                          f"这个名字该被截断: {line!r}")
        name0 = cards[0][22:cards[0].index("[", 3)].rstrip()
        self.assertNotIn("...", name0,
                         f"短名字不该被截断: {name0!r}")

    def test_an_adapter_that_appears_between_samples_does_not_crash(self):
        """真机现场: 浏览器/游戏在两次采样之间起进程。

        老代码第二次采样后直接 gpus[luid] 下标, 新 LUID
        不在第一次的 gpus 里 -> KeyError -> --list 崩溃,
        而这正是用户"看看谁在占显卡"时最常用的入口。
        """
        text = self._run(extra=self.NEW_LUID)
        self.assertIn("heavy.exe", text)
        self.assertIn("(采样期间新出现)", text,
                      "占用表里出现的适配器, 列表里也得说一声")

    def test_a_stable_machine_does_not_invent_an_adapter(self):
        text = self._run()
        self.assertIn("heavy.exe", text)
        self.assertNotIn("(采样期间新出现)", text)


def col_edges(line):
    """每列右沿的累计显示宽度。

    顺序扫描, 不能用 line.index(t) 从头找 —— 同一行里 "40.0%" /
    "0" 这类片段会出现多次。名字列跳过: 进程名里带空格的话,
    按空格切分会把整行错开一位。
    """
    edges, pos = [], 0
    for token in line.split():
        i = line.index(token, pos)
        pos = i + len(token)
        edges.append(gm._disp_len(line[:pos]))
    return edges


class ListTableLayout(unittest.TestCase):
    """--list 是对着看的: 列必须对齐, 长进程名不能把表顶散。

    两个坑都是 printf 的: %Ns 按字符数补空格, 而中文表头是双倍宽;
    %-28s 不截断, UWP 那种四五十字符的进程名会把后面所有列一起推走。
    """

    LONG = ("WindowsInternal.Composable.Shell.Experiences"
            ".TextInput.InputApp.exe")

    def setUp(self):
        self.saved = (gm.collect_gpu_sample, gm.pid_to_name,
                      gm.discover_gpus)
        gm.collect_gpu_sample = self._collect
        gm.pid_to_name = self.NAMES.get
        gm.discover_gpus = lambda idx: {
            "L0": {"phys": 0, "name": "Test GPU", "kind": "igpu"}}
        self.out = io.StringIO()

    def tearDown(self):
        (gm.collect_gpu_sample, gm.pid_to_name,
         gm.discover_gpus) = self.saved

    NAMES = {1: ("short.exe", r"D:\a.exe"),
             2: (LONG_DESC := "x" * 40 + ".exe", r"D:\b.exe"),
             3: ("mid.exe", r"D:\c.exe")}

    def _collect(self, allowed_luids=None, normalize=False,
                 window=None):
        # 与 collect_gpu_sample 的真实返回同构: usage 的键是 (pid, luid, phys)
        return ({(1, "L0", 0): 40.0, (2, "L0", 0): 5.0, (3, "L0", 0): 12.5},
                {(1, "L0", 0): 1024 * 1024}, {}, {("L0", 0): None})

    def _run(self):
        with contextlib.redirect_stdout(self.out):
            gm.cmd_list()
        return self.out.getvalue()

    def test_no_name_blows_the_columns_apart(self):
        """截断加省略号: 列宽封顶, 再长的名字也只能吃掉自己的列。"""
        self.assertGreaterEqual(len(self.LONG), 40)
        text = self._run()
        self.assertIn("...", text,
                      "超宽进程名要截断加省略号")
        # 名字列占的显示宽度就是列宽上限 (尾部已补齐),
        # 不管名字原来多长, 后面的数字列都不会被顶走。
        for line in text.splitlines():
            if ".exe" not in line:
                continue
            pad = len(line) - len(line.lstrip())
            name_col = line[pad:].split(" ")[0]
            self.assertLessEqual(gm._disp_len(name_col),
                                 gm._NAME_COL_MAX,
                                 f"进程名未被截断: {name_col!r}")

    def test_a_cjk_process_name_stays_inside_its_column(self):
        """中文进程名的 len() 只有显示宽度的一半。

        列宽要是按字符数取, 名字列就会比表头宽一截(中文占两列),
        后面每一列都被顶斜。先造假一条中文名, 再看列沿还对不对。
        """
        import gpu_tray  # noqa: F401  只为确认托盘侧共用同一个判据
        saved = gm.pid_to_name
        gm.pid_to_name = lambda pid: (
            ("腾讯QQ.exe", "D:\\qq.exe") if pid == 1
            else ("heavy.exe", "D:\\h.exe"))
        try:
            text = self._run()
        finally:
            gm.pid_to_name = saved
        head = next(l for l in text.splitlines() if "PID" in l)
        row = next(l for l in text.splitlines()
                   if "腾讯QQ" in l)
        h, r = col_edges(head), col_edges(row)
        self.assertEqual(len(h), len(r), f"{h} vs {r}")
        for k in range(2, len(h)):
            self.assertEqual(h[k], r[k],
                             f"第 {k} 列右沿不对齐: "
                             f"表头 {h[k]} vs 数据 {r[k]}")

    def test_the_header_lands_on_the_same_column_as_the_numbers(self):
        """中文表头按显示宽度对齐, 不能比数字列宽。

        printf 的 %Ns 按字符数补空格, 而 "核显%"/"专用MiB" 是全角(显示宽度是字符数的两倍),
        结果表头每一列都比对应的数字列宽出一截, 整张表的列线是斜的。
        """
        text = self._run()
        lines = text.splitlines()
        head = next(l for l in lines if "PID" in l)
        row = next(l for l in lines if "short.exe" in l)


        h, r = col_edges(head), col_edges(row)
        self.assertEqual(len(h), len(r),
                         f"列数不一致: {h} vs {r}")
        # 前两列是进程名和 pid
        for k in range(2, len(h)):
            self.assertEqual(
                h[k], r[k],
                f"第 {k} 列右沿不对齐: "
                f"表头 {h[k]} vs 数据 {r[k]}")


class DisplayWidthCombining(unittest.TestCase):
    """组合用字符与零宽字符不占列, 但它们仍然是字符。

    "cafe\u0301.exe"(cafe 加组合钩子)比预组合的 "caf\u00e9.exe"
    多一个字符, 显示宽度却一样。_disp_len 要是按字符数把钩子、
    零宽空格( U+200B )、 ZWJ(U+200D)也各算一列, 名字列就会
    比显示宽度少补一个空格, 后面每一列被顶斜一格。

    反方向同样要锁住: 全角中日韩字符仍算两列, 纯 ASCII 仍算
    一列, 别为了修钩子把主口径改坏了。
    """

    def test_a_combining_accent_costs_no_column(self):
        self.assertEqual(gm._disp_len("e\u0301"), 1)
        # caf + e带钩子(=1列) + .exe: 比预组合写法多一个字符, 宽度不变
        self.assertEqual(gm._disp_len("cafe\u0301.exe"), 8)
        self.assertEqual(gm._disp_len("caf\u00e9.exe"), 8)

    def test_a_zero_width_space_costs_no_column(self):
        self.assertEqual(gm._disp_len("a\u200bb"), 2)

    def test_plain_cjk_is_still_two_columns(self):
        self.assertEqual(gm._disp_len("专用MiB"), 7)

    def test_plain_ascii_is_still_one_column_each(self):
        self.assertEqual(gm._disp_len("heavy.exe"), 9)

    def test_a_combining_mark_does_not_steal_a_column_of_padding(self):
        """补齐数按显示宽度算, 组合写法与预组合写法必须一致。"""
        pre = gm._fit_disp("caf\u00e9.exe", 20)
        comb = gm._fit_disp("cafe\u0301.exe", 20)
        pads = lambda s: len(s) - len(s.rstrip(" "))
        self.assertEqual(pads(comb), 20 - 8,
                         f"组合写法少补了空格: {comb!r}")
        self.assertEqual(pads(pre), pads(comb))

    def test_a_truncated_combining_name_fits_the_asked_width(self):
        out = gm._ellipsize_disp("e\u0301" * 30, 10)
        self.assertEqual(out, "e\u0301" * 7 + "...",
                         f"钩子不占宽度, 10 列该塞得下 7 个: {out!r}")
        self.assertEqual(gm._disp_len(out), 10)

    def test_truncation_never_orphans_a_combining_mark(self):
        """钩子留在基字符后面才有意义, 单独丢在前面只会画出错字。"""
        out = gm._ellipsize_disp("e\u0301" * 30, 10)
        body = out[:-3]
        for i, ch in enumerate(body):
            if unicodedata.category(ch) in ("Mn", "Me", "Cf"):
                self.assertGreater(i, 0, f"行首出现孤立标记: {body!r}")


class WebPanelStartup(unittest.TestCase):
    """端口起不来时不能照样播报一个打不开的 URL。"""

    def setUp(self):
        self.lines = []
        self.saved_log = gm.log
        gm.log = lambda msg, logfile=None: self.lines.append(msg)

    def tearDown(self):
        gm.log = self.saved_log

    def _occupied_port(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        self.addCleanup(s.close)
        return s.getsockname()[1]

    def test_bind_failure_is_logged_instead_of_a_phantom_url(self):
        port = self._occupied_port()
        gm.web_thread(port, lambda: {}, lambda: {})   # 必须返回, 不许挂住
        self.assertTrue(any("Web 面板启动失败" in l for l in self.lines),
                        f"端口 {port} 被占却零日志: {self.lines}")
        self.assertFalse(any("http://127.0.0.1" in l for l in self.lines),
                         "起不来还播报 URL")

    def _roundtrip(self, port, request):
        """发一段原始 HTTP 请求, 回 (响应行, 头dict, body bytes)。"""
        deadline = time.time() + 5
        last = None
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), 0.3) as c:
                    c.sendall(request)
                    buf = b""
                    while True:
                        chunk = c.recv(65536)
                        if not chunk:
                            break
                        buf += chunk
                break
            except OSError as e:
                last = e
                time.sleep(0.05)
        else:
            self.fail("web_thread 没能在限时内起服务: %r" % (last,))
        head, _, body = buf.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        hdrs = {}
        for line in lines[1:]:
            k, _, v = line.partition(":")
            hdrs[k.strip().lower()] = v.strip()
        return lines[0], hdrs, body

    def _serve(self, snap):
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        t = threading.Thread(target=gm.web_thread,
                             args=(port, lambda: snap, lambda: {}),
                             daemon=True)
        t.start()
        self.addCleanup(t.join, 0.1)
        return port

    def test_a_head_probe_gets_the_same_headers_without_a_body(self):
        """HEAD 是标准只读方法: 健康检查/curl -I/预取都在用。

        RFC 7231 4.3.2: HEAD 的响应头必须和 GET 一致, 只是不回 body。
        原来没实现 do_HEAD, BaseHTTPRequestHandler 直接回 501 —— 面板明明
        活着, 监控探针却以为它挂了, 于是"看起来正常的程序"在巡检里是红的。
        """
        port = self._serve({"util_by_pid": {100: 42.0},
                            "igpu_luids": set(), "dgpu_luids": set(),
                            "mode": "saver"})
        status, hdrs, body = self._roundtrip(port, b"HEAD / HTTP/1.0\r\n\r\n")
        self.assertEqual(status.split(" ")[1], "200", status)
        self.assertEqual(body, b"", "HEAD 不许回 body")
        self.assertIn("no-store", hdrs.get("cache-control", "").lower(),
                      "HEAD 也得带 no-store, 否则探针那头可能拿到缓存的旧结论")
        self.assertEqual(hdrs.get("pragma", "").lower(), "no-cache")
        self.assertIn("content-type", hdrs, "HEAD 得报类型, 不然调用方无从判断")

        gstatus, ghdrs, gbody = self._roundtrip(
            port, b"GET / HTTP/1.0\r\n\r\n")
        self.assertEqual(gstatus.split(" ")[1], "200", gstatus)
        self.assertEqual(hdrs.get("content-length"),
                         str(len(gbody)),
                         "HEAD 报的长度必须和 GET 实际发的字节数一致")
        for k in ("content-type", "cache-control", "pragma"):
            self.assertEqual(hdrs.get(k), ghdrs.get(k),
                             "HEAD 与 GET 的 %s 必须一致" % k)

    def test_bind_success_logs_the_url_and_serves_the_panel(self):
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()                       # 让出端口, 交给 web_thread 去 bind
        snap = {"util_by_pid": {100: 42.0}, "gpu_all_by_pid": {100: 42.0},
                "dgpu_util_by_pid": {}, "shared_by_pid": {},
                "dedicated_by_pid": {100: 1024}, "igpu_luids": {IGPU_LUID},
                "dgpu_luids": {DGPU_LUID}, "kind_cache": {
                    IGPU_LUID: ("igpu", IGPU_NAME),
                    DGPU_LUID: ("dgpu", DGPU_NAME)},
                "mode": "saver", "threshold": 40.0, "power_saver_auto": True,
                "on_battery": False}
        t = threading.Thread(target=gm.web_thread,
                             args=(port, lambda: snap,
                                   lambda: {IGPU_LUID: IGPU_NAME}),
                             daemon=True)
        t.start()
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), 0.3) as c:
                    c.sendall(b"GET / HTTP/1.0\r\n\r\n")
                    body = b""
                    while True:
                        chunk = c.recv(65536)
                        if not chunk:
                            break
                        body += chunk
                break
            except OSError:
                time.sleep(0.05)
        else:
            self.fail("web_thread 没能在限时内起服务")
        text = body.decode("utf-8", "replace")
        self.assertIn("42", text, "面板该显示采到的占用")
        head = body.split(b"\r\n\r\n", 1)[0].decode("latin-1")
        self.assertIn("Cache-Control", head,
                      "每秒轮询的活端点不带缓存头: 浏览器或中间代理会拿旧占用糊弄人")
        self.assertIn("no-store", head.lower(),
                      "Cache-Control 得有 no-store, 光写 max-age=0 不够")
        self.assertTrue(any("http://127.0.0.1" in l for l in self.lines),
                        f"绑定成功却没播报 URL: {self.lines}")
        t.join(0.1)



class TrayDpiAwareness(unittest.TestCase):
    """缩放显示下托盘界面必须是清晰的, 不能是系统替我们拉伸的糊图。

    打包用的默认 manifest 不带 dpiAware(已在产物里逐字节确认没这几个字),
    于是整进程 DPI-unaware: Windows 按 100% 渲染再拉伸到 150%/200%,
    面板、详情窗、托盘图标全是糊的, 固定 1040x470 的窗口在高分屏上还会
    被切掉一截。没有 manifest 也要在进程内声明 —— 但必须赶在建第一个
    窗口之前, 晚了 Windows 直接拒绝。
    """

    def test_run_tray_declares_dpi_before_building_any_window(self):
        import gpu_tray
        order = []
        saved_run, saved_app = gpu_tray.run_tray, gpu_tray.TrayApp
        saved_dpi = gpu_tray.enable_dpi_awareness
        self.addCleanup(setattr, gpu_tray, "run_tray", saved_run)
        self.addCleanup(setattr, gpu_tray, "TrayApp", saved_app)
        # 下面把 enable_dpi_awareness 换成返回 None 的替身(append 的返回值),
        # 不还原的话倒序跑整套时 test_enable_dpi_awareness_survives_a_missing_api
        # 会拿到 None 而不是 False —— 见本类末尾那条守卫用例。
        self.addCleanup(setattr, gpu_tray, "enable_dpi_awareness", saved_dpi)

        class FakeApp:
            def __init__(self, *a):
                order.append("app")

            def run(self):
                order.append("run")

        gpu_tray.TrayApp = FakeApp
        gpu_tray.enable_dpi_awareness = lambda: order.append("dpi")
        gpu_tray.run_tray("config.json")
        self.assertEqual(order[0], "dpi",
                         f"DPI 感知必须赶在建窗口之前: {order}")
        self.assertEqual(order[1:], ["app", "run"], order)

    def test_enable_dpi_awareness_survives_a_missing_api(self):
        """老系统连 shcore/user32 都取不到时也不能把托盘带崩。

        这里把 ctypes 整个换掉, 不是真去调 Windows: 不然一条测试就把
        整个测试进程的 DPI 感知状态改了, 后面谁还指望默认值就说不清。
        """
        import gpu_tray

        class BrokenCtypes:
            @property
            def windll(self):
                raise AttributeError("这个系统没有 windll")

        saved = (gpu_tray.os_name, gpu_tray.ctypes)
        self.addCleanup(lambda: (setattr(gpu_tray, "os_name", saved[0]),
                                 setattr(gpu_tray, "ctypes", saved[1])))
        gpu_tray.os_name = "nt"          # 走 Windows 分支
        gpu_tray.ctypes = BrokenCtypes()
        try:
            self.assertIs(gpu_tray.enable_dpi_awareness(), False,
                          "拿不到 API 就该安静说'没设上', 不是抛异常")
        except Exception as exc:          # noqa: BLE001 - 就是要它不抛
            self.fail(f"调用点没防异常: {exc!r}")

    def test_the_dpi_stub_does_not_outlive_the_case_that_installed_it(self):
        """上一条用例把 gpu_tray.enable_dpi_awareness 换成替身, 必须还原。

        漏了还原在正序下看不出来(本类里 test_enable… 排在 test_run… 前面),
        倒序跑整套才红: 替身是 `lambda: order.append("dpi")`, 返回 None, 而
        test_enable_dpi_awareness_survives_a_missing_api 断言返回 False。
        与其指望有人记得倒着再跑一遍, 不如在这里把那条用例单独跑一次、再查
        模块属性 —— 与执行顺序无关; 而且断言的是"这个属性属于 gpu_tray 自己",
        所以谁把替身留下都会被逮到, 不限于本类。
        """
        import gpu_tray
        case = TrayDpiAwareness(
            "test_run_tray_declares_dpi_before_building_any_window")
        outcome = case.run()
        self.assertTrue(outcome.wasSuccessful(),
                        f"嵌套跑的那条自己就红了: {outcome.failures} "
                        f"{outcome.errors}")
        self.assertEqual(gpu_tray.enable_dpi_awareness.__module__, "gpu_tray",
                         "enable_dpi_awareness 被替身留下没还原: 之后任何"
                         "直接调它的用例都只会拿到替身的返回值")


class PreferenceSemantics(unittest.TestCase):
    """"已迁移"这个判断本身: 注册表字符串的几种真实写法都要落到同一个答案。"""

    BARE = r"D:\app\heavy.exe"
    FULL = r"D:\app\dgpuapp.exe"
    ADAPTER = r"D:\app\adapter.exe"
    OTHER = r"D:\app\other.exe"

    def test_high_performance_forms(self):
        cases = {
            "GpuPreference=2;": True,        # 本应用与 Windows 设置写的形态
            "GpuPreference=2": True,         # 缺尾分号, 本机实测 3 条
            "SpecificAdapter=10DE&2803&41231458;GpuPreference=2;": True,
            "GpuPreference=1;": False,       # 核显
            "GpuPreference=0;": False,
            "GpuPreference=20;": False,      # 前缀相同但不是 2
            "GpuPreference=1073741824;": False,
            "AutoHDREnable=1;SwapEffectUpgradeEnable=1;": False,
            "": False,
            None: False,
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(gm.is_high_performance(value), expected)

    def test_status_counts_bare_value_as_migrated(self):
        prefs = {self.BARE: "GpuPreference=2", self.FULL: "GpuPreference=2;",
                 self.ADAPTER: "SpecificAdapter=10DE&2803&41231458;"
                               "GpuPreference=1073741824;",
                 self.OTHER: "GpuPreference=1;"}
        saved = gm.list_gpu_prefs
        gm.list_gpu_prefs = lambda: sorted(prefs.items())
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                gm.cmd_status()
        finally:
            gm.list_gpu_prefs = saved
        out = buf.getvalue()
        self.assertIn("已迁移到独显 (2 个)", out)
        self.assertIn(self.BARE, out.split("其他设置")[0])
        self.assertIn(self.OTHER, out.split("其他设置")[1])

    def test_status_says_so_when_the_registry_cannot_be_read(self):
        """打不开注册表时不能反过来说"当前没有任何 GPU 首选项设置"。

        老代码 list_gpu_prefs 打不开键就回 [], cmd_status 把这个空列表
        当成"没设置过" —— 权限被策略挡掉时, 用户看到的是"啥也没有",
        于是以为自己从没迁移过, 而其实只是没读到。
        """
        saved = gm.list_gpu_prefs
        gm.list_gpu_prefs = lambda: None     # 读不到, 和"空的"不是一回事
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                gm.cmd_status()
        finally:
            gm.list_gpu_prefs = saved
        out = buf.getvalue()
        self.assertIn("读不到", out, out)
        self.assertNotIn("当前没有任何 GPU 首选项设置", out,
                         "读不到不能说成没有")

    def test_unset_all_reports_what_it_could_not_clear(self):
        """清不掉的那几项必须点名, 不能只报一个偏小的成功数。

        老代码 print(f"已清除 {len(cleared)} 项。"): 列了 5 项、删掉 2 项,
        用户看到"已清除 2 项"会以为另外 3 项本来就不存在 —— 而那 3 项
        可能正被权限或占用挡着, 没人告诉他是哪几个。
        """
        prefs = {self.BARE: "GpuPreference=2;", self.FULL: "GpuPreference=2;",
                 self.OTHER: "GpuPreference=2;"}
        deleted = []
        saved_list, saved_del = gm.list_gpu_prefs, gm.clear_gpu_preference
        gm.list_gpu_prefs = lambda: sorted(prefs.items())
        gm.clear_gpu_preference = (
            lambda exe: exe != self.OTHER
            and deleted.append(exe) is None)
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                gm.cmd_unset_all(assume_yes=True)
        finally:
            gm.list_gpu_prefs, gm.clear_gpu_preference = saved_list, saved_del
        out = buf.getvalue()
        self.assertIn("2/3", out, out)
        self.assertIn(self.OTHER, out.split("未能清除")[-1],
                      f"失败的那项要点名: {out}")

    def test_set_reports_a_write_failure_instead_of_a_traceback(self):
        """注册表写不进去时该说人话, 不是甩一脸 traceback。"""
        saved = gm.set_gpu_preference
        gm.set_gpu_preference = lambda full: (_ for _ in ()).throw(
            OSError("RegCreateKeyEx failed"))
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                gm.cmd_set([__file__])       # 随便一个真实存在的文件
        finally:
            gm.set_gpu_preference = saved
        out = buf.getvalue()
        self.assertIn("设置失败", out, out)

    def test_set_does_not_claim_success_when_the_value_never_landed(self):
        """写入不抵 OSError ≠ 值落了地。

        §54 给托盘侧 _pref_apply 补了回读, 却把命令行
        --set 遗在原地: 杀软/策略拦在半路时
        RegSetValueExW 也可能不报错, 而用户看到的还是
        "已设置独显" —于是白重启一次程序。
        """
        saved_set, saved_get = gm.set_gpu_preference, gm.get_gpu_preference
        gm.set_gpu_preference = lambda full: None      # "写成了"
        gm.get_gpu_preference = lambda full: None      # 回读: 什么都没有
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                gm.cmd_set([__file__])
        finally:
            gm.set_gpu_preference, gm.get_gpu_preference = saved_set, saved_get
        out = buf.getvalue()
        self.assertIn("设置未生效", out, out)
        self.assertNotIn("已设置独显", out,
                         "回读还不在独显上, 不能报成功")

    def test_set_confirms_the_write_when_the_read_back_agrees(self):
        """反向一面: 回读确认落地时该报成功。

        只写失败方案的测试会把"永远不知可"
        当成能用的改法。
        """
        saved_set, saved_get = gm.set_gpu_preference, gm.get_gpu_preference
        gm.set_gpu_preference = lambda full: None
        gm.get_gpu_preference = lambda full: "GpuPreference=2;"
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                gm.cmd_set([__file__])
        finally:
            gm.set_gpu_preference, gm.get_gpu_preference = saved_set, saved_get
        out = buf.getvalue()
        self.assertIn("已设置独显", out, out)
        self.assertNotIn("未生效", out, out)

    def test_unset_tells_cleared_apart_from_nothing_there_to_clear(self):
        """"清除"的三种结局不能混作一句话。

        clear_gpu_preference 以前只回布尔, 于是"本来就没有这一条"和
        "键打不开/删不掉"共用一句"无设置或清除失败"。前者是陈述事实,
        后者是真失败 —— 用户没法分辨该不该管。按 §53 list_gpu_prefs 的
        老办法分成三态: True 删掉了 / None 本来就没有 / False 真失败。
        """
        saved_clear, saved_get = (gm.clear_gpu_preference,
                                  gm.get_gpu_preference)
        # 回读也得打桩: cmd_unset 现在依赖它判定"清除未生效",
        # 不 mock 就会去摸真注册表, 机器上有没有这条值具数据依赖。
        gm.get_gpu_preference = lambda _f: None
        cases = [(True, "已清除"), (None, "本来就没有"), (False, "清除失败")]
        try:
            for ret, want in cases:
                gm.clear_gpu_preference = lambda _f, r=ret: r
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    gm.cmd_unset([__file__])
                out = buf.getvalue()
                self.assertIn(want, out, "%r 该出现在 %r 里" % (want, out))
                for other, word in cases:
                    if other is not ret:
                        self.assertNotIn(word, out,
                                         "%r 不该和 %r 混在一起" % (word, out))
        finally:
            gm.clear_gpu_preference, gm.get_gpu_preference = \
                saved_clear, saved_get

    def test_unset_does_not_claim_success_when_the_value_survived(self):
        """删除接口说成了 ≠ 值真的没了。

        托盘侧 _pref_apply 早就回读, cmd_unset 一直没有:
        杀软/策略拦下时用户看到"已清除设置", 以为过段
        已经回到核显, 而注册表里那条还在。
        """
        saved_clear, saved_get = gm.clear_gpu_preference, gm.get_gpu_preference
        gm.clear_gpu_preference = lambda full: True                  # "删掉了"
        gm.get_gpu_preference = lambda full: "GpuPreference=2;"      # 回读: 还在
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                gm.cmd_unset([__file__])
        finally:
            gm.clear_gpu_preference, gm.get_gpu_preference = \
                saved_clear, saved_get
        out = buf.getvalue()
        self.assertIn("清除未生效", out, out)
        self.assertNotIn("已清除设置", out,
                         "回读还在独显上, 不能报已清除")

    def test_status_says_nothing_when_nothing_is_migrated(self):
        """没有已迁移项时不该出现"已迁移到独显 (0 个)"这种空标题。

        它读起来像程序在汇报读数, 实际上什么都没说 —— 只有"其他设置"
        那一节有话要说, 那就只打那一节。
        """
        prefs = {self.OTHER: "GpuPreference=1;", self.BARE: ""}
        saved = gm.list_gpu_prefs
        gm.list_gpu_prefs = lambda: sorted(prefs.items())
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                gm.cmd_status()
        finally:
            gm.list_gpu_prefs = saved
        out = buf.getvalue()
        self.assertNotIn("已迁移到独显", out)
        self.assertIn("其他设置 (2 个)", out)
    def test_tray_panel_uses_the_same_rule(self):
        """面板上那个"已迁移"标记必须和循环里的判定同源, 否则两处会分叉。"""
        import gpu_tray

        class Fake:
            def __init__(self):
                self._pref_cache = {}
                self._pref_ts = 0.0

        saved = gpu_tray.get_gpu_preference
        gpu_tray.get_gpu_preference = {"a": "GpuPreference=2",
                                       "b": "GpuPreference=1;"}.get
        try:
            self.assertTrue(gpu_tray.TrayApp._pref_of(Fake(), "a"))
            self.assertFalse(gpu_tray.TrayApp._pref_of(Fake(), "b"))
        finally:
            gpu_tray.get_gpu_preference = saved

    def test_clear_only_dgpu_removes_bare_value_too(self):
        prefs = {self.BARE: "GpuPreference=2", self.FULL: "GpuPreference=2;",
                 self.ADAPTER: "SpecificAdapter=10DE&2803&41231458;"
                               "GpuPreference=1073741824;",
                 self.OTHER: "GpuPreference=1;"}
        deleted = []
        saved_list, saved_del = gm.list_gpu_prefs, gm.clear_gpu_preference
        gm.list_gpu_prefs = lambda: sorted(prefs.items())
        gm.clear_gpu_preference = lambda exe: deleted.append(exe) is None
        try:
            cleared = gm.clear_all_gpu_prefs(only_dgpu=True)
        finally:
            gm.list_gpu_prefs, gm.clear_gpu_preference = saved_list, saved_del
        self.assertEqual(set(cleared), {self.BARE, self.FULL})
        self.assertNotIn(self.ADAPTER, cleared, "别人钉的特定独显不该被清掉")
        self.assertNotIn(self.OTHER, cleared)


class ModeDisplay(unittest.TestCase):
    """模式名只有一个来源, 面板顶部要显示生效中的那一个。"""

    SNAP = {"util_by_pid": {}, "gpu_all_by_pid": {}, "dgpu_util_by_pid": {},
            "shared_by_pid": {}, "dedicated_by_pid": {}, "igpu_luids": set(),
            "dgpu_luids": set(), "kind_cache": {}, "mode": "saver",
            "threshold": 40.0, "power_saver_auto": True, "on_battery": False}

    def test_mode_names(self):
        for mode, want in (("performance", "性能"), ("saver", "省电"),
                           ("smart", "智能"), (None, "智能")):
            with self.subTest(mode=mode):
                self.assertEqual(gm.mode_text(mode), want)

    def test_panel_shows_mode_threshold_and_auto_switch(self):
        html = gm.panel_html(self.SNAP, {})
        self.assertIn("省电", html)
        self.assertIn("40", html)
        self.assertIn("自动切回 开", html)

    def test_panel_rows_are_ordered_like_the_cli_list(self):
        """行序要跟 --list 一个口径: 按 GPU%/显存最大值排。"""
        snap = dict(self.SNAP)
        snap["gpu_all_by_pid"] = {100: 64.6, 200: 5.0}
        snap["util_by_pid"] = {100: 0.0, 200: 5.0}
        snap["shared_by_pid"] = {100: 4 * 1024 * 1024, 200: 6 * 1024 * 1024}
        snap["pid_names"] = {100: "heavy.exe", 200: "light.exe"}
        html = gm.panel_html(snap, {})
        order = re.findall(r"<td class=pid>(\d+)</td>", html)
        self.assertEqual(order, ["100", "200"],
                         "64.6% 那行必须排在 5% 前面, 哪怕它的核显% 是 0")

    def test_panel_marks_the_battery_override(self):
        """电池下生效阈值换了数, 面板得说清这个数不是配置里那个。"""
        html = gm.panel_html({**self.SNAP, "mode": "smart",
                              "threshold": 55.0, "power_saver_auto": False,
                              "on_battery": True}, {})
        self.assertIn("电池", html)
        self.assertIn("55", html)


class TrayModeDisplay(unittest.TestCase):
    """托盘 tooltip: 不点开面板、不右键菜单, 悬停就该看到生效策略。"""

    def _title(self, snap):
        import threading
        import gpu_tray

        class Fake:
            paused = False
            monitor_dead = False
            _title_base = ""

            def __init__(self):
                self.lock = threading.Lock()
                self.snapshot = None
                self.icon = type("I", (), {"title": "", "icon": None})()

            _gpu_name = gpu_tray.TrayApp._gpu_name
            _refresh_title = gpu_tray.TrayApp._refresh_title

        f = Fake()
        gpu_tray.TrayApp._on_sample(f, {
            "util_by_pid": {7: 12.0}, "gpu_all_by_pid": {},
            "dgpu_util_by_pid": {}, "shared_by_pid": {},
            "dedicated_by_pid": {}, "igpu_luids": set(),
            "dgpu_luids": set(), "kind_cache": {}, **snap})
        return f.icon.title

    def test_tooltip_names_the_effective_mode(self):
        title = self._title({"mode": "saver", "threshold": 40.0,
                             "power_saver_auto": True, "on_battery": False})
        self.assertIn("省电", title)
        self.assertIn("40", title)

    def test_tooltip_shows_battery_override(self):
        self.assertIn("电池", self._title({"mode": "smart", "threshold": 55.0,
                                           "power_saver_auto": True,
                                           "on_battery": True}))

    def test_tooltip_shows_dgpu_temp_when_known(self):
        """Web 面板的显卡行有"独显温度", 托盘 tooltip 不能望着空栏。

        on_sample 钩子快照原先不带 dgpu_temp, 托盘想显示也没有数据源;
        现在键补齐了, 悬停就该和 Web 用同一份数、同一句文案。
        """
        title = self._title({"mode": "saver", "threshold": 40.0,
                             "power_saver_auto": False, "on_battery": False,
                             "dgpu_temp": 61})
        self.assertIn("独显温度: 61°C", title)

    def test_tooltip_hides_temp_when_nvml_is_unavailable(self):
        """读不到温度(NVML 不在/非 N 卡)时不能显示 0°C 或 "None"。"""
        title = self._title({"mode": "saver", "threshold": 40.0,
                             "power_saver_auto": False, "on_battery": False,
                             "dgpu_temp": None})
        self.assertNotIn("独显温度", title)

    def test_a_huge_adapter_name_does_not_kill_the_whole_tooltip(self):
        """szTip 是 TCHAR[128]: 超长的话整条提示不显示, 不是被截断。

        显卡名一长, 占用率和生效策略这些真要看的会被名字一起顶出
        窗口外 —— 那时候要砍的是名字那一行, 不是把提示整个丢掉。
        """
        long_a = "Intel(R) UHD Graphics " + "X" * 70
        long_b = "NVIDIA GeForce RTX " + "Y" * 70
        import gpu_tray
        snap = {"mode": "saver", "threshold": 40.0,
                "power_saver_auto": True, "on_battery": True,
                "igpu_luids": {"L1"}, "dgpu_luids": {"L2"},
                "gpu_all_by_pid": {}, "shared_by_pid": {},
                "dedicated_by_pid": {},
                "kind_cache": {"L1": ("igpu", long_a),
                                "L2": ("dgpu", long_b)}}

        class Fake:
            paused = True
            monitor_dead = False
            _title_base = ""
            _refresh_title = gpu_tray.TrayApp._refresh_title
            _gpu_name = gpu_tray.TrayApp._gpu_name

            def __init__(self):
                self.lock = threading.Lock()
                self.snapshot = None
                self.icon = type("I", (), {"title": "", "icon": None})()

        f = Fake()
        gpu_tray.TrayApp._on_sample(f, {"util_by_pid": {7: 12.0}, **snap})
        self.assertLessEqual(len(f.icon.title), gpu_tray._TIP_MAX,
                             "szTip 上限是 127 字符")
        for must in ("核显占用", "省电", "已暂停"):
            self.assertIn(must, f.icon.title)

    def test_surviving_temp_outlives_a_long_adapter_name(self):
        """温度要排在卡名那一行之前: 名字再长也该砍名字, 不能砍温度。"""
        long_a = "Intel(R) UHD Graphics " + "X" * 70
        long_b = "NVIDIA GeForce RTX " + "Y" * 70
        import gpu_tray
        snap = {"mode": "saver", "threshold": 40.0,
                "power_saver_auto": True, "on_battery": True,
                "igpu_luids": {"L1"}, "dgpu_luids": {"L2"},
                "gpu_all_by_pid": {}, "shared_by_pid": {},
                "dedicated_by_pid": {}, "dgpu_temp": 61,
                "kind_cache": {"L1": ("igpu", long_a),
                               "L2": ("dgpu", long_b)}}

        class Fake:
            paused = True
            monitor_dead = False
            _title_base = ""
            _refresh_title = gpu_tray.TrayApp._refresh_title
            _gpu_name = gpu_tray.TrayApp._gpu_name

            def __init__(self):
                self.lock = threading.Lock()
                self.snapshot = None
                self.icon = type("I", (), {"title": "", "icon": None})()

        f = Fake()
        gpu_tray.TrayApp._on_sample(f, {"util_by_pid": {7: 12.0}, **snap})
        self.assertLessEqual(len(f.icon.title), gpu_tray._TIP_MAX,
                             "szTip 上限是 127 字符")
        self.assertIn("独显温度: 61", f.icon.title,
                      "名字一长就把温度整段顶出去了")
        self.assertIn("...", f.icon.title, "该被截断的是名字那一行")



class TrayConfigWrite(unittest.TestCase):
    """托盘切模式要真的落盘, 且不能把 config.json 里别的键写丢。"""

    def setUp(self):
        import gpu_tray
        self.tray = gpu_tray
        self.dir = tempfile.mkdtemp(prefix="gpumig-tray-")
        self.path = os.path.join(self.dir, "config.json")
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"threshold_percent": 20.0,
                       "hotkeys": {"panel": "ctrl+alt+g"},
                       "ignore_processes": ["old.exe"]}, f)
        self.app = object.__new__(gpu_tray.TrayApp)
        self.app.config_path = self.path

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_mode_switch_persists_and_keeps_other_keys(self):
        self.app._apply_mode("saver", 40, True)
        cfg = gm.read_json_dict(self.path)
        self.assertEqual(cfg["mode"], "saver")
        self.assertEqual(cfg["threshold_percent"], 40)
        self.assertTrue(cfg["power_saver_auto"])
        self.assertEqual(cfg["ignore_processes"], ["old.exe"])
        self.assertEqual(cfg["hotkeys"], {"panel": "ctrl+alt+g"})

    def test_menu_label_reads_back_what_was_written(self):
        self.app._apply_mode("performance", 10, False)
        self.assertEqual(self.app._mode_text(), "性能")

    def test_smart_mode_leaves_untouched_knobs_alone(self):
        """智能模式只改 mode, 阈值和用户自己填过的热键不该被顺手重写。"""
        self.app._apply_mode("smart", None, None)
        cfg = gm.read_json_dict(self.path)
        self.assertEqual(cfg["mode"], "smart")
        self.assertEqual(cfg["threshold_percent"], 20.0)

    def test_mode_switch_creates_a_missing_config(self):
        """还没有 config.json 时切模式也得存下来。

        这是本次改动唯一的外部可见差异: 旧实现读不到文件就 except OSError
        静默 return, 全新安装点菜单上任何模式都不会落盘, 而且看不出来。
        """
        os.remove(self.path)
        self.app._apply_mode("saver", 40, True)
        self.assertEqual(gm.read_json_dict(self.path),
                         {"mode": "saver", "threshold_percent": 40,
                          "power_saver_auto": True})

    def test_mode_switch_does_not_clobber_a_corrupt_config(self):
        broken = '{"threshold_percent": 20.0, "hotkeys": '
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(broken)
        self.app._apply_mode("saver", 40, True)
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(f.read(), broken)

    def test_settings_num_reports_the_fields_it_refused(self):
        """填的不是数字, 得让 save() 知道是哪几格, 好去跟用户说。

        旧行为是静默延用当前生效值, 标题还说"已保存" ——
        用户以为存进去了, 其实那格还是旧值。
        """
        class _V:
            def __init__(self, v):
                self._v = v

            def get(self):
                return self._v

        cfg = dict(gm.DEFAULT_CONFIG)
        bad = []
        got = self.tray.TrayApp._settings_num(
            _V("很高"), cfg, "threshold_percent", float, bad)
        self.assertEqual(got, cfg["threshold_percent"])
        self.assertEqual(bad, ["threshold_percent"])
        # 填对了就不该记名, 否则标题会平白多一句
        ok = []
        self.assertEqual(
            self.tray.TrayApp._settings_num(_V("33"), cfg,
                                            "threshold_percent", float, ok),
            33.0)
        self.assertEqual(ok, [])
        # 不传 bad(老调用方式)照旧能用
        self.assertEqual(
            self.tray.TrayApp._settings_num(_V("7788"), cfg,
                                            "web_port", int), 7788)

    def test_the_save_button_names_the_fields_it_refused(self):
        """点了保存却没说哪格没生效, 等于让用户对着空气猜。"""
        body = inspect.getsource(self.tray.TrayApp._settings_build)
        self.assertIn("bad = []", body)
        for key in ("v_thr", "v_vram", "v_bthr", "v_temp", "v_int", "v_port"):
            self.assertIn(key + ", cfg,", body)
            # 五个数字项都得把 bad 传进去
        self.assertEqual(body.count(", bad)"), 6,
                         "每个数字项都要报上自己被拒的键名")
        self.assertIn("仍用原值", body)
        self.assertIn("SETTINGS_LABELS", body)

    def test_settings_labels_cover_the_numeric_fields(self):
        """点名要用设置窗里的中文行名, 不能拿 config.json 的键名搪塞。"""
        for key in ("threshold_percent", "vram_threshold_mb",
                    "battery_threshold_percent", "temp_limit",
                    "interval_seconds", "web_port"):
            self.assertIn(key, gm.SETTINGS_LABELS)
        # 行名就是用户在设置窗里看到的文字
        self.assertEqual(gm.SETTINGS_LABELS["threshold_percent"], "迁移阈值 %")


class SettingsWindowFitsItsOwnFrame(unittest.TestCase):
    u"""设置窗的保存键不许被 pack 压成 1px。

    460x420 那个老尺寸装不下自己的内容: 6 行输入 + 4 个勾选 +
    两个 4 行名单 = 406, 而 pady 8x2 与保存键之外只剩 358。
    expand 的 grid 一超预算, pack 就压后声明的元素 —— 保存键
    实测只剩 1px 高, 用户看得见标题、看不见也点不到"保存"。
    主面板在 470 那档上踩过同一个坑(见 _default_ui 的注释),
    这里按同一个办法收口: 窗高提到 440。
    """

    def _build(self, geom, pitch, texth):
        u"""按设置窗真实的那套参数重建一个同款窗。

        ipady 由 gpu_tray._row_ipady 现算, 不在这里写死: 写死过
        一次, 源码改了测试还按老值建, 绿灯常亮什么也没守。
        """
        import tkinter as _tk
        import gpu_tray as gt
        root = _tk.Tk()
        # 先把运行期字体装上: _ctl_h 量的是**当前字体**下的自然高度。
        # 不装的话 Label 是 23, 而 _settings_build 里带 _FONT_UI 是
        # 22 —— 替身按 23 算 ipady, 量的是改之前的布局, 绿灯常亮。
        gt._rebuild_fonts()
        root.geometry(geom)
        grid = _tk.Frame(root)
        # 与 _settings_build 同一套: 表单框不 expand(§169)。expand
        # 的框会吞掉窗高保底的松弛, 把「最后一行 -> 保存键」那一段撑
        # 成一个洞(实测 44px), 见
        # test_neither_dialog_form_frame_eats_the_button_gap。
        grid.pack(fill="both",
                  padx=gt._DIALOG_PAD_X, pady=gt._DIALOG_PAD_Y)
        labels = ["迁移阈值 %", "显存阈值 MiB", "电池阈值 %",
                  "温度提醒 °C", "采样周期 秒", "Web 端口(0关)"]
        cbs = ["自动重启迁移的进程", "迁移前弹窗确认",
               "低负载自动切回核显", "启用内置排除名单"]
        # 与 _settings_build 同一套: 目标行高写在控件的 ipady 上,
        # 不给 grid pady。每种控件按自己的自然高度算, 探针与控件带
        # 同一个 font= —— 两边不一致的话算出来的 ipady 补不出目标行距。
        lbl_ipady = gt._row_ipady(gt._ctl_h(grid, _tk.Label, text="x",
                                             anchor="w", font=gt._FONT_UI))
        entry_ipady = gt._row_ipady(gt._ctl_h(grid, _tk.Entry, width=10,
                                              font=gt._FONT_UI))
        cb_ipady = gt._row_ipady(gt._ctl_h(grid, _tk.Checkbutton,
                                           text="x", font=gt._FONT_UI))
        r = 0
        for lb in labels:
            _tk.Label(grid, text=lb, anchor="w", font=gt._FONT_UI).grid(
                row=r, column=0, sticky="w", ipady=lbl_ipady)
            _tk.Entry(grid, width=10, font=gt._FONT_UI).grid(
                row=r, column=1, sticky="w", ipady=entry_ipady)
            r += 1
        cb_widgets = []
        for i, t in enumerate(cbs):
            cb = _tk.Checkbutton(grid, text=t, variable=_tk.BooleanVar(),
                                 font=gt._FONT_UI)
            cb.grid(row=r + i, column=0, columnspan=2, sticky="w",
                    ipady=cb_ipady)
            cb_widgets.append(cb)
        # 与 _settings_build 同一套: 两处区块间隙各占一整行, 由
        # rowconfigure(minsize=) 钉死。空 grid 行不产间距 —— 原来
        # 这里写的是 r2 = r + 4 之后 r3 = r2 + 5, 指望着跳过空行就
        # 出来 4px, 实测 gap = 0(源码与替身一起贴在一起)。
        r2 = r + 4
        grid.rowconfigure(r2, minsize=gt._FORM_BLOCK_GAP)
        r2 += 1
        t_games = _tk.Text(grid, width=30, height=texth,
                          font=gt._FONT_UI)
        t_games.grid(row=r2, column=1, sticky="w")
        _tk.Label(grid, text="游戏名单(每行一个)", anchor="w",
                  font=gt._FONT_UI).grid(
            row=r2, column=0, sticky="nw", ipady=lbl_ipady)
        r2 += 1
        grid.rowconfigure(r2, minsize=gt._FORM_BLOCK_GAP)
        r2 += 1
        t_excl = _tk.Text(grid, width=30, height=texth,
                         font=gt._FONT_UI)
        t_excl.grid(row=r2, column=1, sticky="w")
        _tk.Label(grid, text="排除名单(每行一个)", anchor="w",
                  font=gt._FONT_UI).grid(
            row=r2, column=0, sticky="nw", ipady=lbl_ipady)
        btn = _tk.Button(root, text="保存 (热重载立即生效)",
                         font=gt._FONT_UI)
        btn.pack(pady=gt._DIALOG_PAD_Y)
        root.update()
        # 区块间隙要量「上一条底边到下一条顶边」, 所以把名单 Text 与
        # 最后一个勾选一起交出去。
        refs = {"games": t_games, "excl": t_excl,
                "last_cb": cb_widgets[-1]}
        return root, grid, btn, refs

    def _real_params(self):
        u"""几何与间距参数全部从源码/模块抓, 不许在这里写死。

        写死过一次: 上一轮把 pady 从 1 改回 2, 测试替身还按
        pady=1 建窗, 于是测的是改之前的布局 —— 绿灯常亮,
        什么也没守。
        """
        import gpu_tray as gt
        body = inspect.getsource(gt.TrayApp._settings_build)
        # §184: geometry 从字面量 "460x536" 改成 "460x%d" %
        # _SETTINGS_MIN_H(窗高按内容现算, 保底那个数才是账面上的),
        # 所以这里抠常量而不是抠字符串里的数字 —— 与这个 helper
        # 自己的原则一致: 参数从模块抓, 不在测试里写死。
        self.assertTrue(hasattr(gt, "_SETTINGS_MIN_H"),
                        "设置窗窗高保底没有命名常量了?")
        self.assertIn('root.geometry("460x%d" % _SETTINGS_MIN_H)',
                      body,
                      "设置窗的初始 geometry 又写死成字面量了: "
                      "它必须来自 _SETTINGS_MIN_H, 否则保底与账面"
                      "会各说一套")
        geom = "460x%d" % gt._SETTINGS_MIN_H
        # 右括号不能要: Text 现在长这样 tk.Text(grid, width=30,
        # height=3, font=_FONT_UI), 参数后面还有别的。
        th = re.search(r'tk\.Text\(grid, width=30, height=(\d+)', body)
        self.assertIsNotNone(th, "名单 Text 的高度不是字面量, 量不了")
        # 行距不再抓字面量 pady: 它现在是 _row_ipady(...) 按控件高度
        # 算的, 源码里没有数字可抓。抓常量本身, 替身用同一个函数
        # 重算 —— 两边各算各的话守的是改之前的布局。
        self.assertTrue(hasattr(gt, "_FORM_ROW_PITCH"),
                        "设置窗行距没有命名常量了?")
        return geom, gt._FORM_ROW_PITCH, int(th.group(1))

    def test_the_save_button_is_not_squeezed_flat(self):
        u"""满高度才算数: 18px 那种是被压过的, 不是正常按钮。"""
        import gpu_tray as gt
        geom, pitch, texth = self._real_params()
        root, grid, btn, _refs = self._build(geom, pitch=pitch, texth=texth)
        try:
            want = btn.winfo_reqheight()
            got = btn.winfo_height()
            self.assertEqual(
                got, want,
                f"保存键只要 {got}px(要 {want}px): 设置窗高度 "
                f"{geom} 装不下内容, pack 把它压平了")
            # 预算式里的三个数全部接回常量(原来是裸 32 / want / 16):
            #   窗高 - 表单框上下 pady(_DIALOG_PAD_Y x2)
            #        - 保存键自己 - 保存键上下 pady(_DIALOG_PAD_Y x2)
            # §184 之后窗高按内容现算, 余量正好是 0 —— 所以判据从
            # "严格小于"改成"装得下"(<=)。严格小于在零余量下会假红,
            # 而零余量恰恰是本轮想要的结果: 多一个像素都会沉到保存键
            # 下方, 把下边距撑得比上边距宽。
            budget = (int(geom.split("x")[1])
                      - 2 * gt._DIALOG_PAD_Y - want
                      - 2 * gt._DIALOG_PAD_Y)
            self.assertLessEqual(
                grid.winfo_reqheight(), budget,
                "grid 请求高 %d 超过窗子给它的预算 %d, 按钮迟早被压"
                % (grid.winfo_reqheight(), budget))
        finally:
            root.destroy()

    def test_the_old_geometry_squeezed_the_button_flat(self):
        u"""反面对照: 老参数(pady=2 + 名单 4 行)在任何相近窗高下
        都把保存键压成 1~2px。

        没有这条, 上面那条可能只是因为 Tk 这次心情好; 也用来钉住
        "光提窗高不管用、pady 和名单行数得一起收"这个结论。
        """
        for h in (420, 430, 440, 450, 460):
            root, grid, btn, _refs = self._build(f"460x{h}", pitch=2, texth=4)
            try:
                self.assertLess(
                    btn.winfo_height(), btn.winfo_reqheight(),
                    f"老参数在 460x{h} 下按钮居然满高? 那这个坑是假的")
            finally:
                root.destroy()

    def test_the_two_list_blocks_are_separated(self):
        u"""两段名单之间必须有 _FORM_BLOCK_GAP, 不能贴在一起。

        设置窗的「勾选区 -> 游戏名单 -> 排除名单」三段原来是靠跳过
        空 grid 行分隔的(r2 = r + 4 之后 r2 += 5)。空行不产间距:
        没有控件、也没有 rowconfigure(minsize=) 的 grid 行高度是 0
        —— 实测两段名单贴在一起(排除名单 Label 顶边减游戏名单 Text
        底边 = 0), 名单文本与下一个 Label 的文字挤在同一条视觉线上。
        git log -S 证明这两个偏移量都来自最初提交 9bc4de0, 从没生效
        过: 当时每一行都带 pady=2, 间隙是控件自己的 2+2 凑出来的;
        §155 把 pady 换成 ipady 之后那 4px 消失, 是本轮行距工作
        自己引入的回退, 不是历史遗留。

        这条量的是真渲染(全套测试里少见的建真 Tk 的量法, 与
        TrayPanelStatusFloor 那张纵向账同一套)。
        """
        import gpu_tray as gt
        geom, pitch, texth = self._real_params()
        root, grid, btn, refs = self._build(geom, pitch=pitch, texth=texth)
        try:
            gap = gt._FORM_BLOCK_GAP
            mid = (refs["excl"].winfo_y()
                   - (refs["games"].winfo_y()
                      + refs["games"].winfo_height()))
            self.assertEqual(
                mid, gap,
                "游戏名单底边到排除名单顶边只有 %dpx(要 %dpx): 两段名单"
                "贴在一起 —— 空 grid 行不产间距, 间隙必须写在"
                "rowconfigure(minsize=) 上" % (mid, gap))
            head = (refs["games"].winfo_y()
                    - (refs["last_cb"].winfo_y()
                       + refs["last_cb"].winfo_height()))
            self.assertEqual(
                head, gap,
                "最后一个勾选底边到游戏名单顶边是 %dpx(要 %dpx): 两处"
                "间隙不对称, 表单会读成名单与勾选连成一片"
                % (head, gap))
            # 两处间隙各占一整行, 且这一行真的被 minsize 撑起来了
            grow = refs["games"].grid_info()["row"]
            erow = refs["excl"].grid_info()["row"]
            self.assertEqual(erow - grow, 2,
                             "两段名单之间应该正好隔着一个间隙行, 实际"
                             "隔 %d 行" % (erow - grow - 1))
            for row in (grow - 1, erow - 1):
                self.assertEqual(
                    grid.grid_bbox(1, row)[3], gap,
                    "间隙行 %d 高 %d(要 %d): 空 grid 行不产间距, 这一行"
                    "没有 rowconfigure(minsize=) 盯着"
                    % (row, grid.grid_bbox(1, row)[3], gap))
        finally:
            root.destroy()

    def test_the_form_block_gap_is_nailed_down_in_code(self):
        u"""两处间隙必须在源码里写成 rowconfigure(minsize=_FORM_BLOCK_GAP)。

        真渲染那条量的是**替身**, 所以它抓不到只发生在源码里的结构
        改动: 替身照旧建, 量出来照旧是 4px, 绿灯常亮。变异验证实测
        跑掉两条 —— 给名单 Text 加 pady=(0, _FORM_BLOCK_GAP)(与那一行
        叠成 8px)、把 r2 += 1 写成 r2 += 2(多一个空行, 高度 0, 不产
        间距还让人以为有)。所以这一层静态的一个个钉死:
          * 行号推进只能是「起行 + 三次 +1」;
          * rowconfigure 必须紧跟一次 r2 推进, 且钉在 r2 上
            (挂在已经有 32px 控件的那一行, minsize 只是个下限, 空转);
          * 名单 Text 的 grid 调用不许带 pady —— 间隙只许有一个属主,
            与 _CTL_GAP / _BLOCK_GAP 同一个「只声明一份」的约定。
        """
        import inspect as _inspect
        import gpu_tray as gt
        src = _inspect.getsource(gt)
        self.assertIn("_FORM_BLOCK_GAP = ", src,
                      "_FORM_BLOCK_GAP 没有命名常量了?")
        # §176: 区块间隙改成行距的一半。比例是这条规矩的正文: 写成 15 或
        # 17 都是在按感觉调数, 而行距一改(_FORM_ROW_PITCH)这个数必须跟着走。
        self.assertEqual(
            gt._FORM_BLOCK_GAP * 2, gt._FORM_ROW_PITCH,
            "_FORM_BLOCK_GAP=%d 不是 _FORM_ROW_PITCH=%d 的一半: 段落间隙"
            "必须跟着行距走(AIDA64 量到行 7 / 段 15, 约半个行距)"
            % (gt._FORM_BLOCK_GAP, gt._FORM_ROW_PITCH))
        # §177: 面板的 _BLOCK_GAP 也提到 16, 于是两边现在是同一个数 ——
        # 不是"不巧相等", 是同一把尺的同一个输出: _ROW_H 与
        # _FORM_ROW_PITCH 都是 32, 一半就是 16。§176 当时钉的是
        # "表单必须大于面板的 4px"(防回退成两边一个 4), 那个方向由
        # PanelBlockGapBeatsTableRowGap 接管; 这里改钉"相等", 回退成
        # 两个不同的数(比如表单 16 / 面板 12)同样当场红。
        self.assertEqual(
            gt._FORM_BLOCK_GAP, gt._BLOCK_GAP,
            "_FORM_BLOCK_GAP=%d 与 _BLOCK_GAP=%d 不是一个数: 表格行高与"
            "表单行距同为 32(全程序一把尺), 区块间隙必须同为行距的一半"
            % (gt._FORM_BLOCK_GAP, gt._BLOCK_GAP))
        body = _inspect.getsource(gt.TrayApp._settings_build)
        code = [l for l in body.splitlines()
                if not l.lstrip().startswith("#")]
        pinned = [l for l in code if "minsize=_FORM_BLOCK_GAP" in l]
        self.assertEqual(
            len(pinned), 2,
            "设置窗里显式声明区块间隙的应该正好两处(勾选->游戏名单, "
            "游戏名单->排除名单), 实际 %d 处: %s"
            % (len(pinned), [l.strip()[:50] for l in pinned]))
        for l in pinned:
            self.assertIn(
                "grid.rowconfigure(", l,
                "区块间隙必须由 rowconfigure(minsize=) 撑着, 不是 "
                "pady/ipady: %r" % l.strip()[:50])
        # 行号推进只能是「起行 + 三次 +1」: 两处间隙各占一整行, 而且
        # 只能各占一行。写成 +2 / +5 都是在拿空行当间隙 —— 多出来的
        # 那些行高度是 0, 一个像素都不产, 只让读代码的人以为有间距。
        steps = [l.strip() for l in code
                 if l.strip().startswith("r2 =")
                 or l.strip().startswith("r2 +=")]
        self.assertEqual(
            steps, ["r2 = r + 4", "r2 += 1", "r2 += 1", "r2 += 1"],
            "名单段的行号推进必须是「起行 + 三次 +1」(两处间隙各占一整行), "
            "实际 %s: 多一个空行不产间距, 少一个就把名单贴回上一块"
            % steps)
        # rowconfigure 必须紧跟一次 r2 推进: 它声明的是刚空出来的那一行。
        # 挂在别处(比如勾选那一行)minsize 是空转 —— 那一行已经有 32px
        # 的控件, minsize 只是个下限, 拦不住什么。
        # 间隙那一行不许写裸数字: 常量是唯一的属主。写死一次就会出现
        # 第二个属主, 改 _FORM_BLOCK_GAP 不牵动它 —— 与 §162-165 清裸
        # 数字是同一个理由。
        for l in code:
            if "grid.rowconfigure(" not in l:
                continue
            self.assertIn(
                "minsize=_FORM_BLOCK_GAP", l,
                "rowconfigure 必须用 _FORM_BLOCK_GAP, 不许写裸数字: %r"
                % l.strip())
        for k, l in enumerate(code):
            if "minsize=_FORM_BLOCK_GAP" not in l:
                continue
            self.assertRegex(
                l, r"grid\.rowconfigure\(r2, minsize=_FORM_BLOCK_GAP\)",
                "区块间隙必须钉在 r2 这一行上: %r" % l.strip())
            self.assertTrue(
                k and code[k - 1].strip().startswith("r2"),
                "rowconfigure 前面必须紧跟一次 r2 推进(它声明的是刚空出来"
                "的那一行), 实际上一行是 %r" % code[k - 1].strip())
        # 间隙只许有一个属主: 那一整行。在名单 Text 上再写一份 pady,
        # 两处会叠成 8px; 而真渲染量的是替身, 源码里多出来的这一份
        # 它看不见。
        for m in re.finditer(r"t_(?:games|excl)\.grid\(([^)]*)\)", body):
            self.assertNotIn(
                "pady=", m.group(1),
                "名单 Text 的 grid 调用不许带 pady: %r —— 区块间隙已经由"
                " rowconfigure 那一整行声明了, 再写一份会叠成双倍"
                % m.group(1))

class DialogsHaveSymmetricTopAndBottomPad(unittest.TestCase):
    u"""两个对话框的上下留白必须一样宽(§184)。

    改之前真渲染实测:

    | 窗 | 上边距 | 下边距 | 差 |
    |---|---|---|---|
    | 设置窗 460x536 | 8 | 28 | 20 |
    | 详情窗 520x320 | 8 | 12 | 4 |

    上边距是 _DIALOG_PAD_Y(8), 下边距却是它加上「窗高减内容」的松弛。
    病因不是 pady 写错了 —— 两处 pack 的 pady 都是对称的 8/8 —— 而是
    **窗高写死成一个比内容大的数**, 而表单框不 expand(§169 的决定):
    pack 把用不掉的像素全留给最后声明的那个控件下方, 于是松弛一律沉到
    按钮下面。设置窗 536 比内容 516 多 20, 详情窗保底 320 比内容 316
    多 4, 两个窗因此各歪一截。

    §169 只做了「表单框不 expand」这一半: 那一步把松弛从「按钮上方」
    挪到了「按钮下方」(否则视觉间隙被撑成 44px 的一个洞), 并没有消掉
    它。另一半是窗高本身不留多余 —— 详情窗收尾早就按 reqheight 现算
    (§169), 但它的保底数 320 仍比常规形态大 4px; 设置窗连现算都没有。

    为什么是缺陷而不是"紧凑":
    - 同一个窗上下留白差 20px, 用户看到的是保存键像贴在窗底、上面却空
      着一截。反编译 AIDA64 Engineer 5.20 的二进制 DFM 里那个 790x503
      的结果窗体内容区四边内边距是同一个数(7px), 没有哪一边另算(§159)。
    - 两个对话框之间也不一致(28 vs 12), 来回切换时底边不在同一条横线上。
    - 那段注释还写着"键下方 20px", 与实测 28px 不符: 它把「窗高减内容」
      当成了「键到窗底」, 漏了保存键自己那份下 pady。账目说谎比布局歪
      更难发现 —— 读代码的人会以为已经量过了。

    三层守卫:
    1. 静态: 两个窗的初始 geometry 都来自各自的保底常量; 两个窗都有
       「按 reqheight 现算」的收尾循环; 保底常量等于各自的账面高度。
    2. 真渲染: 两个窗都真建一次, 量「表单框顶边」与「窗底减按钮底边」
       必须都等于 _DIALOG_PAD_Y, 且彼此相等; 顺带钉窗高不留松弛
       (winfo_height == winfo_reqheight)与按钮没被压平。
    3. 漂移: 换宽一截的字体重建, 上下仍对称 —— 对称性来自「窗高跟着
       内容走」, 不来自某个字体下恰好凑巧的像素数。
    """

    def setUp(self):
        import gpu_tray
        self.tray = gpu_tray

    def _build_settings(self, font=None):
        u"""真建一次设置窗, 返回 (root, win, frm, btn)。

        与 SettingsListKeyValueGap._build 同一套取舍: config.json 写临时
        目录(addCleanup 收尸), 字体在 finally 里还原, 不调
        _apply_fluent_theme()(它内部会再跑一次 _rebuild_fonts(), 会把
        替身字体冲掉)。
        """
        import json as _json
        import tkinter as _tk
        tmp = tempfile.mkdtemp(prefix="gpumig_p184_")
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = os.path.join(tmp, "config.json")
        with io.open(cfg, "w", encoding="utf-8") as fh:
            _json.dump({"threshold_percent": 40,
                        "game_processes": ["game.exe"],
                        "exclude_processes": ["chat.exe"]}, fh)
        root = _tk.Tk()
        saved = self.tray._FONT_UI
        try:
            if font is None:
                self.tray._rebuild_fonts()
            else:
                self.tray._FONT_UI = font
            app = object.__new__(self.tray.TrayApp)
            app._ui_root = root
            app._ui_windows = 0
            app._settings_open = False
            app.config_path = cfg
            app._settings_build()
            for _ in range(6):
                root.update_idletasks()
            root.update()
            wins = [w for w in root.winfo_children()
                    if isinstance(w, _tk.Toplevel)]
            self.assertTrue(wins, "设置窗没建出来, 后面全是空转")
            win = wins[-1]
            frm = next(c for c in win.winfo_children()
                       if isinstance(c, _tk.Frame)
                       and c.pack_info().get("padx")
                       == self.tray._DIALOG_PAD_X)
            btn = next(c for c in win.winfo_children()
                       if isinstance(c, _tk.Button))
        finally:
            self.tray._FONT_UI = saved
        return root, win, frm, btn

    def _build_detail(self, font=None):
        u"""真建一次详情窗, 返回 (root, win, frm, btnrow)。

        与 DetailKeyValueGap._build_detail 同一套: pid_to_name 打桩,
        finally 里连字体一起还原。
        """
        import tkinter as _tk
        root = _tk.Tk()
        saved = (self.tray._FONT_UI, self.tray._FONT_UI_BOLD,
                 self.tray.pid_to_name)
        if font is None:
            self.tray._rebuild_fonts()
        else:
            self.tray._FONT_UI = font
            self.tray._FONT_UI_BOLD = (font[0], font[1], "bold")
        self.tray.pid_to_name = lambda _pid: ("x", "C:/x.exe")
        try:
            app = object.__new__(self.tray.TrayApp)
            app._ui_root = root
            app._ui_windows = 0
            app.snapshot = {"util_by_pid": {1: 1.0},
                            "pid_names": {1: "x"}}
            app._pref_status = lambda _full: "x"
            app._detail_build(1, ["x", 1, "1%", "1%", "0%",
                                  "0", "0", "x"])
            for _ in range(6):
                root.update_idletasks()
            root.update()
            wins = [w for w in root.winfo_children()
                    if isinstance(w, _tk.Toplevel)]
            self.assertTrue(wins, "详情窗没建出来, 后面全是空转")
            win = wins[-1]
            frames = [c for c in win.winfo_children()
                      if isinstance(c, _tk.Frame)]
            frm = next(c for c in frames
                       if c.pack_info().get("padx")
                       == self.tray._DIALOG_PAD_X)
            btnrow = next(c for c in frames if c is not frm)
        finally:
            (self.tray._FONT_UI, self.tray._FONT_UI_BOLD,
             self.tray.pid_to_name) = saved
        return root, win, frm, btnrow

    def _pads(self, win, frm, btn):
        u"""(上边距, 下边距): 表单框顶边 / 窗底减按钮底边。"""
        return (frm.winfo_y(),
                win.winfo_height() - (btn.winfo_y() + btn.winfo_height()))

    def test_both_dialogs_are_symmetric_top_and_bottom(self):
        u"""两个窗真渲染: 上下留白都等于 _DIALOG_PAD_Y, 且彼此相等。"""
        gt = self.tray
        for tag, build in (("设置窗", self._build_settings),
                           ("详情窗", self._build_detail)):
            root, win, frm, btn = build()
            try:
                top, bottom = self._pads(win, frm, btn)
                self.assertEqual(
                    top, gt._DIALOG_PAD_Y,
                    "%s 上边距 %dpx, 而 _DIALOG_PAD_Y=%d"
                    % (tag, top, gt._DIALOG_PAD_Y))
                self.assertEqual(
                    bottom, gt._DIALOG_PAD_Y,
                    "%s 下边距 %dpx, 而 _DIALOG_PAD_Y=%d: 窗高比内容多"
                    "出来的像素沉到按钮下方了(表单框不 expand, pack 把"
                    "松弛留给最后声明的控件)"
                    % (tag, bottom, gt._DIALOG_PAD_Y))
                self.assertEqual(
                    top, bottom,
                    "%s 上下不对称: 上 %d 下 %d" % (tag, top, bottom))
                # 窗高不留松弛: 这是上下对称的**成因**, 单独钉住它,
                # 免得有人靠给按钮补一份不对称的 pady 把表面对称凑出来。
                self.assertEqual(
                    win.winfo_height(), win.winfo_reqheight(),
                    "%s 窗高 %d != 内容请求 %d: 多的 %dpx 没有去处"
                    % (tag, win.winfo_height(), win.winfo_reqheight(),
                       win.winfo_height() - win.winfo_reqheight()))
                # 按钮不许被压平(收窗高不能收过头)。
                self.assertEqual(
                    btn.winfo_height(), btn.winfo_reqheight(),
                    "%s 底部按钮被压平: %d < %d"
                    % (tag, btn.winfo_height(), btn.winfo_reqheight()))
            finally:
                root.destroy()

    def test_the_two_dialogs_share_one_bottom_pad(self):
        u"""两个窗的下边距必须是同一个数 —— 来回切换时底边在同一条线上。"""
        gt = self.tray
        root_s, win_s, frm_s, btn_s = self._build_settings()
        try:
            _top_s, bottom_s = self._pads(win_s, frm_s, btn_s)
        finally:
            root_s.destroy()
        root_d, win_d, frm_d, btn_d = self._build_detail()
        try:
            _top_d, bottom_d = self._pads(win_d, frm_d, btn_d)
        finally:
            root_d.destroy()
        self.assertEqual(
            bottom_s, bottom_d,
            "两个对话框下边距不一样: 设置窗 %d, 详情窗 %d"
            % (bottom_s, bottom_d))
        self.assertEqual(bottom_s, gt._DIALOG_PAD_Y)

    def test_the_floors_match_their_own_budgets(self):
        u"""两个保底常量必须等于各自的账面高度, 不是随手取整的数。

        账面(与源码注释同一套):
          设置窗 = 表单 grid 请求高 + _DIALOG_PAD_Y x2
                   + 保存键 28 + _DIALOG_PAD_Y x2
          详情窗 = 8 行 x _FORM_ROW_PITCH + _DIALOG_PAD_Y x2
                   + 按钮行 28 + _DETAIL_BTN_PAD_Y x2
        写成 520/536/320 这种"整数好看"的值就会多出松弛, 而松弛一律沉到
        按钮下方 —— 这正是本轮修的东西。
        """
        gt = self.tray
        root, win, frm, btn = self._build_settings()
        try:
            want = (frm.winfo_reqheight() + 2 * gt._DIALOG_PAD_Y
                    + btn.winfo_reqheight() + 2 * gt._DIALOG_PAD_Y)
            self.assertEqual(
                gt._SETTINGS_MIN_H, want,
                "_SETTINGS_MIN_H=%d 与账面 %d 不符: 保底数大于账面就会"
                "留出沉到按钮下方的松弛, 小于账面会把保存键压平"
                % (gt._SETTINGS_MIN_H, want))
        finally:
            root.destroy()
        want_d = (8 * gt._FORM_ROW_PITCH + 2 * gt._DIALOG_PAD_Y
                  + 28 + 2 * gt._DETAIL_BTN_PAD_Y)
        self.assertEqual(
            gt._DETAIL_MIN_H, want_d,
            "_DETAIL_MIN_H=%d 与账面 %d 不符(8 行常规形态)"
            % (gt._DETAIL_MIN_H, want_d))
        # 详情窗按钮行的留白必须与外层内边距同值, 否则「内容底 -> 按钮顶」
        # 那段与设置窗不同宽(§169 立的规矩)。
        self.assertEqual(gt._DETAIL_BTN_PAD_Y, gt._DIALOG_PAD_Y)

    def test_both_windows_size_themselves_from_content(self):
        u"""静态: 两个窗的初始 geometry 来自保底常量, 且都有现算收尾。

        真渲染那条能抓「当前数值下不对称」, 抓不到「有人把现算循环删了
        但恰好当前字体下仍然对称」—— gone 分支多插一行、或者换个字体,
        写死的窗高当场就不够了。这条钉的是机制本身。
        """
        gt = self.tray
        sbody = inspect.getsource(gt.TrayApp._settings_build)
        dbody = inspect.getsource(gt.TrayApp._detail_build)
        self.assertIn('root.geometry("460x%d" % _SETTINGS_MIN_H)', sbody,
                      "设置窗初始 geometry 又写死成字面量了")
        self.assertIn('root.geometry("520x%d" % _DETAIL_MIN_H)', dbody,
                      "详情窗初始 geometry 又写死成字面量了")
        for tag, body in (("设置窗", sbody), ("详情窗", dbody)):
            self.assertIn("winfo_reqheight()", body,
                          "%s 不再按内容现算窗高了: 写死的窗高一旦比内容"
                          "大, 松弛就沉到按钮下方" % tag)
            self.assertIn("for _ in range(3):", body,
                          "%s 的现算不再循环到量稳: 第一遍 idletasks 之后"
                          "折行才算完, 只量一遍会按旧值设窗高" % tag)

    def test_symmetry_survives_the_fallback_fonts(self):
        u"""漂移(另一支): 内容比保底**矮**时上下仍对称(§187)。

        §184 只测了宽字体 —— 那一支内容比保底高, 走的是"涨"的分支。
        而现算循环当时还有一句"比保底矮就顶回保底", 等于把保底当成硬
        地板, 松弛照样沉到按钮下方。这一支从来没被量过。

        **这不是构造出来的场景**: `_rebuild_fonts` 的候选字族是
        ("Segoe UI Variable Text", "Segoe UI", "Tahoma"), 字号固定 9。
        Win10 没有 Variable 字体, 必走第二候选 Segoe UI; 更老的机器走
        Tahoma。真渲染实测(改前):

        | 字族(9号) | 设置窗内容 | 上/下 | 详情窗内容 | 上/下 |
        |---|---|---|---|---|
        | Segoe UI Variable Text | 516 | 8/8 | 316 | 8/8 |
        | Segoe UI | 498 | 8/**26** | 306 | 8/**18** |
        | Tahoma | 501 | 8/**23** | 313 | 8/**11** |
        | MS Sans Serif | 487 | 8/**37** | 303 | 8/**21** |

        保底常量只是**初始** geometry 与账面参照, 不是下限: reqheight
        已经把控件自己的请求算进去了, 按它设窗高不会压平任何东西 ——
        压平只发生在窗高 < 内容时。

        本机装不上的字族跳过(Tk 会静默替换成别的, 量到的就不是那一档),
        但至少要有一档真的比保底矮, 否则这条用例什么也没验。
        """
        import tkinter.font as _tkfont
        gt = self.tray
        root0, win0, frm0, btn0 = self._build_settings()
        try:
            floor_s = win0.winfo_reqheight()
        finally:
            root0.destroy()
        root1, win1, frm1, btn1 = self._build_detail()
        try:
            floor_d = win1.winfo_reqheight()
        finally:
            root1.destroy()
        # families() 要有一个活的 Tk root(没有就 RuntimeError:
        # "Too early to use font.families()"), 而上面两个窗都已
        # destroy 掉了。单开一个隐藏的 root 查字族, 查完就收。
        import tkinter as _tk
        probe_root = _tk.Tk()
        probe_root.withdraw()
        try:
            have = {f.lower(): f for f in _tkfont.families()}
        finally:
            probe_root.destroy()
        tried = 0
        shorter = 0
        for fam in ("Segoe UI", "Tahoma", "MS Sans Serif",
                    "Microsoft YaHei UI"):
            real = have.get(fam.lower())
            if real is None:
                continue
            font = (real, gt._FONT_UI_SPEC[1])
            for tag, build, floor in (("设置窗", self._build_settings, floor_s),
                                      ("详情窗", self._build_detail, floor_d)):
                root, win, frm, btn = build(font=font)
                try:
                    tried += 1
                    need = win.winfo_reqheight()
                    if need < floor:
                        shorter += 1
                    top, bottom = self._pads(win, frm, btn)
                    self.assertEqual(
                        top, bottom,
                        "%s 在 %s 下上下不对称: 上 %d 下 %d(内容 %d, "
                        "默认档 %d)"
                        % (tag, real, top, bottom, need, floor))
                    self.assertEqual(top, gt._DIALOG_PAD_Y)
                    self.assertEqual(
                        win.winfo_height(), need,
                        "%s 在 %s 下窗高 %d != 内容请求 %d: 保底被当成了"
                        "硬地板, 松弛沉到按钮下方"
                        % (tag, real, win.winfo_height(), need))
                    self.assertEqual(
                        btn.winfo_height(), btn.winfo_reqheight(),
                        "%s 在 %s 下底部按钮被压平" % (tag, real))
                finally:
                    root.destroy()
        self.assertGreater(tried, 0,
                           "一个候选字族都没装上, 这条用例空转了")
        self.assertGreater(
            shorter, 0,
            "没有任何一档的内容比保底矮: 这条用例守的那一支没被走到")

    def test_the_floor_is_not_used_as_a_hard_minimum(self):
        u"""静态: 现算循环不许再出现"比保底矮就顶回保底"的分支。

        真渲染那条能抓当前机器上的不对称, 抓不到"有人把兜底分支加回来
        但本机所有字族恰好都不比保底矮"。这条钉的是机制本身。
        """
        gt = self.tray
        for tag, fn, const in (("设置窗", gt.TrayApp._settings_build,
                                "_SETTINGS_MIN_H"),
                               ("详情窗", gt.TrayApp._detail_build,
                                "_DETAIL_MIN_H")):
            body = inspect.getsource(fn)
            tail = body[body.find("need = -1"):]
            self.assertIn("need = -1", body,
                          "%s 的现算收尾不见了" % tag)
            self.assertNotIn(
                "elif got < %s" % const, tail,
                "%s 又把保底当硬地板了: 内容比它矮时窗高顶回保底, "
                "松弛沉到按钮下方(§187)" % tag)
            self.assertNotIn(
                "if got > %s" % const, tail,
                "%s 的现算只在内容超过保底时才生效: 矮的那一支没人管"
                % tag)

    def test_symmetry_survives_a_wider_font(self):
        u"""漂移: 宽字体下上下仍对称。

        对称性来自「窗高跟着内容走」这个机制, 不是某个字体下凑巧的像素
        数。宽字体让 ipady 掉到 0、名单 Text 变高, 内容总高跟着变 ——
        写死窗高的话这一档立刻歪。
        """
        gt = self.tray
        wide = ("Arial", 16)
        for tag, build in (("设置窗", self._build_settings),
                           ("详情窗", self._build_detail)):
            root, win, frm, btn = build(font=wide)
            try:
                top, bottom = self._pads(win, frm, btn)
                self.assertEqual(
                    top, bottom,
                    "%s 在宽字体下上下不对称: 上 %d 下 %d"
                    % (tag, top, bottom))
                self.assertEqual(top, gt._DIALOG_PAD_Y)
                self.assertEqual(
                    win.winfo_height(), win.winfo_reqheight(),
                    "%s 在宽字体下窗高与内容请求不符" % tag)
            finally:
                root.destroy()


class SettingsBlockGapBeatsRowGap(unittest.TestCase):
    u"""表单的区块间隙必须大于同一渲染里最大的视觉行间隙(§176)。

    _FORM_BLOCK_GAP 从前是 4px, 而表单自己的视觉行间隙 —— 行距
    _FORM_ROW_PITCH 减控件自然高度(§155 把全部松弛都挪进了 ipady, 所以
    控件的框是 32px 一个挨一个的, 看得见的间隙在框里头) —— 实测
    Entry 12 / Label 10 / Checkbutton 6。段落边界 4px 比最窄的行边界
    6px 还窄: 真渲染量出来「最后一个勾选底边 -> 游戏名单顶边」4px,
    而相邻两个勾选之间是 6px。用户读到的是一个稍微松了一点的勾选行,
    不是一个新段落的开始。

    为什么是缺陷而不是"紧凑":
    - 段落间隙的活就是比行间隙大。外部参照是反编译 AIDA64 Engineer
      5.20 的二进制 DFM(UPX 脱壳后 Preferences 一个窗体 1435 个对象):
      行间隙 7px 是全程序最高频的结构性数值(429 例), 段落间隙 15px
      (107 例), 15/28 ≈ 0.54, 约半个行距。
    - 我们自己的 Web 面板区块间隙是 10~12px(.cards{margin:10px 0 12px}、
      .sparkwrap{margin:0 0 10px}), 只有托盘表单这边是 4px。
    - §169 把设置窗高度定在 520 时, 那 28px 余量一直落在保存键下方闲着,
      而段落分界看不出来 —— 余量用错了地方。§176 把间隙提到 16、窗高
      提到 536, 用掉的正是那笔余量。

    三层守卫:
    1. 静态: _FORM_BLOCK_GAP 必须是 _FORM_ROW_PITCH 的一半(比例规矩,
       行距一改这个数就得跟着走), 且必须大于 _BLOCK_GAP(与面板那笔账
       脱钩, 理由见 gpu_tray.py 里常量那段注释)。
    2. 真渲染: 两处区块间隙都正好是 _FORM_BLOCK_GAP, 且严格大于表单里
       每一个视觉行间隙(逐行量, 不跟写死的数比)。
    3. 漂移: 换宽一截的字体重建, 段落间隙仍赢过行间隙。

    与 SettingsWindowFitsItsOwnFrame 的分工: 那类量的是一整套框架预算
    (保存键不被压平、表单内容不超窗), 这里只量「段落边界比行边界宽」这
    一件几何事实。
    """

    def setUp(self):
        import gpu_tray
        self.tray = gpu_tray

    def _build(self, font=None):
        u"""真建一次设置窗, 返回 (root, win, frm)。

        与 SettingsListKeyValueGap._build 同一套取舍: config.json 写临时
        目录(addCleanup 收尸), 字体在 finally 里还原, 不调
        _apply_fluent_theme()(它内部会再跑一次 _rebuild_fonts(), 会把
        替身字体冲掉)。
        """
        import json as _json
        import tkinter as _tk
        tmp = tempfile.mkdtemp(prefix="gpumig_p176_")
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = os.path.join(tmp, "config.json")
        with io.open(cfg, "w", encoding="utf-8") as fh:
            _json.dump({
                "threshold_percent": 40,
                "game_processes": ["game.exe"],
                "exclude_processes": ["chat.exe"]}, fh)
        root = _tk.Tk()
        saved = self.tray._FONT_UI
        try:
            if font is None:
                self.tray._rebuild_fonts()
            else:
                self.tray._FONT_UI = font
            app = object.__new__(self.tray.TrayApp)
            app._ui_root = root
            app._ui_windows = 0
            app._settings_open = False
            app.config_path = cfg
            app._settings_build()
            for _ in range(6):
                root.update_idletasks()
            root.update()
            wins = [w for w in root.winfo_children()
                    if isinstance(w, _tk.Toplevel)]
            self.assertTrue(wins, "设置窗没建出来, 后面全是空转")
            win = wins[-1]
            frm = next(c for c in win.winfo_children()
                       if isinstance(c, _tk.Frame)
                       and c.pack_info().get("padx")
                       == self.tray._DIALOG_PAD_X)
        finally:
            self.tray._FONT_UI = saved
        return root, win, frm

    def _rows(self, frm):
        u"""表单框里的控件按行分组: {row: [控件...]}。"""
        rows = {}
        for c in frm.winfo_children():
            info = c.grid_info()
            if not info:
                continue
            rows.setdefault(info.get("row"), []).append(c)
        return rows

    def _by_class(self, rows, cls):
        u"""按控件类找行: {row: 该行里第一个这种控件}。"""
        out = {}
        for r, kids in rows.items():
            for c in kids:
                if c.winfo_class() == cls:
                    out[r] = c
                    break
        return out

    def _visual_row_gaps(self, rows):
        u"""相邻两行之间看得见的间隙 = 两行各自 ipady 之和。

        行距是 32px, 而控件的框被 ipady 撑到正好 32px 并且一个挨一个,
        所以「框与框之间」永远是 0px, 看得见的间隙全在框里头: 上一行
        控件下边那半份 ipady + 下一行控件上边那半份。隔着间隙行的两行
        不算 —— 那是区块边界, 由 _FORM_BLOCK_GAP 说话。
        """
        order = sorted(rows)
        out = []
        for a, b in zip(order, order[1:]):
            if b != a + 1:
                continue
            ia = max(c.grid_info().get("ipady") or 0 for c in rows[a])
            ib = max(c.grid_info().get("ipady") or 0 for c in rows[b])
            out.append((a, b, ia + ib))
        return out

    def test_the_gap_is_nailed_down_in_code(self):
        u"""静态: 区块间隙 = 行距的一半, 且与面板的区块间隙同数。

        比例是正文: 写成 15 或 17 都是在按感觉调数, 而行距一改这个数
        必须跟着走。§177 起 _BLOCK_GAP 也走同一条比例规矩(_ROW_H 与
        _FORM_ROW_PITCH 同为 32), 所以两边现在是同一个数 —— 这条钉的
        就是"同一个数", 回退成两个不同的数(或回退成 4)当场红。
        """
        import gpu_tray as gt
        self.assertTrue(hasattr(gt, "_FORM_ROW_PITCH"),
                        "表单行距没有命名常量了?")
        self.assertEqual(
            gt._FORM_BLOCK_GAP * 2, gt._FORM_ROW_PITCH,
            "_FORM_BLOCK_GAP=%d 不是 _FORM_ROW_PITCH=%d 的一半"
            % (gt._FORM_BLOCK_GAP, gt._FORM_ROW_PITCH))
        self.assertEqual(
            gt._FORM_BLOCK_GAP, gt._BLOCK_GAP,
            "_FORM_BLOCK_GAP=%d 与 _BLOCK_GAP=%d 不是一个数: 一把尺"
            "(32)只有一个一半(16)"
            % (gt._FORM_BLOCK_GAP, gt._BLOCK_GAP))

    def test_the_section_gap_beats_every_row_gap(self):
        u"""真渲染: 两处区块间隙 = _FORM_BLOCK_GAP, 且大于每一个行间隙。

        逐行量而不是跟一个写死的数比: 控件自然高度随字体变, ipady 跟着
        变, 行间隙也跟着变 —— 拿死数比的话字体一换这条就成假的。
        """
        import gpu_tray as gt
        root, _win, frm = self._build()
        try:
            rows = self._rows(frm)
            texts = self._by_class(rows, "Text")
            cbs = self._by_class(rows, "Checkbutton")
            self.assertEqual(
                len(texts), 2,
                "名单 Text 应该是两段, 实际 %d 段: %s"
                % (len(texts), sorted(texts)))
            # 结构前提: 最后一个勾选与游戏名单之间正好隔着一个间隙行。
            # 没有这条, 下面量的「勾选区 -> 游戏名单」可能跨着别的控件,
            # 数字对上了也说明不了段落边界。
            self.assertEqual(
                min(texts) - max(cbs), 2,
                "最后一个勾选(row %d)与游戏名单(row %d)之间不是"
                "正好隔着一个间隙行(差 %d 行): 量的不是段落边界"
                % (max(cbs), min(texts), min(texts) - max(cbs)))
            games = texts[min(texts)]
            excl = texts[max(texts)]
            last_cb = cbs[max(cbs)]
            gaps = [
                ("勾选区 -> 游戏名单",
                 games.winfo_y()
                 - (last_cb.winfo_y() + last_cb.winfo_height())),
                ("游戏名单 -> 排除名单",
                 excl.winfo_y()
                 - (games.winfo_y() + games.winfo_height())),
            ]
            for name, got in gaps:
                self.assertEqual(
                    got, gt._FORM_BLOCK_GAP,
                    "%s 只有 %dpx(要 %dpx): 区块间隙必须由 "
                    "rowconfigure(minsize=) 撑着"
                    % (name, got, gt._FORM_BLOCK_GAP))
            worst = max(g for _a, _b, g in self._visual_row_gaps(rows))
            for name, got in gaps:
                self.assertGreater(
                    got, worst,
                    "%s 的区块间隙 %dpx 不大于表单里最大的行间隙 "
                    "%dpx: 段落边界比行边界还窄, 读不出分段"
                    % (name, got, worst))
        finally:
            root.destroy()

    def test_the_section_gap_survives_a_wider_font(self):
        u"""漂移: 换宽一截的字体重建, 区块间隙仍赢过行间隙。

        §175 踩过的坑同款: 左对齐键名列的间隙不是常量, 会随字体变。
        行间隙同样不是常量(ipady 由控件自然高度算), 所以这里比的仍是
        两个量的高矮, 不是两个写死的数。
        """
        import gpu_tray as gt
        root, _win, frm = self._build(font=("Arial", 16))
        try:
            rows = self._rows(frm)
            texts = self._by_class(rows, "Text")
            cbs = self._by_class(rows, "Checkbutton")
            games = texts[min(texts)]
            last_cb = cbs[max(cbs)]
            got = (games.winfo_y()
                   - (last_cb.winfo_y() + last_cb.winfo_height()))
            self.assertEqual(
                got, gt._FORM_BLOCK_GAP,
                "宽字体下「勾选区 -> 游戏名单」是 %dpx(要 %dpx): "
                "间隙不是来自常量, 是来自字体量出来的某个数"
                % (got, gt._FORM_BLOCK_GAP))
            worst = max(g for _a, _b, g in self._visual_row_gaps(rows))
            self.assertGreater(
                got, worst,
                "宽字体下行间隙涨到 %dpx, 已经追上区块间隙 %dpx"
                % (worst, got))
        finally:
            root.destroy()
class TrayLifecycleLog(unittest.TestCase):
    """托盘退出必须留一行日志。

    本机今天连续两次静默退出: stdout/stderr 无 Traceback、tray_error.log 不存在、
    事件日志里也没有崩溃记录 —— 因为应用退出时一个字都不写, 事后无从归因。
    `stop` 标志能区分"用户点了退出"和"消息循环被外力打断"。
    """

    def _capture(self, stop_flag, loop_body):
        import gpu_tray
        tmp = tempfile.mkdtemp(prefix="gpumig-tray-")
        saved = gpu_tray._DIR
        gpu_tray._DIR = tmp
        try:
            class Fake:
                stop = stop_flag
                cfg = {"hotkeys": {}}

                def _monitor_thread(self):
                    pass

                def _hotkey_actions(self):
                    pass

            Fake.icon = type("I", (), {"run": staticmethod(loop_body)})()
            gpu_tray.TrayApp.run(Fake())
            with open(os.path.join(tmp, "tray_debug.log"),
                      encoding="utf-8") as f:
                return f.read()
        finally:
            gpu_tray._DIR = saved
            shutil.rmtree(tmp, ignore_errors=True)

    def test_menu_quit_is_logged_as_stop(self):
        text = self._capture(True, lambda: None)
        self.assertIn("tray loop end", text)
        self.assertIn("stop=True", text)

    def test_forced_loop_exit_is_logged_as_stop_false(self):
        """外力打断消息循环(任务栏/会话变动)时 stop 仍是 False —— 这正是归因点。"""
        text = self._capture(False, lambda: None)
        self.assertIn("tray loop end", text)
        self.assertIn("stop=False", text)

    def test_monitor_thread_reports_its_own_exit(self):
        import gpu_tray
        tmp = tempfile.mkdtemp(prefix="gpumig-tray-")
        saved_dir, saved_cmd = gpu_tray._DIR, gpu_tray.cmd_monitor
        gpu_tray._DIR = tmp
        gpu_tray.cmd_monitor = lambda cfg, path, hooks=None: None
        try:
            app = object.__new__(gpu_tray.TrayApp)
            app.cfg, app.config_path = {}, None
            app._before_cycle = app._on_sample = app._on_history_point = \
                lambda *_a: None
            app._monitor_thread()
            with open(os.path.join(tmp, "tray_debug.log"),
                      encoding="utf-8") as f:
                text = f.read()
        finally:
            gpu_tray._DIR, gpu_tray.cmd_monitor = saved_dir, saved_cmd
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertIn("monitor enter", text)
        self.assertIn("monitor exit", text)

    def test_monitor_thread_error_path_is_logged_twice(self):
        """cmd_monitor 抛异常时: 既要留一行"error", 也要落 tray_error.log。

        这个 except 是吞掉异常的, 少了痕迹就等于又一次静默死亡。
        """
        import gpu_tray
        tmp = tempfile.mkdtemp(prefix="gpumig-tray-")
        saved_dir, saved_cmd = gpu_tray._DIR, gpu_tray.cmd_monitor
        gpu_tray._DIR = tmp

        def boom(cfg, path, hooks=None):
            raise RuntimeError("采样线程故意炸")
        gpu_tray.cmd_monitor = boom
        try:
            app = object.__new__(gpu_tray.TrayApp)
            app.cfg, app.config_path = {}, None
            app._before_cycle = app._on_sample = app._on_history_point = \
                lambda *_a: None
            app._monitor_thread()          # 不许把异常抛出来
            with open(os.path.join(tmp, "tray_debug.log"),
                      encoding="utf-8") as f:
                text = f.read()
            with open(os.path.join(tmp, "tray_error.log"),
                      encoding="utf-8") as f:
                tb = f.read()
        finally:
            gpu_tray._DIR, gpu_tray.cmd_monitor = saved_dir, saved_cmd
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertIn("monitor error", text)
        self.assertIn("RuntimeError: 采样线程故意炸", tb)


class TrayDebugLogIsolation(unittest.TestCase):
    """套件不许往仓库里那份真实托盘排查日志写字。

    `_dbg` 和 `run_tray` 的 except 分支都是 `os.path.join(_DIR, ...)`, 也就是
    **调用时**才决定写到哪。此前只有 TrayLifecycleLog / TrayStartupFailure 四处
    自己换了 _DIR, 其余用例一触发这些分支就落在仓库根目录: 现网托盘的排查日志和
    测试噪音混进同一个文件, "跑完日志逐字节不变"那句成了假的。
    """

    REPO_LOG = os.path.join(gm._DIR, "tray_debug.log")

    def _repo_bytes(self):
        if not os.path.exists(self.REPO_LOG):
            return b""
        return io.open(self.REPO_LOG, "rb").read()

    def test_the_suite_directs_the_tray_dir_into_a_temp_dir(self):
        # 顶层那句重定向被删掉, 或某条用例换了 _DIR 没还原 —— 都在这条红。
        self.assertEqual(gpu_tray._DIR, _SUITE_TMP,
                         f"gpu_tray._DIR 已不是套件临时目录({gpu_tray._DIR}),"
                         " 排查日志会写回仓库")

    def test_a_debug_line_goes_to_the_temp_dir_not_the_repo(self):
        sentinel = f"gpumig-isolation-sentinel-{id(self)}"
        before = self._repo_bytes()
        try:
            gpu_tray._dbg(sentinel)
        finally:
            self.assertEqual(self._repo_bytes(), before,
                             "_dbg 把测试写的内容落进了仓库那份日志")
        log = os.path.join(_SUITE_TMP, "tray_debug.log")
        text = (io.open(log, encoding="utf-8").read()
                if os.path.exists(log) else "")
        # 哨兵必须真的落在临时目录: 不然上一条"仓库没变"是因为压根没写,
        # 守卫空转。
        self.assertIn(sentinel, text, "哨兵没进套件临时目录 = 写入路径没被触发")


class ConfigValidation(unittest.TestCase):
    """手改坏的 config.json 要在入口被收敛, 不能等它在循环里炸。

    以前 "threshold_percent": "40" 能一路走到 hot_reason 里和 float 比,
    TypeError 直接把监控线程带走; sustain_samples: 0 则第一次超标就迁移。
    """

    def capture(self, data):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cfg = gm.merged_config(data)
        return cfg, buf.getvalue()

    def test_numeric_string_is_accepted(self):
        cfg, out = self.capture({"threshold_percent": "40"})
        self.assertEqual(cfg["threshold_percent"], 40.0)
        self.assertEqual(out, "")

    def test_junk_number_falls_back_to_default(self):
        cfg, out = self.capture({"threshold_percent": "很高"})
        self.assertEqual(cfg["threshold_percent"],
                         gm.DEFAULT_CONFIG["threshold_percent"])
        self.assertIn("threshold_percent", out)
        self.assertIn("已用默认值", out)

    def test_non_numeric_never_reaches_hot_reason(self):
        cfg, _out = self.capture({"threshold_percent": "很高"})
        self.assertEqual(gm.hot_reason(60.0, 0, cfg["threshold_percent"], 0),
                         "核显利用率 60.0%")

    def test_bounds_are_clamped(self):
        cfg, _out = self.capture({"threshold_percent": 500,
                                  "sustain_samples": 0,
                                  "interval_seconds": 0.001,
                                  "web_port": 99999})
        self.assertEqual(cfg["threshold_percent"], 100.0)
        self.assertEqual(cfg["sustain_samples"], 1, "0 会让首次超标即迁移")
        self.assertEqual(cfg["interval_seconds"], 0.5)
        self.assertEqual(cfg["web_port"], 65535)

    def test_bool_strings_are_understood(self):
        cfg, _out = self.capture({"notify": "false", "auto_restart": "yes",
                                  "power_saver_auto": "off"})
        self.assertIs(cfg["notify"], False)
        self.assertIs(cfg["auto_restart"], True)
        self.assertIs(cfg["power_saver_auto"], False)

    def test_unknown_bool_falls_back_to_default(self):
        cfg, out = self.capture({"notify": "也许"})
        self.assertIs(cfg["notify"], gm.DEFAULT_CONFIG["notify"])
        self.assertIn("不是开关", out)

    def test_scalar_list_becomes_single_item(self):
        """写成字符串会被逐字符遍历, 排除名单静默失效。"""
        cfg, _out = self.capture({"exclude_processes": "chrome.exe"})
        self.assertEqual(cfg["exclude_processes"], ["chrome.exe"])

    def test_list_entries_are_stripped(self):
        u"""手改 config.json 的名单项常带尾随空格/tab, 要去掉才匹配得上。

        进程名比对是集合精确匹配: " chrome.exe " != "chrome.exe",
        整条排除名单会静默失效, 用户还以为配错了名字。
        """
        cfg, out = self.capture({"exclude_processes": [" chrome.exe "],
                                 "game_processes": ["game.exe\t", ""]})
        self.assertEqual(cfg["exclude_processes"], ["chrome.exe"])
        self.assertEqual(cfg["game_processes"], ["game.exe"])
        self.assertEqual(out, "")

    def test_stripped_exclusion_actually_excludes(self):
        u"""端到端: 带空白的排除项要真的把进程挡在候选外。"""
        cfg, _out = self.capture({"exclude_processes": [" chrome.exe "]})
        saved = gm.pid_to_name
        gm.pid_to_name = lambda pid: ("chrome.exe", "C:\\chrome.exe")
        try:
            hot = gm.select_hot_candidates(cfg, {1: 99.0}, {}, 50.0, 1024,
                                           set(), set())
        finally:
            gm.pid_to_name = saved
        self.assertEqual(hot, [])

    def test_bad_list_type_falls_back(self):
        cfg, out = self.capture({"exclude_processes": {"a": 1}})
        self.assertEqual(cfg["exclude_processes"], [])
        self.assertIn("不是列表", out)

    def test_unparsable_hotkey_is_dropped(self):
        cfg, out = self.capture({"hotkeys": {"panel": "ctrl+delete",
                                             "pause": ""}})
        self.assertEqual(cfg["hotkeys"], {}, "解析不了的热键不该留给注册阶段")
        self.assertIn("ctrl+delete", out)

    def test_hotkeys_wrong_type_falls_back(self):
        cfg, out = self.capture({"hotkeys": "ctrl+alt+g"})
        self.assertEqual(cfg["hotkeys"], gm.DEFAULT_CONFIG["hotkeys"])
        self.assertIn("不是对象", out)

    def test_valid_hotkeys_survive(self):
        cfg, out = self.capture({"hotkeys": {"panel": "ctrl+alt+g"}})
        self.assertEqual(cfg["hotkeys"], {"panel": "ctrl+alt+g"})
        self.assertEqual(out, "")


class HotkeyBindings(unittest.TestCase):
    """配置广告了热键, 但只有 hooks 同时给回调时才注册得上去。"""

    def test_no_hooks_means_no_bindings(self):
        self.assertEqual(gm.hotkey_bindings(dict(gm.DEFAULT_CONFIG), None), {})
        cfg = dict(gm.DEFAULT_CONFIG)
        self.assertEqual(
            gm.hotkey_bindings(cfg, {"on_sample": lambda s: None}), {})

    def test_hook_only_registers_its_own_combo(self):
        fired = []
        bindings = gm.hotkey_bindings(
            dict(gm.DEFAULT_CONFIG),
            {"hotkey_panel": lambda: fired.append("panel")})
        self.assertEqual(sorted(bindings), [1])
        self.assertEqual(bindings[1][0], "ctrl+alt+g")
        bindings[1][1]()
        self.assertEqual(fired, ["panel"])

    def test_disabled_hotkeys_register_nothing(self):
        cfg = dict(gm.DEFAULT_CONFIG)
        cfg["hotkeys"] = {}
        self.assertEqual(
            gm.hotkey_bindings(cfg, {"hotkey_pause": lambda: None}), {})


class NotifyFailureLogging(unittest.TestCase):
    """notify:true 却一个提示都没有时, 日志里必须有原因。"""

    def setUp(self):
        self.saved = (gm.TOAST_PS1, gm._LOGFILE, gm.subprocess.Popen)

    def tearDown(self):
        gm.TOAST_PS1, gm._LOGFILE, gm.subprocess.Popen = self.saved

    def test_missing_toast_script_is_logged(self):
        gm.TOAST_PS1 = os.path.join(gm._DIR, "__no_such__.ps1")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            gm.notify("标题", "内容")
        self.assertIn("通知失败", buf.getvalue())
        self.assertIn("__no_such__.ps1", buf.getvalue())

    def test_popen_failure_is_logged(self):
        def boom(*_a, **_k):
            raise OSError("powershell 起不来")
        gm.subprocess.Popen = boom
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            gm.notify("标题", "内容")
        self.assertIn("通知失败", buf.getvalue())
        self.assertIn("powershell 起不来", buf.getvalue())


class ConfirmDialogTimeout(unittest.TestCase):
    """确认弹窗不能无限期按住监控线程: 没人应答就本轮不迁移。"""

    def setUp(self):
        self.saved = gm._find_messagebox_timeout

    def tearDown(self):
        gm._find_messagebox_timeout = self.saved

    def test_timeout_counts_as_ignore_and_is_logged(self):
        gm._find_messagebox_timeout = lambda: lambda *_a: 0
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertFalse(gm.ask_migrate("game.exe", "核显利用率 80%"))
        self.assertIn("无应答", buf.getvalue())
        self.assertIn("game.exe", buf.getvalue())

    def test_yes_and_no_are_passed_through(self):
        gm._find_messagebox_timeout = lambda: lambda *_a: gm.IDYES
        self.assertTrue(gm.ask_migrate("game.exe", "80%"))
        gm._find_messagebox_timeout = lambda: lambda *_a: 7      # IDNO
        self.assertFalse(gm.ask_migrate("game.exe", "80%"))


class _FakeAdvapiBase:
    """替身 advapi32: RegOpenKeyExW/RegCloseKey 走空, 查询类由子类实现。"""

    def RegOpenKeyExW(self, *_a):
        return 0

    def RegCloseKey(self, *_a):
        return 0


class FakeValueQuery(_FakeAdvapiBase):
    """RegQueryValueExW: 缓冲装不下就返回 ERROR_MORE_DATA。"""

    def __init__(self, value):
        self.value = value
        self.calls = []

    def RegQueryValueExW(self, _hkey, _name, _r1, _r2, buf, cb):
        cap = _get_out(cb) // 2          # lpcbData 按字节计
        self.calls.append(cap)
        if cap < len(self.value) + 1:
            return 234                   # ERROR_MORE_DATA
        buf.value = self.value
        return 0


class FakeEnum(_FakeAdvapiBase):
    """RegEnumValueW: 名字缓冲不够就 ERROR_MORE_DATA, 枚举到最后返回 259。"""

    def __init__(self, values, need_chars):
        self.values = values
        self.need_chars = need_chars     # 放得下一条需要的字符数
        self.name_caps = []

    def RegEnumValueW(self, _hkey, idx, name, cb, _r4, _r5, data, _dcb):
        self.name_caps.append(_get_out(cb))
        if idx >= len(self.values):
            return 259                   # ERROR_NO_MORE_ITEMS
        if _get_out(cb) < self.need_chars:
            return 234                   # ERROR_MORE_DATA
        name.value = self.values[idx][0]
        data.value = self.values[idx][1]
        return 0


class FakeWrite(_FakeAdvapiBase):
    """RegSetValueExW 替身: 记下 type / cbData 与实际缓冲内容。

    cbData 按字节计且必须含结尾 NUL —— 少一个字符 Windows 那边读出来
    就是缺尾字的串, 而多送又可能把缓冲外的字节一起写进去。
    """

    def __init__(self, ret=0):
        self.ret = ret
        self.calls = []
        self.opened = 0
        self.closed = 0

    def RegOpenKeyExW(self, *_a):
        self.opened += 1
        return 0

    def RegCreateKeyExW(self, *_a):
        self.opened += 1
        return 0

    def RegCloseKey(self, *_a):
        self.closed += 1
        return 0

    def RegSetValueExW(self, _hkey, name, _r, typ, buf, cb):
        # 只有前 cb 字节是被送进去的, 其余是缓冲余量
        raw = ctypes.string_at(buf, cb)
        self.calls.append((name, typ, cb, raw))
        return self.ret


class FakeDelete(_FakeAdvapiBase):
    """RegDeleteValueW: 回 caller 指定的 LSTATUS, 记下被删的那个名字。"""

    def __init__(self, ret):
        self.ret = ret
        self.deleted = []

    def RegDeleteValueW(self, _hkey, name):
        self.deleted.append(name)
        return self.ret


class RegistryBuffers(unittest.TestCase):
    """固定大小的注册表缓冲会让长值被当成"没有设置过"。"""

    def setUp(self):
        self.saved = gm.advapi32

    def tearDown(self):
        gm.advapi32 = self.saved

    def test_clear_reports_not_found_as_nothing_there_not_failure(self):
        """真打注册表: 删除的错误码在返回值里, 不在 GetLastError。

        本机实测 RegDeleteValueW 回 2(ERROR_FILE_NOT_FOUND) 时
        ctypes.get_last_error() 还是 0 —— 按 last_error 判就会把
        "本来就没有这一条"报成"清除失败(权限被限制?)", 平白吓人。
        2 算空, 别的非零才是真失败。
        """
        EXE = r"D:\app\a.exe"
        cases = [(0, True, "删掉了"), (2, None, "本来就没有"),
                 (5, False, "拒绝访问"), (87, False, "参数错误")]
        for ret, want, why in cases:
            fake = FakeDelete(ret)
            gm.advapi32 = fake
            self.assertIs(gm.clear_gpu_preference(EXE), want,
                          "ret=%d(%s) 该映射成 %r" % (ret, why, want))
            self.assertEqual(fake.deleted, [EXE])

    def test_set_writes_exactly_the_value_bytes_with_a_nul(self):
        """真打注册表: 送出去的字节必须正好是 (值 + 结尾 NUL)。

        cbData 少算一个字符, Windows 读回的就是缺尾分号的串 —— 而
        is_high_performance 是按分号切开逐段比的, 少一个分号整条判不出
        已迁移, 于是进程下一轮又被重写一遍再通知一次。
        """
        fake = FakeWrite()
        gm.advapi32 = fake
        gm.set_gpu_preference(r"D:\app\a.exe")
        self.assertEqual(len(fake.calls), 1, "只该写一次")
        name, typ, cb, raw = fake.calls[0]
        self.assertEqual(name, r"D:\app\a.exe")
        self.assertEqual(typ, 1, "REG_SZ")
        self.assertEqual(cb, len("GpuPreference=2;") * 2 + 2,
                         "cbData 按字节算, 且要含结尾 NUL")
        self.assertEqual(raw.decode("utf-16-le"), "GpuPreference=2;\x00")
        self.assertEqual(fake.closed, 1, "键必须关, 否则句柄泄漏")

    def test_set_failure_raises_oserror_with_the_code(self):
        """RegSetValueExW 报错必须变成 OSError, 好让上层说人话。"""
        fake = FakeWrite(ret=5)                     # ERROR_ACCESS_DENIED
        gm.advapi32 = fake
        with self.assertRaises(OSError) as cm:
            gm.set_gpu_preference(r"D:\app\a.exe")
        self.assertIn("0x00000005", str(cm.exception), str(cm.exception))
        self.assertEqual(fake.closed, 1, "失败也要关键")

    def test_set_failure_to_create_key_raises_without_touching_the_value(self):
        fake = FakeWrite()

        def no_create(*_a):
            raise AssertionError("键都没建成就不该去写值")

        fake.RegCreateKeyExW = no_create

        class NoCreate(FakeWrite):
            def RegCreateKeyExW(self, *_a):
                return 5

        gm.advapi32 = NoCreate()
        with self.assertRaises(OSError):
            gm.set_gpu_preference(r"D:\app\a.exe")

    def test_clear_when_the_key_will_not_open_is_a_failure(self):
        """键都打不开(权限/策略)是真失败, 不是"没有设置"。"""
        class NoOpen(FakeDelete):
            def RegOpenKeyExW(self, *_a):
                return 5                      # ERROR_ACCESS_DENIED

        gm.advapi32 = NoOpen(0)
        self.assertIs(gm.clear_gpu_preference(r"D:\app\a.exe"), False)

    def test_clear_when_the_key_does_not_exist_is_nothing_there(self):
        """键本身不存在: 更是"从没设过", 不是失败。"""
        class NoKey(FakeDelete):
            def RegOpenKeyExW(self, *_a):
                return 2                      # ERROR_FILE_NOT_FOUND

        fake = NoKey(0)
        gm.advapi32 = fake
        self.assertIs(gm.clear_gpu_preference(r"D:\app\a.exe"), None)
        self.assertEqual(fake.deleted, [], "键都没开成就不该去删值")

    def test_long_preference_value_is_read_back(self):
        value = "SpecificAdapter=" + "A" * 3000 + ";GpuPreference=2;"
        fake = FakeValueQuery(value)
        gm.advapi32 = fake
        self.assertEqual(gm.get_gpu_preference(r"D:pp\x.exe"), value)
        self.assertEqual(fake.calls[:2], [128, 4096], "装不下要扩容再试")
        self.assertTrue(gm.is_high_performance(value),
                        "读全了才判得出已迁移")

    def test_enum_grows_buffer_for_long_names(self):
        long_exe = "D:\\app\\" + "b" * 900 + ".exe"
        values = [(long_exe, "GpuPreference=2;"),
                  (r"D:\app\short.exe", "GpuPreference=2;")]
        fake = FakeEnum(values, need_chars=1000)
        gm.advapi32 = fake
        got = gm.list_gpu_prefs()
        self.assertEqual([exe for exe, _v in got], [v[0] for v in values])
        self.assertEqual(fake.name_caps[0], 512, "第一次用小缓冲探")
        self.assertGreater(fake.name_caps[1], 1000, "MORE_DATA 之后要扩容")

    def test_short_values_still_work(self):
        fake = FakeEnum([(r"D:\app\a.exe", "GpuPreference=2;")],
                        need_chars=10)
        gm.advapi32 = fake
        self.assertEqual(gm.list_gpu_prefs(),
                         [(r"D:\app\a.exe", "GpuPreference=2;")])
        self.assertEqual(set(fake.name_caps), {512},
                         "够用时不该反复扩容")


class SingletonGate(unittest.TestCase):
    """并发实例会同时写注册表和 history.jsonl, 第二个必须退出。"""

    class _Mutex:
        def __init__(self):
            self.argtypes = None

        def __call__(self, *_a):
            return 0

    class _FakeKernel:
        def __init__(self, last_error):
            self.last_error = last_error
            self.CreateMutexW = SingletonGate._Mutex()

    class _FakeCtypes:
        def __init__(self, last_error):
            self.last_error = last_error

        def WinDLL(self, *_a, **_k):
            return SingletonGate._FakeKernel(self.last_error)

        def get_last_error(self):
            return self.last_error

    def test_second_instance_refuses(self):
        saved = gm.ctypes
        gm.ctypes = self._FakeCtypes(183)   # ERROR_ALREADY_EXISTS
        try:
            self.assertFalse(gm.ensure_singleton())
        finally:
            gm.ctypes = saved

    def test_first_instance_proceeds(self):
        saved = gm.ctypes
        gm.ctypes = self._FakeCtypes(0)
        try:
            self.assertTrue(gm.ensure_singleton())
        finally:
            gm.ctypes = saved

    def test_console_monitor_also_checks(self):
        """老代码只在 --tray 建互斥体, 命令行双实例没人拦。"""
        saved_argv, saved = sys.argv, (gm.load_config, gm.ensure_singleton)
        sys.argv = ["gpu_monitor.py"]
        gm.load_config = lambda _p: dict(gm.DEFAULT_CONFIG)
        gm.ensure_singleton = lambda: False
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                gm.main()
            self.assertIn("已有 GPU 监控实例在运行", buf.getvalue())
        finally:
            sys.argv = saved_argv
            gm.load_config, gm.ensure_singleton = saved

    def test_double_click_tray_when_running_tells_the_user(self):
        """双击托盘版撞上互斥体不能静默消失。

        打包版是 --noconsole 的 pythonw: 老代码 return 之前连一行"已有
        实例"都印不出来, 用户只看到双击后什么都没发生。
        """
        saved_argv, saved = sys.argv, (gm.ensure_singleton, gm.user32)
        sys.argv = ["gpu_monitor.py", "--tray"]
        gm.ensure_singleton = lambda: False
        boxes = []
        gm.user32 = type("U", (), {"MessageBoxW": staticmethod(
            lambda *a: boxes.append(a) or 0)})()
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                gm.main()
        finally:
            sys.argv = saved_argv
            gm.ensure_singleton, gm.user32 = saved
        self.assertEqual(len(boxes), 1)
        text, title = boxes[0][1], boxes[0][2]
        self.assertIn("已在运行", text)
        self.assertIn("托盘", text)
        self.assertIn("GPU", title)

    def test_ensure_stays_quiet(self):
        """看门狗每 2 分钟例行 --ensure, 撞互斥体也必须一声不吭。"""
        saved_argv, saved = sys.argv, (gm.ensure_singleton, gm.user32)
        sys.argv = ["gpu_monitor.py", "--ensure"]
        gm.ensure_singleton = lambda: False
        boxes = []
        gm.user32 = type("U", (), {"MessageBoxW": staticmethod(
            lambda *a: boxes.append(a) or 0)})()
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                gm.main()
        finally:
            sys.argv = saved_argv
            gm.ensure_singleton, gm.user32 = saved
        self.assertEqual(boxes, [])


class MigrationReporting(LoopHarness):
    """迁移结果要如实上报: 写注册表和重启进程是两件事。"""

    def test_restart_failure_still_counts_as_success(self):
        """taskkill 被杀软拦下时, 首选项其实已经写成功了。"""
        def boom(_pid, _full):
            raise OSError("taskkill 被拒绝")

        gm.restart_process = boom
        self.run_monitor([{100: 80.0}] * 3,
                         cfg_overrides={"auto_restart": True})
        self.assertEqual(self.prefs.get(HEAVY), "GpuPreference=2;")
        titles = [title for title, _msg in self.notes]
        self.assertIn("GPU 迁移成功", titles)
        self.assertNotIn("GPU 迁移失败", titles)
        self.assertTrue(any("自动重启失败" in line for line in self.log_lines),
                        "重启失败要单独说, 不能冒充迁移失败")

    def test_registry_failure_reports_failure(self):
        def boom(_path, _value="GpuPreference=2;"):
            raise OSError("注册表拒写")

        gm.set_gpu_preference = boom
        self.run_monitor([{100: 80.0}] * 3)
        titles = [title for title, _msg in self.notes]
        self.assertIn("GPU 迁移失败", titles)
        self.assertNotIn("GPU 迁移成功", titles)
        self.assertEqual(self.prefs, {})


class TrayMonitorDeath(unittest.TestCase):
    """监控线程死掉时, 托盘不能继续装作还在监控。"""

    def setUp(self):
        import gpu_tray
        self.tray = gpu_tray
        self.dir = tempfile.mkdtemp(prefix="gpumig-tray-")
        self.saved_dir = gpu_tray._DIR
        self.saved_cmd = gpu_tray.cmd_monitor
        self.saved_notify = gm.notify
        gpu_tray._DIR = self.dir
        self.notes = []
        gm.notify = lambda t, m: self.notes.append((t, m))

    def tearDown(self):
        self.tray._DIR = self.saved_dir
        self.tray.cmd_monitor = self.saved_cmd
        gm.notify = self.saved_notify
        shutil.rmtree(self.dir, ignore_errors=True)

    def _app(self):
        app = object.__new__(self.tray.TrayApp)
        app.cfg, app.config_path = {}, None
        app.stop = app.monitor_dead = app.paused = False
        app.panel_request = False
        app._title_base = "GPU 监控"
        app.icon = type("I", (), {"title": "", "icon": None})()
        app._before_cycle = app._on_sample = app._on_history_point = \
            lambda *_a: None
        return app

    def test_dead_monitor_is_announced(self):
        def boom(*_a, **_k):
            raise RuntimeError("采样线程故意炸")
        self.tray.cmd_monitor = boom
        app = self._app()
        app._monitor_thread()
        self.assertTrue(app.monitor_dead)
        self.assertTrue(app.stop, "before_cycle 的等待循环要能退出")
        self.assertIn("监控已停止", app.icon.title)
        self.assertEqual([title for title, _m in self.notes],
                         ["GPU 监控已停止"])
        with open(os.path.join(self.dir, "tray_error.log"),
                  encoding="utf-8") as f:
            self.assertIn("RuntimeError: 采样线程故意炸", f.read())

    def test_hotkey_hooks_are_handed_to_the_monitor(self):
        """DEFAULT_CONFIG 广告了 hotkeys, 托盘不给回调就一个都注册不上。"""
        seen = {}
        self.tray.cmd_monitor = lambda _cfg, _path, hooks=None: seen.update(
            hooks or {})
        app = self._app()
        app._monitor_thread()
        self.assertIn("hotkey_panel", seen)
        self.assertIn("hotkey_pause", seen)
        seen["hotkey_panel"]()
        self.assertTrue(app.panel_request,
                        "热键线程只置位, 开面板交给轮询线程")
        seen["hotkey_pause"]()
        self.assertTrue(app.paused)


def release_tray_icon_class(app):
    """反注册 TrayApp 建 pystray.Icon 时注册的托盘窗口类。

    pystray._win32.Icon.__init__ 会注册窗口类, 类名是
    '%s%dSystemTrayIcon' % (name, id(self)); 而反注册只发生在
    mainloop 收尾的 finally 里。测试里 TrayApp 建完从来不 run 这个
    图标, 注册就一直漏在进程里: 之后哪个新 Icon 的 id(self) 复用了
    同一个地址, RegisterClassEx 立刻撞 WinError 1410
    (ERROR_CLASS_ALREADY_EXISTS, "类已存在"), 而且报在 setUp 里,
    看着像随机故障。实测连建 300 个 TrayApp、中间穿插正常分配,
    第 9 个就炸(脚本 .tmptest/rea/_repro_1410b.py)。

    建完立刻反注册是安全的: 窗口类只在 CreateWindowEx 时用得到,
    而测试从不 run 这个图标; 真程序里图标一直 run 到退出, mainloop
    收尾时 pystray 自己反注册, 走不到这条路。
    """
    icon = getattr(app, "icon", None)
    atom = getattr(icon, "_atom", None)
    if atom and hasattr(icon, "_unregister_class"):
        icon._unregister_class(atom)


class TrayIconClassIsReleased(unittest.TestCase):
    """建 TrayApp 注册的托盘窗口类, 建完必须已经不在 user32 里。

    这不是洁癖: pystray 的 Icon.__init__ 注册窗口类, 反注册只发生在
    mainloop 收尾。测试里 TrayApp 建完从不 run, 注册漏在进程里,
    之后新 Icon 复用同一地址就撞 WinError 1410 —— 偶发挂在
    TraySingleInterpreter / TrayPanelKeyboardNav 的 setUp 里, 报的是
    "类已存在", 查半天查不到用例头上(详见 HANDOFF §180)。
    直接查窗口类还在不在, 比"跑全套看红不红"确定性高得多。
    """

    def _registered(self, class_name):
        """user32 里还注册着这个窗口类吗(GetClassInfoExW)。"""
        from pystray._util import win32
        info = win32.WNDCLASSEX()
        info.cbSize = ctypes.sizeof(win32.WNDCLASSEX)
        get = ctypes.windll.user32.GetClassInfoExW
        get.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p,
                        ctypes.POINTER(win32.WNDCLASSEX))
        get.restype = ctypes.c_int
        return bool(get(win32.GetModuleHandle(None), class_name,
                        ctypes.byref(info)))

    def test_the_class_is_gone_right_after_construction(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = os.path.join(d, "config.json")
            with io.open(cfg, "w", encoding="utf-8") as f:
                json.dump({"threshold_percent": 30}, f)
            app = gpu_tray.TrayApp(cfg)
            icon = app.icon
            class_name = "%s%dSystemTrayIcon" % (icon.name, id(icon))
            self.assertTrue(self._registered(class_name),
                            "前提没变: TrayApp.__init__ 确实注册了窗口类")
            release_tray_icon_class(app)
            self.assertFalse(self._registered(class_name),
                             "建完 TrayApp 必须把窗口类反注册掉, 不然"
                             "后面同地址的 Icon 会撞 WinError 1410")


class TraySingleInterpreter(unittest.TestCase):
    """三个窗口必须共用同一个 Tcl 解释器, 而且整个进程只有一个 mainloop。

    老实现给面板/设置/详情各开一个 tk.Tk() 且各跑一个 mainloop(), 三个
    解释器并发进出 Tcl —— tkinter 不允许这么用, 偶发把进程整个带崩。
    这里用替身 tkinter 假装一条真实的事件循环: 替身 mainloop 跑在 UI 线程
    里逐个派发 after 回调, 主线程只负责发请求和等结果, 于是"建了几个
    root、窗口都挂在谁下面、请求由谁执行"全都被钉死。
    """

    def setUp(self):
        import gpu_tray
        self.gt = gpu_tray
        self.saved_tk, self.saved_ttk = gpu_tray.tk, gpu_tray.ttk
        self.release = threading.Event()
        self.fake_tk = mock.MagicMock(name="tk")
        self.host = self.fake_tk.Tk.return_value
        self.windows = []

        def toplevel(*_args, **_kwargs):
            win = mock.MagicMock(name="toplevel")
            win.geometry.return_value = "1020x360"
            self.windows.append(win)
            return win

        def fake_mainloop():
            # 真 Tcl 的 mainloop 会把每个 after 回调派发一次; 替身照做, 而且
            # 必须跑在 UI 线程里 —— 主线程自己触发回调就测不出线程归属了。
            seen = 0
            while not self.release.is_set():
                pending = list(self.host.after.call_args_list)[seen:]
                seen = len(self.host.after.call_args_list)
                for call in pending:
                    if self.release.is_set():
                        break
                    call.args[1]()
                self.release.wait(0.01)

        self.fake_tk.Toplevel.side_effect = toplevel
        self.host.mainloop.side_effect = fake_mainloop
        gpu_tray.tk = self.fake_tk
        gpu_tray.ttk = mock.MagicMock(name="ttk")
        gpu_tray.ttk.Treeview.return_value.column.return_value = 120
        self.dir = tempfile.mkdtemp(prefix="gpumig-ui-")
        self.path = os.path.join(self.dir, "config.json")
        # _UI_FILE 也必须一起指到临时目录。config.json 指走了、它没指走,
        # 于是 test_closing_a_window_frees_the_slot 走 on_close 时把仓库里
        # 那份真实的布局覆盖了: 列宽全是替身 tree.column 的返回值, geometry
        # 是替身 Toplevel 的返回值 —— 每跑一遍全套测试, 开发者自己的面板
        # (列宽/筛选词/排序列/置顶)就被冲一次, 且无法恢复。
        self.ui_file = os.path.join(self.dir, "panel_ui.json")
        self.saved_ui_file = gpu_tray._UI_FILE
        gpu_tray._UI_FILE = self.ui_file
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"threshold_percent": 30}, f)
        self.app = gpu_tray.TrayApp(self.path)
        release_tray_icon_class(self.app)

    def tearDown(self):
        self.release.set()
        if self.app._ui_thread is not None:
            self.app._ui_thread.join(timeout=5)
        self.gt.tk, self.gt.ttk = self.saved_tk, self.saved_ttk
        self.gt._UI_FILE = self.saved_ui_file
        shutil.rmtree(self.dir, ignore_errors=True)

    def _wait_for(self, condition, timeout=5.0, msg="条件始终不成立"):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if condition():
                return
            time.sleep(0.01)
        self.fail(msg)

    def test_all_windows_share_one_interpreter(self):
        self.app._on_open_panel()
        self._wait_for(lambda: self.app._ui_windows == 1, msg="面板没建起来")
        self.app._on_open_settings()
        self._wait_for(lambda: self.app._ui_windows == 2, msg="设置没建起来")
        self.app._ui_post(self.app._detail_build, 1234,
                          ["a.exe", "1234", "1%", "1%", "0%", "0", "0"])
        self._wait_for(lambda: self.app._ui_windows == 3, msg="详情没建起来")

        self.assertEqual(self.fake_tk.Tk.call_count, 1,
                         "整个进程只允许存在一个 Tcl 解释器")
        self.assertEqual(len(self.windows), 3,
                         "面板/设置/详情都该是 root 的 Toplevel")
        masters = {c.args[0]
                   for c in self.fake_tk.Toplevel.call_args_list}
        self.assertEqual(masters, {self.host})
        self.assertEqual(self.host.mainloop.call_count, 1, "只跑一个 mainloop")
        self.assertTrue(self.app.panel_open)
        self.assertTrue(self.app._settings_open)

    def test_the_panel_remembers_the_topmost_switch(self):
        """置顶默认开, 但关掉之后要记住。

        全屏游戏时一个置顶小窗正好挡在画面中间,
        关掉了下次开面板又自动置顶的话, 这个开关等于没有。
        """
        ui_file = os.path.join(self.dir, "panel_ui.json")
        with open(ui_file, "w", encoding="utf-8") as f:
            json.dump({"geometry": "1040x470", "topmost": False}, f)

        self.app._on_open_panel()

        def built():
            # _ui_windows 在搭面板的入口就 +1 了, 等它等不完;
            # WM_DELETE_WINDOW 是最后才注册的, 它在就说明搭完了。
            return (len(self.windows) == 1
                    and any(c.args and c.args[0] == "WM_DELETE_WINDOW"
                            for c in self.windows[-1].protocol.call_args_list))

        self._wait_for(built, msg="面板没搭完")
        win = self.windows[-1]
        topmost = [c.args[1] for c in win.attributes.call_args_list
                   if c.args and c.args[0] == "-topmost"]
        self.assertEqual(topmost, [False],
                         "上次关掉的置顶, 开面板不该又强行打开")

        # 点一下开关再点一下: attributes 得跟着翻, 标签也得跟着改
        btn = [c for c in self.fake_tk.Button.call_args_list
               if str(c.kwargs.get("text", "")).startswith("置顶")][-1]
        self.assertEqual(btn.kwargs["text"], "置顶: 关")
        btn.kwargs["command"]()
        self.assertEqual(win.attributes.call_args_list[-1].args,
                         ("-topmost", True))
        btn.kwargs["command"]()
        self.assertEqual(win.attributes.call_args_list[-1].args,
                         ("-topmost", False))

        close = [c.args[1] for c in win.protocol.call_args_list
                 if c.args and c.args[0] == "WM_DELETE_WINDOW"][-1]
        close()
        with open(ui_file, encoding="utf-8") as f:
            self.assertFalse(json.load(f)["topmost"],
                             "关窗时要把当前置顶状态写回去")

    def test_panel_ui_is_written_atomically(self):
        u"""panel_ui.json 也得走原子写。

        直接 open(_, "w") + json.dump 和 config.json 旧违一样:
        写到一半被杀就留半截 JSON, 而这份文件跑的
        是靠近 WM_DELETE_WINDOW 的关窗路径 —— 关窗时被 taskkill
        的概率不低。读一方面已经具备摘要回退能力,
        但丢掉全部布局(位置/列宽/筛选词)仍然是真损失。
        """
        ui_file = os.path.join(self.dir, "panel_ui.json")
        saved_write = self.gt.write_json_dict
        self.addCleanup(setattr, self.gt, "write_json_dict", saved_write)
        seen = []

        def fake_write(path, data):
            seen.append((path, sorted(data)))
            return saved_write(path, data)

        self.gt.write_json_dict = fake_write
        self.app._on_open_panel()

        def built():
            return (len(self.windows) == 1
                    and any(c.args and c.args[0] == "WM_DELETE_WINDOW"
                            for c in self.windows[-1].protocol.call_args_list))

        self._wait_for(built, msg="面板没搭完")
        close = [c.args[1] for c in self.windows[-1].protocol.call_args_list
                 if c.args and c.args[0] == "WM_DELETE_WINDOW"][-1]
        close()
        self.assertEqual(len(seen), 1, "关窗要通过原子写落盘")
        self.assertEqual(seen[0][0], ui_file)
        for key in ("geometry", "topmost", "filter", "sort", "widths"):
            self.assertIn(key, seen[0][1])

    def test_the_panel_remembers_the_filter_and_the_sort_column(self):
        """筛选词和排序列也要记住。

        Web 面板的筛选词存在 localStorage 里, 托盘一关就忘的话,
        同一个动作在两个界面上付出不一样的代价。
        """
        ui_file = os.path.join(self.dir, "panel_ui.json")
        with open(ui_file, "w", encoding="utf-8") as f:
            json.dump({"geometry": "1040x470", "filter": "edge",
                       "sort": {"col": "pid", "desc": False}}, f)

        self.app._on_open_panel()

        def built():
            return (len(self.windows) == 1
                    and any(c.args and c.args[0] == "WM_DELETE_WINDOW"
                            for c in self.windows[-1].protocol.call_args_list))

        self._wait_for(built, msg="面板没搭完")
        # 第一帧就得带着筛选词刷, 不然开面板瞬间先闪一遍全量
        self.assertEqual(self.app.filter_text, "edge")
        self.assertEqual(self.app.sort_state,
                         {"col": "pid", "desc": False})
        fvar = self.fake_tk.StringVar.call_args_list[-1]
        self.assertEqual(fvar.kwargs.get("value",
                                         fvar.args[0] if fvar.args else None),
                         "edge", "筛选框要带着上次的词出场")

        self.app._set_filter("chrome")
        close = [c.args[1] for c in self.windows[-1].protocol.call_args_list
                 if c.args and c.args[0] == "WM_DELETE_WINDOW"][-1]
        close()
        with open(ui_file, encoding="utf-8") as f:
            ui = json.load(f)
        self.assertEqual(ui["filter"], "chrome", "关窗要把筛选词写回去")
        self.assertEqual(ui["sort"], {"col": "pid", "desc": False})

    def test_a_nondict_saved_layout_does_not_kill_the_panel(self):
        """panel_ui.json 存成 [] / "abc" 也是合法 JSON, 面板不能因此打不开。

        这文件是人也能改的。老代码 ui = json.load(f) 之后直接 ui.get(...),
        顶层不是对象就 AttributeError, 被 _panel_build 的总 except 吞掉 ——
        窗口建了一半扔下, 而且每次点"打开实时面板"都照样炸, 用户看到的是
        "菜单点了没反应"。
        """
        for junk in ("[]", '"abc"', "123", "null"):
            ui_file = os.path.join(self.dir, "panel_ui.json")
            with open(ui_file, "w", encoding="utf-8") as f:
                f.write(junk)
            self.app.panel_open = False
            self.app._on_open_panel()

            def built():
                return (len(self.windows) >= 1
                        and any(c.args and c.args[0] == "WM_DELETE_WINDOW"
                                for c in self.windows[-1].protocol
                                .call_args_list))

            self._wait_for(built, msg="面板被 panel_ui.json=%s 打死了" % junk)
            close = [c.args[1] for c in self.windows[-1].protocol
                     .call_args_list
                     if c.args and c.args[0] == "WM_DELETE_WINDOW"][-1]
            close()
            self._wait_for(lambda: self.app._ui_windows == 0,
                           msg="面板没能正常关掉")
            self.windows.clear()

    def test_a_garbage_saved_sort_falls_back_to_the_default(self):
        """panel_ui.json 是外部文件, 列名不合法不能带崩面板。"""
        ui_file = os.path.join(self.dir, "panel_ui.json")
        before = dict(self.app.sort_state)
        with open(ui_file, "w", encoding="utf-8") as f:
            json.dump({"geometry": "1x1", "sort": {"col": "rm -rf"}}, f)

        self.app._on_open_panel()

        def built():
            return (len(self.windows) == 1
                    and any(c.args and c.args[0] == "WM_DELETE_WINDOW"
                            for c in self.windows[-1].protocol.call_args_list))

        self._wait_for(built, msg="面板没搭完")
        self.assertEqual(self.app.sort_state, before,
                         "非法列名要退回默认排序, 不能照单全收")

    def test_clicking_a_column_header_resorts_right_away(self):
        """点列头要当场重排, 不能等下一轮 1 秒刷新。

        "复原排序"按钮是立即刷的, 表头回调却只改 sort_state: 同一种
        操作两种手感, 用户点完盯着表格的那一秒看到的还是旧顺序。
        测试里 Toplevel.after 不会被替身事件循环派发, 所以这一刻
        表格真被刷过, 只能是列头那一下自己触发的。
        """
        self.app._on_open_panel()

        def built():
            return (len(self.windows) == 1
                    and any(c.args and c.args[0] == "WM_DELETE_WINDOW"
                            for c in self.windows[-1].protocol.call_args_list))

        self._wait_for(built, msg="面板没搭完")
        tree = self.gt.ttk.Treeview.return_value
        cmds = {c.args[0]: c.kwargs["command"]
                for c in tree.heading.call_args_list
                if c.args and c.kwargs.get("command")}
        self.assertIn("pid", cmds, "表头没注册点击回调")
        before = tree.delete.call_count
        cmds["pid"]()
        self.assertEqual(self.app.sort_state["col"], "pid",
                         "点列头要切换排序列")
        self.assertGreater(tree.delete.call_count, before,
                           "点列头没有立即重排表格, 要等下一轮刷新")

    def test_requests_run_in_the_ui_thread(self):
        seen = []
        self.app._ui_post(lambda: seen.append(threading.current_thread()))
        self._wait_for(lambda: seen, msg="UI 线程没有执行请求")
        self.assertEqual(len(seen), 1)
        self.assertIsNot(seen[0], threading.current_thread(),
                         "跨线程递过来的请求要在 UI 线程里执行")
        self.assertIs(seen[0], self.app._ui_thread,
                      "请求必须落在持有解释器的那个线程上")

    def test_failed_build_releases_the_window_slot(self):
        self.fake_tk.Toplevel.side_effect = RuntimeError("起不来")
        self.app._on_open_panel()
        ran = []
        self.app._ui_post(lambda: ran.append(1))
        self._wait_for(lambda: ran and self.fake_tk.Tk.called,
                       msg="UI 线程没有跑完这批请求")
        self.assertEqual(self.app._ui_windows, 0, "建失败不该占着窗口计数")
        self.assertFalse(self.app.panel_open, "建失败要把打开标志复位")

    def test_closing_a_window_frees_the_slot(self):
        self.app._on_open_panel()
        self._wait_for(lambda: self.app._ui_windows == 1, msg="面板没建起来")
        window = self.windows[0]
        self._wait_for(lambda: window.protocol.called,
                       msg="面板没注册 WM_DELETE_WINDOW")
        self.app._ui_post(window.protocol.call_args.args[1])
        self._wait_for(lambda: self.app._ui_windows == 0,
                       msg="关闭窗口没有释放计数")
        self.assertFalse(self.app.panel_open)

    def test_detail_window_survives_a_real_process_handle(self):
        """详情窗拿真进程句柄换算启动时间, 不能被自身 except 吞掉。

        `dw` 数组下标取出来本来就是 int, 多包一层 `ctypes.c_ulonglong` 就
        没法做浮点除了 —— 真句柄一走到这里就 TypeError, 窗口建一半被扔下
        (计数退还, 屏幕上还留个孤儿窗)。mock 的 GetProcessTimes 只会回假值,
        抓不到这条, 所以这里拿当前进程的真 pid 跑。
        """
        pid = os.getpid()
        done = []
        self.app._ui_post(self.app._detail_build, pid,
                          ["python.exe", str(pid), "1%", "1%", "0%", "0", "0"])
        # 哨兵排在建窗后面: 它跑完说明整个 build 都跑完了
        self.app._ui_post(lambda: done.append(1))
        self._wait_for(lambda: done and self.app._ui_windows == 1,
                       msg="详情窗没建起来(疑似内部异常被吞)")

        labels = [c.kwargs["text"] for c in self.fake_tk.Label.call_args_list
                  if "text" in c.kwargs]
        stamps = [t for t in labels
                  if len(t) == 19 and t[4] == "-" and t[10] == " "]
        self.assertTrue(stamps, f"启动时间没能从真进程句柄算出来: {labels}")


    def test_detail_reads_the_clicked_row_and_flags_a_gone_pid(self):
        """详情窗每个数都得是点击那一行的同一刻, pid 走了还必须说一声。

        面板每秒刷一次, 双击落在两次刷新之间时进程可能正好退出、pid 被
        复用, 或者从"真在算"掉成噪声行。老代码 GPU% 读点击那一行、显存
        读当前快照, 同一个窗口里就能出现"45.2% 却是 0MB"; pid 没了也只会
        得到一排 0, 分不清是闲着还是已经走了。
        """
        saved = self.gt.pid_to_name
        self.gt.pid_to_name = lambda pid: ("gone.exe", r"D:\app\gone.exe")
        # 这一轮快照里已经没有 1234 了
        self.app.snapshot = {"pid_names": {}, "util_by_pid": {},
                             "gpu_all_by_pid": {}, "dgpu_util_by_pid": {},
                             "shared_by_pid": {}, "dedicated_by_pid": {}}
        try:
            vals = ["gone.exe", "1234", "45.2%", "45.2%", "0.0%",
                    "120", "40", ""]
            self.app._ui_post(self.app._detail_build, 1234, list(vals))
            done = []
            self.app._ui_post(lambda: done.append(1))
            self._wait_for(lambda: done and self.app._ui_windows == 1,
                           msg="详情窗没建起来(疑似内部异常被吞)")
        finally:
            self.gt.pid_to_name = saved

        labels = [c.kwargs["text"] for c in self.fake_tk.Label.call_args_list
                  if "text" in c.kwargs]
        self.assertIn("45.2% / 45.2% / 0.0%", labels, labels)
        self.assertIn("120 MiB / 40 MiB", labels,
                      f"显存读成了另一刻的快照, 不是点击那一行: {labels}")
        self.assertTrue(any("已不在本轮采样" in t for t in labels),
                        f"pid 走了却一个字都不说: {labels}")

    def test_the_detail_window_offers_escape_as_a_way_out(self):
        u"""详情窗也要认 Esc。

        面板那边 Esc 早就绑定上了; 详情窗只有一个"关闭"按钮, 键盘
        用户得把手挪回鼠标去点它 —— 而这个窗存在的全部理由就是
        让键盘用户少碰鼠标 (§115 之后回车进详情、Del 永不迁移)。
        """
        saved = self.gt.pid_to_name
        self.gt.pid_to_name = lambda pid: ("gone.exe", None)
        try:
            self.app._ui_post(self.app._detail_build, 1234,
                              ["gone.exe", "1234", "9%", "9%",
                               "0%", "0", "0", ""])
            done = []
            self.app._ui_post(lambda: done.append(1))
            self._wait_for(lambda: done and self.app._ui_windows == 1,
                           msg="详情窗没建起来(疑似内部异常被吞)")
        finally:
            self.gt.pid_to_name = saved
        keys = [c.args[0] for c in self.windows[-1].bind.call_args_list
                if c.args]
        self.assertIn("<Escape>", keys,
                      f"详情窗没给键盘留出口: {keys}")

    def test_detail_window_without_a_path_says_so_and_keeps_buttons_safe(self):
        """系统进程只有名字: 界面要写明白, 按钮也不能拿 None 去写注册表。"""
        saved = self.gt.pid_to_name
        self.gt.pid_to_name = lambda pid: ("System", None)
        try:
            self.app._ui_post(self.app._detail_build, 4,
                              ["System", "4", "0%", "0%", "0%", "0", "0"])
            done = []
            self.app._ui_post(lambda: done.append(1))
            self._wait_for(lambda: done and self.app._ui_windows == 1,
                           msg="详情窗没建起来(疑似内部异常被吞)")
        finally:
            self.gt.pid_to_name = saved

        labels = [c.kwargs["text"] for c in self.fake_tk.Label.call_args_list
                  if "text" in c.kwargs]
        self.assertIn("未知 (需要管理员权限)", labels)
        self.assertNotIn("None", labels, "不能把 None 直接摆到界面上")
        set_btn = [c for c in self.fake_tk.Button.call_args_list
                   if c.kwargs.get("text") == "立即设为独显"][-1]
        set_btn.kwargs["command"]()        # 以前这里 os.path.isfile(None) 会炸
        self.assertEqual(self.windows[-1].title.call_args[0][0],
                         "拿不到完整路径, 写不了 GPU 首选项")


    def test_summary_cards_shrink_together_in_a_narrow_window(self):
        '''六张汇总卡得能一起缩短, 否则窄窗口下右边几张被切到视口外。

        grid + uniform 只会分多余空间, 列的请求宽度有下限, 窗口一窄还是
        把右边的卡挤出视口; pack(expand=True) 才是一行等分。真机冒烟见
        .tmptest/smoke_panel6.py (500px 窗口下六张卡全部完整可见)。
        '''
        self.app._on_open_panel()
        self._wait_for(lambda: self.app._ui_windows == 1, msg="面板没建起来")
        window = self.windows[0]
        self._wait_for(lambda: window.protocol.called,
                       msg="面板没注册 WM_DELETE_WINDOW")
        packs = self.fake_tk.Frame.return_value.pack.call_args_list
        cards = [c for c in packs
                 if c.kwargs.get("side") == "left"
                 and c.kwargs.get("expand") is True]
        want = len(gm.panel_summary(self.app.snapshot or {}))
        self.assertEqual(len(cards), want,
                         "每张汇总卡都要 pack(expand=True) 才能一起缩短")

    def _open_settings_and_find_save(self):
        # _settings_open 在投递前就被置真, 等它等于不等; 
        # 要等 UI 线程真把窗口和保存键建出来
        before = len(self.windows)
        self.app._on_open_settings()
        self._wait_for(lambda: len(self.windows) > before,
                       msg="设置窗没建起来")
        self._wait_for(
            lambda: any(c.kwargs.get("command") is not None
                        for c in self.fake_tk.Button.call_args_list),
            msg="保存键没建起来")
        win = self.windows[-1]
        buttons = [c for c in self.fake_tk.Button.call_args_list
                   if c.kwargs.get("command") is not None]
        self.assertEqual(len(buttons), 1, "设置窗只该有一个带命令的按钮")
        return win, buttons[0].kwargs["command"]

    def _settings_vars(self, values):
        """按 add_entry 的顺序摆六格的值(采样周期在倒数第二格, 最后一格是 Web 端口)。"""
        vars_ = []
        def make(value=None, **_kw):
            var = mock.MagicMock(name="StringVar")
            var.get.return_value = value
            vars_.append(var)
            return var
        self.fake_tk.StringVar.side_effect = make
        # BooleanVar 也得给真值, 否则 json.dump 会撞上 MagicMock
        self.fake_tk.BooleanVar.side_effect = \
            lambda value=False, **_kw: mock.MagicMock(get=lambda: value)
        win, save = self._open_settings_and_find_save()
        self._wait_for(lambda: len(vars_) == 6,
                       msg="六格数字没建全")
        for var, value in zip(vars_, values):
            var.get.return_value = value
        return win, save

    def test_saving_a_new_web_port_says_a_restart_is_needed(self):
        u"""改了 Web 端口却说"热重载生效"是撒谎: 端口只在启动时注册一次。"""
        win, save = self._settings_vars(
            ["30", "1024", "40", "85", "2", "9999"])
        save()
        title = win.title.call_args.args[0]
        self.assertIn("需重启监控后生效", title,
                      f"端口改了就得说要重启, 实际说的是: {title}")

    def test_saving_the_same_web_port_still_promises_hot_reload(self):
        u"""端口没动就不能乱喊"要重启" —— 废话一样的提示等于没有提示。"""
        win, save = self._settings_vars(
            ["30", "1024", "40", "85", "2", "8787"])
        save()
        title = win.title.call_args.args[0]
        self.assertEqual(title, "已保存, 配置热重载生效")

    def test_a_bad_cell_and_a_new_port_are_both_reported(self):
        u"""同时填坏温度、又改了端口: 两件事都得说, 不能说一件瞒一件。"""
        win, save = self._settings_vars(
            ["30", "1024", "40", "abc", "2", "9999"])
        save()
        title = win.title.call_args.args[0]
        self.assertIn("温度提醒 °C 不是数字", title)
        self.assertIn("需重启监控后生效", title)

    def test_changing_the_sampling_interval_only_promises_hot_reload(self):
        u"""采样周期改就立即生效(下一轮就按新周期睡), 不能谎称要重启。

        web_port / hotkeys 启动时注册一次, 改它们才需要重启; interval_seconds 每轮都
        现读 cfg。这里钉死: 只改采样周期、端口没动时, 标题说的是
        "配置热重载生效", 而不是"需重启监控后生效"。
        """
        win, save = self._settings_vars(
            ["30", "1024", "40", "85", "2", "8787"])
        save()
        title = win.title.call_args.args[0]
        self.assertEqual(title, "已保存, 配置热重载生效")


class TrayPanelRows(unittest.TestCase):
    """面板的行排序 / 过滤 / 详情入口: 这里错一列, 用户看到的就是错的。"""

    def setUp(self):
        import gpu_tray
        self.tray = gpu_tray
        self.saved_pid_to_name = gpu_tray.pid_to_name
        self.app = object.__new__(gpu_tray.TrayApp)
        self.app.sort_state = {"col": "igpu", "desc": True}
        self.app.filter_text = ""
        self.app.lock = threading.Lock()
        self.app._name_cache = {}
        self.app.snapshot = None
        self.app.monitor_dead = False
        self.inserted = []
        self.posted = []

    def tearDown(self):
        self.tray.pid_to_name = self.saved_pid_to_name

    class _Tree:
        """只实现 _refresh_tree / _open_detail 用到的那几个方法。"""

        def __init__(self, sink, item="row0", values=()):
            self.sink = sink
            self._item = item
            self._values = values

        def delete(self, *_items):
            self.sink.append(("delete", _items))

        def insert(self, _parent, _pos, values=None, tags=None):
            self.sink.append(("insert", values))
            return self._item

        def get_children(self):
            return ()

        def identify_row(self, _y):
            return self._item

        def item(self, _iid, _what=None):
            return self._values

    class _Tip:
        def __init__(self):
            self.text = ""

        def config(self, text=None):
            self.text = text

    # ---- 排序 ----

    def test_same_column_toggles_and_new_column_resets(self):
        self.app._toggle_sort("igpu")          # 默认 igpu/降序 -> 翻升序
        self.assertEqual(self.app.sort_state,
                         {"col": "igpu", "desc": False})
        self.app._toggle_sort("name")          # 换列一律先降序
        self.assertEqual(self.app.sort_state, {"col": "name", "desc": True})
        self.app._toggle_sort("name")
        self.assertFalse(self.app.sort_state["desc"],
                         "再点同一列才翻方向")

    def test_numeric_columns_do_not_sort_as_strings(self):
        rows = [(1, ("a", 1, "9%", "9%", "9%", "1", "1", "")),
                (2, ("b", 2, "100%", "100%", "0%", "0", "0", ""))]
        self.app.sort_state = {"col": "gpu", "desc": False}
        out = self.app._sort_rows(rows)
        self.assertEqual([r[1][0] for r in out], ["a", "b"],
                         "数字列必须按数值排; 按字符串排会把 100% 排到 9% 前面")

    def test_sorting_and_the_detail_window_read_a_cell_the_same_way(self):
        u"""点表头排序与详情窗读数必须是同一个换算。

        以前排序自己写 `str(v).replace("%", "").replace(" MB", "")`，
        详情窗用 _row_num 的 rstrip("%") —— 同一列两种读法。列名改成
        "专用MiB" 之后, 万一哪一层把单位渲染进单元格, 老排序会把它读成
        0.0 整列沉底, 而详情窗还能读出真值。
        """
        rows = [(1, ("a", 1, "9.0%", "9.0%", "9.0%", "512 MiB",
                     "0", "")),
                (2, ("b", 2, "80.0%", "80.0%", "80.0%", "1024 MiB",
                     "0", "")),
                (3, ("c", 3, "1%", "1%", "1%", "?", "?", ""))]
        self.app.sort_state = {"col": "dmem", "desc": True}
        out = [r[1][0] for r in self.app._sort_rows(rows)]
        self.assertEqual(out, ["b", "a", "c"],
                         f"带单位的单元格必须按数值排, 坏的沉底: {out}")
        # 同一个单元格, 详情窗的读数和排序的读数必须一致
        self.assertEqual(self.tray._row_num(("a", "1024 MiB"), 1), 1024.0)
        self.assertEqual(self.tray._row_num(("a", "45.2%"), 1), 45.2)
        self.assertEqual(self.tray._row_num(("a", "120"), 1), 120.0)
        self.assertEqual(self.tray._row_num((), 3), 0.0,
                         "缺列既不能抛也不能当 120 用")

    def test_numbers_carrying_units_are_parsed(self):
        rows = [(1, ("a", 1, "1%", "1%", "1%", "10 MB", "10 MB", "")),
                (2, ("b", 2, "1%", "1%", "1%", "2 MB", "2 MB", ""))]
        self.app.sort_state = {"col": "dmem", "desc": True}
        out = self.app._sort_rows(rows)
        self.assertEqual([r[1][0] for r in out], ["a", "b"],
                         "带 MB 后缀的数字列也要按数值排")

    def test_unparsable_numbers_sink_to_the_bottom(self):
        rows = [(1, ("a", 1, "?", "?", "?", "?", "?", "")),
                (2, ("b", 2, "1%", "1%", "1%", "1", "1", "")),
                (3, ("c", 3, "0%", "0%", "0%", "0", "0", ""))]
        self.app.sort_state = {"col": "gpu", "desc": True}
        out = self.app._sort_rows(rows)
        self.assertEqual([r[1][0] for r in out], ["b", "c", "a"],
                         "解析不出数字的行必须排在 0 之后, 不能和 0 并列")

    def test_auto_order_unifies_the_three_surfaces(self):
        # row[0] 是 activity_key(GPU%、专用MB、共享MB 取最大);
        # "auto" 档和 --list / Web 面板同序, 并列按 pid 升序。
        rows = [
            (50.0, ("a.exe", 40, "50%", "50%", "0%", "0", "0", "")),
            (50.0, ("b.exe", 20, "50%", "50%", "0%", "0", "0", "")),
            (60.0, ("c.exe", 30, "60%", "0%", "60%", "0", "0", "")),
        ]
        self.app.sort_state = {"col": "auto", "desc": True}
        out = self.app._sort_rows(rows)
        self.assertEqual([r[1][1] for r in out], [30, 20, 40],
                         "自动档按活动量降序; 并列(40/20)要按 pid 升序")
        self.app.sort_state = {"col": "auto", "desc": False}
        out = self.app._sort_rows(rows)
        self.assertEqual([r[1][1] for r in out], [20, 40, 30],
                         "升序: 活动量升序, 并列仍按 pid 升序")

    def test_tied_rows_do_not_swap_places_between_refreshes(self):
        """主键并列时行序必须定死, 不能跟着 set 迭代顺序每秒换位。

        rows 是拿 set(pids) 迭代攒出来的: 同一份快照两次刷新,
        并列行(一堆 0.0% / 0MB)就能给出两种顺序 —— 表格在自己抖,
        用户刚想点的那一行跳到别处去了。
        """
        rows = [
            (5.0, ("b.exe", 11, "0%", "0%", "0%", "0", "0", "")),
            (5.0, ("a.exe", 22, "0%", "0%", "0%", "0", "0", "")),
            (5.0, ("c.exe", 33, "0%", "0%", "0%", "0", "0", "")),
        ]
        for desc in (True, False):
            self.app.sort_state = {"col": "gpu", "desc": desc}
            once = self.app._sort_rows(rows)
            twice = self.app._sort_rows(list(reversed(rows)))
            self.assertEqual([r[1][1] for r in once], [r[1][1] for r in twice],
                             f"desc={desc}: 同样的行, 两种传入顺序给出两种结果")
            self.assertEqual([r[1][1] for r in once], [11, 22, 33],
                             f"desc={desc}: 并列一律按 pid 升序收尾")

    def test_process_names_are_sorted_ignoring_case(self):
        """进程名列按大小写不敏感排, 和资源管理器一个口径。

        按 str() 排时大写码位全在小写前面: "Zebra.exe" 会排到
        "adc.exe" 前面, 同名的大小写变体(chrome.exe / Chrome.exe)
        也被拆到桌子两头, 一列名字读起来是跳的。
        """
        rows = [
            (0.0, ("chrome.exe", 2, "0%", "0%", "0%", "0", "0", "")),
            (0.0, ("Chrome.exe", 1, "0%", "0%", "0%", "0", "0", "")),
            (0.0, ("Zebra.exe", 3, "0%", "0%", "0%", "0", "0", "")),
            (0.0, ("adc.exe", 4, "0%", "0%", "0%", "0", "0", "")),
        ]
        self.app.sort_state = {"col": "name", "desc": False}
        out = self.app._sort_rows(rows)
        self.assertEqual([r[1][0].lower() for r in out],
                         ["adc.exe", "chrome.exe", "chrome.exe",
                          "zebra.exe"],
                         "名字列要按大小写不敏感排")
        self.assertEqual([r[1][1] for r in out], [4, 1, 2, 3],
                         "同名(忽略大小写)并列时按 pid 升序")

    def test_sort_button_text_nudges_back_to_the_default(self):
        # 默认档(auto)没有表头可点, 得靠按钮文案告诉用户怎么回到三面
        # 同序的活动量排序。
        f = self.tray.sort_button_text
        self.assertEqual(f({"col": "auto"}), "排序: 活动量(默认)")
        self.assertEqual(f({"col": "gpu"}), "复原到自动(GPU%)")
        self.assertEqual(f({"col": "name"}), "复原到自动(进程)")
        self.assertEqual(f({"col": "pref"}), "复原到自动(迁移状态)")

    def test_pause_button_text_reflects_the_paused_state(self):
        # 暂停后菜单要改口说"恢复": 一直写"暂停监控"会跟悬停的 [已暂停]
        # 对不上, 用户也不确定再点一下到底是暂停还是恢复。
        f = self.tray.pause_button_text
        self.assertEqual(f(False), "暂停监控")
        self.assertEqual(f(True), "恢复监控")

    # ---- 行过滤 / 条数上限 ----

    def _snapshot(self, pids):
        snap = {"util_by_pid": {}, "gpu_all_by_pid": {},
                "dgpu_util_by_pid": {}, "shared_by_pid": {},
                "dedicated_by_pid": {}, "igpu_luids": [0], "dgpu_luids": []}
        for pid, (gpu_all, mem_mb) in pids.items():
            snap["gpu_all_by_pid"][pid] = gpu_all
            snap["dedicated_by_pid"][pid] = int(mem_mb * 1024 * 1024)
        return snap

    def _refresh(self, snap):
        tree = self._Tree(self.inserted)
        tip = self._Tip()
        self.app._pid_name = lambda pid: f"p{pid}"
        self.app._pref_of = lambda _p: False
        self.app._gpu_name = lambda luid: f"gpu{luid}"
        self.app.snapshot = snap
        self.app._refresh_tree(tree, tip)
        return tree, tip

    def test_idle_processes_are_not_listed(self):
        snap = self._snapshot({1: (40.0, 0.0), 2: (0.0, 0.0),
                               3: (0.0, 3.0), 4: (0.05, 0.0),
                               5: (0.0, 0.5)})
        self._refresh(snap)
        names = [v[0] for kind, v in self.inserted if kind == "insert"]
        self.assertEqual(names, ["p1", "p3"],
                         "占用低于 0.1% 且显存不到 1MB 的行不该出现")

    def test_table_is_capped_at_thirty_rows(self):
        snap = self._snapshot({p: (1.0, 1.0) for p in range(100, 140)})
        self._refresh(snap)
        inserted = [v for kind, v in self.inserted if kind == "insert"]
        self.assertEqual(len(inserted), 30, "最多只画 30 行")

    def test_empty_snapshot_shows_the_placeholder_row(self):
        _, tip = self._refresh(self._snapshot({}))
        inserted = [v for kind, v in self.inserted if kind == "insert"]
        self.assertEqual(inserted, [("（当前无进程占用 GPU）", "-", "-", "-",
                                    "-", "-", "-", "-")])
        self.assertIn("核显: gpu0", tip.text)

    def test_the_panel_admits_it_has_not_sampled_yet(self):
        """启动头一秒里双击图标, 老代码给的是

        "当前无进程占用 GPU" —— 把"还没测"说成"测了是 0"。
        暂停在首轮之前时这句话会一直挂着, 用户看
        到的就是一叠谏报军情。
        """
        _, tip = self._refresh(None)
        inserted = [v for kind, v in self.inserted if kind == "insert"]
        self.assertEqual(inserted[0][0], gm.STARTING_ROW_TEXT)
        self.assertEqual(tip.text, "",
                         "还没快照就别接卡名了")

    def test_a_dead_monitor_is_not_reported_as_an_idle_machine(self):
        """监控线程死了更不能说"没人用 GPU"。

        启动就崩的话快照一直是 None, 面板会永远挂
        "当前无进程占用 GPU" —— 而托盘背书都已经写
        "GPU 监控已停止", 两处当着用户的面打架。
        """
        self.app.monitor_dead = True
        _, _tip = self._refresh(None)
        inserted = [v for kind, v in self.inserted if kind == "insert"]
        self.assertEqual(inserted[0][0], gm.STOPPED_ROW_TEXT)

    def test_the_tip_stops_promising_a_refresh_once_the_monitor_is_dead(self):
        """监控死了以后表格停在最后一份快照上,

        提示行再写"刷新: 1 秒"就是在承诺一件不会再发生的事。
        """
        self.app.monitor_dead = True
        _tree, tip = self._refresh(self._snapshot({1: (40.0, 0.0)}))
        self.assertIn("监控已停止", tip.text)
        self.assertNotIn("刷新: 1 秒", tip.text)

    def test_the_tip_still_counts_the_refresh_while_the_monitor_lives(self):
        """上一条的对照: 活着的时候该说的刷新节奏得说。"""
        _tree, tip = self._refresh(self._snapshot({1: (40.0, 0.0)}))
        self.assertIn("刷新: 1 秒", tip.text)

    # ---- 双击行进详情 ----

    def test_clicking_a_row_without_a_numeric_pid_opens_nothing(self):
        tree = self._Tree(self.inserted, values=("p1", "abc", "1%", "1%",
                                                 "0%", "0", "0", ""))
        self.app._ui_post = lambda fn, *a: self.posted.append((fn, a))
        self.app._open_detail(tree, type("E", (), {"y": 1})())
        self.assertEqual(self.posted, [], "PID 那列不是数字就不该弹详情")

    def test_percent_columns_keep_one_decimal_like_the_cli(self):
        self._refresh(self._snapshot({1: (0.4, 0.0)}))
        rows = [v for kind, v in self.inserted if kind == "insert"]
        self.assertEqual(rows[0][2], "0.4%",
                         "取整会把 0.4% 显示成 0%, 而 --list 显示 0.4%")

    def test_process_without_a_path_is_not_queried_for_a_preference(self):
        """完整路径拿不到时, 别拿 None 当注册表键去查。"""
        self.app._pid_name = lambda pid: "mystery.exe"
        asked = []
        self.app._pref_of = lambda p: asked.append(p) or False
        self.tray.pid_to_name = lambda pid: ("mystery.exe", None)
        self.app._gpu_name = lambda luid: "gpu0"
        # 不能走 _refresh: 它会把 _pref_of 盖成空操作, 那就什么都测不到
        tree = self._Tree(self.inserted)
        self.app.snapshot = self._snapshot({1: (40.0, 0.0)})
        self.app._refresh_tree(tree, self._Tip())
        self.assertEqual(asked, [], "没有完整路径就没有键可查")
        inserted = [v for kind, v in self.inserted if kind == "insert"]
        self.assertEqual(inserted[0][7], "", "连路径都没有, 谈不上已设独显")

    def test_clicking_a_row_posts_the_detail_request(self):
        vals = ("p1", "123", "1%", "1%", "0%", "0", "0", "")
        tree = self._Tree(self.inserted, values=vals)
        self.app._ui_post = lambda fn, *a: self.posted.append((fn, a))
        self.app._open_detail(tree, type("E", (), {"y": 1})())
        self.assertEqual(len(self.posted), 1)
        fn, args = self.posted[0]
        self.assertEqual(fn, self.app._detail_build,
                         "必须把点击的那一行交给详情窗, 不是别的回调")
        self.assertEqual(args, (123, list(vals)))

    class _LiveTree:
        u"""选中项要跨刷新存活, 就得有一张真的 item -> values 表。

        _Tree 的 insert 只往 sink 里记, 不长子行; 它的 item() 也只认
        一个固定 item。_reselect_pid 要按 PID 找回那一行, 这里把
        Treeview 相关的那几个方法按真语义实现一遍。
        """

        def __init__(self):
            self.rows = []
            self._sel = ()
            self.focused = None
            self.seen = []
            self._n = 0

        def delete(self, *_items):
            # 真 Tk 里选中项被删掉就没了; 这里必须跟着清, 否则替身会
            # 抱住一个已经不存在的 item, 把"选中项跨刷新存活"测成假的。
            gone = set(_items) if _items else {i for i, _v in self.rows}
            self.rows = [r for r in self.rows if r[0] not in gone]
            self._sel = tuple(i for i in self._sel if i not in gone)

        def insert(self, _parent, _pos, values=None, tags=None):
            self._n += 1
            iid = "i%d" % self._n
            self.rows.append((iid, values))
            return iid

        def get_children(self):
            return tuple(i for i, _v in self.rows)

        def item(self, iid, _what=None):
            for i, v in self.rows:
                if i == iid:
                    return v
            return ()

        def selection(self):
            return self._sel

        def selection_set(self, iid):
            self._sel = (iid,)

        def focus(self, iid):
            self.focused = iid

        def see(self, iid):
            self.seen.append(iid)

    def _render(self, tree, snap, count=None):
        u"""往同一棵树里灌一份快照 (面板每秒做的就是这件事)。"""
        self.app._pid_name = lambda pid: "p%d" % pid
        self.app._pref_of = lambda _p: False
        self.app._gpu_name = lambda luid: "gpu%d" % luid
        self.app.snapshot = snap
        self.app._refresh_tree(tree, self._Tip(), count=count)

    def _row_of(self, tree, pid):
        for iid in tree.get_children():
            if tree.item(iid)[1] == pid:
                return iid
        return None


    def test_the_selection_survives_the_next_refresh(self):
        u"""刷新会 delete + insert 一遍, 选中项不许跟着没。

        这是键盘导航能不能用的前提: 上下键选中的行每秒被踢回起点,
        用户就只剩鼠标一条路。按 PID 认行而不按行号认 —— 排序一变
        行号全变, PID 才是用户心里盯着的那个东西。
        """
        tree = self._LiveTree()
        self._render(tree, self._snapshot({111: (40.0, 0.0),
                                           222: (5.0, 0.0)}))
        first = self._row_of(tree, 222)
        self.assertIsNotNone(first, "先把 222 那一行选上")
        tree.selection_set(first)

        self._render(tree, self._snapshot({111: (41.0, 0.0),
                                           222: (6.0, 0.0)}))

        again = self._row_of(tree, 222)
        self.assertNotEqual(again, first,
                            "每次刷新都该是新的 item, 否则这条测的是恒等式")
        self.assertEqual(tree.selection(), (again,),
                         "每秒重渲染之后, 选中项还在同一个进程那一行")
        self.assertEqual(tree.focused, again, "焦点环要跟着选中项走")
        self.assertIn(again, tree.seen, "选中行得滚进可视区")

    def test_a_refresh_with_nothing_selected_selects_nothing(self):
        u"""一次都没选中过就不要自作主张高亮一行。

        这是刻意的选择: 常驻光标(htop 那样)会让一个"只打算瞄一眼"
        的监控面板始终有一条蓝杠。方向键的入口由 _seed_selection 负责,
        不在这里抢先。
        """
        tree = self._LiveTree()
        self._render(tree, self._snapshot({111: (40.0, 0.0)}))
        self.assertEqual(tree.selection(), (),
                         "没人点过就该是一张干净的表")

    def test_a_process_that_disappears_does_not_leak_its_selection(self):
        u"""选中的进程退出了, 不许顺手选中别的行。"""
        tree = self._LiveTree()
        self._render(tree, self._snapshot({111: (40.0, 0.0)}))
        tree.selection_set(self._row_of(tree, 111))
        self._render(tree, self._snapshot({222: (40.0, 0.0)}))
        self.assertEqual(tree.selection(), (),
                         "进程没了就什么都不选, 不能冒名选中别人")

    def test_the_status_line_reports_the_session_counters(self):
        u"""底部那一行会话累计: 轮数 / 命中阈值 / 已迁移。

        只报"刷新: 1 秒"的话, 监控在不在干活只能靠猜。参照 btop /
        bottom 把这类累计数摆到台面上。
        """
        tree = self._LiveTree()
        snap = dict(self._snapshot({111: (40.0, 0.0)}))
        snap.update({"rounds": 7, "hits": 3, "migrations": 1})
        count = self._Tip()
        self._render(tree, snap, count=count)
        self.assertIn("采样 7 轮", count.text)
        self.assertIn("命中阈值 3 次", count.text)
        self.assertIn("已迁移 1 个", count.text)

    def test_the_counter_line_survives_a_snapshot_without_the_keys(self):
        u"""没有这三个键的快照也要能渲染, 不能让刷新链断掉。

        _safe_refresh 的规矩: 一次异常就少刷新一帧, 而计数器是锦上
        添花, 不值得为它把整行状态行赔进去。
        """
        tree = self._LiveTree()
        count = self._Tip()
        self._render(tree, self._snapshot({111: (40.0, 0.0)}),
                      count=count)
        self.assertIn("采样 0 轮", count.text)

    def test_the_counter_line_stays_quiet_before_the_first_sample(self):
        u"""一份快照都还没有时要说"还没采到", 不要报 0 轮假装采过。"""
        tree = self._LiveTree()
        count = self._Tip()
        self._render(tree, None, count=count)
        self.assertIn("还没有采到数据", count.text)


    def test_the_placeholder_row_is_not_a_process(self):
        u"""占位行的 PID 列是 "-", 不是进程。

        键盘把 _open_detail / 永不迁移接到选中项上以后, 这条防线就是
        最后一道: 拿不到真实 PID 就什么都不许做, 否则回车会拿 "-" 去
        建详情窗, Del 会把 "-" 写进 exclude_processes。
        """
        empty = ("还没有采样到数据", "-", "-", "-", "-", "-", "-", "-")
        for vals in (empty, (), None, ("x", None), ("x", "12a"),
                     ("x", 12.5), ("x", "")):
            self.assertIsNone(self.tray._row_pid(vals),
                              "这一行不该被当成有 PID 的进程")
        self.assertEqual(self.tray._row_pid(("p1", 123, "1%", "1%",
                                             "0%", "0", "0", "")), 123)
        self.assertEqual(self.tray._row_pid(("p1", "123", "1%", "1%",
                                             "0%", "0", "0", "")), 123,
                         "渲染好的表里 PID 列可能是字符串")


    def test_settings_num_falls_back_to_the_effective_value(self):
        u"""填不是数字时, 存回去的必须是当前生效值。

        旧代码的兜底是写死的 20/1024/40/85/0:
        threshold_percent 默认早就是 50, 兜底却还写 20
        —— "没配这项的用户填错一次"会被存成一个
        和输入框里显示的生效值不一样的数字。
        """
        class _V:
            def __init__(self, v):
                self._v = v

            def get(self):
                return self._v

        cfg = dict(gm.DEFAULT_CONFIG)
        got = self.tray.TrayApp._settings_num(
            _V("很高"), cfg, "threshold_percent", float)
        self.assertEqual(got, gm.DEFAULT_CONFIG["threshold_percent"])
        self.assertEqual(
            self.tray.TrayApp._settings_num(_V("33"), cfg,
                                            "threshold_percent", float),
            33.0)
        self.assertEqual(
            self.tray.TrayApp._settings_num(_V("8788"), cfg,
                                            "web_port", int), 8788)

    def test_never_migrate_does_not_claim_success_on_write_failure(self):
        u"""写入失败时不许还提示"已加入" —— 那句是假的。

        config.json 解析不了/只读时 write_json_dict 返回
        False, 旧代码照样弹"已加入, 立即生效":
        用户以为排除了, 下一轮监控照旧把进程判成候选。
        """
        self.app.config_path = "/x/config.json"
        saved = self.tray.save_exclude_process
        self.tray.save_exclude_process = lambda path, name: False
        tip = self._Tip()
        try:
            self.app._never_migrate("game.exe", tip)
        finally:
            self.tray.save_exclude_process = saved
        self.assertNotIn("已加入", tip.text)
        self.assertIn("失败", tip.text)

    def test_never_migrate_confirms_with_the_written_state(self):
        self.app.config_path = "/x/config.json"
        saved = self.tray.save_exclude_process
        calls = []

        def fake(path, name):
            calls.append((path, name))
            return True

        self.tray.save_exclude_process = fake
        tip = self._Tip()
        try:
            self.app._never_migrate("game.exe", tip)
        finally:
            self.tray.save_exclude_process = saved
        self.assertEqual(calls, [("/x/config.json", "game.exe")],
                         "写的就是当前配置路径和进程名")
        self.assertIn("已把 game.exe 加入", tip.text)


class TrayPanelRenderGate(unittest.TestCase):
    """§181 面板周期刷新的"值变才重绘"闸。

    _refresh_tree 是整树 delete + insert 的 O(N) 重画, 采样周期默认 5s,
    于一秒一刷里 4/5 是同一份快照的重复重画。_panel_render_due 让数据/排序/
    筛选都没变时返回 False(跳过重画), 任一变了才 True。每种放行与跳过都钉死:
    漏一种, 要么该更新时不更新(闸太严), 要么退回每秒整树重画(闸太松)。
    """

    def setUp(self):
        import gpu_tray
        self.tray = gpu_tray
        self.app = object.__new__(gpu_tray.TrayApp)
        self.app.lock = threading.Lock()
        self.app.sort_state = {"col": "auto", "desc": True}
        self.app.filter_text = ""
        self.app.snapshot = None
        self.app._last_render_sig = None

    def _snap(self, ts):
        return {"snap_ts": ts}

    def test_first_frame_always_due(self):
        self.app.snapshot = self._snap(100.0)
        self.assertTrue(self.app._panel_render_due(), "首帧必须重画")

    def test_same_snapshot_second_tick_skipped(self):
        self.app.snapshot = self._snap(100.0)
        self.assertTrue(self.app._panel_render_due())
        self.assertFalse(self.app._panel_render_due(),
                         "同一份快照的第二次周期刷新必须跳过")

    def test_new_sample_redraws(self):
        self.app.snapshot = self._snap(100.0)
        self.assertTrue(self.app._panel_render_due())
        self.app.snapshot = self._snap(105.0)
        self.assertTrue(self.app._panel_render_due(), "新样本(snap_ts 变)必须放行")

    def test_sort_column_change_redraws(self):
        self.app.snapshot = self._snap(100.0)
        self.assertTrue(self.app._panel_render_due())
        self.app.sort_state = {"col": "name", "desc": True}
        self.assertTrue(self.app._panel_render_due(), "换排列列必须放行")

    def test_sort_direction_change_redraws(self):
        self.app.snapshot = self._snap(100.0)
        self.assertTrue(self.app._panel_render_due())
        self.app.sort_state = {"col": "auto", "desc": False}
        self.assertTrue(self.app._panel_render_due(), "反向排序必须放行")

    def test_filter_change_redraws(self):
        self.app.snapshot = self._snap(100.0)
        self.assertTrue(self.app._panel_render_due())
        self.app.filter_text = "chrome"
        self.assertTrue(self.app._panel_render_due(), "改筛选必须放行")

    def test_none_then_data(self):
        self.app.snapshot = None
        self.assertTrue(self.app._panel_render_due(), "空快照首帧也画一次")
        self.assertFalse(self.app._panel_render_due(), "仍空就跳过")
        self.app.snapshot = self._snap(1.0)
        self.assertTrue(self.app._panel_render_due(), "来数据必须放行")

    def test_gate_wired_into_periodic_refresh(self):
        """闸必须真挂在周期刷新链上, 不是没人调的死方法。"""
        import io, re
        with io.open(self.tray.__file__, encoding="utf-8") as _f:
            src = _f.read()
        self.assertIn("if self._panel_render_due():", src,
                      "周期 refresh 里少了这道闸")
        calls = re.findall(r"self\._safe_refresh\(", src)
        self.assertEqual(len(calls), 1,
                         "_safe_refresh 只应有一个调用点(在闸内), 现有 %d" % len(calls))


class TrayPanelKeyboardNav(unittest.TestCase):
    u"""面板的键盘导航: 方向键选行 / 回车详情 / Del 永不迁移 / / 回筛选框。

    GUI 真实按键没法在无头环境里发, 但"绑定有没有挂上、挂上去的那个
    回调拿当前选中项做了什么"是可以钉死的。Tk 的键位派发交给探测脚本
    .tmptest/probe_tk.py 在真窗口里验(选中集为空时按 Down 什么都不会
    发生, 已经选中的情况下交给 ttk 自己的绑定)。
    """

    def setUp(self):
        self.gt = gpu_tray
        self.saved_tk, self.saved_ttk = gpu_tray.tk, gpu_tray.ttk
        self.saved_excl = gpu_tray.save_exclude_process
        self.saved_ui = gpu_tray._UI_FILE
        self.saved_pid_to_name = gpu_tray.pid_to_name
        self.fake_tk = mock.MagicMock(name="tk")
        self.host = self.fake_tk.Tk.return_value
        self.tree = mock.MagicMock(name="treeview")
        self.fake_ttk = mock.MagicMock(name="ttk")
        self.fake_ttk.Treeview.return_value = self.tree
        gpu_tray.tk = self.fake_tk
        gpu_tray.ttk = self.fake_ttk
        self.tree.column.return_value = 120
        self.tree.selection.return_value = ()
        gpu_tray.pid_to_name = lambda pid: (f"p{pid}", None)
        self.dir = tempfile.mkdtemp(prefix="gpumig-keynav-")
        self.path = os.path.join(self.dir, "config.json")
        gpu_tray._UI_FILE = os.path.join(self.dir, "panel_ui.json")
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"threshold_percent": 30}, f)
        self.app = gpu_tray.TrayApp(self.path)
        release_tray_icon_class(self.app)
        self.app.monitor_dead = False
        self.app._ui_root = self.host
        self.app._ui_windows = 0
        self.app.panel_open = True
        # snapshot 为 None 时 _refresh_tree 会整段跳过底部状态行,
        # 键盘提示就没有机会渲染出来
        self.app.snapshot = {"util_by_pid": {}, "gpu_all_by_pid": {},
                             "dgpu_util_by_pid": {}, "shared_by_pid": {},
                             "dedicated_by_pid": {}, "igpu_luids": [0],
                             "dgpu_luids": []}
        self.app._gpu_name = lambda luid: "核显"
        self.written = []

        def remember(_path, name):
            self.written.append(name)
            return True

        gpu_tray.save_exclude_process = remember
        self.posted = []
        self.app._ui_post = lambda fn, *a: self.posted.append((fn, a))

    def tearDown(self):
        self.gt.tk, self.gt.ttk = self.saved_tk, self.saved_ttk
        self.gt.save_exclude_process = self.saved_excl
        self.gt._UI_FILE = self.saved_ui
        self.gt.pid_to_name = self.saved_pid_to_name
        shutil.rmtree(self.dir, ignore_errors=True)

    def _build(self):
        self.app._panel_build()
        return self.fake_tk.Toplevel.return_value, self.tree

    def _handler(self, sequence, widget=None):
        widget = self.tree if widget is None else widget
        for call in widget.bind.call_args_list:
            if call.args and call.args[0] == sequence:
                return call.args[1]
        self.fail("没有绑 " + sequence)


    def test_the_panel_opens_with_the_keyboard_on_the_table(self):
        u"""一开面板就让表格拿焦点。

        焦点停在筛选框的话, 第一次按方向键只会挪输入光标, 用户会直接
        得出"这面板没有键盘支持"的结论。
        """
        _window, tree = self._build()
        self.assertTrue(tree.focus_set.called,
                        "面板搭完要把键盘焦点交给表格")

    def test_slash_focuses_the_filter_entry(self):
        u"""/ 是筛选框的快捷键, 和 Ctrl-F 同一个去处 (Web 面板的老约定)。

        已经停在输入框里时不能再抢一次: 用户正打字, 抢焦点会把光标
        从半截进程名后面踢走。
        """
        window = self.fake_tk.Toplevel.return_value
        self._build()
        entry = self.fake_tk.Entry.return_value
        slash = self._handler("<slash>", window)
        slash()
        entry.focus_set.assert_called_once_with()
        entry.focus_get.return_value = entry
        slash()
        self.assertEqual(entry.focus_set.call_count, 1,
                         "已经在输入框里就不该再抢一次焦点")

    def test_the_first_arrow_key_drops_a_cursor_instead_of_doing_nothing(self):
        u"""空选中态下按 Down 必须落到第一行。

        真 Tk 实测: 选中集为空时 Down 什么都不做(见 .tmptest/probe_tk.py),
        也就是说键盘用户必须先拿鼠标点一行, 方向键才认。htop / nvtop
        这类工具不是这样, 它们永远有个光标。
        """
        _window, tree = self._build()
        down = self._handler("<Down>")
        tree.selection.return_value = ()
        tree.get_children.return_value = ("i0", "i1", "i2")
        down()
        tree.selection_set.assert_called_once_with("i0")
        self.assertEqual(tree.focus.call_args.args, ("i0",))
        self.assertEqual(tree.see.call_args.args, ("i0",))

    def test_the_first_up_arrow_drops_a_cursor_on_the_last_row(self):
        _window, tree = self._build()
        up = self._handler("<Up>")
        tree.selection.return_value = ()
        tree.get_children.return_value = ("i0", "i1", "i2")
        up()
        tree.selection_set.assert_called_once_with("i2")

    def test_an_existing_selection_is_left_to_the_widgets_own_binding(self):
        u"""已经有选中项时, 上下键归 ttk.Treeview 自己的绑定管。

        这里抢过来做就等于把方向键从"移动一格"改成"跳到首行/末行",
        所以播种函数必须在已有选中项时原样返回 None(不 break)。
        """
        _window, tree = self._build()
        down = self._handler("<Down>")
        tree.selection.return_value = ("i1",)
        self.assertIsNone(down())
        tree.selection_set.assert_not_called()

    def test_an_empty_table_does_not_break_the_arrow_keys(self):
        u"""没有数据(还没采样到 / 监控已死)时按方向键不许炸。

        get_children() 是空 tuple, 播种直接收手; 事件链不能断。
        """
        _window, tree = self._build()
        tree.selection.return_value = ()
        tree.get_children.return_value = ()
        self._handler("<Down>")()
        tree.selection_set.assert_not_called()

    def test_enter_opens_the_detail_of_the_selected_row(self):
        u"""回车 = 双击的键盘版, 走的是同一条 _ui_post 路径。"""
        _window, tree = self._build()
        vals = ("p1", "123", "1%", "1%", "0%", "0", "0", "")
        tree.selection.return_value = ("i0",)
        tree.item.return_value = vals
        self._handler("<Return>")()
        self.assertEqual(len(self.posted), 1)
        fn, args = self.posted[0]
        self.assertEqual(fn, self.app._detail_build,
                         "回车必须把选中行交给详情窗, 不是别的回调")
        self.assertEqual(args, (123, list(vals)))

    def test_enter_is_also_bound_on_the_window(self):
        u"""焦点万一不在表格上, 窗口级的 Return 也还能用。"""
        window, _tree = self._build()
        self.tree.selection.return_value = ("i0",)
        self.tree.item.return_value = ("p1", "9", "1%", "1%",
                                        "0%", "0", "0", "")
        self._handler("<Return>", window)()
        self.assertEqual([a[1][0] for a in self.posted], [9],
                         "窗口级回车要把选中那一行的 PID 交给详情窗")

    def test_enter_on_the_placeholder_row_opens_nothing(self):
        u"""占位行的 PID 列是 "-", 不是进程。

        以前 _open_detail 只认 event; 键盘进来以后这条防线不能没有,
        否则回车会拿 "-" 去建详情窗。
        """
        _window, tree = self._build()
        tree.selection.return_value = ("i0",)
        tree.item.return_value = ("还没有采样到数据", "-", "-", "-",
                                  "-", "-", "-", "-")
        self._handler("<Return>")()
        self.assertEqual(self.posted, [])

    def test_delete_never_migrates_the_selected_row(self):
        u"""Del = 右键菜单的键盘版, 写的是同一份 config.json。"""
        _window, tree = self._build()
        tree.selection.return_value = ("i0",)
        tree.item.return_value = ("game.exe", "55", "1%", "1%",
                                  "0%", "0", "0", "")
        self._handler("<Delete>")()
        self.assertEqual(self.written, ["game.exe"])

    def test_delete_on_the_placeholder_row_writes_nothing(self):
        u"""占位行不能进排除名单。

        右键路径以前也会把 "-" 写进 exclude_processes: 名单里多一个
        谁都匹配不上的名字, 用户看不出异常, 设置窗口里就躺着这一行。
        """
        _window, tree = self._build()
        tree.selection.return_value = ("i0",)
        tree.item.return_value = ("还没有采样到数据", "-", "-", "-",
                                  "-", "-", "-", "-")
        self._handler("<Delete>")()
        self.assertEqual(self.written, [])

    def test_escape_hands_the_keyboard_back_to_the_table(self):
        u"""Esc 清空筛选词之后要把键盘还给表格。

        不还的话, 用户按完 Esc 按方向键, 动的还是输入框里的光标,
        表格一动不动 —— 键盘导航在最常用的那个出口上断掉,
        而且界面上看不出是为什么。
        """
        window = self.fake_tk.Toplevel.return_value
        self._build()
        self.tree.focus_set.reset_mock()
        fvar = self.fake_tk.StringVar.return_value
        fvar.get.return_value = "chrome"
        escape = self._handler("<Escape>", window)
        escape()
        fvar.set.assert_called_once_with("")
        self.assertTrue(self.tree.focus_set.called,
                        "Esc 清完筛选要把键盘还给表格")
        self.assertEqual(escape(), "break")

    def test_escape_with_an_empty_filter_still_closes_the_window(self):
        u"""对照: 筛选词已经空了, Esc 就该关窗, 不该去抢表格焦点。"""
        window = self.fake_tk.Toplevel.return_value
        self._build()
        self.tree.focus_set.reset_mock()
        # on_close 会把替身 Toplevel 的 geometry() 拿去 JSON 序列化, 那是
        # 替身的形状问题不是被测行为; 拦住写盘只看标志位
        saved_write = gpu_tray.write_json_dict
        gpu_tray.write_json_dict = lambda path, data: True
        try:
            fvar = self.fake_tk.StringVar.return_value
            fvar.get.return_value = ""
            escape = self._handler("<Escape>", window)
            escape()
        finally:
            gpu_tray.write_json_dict = saved_write
        fvar.set.assert_not_called()
        self.assertFalse(self.tree.focus_set.called,
                         "都要关窗了, 别再动焦点")
        self.assertFalse(self.app.panel_open, "Esc 空筛选时要关窗")

    def test_the_sort_button_explains_the_keyboard_shortcuts(self):
        u"""排序入口要找得到: 快捷键挂在"复原到自动"按钮的悬停上。

        底部状态行已经很长, 再塞两个键会被窗口右沿切掉, 等于没说;
        用户找排序入口时鼠标本来就会划过那个按钮。
        """
        self.app.snapshot = None
        tips = []
        saved = gpu_tray._bind_tip
        gpu_tray._bind_tip = lambda w, t: tips.append(t)
        try:
            self._build()
        finally:
            gpu_tray._bind_tip = saved
        self.assertTrue(any("按 s" in t for t in tips),
                        f"排序快捷键没被交代: {tips}")

    def test_the_row_hint_gets_the_space_the_buttons_leave(self):
        u"""筛选栏的 "显示 N/T 行" 要拿到按钮剩下的地盘, 按钮不许被压。

        实测这行最长 417px, 而筛选栏右边压着"复原排序"(109px)和"置顶"
        (53px)两个按钮。原来 hint 是 side=left 不带 fill/expand: 空间一
        紧 pack 压后声明的元素, 于是窗口 900 宽时按钮先被切掉一半
        (53px -> 29px), 而 417px 的提示行只拿到 278px —— "按 Esc 关闭
        窗口"这半句直接看不见。

        现在 hint 是 side=right 组的第一个 + expand=True: pack 压的是
        expand 的这个 Label, 两个按钮的请求宽度始终被满足。
        """
        src = io.open(gpu_tray.__file__, encoding="utf-8").read()
        # pack 顺序: 两个按钮在 hint 之前, hint 带 expand
        self.assertLess(src.find("sort_btn.pack(side=\"right\""),
                         src.find("hint.pack(side=\"right\", fill=\"x\", expand=True"),
                        "hint 必须先于按钮 pack: 排在后面的才先被压")
        self.assertIn("hint.pack(side=\"right\", fill=\"x\", expand=True",
                      src,
                      "hint 还在 left 组里: 空间一紧按钮先被切一半")

    def test_the_row_hint_is_truncated_to_the_space_it_really_has(self):
        u"""提示行按可用宽度截断, 而且可用宽度从父容器算。

        问 hint.winfo_width() 是错的: 不带 expand 的 Label 在 side=left
        下只拿文本请求宽度, 量出来的是"我现在多宽"而不是"我能有多宽" ——
        于是永远按当前宽度截, 越截越短, 最后只剩一个省略号(实测)。
        也不能问 _panel_build 里的那些局部变量: _refresh_tree 是独立
        方法, 拿不到, 走 except 静默变 0, 于是永远不截。
        """
        src = io.open(gpu_tray.__file__, encoding="utf-8").read()
        self.assertIn("hint.master.winfo_children()", src,
                      "可用宽度没有从父容器算: 会越截越短或干脆不截")
        self.assertIn("_fit_text(hint_text, hint_px)", src,
                      "提示行没有走 _fit_text 截断")
        self.assertIn("isinstance(hint_px, int) and hint_px > 0", src,
                      "量不到宽度时没有降级: 替身控件的 winfo_width 回来")


    def test_the_status_line_never_gets_clipped_at_the_right_edge(self):
        u"""底部状态行放不下就截断, 不许被右沿切成半句话。

        这一行同时扛着显卡名、刷新节奏和一串快捷键, 而 Label 是
        fill=x 的: 除了 anchor 之外没有任何截断机制, 超宽就是从右边
        直接切掉。实测两块真卡的名字加满快捷键要 728px, 而表格 8 列
        默认宽合计 722px —— 窗口一拖窄, "Del 永不迁移 / 筛选 右键同
        菜单"这半句就没了, 而那正是告诉键盘/右键用户入口在哪的文字。

        量不到宽度(替身控件的 winfo_width() 回来的是 MagicMock 而不是
        int)时原样返回: 老行为至少快捷键还在, 总比当场 TypeError 把
        每秒一次的刷新链打断好。
        """
        # _text_px 要量字体宽度, 没有 Tk 根窗口时它返回 0 —— 那样这条
        # 测试量出来的"放得下的宽度"全是 16, 断言就空了。 setUp 把
        # gpu_tray.tk 换成了替身, 所以这里自己建一个真 root, 并且
        # tearDown 里已经会还原模块属性, 不用担心污染。
        import tkinter as _tk
        root = _tk.Tk()
        try:
            gpu_tray._rebuild_fonts()
        except Exception:
            pass
        try:
            app = self.app
            core = "核显: Intel(R) Arc(TM) B580 Graphics    独显: RTX 4070"
            keys = "    ↑↓ 选择  回车详情  Del 永不迁移  / 筛选  右键同菜单"

            class _W(object):
                def __init__(self, w):
                    self._w = w
                def winfo_width(self):
                    return self._w

            # 量不到宽度: 原样返回, 快捷键那半句必须还在
            got = app._status_line(core, keys, _W(None))
            self.assertEqual(got, core + keys,
                             "量不到宽度时把快捷键吞了")
            self.assertIn("回车", got)

            # 量得到且放得下: 一个字符都不许动
            wide = (gpu_tray._text_px(core + keys)
                    + 2 * gpu_tray._PANEL_PAD + 40)
            self.assertEqual(app._status_line(core, keys, _W(wide)),
                             core + keys, "放得下还被截断了")

            # 放不下但核心串还放得下: 整段丢快捷键, 不留省略号
            mid = (gpu_tray._text_px(core) + 2 * gpu_tray._PANEL_PAD
                   + gpu_tray._text_px(core + keys)
                   + 2 * gpu_tray._PANEL_PAD) // 2
            self.assertEqual(app._status_line(core, keys, _W(mid)), core,
                             "核心串放得下时不该动它")

            # 核心串也放不下: 截断加省略号, 且必须真的放得下
            core_px = gpu_tray._text_px(core) + 2 * gpu_tray._PANEL_PAD
            for narrow in (400, 300, 200, 150, 80):
                out = app._status_line(core, keys, _W(narrow))
                self.assertLessEqual(
                    gpu_tray._text_px(out) + 2 * gpu_tray._PANEL_PAD,
                    narrow,
                                     "%dpx 放不下 %r" % (narrow, out))
                if narrow >= core_px:
                    # 核心串还放得下: 原样给, 不该出现省略号
                    self.assertEqual(out, core,
                                    "%dpx 放得下核心串却动了它" % narrow)
                else:
                    self.assertTrue(out.endswith("…"),
                                    "截断了却没标省略号: %r" % out)
        finally:
            root.destroy()


    def test_the_status_line_survives_a_control_with_no_width(self):
        u"""宽度不是 int 的控件不许把刷新链打断。

        winfo_width() 在替身控件上回来的是 MagicMock: 拿它减 2*_PANEL_PAD
        得到一个 MagicMock, 再拿它和 0 比较当场 TypeError —— 而这个方法是
        每秒一次的刷新链在调的, 一抛就少刷一帧。
        """
        app = self.app
        core = "核显: A    独显: B    刷新: 1 秒"
        keys = "    回车详情"
        class _W(object):
            def __init__(self, w):
                self._w = w
            def winfo_width(self):
                return self._w

        for junk in (None, "wide", object(), 3.5, True):
            self.assertEqual(app._status_line(core, keys, _W(junk)),
                             core + keys,
                             "宽度是 %r 时不该截断, 更不该抛" % (junk,))


    def test_the_status_line_announces_the_keyboard_shortcuts(self):
        u"""快捷键不说出来就等于没有。

        底部那一行是面板里唯一常驻的状态说明; 只在那里写"右键…"的话,
        键盘用户永远发现不了这些键。
        """
        _window, _tree = self._build()
        texts = " ".join(
            str(c) for c in self.fake_tk.Label.return_value.config
            .call_args_list)
        for word in ("回车", "Del", "↑↓"):
            self.assertIn(word, texts, "底部状态行没交代 " + word)


class ColumnLabelsSingleSource(unittest.TestCase):
    u"""列名只有一份, 三个界面共用一个单位口径。

    以前托盘自己抄一份列名字典、Web 在 f-string 里写字面量、CLI 又抄一遍,
    改列名要同时记得三个地方 —— 漏一处就是"同一份数据三张脸"。更糟的是
    显存两列标着 MB, 而数字是 字节/1048576 得出来的 MiB, 差 4.86%。
    nvtop / GPU-Z 都老实写 MiB, 这里跟着老实的那一边。
    """

    def test_the_tray_buys_column_names_from_the_same_place(self):
        u"""托盘的 _COL_LABELS 必须是 gpu_monitor 那份对象本身。

        相等不够: 相等的两份字典还是两份, 下一次照样会漏改一处。
        """
        self.assertIs(gpu_tray._COL_LABELS, gm.COL_LABELS,
                         "托盘不许再自己抄一份列名")
        self.assertEqual(list(gpu_tray._COL_LABELS),
                         ["name", "pid", "gpu", "igpu", "dgpu",
                          "dmem", "smem", "pref"])

    def test_the_two_memory_columns_say_mib_not_mb(self):
        u"""显存列的单位名必须和除数的口径一致。

        代码里是 dedicated / 1048576, 得出来的是 MiB。标成 MB 的话,
        8 GiB 的独显会显示成 8192 MB, 和规格书、和 GPU-Z 都对不上。
        """
        self.assertTrue(gm.COL_LABELS["dmem"].endswith("MiB"),
                        gm.COL_LABELS["dmem"])
        self.assertTrue(gm.COL_LABELS["smem"].endswith("MiB"),
                        gm.COL_LABELS["smem"])
        for tip in ("dmem", "smem"):
            self.assertIn("MiB", gm._HDR_TIPS[tip],
                          "悬停解释也要把自己说的单位讲对")
            self.assertNotIn("单位 MB", gm._HDR_TIPS[tip])

    def test_the_web_header_carries_the_table_and_the_right_unit(self):
        u"""Web 表头从 COL_LABELS 取, 并且两列显存写的是 MiB。"""
        html = gm.panel_html(ModeDisplay.SNAP, {})
        for col in gm.COL_LABELS:
            # name 那一格的 <th> 还带 class=n, 所以只钉 title 与列名
            self.assertIn("title=" + chr(39) + gm._HDR_TIPS[col] + chr(39)
                          + ">" + gm.COL_LABELS[col] + "</th>", html)
        self.assertIn(">专用MiB</th>", html)
        self.assertNotIn(">专用MB</th>", html,
                         "MB 是不实的单位名, 别再回去")

    def test_the_cli_header_also_reads_the_table(self):
        u"""--list 的表头也不许再写字面量。

        扫源码而不是真跑一遍: _list_processes 要真实 PDH 数据才出表,
        这里只钉死"表头从 COL_LABELS 取"这件事本身。
        """
        source = inspect.getsource(gm.cmd_list)
        for col in ("dmem", "smem"):
            self.assertIn("COL_LABELS[" + chr(34) + col + chr(34) + "]",
                          source,
                          col + " 列表头没走 COL_LABELS")
        self.assertNotIn("专用MB", source)
        self.assertNotIn("共享MB", source)

class SessionCounters(unittest.TestCase):
    u"""底部那行会话累计: 轮数 / 命中阈值 / 已迁移。

    参照 btop / bottom: 这类工具把"程序到底在干什么事"的累计数摆在台面上。
    只报"刷新: 1 秒"的话, 监控是不是真在干活只能靠猜 ——
    "0 轮"和"3000 轮 0 命中"是两个完全不同的状态,
    而老界面上这两句话长得一模一样。
    """

    def _run(self, snap, cycles, overrides):
        seen = []
        harness = SnapshotContract()
        harness.setUp()
        try:
            harness.run_monitor(snap, cycles=cycles,
                              cfg_overrides=overrides,
                              hooks={"on_sample":
                                     lambda s: seen.append(dict(s))})
        finally:
            harness.tearDown()
        return seen

    def test_counters_are_cumulative_not_instant(self):
        u"""计数是单调不降的累计值, 不是瞬时值。

        写成瞬时值的话, 一轮命中 3 个、下一轮命中 0 个, 用户看到的
        就是"3 次"跳成"0 次" —— 像在被清零, 反而看不出趋势。
        """
        seen = self._run([{100: 90.0, 102: 80.0},
                         {100: 70.0, 102: 60.0}], 2,
                        {"sustain_samples": 99})
        rounds = [s["rounds"] for s in seen]
        self.assertEqual(len(rounds), 2)
        self.assertTrue(all(b >= a for a, b in zip(rounds, rounds[1:])),
                        f"轮数必须单调不降: {rounds}")

    def test_hot_candidates_are_counted_as_hits(self):
        u"""抓到超标候选就计数。

        select_hot_candidates 已经过滤掉排除项, 所以这里数的是
        "真的候选出来几个", 排除名单挡住的不算漏报。
        """
        # 102 也在 PID_NAMES 里: 代不到名字的 pid 拿不到完整路径,
        # select_hot_candidates 会把它们整行丢掉, 那测的就不是计数了
        # 一轮采样里两个进程都在: run_monitor 的 samples 是"每轮一个 dict",
        # 传 list of dict 会被当成多轮, 而不是一轮里的多个进程
        seen = self._run([{100: 90.0, 102: 80.0}], 1,
                        {"sustain_samples": 99})
        self.assertEqual(seen[-1]["hits"], 2,
                         "两个超标进程各算一次命中")

    def test_a_successful_migration_bumps_the_counter(self):
        u"""只有写注册表 + 回读确认都通过了才算迁移成功。

        写失败、回读不符都不该计数 —— 报了不存在的"已迁移"比不报
        更糟: 用户会按这个数去判断要不要重启进程。

        "已迁移"比"命中阈值"晚一个采样周期才出现在快照里, 这是有意的:
        确认弹窗可能阻塞几十秒(MessageBoxTimeoutW 的 120s 宽限),
        把迁移挪到快照前面等于让整个面板等用户点确认。累计数晚 5 秒
        无所谓, 面板卡住不行。
        """
        seen = self._run([{100: 90.0}, {100: 0.0}], 2,
                        {"sustain_samples": 1})
        self.assertEqual(seen[0]["migrations"], 0,
                         "迁移发生在快照之后, 同一轮看不到")
        self.assertEqual(seen[-1]["migrations"], 1,
                         "下一轮的累计里必须出现这次迁移")

    def test_the_web_page_shows_the_counters(self):
        u"""Web 面板也要有这一行, 并且进 PARTS 局部刷新。"""
        snap = dict(ModeDisplay.SNAP)
        snap.update({"rounds": 12, "hits": 3, "migrations": 1})
        html = gm.panel_html(snap, {})
        self.assertIn("id=counters", html)
        self.assertIn("采样 12 轮", html)
        self.assertIn("命中阈值 3 次", html)
        self.assertIn("已迁移 1 个", html)
        self.assertIn('counters', gm._PANEL_SCRIPT,
                      "不出现在 PARTS 里就永远停在首次渲染的值")

    def test_an_empty_snapshot_does_not_crash_the_counter_line(self):
        u"""还没采到一轮时也要能显示出这行, 而不是 KeyError。"""
        html = gm.panel_html(ModeDisplay.SNAP, {})
        self.assertIn("id=counters", html)
        self.assertIn("采样 0 轮", html)

class SettingsKeyboardNav(unittest.TestCase):
    u"""设置窗的键盘出口: Enter 保存, Esc 取消。

    六个输入格 Tab 走完之后, 键盘用户的手原本必须再去摸一次鼠标点
    "保存"按钮。Enter 就是给这一步留的路; Esc 与面板 / 详情窗同一个键。
    """

    def setUp(self):
        import gpu_tray
        self.gt = gpu_tray
        self.saved_tk, self.saved_ttk = gpu_tray.tk, gpu_tray.ttk
        self.saved_ui = gpu_tray._UI_FILE
        self.saved_write = gpu_tray.write_json_dict
        self.fake_tk = mock.MagicMock(name="tk")
        self.host = self.fake_tk.Tk.return_value
        gpu_tray.tk = self.fake_tk
        gpu_tray.ttk = mock.MagicMock(name="ttk")
        self.fake_tk.ttk = gpu_tray.ttk
        self.dir = tempfile.mkdtemp(prefix="gpumig-setnav-")
        self.path = os.path.join(self.dir, "config.json")
        gpu_tray._UI_FILE = os.path.join(self.dir, "panel_ui.json")
        self.written = []

        def remember(path, data):
            self.written.append(dict(data))
            return True

        gpu_tray.write_json_dict = remember
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"threshold_percent": 50}, f)
        self.app = object.__new__(gpu_tray.TrayApp)
        self.app.config_path = self.path
        self.app._settings_open = False
        self.app._ui_windows = 0
        # 只做"是不是 None"的哨兵, _settings_build 只用它判早退
        self.app._ui_root = object()

    def tearDown(self):
        self.gt.tk, self.gt.ttk = self.saved_tk, self.saved_ttk
        self.gt._UI_FILE = self.saved_ui
        self.gt.write_json_dict = self.saved_write
        shutil.rmtree(self.dir, ignore_errors=True)

    def _build(self):
        self.app._settings_build()
        return self.host.Toplevel.return_value

    def test_every_numeric_entry_takes_enter_as_save(self):
        u"""六个数字格每一格都要绑上 Enter -> 保存。

        少绑一格, 用户在那个格子里按回车就什么都不会发生, 而
        "刚才在别的格子里明明是好的" —— 同一张表单两种手感。
        """
        self._build()
        # 六个格子共用同一个 Entry 替身实例, 所以看的是 return_value 上
        # 的 bind 记录, 不是 Entry 这个工厂自己的
        seqs = [c.args[0]
                for c in self.fake_tk.Entry.return_value.bind.call_args_list
                if c.args]
        self.assertEqual(seqs.count("<Return>"), 6,
                         f"六个数字格都该绑 Enter: {seqs}")

    def test_the_window_offers_escape_as_cancel(self):
        u"""Esc = 取消, 与面板 / 详情窗同一个键。"""
        self._build()
        # 设置窗的 root 也是 Toplevel.return_value, 和面板那条链路同一个替身
        keys = [c.args[0]
                for c in self.fake_tk.Toplevel.return_value.bind
                .call_args_list if c.args]
        self.assertIn("<Escape>", keys,
                      f"设置窗没给键盘留取消键: {keys}")
class AiProtectionRules(unittest.TestCase):
    u"""AI 显存保护: 命中名单, 或独显专用显存达到保护阈值。

    这个守卫函数此前零覆盖 —— 全库一次都没直接调它, 只有迁移分支内部
    在用, 于是它是否正确只活在 docstring 里。而它守的恰恰是最不该出事的
    地方: 它决定要不要跳过自动重启。返回 False 会让每个被迁移的模型进程
    当场被杀掉重拉(几十 GB 权重白加载一遍), 恒返回 True 则等于把
    auto_restart 整个关掉。两个方向都是静默的。

    单位: dedicated_by_pid 是字节, protect_vram_mb 是 MiB (与 §116 起显存
    两列改成的 MiB 同一口径), 换算就是 1024 * 1024。
    """

    MB = 1024 * 1024

    def setUp(self):
        self.cfg = dict(gm.DEFAULT_CONFIG)

    def test_a_name_on_the_builtin_list_is_protected(self):
        u"""内置名单里的推理服务一个都不许被自动重启。

        取出名单里第一个真条目来问, 而不是自己拼一个名字 —— 名单
        自己被误删一条时, 这条用例就会红。
        """
        self.assertTrue(gm.DEFAULT_AI_PROCESSES, "内置 AI 名单空了")
        for name in gm.DEFAULT_AI_PROCESSES:
            self.assertTrue(
                gm.is_ai_protected(self.cfg, name, 1, {}),
                name + " 在内置名单里却没被保护")

    def test_the_name_match_ignores_case(self):
        u"""大小写不敏感: Windows 进程表里大小写本来就说不准。

        LM Studio.exe 的真实进程名大小写取决于启动方式, 按精确匹配
        会有一半时候漏掉。
        """
        name = gm.DEFAULT_AI_PROCESSES[0]
        self.assertTrue(
            gm.is_ai_protected(self.cfg, name.upper(), 1, {}),
            "名单命中必须大小写不敏感")

    def test_the_user_list_extends_the_builtin_one(self):
        u"""自建推理服务靠 ai_processes 补, 不用改代码。"""
        cfg = dict(self.cfg, ai_processes=["my-infer.exe"])
        self.assertTrue(gm.is_ai_protected(cfg, "my-infer.exe", 1, {}))
        self.assertTrue(gm.is_ai_protected(cfg, "MY-INFER.EXE", 1, {}),
                        "用户名单同样大小写不敏感")
        self.assertFalse(gm.is_ai_protected(cfg, "notepad.exe", 1, {}))

    def test_the_vram_fallback_covers_processes_off_every_list(self):
        u"""显存兜底: 名单外的自建服务只要吃到阈值也算 AI。

        这一条盯着的是"超过阈值就算"而不是"名单里有才算" —— 否则
        用户自己起的推理进程会被自动重启打掉。
        """
        cfg = dict(self.cfg, protect_vram_mb=100)
        self.assertTrue(
            gm.is_ai_protected(cfg, "unknown.exe", 7, {7: 100 * self.MB}),
            "正好踩在阈值上就该保护(>=, 不是 >)")
        self.assertTrue(
            gm.is_ai_protected(cfg, "unknown.exe", 7,
                                {7: 101 * self.MB}))
        self.assertFalse(
            gm.is_ai_protected(cfg, "unknown.exe", 7,
                                {7: 99 * self.MB}),
            "没到阈值不该顺手保护, 那会关掉 auto_restart")

    def test_zero_threshold_switches_the_fallback_off(self):
        u"""protect_vram_mb=0 是显式关闭, 不是"0 也算保护"。

        `if limit and ...` 的那个 and 是这里唯一的东西: 写成
        `>=` 判断的话, 0 会让每一个进程都命中。
        """
        cfg = dict(self.cfg, protect_vram_mb=0)
        self.assertFalse(
            gm.is_ai_protected(cfg, "unknown.exe", 7,
                                {7: 9000 * self.MB}),
            "阈值为 0 必须是关闭, 不是全部命中")

    def test_a_missing_pid_or_an_empty_name_is_not_protected(self):
        u"""空名字 / pid 不在表里: 两个都不许炸, 也都不算保护。

        采样间隙里 pid 退出是常态, 拿不到名字也是常态; 这里抛异常会
        顺着迁移分支回到监控循环。
        """
        self.assertFalse(gm.is_ai_protected(self.cfg, None, 1, {}))
        self.assertFalse(gm.is_ai_protected(self.cfg, "", 1, {}))
        self.assertFalse(gm.is_ai_protected(self.cfg, "x.exe", 99, {}))

    def test_a_config_without_the_key_still_works(self):
        u"""老 config.json 没有 ai_processes 这个键。"""
        cfg = {k: v for k, v in self.cfg.items() if k != "ai_processes"}
        self.assertTrue(gm.is_ai_protected(cfg, "vllm.exe", 1, {}),
                        "老配置也不该漏掉内置名单")

class AiProcessesConfigCoercion(unittest.TestCase):
    u"""ai_processes 必须吃上配置归一, 否则整条 AI 保护会失效。

    §124 给 is_ai_protected 补覆盖时顺带发现: ai_processes 不在 _LIST_KEYS 里。
    两种坏写法各有各的死法:
      - "ollama.exe" (字符串) -> 原样留下, is_ai_protected 的 set 推导式
        按字符展开, 名单一条都匹配不上 —— 静默失效;
      - null -> None 一路传进去, 集合推导式当场 TypeError, 之后每一轮
        监控都抛一次并把整个迁移分支跳掉。
    §2 给 hot_reason 修过同一类问题(六个数字键收进 _NUMBER_RULES),
    只是名单这一侧漏了一个键。
    """

    def _merged(self, raw):
        return gm.merged_config({**gm.DEFAULT_CONFIG, "ai_processes": raw})

    def test_a_bare_string_becomes_a_one_item_list(self):
        u"""单个字符串当成一项, 不逐字符展开。"""
        cfg = self._merged("ollama.exe")
        self.assertEqual(cfg["ai_processes"], ["ollama.exe"])
        # 真正的判据: 用户自己起的那个推理服务现在认得出吗
        self.assertTrue(
            gm.is_ai_protected(cfg, "ollama.exe", 1, {}),
            "写成字符串的 ai_processes 必须仍然生效")

    def test_a_null_falls_back_to_the_default_not_to_none(self):
        u"""null 退回默认空名单, 不许把 None 留在配置里。

        这一条以前会让 is_ai_protected 抛 TypeError, 而调用点在迁移
        分支深处 —— 监控循环兜底只会让人看到每轮一条 traceback, 
        migration 从此不再发生。
        """
        cfg = self._merged(None)
        self.assertEqual(cfg["ai_processes"], [])
        self.assertFalse(gm.is_ai_protected(cfg, "notepad.exe", 1, {}))

    def test_a_non_list_falls_back_and_says_so(self):
        u"""数字 / dict 之类也退回默认, 并且记一行日志。"""
        lines = []
        saved = gm.log
        gm.log = lambda msg, logfile=None: lines.append(msg)
        try:
            cfg = self._merged(5)
        finally:
            gm.log = saved
        self.assertEqual(cfg["ai_processes"], [])
        self.assertTrue(any("ai_processes" in m for m in lines),
                        f"退回默认值必须留一行日志: {lines}")

    def test_every_list_key_in_the_default_config_is_registered(self):
        u"""新加名单型配置项时必须往 _LIST_KEYS 登记。

        对账而不是逐个点名: 漏一个新键 = 它的归一不存在 = 上面那两种
        死法随便哪一种。这条用例就是那张对账单。
        """
        listy = {k for k, v in gm.DEFAULT_CONFIG.items()
                 if isinstance(v, list)}
        self.assertEqual(listy - set(gm._LIST_KEYS), set(),
                         "这些名单型配置项没有归一: %s"
                         % (listy - set(gm._LIST_KEYS)))

    def test_a_null_ai_list_cannot_crash_the_guard_itself(self):
        u"""守寄存了 null 的字典也不许让守卫函数崩。

        归一在 merged_config 一处, 但 is_ai_protected 也可能拿到别处
        攒的配置(测试替身、将来的调用方)。守卫函数不该把命押在
        调用方身上。
        """
        cfg = {k: v for k, v in gm.DEFAULT_CONFIG.items()
               if k != "ai_processes"}
        cfg["ai_processes"] = None
        self.assertFalse(gm.is_ai_protected(cfg, "notepad.exe", 1, {}))

class EveryConfigurableKeyIsCoerced(unittest.TestCase):
    u"""每个可配置键都必须有归一, 否则手改 config.json 就是埋雷。

    §125 发现 ai_processes 漏登记 _LIST_KEYS。同一个类别的漏登记还有一个:
    protect_vram_mb 不在 _NUMBER_RULES 里。它的失效方式更难看:
      - "2048" / "abc" / [1,2] -> 原样留下, is_ai_protected 的
        `dedicated >= limit * 1024 * 1024` 当场 TypeError;
      - -5 -> `if limit` 为真而阈值恒负, 于是每个进程都被判成 AI 保护,
        auto_restart 被静默关掉, 而界面上什么都看不出来。

    两条用例都是对账而不是点名: 新加配置键忘了登记, 当场红。
    """

    def _coerced(self, key, raw):
        return gm.merged_config({**gm.DEFAULT_CONFIG, key: raw})

    def test_every_numeric_key_is_in_the_number_rules(self):
        u"""DEFAULT_CONFIG 里的数字键必须都被 _NUMBER_RULES 覆盖。

        bool 是 int 的子类, 先剔掉; hotkeys 是 dict, 有自己的 _coerce_hotkeys。
        """
        numeric = {k for k, v in gm.DEFAULT_CONFIG.items()
                   if isinstance(v, (int, float))
                   and not isinstance(v, bool)}
        self.assertEqual(numeric - set(gm._NUMBER_RULES), set(),
                         "这些数字配置项没有归一: %s"
                         % (numeric - set(gm._NUMBER_RULES)))

    def test_every_list_key_is_in_the_list_rules(self):
        u"""名单型键同理, 必须都在 _LIST_KEYS 里。"""
        listy = {k for k, v in gm.DEFAULT_CONFIG.items()
                 if isinstance(v, list)}
        self.assertEqual(listy - set(gm._LIST_KEYS), set(),
                         "这些名单型配置项没有归一: %s"
                         % (listy - set(gm._LIST_KEYS)))

    def test_every_bool_key_is_in_the_bool_rules(self):
        u"""开关型键同理, 必须都在 _BOOL_KEYS 里。"""
        booly = {k for k, v in gm.DEFAULT_CONFIG.items()
                 if isinstance(v, bool)}
        self.assertEqual(booly - set(gm._BOOL_KEYS), set(),
                         "这些开关配置项没有归一: %s"
                         % (booly - set(gm._BOOL_KEYS)))

    def test_a_stringified_protect_vram_mb_is_coerced(self):
        u"""protect_vram_mb 写成字符串必须被当成数字, 不是原样留下。"""
        self.assertEqual(
            self._coerced("protect_vram_mb", "2048")["protect_vram_mb"],
            2048)

    def test_a_non_numeric_protect_vram_mb_falls_back_and_does_not_crash(self):
        u"""None / 列表 / 非数字串都退回默认, 且守卫函数不许抛。

        这三种以前都会让 is_ai_protected 抛 TypeError, 而调用点在迁移
        分支深处 —— 监控循环兜底只会每 5 秒刷一条 traceback, migration
        从此不再发生。
        """
        MB = 1024 * 1024
        for bad in (None, [1, 2], "abc", {"a": 1}):
            cfg = self._coerced("protect_vram_mb", bad)
            self.assertEqual(cfg["protect_vram_mb"], 2048,
                             "%r 该退回默认值" % (bad,))
            # 100MiB 远在默认阈值 2048 之下: 退回默认值的话就不该保护。
            # 换成 3000MiB 的话, 就算退回默认也会被保护, 断言就什么都
            # 证明不了。
            self.assertFalse(
                gm.is_ai_protected(cfg, "x.exe", 1, {1: 100 * MB}),
                "%r 不该让守卫函数抛, 也不该顺手保护" % (bad,))

    def test_the_guard_survives_a_raw_unnormalized_config(self):
        u"""守卫函数自己也得扛住没归过一的配置。

        merged_config 是归一的唯一入口, 但 is_ai_protected 是个纯函数,
        将来任何调用方(新面板、测试替身、别的入口)都可能把没归一过的
        dict 递进来。上一次(isinstance 检查)就是为这种情况留的, 没有
        这条用例它就是死代码 —— 而死代码没人会为它负责。
        """
        MB = 1024 * 1024
        cfg = dict(gm.DEFAULT_CONFIG)
        cfg["protect_vram_mb"] = "2048"      # 故意绕过 merged_config
        self.assertFalse(gm.is_ai_protected(cfg, "x.exe", 1, {}),
                         "非数字阈值必须当作没设, 不该抛 TypeError")

    def test_a_negative_threshold_is_clamped_not_honoured(self):
        u"""负数阈值必须夹到 0(关闭), 不能变成"全都保护"。

        `if limit` 对负数为真, 而 `dedicated >= -N` 恒成立 —— 一路
        静默把 auto_restart 关掉。下限取 0 就是为这个。
        """
        MB = 1024 * 1024
        cfg = self._coerced("protect_vram_mb", -5)
        self.assertEqual(cfg["protect_vram_mb"], 0)
        self.assertFalse(
            gm.is_ai_protected(cfg, "x.exe", 1, {1: 3000 * MB}),
            "负数阈值不许变成全都要保护")

class AiProtectionSeesInterpreterHosts(unittest.TestCase):
    u"""AI 保护不能只认进程名: 最常见的本地推理负载跑在 python.exe 底下。

    官方文档(docs.comfy.org/installation/comfyui_portable_windows)写明
    ComfyUI 便携版 "integrated an independent Python (python_embeded)",
    启动命令是 `./python_embeded/python.exe -s ComfyUI/main.py`; vLLM /
    SGLang / text-generation-webui 同理。也就是说 DEFAULT_AI_PROCESSES 里
    comfyui.exe / vllm.exe / sglang.exe / webui.exe 这几个名字对应的真实
    进程名是 python.exe, 名单那一层永远匹配不上 —— 而这些进程恰恰是最该
    被保护的: 它们抓着几 GB 到几十 GB 已加载的权重, 被自动重启等于全部
    白加载一遍。

    本机实测(11-09): 在跑的 AI 负载只有 `ollama.exe serve` 命中名单;
    同一个机器上另有一个 `python.exe -m pytest` —— 进程名相同、干的活正好
    相反。所以"认类"(解释器宿主 + 一大块显存)与"认窝"(安装目录)必须独立
    成层, 且第 4 层只对 python*.exe 收窄, 免得把游戏和浏览器一起保护掉。

    单位: igpu_mem_bytes 是字节, protect_vram_mb 是 MiB, 1024 * 1024 换算。
    """

    MB = 1024 * 1024

    def setUp(self):
        self.cfg = dict(gm.DEFAULT_CONFIG)

    # ---- 第 2 层: 安装目录 ----

    def test_a_python_under_an_ai_install_dir_is_protected(self):
        u"""坐在推理服务安装目录里的 python 必须认出来。

        几条路径都是真的: 官方文档给的是 `./python_embeded/python.exe`
        (相对 ComfyUI 根), 便携版解压出来的是
        `C:/ComfyUI/_windows/_portable/python/_embeded/python.exe` ——
        两种布局的目录名不一样(前者叫 python_embeded, 后者叫 _embeded),
        所以"分量比前缀"这条必须比"整条路径比子串"宽一层才不漏。
        """
        for full in (
                r"C:\ComfyUI_windows_portable\ComfyUI\python_embeded\python.exe",
                r"C:\ComfyUI\_windows\_portable\python\_embeded\python.exe",
                r"D:\ai\stuff\python_embeded\python.exe",
                r"E:\vllm\Scripts\python.exe",
                r"C:\text-generation-webui\venv\Scripts\python.exe",
                r"D:\KoboldCpp-1.79\python.exe"):
            why = gm.ai_protect_reason(self.cfg, "python.exe", 1, {}, full, 0)
            self.assertIsNotNone(why, full + " 没被认出来")
            self.assertIn("安装目录", why)

    def test_a_python_outside_every_ai_dir_is_not_protected(self):
        u"""反方向: 普通 python 不许被顺手保护。

        C:/Python314/python.exe 是本机真在跑的那个(pytest)。把这一类
        也保护掉, 等于用户每装一个 Python 就少一块 auto_restart。
        """
        for full in (r"C:\Python314\python.exe",
                     r"C:\Users\x\projects\mygame\python.exe",
                     r"D:\tools\python\python.exe"):
            self.assertIsNone(
                gm.ai_protect_reason(self.cfg, "python.exe", 1, {}, full, 0),
                full + " 不该被认成 AI")
            self.assertFalse(gm.is_ai_protected(self.cfg, "python.exe", 1,
                                                {}, full, 0))

    def test_the_path_match_ignores_case(self):
        u"""Windows 路径大小写本来就说不准。"""
        why = gm.ai_protect_reason(self.cfg, "PYTHON.EXE", 1, {},
                                   r"C:\COMFYUI\PYTHON_EMBEDED\PYTHON.EXE", 0)
        self.assertIsNotNone(why, "路径匹配必须大小写不敏感")

    def test_the_markers_are_specific_enough(self):
        u"""特征词必须够特异: 短单词会命中任何同名目录。

        "jan" 这种一个词的没收进来 —— 它会命中任何叫 jan* 的目录, 把
        用户无关的进程保护掉。长度下限 4 是这条规矩的机械形式, 防止有人
        往表里加 ai / gpu / ml 这类词。
        """
        self.assertTrue(gm.AI_PATH_MARKERS, "安装目录特征表空了")
        for mark in gm.AI_PATH_MARKERS:
            self.assertEqual(mark, mark.lower(),
                             mark + " 必须小写: 匹配时路径已 lower, 大写特征永远不命中")
            self.assertGreaterEqual(
                len(mark), 4,
                mark + " 太短, 会命中无关目录")
        self.assertNotIn("jan", gm.AI_PATH_MARKERS)
        # 两种便携版布局的目录名都得在表里, 少一个就漏一类真路径
        self.assertIn("python_embeded", gm.AI_PATH_MARKERS)
        self.assertIn("_embeded", gm.AI_PATH_MARKERS)

    # ---- 第 4 层: 解释器宿主 + 显存 ----

    def test_an_interpreter_host_holding_a_model_is_protected(self):
        u"""名单与目录都认不出的自建推理服务, 靠显存兜底。

        迁移路径上进程还待在核显, 独显那个数字恒为 0 —— 第 3 层在这个
        位置是瞎的, 第 4 层补的正是这个位。
        """
        why = gm.ai_protect_reason(self.cfg, "python.exe", 7, {},
                                   None, 3 * 1024 * self.MB)
        self.assertIsNotNone(why, "握着 3GiB 显存的 python 必须被保护")
        self.assertIn("解释器宿主", why)

    def test_an_interpreter_host_without_real_memory_is_not_protected(self):
        u"""反方向: 没握着显存的 python 不是推理服务。"""
        self.assertIsNone(gm.ai_protect_reason(self.cfg, "python.exe", 7, {},
                                               None, 100 * self.MB))

    def test_every_python_flavour_counts(self):
        u"""python.exe / pythonw.exe / python3.13.exe 全是解释器宿主。"""
        for name in ("python.exe", "pythonw.exe", "python3.13.exe",
                     "python3.13-arm64.exe"):
            self.assertIsNotNone(
                gm.ai_protect_reason(self.cfg, name, 7, {}, None,
                                     3 * 1024 * self.MB),
                name + " 也是解释器宿主")

    def test_the_interpreter_rule_does_not_swallow_games_or_browsers(self):
        u"""第 4 层只对 python*.exe 收窄, 这是它不碰核心功能的全部依据。

        游戏/浏览器/Electron 界面握着大块显存是常态, 而它们正是这个工具
        要迁移的对象。把这一条打穿, 迁移功能当场少生效一大片。

        只量核显侧: 独显侧那条(第 3 层)本来就与进程名无关, 而且是故意的 ——
        一个握着 8GiB 待在独显上的游戏, 也不该被省电逻辑拽回核显。这里要证的
        是新加的第 4 层没有把"大块显存"扩大成"谁大保护谁"。
        """
        for name in ("game.exe", "chrome.exe", "msedge.exe", "node.exe",
                     "blender.exe", "ffmpeg.exe", "notepad.exe"):
            self.assertIsNone(
                gm.ai_protect_reason(self.cfg, name, 7, {}, None,
                                     8 * 1024 * self.MB),
                name + " 握着 8GiB 核显显存也不该被 AI 保护")

    def test_zero_threshold_switches_the_interpreter_rule_off_too(self):
        u"""protect_vram_mb=0 是显式关闭两层显存兜底, 不只是关第 3 层。"""
        cfg = dict(self.cfg, protect_vram_mb=0)
        self.assertIsNone(gm.ai_protect_reason(cfg, "python.exe", 7, {},
                                               None, 9000 * self.MB))

    def test_a_negative_threshold_is_not_honoured_either(self):
        u"""负数阈值不许变成"全都保护"(第 4 层同一个坑)。

        `if limit` 对负数为真, 而 `ded >= 负数` 恒成立 —— 老代码在这里
        把每个进程都判成保护, auto_restart 被静默关掉。现在写 `> 0`,
        绕过 merged_config 的负数也得关回去。
        """
        cfg = dict(self.cfg, protect_vram_mb=-5)
        self.assertIsNone(gm.ai_protect_reason(cfg, "python.exe", 7,
                                               {7: 3000 * self.MB}))

    # ---- 两层之间的关系 ----

    def test_the_boolean_and_the_reason_never_disagree(self):
        u"""is_ai_protected 与 ai_protect_reason 必须同一个答案。

        包装函数是给旧调用方留的。两边漂移的话, 日志里念的理由和实际保
        不保护会说出两句话 —— 而用户只看得见日志。
        """
        cfg = dict(self.cfg, ai_processes=["my-infer.exe"])
        cases = [
            ("ollama.exe", {}, None, 0),
            ("python.exe", {}, r"C:\ComfyUI\python_embeded\python.exe", 0),
            ("python.exe", {}, None, 3 * 1024 * self.MB),
            ("python.exe", {}, r"C:\Python314\python.exe", 0),
            ("game.exe", {7: 9000 * self.MB}, None, 0),
            ("my-infer.exe", {}, None, 0),
            ("notepad.exe", {}, None, 0),
        ]
        for pname, ded, full, ig in cases:
            got = gm.is_ai_protected(cfg, pname, 7, ded, full, ig)
            why = gm.ai_protect_reason(cfg, pname, 7, ded, full, ig)
            self.assertEqual(got, why is not None,
                             "%r 两边答案不一致: %r" % (pname, why))

    def test_the_reason_names_the_layer_that_fired(self):
        u"""理由必须说清命中哪一层, 否则用户不知道该去改哪个名单。"""
        cfg = dict(self.cfg, ai_processes=["my-infer.exe"])
        self.assertIn("名单", gm.ai_protect_reason(cfg, "ollama.exe", 1, {}))
        self.assertIn("用户", gm.ai_protect_reason(cfg, "my-infer.exe", 1, {}))
        self.assertIn("安装目录",
                      gm.ai_protect_reason(cfg, "python.exe", 1, {},
                                           r"C:\ComfyUI\python.exe", 0))
        self.assertIn("独显",
                      gm.ai_protect_reason(cfg, "x.exe", 1,
                                           {1: 3000 * self.MB}))
        self.assertIn("解释器宿主",
                      gm.ai_protect_reason(cfg, "python.exe", 1, {},
                                           None, 3000 * self.MB))

    # ---- 调用点必须真把新参数递进去 ----

    def test_every_call_site_hands_over_the_new_signals(self):
        u"""静态: 每个调用点都得把路径与核显显存递进探测器。

        第 2、4 层是这轮新加的。要是调用点还按老三参调, 这两层在生产里
        就是死代码 —— 单测全绿而线上一点没变, 正是"守卫量的是替身"那类
        盲区。ast 一层盯的就是这个, 不靠人记。
        """
        import ast
        with io.open(gm.__file__, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        want = {"is_ai_protected": 1, "advance_power_saver": 1,
                "cmd_monitor": 1}
        got = {}
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef):
                continue
            hits = [c for c in ast.walk(node)
                    if isinstance(c, ast.Call)
                    and getattr(c.func, "id", None) == "ai_protect_reason"]
            if hits:
                got[node.name] = hits
        self.assertEqual(set(got), set(want),
                         "ai_protect_reason 的调用函数变了: %s" % sorted(got))
        for fname, hits in got.items():
            self.assertEqual(len(hits), want[fname],
                             "%s 里的调用点数量变了" % fname)
            for call in hits:
                self.assertGreaterEqual(
                    len(call.args), 6,
                    "%s 里的调用点少递了参数(至少 6 个位置参数: "
                    "cfg/pname/pid/独显显存/路径/核显显存), "
                    "第 2、4 层会是死代码" % fname)

class OneContrastRuler(unittest.TestCase):
    u"""WCAG 亮度和对比度只能有一把尺。

    这个公式此前被抄了三遍: gpu_monitor._lum/_ratio、gpu_tray._luminance/
    _contrast_ratio、测试自己的 _wcag_luminance/_wcag_contrast。三份今天数值
    完全一致(拿十个色值逐个对过), 但那只是巧合式的正确。

    要紧的是第三份: 可读性守卫拿它给生产代码发合格证。尺子和被测对象
    分家的那一刻, 合格证就不再证明任何事 —— 改了生产的公式, 守卫照旧
    全绿。这和 §NoiseRowFilter 里 row_is_noise 那条 assertIs 是同一条规矩:
    判据必须只有一个出处, 不然改一处漏一处。
    """

    def test_the_tray_uses_the_monitors_ruler(self):
        import gpu_tray
        self.assertIs(gpu_tray._luminance, gm._lum)
        self.assertIs(gpu_tray._contrast_ratio, gm._ratio)

    def test_the_legibility_guard_uses_the_monitors_ruler(self):
        u"""守卫自己那两把尺必须就是生产实现, 不是抄写的副本。

        这里钉的是函数身份而不是数值: 数值一致是今天的结果, 会变;
        身份一致是结构, 不会因为有人改了公式而悄悄失效。
        """
        import inspect
        body = inspect.getsource(_wcag_luminance)
        self.assertIn("gm._lum", body,
                      "守卫的亮度尺必须调生产实现")
        body = inspect.getsource(_wcag_contrast)
        self.assertIn("gm._ratio", body,
                      "守卫的对比度尺必须调生产实现")

    def test_the_rulers_agree_on_the_palette_that_is_actually_shipped(self):
        u"""三把尺在同一批真实色值上给出同一个数。

        色值取样式表里实际出现的那些(不是随便编的): 这一条同时证明
        别名没接错、也没人把某一份改成了别的公式。
        """
        import gpu_tray
        import re as _re
        colors = set(_re.findall(r"color:(#[0-9a-fA-F]{3,6})",
                                 gm._PANEL_STYLE))
        self.assertGreater(len(colors), 5, "样式表里的色值太少, 不像真 palette")
        for color in sorted(colors):
            hexs = _hex6(color)
            rgb = tuple(int(hexs[i:i + 2], 16) for i in (1, 3, 5))
            self.assertAlmostEqual(
                gm._lum(rgb), gpu_tray._luminance(rgb), places=12,
                msg="%s 两把尺给出不同亮度" % color)

    def test_a_shorthand_hex_is_expanded_before_measuring(self):
        u"""#abc 这种三位缩写展开成 #aabbcc, 不然切不出三段。

        _hex6 以前只被对比度用例间接用到, 它自己没被直接钉过。
        """
        self.assertEqual(_hex6("#abc"), "#aabbcc")
        self.assertEqual(_hex6("#a1b2c3"), "#a1b2c3")
        self.assertAlmostEqual(_wcag_luminance("#abc"),
                               _wcag_luminance("#aabbcc"), places=12)

class MibConversionHasOneSource(unittest.TestCase):
    u"""字节 -> MiB 的换算只能写一遍。

    这个除法在 gpu_monitor.py 里有十处、gpu_tray.py 里两处, 而且两种写法
    混用: 1024*1024 和 1048576。看着只是风格, 但显存的单位口径正是
    §116 才澄清过的事(MB vs MiB 差 4.86%)。谁哪天把其中一处顺手改成
    1000*1000, 那一列就和其它十一个界面对不上, 而改的人完全看不出
    还有别处存在。常量名叫 MIB 而不是 MB, 就是把答案写进名字里。
    """

    @staticmethod
    def _fold(node):
        u"""把"常量 * 常量"之类的表达式折成整数, 折不动给 None。

        ast.literal_eval 不认乘除(它只放行加减, 免得 "a"*10**9 把内存
        吃穿), 所以这里自己折一层。
        """
        if isinstance(node, ast.Constant) and isinstance(node.value, int):
            return node.value
        if isinstance(node, ast.BinOp) and isinstance(node.op,
                                                     (ast.Mult, ast.FloorDiv)):
            a = self_fold = None
            left = MibConversionHasOneSource._fold(node.left)
            right = MibConversionHasOneSource._fold(node.right)
            if left is None or right is None:
                return None
            return (left * right if isinstance(node.op, ast.Mult)
                    else left // right)
        return None

    def _mib_writers(self, mod):
        src = io.open(mod.__file__, encoding="utf-8").read()
        tree = ast.parse(src)
        out = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.BinOp):
                continue
            if self._fold(node) == 1048576:
                out.append(node.lineno)
        return out

    def test_the_constant_is_the_one_both_modules_share(self):
        import gpu_tray
        self.assertIs(gpu_tray.MIB, gm.MIB)
        self.assertEqual(gm.MIB, 1048576,
                         "MiB 是 1024*1024; 写成 1000*1000 就成 MB 了")

    def test_the_magic_number_is_written_exactly_once(self):
        u"""手写的 MiB 换算只允许有一处, 就是 MIB 自己的定义。

        扫描而不是逐个点名: 新加一处手写的, 这条当场红。注释和 docstring
        里提到 1048576 是讲道理, 不算违规, 所以扫 AST 而不是文本。
        """
        for mod, want in ((gm, 1), (gpu_tray, 0)):
            hits = self._mib_writers(mod)
            self.assertEqual(
                len(hits), want,
                "%s 里有 %d 处手写 MiB 换算(第 %s 行), 只该 %s"
                % (mod.__name__, len(hits), hits,
                   "定义一次 MIB" if want else "一处都没有"))

    def test_the_palette_math_still_uses_the_constant(self):
        u"""抽查一条真实链路, 证明换成常量没有改变任何读数。"""
        MB = 1024 * 1024
        snap = {"dedicated_by_pid": {1: 3 * MB},
                "shared_by_pid": {2: 2 * MB},
                "util_by_pid": {1: 40.0},
                "gpu_all_by_pid": {1: 40.0}, "dgpu_util_by_pid": {}}
        cards = [c[1] for c in gm.panel_summary(snap)]
        self.assertEqual(cards[2], "3 MiB")
        self.assertEqual(cards[3], "2 MiB")


class HeatPaletteParity(unittest.TestCase):
    u"""热度三色在两个界面、两套主题下必须是同一个值。

    托盘的热度色来自 gpu_tray._FLUENT_LIGHT / _FLUENT_DARK 两张 palette,
    Web 的热度色是 _PANEL_STYLE 里写死的 .hot/.warm/.cool 六条 CSS。两边
    今天完全一致(逐个对过), 但那是靠人记住同步的结果。

    这不是纯风格问题: 热度色是用户判断这台机器现在忙不忙的主要线索,
    而托盘图标和 Web 面板是同一个数的两个视图。哪天只改了一边, 同一个
    62.7% 会在托盘里是橙的、在浏览器里是红的, 而两边都没有错到需要报错的
    程度 —— 于是谁也不改。
    """

    def _web_heat(self, css, cls):
        m = re.search(r"\." + cls + r"\{color:(#[0-9a-fA-F]{6})", css)
        self.assertIsNotNone(m, "%s 没写颜色" % cls)
        return m.group(1)

    def _split_style(self):
        css = gm._PANEL_STYLE
        at = css.find("@media (prefers-color-scheme:dark)")
        self.assertGreater(at, 0, "深色档的 @media 块没了")
        return css[:at], css[at:]

    def test_every_heat_colour_matches_the_tray_palette(self):
        u"""六个色值逐个对: 两套主题 x 热度三档。"""
        import gpu_tray
        light_css, dark_css = self._split_style()
        pairs = ((light_css, gpu_tray._FLUENT_LIGHT, "浅色"),
                 (dark_css, gpu_tray._FLUENT_DARK, "深色"))
        for css, pal, label in pairs:
            for cls in ("hot", "warm", "cool"):
                self.assertEqual(self._web_heat(css, cls), pal[cls],
                                 "%s主题的 %s 两界面不同色" % (label, cls))

    def test_the_tray_derives_them_from_the_palette_not_literals(self):
        u"""托盘那一侧的分发也必须是同一张表, 不许另立门户。

        托盘给控件上色用的是 _HEAT_COLOR 这个由 palette 派生的字典;
        哪里要是写死了三个色值, 上面那条对账就落空了。
        """
        import gpu_tray
        for cls in ("hot", "warm", "cool"):
            self.assertEqual(gpu_tray._HEAT_COLOR[cls],
                             gpu_tray._PALETTE[cls],
                             "%s 没有从 palette 派生" % cls)


class SparkGeometryConstants(unittest.TestCase):
    u"""趋势图的几何常量在两个界面、三处代码里必须是同一个数。

    46 这个数出现在四个地方: gpu_monitor._SPARK_H、CSS 的 .sparkwrap /
    .spark 两个 height、gpu_tray 的 tk.Canvas(height=46)。源码注释里
    已经写明必须等于 _SPARK_H —— CSS 高度和 viewBox 不一致时纵向会跟着
    缩放, 阈值线的位置就算错了。但"必须相等"从来只是一句注释, 没有任何
    东西检查它。180 同理: _SPARK_MAX_POINTS、cmd_monitor 里的
    deque(maxlen=180)、以及 1800 秒窗口(180 点 x 每 10 秒一点)。

    这类分叉的后果不是崩, 是错位: 阈值线画在错误的高度上, 而用户拿着它
    判断"什么时候会被判成高占用"—— 那条线在骗人。
    """

    def _tray_source(self):
        import gpu_tray
        return io.open(gpu_tray.__file__, encoding="utf-8").read()

    def test_the_canvas_height_matches_the_svg_height(self):
        u"""托盘的 Canvas 高度就是 _SPARK_H, 不许另写一个数。"""
        tray = self._tray_source()
        self.assertIn("tk.Canvas(root, height=_SPARK_H", tray,
                      "托盘 Canvas 没用 _SPARK_H 这个常量: 纵向会跟着缩放, "
                      "阈值线的位置就算错了")
        self.assertNotIn("tk.Canvas(root, height=%d" % gm._SPARK_H, tray,
                         "又写了一遍字面量: 改 _SPARK_H 时这一处不会跟着变")

    def test_the_css_height_matches_the_svg_height(self):
        u"""CSS 那两条 height 也必须是 _SPARK_H。"""
        want = "height:%dpx" % gm._SPARK_H
        self.assertIn(".sparkwrap{position:relative;" + want,
                      gm._PANEL_STYLE)
        self.assertIn(".spark{display:block;width:100%;" + want,
                      gm._PANEL_STYLE)

    def test_the_empty_state_reserves_the_same_height(self):
        u"""空态那行字也必须占满 _SPARK_H, 否则来数据时下方整片跳(§186)。

        真浏览器实测(Chrome 开 panel_html 的输出): 改前空态 .sparkempty
        只有一行文字高 16px, 采到第二个点换成 .sparkwrap 之后是 46px ——
        筛选框 / 表格 / 提示行 / 会话累计**四个都往下跳 30px**。

        这是实时面板, 启动后必然发生一次: 第一轮只有一个点走空态, 第二轮
        起有折线。用户正要点筛选框时它从手底下跑掉。

        托盘那边早就锁死了(spark_box 用 pack_propagate(False) +
        height=_SPARK_H), Web 侧没跟上 —— 与 §170 表格行高、§185 区块间隙
        同一类跨面漏账。
        """
        block = _css_block(gm._PANEL_STYLE, ".sparkempty")
        m = re.search(r"min-height:(\d+)px", block)
        self.assertIsNotNone(
            m, ".sparkempty 没有 min-height: 空态只占一行文字高(16px), "
               "采到第二个点变成 46px, 下方内容整片跳 30px")
        self.assertEqual(
            int(m.group(1)), gm._SPARK_H,
            ".sparkempty 的 min-height=%s 与 _SPARK_H=%d 不是同一个数: "
            "空态与有数据两种形态高度不同, 切换时布局照样跳"
            % (m.group(1), gm._SPARK_H))

    def test_the_empty_state_uses_min_height_not_height(self):
        u"""必须是 min-height 而不是 height —— 窄屏上长文案会折行。

        空态文案有两种: "核显占用趋势 (每 10 秒一点)" 与 "最近 30 分钟无
        采样数据 (暂停监控或休眠后会出现)"。后者在窄屏上折成两行, 写死
        height 会把第二行裁掉 —— 而那句话正是用户最需要读懂的(它解释
        了为什么图是空的)。
        """
        block = _css_block(gm._PANEL_STYLE, ".sparkempty")
        self.assertNotIn(
            "height:%dpx" % gm._SPARK_H,
            block.replace("min-height:%dpx" % gm._SPARK_H, ""),
            ".sparkempty 写死了 height: 窄屏上长文案折行会被裁掉")

    def test_the_tray_locks_the_spark_box_too(self):
        u"""跨面: 托盘的趋势图容器也锁死同样的高度, 空态不塌。

        没有这条, 有人把托盘那边的 pack_propagate(False) 去掉, Web 这边
        的守卫照样绿, 而两个面又开始各跳各的。
        """
        tray = self._tray_source()
        self.assertIn("spark_box = tk.Frame(root, bg=_PANEL_BG, "
                      "height=_SPARK_H)", tray,
                      "托盘趋势图容器不再按 _SPARK_H 锁高度")
        self.assertIn("spark_box.pack_propagate(False)", tray,
                      "托盘趋势图容器又跟着内容缩了: 空态时会塌成一行字高, "
                      "与 Web 侧刚修好的那处重新分家")

    def test_the_ring_buffer_matches_the_point_cap(self):
        u"""cmd_monitor 里的 deque 上限就是 _SPARK_MAX_POINTS。"""
        mon = io.open(gm.__file__, encoding="utf-8").read()
        want = "deque(maxlen=%d)" % gm._SPARK_MAX_POINTS
        self.assertIn(want, mon,
                      "环形队列上限和点数上限不是同一个数: 趋势图要么拿不到"
                      "本该能画的点, 要么白存一批永远画不出去的")

    def test_the_window_is_the_cap_times_one_sampling_period(self):
        u"""窗口秒数 = 点数上限 x 采样周期(每 10 秒一点)。"""
        self.assertEqual(gm._SPARK_WINDOW_S, gm._SPARK_MAX_POINTS * 10,
                         "窗口和点数上限对不上: 要么白存一批窗口外的点, "
                         "要么窗口内还有没画出来的")

    def test_the_canvas_labels_sit_on_a_background_pad(self):
        u"""趋势图两行小字必须垫底, 不然折线冲顶时把它们切成两半。

        角标钉在 (w-6, 6) anchor=ne, 而 spark_y_of 峰值时 y 正好也是
        6(公式 height-4-(height-10)*v/ymax, 顶部余量就 6px)。实测占用
        冲顶那天, 折线末段 11 个点全落在角标的 bbox 里 —— 字被线穿过。
        Web 侧同样: .corner 是 top:3px, 而 _SPARK_H 下峰值 y 也是 3。

        放哪个角都躲不开: 折线首点在左、末点在右, 固定在一角总有一半
        序列撞上; 把可绘高度砍一半去躲它又太贵(36px -> 18px, 拿起伏换
        不穿字)。所以垫一块与画布同色的底: 线从字底下过, 字照样完整。
        """
        tray = self._tray_source()
        self.assertIn("_canvas_label(canvas, 5, y - 7", tray,
                      "阈值标注没用 _canvas_label: 又回到裸 create_text")
        self.assertIn("_canvas_label(canvas, w - 6, 6", tray,
                      "角标没用 _canvas_label: 折线冲顶时会穿过它")
        # 底垫必须先画, 再把字抬到最上层
        self.assertIn("fill=_PANEL_BG, outline=\"\"", tray,
                      "底垫没有用画布底色: 挡不住折线, 还多一块补丁")
        self.assertIn("canvas.tag_raise(item)", tray,
                      "字没有抬回最上层: 会被自己那块底垫盖住")

    def test_the_web_labels_sit_on_a_background_pad(self):
        u"""Web 侧那两行小字同样要垫底, 与托盘同一个道理。"""
        for sel in (".sparkwrap .thr{", ".sparkwrap .corner{"):
            m = re.search(re.escape(sel) + r"[^}]*\}", gm._PANEL_STYLE)
            self.assertIsNotNone(m, "Web 面板 %s 不见了" % sel)
            self.assertIn("background:#f3f3f3", m.group(0),
                          "%s 没垫底: 折线冲顶时会穿过这行字" % sel.strip("{"))
        # 深色档同理, 底色换成深色 body
        dark = gm._PANEL_STYLE[gm._PANEL_STYLE.find("@media"):]
        for sel in (".sparkwrap .thr{", ".sparkwrap .corner{"):
            m = re.search(re.escape(sel) + r"[^}]*\}", dark)
            self.assertIsNotNone(m, "深色档 %s 不见了" % sel)
            self.assertIn("background:#202020", m.group(0),
                          "深色档 %s 没垫底" % sel.strip("{"))




class PanelScriptJsBehaviour(unittest.TestCase):
    u"""面板 JS 的行为测试: 真跑一遍, 不是查字符串在不在。

    Python 侧的断言(WebPanelStaleBudget 那几条)只能查文本在不在。
    这一轮就抓到过一次: 回退暂停分支的计时时, 把 if(paused){...} 删成了
    语法错误(if 后面直接跟 else) —— Python 断言全绿, 而页面 JS 整个
    跑不起来, 面板一秒都不刷新。字符串断言对拼错了完全失明。

    所以这里把 _PANEL_SCRIPT 的真值抽出来交给 node 跑, 用假 DOM 驱动
    停更判定, 断言它说出口的话。node 不在 PATH 时跳过(CI 上未必有),
    但不静默: 跳过的理由写在消息里。
    """

    def setUp(self):
        self.node = shutil.which("node")
        if not self.node:
            self.skipTest("PATH 里没有 node: 面板 JS 的行为测试跑不了。"
                          "装一个 Node.js 就能让它生效 —— 它守的是"
                          "字符串断言失明的那一类缺陷")

    def _panel_js(self):
        u"""从 gpu_monitor 里取 _PANEL_SCRIPT 的真值(ast 取常量)。

        不用正则扫源码: 注释里的中文会被当成字符串字面量抠出来,
        拼出来的 JS 直接语法错误。
        """
        import ast
        src = io.open(gm.__file__, encoding="utf-8").read()
        for node in ast.parse(src).body:
            if isinstance(node, ast.Assign) and any(
                    getattr(t, "id", None) == "_PANEL_SCRIPT"
                    for t in node.targets):
                return node.value.value
        self.fail("_PANEL_SCRIPT 不在 gpu_monitor 里了")

    def test_the_stale_banner_behaves_in_every_state(self):
        u"""七种(暂停 x 数据新旧 x 宽限)组合下, 顶部那行说得对。"""
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "panel_stale_check.js")
        self.assertTrue(os.path.exists(script),
                        "缺少 tests/panel_stale_check.js")
        env = dict(os.environ)
        env["PANEL_JS"] = self._panel_js()
        r = subprocess.run([self.node, script], capture_output=True,
                           text=True, encoding="utf-8", env=env,
                           timeout=60)
        self.assertEqual(r.returncode, 0,
                         "面板 JS 行为测试挂了:\n" + r.stdout + r.stderr)
        self.assertIn("all panel stale checks passed", r.stdout,
                      r.stdout + r.stderr)

class WebPanelFilterBehaviour(unittest.TestCase):
    u"""Web 面板筛选函数 f() 的行为测试: 真跑, 不是查字符串在不在。

    WebPanelFilter 那五条断言查的是 td.n / indexOf / t++ 这些文本在不在。
    §131 已经证明这类断言会失明(把 JS 删成语法错误它们照样绿), 而筛选是
    面板上交互最多的一个功能, 值得真跑一遍。

    这里复用同一套脚手架: ast 取 _PANEL_SCRIPT 真值 -> 环境变量传给 node ->
    假 DOM 驱动 f() -> 断言它让哪些行可见、提示行说什么。
    """

    def setUp(self):
        self.node = shutil.which("node")
        if not self.node:
            self.skipTest("PATH 里没有 node: 面板 JS 的行为测试跑不了。"
                          "装一个 Node.js 就能让它生效 —— 它守的是"
                          "字符串断言失明的那一类缺陷")

    def _panel_js(self):
        import ast
        src = io.open(gm.__file__, encoding="utf-8").read()
        for node in ast.parse(src).body:
            if isinstance(node, ast.Assign) and any(
                    getattr(t, "id", None) == "_PANEL_SCRIPT"
                    for t in node.targets):
                return node.value.value
        self.fail("_PANEL_SCRIPT 不在 gpu_monitor 里了")

    def test_the_filter_behaves_in_every_state(self):
        u"""十三种筛选输入下, 可见行与提示行都对。"""
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "panel_filter_check.js")
        self.assertTrue(os.path.exists(script),
                        "缺少 tests/panel_filter_check.js")
        env = dict(os.environ)
        env["PANEL_JS"] = self._panel_js()
        r = subprocess.run([self.node, script], capture_output=True,
                           text=True, encoding="utf-8", env=env,
                           timeout=60)
        self.assertEqual(r.returncode, 0,
                         "面板筛选行为测试挂了:\n" + r.stdout + r.stderr)
        self.assertIn("all panel filter checks passed", r.stdout,
                      r.stdout + r.stderr)

class PanelConnBehaviour(unittest.TestCase):
    u"""断连提示 connshow/connhide 的行为测试: 真跑, 不是查字符串在不在。

    WebPanelLiveUpdate 那几条断言查的是 ++fails>=3 / connhide() / r.ok 这些
    文本在不在。§131 已经证明这类断言会失明, 而"取不到数据时页面说什么"
    是用户判断监控是否还活着的唯一依据, 值得真跑一遍。

    复用 §131/§132 那套脚手架: ast 取 _PANEL_SCRIPT 真值 -> 环境变量传给
    node -> 可控的假 fetch 驱动 pull() -> 断言 conn 的终态。
    """

    def setUp(self):
        self.node = shutil.which("node")
        if not self.node:
            self.skipTest("PATH 里没有 node: 面板 JS 的行为测试跑不了。"
                          "装一个 Node.js 就能让它生效 —— 它守的是"
                          "字符串断言失明的那一类缺陷")

    def _panel_js(self):
        import ast
        src = io.open(gm.__file__, encoding="utf-8").read()
        for node in ast.parse(src).body:
            if isinstance(node, ast.Assign) and any(
                    getattr(t, "id", None) == "_PANEL_SCRIPT"
                    for t in node.targets):
                return node.value.value
        self.fail("_PANEL_SCRIPT 不在 gpu_monitor 里了")

    def test_the_disconnect_banner_behaves_in_every_state(self):
        u"""七种(失败次数 x 是否恢复 x 是否 502)组合下, 顶部那行说得对。"""
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "panel_conn_check.js")
        self.assertTrue(os.path.exists(script),
                        "缺少 tests/panel_conn_check.js")
        env = dict(os.environ)
        env["PANEL_JS"] = self._panel_js()
        r = subprocess.run([self.node, script], capture_output=True,
                           text=True, encoding="utf-8", env=env,
                           timeout=60)
        self.assertEqual(r.returncode, 0,
                         "面板断连行为测试挂了:\n" + r.stdout + r.stderr)
        self.assertIn("all panel conn checks passed", r.stdout,
                      r.stdout + r.stderr)

class PanelJsHarnessSelfCheck(unittest.TestCase):
    u"""脚手架自检: drain() 给的 tick 必须够一轮 pull() 落地。

    drain 的 tick 数曾经是拍脑袋的 magic number。它不够时的失败形态很坏:
    断言读到还没落地的 Promise 状态, 看起来像产品有 bug, 实际是脚手架
    没等够。页面里再多一级 then, 这里会先红。

    判据是 PARTS 元素的 innerHTML —— 只有 pull() 的成功路径会写它,
    页面初始化时不碰(不像 hint.textContent, f() 一启动就写了)。
    """

    def setUp(self):
        self.node = shutil.which("node")
        if not self.node:
            self.skipTest("PATH 里没有 node: 面板 JS 的行为测试跑不了。"
                          "装一个 Node.js 就能让它生效")

    def _panel_js(self):
        import ast
        src = io.open(gm.__file__, encoding="utf-8").read()
        for node in ast.parse(src).body:
            if isinstance(node, ast.Assign) and any(
                    getattr(t, "id", None) == "_PANEL_SCRIPT"
                    for t in node.targets):
                return node.value.value
        self.fail("_PANEL_SCRIPT 不在 gpu_monitor 里了")

    def test_one_pull_lands_within_the_drain_budget(self):
        u"""drain(1) 之后, 成功路径该写的都必须写完。"""
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "panel_harness_selfcheck.js")
        self.assertTrue(os.path.exists(script),
                        "缺少 tests/panel_harness_selfcheck.js")
        env = dict(os.environ)
        env["PANEL_JS"] = self._panel_js()
        r = subprocess.run([self.node, script], capture_output=True,
                           text=True, encoding="utf-8", env=env,
                           timeout=60)
        self.assertEqual(r.returncode, 0,
                         "脚手架自检挂了:\n" + r.stdout + r.stderr)
        self.assertIn("harness self-check passed", r.stdout,
                      r.stdout + r.stderr)

class SparklineThresholdInEmptyState(unittest.TestCase):
    u"""点数不够时, 阈值线也必须画出来。

    老代码在 len(pts) < 2 时只画一句空态文案就 return, 阈值线整个不画。
    而空态恰恰是最需要参考基准的时候: 用户看到"最近 30 分钟无采样数据",
    想知道的是"阈值在哪、我离它多远", 却只有一句干巴巴的提示。

    btop 在数据不足时同样保留参考线, 这里跟着学。
    """

    class _Canvas:
        u"""记下调用了什么, 不真的画。"""

        def __init__(self, width=860, height=46):
            self._w, self._h = width, height
            self.lines = []
            self.texts = []

        def delete(self, *_a):
            pass

        def winfo_width(self):
            return self._w

        def winfo_height(self):
            return self._h

        def create_line(self, *coords, **kw):
            self.lines.append((coords, kw))

        def create_polygon(self, *_a, **_kw):
            pass

        def create_text(self, *pos, **kw):
            self.texts.append(kw.get("text", ""))

    def _draw(self, history, threshold):
        import gpu_tray
        app = object.__new__(gpu_tray.TrayApp)
        app.history = history
        app._draw_sparkline(self._Canvas(), threshold)
        return self._Canvas()

    def test_the_threshold_line_survives_an_empty_history(self):
        u"""一个点都没有(刚启动)时也画阈值线。"""
        c = self._Canvas()
        import gpu_tray
        app = object.__new__(gpu_tray.TrayApp)
        app.history = []
        app._draw_sparkline(c, 40)
        dashed = [ln for ln, kw in c.lines if kw.get("dash")]
        self.assertEqual(len(dashed), 1,
                         "空态下阈值线没画: 用户看不到自己离阈值多远")
        self.assertTrue(any("迁移阈值 40%" in t for t in c.texts),
                        f"空态下阈值标签没画: {c.texts}")

    def test_the_threshold_line_survives_a_stale_window(self):
        u"""有历史点但整个落在 30 分钟窗口外(休眠唤醒)时也画。"""
        c = self._Canvas()
        import gpu_tray
        app = object.__new__(gpu_tray.TrayApp)
        # spark_points 的窗口相对最新一点算(end - p[0] <= 1800),
        # 不是相对当前时钟。所以要两点相隔超过 30 分钟才落进空态分支 ——
        # 这正是休眠唤醒后的形状: 睡前采一次, 醒来又采一次。
        now = gm.time.time()
        app.history = [(now - 7200, 10.0), (now, 20.0)]
        app._draw_sparkline(c, 40)
        dashed = [ln for ln, kw in c.lines if kw.get("dash")]
        self.assertEqual(len(dashed), 1,
                         "窗口外空态下阈值线没画")
        self.assertTrue(any("无采样数据" in t for t in c.texts),
                        f"空态文案没出现: {c.texts}")

    def test_zero_threshold_draws_no_line_in_empty_state(self):
        u"""阈值为 0(该规则关闭)时不画线, 和有点数时一致。"""
        c = self._Canvas()
        import gpu_tray
        app = object.__new__(gpu_tray.TrayApp)
        app.history = []
        app._draw_sparkline(c, 0)
        self.assertEqual(c.lines, [], "阈值为 0 时不该有阈值线")

class ScratchDirDoesNotShadowStdlib(unittest.TestCase):
    u"""沙箱目录里的临时脚本不许用标准库模块名。

    .tmptest/run_unittest.py 把 .tmptest 插到 sys.path 最前面(为了 stub 顶上
    pystray / PIL)。于是那个目录里任何一个 .py 都能遮蔽同名标准库模块。

    真的踩过: 我为定位一次失败写了 .tmptest/bisect.py, 之后标准库 random
    执行 from bisect import ... 时导入了它, 它又 import ast, 递归到
    MemoryError, 把后面几十条用例全带崩。而现象极具误导性 —— traceback
    的行号对不上磁盘上的内容, 我先后怀疑过 .pyc 缓存、文件被替换、加载了
    另一份文件。

    这条用例就是把那个下午的教训钉住: 往 .tmptest 里丢文件之前, 名字得避开
    标准库。
    """

    def _scratch_dir(self):
        here = os.path.dirname(os.path.abspath(__file__))
        return os.path.join(os.path.dirname(here), ".tmptest")


    @staticmethod
    def _stdlib_names():
        u"""顶层标准库模块名。

        优先用 sys.stdlib_module_names(3.10+)。拿不到就退到一份内置常见
        名单 —— 它覆盖不到全部, 但 os/sys/re/json/ast/random/bisect 这些
        真正会被 from X import ... 导的都在。少扫几个名字远好过
        AttributeError 把整套测试带垮。
        """
        names = getattr(sys, "stdlib_module_names", None)
        if names:
            return set(names)
        return {
            "ast", "bisect", "collections", "ctypes",
            "datetime", "enum", "functools", "glob",
            "inspect", "io", "json", "math",
            "os", "pathlib", "queue", "random",
            "re", "shutil", "socket", "string",
            "struct", "subprocess", "sys", "tempfile",
            "textwrap", "threading", "time", "traceback",
            "types", "unicodedata", "warnings",
        }

    def test_no_scratch_file_shadows_a_stdlib_module(self):
        scratch = self._scratch_dir()
        if not os.path.isdir(scratch):
            self.skipTest("没有 .tmptest 目录")
        # 只扫本进程解释器认识的顶层模块名: 这样在没装某些包的机器上
        # 也不会误报(那些名字不在 sys.stdlib_module_names 里)
        stdlib = set(sys.stdlib_module_names)
        clashes = sorted(
            name for name in os.listdir(scratch)
            if name.endswith(".py")
            and name[:-3] in stdlib)
        # sys.stdlib_module_names 是 3.10 才有的。本项目没声明最低版本,
        # README 也只说"纯标准库 / Windows 10-11"—— 用户可能跑 3.9。
        # 拿不到那份清单就退到内置名单: 少扫几个名字仍能抓住最常见的
        # 那几个(os/sys/re/json/ast/...), 总比 AttributeError 把整套
        # 测试带垮好。
        stdlib = self._stdlib_names()
        self.assertEqual(clashes, [],
                         ".tmptest 里的这些文件会遮蔽同名标准库模块: %s。"
                         "run_unittest.py 把 .tmptest 插在 sys.path 最前面,"
                         "标准库 from X import ... 会导入它们而不是真模块"
                         % clashes)

    def test_the_stub_dir_is_not_shadowing_anything_we_care_about(self):
        u"""反向保险: stub 目录本身也不该引入新的遮蔽。

        stub 里放 pystray / PIL 是故意的(本环境读不到用户级 site-packages),
        但它同样在 sys.path 最前面。这条只确认它没夹带标准库名。
        """
        scratch = self._scratch_dir()
        stub = os.path.join(scratch, "stub")
        if not os.path.isdir(stub):
            self.skipTest("没有 .tmptest/stub 目录")
        stdlib = self._stdlib_names()
        clashes = sorted(
            name for name in os.listdir(stub)
            if name.endswith(".py") and name[:-3] in stdlib)
        self.assertEqual(clashes, [],
                         "stub 目录遮蔽了标准库模块: %s" % clashes)

class MinimumPythonVersion(unittest.TestCase):
    u"""README 承诺支持 3.8+, 就不能用更新版本的语法或标准库 API。

    语法层面其实炸得出来(match 语句在 3.9 上直接 SyntaxError), 所以真正
    危险的是标准库 API: 它们不报错, 只是到那个版本才存在, 用户在 3.8 上
    跑起来才发现少了功能。

    上一轮就踩过一次: 我在测试里用了 sys.stdlib_module_names(3.10+),
    而项目从没声明过最低版本。当时如果用户跑 3.8, 那条用例会
    AttributeError 把整套测试带垮。

    这条用例把 README 那句承诺变成可验证的: 扫三个源码文件的 AST, 
    撞上下表里的语法或 API 就红。
    """

    # (名字, 最低版本, 说明)。只收真正会在运行时炸的, 不收 3.8 以前就有的。
    NEW_API = (
        ("removeprefix", 3.9, "str.removeprefix"),
        ("removesuffix", 3.9, "str.removesuffix"),
        ("pairwise", 3.10, "itertools.pairwise"),
        ("batched", 3.12, "itertools.batched"),
        ("chdir", 3.11, "contextlib.chdir"),
        ("unparse", 3.9, "ast.unparse"),
        ("randbytes", 3.9, "random.randbytes"),
        ("isjunction", 3.12, "os.path.isjunction"),
        ("lcm", 3.9, "math.lcm"),
    )

    NEW_NAMES = (
        ("Self", 3.11, "typing.Self"),
        ("StrEnum", 3.11, "enum.StrEnum"),
        ("TaskGroup", 3.11, "asyncio.TaskGroup"),
        ("tomllib", 3.11, "tomllib"),
        ("zoneinfo", 3.9, "zoneinfo"),
        ("graphlib", 3.9, "graphlib"),
    )

    def _sources(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        return [os.path.join(root, n) for n in
                ("gpu_monitor.py", "gpu_tray.py",
                 os.path.join("tests", "test_gpu_monitor.py"))]

    def test_no_post_38_syntax_is_used(self):
        u"""不许用 match 语句(3.10)之类的新语法。"""
        import ast
        for path in self._sources():
            with io.open(path, encoding="utf-8") as f:
                tree = ast.parse(f.read())
            for node in ast.walk(tree):
                # Module 之类的容器节点没有 lineno, 而 assertNotIsInstance
                # 的 msg 是惰性求值的 —— 只有真失败了才会去取 lineno。
                # 但为了不在消息里冒出 None, 这里统一取不到就给 "?"。
                if isinstance(node, ast.Match):
                    self.fail(
                        "%s 第 %s 行用了 match 语句(3.10+), "
                        "而 README 承诺支持 3.8"
                        % (os.path.basename(path),
                           getattr(node, "lineno", "?")))

    def test_no_post_38_stdlib_api_is_used(self):
        u"""不许用下表中那些 3.9+ 才有的标准库 API。"""
        import ast
        bad = []
        for path in self._sources():
            with io.open(path, encoding="utf-8") as f:
                tree = ast.parse(f.read())
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute):
                    for name, ver, label in self.NEW_API:
                        if node.attr == name:
                            bad.append("%s:%s %s(%.1f+)"
                                       % (os.path.basename(path),
                                          node.lineno, label, ver))
                elif isinstance(node, ast.Name):
                    for name, ver, label in self.NEW_NAMES:
                        if node.id == name:
                            bad.append("%s:%s %s(%.1f+)"
                                       % (os.path.basename(path),
                                          node.lineno, label, ver))
        self.assertEqual(bad, [],
                         "这些用法超出 README 承诺的 3.8: %s" % bad)

    def test_the_readme_states_the_minimum_version(self):
        u"""README 得把最低版本写出来, 否则承诺无处可查。"""
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with io.open(os.path.join(root, "README.md"), encoding="utf-8") as f:
            readme = f.read()
        self.assertIn("3.8", readme,
                      "README 没写最低 Python 版本, 上面两条就没了依据")

class BuildSpecIsPortable(unittest.TestCase):
    u"""PyInstaller spec 不许写死本机绝对路径。

    两个 .spec 原来把 D:\\aishare\\repo\\gpu-migrate 硬编码在 datas 与
    Analysis 里 —— 换机器、换目录 clone 之后构建直接失败, 而报错指向的是
    PyInstaller 内部, 看不出是路径写死。改用 PyInstaller 注入的 SPECPATH
    (spec 所在目录)之后, 任意目录都能构建。

    另外这两个文件原先躺在 .tmptest/ 里, 而 .tmptest/ 在 .gitignore 中 ——
    也就是说构建配置根本没进版本控制, 别人 clone 下来没有 spec 可用。
    所以这条用例同时盯两件事: 文件得在仓库里, 且路径可移植。
    """

    SPECS = ("GPUMigrate.spec", "GPUMigrate-onedir.spec")

    def _root(self):
        return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def test_the_specs_live_in_the_repo_not_in_the_scratch_dir(self):
        u"""spec 必须在仓库里, 否则 clone 下来没法构建。"""
        root = self._root()
        for name in self.SPECS:
            path = os.path.join(root, name)
            self.assertTrue(os.path.exists(path),
                            "%s 不在仓库根目录: 构建配置没进版本控制, "
                            "别人 clone 下来没有 spec 可用" % name)

    def test_no_absolute_path_of_this_machine_is_baked_in(self):
        u"""spec 里不许出现本机绝对路径。"""
        root = self._root()
        for name in self.SPECS:
            with io.open(os.path.join(root, name), encoding="utf-8") as f:
                text = f.read()
            self.assertNotIn("D:" + chr(92) + chr(92) + "aishare", text,
                             "%s 里写死了本机路径" % name)
            self.assertNotIn("D:/aishare", text,
                             "%s 里写死了本机路径" % name)

    def test_the_specs_use_specpath(self):
        u"""入口脚本与图标都得走 SPECPATH。"""
        root = self._root()
        for name in self.SPECS:
            with io.open(os.path.join(root, name), encoding="utf-8") as f:
                text = f.read()
            self.assertIn("SPECPATH", text,
                          "%s 没用 SPECPATH: 换目录构建会失败" % name)
            # 入口脚本和 app.ico 两处都要
            self.assertIn("gpu_monitor.py", text)
            self.assertIn("app.ico", text)

class ReadmeBuildInstructionsMatchTheSpecs(unittest.TestCase):
    u"""README 说的打包方式和 spec 里的实际配置必须一致。

    README 让用户直接用 spec, 并列出 spec 已固化的几项参数。这条用例
    核对那句话: 文档承诺的东西 spec 里真有, 否则用户照着做出来的包就是
    坏的, 而坏法很隐蔽(漏 collect-all PIL 的 exe 能启动、一开面板才崩)。
    """

    def _root(self):
        return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def _read(self, name):
        with io.open(os.path.join(self._root(), name), encoding="utf-8") as f:
            return f.read()

    def test_both_specs_are_named_in_the_readme(self):
        u"""README 得把两个 spec 都点出来, 包括一体版那个。"""
        readme = self._read("README.md")
        for name in ("GPUMigrate.spec", "GPUMigrate-onedir.spec"):
            self.assertIn(name, readme,
                          "README 没提 %s: 用户不知道有它" % name)

    def test_the_readme_warns_about_python_dash_m(self):
        u"""python -m PyInstaller 那句警告得在。

        直接 pyinstaller 可能指向另一个环境 —— 这是构建失败最常见的原因,
        README 原先写过, 改写时不能丢。
        """
        self.assertIn("python -m PyInstaller", self._read("README.md"))

    def test_the_specs_collect_both_optional_deps(self):
        u"""spec 必须收集 pystray 与 PIL。

        README 说这两项已固化。漏 PIL 尤其阴: 打包能成功, 运行到开面板才崩。
        """
        for name in ("GPUMigrate.spec", "GPUMigrate-onedir.spec"):
            text = self._read(name)
            for pkg in ("pystray", "PIL"):
                self.assertIn("collect_all(" + chr(39) + pkg + chr(39) + ")",
                              text,
                              "%s 没收集 %s" % (name, pkg))

    def test_the_specs_bundle_the_icon(self):
        u"""app.ico 必须打进包。

        漏了它窗口图标会退化成去找 exe 同级的文件 —— 用户看到的是默认
         Python 图标, 不会联想到是打包漏了东西。
        """
        for name in ("GPUMigrate.spec", "GPUMigrate-onedir.spec"):
            self.assertIn("app.ico", self._read(name))

    def test_the_specs_run_without_a_console_window(self):
        u"""console=False: 这是个托盘程序, 不该弹黑框。"""
        for name in ("GPUMigrate.spec", "GPUMigrate-onedir.spec"):
            self.assertIn("console=False", self._read(name),
                          "%s 会带一个控制台窗口" % name)

class BundledDepsMatchImports(unittest.TestCase):
    u"""spec 收集的第三方包必须正好是源码 import 的那些。

    现在是齐的(PIL / pystray), 但没有东西保证它一直齐。哪天有人给
    gpu_tray.py 加一句 import requests 而忘了改 spec, 打出来的包能构建、
    能启动, 直到运行到那一行才 ModuleNotFoundError —— 而用户手上只有一个
    exe, 没有任何线索指向漏收集。

    这条用例把三边对齐: 源码 import 的第三方包、spec 里 collect_all 的、
    README 里 pip install 的。PyPI 名与 import 名不一致的那几个(pillow ->
    PIL)走一张映射表, 不算偏差。
    """

    # PyPI 发行名 -> import 名。只收真正不一致的, 其余默认同名。
    PYPI_TO_IMPORT = {
        "pillow": "PIL",
        "pywin32": "win32api",
        "beautifulsoup4": "bs4",
        "scikit-learn": "sklearn",
    }

    def _root(self):
        return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def _imported_third_party(self):
        u"""源码里 import 的第三方顶层包(本仓库自己的模块排除)。"""
        import ast
        own = {"gpu_monitor", "gpu_tray"}
        stdlib = set(getattr(sys, "stdlib_module_names", ()))
        found = set()
        for name in ("gpu_monitor.py", "gpu_tray.py"):
            path = os.path.join(self._root(), name)
            with io.open(path, encoding="utf-8") as f:
                tree = ast.parse(f.read())
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        if top not in stdlib and top not in own:
                            found.add(top)
                elif (isinstance(node, ast.ImportFrom)
                      and node.module and not node.level):
                    top = node.module.split(".")[0]
                    if top not in stdlib and top not in own:
                        found.add(top)
        return found

    def _spec_collected(self):
        import re
        found = set()
        for name in ("GPUMigrate.spec", "GPUMigrate-onedir.spec"):
            path = os.path.join(self._root(), name)
            with io.open(path, encoding="utf-8") as f:
                text = f.read()
            found |= set(re.findall(
                r"collect_all\(['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?\)",
                text))
        return found

    def test_the_spec_collects_exactly_what_the_code_imports(self):
        u"""spec 收集的集合 == 源码 import 的集合。"""
        imported = self._imported_third_party()
        collected = self._spec_collected()
        self.assertEqual(
            collected, imported,
            "spec 收集的和源码 import 的不一致。"
            "多收集: %s; 漏收集: %s(漏的那些会让打出来的包运行到才崩)"
            % (sorted(collected - imported), sorted(imported - collected)))

    def test_the_readme_lists_the_same_deps(self):
        u"""README 的 pip install 也要覆盖同一批(按 import 名比)。"""
        import re
        BT = chr(96)      # 反引号: README 里 pip install 那行是包在代码span里的
        path = os.path.join(self._root(), "README.md")
        with io.open(path, encoding="utf-8") as f:
            readme = f.read()
        m = re.search(r"pip install ([^" + BT + r"\n]+)", readme)
        self.assertIsNotNone(m, "README 没有 pip install 那行")
        listed = {w for w in m.group(1).split() if not w.startswith("-")}
        as_imports = {self.PYPI_TO_IMPORT.get(w, w) for w in listed}
        imported = self._imported_third_party()
        self.assertEqual(
            as_imports, imported,
            "README 说的依赖和源码 import 的不一致: "
            "README 多说了 %s, 漏说 %s(漏说的那些用户根本没装)"
            % (sorted(as_imports - imported), sorted(imported - as_imports)))

class BuildVerifierScript(unittest.TestCase):
    u"""tools/verify_build.py 得在, 且能真跑(至少 --help 级别的自检)。

    spec 是构建配置, 配置最容易悄悄烂掉, 而烂掉的后果都在用户侧才显现。
    所以有个脚本能把"构建 + 跑一次"固化成一条命令。这条用例只做轻量
    自检: 脚本在、能 parse、里面提到了两个 spec。真构建太慢(约 8 秒一个,
    还要装 PyInstaller), 不该塞进每次跑的测试套件。
    """

    def _root(self):
        return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def test_the_verifier_script_exists_and_parses(self):
        import ast
        path = os.path.join(self._root(), "tools", "verify_build.py")
        self.assertTrue(os.path.exists(path),
                        "缺少 tools/verify_build.py: 改完 spec 没有一键验证手段")
        with io.open(path, encoding="utf-8") as f:
            text = f.read()
        ast.parse(text)      # 语法坏了 import 时才炸, 这里先炸

    def test_the_verifier_covers_both_specs(self):
        u"""两个 spec 都要被验到, 只验一个等于另一半没人管。"""
        path = os.path.join(self._root(), "tools", "verify_build.py")
        with io.open(path, encoding="utf-8") as f:
            text = f.read()
        for name in ("GPUMigrate.spec", "GPUMigrate-onedir.spec"):
            self.assertIn(name, text,
                          "verify_build.py 没验 %s" % name)

    def test_the_verifier_insists_on_python_dash_m(self):
        u"""脚本必须用 python -m PyInstaller, 不能直接 pyinstaller。

        本机 pyinstaller 指向 Python312 的 Scripts, 而项目跑 3.14 —— 用错
        解释器构建出来的包和源码不是一套, 且这种错当场看不出来。
        """
        path = os.path.join(self._root(), "tools", "verify_build.py")
        with io.open(path, encoding="utf-8") as f:
            text = f.read()
        self.assertIn("-m", text)
        self.assertIn("PyInstaller", text)
        self.assertIn("sys.executable", text,
                      "没用当前解释器: 得是 python -m PyInstaller, "
                      "不是去 PATH 里找 pyinstaller")

    def test_the_readme_claim_matches_what_the_verifier_does(self):
        """README 说两个 spec 都真跑过, 验证器就得真的覆盖两个。

        文档说超前话是这个仓库反复出现的问题(MB/MiB、暂停文案都是),
        所以 README 里带实测结论的声明, 该有东西核对它站得住。这里核对
        最基础的一条: 说了两个, 就得验两个。
        """
        path = os.path.join(self._root(), "tools/verify_build.py")
        with io.open(path, encoding="utf-8") as f:
            text = f.read()
        with io.open(os.path.join(self._root(), "README.md"),
                     encoding="utf-8") as f:
            readme = f.read()
        for name in ("GPUMigrate.spec", "GPUMigrate-onedir.spec"):
            self.assertIn(name, readme)
        self.assertIn("SPECS = (", text,
                      "verify_build.py 没有 SPECS 清单")
        i = text.index("SPECS = (")
        j = text.index(")", i)
        listed = text[i:j]
        for name in ("GPUMigrate.spec", "GPUMigrate-onedir.spec"):
            self.assertIn(name, listed,
                          "README 说验两个, 但 SPECS 里没有 " + name)

    def test_the_readme_points_at_the_verifier(self):
        u"""README 该提一句有这个脚本, 否则没人知道。"""
        path = os.path.join(self._root(), "README.md")
        with io.open(path, encoding="utf-8") as f:
            readme = f.read()
        self.assertIn("verify_build", readme,
                      "README 没提 tools/verify_build.py")

class CrossSurfaceRowOrder(unittest.TestCase):
    """同一份快照, --list / Web 面板 / 托盘三面必须落在同一个行序上。

    --list 是诊断用, 仍给全量(含 0%/0MB 的噪声行); 面板和托盘用
    row_is_noise 把噪声行滤掉(README 记了这条约定)。所以这里比的是
    "共有的非噪声行"的顺序, 外加 --list 保留噪声行这一既有约定。
    三者共用的行序主键是 activity_key(GPU%、专用MB、共享MB 取最大),
    并列按 pid 升序 —— 这条不变量原先只活在 .tmptest 探针里, 没有
    测试兜底。
    """

    MB = 1024 * 1024

    def setUp(self):
        import gpu_tray
        self.saved = (gm.collect_gpu_sample, gm.luid_to_name,
                      gm.pid_to_name, gpu_tray.pid_to_name)

    def tearDown(self):
        import gpu_tray
        (gm.collect_gpu_sample, gm.luid_to_name, gm.pid_to_name,
         gpu_tray.pid_to_name) = self.saved

    def _name(self, pid):
        return {700: "mem.exe", 500: "mid.exe", 100: "zzz.exe",
                900: "aaa.exe", 300: "idle.exe"}.get(pid)

    def _snap(self):
        mb = self.MB
        return {
            "util_by_pid": {100: 50.0, 900: 50.0, 300: 0.0,
                           700: 5.0},
            "gpu_all_by_pid": {700: 5.0, 500: 60.0, 100: 50.0,
                              900: 50.0, 300: 0.0},
            "dgpu_util_by_pid": {500: 60.0},
            "shared_by_pid": {700: 300 * mb, 100: 50 * mb,
                              900: 50 * mb, 300: 0},
            "dedicated_by_pid": {100: 0, 900: 0, 300: 0},
            "igpu_luids": [0], "dgpu_luids": [1], "kind_cache": {},
            "pid_names": {700: "mem.exe", 500: "mid.exe",
                          100: "zzz.exe", 900: "aaa.exe",
                          300: "idle.exe"},
            "mode": "smart", "threshold": 40.0, "power_saver_auto": False,
            "on_battery": False, "history": [], "dgpu_temp": None,
        }

    def _web_order(self):
        html = gm.panel_html(self._snap(), {})
        return [int(x) for x in
                re.findall(r"<td class=pid>(\d+)</td>", html)]

    def _tray_order(self):
        import gpu_tray
        app = object.__new__(gpu_tray.TrayApp)
        app.sort_state = {"col": "auto", "desc": True}
        app.filter_text = ""
        app.lock = threading.Lock()
        app._name_cache = {}
        app.snapshot = self._snap()
        app._pid_name = self._name
        app._gpu_name = lambda _luid: "gpu"
        gpu_tray.pid_to_name = lambda pid: (self._name(pid), None)
        inserted = []

        class _Tree:
            def delete(self, *_a):
                pass

            def insert(self, _p, _pos, values=None, tags=None):
                inserted.append(values)

            def get_children(self):
                return ()

        class _Tip:
            def config(self, text=None):
                self.text = text

        gpu_tray.TrayApp._refresh_tree(app, _Tree(), _Tip())
        return [int(v[1]) for v in inserted]

    def _cli_order(self):
        mb = self.MB
        usage = {(100, IGPU_LUID, 0): 50.0, (900, IGPU_LUID, 0): 50.0,
                 (700, IGPU_LUID, 0): 5.0, (500, DGPU_LUID, 0): 60.0,
                 (300, IGPU_LUID, 0): 0.0}
        mem_shared = {(100, IGPU_LUID, 0): 50 * mb,
                      (900, IGPU_LUID, 0): 50 * mb,
                      (700, IGPU_LUID, 0): 300 * mb}
        sample = (usage, mem_shared, {},
                  {(IGPU_LUID, 0): None, (DGPU_LUID, 0): None})
        gm.collect_gpu_sample = lambda *a, **k: sample
        gm.luid_to_name = {IGPU_LUID: IGPU_NAME,
                           DGPU_LUID: DGPU_NAME}.get
        gm.pid_to_name = lambda pid: (self._name(pid), "x")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            gm.cmd_list()
        return [int(m.group(1)) for m in
                (re.search(r"\s(\d+)\s+\d+\.\d%", ln)
                 for ln in out.getvalue().splitlines()) if m]

    def test_three_surfaces_share_the_activity_order(self):
        web = self._web_order()
        tray = self._tray_order()
        cli = [p for p in self._cli_order() if p != 300]
        self.assertEqual(web, [700, 500, 100, 900],
                         "Web 行序: 活动量降序(700 靠显存领跑), "
                         "并列(同为 50)按 pid 升序")
        self.assertEqual(tray, web, "托盘自动档必须和 Web 面板同序")
        self.assertEqual(cli, web,
                         "--list 的非噪声行必须和面板同序")
        self.assertLess(web.index(100), web.index(900),
                        "并列该按 pid, 不该被进程名 zzz/aaa 左右")

    def test_list_keeps_the_noise_row_but_panel_hides_it(self):
        self.assertIn(300, self._cli_order(),
                      "--list 是诊断用, 0%/0MB 行仍要看到(README 约定)")
        self.assertNotIn(300, self._web_order(),
                         "面板要把噪声行滤掉")

    def test_default_row_order_is_the_shared_activity_key(self):
        import gpu_tray
        self.assertIs(gpu_tray.activity_key, gm.activity_key,
                      "托盘与面板必须共用同一个 activity_key")
        with tempfile.TemporaryDirectory() as d:
            cfg = os.path.join(d, "config.json")
            with open(cfg, "w", encoding="utf-8") as f:
                json.dump({"threshold_percent": 20}, f)
            app = gpu_tray.TrayApp(cfg)
            release_tray_icon_class(app)
        self.assertEqual(app.sort_state, {"col": "auto", "desc": True},
                         "托盘默认应落在三面共用的活动量顺序上")


class FakeKernelProcessView:
    """替身 kernel32: denied 里的 pid 一律 OpenProcess 失败。

    paths = {pid: 完整路径}  (OpenProcess + QueryFullProcessImageNameW)
    names = {pid: 映像名}    (Toolhelp 快照, 没有路径)
    snapshot_handle = -1 即 CreateToolhelp32Snapshot 失败。
    """

    def __init__(self, paths=None, names=None, denied=(),
                 snapshot_handle=4321, fail_query=()):
        self.paths = paths or {}
        self.names = names or {}
        self.denied = set(denied)
        self.fail_query = set(fail_query)
        self.snapshot_handle = snapshot_handle
        self.snapshots = 0
        self.entry_sizes = []
        self._enum = None
        self._opened = None

    def OpenProcess(self, _flags, _inherit, pid):
        self._opened = pid
        if pid in self.denied or pid not in self.paths:
            return 0                       # 权限不够, 或进程不存在
        return 1234

    def QueryFullProcessImageNameW(self, _h, _flags, buf, size):
        if self._opened in self.fail_query:
            return 0
        path = self.paths[self._opened]
        buf.value = path
        _set_out(size, len(path))
        return 1

    def CloseHandle(self, _h):
        return 1

    def CreateToolhelp32Snapshot(self, _flags, _pid):
        self.snapshots += 1
        return self.snapshot_handle

    def Process32FirstW(self, _handle, entry):
        self.entry_sizes.append(_deref(entry).dwSize)
        self._enum = iter(self.names.items())
        return self._advance(entry)

    def Process32NextW(self, _handle, entry):
        return self._advance(entry)

    def _advance(self, entry):
        try:
            pid, name = next(self._enum)
        except StopIteration:
            return 0                       # ERROR_NO_MORE_ITEMS
        target = _deref(entry)
        target.th32ProcessID = pid
        target.szExeFile = name
        return 1


class ProcessNameResolution(unittest.TestCase):
    """--list 里成片的 "?" 不是进程不存在, 是 OpenProcess 被拒。

    实测一次采样 39 个进程有 10 个拿不到名字 (System / csrss / dwm / vmwp /
    杀软...), 全是 ERROR_ACCESS_DENIED(5)。Toolhelp 快照只要枚举权限就能把
    名字补上, 代价是拿不到完整路径 —— 于是调用方从此必须容忍 full 为 None。
    """

    def setUp(self):
        self.saved = gm.kernel32
        self.saved_ttl = gm._SNAPSHOT_TTL
        self.saved_cache = gm._name_snapshot
        # 整个换掉, 不是清空: 缓存那两个键必须一直在, 否则取不到就 KeyError
        gm._name_snapshot = {"at": 0.0, "names": {}}

    def tearDown(self):
        gm.kernel32 = self.saved
        gm._SNAPSHOT_TTL = self.saved_ttl
        gm._name_snapshot = self.saved_cache

    def install(self, **kw):
        fake = FakeKernelProcessView(**kw)
        gm.kernel32 = fake
        return fake

    def test_denied_process_still_gets_a_name_without_a_path(self):
        self.install(paths={100: r"D:\app\heavy.exe"},
                     names={4: "System", 100: "heavy.exe"}, denied={4})
        self.assertEqual(gm.pid_to_name(4), ("System", None),
                         "被拒也该有名字, 缺的只是完整路径")
        self.assertEqual(gm.pid_to_name(100),
                         ("heavy.exe", r"D:\app\heavy.exe"),
                         "打得开句柄的老路不能变")

    def test_nothing_found_returns_none(self):
        fake = self.install(paths={}, names={4: "System"})
        self.assertIsNone(gm.pid_to_name(9999))
        self.assertEqual(fake.snapshots, 1,
                         "名字查不到也要真的去翻过快照, 不能直接 None")

    def test_failed_image_name_query_falls_back_to_the_snapshot(self):
        self.install(paths={100: r"D:\app\heavy.exe"},
                     names={100: "heavy.exe"}, fail_query={100})
        self.assertEqual(gm.pid_to_name(100), ("heavy.exe", None),
                         "查不到镜像名不等于进程没了")

    def test_snapshot_entry_sets_dwsize_to_the_struct_size(self):
        fake = self.install(names={4: "System"})
        gm.pid_to_name(9999)
        self.assertEqual(fake.entry_sizes,
                         [ctypes.sizeof(gm._PROCESSENTRY32W)],
                         "dwSize 写错, Windows 直接拒绝枚举")

    def test_snapshot_is_cached_within_the_ttl(self):
        fake = self.install(names={4: "System"})
        gm.pid_to_name(4)
        gm.pid_to_name(4)
        self.assertEqual(fake.snapshots, 1, "TTL 内不该反复拍快照")

    def test_expired_ttl_takes_a_fresh_snapshot(self):
        fake = self.install(names={4: "System"})
        gm._SNAPSHOT_TTL = 0.0
        gm.pid_to_name(4)
        gm.pid_to_name(4)
        self.assertEqual(fake.snapshots, 2, "缓存过期后要重新拍")

    def test_failed_snapshot_is_not_fatal(self):
        fake = self.install(names={}, snapshot_handle=-1)
        self.assertIsNone(gm.pid_to_name(9999))
        self.assertEqual(fake.snapshots, 1, "失败也是真的去试过")
        self.assertEqual(fake.entry_sizes, [],
                         "INVALID_HANDLE_VALUE 不能喂给枚举器")


class SharedLogicIsOneSource(unittest.TestCase):
    """托盘是 gpu_monitor 上的一层薄 UI, 模块级 import 进来的共用逻辑不许被复制/包裹。

    gpu_tray 与 Web 面板必须说同一套话: 凡是模块级 `from gpu_monitor import`
    进来的名字, 在托盘里必须还是**同一个对象**。一旦有人在 gpu_tray 里重写或包装
    其中一个(哪怕只为"微调一下"), 同一个数就会在两个界面给出两套结果。这条把
    activity_key / row_is_noise / heat_class / spark_* / PREF_HIGH_TEXT 那几处
    分散的 is 守卫, 一次性覆盖到模块级 import 的每一个符号; 名单直接从 gpu_tray
    源码顶层 ImportFrom 里 AST 抽取, 将来往 from-import 里加新共用函数会自动纳入。

    只看**模块级** import: 函数体内 `from gpu_monitor import notify` 那种局部引用
    不进名单(它不是 gpu_tray 的模块属性, 与"两界面共用"无关)。
    """

    def _imported_gpu_monitor_names(self):
        import ast
        import gpu_tray
        with io.open(gpu_tray.__file__, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        names = []
        for node in tree.body:            # 只看顶层, 不含函数内局部 import
            if isinstance(node, ast.ImportFrom) and node.module == "gpu_monitor":
                names.extend(a.name for a in node.names)
        return names

    def _divergent(self, names):
        import gpu_tray
        return [n for n in names
                if getattr(gpu_tray, n) is not getattr(gm, n)]

    def test_every_imported_name_is_the_same_object(self):
        names = self._imported_gpu_monitor_names()
        self.assertTrue(names, "没从 gpu_tray 顶层抽到 import 名单, 抽取逻辑该修了")
        self.assertEqual(self._divergent(names), [],
                         "这些共用符号被托盘复制/包装了一份")

    def test_the_tray_is_imported_before_any_stub_can_exist(self):
        """gpu_tray 的 import 必须留在本模块顶层, 不许搬进用例里。

        "共用同一份逻辑"有个隐性前提: gpu_tray 顶层
        `from gpu_monitor import pid_to_name` 绑的是 import 那一刻的值。
        谁第一个 import gpu_tray, 这些名字就绑到那一刻的 gm 属性上 ——
        放进用例里 import, 撞上的正是 ListTableLayout.setUp 挂着的
        NAMES.get 替身; 托盘于是永久拿住那份替身, 而还原只发生在 gm
        那一侧。上面那条 assertIs 拿活的值一比反而看不出来。顶层 import
        让绑定落在任何替身出现之前。这条用 AST 看守这个前提。
        """
        with io.open(__file__, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        top = [n for n in tree.body
               if isinstance(n, (ast.Import, ast.ImportFrom))
               and any(a.name.split(".")[0] == "gpu_tray"
                       for a in n.names)]
        self.assertTrue(top, "gpu_tray 必须在本模块顶层 import, "
                            "否则共用绑定会被 import 顺序污染")

    def test_a_copied_shared_function_is_caught(self):
        """回退验证: 托盘若自造一个同名函数, 分歧名单必须点名 heat_class。"""
        import gpu_tray
        saved = gpu_tray.heat_class
        self.addCleanup(setattr, gpu_tray, "heat_class", saved)
        gpu_tray.heat_class = lambda pct: "cool"   # 模拟有人复制一份
        self.assertIn("heat_class", self._divergent(
            self._imported_gpu_monitor_names()))


class HeatClass(unittest.TestCase):
    """凉/温/热三档的分界线: 图标、表格、汇总卡共用它。"""

    def test_boundaries(self):
        for pct, want in ((0, "cool"), (29.9, "cool"), (30, "warm"),
                          (59.9, "warm"), (60, "hot"), (100, "hot")):
            with self.subTest(pct=pct):
                self.assertEqual(gm.heat_class(pct), want)

    def test_the_tray_shares_the_one_heat_class(self):
        # 热度阈值只能有一处: 托盘图标/表格与 Web 面板共用同一个 heat_class,
        # 别在 gpu_tray 抄一份 30/60, 否则同一个数两面染成两个色。
        import gpu_tray
        self.assertIs(gpu_tray.heat_class, gm.heat_class,
                      "托盘必须复用 gpu_monitor 的 heat_class, 别自己抄阈值")

    def test_icon_rgba_decodes_the_palette(self):
        import gpu_tray
        # 色值跟当前系统的浅/深主题走, 所以不钉某个 hex, 钉同源性。
        hot = gpu_tray._HEAT_COLOR["hot"].lstrip("#")
        self.assertEqual(gpu_tray._icon_rgba("hot"),
                         (int(hot[0:2], 16), int(hot[2:4], 16),
                          int(hot[4:6], 16), 255))
        fg = gpu_tray._FG.lstrip("#")
        self.assertEqual(gpu_tray._icon_rgba(""),
                         (int(fg[0:2], 16), int(fg[2:4], 16),
                          int(fg[4:6], 16), 255),
                         "空类也要有颜色, 和 _heat_color 同一个来源")

    def test_the_icon_paints_with_the_shared_palette(self):
        """图标自己存一套 RGB 的话, 同一个数在托盘和表格里两个色。"""
        import gpu_tray

        fills = []

        class _Recorder:
            def ellipse(self, *a, **kw):
                fills.append(kw["fill"])

            def text(self, *a, **kw):
                pass

            def textbbox(self, _box, _text, font=None):
                return (0, 0, 10, 10)

        saved = gpu_tray.ImageDraw
        gpu_tray.ImageDraw = type("M", (), {"Draw": lambda _i: _Recorder()})
        try:
            for pct in (10, 30, 60, 90):
                gpu_tray._make_icon_image(pct)
        finally:
            gpu_tray.ImageDraw = saved
        self.assertEqual(fills, [gpu_tray._icon_rgba(c) for c in
                                 ("cool", "warm", "hot", "hot")],
                         "图标三档必须落在表格那一套色上")

    def test_icon_font_falls_back_across_missing_fonts(self):
        u"""arialbd 缺失时按序找备用粗体, 全缺失才退内置位图字。

        load_default() 是 11px 左右的位图字, 缩到 16x16 任务栏后数字糊成
        一团 —— 没装 Arial Bold 的机器不能因此就看不清托盘数字。
        """
        import gpu_tray

        tried = []
        saved = gpu_tray.ImageFont.truetype

        def fake_truetype(name, size, **kw):
            tried.append(name)
            if name != "msyhbd.ttc":
                raise OSError(name)
            # load_default() 自己也要走 truetype(..., layout_engine=), 桩把这个
            # 关键字一起吃成 TypeError —— 借真的 truetype 用完就还。
            gpu_tray.ImageFont.truetype = saved
            try:
                return gpu_tray.ImageFont.load_default()
            finally:
                gpu_tray.ImageFont.truetype = fake_truetype

        gpu_tray.ImageFont.truetype = fake_truetype
        try:
            img = gpu_tray._make_icon_image(50)
        finally:
            gpu_tray.ImageFont.truetype = saved
        self.assertEqual(tried, ["arialbd.ttf", "segoeuib.ttf", "msyhbd.ttc"])
        self.assertIsInstance(img, gpu_tray.Image.Image,
                             "回退路径也要画得出一幅图标")



class PanelSummaryCards(unittest.TestCase):
    """面板顶部那排汇总数: 口径只有一份, 托盘悬停不能另算一套。"""

    def _snap(self, **kw):
        return {**ModeDisplay.SNAP, **kw}

    def _card(self, snap, label):
        return {l: (t, c) for l, t, c, _tip in gm.panel_summary(snap)}[label]

    def test_an_idle_machine_still_shows_all_six_cards(self):
        summary = gm.panel_summary(self._snap())
        self.assertEqual([t for _l, t, _c, _tip in summary],
                         ["0.0%", "0.0%", "0 MiB", "0 MiB", "0", "40%"],
                         "开机空转也要有这六项, 少一项面板就塌一块")

    def test_missing_or_null_maps_are_not_fatal(self):
        """托盘和 Web 读到的快照不保证键齐全, 缺一个也不能让面板崩。"""
        for snap in ({}, {"util_by_pid": None, "gpu_all_by_pid": None,
                          "dgpu_util_by_pid": None, "shared_by_pid": None,
                          "dedicated_by_pid": None, "threshold": None}):
            with self.subTest(snap=snap):
                texts = [t for _l, t, _c, _tip in gm.panel_summary(snap)]
                self.assertEqual(texts, ["0.0%", "0.0%", "0 MiB", "0 MiB",
                                         "0", "0%"])

    def test_occupancy_is_the_busiest_process_not_the_sum(self):
        """相加会把 3 个 20% 显示成 60%, 看着像快满了, 其实没人满载。"""
        snap = self._snap(util_by_pid={1: 20.0, 2: 20.0, 3: 20.0},
                          dgpu_util_by_pid={1: 80.0})
        self.assertEqual(self._card(snap, "核显占用"), ("20.0%", "cool"))
        self.assertEqual(self._card(snap, "独显占用"), ("80.0%", "hot"))

    def test_memory_is_summed_across_processes(self):
        mb = 1024 * 1024
        snap = self._snap(dedicated_by_pid={1: mb, 2: 2 * mb},
                          shared_by_pid={1: 3 * mb, 3: mb})
        self.assertEqual(self._card(snap, "专用显存")[0], "3 MiB")
        self.assertEqual(self._card(snap, "共享显存")[0], "4 MiB")

    def test_the_process_count_is_the_union_of_all_maps(self):
        snap = self._snap(util_by_pid={1: 5.0},
                          dedicated_by_pid={2: 1024, 3: 1024},
                          shared_by_pid={4: 1024})
        self.assertEqual(self._card(snap, "GPU 进程")[0], "4",
                         "只在共享显存里露过脸的进程也是 GPU 进程")

    def test_the_cards_agree_with_the_tray_tooltip(self):
        """悬停写的占用和面板汇总卡必须是同一个数, 否则用户以为看错。"""
        # 专挑带小数的值: %.0f 会把 62.7% 收成 63%, 卡片却写 62.7%,
        # 两边对不上正是这里要钉死的。整数值(63.0)会把这条测试放过去。
        util = {7: 3.2, 8: 62.7}
        snap = self._snap(util_by_pid=util)
        title = TrayModeDisplay()._title(snap)
        text, cls = self._card(snap, "核显占用")
        self.assertEqual(text, "62.7%")
        self.assertEqual(cls, "hot")
        self.assertIn("核显占用 62.7%", title,
                      "悬停和汇总卡必须逐字同一个数, 不能一个取整一个小数")


    def test_every_card_carries_a_nonempty_tip(self):
        """六张卡都必须有悬停解释, 空的等于没有实现。

        panel_summary 是四元组之后, 第四项空串会安静地退化成旧行为 ——
        HTML 里 title='' 是个合法属性, 什么测试都不会红。所以这里逐个
        卡查非空, 并且规定最短长度, 免得将来塞个"占用"两个字交差。
        """
        for label, _t, _c, tip in gm.panel_summary(ModeDisplay.SNAP):
            self.assertTrue(tip.strip(), label + " 缺悬停解释")
            self.assertGreater(len(tip), 10)

    def test_the_card_tip_reaches_the_html_title(self):
        """Web 卡片悬停 = panel_summary 第四项, 不是另写的一套文案。

        Web 端没有托盘那种 Tk 弹泡, title 属性就是全部实现; 口径跑偏的
        话两边说着两件事, 用户只能信一个。
        """
        html = gm.panel_html(ModeDisplay.SNAP, {})
        for label, _t, _c, tip in gm.panel_summary(ModeDisplay.SNAP):
            self.assertIn(f"<div class=card title='{tip}'>"
                          f"<span>{label}</span>", html)

    def test_every_header_carries_a_nonempty_tip(self):
        """八个表头都要有解释: 专用MB 和 GPU% 光看列名看不出口径。

        表头解释放在 _HDR_TIPS, 与托盘列头共用; 漏一个的表现是那一列
        悬停什么都不弹, 而别的列都弹 —— 很难看, 也看不出是漏了。
        """
        for col in ("name", "pid", "gpu", "igpu", "dgpu",
                    "dmem", "smem", "pref"):
            tip = gm._HDR_TIPS.get(col, "")
            self.assertTrue(tip.strip(), col + " 缺表头解释")
            html = gm.panel_html(ModeDisplay.SNAP, {})
            self.assertIn(gm._tip(col) + ">", html)

    def test_summary_cards_do_not_emit_an_empty_class_attribute(self):
        """不需要热度类的卡不能输出 `class=`。

        panel_summary 对显存/进程数/阈值那几张返回空类名, 而模板无条件
        拼 `class={cls}`, 于是产出 `<b class=>11712 MB</b>` —— 无值属性
        是畸形 HTML。浏览器会兜底成 class="", 看着没差别, 但它说明模板
        没有为"可选的类名"这条路上心: 哪天 cls 里带进空格或符号, 属性
        就会当场截断。托盘侧 _heat_color("") 有兜底, Web 这边没有。
        """
        html = gm.panel_html({"util_by_pid": {100: 50.0},
                              "igpu_luids": set(), "dgpu_luids": set(),
                              "mode": "saver", "threshold": 40.0}, {})
        self.assertNotIn("class=>", html,
                         "空的 class= 是畸形 HTML, 见 panel_html 汇总卡")
        for label in ("专用显存", "共享显存", "GPU 进程", "生效阈值"):
            self.assertIn(label, html, "汇总卡少了一张: " + label)
        # 有热度类的那两张照旧带 class
        self.assertIn("<b class=warm>50.0%</b>", html)

class TrayNameCacheTtl(unittest.TestCase):
    """pid 会复用: 名字缓存不能白头到老, 否则新进程顶着旧进程的名字。"""

    def setUp(self):
        import gpu_tray
        self.tray = gpu_tray
        self.now = [1000.0]
        self.saved = (gpu_tray.pid_to_name, gpu_tray.time)
        gpu_tray.time = type("T", (), {"time": staticmethod(
            lambda: self.now[0])})()

    def tearDown(self):
        self.tray.pid_to_name, self.tray.time = self.saved

    def _app(self, names):
        app = object.__new__(self.tray.TrayApp)
        app._name_cache = {}
        app._name_ts = 0.0
        seq = list(names)

        def fake(pid):
            return seq.pop(0) if len(seq) > 1 else seq[0]

        self.tray.pid_to_name = fake
        return app

    def test_a_recycled_pid_gets_a_fresh_name(self):
        """同一个 pid, 十分钟前是 chrome, 现在是 game —— 面板不能还写 chrome。

        Windows 会回收 pid。名字缓存原来只按 2000 条上限整体清一次,
        托盘开上几小时不散架, 复用 pid 的行就一直顶着上个进程的名字:
        那一行的 GPU% 是新进程的, 名字是旧进程的, 面板当面指鹿为马。
        """
        app = self._app([("chrome.exe", None), ("game.exe", None)])
        self.assertEqual(app._pid_name(1234), "chrome.exe")
        self.now[0] += 30          # 超过 TTL: 必须重查, 不能再报旧名
        self.assertEqual(app._pid_name(1234), "game.exe")

    def test_within_the_ttl_the_name_is_not_refetched(self):
        """TTL 内还要认缓存: 不然每帧每个 pid 一次 OpenProcess。"""
        app = self._app([("chrome.exe", None), ("other.exe", None)])
        self.assertEqual(app._pid_name(1234), "chrome.exe")
        self.now[0] += 1
        self.assertEqual(app._pid_name(1234), "chrome.exe")


class TrayFilterBox(unittest.TestCase):
    """筛选框: 进程名子串 / PID / 大小写不敏感, 空词全显。"""

    def setUp(self):
        import gpu_tray
        self.app = object.__new__(gpu_tray.TrayApp)
        self.app.filter_text = ""

    def test_a_blank_needle_keeps_every_row(self):
        self.assertTrue(self.app._matches_filter("msedge.exe", 100))
        self.assertTrue(self.app._matches_filter("", 0))

    def test_a_name_substring_matches(self):
        self.app._set_filter("edge")
        self.assertTrue(self.app._matches_filter("msedge.exe", 100))
        self.assertFalse(self.app._matches_filter("steam.exe", 200))

    def test_case_and_padding_do_not_matter(self):
        self.app._set_filter("  MSEdge  ")
        self.assertTrue(self.app._matches_filter("msedge.exe", 100))

    def test_the_pid_is_searchable_too(self):
        self.app._set_filter("200")
        self.assertTrue(self.app._matches_filter("steam.exe", 200))
        self.assertFalse(self.app._matches_filter("steam.exe", 201))

    def test_the_setter_survives_a_none(self):
        self.app._set_filter(None)
        self.assertEqual(self.app.filter_text, "")
        self.assertTrue(self.app._matches_filter("x.exe", 1))


class TrayPanelChrome(unittest.TestCase):
    """面板新加的三样: 汇总卡、筛选生效、行内热度色。"""

    def setUp(self):
        import gpu_tray
        self.tray = gpu_tray
        self.app = object.__new__(gpu_tray.TrayApp)
        self.app.sort_state = {"col": "igpu", "desc": True}
        self.app.filter_text = ""
        self.app.lock = threading.Lock()
        self.app._name_cache = {}
        self.app.snapshot = None
        self.rows = []
        self.saved_pid_to_name = gpu_tray.pid_to_name
        gpu_tray.pid_to_name = lambda _pid: None

    def tearDown(self):
        self.tray.pid_to_name = self.saved_pid_to_name

    class _Tree:
        """只记 insert 的 values 和 tags。"""

        def __init__(self, sink):
            self.sink = sink

        def delete(self, *_items):
            self.sink.append(("delete", _items, None))

        def insert(self, _parent, _pos, values=None, tags=None):
            self.sink.append(("insert", values, tags))

        def get_children(self):
            return ()

    class _Label:
        def __init__(self):
            self.calls = []

        def config(self, text=None, fg=None):
            self.calls.append((text, fg))

    def _snap(self, pids, util=None):
        snap = {"util_by_pid": dict(util or {}), "gpu_all_by_pid": {},
                "dgpu_util_by_pid": {}, "shared_by_pid": {},
                "dedicated_by_pid": {}, "igpu_luids": [0], "dgpu_luids": []}
        for pid, (gpu_all, mem_mb) in pids.items():
            snap["gpu_all_by_pid"][pid] = gpu_all
            snap["dedicated_by_pid"][pid] = int(mem_mb * 1024 * 1024)
        return snap

    def _prepare(self, names):
        self.app._pid_name = lambda pid: names[pid]
        self.app._pref_of = lambda _p: False
        self.app._gpu_name = lambda luid: f"gpu{luid}"

    def _inserted(self):
        return [v for kind, v, _tags in self.rows if kind == "insert"]

    def test_summary_cards_take_the_shared_numbers(self):
        cards = {label: self._Label()
                 for label, _t, _c, _tip in gm.panel_summary({})}
        snap = self._snap({100: (50.0, 2.0)}, util={100: 70.0})
        self.app.snapshot = snap
        self._prepare({100: "heavy.exe"})
        self.app._refresh_tree(self._Tree(self.rows), self._Label(), cards,
                               self._Label())
        hot = self.tray._heat_color("hot")
        self.assertEqual(cards["核显占用"].calls, [("70.0%", hot)],
                         "汇总卡必须用 panel_summary 的数, 不能自己再算")
        self.assertEqual(cards["GPU 进程"].calls,
                         [("1", self.tray._heat_color(""))])

    def test_filter_entry_hides_rows_and_the_hint_counts_them(self):
        snap = self._snap({100: (50.0, 2.0), 200: (10.0, 2.0)},
                          util={100: 50.0, 200: 10.0})
        self.app.snapshot = snap
        self._prepare({100: "msedge.exe", 200: "steam.exe"})
        hint = self._Label()
        self.app._set_filter("EDGE")
        self.app._refresh_tree(self._Tree(self.rows), self._Label(), None,
                               hint)
        self.assertEqual([v[0] for v in self._inserted()], ["msedge.exe"])
        self.assertEqual(hint.calls[-1][0],
                         "显示 1/2 行   (按 Esc 关闭窗口)")

    def test_rows_carry_their_heat_colour_tag(self):
        """整行热度跟着"GPU%"列(gpu_all), 不再只看核显%。

        独显吃满、核显闲着的进程(gpu_all 高、核显% 为 0), 以前整行是
        绿的, 却因复合键排在最前, 颜色和顺序自相矛盾; 现在按 gpu_all
        上色, 和它 GPU% 格在 Web 里的上色一致。
        """
        snap = self._snap({100: (70.0, 2.0), 200: (5.0, 2.0)},
                          util={100: 0.0, 200: 5.0})
        snap["dgpu_util_by_pid"] = {100: 70.0}
        self.app.snapshot = snap
        self.app.sort_state = {"col": "gpu", "desc": True}
        self._prepare({100: "hot.exe", 200: "cool.exe"})
        self.app._refresh_tree(self._Tree(self.rows), self._Label())
        self.assertEqual([tags for kind, _v, tags in self.rows
                          if kind == "insert"],
                         [("hot",), ("cool", "rowalt")],
                         "整行按 GPU% 列热度上色, 独显吃满也该是 hot; "
                         "第二行是奇数行, 顺手带上隔行底 tag")
        self.assertEqual([v[0] for v in self._inserted()],
                         ["hot.exe", "cool.exe"])
    def test_hidden_rows_are_counted_in_the_hint(self):
        """表格只放得下 30 行。

        静默截断会让人以为机器上就这些进程在占显卡,
        多出来多少行得说出来。
        """
        pids = range(200, 240)
        snap = self._snap({p: (float(p), 2.0) for p in pids},
                          util={p: float(p) for p in pids})
        self.app.snapshot = snap
        self._prepare({p: f"p{p}.exe" for p in pids})
        hint = self._Label()
        self.app._refresh_tree(self._Tree(self.rows), self._Label(), None,
                               hint)
        self.assertEqual(len(self._inserted()), 30, "表格最多 30 行")
        self.assertIn("显示 40/40 行", hint.calls[-1][0])
        self.assertIn("(还有 10 行未显示)", hint.calls[-1][0])

    def test_the_hint_says_how_many_zero_rows_were_dropped(self):
        """汇总卡报的是真 union 数, 表格只留非噪声行, 差多少要说出来。"""
        snap = self._snap({100: (50.0, 2.0), 300: (0.0, 0.0)},
                          util={100: 50.0, 300: 0.0})
        self.app.snapshot = snap
        self._prepare({100: "heavy.exe", 300: "idle.exe"})
        hint = self._Label()
        self.app._refresh_tree(self._Tree(self.rows), self._Label(), None,
                               hint)
        text = hint.calls[-1][0]
        self.assertIn("显示 1/1 行", text)
        self.assertIn("(已隐藏 1 个 0.0% / 0MiB)", text)

    def test_all_zero_rows_never_reach_the_table(self):
        """0.0% / 0MB / 0MB 的行: Web 面板按同一个判据滤掉。"""
        snap = self._snap({100: (50.0, 2.0), 300: (0.0, 0.0)},
                          util={100: 50.0, 300: 0.0})
        self.app.snapshot = snap
        self._prepare({100: "heavy.exe", 300: "idle.exe"})
        self.app._refresh_tree(self._Tree(self.rows), self._Label())
        self.assertEqual([v[0] for v in self._inserted()],
                         ["heavy.exe"],
                         "全零行进表格只会把该看的行挤下去")


class DetailGpuWhere(unittest.TestCase):
    """详情窗"当前所在": 两侧噪声地板必须对称, 否则面板说噪声、详情窗说独显。"""

    def test_the_dgpu_side_gets_the_same_noise_floor(self):
        """dg=0.08/ig=0.05 老代码也敢讲"独显"。

        核显侧本来就有 ig > 0.1 的地板, 独显侧光比大小: 两个都在噪声
        级别的读数, 会被说成正在独显上跑。而 row_is_noise 判同一组数
        是噪声行, 面板压根不显示这一行 —— 两处当着用户的面打架。
        """
        self.assertEqual(gm.gpu_where_text(0.05, 0.08), "未见 GPU 活动")

    def test_a_busy_dgpu_process_says_dgpu(self):
        self.assertEqual(gm.gpu_where_text(0.0, 70.0), "独显")

    def test_a_busy_igpu_process_says_igpu(self):
        self.assertEqual(gm.gpu_where_text(3.0, 0.05), "核显")

    def test_both_above_the_floor_picks_the_bigger_one(self):
        self.assertEqual(gm.gpu_where_text(2.0, 15.0), "独显")
        self.assertEqual(gm.gpu_where_text(15.0, 2.0), "核显")

    def test_agrees_with_row_is_noise_on_what_counts_as_activity(self):
        """说"未见 GPU 活动"的那一刻, row_is_noise 也必须判这是噪声行。

        地板各写一份的话, 迟早一边 0.1 一边 0.5: 面板留着行,
        详情窗说没活动, 又一处同一台机器两个读数。
        """
        for ig, dg in ((0.05, 0.02), (0.0, 0.09), (0.1 - 1e-9, 0.0)):
            self.assertEqual(gm.gpu_where_text(ig, dg), "未见 GPU 活动")
            self.assertTrue(gm.row_is_noise(max(ig, dg), 0.0, 0.0),
                            f"地板不一致: ig={ig} dg={dg}")
        for ig, dg in ((5.0, 0.0), (0.0, 5.0)):
            self.assertNotEqual(gm.gpu_where_text(ig, dg), "未见 GPU 活动")
            self.assertFalse(gm.row_is_noise(max(ig, dg), 0.0, 0.0))


class TooltipSurrogatePairs(unittest.TestCase):
    u"""szTip 是 TCHAR[128]: 算的是 UTF-16 码元, 不是码点。"""

    def _u16(self, text):
        return len(text.encode("utf-16-le")) // 2

    def _base(self, emoji):
        return ("GPU 监控  核显占用 50.0%\n"
                "模式 省电, 阈值 40%, 自动切回 开\n"
                "独显温度: 61°C\n"
                "核显: " + emoji * 30
                + " Intel(R) UHD Graphics 630")

    def test_a_surrogate_pair_name_still_fits_sztip(self):
        u"""显卡名里进了 emoji / 生偏字, 按码点截会超限。

        那类字符在 UTF-16 下占两个码元, len() 只数出一个:
        按码点截到 127, 实际 utf-16 长度超出去一半,
        szTip 一超限就整条不显示 —— 悬停过去
        什么都没有, 用户还以为监控挂了。
        """
        import gpu_tray

        for sfx in ("", "  [已暂停]"):
            tip = gpu_tray.fit_tip_title(self._base("\U0001F600"), sfx)
            self.assertLessEqual(self._u16(tip), gpu_tray._TIP_MAX,
                                 f"utf-16 超限: {self._u16(tip)}")
            # 不能把占用率/策略两行开掉
            self.assertIn("核显占用 50.0%", tip)
            self.assertIn("模式 省电", tip)

    def test_a_short_tip_is_not_touched(self):
        u"""放得下就一字别动: 无谓截断只会吃信息。"""
        import gpu_tray

        base = ("GPU 监控  核显占用 50.0%\n模式 省电\n"
                "核显: Intel(R) UHD Graphics 630")
        self.assertEqual(gpu_tray.fit_tip_title(base), base)
        self.assertEqual(gpu_tray.fit_tip_title(base, "  [已暂停]"),
                         base + "  [已暂停]")

    def test_a_hard_truncation_never_splits_a_surrogate_pair(self):
        u"""硬截断也得整字符地开: 单留一个孤子代理,
        Windows 端只看得到一个无效字符。"""
        import gpu_tray

        tip = gpu_tray.fit_tip_title("\U0001F600" * 200)
        self.assertLessEqual(self._u16(tip), gpu_tray._TIP_MAX)
        self.assertNotIn("\ud83d", tip[:-1], "剥出了孤子代理")


class TrayWindowChrome(unittest.TestCase):
    """设置窗/详情窗也吃深色: 经典 tk 控件不归 ttk 主题管。"""

    def setUp(self):
        import gpu_tray
        self.tray = gpu_tray

    class _W:
        """假控件: 记下最后一次 configure 的选项合并结果。"""

        def __init__(self, cls, children=()):
            self._cls = cls
            self._children = list(children)
            self.opts = {}

        def winfo_class(self):
            return self._cls

        def winfo_children(self):
            return self._children

        def configure(self, **kw):
            self.opts.update(kw)

    def test_classic_widgets_get_the_panel_palette(self):
        entry = self._W("Entry")
        label = self._W("Label")
        button = self._W("Button")
        root = self._W("Toplevel", [label, entry, button])
        self.tray._darken_tree(root)
        self.assertEqual(root.opts.get("bg"), self.tray._BG)
        self.assertEqual(root.opts.get("fg"), self.tray._FG)
        self.assertEqual(label.opts.get("bg"), self.tray._BG)
        self.assertEqual(label.opts.get("fg"), self.tray._FG)
        self.assertEqual(entry.opts.get("bg"), self.tray._PANEL_BG)
        self.assertEqual(entry.opts.get("insertbackground"), self.tray._FG,
                         "深色底上的光标必须是浅色, 不然击键看不见落点")
        self.assertEqual(button.opts.get("activebackground"),
                         self.tray._BTN_HOVER)

    def test_text_and_menu_get_selection_colours(self):
        text = self._W("Text")
        menu = self._W("Menu")
        self.tray._darken_tree(self._W("Toplevel", [text, menu]))
        self.assertEqual(text.opts.get("selectbackground"),
                         self.tray._SEL_BG)
        self.assertEqual(text.opts.get("selectforeground"), self.tray._FG)
        # Menu 没有 select*, 高亮项走 active*: 同一个色, 同一处生效
        self.assertEqual(menu.opts.get("activebackground"),
                         self.tray._SEL_BG)
        self.assertEqual(menu.opts.get("activeforeground"), self.tray._FG)

    def test_nested_children_are_darkened_too(self):
        deep = self._W("Label")
        mid = self._W("Frame", [deep])
        root = self._W("Toplevel", [mid])
        self.tray._darken_tree(root)
        self.assertEqual(deep.opts.get("bg"), self.tray._BG,
                         "嵌在 Frame 里的 Label 也得刷, 不能只刷一层")

    def test_unknown_classes_only_get_base_colours(self):
        check = self._W("Checkbutton")
        spin = self._W("Spinbox")
        self.tray._darken_tree(self._W("Toplevel", [check, spin]))
        self.assertEqual(spin.opts.get("bg"), self.tray._BG)
        self.assertEqual(check.opts.get("selectcolor"), self.tray._PANEL_BG)
        self.assertNotIn("insertbackground", spin.opts,
                         "不认识的控件不能乱塞选项, 真 tk 会 TclError")


class TrayRightClickSelection(unittest.TestCase):
    """右键"永不迁移"要作用在光标那一行, 不是上次左键选中的那一行。"""

    def setUp(self):
        import gpu_tray
        self.tray = gpu_tray

    class _Tree:
        """够用的假树, 记住选中项; 认定光标下恒为 clicked 行。"""

        def __init__(self, clicked="B", clicked_vals=None, selected=("A",)):
            self.clicked = clicked
            self.clicked_vals = (["payload.exe"] if clicked_vals is None
                                 else clicked_vals)
            self.selected = selected
            self.set_calls = []

        def identify_row(self, _y):
            return self.clicked

        def item(self, _iid, _what=None):
            return self.clicked_vals

        def selection(self):
            return self.selected

        def selection_set(self, item):
            self.set_calls.append(item)
            self.selected = (item,)

    def test_right_click_selects_the_row_under_the_cursor(self):
        tree = self._Tree(clicked="B", selected=("A",))
        self.assertEqual(self.tray.TrayApp._pick_row(tree, 10), "B")
        self.assertEqual(tree.selection(), ("B",),
                         "右键不改选中项, 菜单就会按上次左键的 A 行行事")
        self.assertEqual(tree.set_calls, ["B"])

    def test_right_click_on_blank_space_selects_nothing(self):
        tree = self._Tree(clicked="")
        self.assertIsNone(self.tray.TrayApp._pick_row(tree, 10))
        self.assertEqual(tree.selection(), ("A",),
                         "点在行间空白处不该动选中项")
        self.assertEqual(tree.set_calls, [])

    def test_a_valueless_row_is_skipped(self):
        tree = self._Tree(clicked="Z", clicked_vals=[], selected=("A",))
        self.assertIsNone(self.tray.TrayApp._pick_row(tree, 10))
        self.assertEqual(tree.set_calls, [],
                         "空状态行没有 values, 不该被选中")


class TrayDetailPrefStatus(unittest.TestCase):
    """详情窗现在显示当前 GPU 首选项, "设为独显/撤销"不再盲操作。"""

    def setUp(self):
        import gpu_tray
        self.tray = gpu_tray

    def _app(self, high_perf):
        app = object.__new__(self.tray.TrayApp)
        app._pref_of = lambda _full: high_perf
        return app

    def test_an_existing_exe_reports_its_current_preference(self):
        me = os.path.realpath(__file__)
        self.assertEqual(self._app(True)._pref_status(me),
                         "已设为独显 (重启该程序后生效)")
        self.assertEqual(self._app(False)._pref_status(me),
                         "未设置 (按系统默认/自动)")

    def test_a_missing_path_says_so_without_querying(self):
        probed = []
        app = object.__new__(self.tray.TrayApp)
        app._pref_of = lambda _full: probed.append(1) or True
        for bad in (None, "", "未知 (需要管理员权限)"):
            self.assertEqual(app._pref_status(bad), "未知 (拿不到完整路径)")
        self.assertEqual(probed, [], "拿不到路径就别去查注册表")

    def test_a_fresh_write_makes_the_next_read_hit_the_registry(self):
        """写/清注册表之后下一帧就得是新答案, 不能还按十秒前的缓存说话。"""
        app = object.__new__(self.tray.TrayApp)
        app._pref_cache = {}
        app._pref_ts = 0.0
        # 每个答案对应一次读: 首查 / 写完回读 / 列上那一读 / 清完回读 /
        # 再一读。§54 起写和清都要回读确认, 比原来多两次。
        answers = ["GpuPreference=1;", "GpuPreference=2;", "GpuPreference=2;",
                   "GpuPreference=1;", "GpuPreference=1;"]
        reads = []
        writes = []
        saved = {n: getattr(self.tray, n) for n in
                 ("get_gpu_preference", "set_gpu_preference",
                  "clear_gpu_preference")}

        def fake_get(_full):
            reads.append(1)
            return answers.pop(0)

        self.tray.get_gpu_preference = fake_get
        self.tray.set_gpu_preference = writes.append
        self.tray.clear_gpu_preference = writes.append
        try:
            self.assertFalse(app._pref_of("C:/app/a.exe"))
            self.assertEqual(len(reads), 1, "没改过就该吃缓存, 别每秒查注册表")
            app._pref_apply("C:/app/a.exe")
            self.assertEqual(writes, ["C:/app/a.exe"])
            self.assertTrue(app._pref_of("C:/app/a.exe"),
                            "刚设完独显, 列上不能还写着没设")
            app._pref_apply("C:/app/a.exe", clear=True)
            self.assertEqual(writes, ["C:/app/a.exe"] * 2)
            self.assertFalse(app._pref_of("C:/app/a.exe"),
                             "刚撤销完, 列上也别还写着已设独显")
            self.assertEqual(len(reads), 5,
                             "每次改完该重查注册表, 写完还得自己回读一次")
        finally:
            for name, fn in saved.items():
                setattr(self.tray, name, fn)


    def test_a_write_that_did_not_stick_is_reported_as_failure(self):
        """写完必须回读确认: 写入 API 说不算数, 注册表里真是高性能才算。

        杀软/策略拦截 RegSetValueEx 的上层封装时, 调用可能不报错却什么都没
        落下。老代码写完就弹"已设为独显: 重启后生效", 用户重启程序发现还在
        核显上 —— 比一开始就说失败糟得多。
        """
        app = object.__new__(self.tray.TrayApp)
        app._pref_cache = {}
        app._pref_ts = 0.0
        saved = {n: getattr(self.tray, n) for n in
                 ("get_gpu_preference", "set_gpu_preference",
                  "clear_gpu_preference")}
        writes = []
        self.tray.set_gpu_preference = writes.append
        self.tray.clear_gpu_preference = lambda full: writes.append(full)
        try:
            self.tray.get_gpu_preference = lambda _f: None     # 写是写了, 没落地
            self.assertFalse(app._pref_apply("C:/app/a.exe"),
                             "回读不到高性能就该算失败")
            self.assertEqual(writes, ["C:/app/a.exe"])

            writes.clear()
            self.tray.get_gpu_preference = lambda _f: "GpuPreference=2;"
            self.assertFalse(app._pref_apply("C:/app/a.exe", clear=True),
                             "删了却还在, 也不能算清掉了")
            self.assertEqual(writes, ["C:/app/a.exe"])
        finally:
            for name, fn in saved.items():
                setattr(self.tray, name, fn)

    def test_a_failed_set_reports_failure_without_raising(self):
        u"""写注册表抛 OSError 时不能把异常退到 tk 回调。

        tk 回调里的异常只会往冒号后的 stderr 打一条
        traceback, pythonw/—noconsole 下默认丢掉: 用户看到的就是
        "点完没反应"。
        """
        app = object.__new__(self.tray.TrayApp)
        app._pref_cache = {}
        saved = self.tray.set_gpu_preference

        def boom(_full):
            raise OSError("RegSetValueEx failed")

        self.tray.set_gpu_preference = boom
        try:
            self.assertFalse(app._pref_apply("C:/app/a.exe"))
        finally:
            self.tray.set_gpu_preference = saved
        self.assertEqual(app._pref_cache, {},
                         "没写成就别作废缓存")

    def test_a_clear_with_nothing_there_is_not_a_failure(self):
        """本来就没有独显设置时: 不算失败, 但也不该谎称"已清除"。"""
        app = object.__new__(self.tray.TrayApp)
        app._pref_cache = {}
        app._pref_ts = 0.0
        saved = (self.tray.clear_gpu_preference,
                 self.tray.get_gpu_preference)
        self.tray.clear_gpu_preference = lambda _f: None    # 啥也没有
        self.tray.get_gpu_preference = lambda _f: None
        try:
            self.assertTrue(app._pref_apply("C:/app/a.exe", clear=True),
                            "没东西可清不是失败")
            self.assertEqual(getattr(app, "_pref_err", None), "noop",
                             "得让调用方知道这是空清除, 好改口")
        finally:
            (self.tray.clear_gpu_preference,
             self.tray.get_gpu_preference) = saved

    def test_a_blocked_clear_is_not_blamed_on_a_missing_setting(self):
        """真失败(键打不开/删不掉)不能说成"可能本来就没有"。

        "可能本来就没有独显设置"这句在老代码里是唯一的失败文案: 权限被
        策略挡掉时它也这么说, 于是用户以为一切正常。失败必须自带原因。
        """
        app = object.__new__(self.tray.TrayApp)
        app._pref_cache = {}
        app._pref_ts = 0.0
        saved = (self.tray.clear_gpu_preference,
                 self.tray.get_gpu_preference)
        self.tray.clear_gpu_preference = lambda _f: False   # 真失败
        self.tray.get_gpu_preference = lambda _f: None
        try:
            self.assertFalse(app._pref_apply("C:/app/a.exe", clear=True))
            err = getattr(app, "_pref_err", None)
            self.assertTrue(err and err != "noop",
                            "失败必须留下原因, 拿到的是 %r" % (err,))
            self.assertNotIn("本来就没有", err,
                             "失败不能假扮成'本来就没有': %r" % (err,))
        finally:
            (self.tray.clear_gpu_preference,
             self.tray.get_gpu_preference) = saved

    def test_a_write_that_did_not_stick_names_the_cause(self):
        """写入了却没落地: 原因要点明是回读没过。"""
        app = object.__new__(self.tray.TrayApp)
        app._pref_cache = {}
        app._pref_ts = 0.0
        saved = (self.tray.set_gpu_preference,
                 self.tray.get_gpu_preference)
        self.tray.set_gpu_preference = lambda _f: None
        self.tray.get_gpu_preference = lambda _f: None     # 没落地
        try:
            self.assertFalse(app._pref_apply("C:/app/a.exe"))
            err = getattr(app, "_pref_err", None)
            self.assertTrue(err, "没落地得给个原因")
            self.assertIn("落地", err, "原因要点明是回读没过: %r" % (err,))
        finally:
            self.tray.set_gpu_preference, self.tray.get_gpu_preference = saved

    def test_a_failed_clear_is_not_a_silent_success(self):
        u"""撤销失败(本来就没设置)时不能说“已清除”。"""
        app = object.__new__(self.tray.TrayApp)
        app._pref_cache = {"C:/app/a.exe": True}
        saved = self.tray.clear_gpu_preference
        self.tray.clear_gpu_preference = lambda _full: False
        try:
            self.assertFalse(app._pref_apply("C:/app/a.exe", clear=True))
        finally:
            self.tray.clear_gpu_preference = saved
        self.assertEqual(app._pref_cache, {"C:/app/a.exe": True},
                         "没撤成就别作废缓存, "
                         "否则列上会改口")


class DetailPrefRefresh(unittest.TestCase):
    """详情窗点完按钮, 那一行首选项得跟着换成新答案。"""

    def setUp(self):
        import gpu_tray
        self.tray = gpu_tray

    def test_the_row_follows_the_new_registry_answer(self):
        me = os.path.realpath(__file__)
        state = {"pref": False}      # 打开详情窗那会儿还没设独显
        app = object.__new__(self.tray.TrayApp)
        app._pref_of = lambda _full: state["pref"]
        self.assertEqual(app._pref_status(me),
                         "未设置 (按系统默认/自动)")

        class _Lb:
            def __init__(self):
                self.text = None

            def config(self, text):
                self.text = text

        # 点过"立即设为独显": 注册表已变, _pref_apply 也踢了缓存
        state["pref"] = True
        lb = _Lb()
        app._pref_refresh_label(lb, me)
        self.assertEqual(lb.text, "已设为独显 (重启该程序后生效)",
                         "点了按钮那一行还写着旧状态")

    def test_a_closed_window_does_not_raise(self):
        """用户在回调前关了窗: 刷不了一行不能把异常放到 stderr。"""
        app = object.__new__(self.tray.TrayApp)
        app._pref_of = lambda _full: True

        class _Dead:
            def config(self, text):
                raise RuntimeError("window destroyed")

        app._pref_refresh_label(_Dead(), "C:/app/a.exe")   # 不该抛

    def test_the_buttons_actually_refresh_the_row(self):
        """do_set/do_unset 里必须真调用它, 不然方法写了也没人用。"""
        body = inspect.getsource(self.tray.TrayApp._detail_build)
        self.assertIn("_pref_refresh_label(pref_label, full)", body)
        self.assertIn("pref_label = lb", body)


class DetailWrapWidth(unittest.TestCase):
    u"""详情窗右列的折行宽度: 必须装进右列真能用的宽度。

    §172: 这条守卫原来量的不是"它实际得到的那一列"。520 宽的窗减掉
    padx _DIALOG_PAD_Xx2 之后, 键名列多宽取决于字体: 真窗口的键名
    Label 写着 font=_FONT_UI, 本机实测 132px(右列可用 364); 守卫的
    替身没写 font, 量到的是默认 Tk 字体的 141px(右列可用 355)。
    源码注释和守卫的文档串都拿 141/355 当"真能用的宽度" —— 真窗口
    那份 364 从来没有任何测试碰过, 而"345 留 10px 余量"里的 10 只
    在宽字体那份里成立(真窗口是 19)。现在两份都量: 真窗口直接建出
    来量(键名/字体/窗宽任何一样变了, 量到的就是变之后的), 宽字体
    替身保留作保守方向, 并钉住"替身确实更宽"; 另有一条 ast 守卫
    盯着替身的键名列表不许和源码漂移。
    §175(补 §173 的账): §173 给值 Label 补了左边 6px 间隙, 折行
    能用的宽度比列宽少 6px —— 358 / 349, 余量 13 / 4。这条守卫
    当时的算式没减这 6px(拿列宽当可用宽度), 是个被掩着的 6px 乐
    观: 把 _DETAIL_WRAP_PX 提到 360, 旧算式 360<=364 放行, 而真
    窗口 358 已经装不下。§173 的 DetailKeyValueGap 用减掉 6px 的
    算式盯着同一个预算, 所以 345 的现值两边都过得去; 但两把尺必
    须同一口径, 否则哪天只留一把就会漏。现在两条算式都减
    _CTL_GAP。
    """

    KEYS = ["进程名:", "PID:", "完整路径:", "启动时间:", "当前所在:",
            "GPU 首选项:", "GPU% / 核显% / 独显%:", "专用/共享内存:",
            "注意:"]

    def setUp(self):
        import gpu_tray
        self.tray = gpu_tray

    def _source_keys(self):
        u"""从 _detail_build 源码取出键名列表(含 gone 分支插的那行)。

        替身镜像的键名是手抄的: 源码加了更长的键名而镜像不跟着改,
        替身量到的 col0 就比真窗口窄 —— "保守预算"会悄悄变成乐观
        预算。所以镜像与源码的键名列表必须同源, 这条就是那个提醒。
        (顺序无所谓, 量的只是最宽的那一个; gone 那行源码插在最前,
        这里排在末尾, 不影响 max。)
        """
        import textwrap
        tree = ast.parse(textwrap.dedent(inspect.getsource(
            self.tray.TrayApp._detail_build)))
        keys, gone = [], None
        for node in ast.walk(tree):
            if (isinstance(node, ast.Assign) and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)
                    and node.targets[0].id == "lines"
                    and isinstance(node.value, ast.List)):
                for elt in node.value.elts:
                    if (isinstance(elt, ast.Tuple) and len(elt.elts) == 2
                            and isinstance(elt.elts[0], ast.Constant)
                            and isinstance(elt.elts[0].value, str)):
                        keys.append(elt.elts[0].value)
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "insert"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "lines"
                    and len(node.args) == 2
                    and isinstance(node.args[1], ast.Tuple)
                    and node.args[1].elts
                    and isinstance(node.args[1].elts[0], ast.Constant)
                    and isinstance(node.args[1].elts[0].value, str)):
                gone = node.args[1].elts[0].value
        if gone:
            keys.append(gone)
        return keys

    def test_the_mirror_key_list_follows_the_source(self):
        u"""替身的键名列表必须和 _detail_build 里那一份一致。"""
        self.assertEqual([k + ":" for k in self._source_keys()], self.KEYS,
                         "详情窗的键名列表变了, 这条守卫的替身没跟着变: "
                         "宽字体那份量到的就不是同一批键名了")

    def test_the_wrap_fits_the_column_it_actually_gets(self):
        u"""折行宽度必须装进右列真能用的宽度, 宽字体那份也算一份。

        520 宽窗 - padx _DIALOG_PAD_Xx2 之后: 真窗口的键名 Label 带
        font=_FONT_UI, 本机实测 132px, 右列可用 364; 默认 Tk 字体量
        同一批键名是 141px, 只剩 355。_DETAIL_WRAP_PX=345 值 Label 左边还有 §173 的 6px
        间隙, 折行能用的是 358 / 349。两份都进
        得去(余量 19 / 10), 窄的那份就是留给字体差异的余量 —— 换台
        机器 _FONT_UI 的度量变了, 先报警的是它。写成 380 的话 Tk
        不会替你收进窗内: 无空格的长路径(盘符目录一路没空格的安装
        路径很常见)会整行画到窗户外, 右沿被裁。
        """
        import tkinter as _tk
        root = _tk.Tk()
        try:
            # 按本机真装了的字体解析 _FONT_UI: 没有这一步, 量到的是
            # 规格里的首选字族, 与真窗口未必同一份
            self.tray._rebuild_fonts()
            # 真窗口: 建出来量, 不靠替身
            app = object.__new__(self.tray.TrayApp)
            app._ui_root = root
            app._ui_windows = 0
            app.snapshot = {"util_by_pid": {1: 1.0},
                            "pid_names": {1: "x"}}
            app._pref_status = lambda _full: "x"
            saved = self.tray.pid_to_name
            self.tray.pid_to_name = lambda _pid: ("x", "C:/x.exe")
            try:
                app._detail_build(1, ["x", 1, "1%", "1%", "0%",
                                      "0", "0", "x"])
                for _ in range(4):
                    root.update_idletasks()
                root.update()
                wins = [w for w in root.winfo_children()
                        if isinstance(w, _tk.Toplevel)]
                self.assertTrue(wins, "详情窗没建出来, 量不了")
                win = wins[-1]
                frm = next(
                    c for c in win.winfo_children()
                    if isinstance(c, _tk.Frame) and c.pack_info().get(
                        "padx") == self.tray._DIALOG_PAD_X)
                col0_real = max(
                    c.winfo_reqwidth() for c in frm.winfo_children()
                    if isinstance(c, _tk.Label)
                    and c.grid_info().get("column") == 0)
                width_real = win.winfo_width()
            finally:
                self.tray.pid_to_name = saved
                for w in list(root.winfo_children()):
                    if isinstance(w, _tk.Toplevel):
                        w.destroy()
            # 宽字体替身: 同一批键名, 不写 font=(默认 Tk 字体), 保守方向
            frm2 = _tk.Frame(root)
            frm2.pack(fill="both", padx=self.tray._DIALOG_PAD_X,
                      pady=self.tray._DIALOG_PAD_Y)
            for i, k in enumerate(self.KEYS):
                _tk.Label(frm2, text=k, anchor="ne").grid(
                    row=i, column=0, sticky="ne")
                _tk.Label(frm2, text="x", anchor="w").grid(
                    row=i, column=1, sticky="w")
            frm2.columnconfigure(1, weight=1)
            root.update()
            col0_wide = max(_tk.Label(frm2, text=k).winfo_reqwidth()
                            for k in self.KEYS)
            root.update_idletasks()
            col0_wide = max(_tk.Label(frm2, text=k).winfo_reqwidth()
                            for k in self.KEYS)
        finally:
            root.destroy()
        # 减 _CTL_GAP(§175): 值 Label 自己左边有 §173 补的 6px 间隙,
        # 折行能用的宽度比列宽少 6px —— 拿列宽当可用宽度会 6px 乐观。
        avail_real = (width_real - 2 * self.tray._DIALOG_PAD_X
                      - col0_real - self.tray._CTL_GAP)
        avail_wide = (width_real - 2 * self.tray._DIALOG_PAD_X
                      - col0_wide - self.tray._CTL_GAP)
        self.assertGreater(avail_real, 0, "详情窗右列居然没有宽度")
        self.assertLessEqual(
            self.tray._DETAIL_WRAP_PX, avail_real,
            f"折行宽度 {self.tray._DETAIL_WRAP_PX} 比真窗口右列可用宽度"
            f" {avail_real}(键名列 {col0_real})还大, 长路径会画到窗户外")
        self.assertLessEqual(
            self.tray._DETAIL_WRAP_PX, avail_wide,
            f"折行宽度 {self.tray._DETAIL_WRAP_PX} 比宽字体右列可用宽度"
            f" {avail_wide}(键名列 {col0_wide})还大, 换字体时长路径会画出窗外")
        self.assertGreaterEqual(
            col0_wide, col0_real,
            f"宽字体替身({col0_wide})居然比真窗口({col0_real})还窄: "
            "保守预算名不副实, 它拦不住任何东西")


class DetailKeyValueGap(unittest.TestCase):
    u"""详情窗"键名列 -> 值列"那 6px 横向间隙(§173)。

    改之前 _detail_build 里两个 grid 调用一个 padx 都没写, 而键名列是
    右对齐的(anchor="ne"), 列宽由最宽的键名"GPU% / 核显% / 独显%:"
    撑满 —— 于是每一行键的冒号都正好落在列右缘, 值列左缘就是列右缘:
    八行实测全是 0px, "进程名:" 和 "chrome.exe" 磨在一起。

    为什么是缺陷而不是"紧凑":
    - §162 立的规矩是"同一行相邻控件之间的横向间隙 = _CTL_GAP"。筛选栏
      四项、详情窗底部三个按钮都有守卫盯着, 只有这两个对话框的 grid 列
      从来没被这条规矩覆盖到。
    - 同一个"键 -> 值"关系, 设置窗给出 27~43px(它的键左对齐, 短键后面
      自然空得多), 详情窗给出 0px(键右对齐, 空的部分全落在键左边)——
      用户在两个对话框之间来回时看得见这个差。
    - 外部参照与 §162 同一份: 反编译 AIDA64 Engineer 5.20 的二进制
      DFM 里, 按钮<->按钮横向 gap 6px、标签<->字段 5px, 没有任何一处
      相邻控件是 0px 贴在一起的。

    三层守卫:
    1. 静态: ast 抠 _detail_build 里两个 grid 调用, 钉"padx 只在值列
       上、值是 (_CTL_GAP, 0)"。每个间隙只许一个属主, 键名列那边也写
       一个就叠成 12px(§162 筛选栏同款坑)。
    2. 真渲染: 逐行量"键名列右缘 -> 值列左缘", 并钉键名列没被补丁撑宽、
       窗宽没变。
    3. 漂移: 把 _FONT_UI 换成宽一截的字体重建, 间隙仍须是 _CTL_GAP;
       折行宽度预算还要减掉这 6px, 不然长路径会顶到值列右缘。
    """

    def setUp(self):
        import gpu_tray
        self.tray = gpu_tray

    def _build_detail(self, font=None):
        u"""真建一次详情窗, 返回 (root, win, frm)。

        font 非空时临时换掉 _FONT_UI(宽字体替身), 用来证明间隙不随键名
        宽度漂移。 finally 里连 pid_to_name 一起还原。
        """
        import tkinter as _tk
        root = _tk.Tk()
        saved = (self.tray._FONT_UI, self.tray._FONT_UI_BOLD,
                 self.tray.pid_to_name)
        if font is None:
            self.tray._rebuild_fonts()
        else:
            self.tray._FONT_UI = font
            self.tray._FONT_UI_BOLD = (font[0], font[1], "bold")
        self.tray.pid_to_name = lambda _pid: ("x", "C:/x.exe")
        try:
            app = object.__new__(self.tray.TrayApp)
            app._ui_root = root
            app._ui_windows = 0
            app.snapshot = {"util_by_pid": {1: 1.0},
                            "pid_names": {1: "x"}}
            app._pref_status = lambda _full: "x"
            app._detail_build(1, ["x", 1, "1%", "1%", "0%",
                                  "0", "0", "x"])
            for _ in range(4):
                root.update_idletasks()
            root.update()
            wins = [w for w in root.winfo_children()
                    if isinstance(w, _tk.Toplevel)]
            self.assertTrue(wins, "详情窗没建出来, 后面全是空转")
            win = wins[-1]
            frm = next(c for c in win.winfo_children()
                       if isinstance(c, _tk.Frame)
                       and c.pack_info().get("padx")
                       == self.tray._DIALOG_PAD_X)
        finally:
            (self.tray._FONT_UI, self.tray._FONT_UI_BOLD,
             self.tray.pid_to_name) = saved
        return root, win, frm

    def _grid_calls(self):
        u"""_detail_build 里所有 .grid(...) 调用, 按 column 关键字分组。"""
        import textwrap
        tree = ast.parse(textwrap.dedent(inspect.getsource(
            self.tray.TrayApp._detail_build)))
        out = {}
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "grid"):
                continue
            col = None
            for kw in node.keywords:
                if (kw.arg == "column"
                        and isinstance(kw.value, ast.Constant)):
                    col = kw.value.value
            if col is not None:
                out.setdefault(col, []).append(node)
        return out

    def test_the_gap_has_exactly_one_owner(self):
        u"""padx 必须只长在值列上, 且值是 (_CTL_GAP, 0)。

        "每个间隙只许一个属主"是 §162 立的规矩: 筛选栏当年左右都写
        padx=6, 同一个间隙被叠成 12px。这里反过来钉 —— 键名列那边一个
        padx 都不许有, 值列必须声明自己左边那一份。
        """
        calls = self._grid_calls()
        self.assertEqual(sorted(calls), [0, 1],
                         "详情窗的 grid 列不是 0/1 两个: %s"
                         % sorted(calls))
        self.assertEqual(len(calls[0]), 1, "键名列的 grid 调用不唯一")
        self.assertEqual(len(calls[1]), 1, "值列的 grid 调用不唯一")
        key_kw = {kw.arg for kw in calls[0][0].keywords}
        self.assertNotIn("padx", key_kw,
                         "键名列也声明了 padx: 两边都写这 6px 就叠成 12px"
                         "(§162 筛选栏同款坑)")
        val_kw = {kw.arg: kw.value for kw in calls[1][0].keywords}
        self.assertIn("padx", val_kw,
                      "值列没声明 padx: 键名列右对齐、列宽由最宽的键撑满,"
                      " 没有这 6px 冒号就贴在值上(改前八行实测全是 0)")
        padx = val_kw["padx"]
        self.assertTrue(isinstance(padx, ast.Tuple)
                        and len(padx.elts) == 2,
                        "值列的 padx 不是二元组: %r" % (padx,))
        left, right = padx.elts
        self.assertTrue(isinstance(left, ast.Name)
                        and left.id == "_CTL_GAP",
                        "值列 padx 的左值不是 _CTL_GAP: 横向间隙要跟"
                        " §162 的 _CTL_GAP 同一个数")
        self.assertTrue(isinstance(right, ast.Constant)
                        and right.value == 0,
                        "值列 padx 的右值不是 0: 只许声明左边那一份, "
                        "写右边就贴不上了")

    def _gaps(self, frm):
        kids = frm.winfo_children()
        self.assertEqual(len(kids) % 2, 0, "键/值不是成对的: %d 个" % len(kids))
        out = []
        for i in range(0, len(kids), 2):
            k, v = kids[i], kids[i + 1]
            self.assertEqual(k.grid_info().get("column"), 0,
                             "第 %d 行第一个控件不在键名列" % (i // 2))
            self.assertEqual(v.grid_info().get("column"), 1,
                             "第 %d 行第二个控件不在值列" % (i // 2))
            out.append(v.winfo_x() - (k.winfo_x() + k.winfo_width()))
        return out

    def test_every_row_has_the_same_key_to_value_gap(self):
        u"""真渲染逐行量"键名列右缘 -> 值列左缘", 八行必须全是 _CTL_GAP。

        改前八行全是 0px(最宽的键把键名列撑满, 右对齐的键冒号正好落在
        列右缘)。这条还钉两件防"换个修法"的事: 键名列的实占宽度必须等于
        它的请求宽度(证明 padx 没长到键身上), 窗宽必须还是 520(证明没有
        靠改窗宽去腾出这 6px)。
        """
        root, win, frm = self._build_detail()
        try:
            gaps = self._gaps(frm)
            self.assertTrue(gaps, "一行都没量到")
            self.assertEqual(gaps, [self.tray._CTL_GAP] * len(gaps),
                             "键名列 -> 值列的间隙不是清一色 %dpx: %s"
                             % (self.tray._CTL_GAP, gaps))
            for k in frm.winfo_children():
                if k.grid_info().get("column") != 0:
                    continue
                self.assertEqual(k.winfo_width(), k.winfo_reqwidth(),
                                 "键名列的实占宽度比请求宽度大: padx 长到键"
                                 "身上了, 两边都写会叠成 12px")
            self.assertEqual(win.winfo_width(), 520,
                             "详情窗窗宽被改了: 这 6px 该从间隙里出, "
                             "不该从窗宽里出")
        finally:
            root.destroy()

    def test_the_gap_does_not_drift_with_the_font(self):
        u"""换一套宽一截的字体重建, 间隙仍须是 _CTL_GAP。

        间隙必须来自 padx 这个常量, 不能来自"当前键名列有多宽"这种会随
        字体漂移的量。这条把 _FONT_UI 换成大字号的 Arial 再建一次窗:
        键名列宽一截, 间隙一个像素都不许多。
        """
        root, _win, frm = self._build_detail(font=("Arial", 16))
        try:
            gaps = self._gaps(frm)
            self.assertEqual(gaps, [self.tray._CTL_GAP] * len(gaps),
                             "宽字体下键名列 -> 值列的间隙变了: %s"
                             " (间隙不能随键名宽度漂移)" % gaps)
        finally:
            root.destroy()

    def test_the_wrap_budget_pays_for_the_gap(self):
        u"""折行宽度预算要减掉这 6px, 不然长路径会顶到值列右缘。

        _DETAIL_WRAP_PX 是值 Label 的 wraplength。键名列右边多了 6px
        间隙, 值列可用宽度就少 6px —— DetailWrapWidth 那条算的账是
        "窗宽 - 两侧 _DIALOG_PAD_X - 键名列", 没减这 6px, 长路径会一直
        涨到贴住列右缘。这里把减掉的 6px 补进账里。
        """
        root, win, frm = self._build_detail()
        try:
            col0 = max(c.winfo_width() for c in frm.winfo_children()
                       if c.grid_info().get("column") == 0)
            avail = (win.winfo_width() - 2 * self.tray._DIALOG_PAD_X
                     - col0 - self.tray._CTL_GAP)
            self.assertGreater(avail, 0, "值列居然没有可用宽度")
            self.assertLessEqual(
                self.tray._DETAIL_WRAP_PX, avail,
                "折行宽度 %d 超过了值列扣除 6px 间隙后的可用宽度 %d"
                "(键名列 %d): 长路径会顶到列右缘"
                % (self.tray._DETAIL_WRAP_PX, avail, col0))
        finally:
            root.destroy()


class SettingsListKeyValueGap(unittest.TestCase):
    u"""设置窗两个名单段的"键名列 -> 值列"那 6px 横向间隙(§175)。

    改之前 _settings_build 里这两个 grid 调用一个 padx 都没写, 而键名列是
    左对齐的(sticky="nw"), 列宽由最宽的键名"游戏名单(每行一个)"(实测
    110px)撑满 —— 于是这两行的键名右缘正好落在列右缘, 值列左缘就是列
    右缘: 改前实测两行全是 0px, "游戏名单(每行一个)"与 Text 框磨在
    一起。

    为什么是缺陷而不是"紧凑":
    - §162 立的规矩是"同一行相邻控件之间的横向间隙 = _CTL_GAP"。筛选栏
      四项、详情窗底部三个按钮、详情窗键名列 -> 值列(§173)都有守卫盯着,
      只有设置窗这两行从来没被这条规矩覆盖到。
    - 上面六个输入行看着没磨在一起, 是因为它们的键名短(67~83px), 后面
      自然空 27~43px —— 同一处代码两种结果, 靠的是键名字数巧合, 不是
      设计。哪天键名长一点, 这六行也会磨在一起。
    - 外部参照与 §162 同一份: 反编译 AIDA64 Engineer 5.20 的二进制
      DFM 里, 按钮<->按钮横向 gap 6px、标签<->字段 5px, 没有任何一处
      相邻控件是 0px 贴在一起的。

    三层守卫:
    1. 静态: ast 抠 _settings_build 里所有 grid 调用的 padx 关键字,
       钉"全窗恰好两个 padx, 都长在名单 Text 上, 值是 (_CTL_GAP, 0)"。
       每个间隙只许一个属主: 键名列那边也写一个就叠成 12px(§162 筛选栏
       同款坑)。
    2. 真渲染: 逐行量"键名列右缘 -> 值列左缘", 含 Text 的两行必须正好是
       _CTL_GAP; 六个输入行的间隙必须 >= _CTL_GAP; 顺带钉键名列实占宽度
       没被补丁撑宽、表单内容没超出窗宽。
    3. 漂移: 把 _FONT_UI 换成宽一截的字体重建, 两行间隙仍须是
       _CTL_GAP —— 间隙来自常量, 不来自"当前键名列有多宽"这种会随字体
       漂移的量。

    与 §173 的 DetailKeyValueGap 是同一处毛病、同一把尺: 那边详情窗八行
    0px, 这边设置窗两行 0px, 修法都是"padx 声明在值列自己身上"。
    """

    def setUp(self):
        import gpu_tray
        self.tray = gpu_tray

    def _build(self, font=None):
        u"""真建一次设置窗, 返回 (root, win, frm)。

        font 非空时临时换掉 _FONT_UI(宽字体替身), 用来证明间隙不随键名
        宽度漂移。 config.json 写在临时目录里(addCleanup 收尸), 字体在
        finally 里还原。不调 _apply_fluent_theme(): 它内部会再跑一次
        _rebuild_fonts(), 把替身字体冲掉(§173 的同类 helper 同款取舍)。
        """
        import json as _json
        import tkinter as _tk
        tmp = tempfile.mkdtemp(prefix="gpumig_p175_")
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = os.path.join(tmp, "config.json")
        with io.open(cfg, "w", encoding="utf-8") as fh:
            _json.dump({"threshold_percent": 40,
                        "game_processes": ["game.exe"],
                        "exclude_processes": ["chat.exe"]}, fh)
        root = _tk.Tk()
        saved = self.tray._FONT_UI
        try:
            if font is None:
                self.tray._rebuild_fonts()
            else:
                self.tray._FONT_UI = font
            app = object.__new__(self.tray.TrayApp)
            app._ui_root = root
            app._ui_windows = 0
            app._settings_open = False
            app.config_path = cfg
            app._settings_build()
            for _ in range(6):
                root.update_idletasks()
            root.update()
            wins = [w for w in root.winfo_children()
                    if isinstance(w, _tk.Toplevel)]
            self.assertTrue(wins, "设置窗没建出来, 后面全是空转")
            win = wins[-1]
            frm = next(c for c in win.winfo_children()
                       if isinstance(c, _tk.Frame)
                       and c.pack_info().get("padx")
                       == self.tray._DIALOG_PAD_X)
        finally:
            self.tray._FONT_UI = saved
        return root, win, frm

    def _rows(self, frm):
        u"""表单框里的控件按行分组: {row: [控件...]}, 每行按 column 排序。"""
        rows = {}
        for c in frm.winfo_children():
            info = c.grid_info()
            if not info:
                continue
            rows.setdefault(info.get("row"), []).append(c)
        for r in rows:
            rows[r].sort(key=lambda c: c.grid_info().get("column") or 0)
        return rows

    def _gap(self, a, b):
        u"""b 的左缘减 a 的右缘: 同一行相邻控件的视觉间隙。"""
        return b.winfo_x() - (a.winfo_x() + a.winfo_width())

    def _grid_padx(self, fn):
        u"""fn 源码里所有 .grid(...) 调用的 padx: [(目标名, ast 节点)]。"""
        import textwrap
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
        out = []
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "grid"):
                continue
            target = node.func.value
            name = getattr(target, "id", None) or getattr(target, "attr", "")
            for kw in node.keywords:
                if kw.arg == "padx":
                    out.append((name, kw.value))
        return out

    def test_every_value_column_widget_declares_the_gap(self):
        u"""静态: 值列每一个控件都声明 padx, 值是 (_CTL_GAP, 0)(§178)。

        §175 当时钉的是"恰好两个 padx, 都长在名单 Text 上"。那个契约本身
        就是缺陷的一半: 同一列三种控件(Entry / Text), 只有 Text 声明左边
        那一份 6px, 六个 Entry 不声明 —— 值列于是有两条左缘(默认字体实测
        Entry 110 / Text 116)。本轮把属主从"恰好两个"改成"值列每个控件",
        回退成只给 Text 补就当场红。

        仍钉三件事: padx 的总数(多一个就是有人往键名列上写, 少一个就是
        有控件退回 0px); 属主(只许长在值列控件身上, 每个间隙只许一个
        属主); 取值(左 _CTL_GAP 右 0, 与 §162 筛选栏、§173 详情窗同一把尺)。
        """
        padx = self._grid_padx(self.tray.TrayApp._settings_build)
        # sorted: ast.walk 是广度优先, 闭包 add_entry 里那个 grid 比两个
        # 名单 Text 的 grid 深一层, 出来顺序是 t_games/t_excl/e, 不是源码
        # 顺序。比集合, 别比顺序。
        self.assertEqual(sorted(n for n, _ in padx),
                         ["e", "t_excl", "t_games"],
                         "设置窗 grid 的 padx 不是恰好长在值列三个控件上: "
                         "%s" % [n for n, _ in padx])
        for name, node in padx:
            self.assertTrue(isinstance(node, ast.Tuple)
                            and len(node.elts) == 2,
                            "%s 的 padx 不是二元组: %r" % (name, node))
            left, right = node.elts
            self.assertTrue(isinstance(left, ast.Name)
                            and left.id == "_CTL_GAP",
                            "%s 的 padx 左值不是 _CTL_GAP: 横向间隙要跟 "
                            "§162 的 _CTL_GAP 同一个数" % name)
            self.assertTrue(isinstance(right, ast.Constant)
                            and right.value == 0,
                            "%s 的 padx 右值不是 0: 只许声明左边那一份, "
                            "写右边就贴不上了" % name)

    def test_the_list_rows_measure_the_gap_in_a_real_window(self):
        u"""真渲染: 名单两行的值列左缘 = 键名列宽 + _CTL_GAP。

        改前两行实测 0px(键名列 110px 撑满列宽, 右缘落在列右缘, 值列左缘
        就是列右缘)。这条还钉五件防"换个修法"的事: 含 Text 的行恰好两行;
        键名列左缘贴在表单框左缘、实占宽度不超请求宽度(padx 不许长到键
        身上, 左边那份是孤儿); 全窗最小间隙正好 _CTL_GAP(最宽键名那一行
        列宽余量为 0, 间隙必须正好落在常量上, 写 5 或写 7 都红); 输入行
        间隙 >= _CTL_GAP; 表单内容不超出窗宽、窗宽还是 460(证明没有靠改
        窗宽腾这 6px)。
        """
        import tkinter as _tk
        root, win, frm = self._build()
        try:
            rows = self._rows(frm)
            col0 = max(kids[0].winfo_width() for kids in rows.values()
                       if len(kids) > 1)
            texts, entries, others, gaps = [], 0, [], []
            for r in sorted(rows):
                kids = rows[r]
                if len(kids) < 2:
                    continue
                a, b = kids[0], kids[1]
                gaps.append(self._gap(a, b))
                self.assertEqual(a.winfo_x(), 0,
                                 "第 %d 行键名列左缘 %dpx: 它的左边没有邻居, "
                                 "这一份是孤儿 padx(§162 筛选栏同款坑)"
                                 % (r, a.winfo_x()))
                self.assertEqual(a.winfo_width(), a.winfo_reqwidth(),
                                 "第 %d 行键名列实占宽度比请求宽度大: padx "
                                 "长到键身上了" % r)
                if any(isinstance(c, _tk.Text) for c in kids):
                    texts.append(r)
                    self.assertEqual(
                        b.winfo_x(), col0 + self.tray._CTL_GAP,
                        "第 %d 行值列左缘 %d, 而键名列宽 %d + _CTL_GAP %d "
                        "= %d: 这 6px 没长在值列左边(改前两行实测 0px)"
                        % (r, b.winfo_x(), col0, self.tray._CTL_GAP,
                           col0 + self.tray._CTL_GAP))
                elif all(isinstance(c, _tk.Entry) for c in kids[1:]):
                    entries += 1
                    # §178: 从 ">=" 加强成等式。从前这里只敢问"没磨在一起",
                    # 因为输入行的 6px 是键名短凑出来的; 现在输入行也声明
                    # padx, 左缘必须与两个名单 Text 落在同一条线上。
                    self.assertEqual(
                        b.winfo_x(), col0 + self.tray._CTL_GAP,
                        "第 %d 行输入框左缘 %d, 而键名列宽 %d + _CTL_GAP "
                        "%d = %d: 输入行没声明值列左边那一份(§178 前实测 "
                        "比名单框凸出 6px)"
                        % (r, b.winfo_x(), col0, self.tray._CTL_GAP,
                           col0 + self.tray._CTL_GAP))
                else:
                    others.append(r)
            self.assertEqual(len(texts), 2,
                             "含 Text 的行不是两行: %s" % texts)
            self.assertEqual(entries, 6, "输入行不是六行: %d" % entries)
            self.assertEqual(others, [], "有没预料到的行: %s" % others)
            self.assertEqual(min(gaps), self.tray._CTL_GAP,
                             "全窗最小间隙 %dpx, 不是 _CTL_GAP %d: 最宽键名"
                             "那一行列宽余量为 0, 间隙必须正好落在常量上"
                             % (min(gaps), self.tray._CTL_GAP))
            avail = win.winfo_width() - 2 * self.tray._DIALOG_PAD_X
            self.assertLessEqual(
                frm.winfo_reqwidth(), avail,
                "表单内容宽 %d 超出窗内可用宽度 %d: 这 6px 是从间隙里出的, "
                "不该把内容顶到窗外" % (frm.winfo_reqwidth(), avail))
            self.assertEqual(win.winfo_width(), 460,
                             "设置窗窗宽被改了: %d" % win.winfo_width())
        finally:
            root.destroy()

    def test_the_gap_does_not_drift_with_the_font(self):
        u"""换一套宽一截的字体重建, 补丁仍须正好是 _CTL_GAP。

        左对齐的键名列有个天生属性: 值列左缘 = 键名列宽 + padx, 而视觉
        间隙 = padx + 列宽余量(该行键名比最宽键名窄多少)。大字体下最宽的
        键名会换人: 默认字体下是"游戏名单(每行一个)"110px, 16 号 Arial
        下换成"排除名单(每行一个)"195px, 游戏名单那行的间隙于是从 6 变成
        7 —— 差的 1px 是列宽余量, 不是补丁漂移。所以这条钉分解式: 两个
        名单行的值列左缘必须正好等于「键名列宽 + _CTL_GAP」, 与字体无关;
        写死字面量、或者把间隙寄托在"当前键名列有多宽"上, 这条红。
        """
        import tkinter as _tk
        root, _win, frm = self._build(font=("Arial", 16))
        try:
            rows = self._rows(frm)
            col0 = max(kids[0].winfo_width() for kids in rows.values()
                       if len(kids) > 1)
            hit = 0
            for r in sorted(rows):
                kids = rows[r]
                if len(kids) < 2:
                    continue
                if not any(isinstance(c, _tk.Text) for c in kids):
                    continue
                hit += 1
                self.assertEqual(
                    kids[1].winfo_x(), col0 + self.tray._CTL_GAP,
                    "大字体下第 %d 行值列左缘 %d, 而键名列宽 %d + "
                    "_CTL_GAP %d = %d: 间隙不能随键名宽度漂移"
                    % (r, kids[1].winfo_x(), col0, self.tray._CTL_GAP,
                       col0 + self.tray._CTL_GAP))
                self.assertGreaterEqual(
                    self._gap(kids[0], kids[1]), self.tray._CTL_GAP,
                    "大字体下第 %d 行键名列 -> 值列只差 %dpx"
                    % (r, self._gap(kids[0], kids[1])))
            self.assertEqual(hit, 2, "含 Text 的行不是两行: %d" % hit)
        finally:
            root.destroy()

    def test_no_row_in_the_settings_window_touches(self):
        u"""全窗每一行: 相邻控件的间隙不许小于 _CTL_GAP。

        这条是兜底: 不管行里是 Entry、Text 还是将来新加的控件, 哪一行磨
        在一起当场红, 报出(行号, 左控件类, 右控件类, 间隙)。§173 在详情
        窗立了同一条, 两个对话框从此用同一把尺。
        """
        root, _win, frm = self._build()
        try:
            rows = self._rows(frm)
            touched = []
            for r in sorted(rows):
                kids = rows[r]
                for a, b in zip(kids, kids[1:]):
                    gap = self._gap(a, b)
                    if gap < self.tray._CTL_GAP:
                        touched.append((r, a.winfo_class(),
                                        b.winfo_class(), gap))
            self.assertEqual(touched, [],
                             "有行的相邻控件间隙不足 %dpx: %s"
                             % (self.tray._CTL_GAP, touched))
        finally:
            root.destroy()

    def test_both_dialogs_declare_the_same_gap(self):
        u"""设置窗与详情窗的 grid padx 必须都来自 _CTL_GAP。

        用户在两个对话框之间来回切, "键名列 -> 值列"是同一种东西, 间隙必须
        是同一个数。这条把两个 _build 函数里的每个 grid padx 都抠出来:
        哪边写成字面量 6、哪边多写一个、哪边少写一个, 当场红。
        """
        # §178: 设置窗从 2 个(只两个名单 Text)变成 3 个(加六个输入行共用
        # 的那一个 grid 调用) —— 同一个 grid 调用服务六行, 属主仍是一处。
        cases = (("设置窗", self.tray.TrayApp._settings_build, 3),
                 ("详情窗", self.tray.TrayApp._detail_build, 1))
        for name, fn, want in cases:
            padx = self._grid_padx(fn)
            self.assertEqual(len(padx), want,
                             "%s 的 grid padx 数量是 %d, 应该是 %d: %s"
                             % (name, len(padx), want,
                                [n for n, _ in padx]))
            for target, node in padx:
                self.assertIn("_CTL_GAP", ast.dump(node),
                              "%s %s 的 padx 没来自 _CTL_GAP: %r —— 两个"
                              "对话框的键 -> 值间隙要同一个数, 写成字面量"
                              "就会各自漂移" % (name, target, node))


class SettingsValueColumnHasOneLeftEdge(unittest.TestCase):
    u"""设置窗的"值列"只许有一条左缘(§178)。

    §173/§175 修的是"键名列 -> 值列"那 6px 有没有; 这一条修的是另一件
    事: 值列自己是**一列**还是**两列**。_settings_build 里 column=1 上住着
    三种控件 —— 六个 Entry(闭包 add_entry 里那一个 grid 调用)和两个名单
    Text。§175 只给 Text 补了 padx=(_CTL_GAP, 0), Entry 一个都没补, 于是
    真渲染实测值列左缘有两条: 默认字体下 Entry 110 / Text 116, 宽字体下
    195 / 201 —— 恒定差 6px, 不随字体变(因为差的是 padx 的有无, 不是列宽)。

    为什么是缺陷而不是"紧凑":
    - "值列"在用户的眼里是一个东西: 六个数字格子和两个名单框是同一种
      输入位, 左边没对齐读起来就是表单自己歪了, 而没有人说得清歪在哪。
    - §175 的注释当时写着"上面六个输入行看着没问题是因键名短(67~83px),
      后面自然空 27~43px"—— 那句话描述的是键名字数的巧合。哪天有人把
      "迁移阈值 %"改成"迁移阈值(百分比, 0-100)", 这六行的键名一长, 同样的
      不声明立刻变成 0px 磨在一起(与 §173/§175 同款)。
    - 外部参照(反编译 AIDA64 Engineer 5.20 的二进制 DFM, 全量 1734 例真
      并排兄弟间隙): 横向间隙的结构性数值是 6px(非标签->非标签 62 例),
      而一列多种控件的地方只有一条左缘; AIDA64 没有任何一处同列控件
      互为 6px 错位。

    取值不争论: 6 就是 §162 立的 _CTL_GAP, 与两个名单 Text、筛选栏四项、
    详情窗三个按钮同一把尺。这条守卫只钉"一条左缘", 不重新选数。

    三层守卫:
    1. 静态: ast 抠 _settings_build 里所有 column=1 的 grid 调用, 每一个
       都必须带 padx=(_CTL_GAP, 0)。少一个就是有一类控件退回去。
    2. 真渲染: 值列所有控件的 winfo_x() 去重后必须只剩一个值, 且正好等于
       键名列宽 + _CTL_GAP。
    3. 漂移: 换宽字体重建, 仍只剩一个值(证明对齐来自常量, 不来自"当前
       键名列有多宽")。
    """

    def setUp(self):
        import gpu_tray
        self.tray = gpu_tray

    def _build(self, font=None):
        u"""真建一次设置窗, 返回 (root, win, frm)。"""
        import json as _json
        import tkinter as _tk
        tmp = tempfile.mkdtemp(prefix="gpumig_p178_")
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = os.path.join(tmp, "config.json")
        with io.open(cfg, "w", encoding="utf-8") as fh:
            _json.dump({"threshold_percent": 40,
                        "game_processes": ["game.exe"],
                        "exclude_processes": ["chat.exe"]}, fh)
        root = _tk.Tk()
        saved = self.tray._FONT_UI
        try:
            if font is None:
                self.tray._rebuild_fonts()
            else:
                self.tray._FONT_UI = font
            app = object.__new__(self.tray.TrayApp)
            app._ui_root = root
            app._ui_windows = 0
            app._settings_open = False
            app.config_path = cfg
            app._settings_build()
            for _ in range(6):
                root.update_idletasks()
            root.update()
            wins = [w for w in root.winfo_children()
                    if isinstance(w, _tk.Toplevel)]
            self.assertTrue(wins, "设置窗没建出来, 后面全是空转")
            win = wins[-1]
            frm = next(c for c in win.winfo_children()
                       if isinstance(c, _tk.Frame)
                       and c.pack_info().get("padx")
                       == self.tray._DIALOG_PAD_X)
        finally:
            self.tray._FONT_UI = saved
        return root, win, frm

    def _value_column(self, frm):
        u"""值列控件 [(class, x, width)], 按 column==1 筛。"""
        import tkinter as _tk
        out = []
        for c in frm.winfo_children():
            info = c.grid_info()
            if not info or info.get("column") != 1:
                continue
            out.append((c.winfo_class(), c.winfo_x(), c.winfo_width()))
        return out

    def _key_column_width(self, frm):
        u"""键名列实占宽度: 多控件行里第一个控件的最大宽度。"""
        rows = {}
        for c in frm.winfo_children():
            info = c.grid_info()
            if not info:
                continue
            rows.setdefault(info.get("row"), []).append(c)
        return max(kids[0].winfo_width() for kids in rows.values()
                   if len(kids) > 1)

    def _value_column_grids(self, fn):
        u"""fn 源码里所有 column=1 的 grid 调用: [(目标名, padx 节点或 None)]。"""
        import ast
        import inspect
        import textwrap
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
        out = []
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "grid"):
                continue
            cols = [kw for kw in node.keywords if kw.arg == "column"]
            if not cols:
                continue
            val = cols[0].value
            if not (isinstance(val, ast.Constant) and val.value == 1):
                continue
            padx = [kw for kw in node.keywords if kw.arg == "padx"]
            out.append((getattr(node.func.value, "id", None)
                        or getattr(node.func.value, "attr", ""),
                        padx[0].value if padx else None))
        return out

    def test_every_value_column_grid_declares_the_padx(self):
        u"""静态: column=1 上每一个 grid 调用都带 padx=(_CTL_GAP, 0)。

        少一个就是有一类控件(从前是六个 Entry)不声明, 值列当场裂成两条
        左缘。属主规矩不变: 只许值列自己写, 键名列写就叠成 12px。
        """
        grids = self._value_column_grids(self.tray.TrayApp._settings_build)
        self.assertEqual(sorted(n for n, _ in grids),
                         ["e", "t_excl", "t_games"],
                         "column=1 上的 grid 调用不是预期的三个: %s"
                         % [n for n, _ in grids])
        for name, node in grids:
            self.assertIsNotNone(
                node, "%s 的 grid 没写 padx: 值列又只剩一部分控件声明 "
                      "这一份 6px(§178 前 Entry 全不写)" % name)
            self.assertIn("_CTL_GAP", ast.dump(node),
                          "%s 的 padx 没来自 _CTL_GAP: 写成字面量就会与 "
                          "筛选栏/详情窗各漂各的" % name)

    def test_the_value_column_has_exactly_one_left_edge(self):
        u"""真渲染: 值列左缘去重后只剩一个, 且 = 键名列宽 + _CTL_GAP。"""
        import tkinter as _tk
        root, win, frm = self._build()
        try:
            col = self._value_column(frm)
            self.assertGreaterEqual(len(col), 8,
                                    "值列控件不足 8 个(6 Entry + 2 Text): "
                                    "%s" % [c[0] for c in col])
            xs = sorted(set(x for _, x, _ in col))
            self.assertEqual(len(xs), 1,
                             "值列有 %d 条左缘 %s: %s —— 同列控件互为错位"
                             % (len(xs), xs,
                                ["%s@%d" % (c[0], c[1]) for c in col]))
            key_w = self._key_column_width(frm)
            self.assertEqual(
                xs[0], key_w + self.tray._CTL_GAP,
                "值列唯一左缘 %d, 而键名列宽 %d + _CTL_GAP %d = %d: 这 6px "
                "没落在常量上" % (xs[0], key_w, self.tray._CTL_GAP,
                                 key_w + self.tray._CTL_GAP))
            self.assertEqual(win.winfo_width(), 460,
                             "设置窗窗宽被改了: %d(不许靠改窗宽腾这 6px)"
                             % win.winfo_width())
        finally:
            root.destroy()

    def test_one_left_edge_survives_a_wider_font(self):
        u"""宽字体下仍只剩一条左缘(对齐来自常量, 不来自键名宽度)。"""
        import tkinter as _tk
        root, _win, frm = self._build(font=("Arial", 16))
        try:
            col = self._value_column(frm)
            xs = sorted(set(x for _, x, _ in col))
            self.assertEqual(len(xs), 1,
                             "宽字体下值列有 %d 条左缘 %s: %s"
                             % (len(xs), xs,
                                ["%s@%d" % (c[0], c[1]) for c in col]))
            key_w = self._key_column_width(frm)
            self.assertEqual(xs[0], key_w + self.tray._CTL_GAP,
                             "宽字体下值列左缘 %d != 键名列宽 %d + _CTL_GAP "
                             "%d" % (xs[0], key_w, self.tray._CTL_GAP))
        finally:
            root.destroy()


class TrayIconRedrawGuard(unittest.TestCase):
    """占用数字没变就别重设托盘图标: 每次设都重建(见 _refresh_title 的注释)。

    和标题那道闸同一个理: 空闲时占用率不动, 每秒 self.icon.icon = ... 是白画。
    """

    def _app(self):
        import threading
        import gpu_tray

        class Icon:
            def __init__(self):
                self.title = ""
                self.sets = 0
                self._img = None

            @property
            def icon(self):
                return self._img

            @icon.setter
            def icon(self, img):
                self.sets += 1
                self._img = img

        app = object.__new__(gpu_tray.TrayApp)
        app.lock = threading.Lock()
        app.snapshot = None
        app.paused = False
        app.monitor_dead = False
        app._title_base = ""
        app.icon = Icon()
        return app

    def _snap(self, total):
        return {"util_by_pid": {1: total}, "gpu_all_by_pid": {},
                "dgpu_util_by_pid": {}, "shared_by_pid": {},
                "dedicated_by_pid": {}, "igpu_luids": set(),
                "dgpu_luids": set(), "kind_cache": {},
                "mode": "smart", "threshold": 40, "power_saver_auto": False,
                "on_battery": False}

    def test_the_icon_is_set_once_when_the_number_holds(self):
        import gpu_tray
        app = self._app()
        gpu_tray.TrayApp._on_sample(app, self._snap(30.0))
        first = app.icon.sets
        for _ in range(4):          # 连续几轮同一占用
            gpu_tray.TrayApp._on_sample(app, self._snap(30.0))
        self.assertEqual(app.icon.sets, first,
                         "占用没变就别重设图标, Windows 上每次设都重建托盘图标")

    def test_a_new_number_repaints_the_icon(self):
        import gpu_tray
        app = self._app()
        gpu_tray.TrayApp._on_sample(app, self._snap(20.0))
        before = app.icon.sets
        gpu_tray.TrayApp._on_sample(app, self._snap(77.0))
        self.assertEqual(app.icon.sets, before + 1, "占用变了才该换图标")


class SparklineThreshold(unittest.TestCase):
    """趋势图里的阈值线: 没有它就看不出来什么时候会被判成高占用。"""

    class _Canvas:
        """按调用顺序记下画了什么, 不真的画。"""

        def __init__(self, w=860, h=46):
            self.calls = []
            self._w = w
            self._h = h

        def delete(self, *_a):
            self.calls.append(("clear",))

        def winfo_width(self):
            return self._w

        def winfo_height(self):
            return self._h

        def create_line(self, *a, **kw):
            self.calls.append(("line", a, kw))

        def create_polygon(self, *a, **kw):
            self.calls.append(("poly", a, kw))

        def create_text(self, *a, **kw):
            self.calls.append(("text", a, kw))

    def _app(self, values):
        import gpu_tray
        app = object.__new__(gpu_tray.TrayApp)
        app.history = [(float(i), float(v)) for i, v in enumerate(values)]
        return app

    def test_the_threshold_line_sits_under_the_trend(self):
        canvas = self._Canvas()
        self._app([5, 20, 60, 30])._draw_sparkline(canvas, 40)
        self.assertEqual([c[0] for c in canvas.calls],
                         ["clear", "poly", "line", "line", "text", "text"],
                         "先铺填充再画必须的线; 阈值线在填充上面,"
                         "否则折线翻到阈值上方时那半截被盖掉")
        dashed = [c for c in canvas.calls
                  if c[0] == "line" and c[2].get("dash")]
        self.assertEqual(len(dashed), 1, "阈值线只有一条, 而且是虚线")
        labels = [c[2].get("text", "") for c in canvas.calls
                  if c[0] == "text"]
        self.assertIn("迁移阈值 40%", labels)

    def test_no_threshold_means_no_threshold_line(self):
        canvas = self._Canvas()
        self._app([5, 20, 60, 30])._draw_sparkline(canvas)
        self.assertEqual(len([c for c in canvas.calls if c[0] == "line"]), 1,
                         "没配阈值就只该有折线本身")
        self.assertNotIn("迁移阈值",
                         " ".join(c[2].get("text", "") for c in canvas.calls
                                  if c[0] == "text"))

    def test_a_single_point_only_says_wait(self):
        canvas = self._Canvas()
        self._app([42])._draw_sparkline(canvas, 40)
        # 一个点时仍然只出提示, 但阈值线要画: 空态才是最需要参考基准的
        # 时候(用户想知道"阈值在哪、我离它多远")。参照 btop —— 它数据不足
        # 时同样保留参考线。详见 SparklineThresholdInEmptyState。
        self.assertEqual([c[0] for c in canvas.calls],
                         ["clear", "text", "line", "text"])
        # 提示句仍然在, 只是不再位于最后一次调用(阈值标签排在它后面)
        texts = [c[2].get("text", "") for c in canvas.calls
                 if c[0] == "text"]
        self.assertTrue(any("趋势" in t for t in texts),
                        f"一个点时仍要说明在等数据: {texts}")


class SparklineGeometry(unittest.TestCase):
    """viewBox / CSS 高度必须由 _SPARK_W/_SPARK_H 一处说了算。

    这三个数原来是字面量, 抄在四处: viewBox、填充多边形的右下角、
    阈值线的右端、CSS 的 height。改一次画布大小要同步改四处, 漏一处
    就是"阈值线画在框外"或者"纵向被二次缩放"这种看一眼看不出错的毛病。
    """

    def test_the_svg_uses_the_module_constants(self):
        html = gm.sparkline_html([(0, 10.0), (10, 20.0)], 40)
        self.assertIn(f"viewBox='0 0 {gm._SPARK_W} {gm._SPARK_H}'", html)
        self.assertIn(f"{gm._SPARK_W} {gm._SPARK_H} 0 {gm._SPARK_H}'", html)
        self.assertIn(f"x2={gm._SPARK_W} y2=", html)

    def test_the_css_height_matches_the_viewbox(self):
        """CSS 的 height 和 viewBox 不一致时, 纵向会被二次缩放。"""
        self.assertIn(f"height:{gm._SPARK_H}px",
                      gm._PANEL_STYLE.replace(" ", ""))


class SparklineHtml(unittest.TestCase):
    """Web 面板的内联 SVG 趋势图: 口径必须跟托盘一致。"""

    POINTS = [(float(i * 10), float(v)) for i, v in enumerate([5, 20, 60, 30])]

    def test_before_two_points_it_only_says_wait(self):
        for hist in (None, [], [(0.0, 5.0)]):
            with self.subTest(hist=hist):
                html = gm.sparkline_html(hist, 40)
                self.assertIn("sparkempty", html)
                self.assertNotIn("<svg", html)

    def test_the_threshold_line_and_the_corner_label_are_there(self):
        html = gm.sparkline_html(self.POINTS, 40)
        self.assertIn("<polyline class=line points='", html)
        self.assertIn("<polygon class=fill", html,
                      "先扑底色再画线, 否则折线被填充盖住")
        self.assertIn("<line class=thr", html,
                      "没有阈值线就看不出什么时候会被判成高占用")
        self.assertIn("迁移阈值 40%", html)
        self.assertIn("峰值60.0%", html)
        self.assertIn("当前30.0%", html)
        self.assertIn("white-space:nowrap", gm._PANEL_STYLE,
                      "覆盖层不能换行, 否则面板一窄就折成两行")

    def test_the_threshold_line_is_a_line_the_browser_will_draw(self):
        """y2 少一个空格, 整条阈值线就不存在 —— 而且没人看得出来。

        HTML 解析器对未加引号的属性值只认空白符和 > 作终止, 不认 /:
        y2={thr_y}/> 会被读成 y2="10.7/", SVG 报 Invalid length 把
        整条线丢掉, 浏览器控制台每秒刷一条错(面板每 1000ms 重注入
        一次 innerHTML)。前缀断言("<line class=thr" in html)对此全无
        感觉 —— 标签在, 线不在。所以按 HTML 的规则把属性值当真读出
        来, 再 float() 一遍: 解析不出数字, 就是浏览器画不出来的线。
        """
        html = gm.sparkline_html(self.POINTS, 40)
        line = re.search(r"<line class=thr[^>]*>", html).group(0)
        attrs = dict(re.findall(r"([a-z0-9]+)=([^\s>]+)", line))
        self.assertEqual(attrs["y2"], attrs["y1"],
                         "阈值线是水平线: y2 必须等于 y1")
        for axis in ("x1", "y1", "x2", "y2"):
            float(attrs[axis])

    def test_no_threshold_means_no_threshold_line(self):
        html = gm.sparkline_html(self.POINTS, 0)
        self.assertNotIn("class=thr", html)
        self.assertNotIn("迁移阈值", html)

    def test_the_span_label_counts_seconds_before_one_minute(self):
        """刚启动只有几个点时, 不能写成"近0分钟"。"""
        html = gm.sparkline_html(self.POINTS[:3], 40)
        self.assertIn("近30秒", html)
        self.assertNotIn("近0分钟", html)

    def test_the_span_label_counts_minutes_once_past_one_minute(self):
        pts = [(float(i * 10), float(i % 50)) for i in range(6)]
        html = gm.sparkline_html(pts, 40)
        self.assertIn("近1分钟", html)
        self.assertNotIn("近0分钟", html)

    def test_the_tray_and_the_web_share_the_ymax_and_the_corner(self):
        """两张图各写一份的话, 迟早长成两张脸。"""
        import gpu_tray

        self.assertIs(gpu_tray.spark_ymax, gm.spark_ymax)
        self.assertIs(gpu_tray.spark_corner_text, gm.spark_corner_text)

    def test_the_threshold_line_always_fits_in_the_canvas(self):
        """阈值 90 时, 阈值线不能跑到画布顶外面去。"""
        pts = [(float(i), 5.0) for i in range(20)]
        self.assertGreaterEqual(gm.spark_ymax(pts, 90), 90 * 1.15)
        self.assertGreaterEqual(gm.spark_ymax(pts, 0), 30.0)
        self.assertGreaterEqual(gm.spark_ymax(pts, 0), 5.0)

    def test_the_corner_says_seconds_while_there_are_only_a_few_points(self):
        pts = [(float(i * 10), float(i)) for i in range(3)]
        self.assertEqual(gm.spark_corner_text(pts),
                         "近30秒 峰值2.0%  当前2.0%")
        self.assertNotIn("近0分钟", gm.spark_corner_text(pts))
        self.assertEqual(gm.spark_corner_text(
            [(float(i * 10), 1.0) for i in range(12)]),
            "近2分钟 峰值1.0%  当前1.0%")

    def test_the_span_label_uses_timestamps_when_points_are_sparse(self):
        """点距被拉长时, 时长不能按"点数 x 10 秒"虚报。

        采样卡顿(单轮超过 10 秒)会让点距大于 10 秒: 30 个点只跨 29 秒,
        老算法按 30x10 报"近5分钟" —— 图没变, 标题先撒了谎。
        """
        pts = [(float(i), 5.0) for i in range(30)]
        text = gm.spark_corner_text(pts)
        self.assertIn("近39秒", text)
        self.assertNotIn("近5分钟", text)

    def test_the_span_label_survives_machine_sleep(self):
        """休眠唤醒: 首末两点差一小时就得说一小时, 不能说成 30 分钟。"""
        pts = [(0.0, 5.0), (3600.0, 9.0), (3610.0, 7.0)]
        text = gm.spark_corner_text(pts)
        self.assertIn("近1.0小时", text)
        self.assertIn("峰值9.0%", text)
        self.assertIn("当前7.0%", text)

    def test_the_panel_carries_the_sparkline(self):
        """面板得真的把趋势图发出去, 不只是拥有那段 CSS。"""
        snap = {**ModeDisplay.SNAP, "threshold": 40.0,
                "history": self.POINTS}
        html = gm.panel_html(snap, {})
        self.assertIn("class=spark", html)
        self.assertIn("class=sparkwrap", html)
        self.assertIn("role='img'", html)
        self.assertIn("aria-label='核显占用趋势'", html,
                      "趋势图对读屏用户不可见: svg 要有 role=img + aria-label")

    def test_labels_live_outside_the_stretched_viewbox(self):
        """文字不能画在 SVG 里。

        viewBox 被 width:100% 横向拉伸, 放进去的 <text>
        会被同样拉宽——"迁移阈值 40%" 直接漂成一坨腻。
        所以文字得做成 div 里的覆盖层。
        """
        html = gm.sparkline_html(self.POINTS, 40)
        self.assertNotIn("<text", html)
        self.assertIn("<span class=thr", html)
        self.assertIn("<span class=corner", html)

    def test_the_threshold_line_sits_above_the_fill(self):
        """阈值线要画在填充上面。

        否则折线翻到阈值上方时, 先画的那半截红线
        会被 #1c3a28 的填充整块盖掉, 阈值就时有时无。
        """
        html = gm.sparkline_html(self.POINTS, 40)
        self.assertLess(html.index("class=fill"), html.index("class=thr x1"))

    def test_the_stroke_survives_the_viewbox_being_stretched(self):
        """preserveAspectRatio=none 会把 viewBox 横向拉伸。

        不写 vector-effect 的话, 线宽会跟着变形:
        面板多宽时折线变粗。
        """
        snap = {**ModeDisplay.SNAP, "threshold": 40.0,
                "history": self.POINTS}
        self.assertIn("vector-effect:non-scaling-stroke",
                      gm.panel_html(snap, {}))


class _HeadParser(HTMLParser):
    """收集 <head> 里的结构与 body 开头的事件, 不管树。"""

    def __init__(self):
        HTMLParser.__init__(self, convert_charrefs=True)
        self.metas = []           # [属性对 list, ...] 保序, 不并重复键
        self.html_attrs = None    # <html> 标签的属性对
        self.head_tags = []       # head 区间里的 (标签, 属性对)
        self.bare_head_text = []  # head 里 title/style/script 之外的裸文本
        self.body_events = []     # body 之后的事件 ("start", tag)/("data", 文本)
        self.in_head = False
        self.in_body = False
        self._skip = 0            # title/style/script 的内容不算裸文本

    def handle_starttag(self, tag, attrs):
        if self.html_attrs is None:
            self.html_attrs = attrs
        if self.in_head:
            self.head_tags.append((tag, attrs))
        if tag == "meta":
            self.metas.append(attrs)
        elif tag == "head":
            self.in_head = True
        elif tag in ("title", "style", "script"):
            self._skip += 1
        elif tag == "body":
            self.in_body = True
        elif self.in_body:
            self.body_events.append(("start", tag))

    def handle_endtag(self, tag):
        if tag in ("title", "style", "script") and self._skip:
            self._skip -= 1
        elif tag == "head":
            self.in_head = False
        elif tag == "body":
            self.in_body = False

    def handle_data(self, data):
        if self.in_head and not self._skip:
            self.bare_head_text.append(data)
        if self.in_body:
            self.body_events.append(("data", data))


class WebPanelHeadStructure(unittest.TestCase):
    """面板 <head> 的结构: 三个 meta 一个都不能破, body 开口就是标题。

    §171 的缺陷(全貌见 HANDOFF §171): color-scheme 那条 meta 被插进了
    viewport 字符串中间, 拼出来是一团——

        <meta name='viewport' content='width=device-width,<meta
        name='color-scheme' content='light dark'>initial-scale=1'>

    浏览器按标签解析, 读到的和源码写的完全不是一回事: viewport 的
    content 到 "width=device-width,<meta name=" 就被引号闭合了, 于是
    viewport 从未生效; 真正的 color-scheme meta 从来不存在; 尾巴上
    "initial-scale=1'>" 是 head 里的裸文本, 浏览器把它挪到 body 开头,
    整页被顶下去 21px。而子串断言对这一团全盲——"name='viewport'"
    和 "width=device-width" 两个子串都还在(§147 那条就是这么绿过去的)。
    所以这里用 html.parser 按浏览器的方式解析一遍, 盯结构不盯字符串。
    """

    POINTS = [(float(i), 5.0) for i in range(30)]

    def _variants(self):
        """head 与数据无关, 但每一种快照都得过同一条。

        空历史/有历史/有温度/无阈值/暂停中: 变的都只是 body 里的东西,
        head 这一行是模板里唯一不变的部分。
        """
        base = dict(ModeDisplay.SNAP)
        yield "空快照", base
        yield "有历史", {**base, "history": self.POINTS}
        yield "有温度", {**base, "dgpu_temp": 61}
        yield "无阈值", {k: v for k, v in base.items() if k != "threshold"}
        yield "暂停中", {**base, "paused": True}

    def _parse(self, snap):
        parser = _HeadParser()
        parser.feed(gm.panel_html(snap, {}))
        parser.close()
        return parser

    def test_the_viewport_meta_is_one_intact_tag(self):
        """viewport 的 content 必须原样是 width=device-width,initial-scale=1。

        §171 之前它是 "width=device-width,<meta name=" —— 引号在
        "<meta" 后面就闭合了, initial-scale 整个落在窗外。
        """
        for label, snap in self._variants():
            with self.subTest(快照=label):
                metas = self._parse(snap).metas
                viewport = [a for a in metas
                            if dict(a).get("name") == "viewport"]
                self.assertEqual(len(viewport), 1,
                                 "viewport meta 不是一个: %r" % (metas,))
                content = dict(viewport[0]).get("content")
                self.assertEqual(content, "width=device-width,initial-scale=1",
                                 "viewport content 破了: %r" % (content,))

    def test_the_color_scheme_meta_is_its_own_tag(self):
        """color-scheme 得是独立的 meta, content 带着 light dark。

        §171 之前它被吃进 viewport 的属性值里, 页面上一条都没有。
        """
        for label, snap in self._variants():
            with self.subTest(快照=label):
                metas = self._parse(snap).metas
                scheme = [a for a in metas
                          if dict(a).get("name") == "color-scheme"]
                self.assertEqual(len(scheme), 1,
                                 "color-scheme meta 不是一个: %r" % (metas,))
                content = dict(scheme[0]).get("content")
                self.assertEqual(content, "light dark",
                                 "color-scheme content 破了: %r" % (content,))

    def test_the_head_has_exactly_three_metas(self):
        """charset / viewport / color-scheme, 多一个少一个都是 head 破了。

        §171 之前只有两个: color-scheme 那条并进了 viewport 的标签里。
        """
        for label, snap in self._variants():
            with self.subTest(快照=label):
                names = [dict(a).get("name") for a in self._parse(snap).metas]
                self.assertEqual(names, [None, "viewport", "color-scheme"],
                                 "head 里的 meta 串不对: %r" % (names,))

    def test_no_head_attribute_swallows_a_tag(self):
        """属性值里出现 "<" 说明引号没闭合, 后面的标签被吃成了值的一部分。

        §171 之前 viewport 的 content 就是 "<meta name=" 结尾的。
        """
        for label, snap in self._variants():
            with self.subTest(快照=label):
                for tag, attrs in self._parse(snap).head_tags:
                    for key, value in attrs:
                        self.assertNotIn(
                            "<", value or "",
                            "head 里 %s 的 %s 属性吞了标签: %r"
                            % (tag, key, value))

    def test_the_head_carries_no_stray_text(self):
        """head 里 title/style 之外的裸文本, 浏览器会把它挪到 body 开头。

        §171 的 "initial-scale=1'>" 就是这么漂上去的, 把整页顶低 21px
        (h2 的 top 从 16 变成 37.43)。
        """
        for label, snap in self._variants():
            with self.subTest(快照=label):
                text = "".join(self._parse(snap).bare_head_text)
                self.assertEqual(text.strip(), "",
                                 "head 里有裸文本: %r" % (text,))

    def test_the_body_opens_with_the_title(self):
        """body 开口第一个事件就得是 <h2>, 前面不许有文本或别的标签。

        这一条与上一条是同一个缺陷的两个观测面: 解析器看见裸文本在
        head, 浏览器看见它在 body 开头。
        """
        for label, snap in self._variants():
            with self.subTest(快照=label):
                events = self._parse(snap).body_events
                self.assertTrue(events, "body 里一个事件都没有")
                self.assertEqual(events[0], ("start", "h2"),
                                 "body 开头不是 h2: %r" % (events[:3],))


class PanelHtmlProcessNames(unittest.TestCase):
    """Web 面板要能看出是谁在占显卡, 进程名得先转义再进 HTML。"""

    def test_the_name_column_comes_first(self):
        snap = {**ModeDisplay.SNAP, "gpu_all_by_pid": {100: 50.0},
                "pid_names": {100: "heavy.exe"}}
        html = gm.panel_html(snap, {})
        self.assertIn("<th class=n" + gm._tip("name") + ">进程</th>", html)
        self.assertIn("<td class=n>heavy.exe</td><td class=pid>100</td>",
                      html)

    def test_a_missing_name_falls_back_to_the_pid(self):
        snap = {**ModeDisplay.SNAP, "gpu_all_by_pid": {100: 50.0}}
        html = gm.panel_html(snap, {})
        self.assertIn("<td class=n>pid 100</td>", html)

    def test_a_name_that_looks_like_markup_stays_inert(self):
        snap = {**ModeDisplay.SNAP, "gpu_all_by_pid": {100: 50.0},
                "pid_names": {100: "<b>&edge</b>"}}
        html = gm.panel_html(snap, {})
        self.assertIn("<td class=n>&lt;b&gt;&amp;edge&lt;/b&gt;</td>", html)
        self.assertNotIn("<b>&edge", html,
                         "不转义就等于把用户机器上的进程名当 HTML 渲染")

    def test_adapter_names_are_escaped_too(self):
        """显卡名也不是我们写的, 来自 D3DKMT 查询结果。

        进程名早就转义了, 但 gpuinfo 那一行的核显/独显名字是直接拼的,
        带个 "<" 就会把 </p> 提前关掉。前面几轮只顾着进程名, 漏了这边。
        """
        snap = {**ModeDisplay.SNAP, "dgpu_luids": {"L0"}}
        html = gm.panel_html(snap, {"L0": "<b>&GPU</b>"})
        self.assertIn("&lt;b&gt;&amp;GPU&lt;/b&gt;", html)
        self.assertNotIn("<b>&GPU", html,
                         "显卡名里的尖括号不能当成标签渲染")

    def test_the_summary_cards_and_the_filter_box_are_there(self):
        html = gm.panel_html(ModeDisplay.SNAP, {})
        self.assertIn("<div id=cards class=cards>", html)
        self.assertIn("id=q", html)
        self.assertIn("生效阈值", html)
        self.assertIn("localStorage", html,
                      "刷新页面后筛选词不该丢")

    def test_the_filter_box_is_labelled_for_accessibility(self):
        """筛选框原来只有 placeholder 没有可访问名: 输入后
        placeholder 消失, 读屏/纯键盘用户等于对着一个没标签的
        输入框。补 aria-label。"""
        html = gm.panel_html(ModeDisplay.SNAP, {})
        self.assertIn("aria-label='筛选进程", html,
                      "筛选框要带 aria-label, 不能只靠 placeholder")


class WebPanelPrefColumn(unittest.TestCase):
    """Web 面板也要有"迁移状态"列 —— 托盘面板早就有了。

    托盘那边能看出"这个进程是不是已经被钉在独显上", Web 这边只有七列
    裸数字, 于是浏览器里看到一条 0% 的进程也判断不出它为什么还挂着。
    同一个数据两个界面少一列, 就是 README 里那句"同一套数据的浏览器版"
    对不上的地方。
    """

    def test_the_header_gains_the_column(self):
        html = gm.panel_html(ModeDisplay.SNAP, {})
        for col, label in (("dmem", "专用MiB"), ("smem", "共享MiB"),
                           ("pref", "迁移状态")):
            self.assertIn("<th title='" + gm._HDR_TIPS[col] + "'>"
                          + label + "</th>",
                      html)

    def test_a_pinned_process_is_marked(self):
        snap = {**ModeDisplay.SNAP, "gpu_all_by_pid": {100: 50.0},
                "pid_names": {100: "heavy.exe"}, "pid_prefs": {100: True}}
        html = gm.panel_html(snap, {})
        self.assertIn(f"<td class=pref>{gm.PREF_HIGH_TEXT}</td>", html)

    def test_an_unpinned_process_leaves_the_cell_empty(self):
        snap = {**ModeDisplay.SNAP, "gpu_all_by_pid": {100: 50.0},
                "pid_names": {100: "heavy.exe"}, "pid_prefs": {100: False}}
        self.assertIn("<td class=pref></td>", gm.panel_html(snap, {}))

    def test_a_snapshot_without_prefs_still_renders(self):
        """没带 pid_prefs 的快照(过滤后的老结构)也不能让整页白掉。"""
        snap = {**ModeDisplay.SNAP, "gpu_all_by_pid": {100: 50.0},
                "pid_names": {100: "heavy.exe"}}
        self.assertIn("<td class=pref></td>", gm.panel_html(snap, {}))

    def test_the_idle_row_spans_every_column(self):
        """空态行的 colspan 得跟着列数走, 少一格就跨不满一行。"""
        html = gm.panel_html(ModeDisplay.SNAP, {})
        self.assertIn(f"<td colspan=8>{gm.IDLE_ROW_TEXT}</td>", html)

    def test_the_tray_and_the_web_share_one_string(self):
        """两处各写一遍的话, 迟早一边改词另一边还说着旧话。"""
        import gpu_tray
        self.assertIs(gpu_tray.PREF_HIGH_TEXT, gm.PREF_HIGH_TEXT)


class WebPanelTempLine(unittest.TestCase):
    """Web 面板的"独显温度"行: 有读数就显示 °C, 没有就不凭空冒出来。

    托盘 tooltip 早有这条(见 test_tooltip_shows_dgpu_temp_when_known), 而
    Web 面板 panel_html 里那行 temp_line 却没有专门用例守: 它是面板上唯一
    跟着 dgpu_temp 走的可见文本, 一旦取值来源变了没人会发现面板悄悄多出或
    少了这行。这里把"有读数显示 °C、None 整行不出现"钉死, 并盯住两处格式一致。
    """

    def _html(self, temp):
        return gm.panel_html({**ModeDisplay.SNAP, "dgpu_temp": temp}, {})

    def test_a_real_reading_is_shown(self):
        self.assertIn("独显温度: 61°C", self._html(61))

    def test_no_reading_omits_the_whole_line(self):
        # dgpu_temp=None (NVML 不可用/本轮还没读到) 时不该出现"独显温度"
        self.assertNotIn("独显温度", self._html(None))

    def test_the_web_spells_it_like_the_tray_tooltip(self):
        # 托盘 tooltip 与 Web 面板同一个数必须写成同一串, 别一边℃一边°C
        self.assertIn("独显温度: 61°C", self._html(61))
        self.assertIn("°C", self._html(85))


class SnapshotPrefColumn(LoopHarness):
    """pid_prefs: Web 面板"迁移状态"列的数据来源。"""

    def test_the_snapshot_carries_the_preference_state(self):
        self.prefs[HEAVY] = "GpuPreference=2;"      # 已迁移
        self.prefs[GAME] = "GpuPreference=1;"        # 明改回核显
        self.run_monitor([{100: 80.0, 102: 5.0}], cycles=1)
        self.assertEqual(gm._LAST_SNAPSHOT["pid_prefs"],
                         {100: True, 102: False})

    def test_a_process_without_a_full_path_has_no_entry(self):
        """拿不到完整路径就写不了注册表, 也就没什么首选项可显示。"""
        gm.pid_to_name = {100: ("mystery.exe", None)}.get
        self.run_monitor([{100: 80.0}], cycles=1)
        self.assertEqual(gm._LAST_SNAPSHOT["pid_prefs"], {})
        self.assertEqual(gm._LAST_SNAPSHOT["pid_names"], {100: "mystery.exe"})


class WebPanelResponsive(unittest.TestCase):
    """手机上打开 Web 面板: 不缩放成一页缩略图, 表格能横向滚。"""

    def test_the_panel_declares_a_viewport_for_phones(self):
        """没有 viewport 的话, 手机浏览器按 980px 版面渲染再整体缩小。

        六张卡片加七列表格会被缩成一行蚂蚁字, 趋势图也跟着糊。
        """
        html = gm.panel_html(ModeDisplay.SNAP, {})
        self.assertIn("name='viewport'", html)
        self.assertIn("width=device-width", html)

    def test_the_table_scrolls_instead_of_breaking_the_layout(self):
        html = gm.panel_html(ModeDisplay.SNAP, {})
        self.assertIn("<div class=tw><table>", html)
        self.assertIn("</table></div>", html)
        # 钉属性而不是整条规则(§185): 原来断言的是
        # ".tw{overflow-x:auto}" 整个字符串, §185 给 .tw 补了
        # margin-top(筛选框 -> 表格的区块间隙)之后这条当场红 ——
        # 而它要守的「横向滚动」一个像素都没坏。整串匹配把
        # 「这条规则里还有别的属性吗」也当成了契约。
        self.assertIn("overflow-x:auto",
                      _css_block(gm._PANEL_STYLE, ".tw"),
                      ".tw 不再横向滚动: 窄屏上表格会撑破布局")


class FilterParity(unittest.TestCase):
    u"""托盘筛选与 Web 筛选必须是同一个口径。

    Web 侧匹配 td.n / td.pid 两个单元格; 托盘侧对应名字与 PID。
    整行 textContent 匹配的老写法会把百分比列也算进去 —— 输入 "12"
    会留下独显% 12.3 的行, 还让人以为它真的在跑 12%。托盘那边
    不会, 于是同一个筛选词在两个界面给出两张名单。
    """

    def setUp(self):
        self.app = object.__new__(gpu_tray.TrayApp)
        self.app.filter_text = ""

    def test_a_number_only_needle_catches_the_pid_not_the_percent(self):
        u"""纯数字词只该命中 PID, 不该顺手把 GPU% 列捎上。

        这一条拿"名字里也带这个数字"做对照: 两种命中都合法,
        但要分得清是哪一种。
        """
        self.app._set_filter("200")
        self.assertTrue(self.app._matches_filter("steam.exe", 200))
        self.assertFalse(self.app._matches_filter("v2ray.exe", 100),
                          "名字里没有 200、PID 也不是 200, 不该留下")

    def test_a_pid_needle_is_not_a_substring_of_a_longer_pid(self):
        u"""PID 匹配也是子串, 这一条只是把这个事实讲明白。

        托盘与 Web 都是 indexOf 语义, 谁想改成"整串相等"都得同时
        改两处 —— 这条用例就是那个提醒。
        """
        self.app._set_filter("20")
        self.assertTrue(self.app._matches_filter("steam.exe", 200))

    def test_blank_and_noise_needles_keep_the_whole_table(self):
        u"""空串 / 全空格都等于"不筛选", 不是"筛掉一切"。"""
        for needle in ("", "   ", None):
            self.app._set_filter(needle)
            self.assertTrue(self.app._matches_filter("a.exe", 7))

    def test_the_web_side_reads_the_same_two_cells(self):
        u"""Web 那边也钉一下: 匹配的是 td.n 和 td.pid, 不是整行。"""
        self.assertIn("td.n", gm._PANEL_SCRIPT)
        self.assertIn("td.pid", gm._PANEL_SCRIPT)

class WebPanelFilter(unittest.TestCase):
    """筛选口径必须和托盘面板 _matches_filter 一致: 只认进程名和 PID。"""

    SNAP = {**ModeDisplay.SNAP,
            "gpu_all_by_pid": {100: 50.0, 200: 12.3},
            "util_by_pid": {100: 50.0, 200: 12.3},
            "pid_names": {100: "heavy.exe", 200: "edge.exe"}}

    def test_the_filter_reads_the_name_and_pid_cells(self):
        self.assertIn("td.n", gm._PANEL_SCRIPT)
        self.assertIn("td.pid", gm._PANEL_SCRIPT)

    def test_the_filter_no_longer_matches_whole_rows(self):
        """整行 textContent 匹配会把百分比列也算进去。

        输入 "12" 会把独显% 12.3 的 edge.exe 留下来, 托盘那边却按
        名字/PID 筛, 两边对不上, 还让人以为这些行真的在 12%。
        """
        self.assertNotIn("r.textContent", gm._PANEL_SCRIPT)
        self.assertIn("nc.textContent.toLowerCase().indexOf(v)>=0",
                      gm._PANEL_SCRIPT)
        self.assertIn("id.toLowerCase().indexOf(v)>=0",
                      gm._PANEL_SCRIPT)

    def test_the_idle_row_survives_the_filter(self):
        """空态行不能当进程行筛: 它只有一个 colspan 格子, 没有 class。

        旧代码把 `td.n` 取不到时的兜底外提
        ((r.querySelector('td.n')||{textContent:''})), 于是空态行的
        nm=''、id='': 只要有筛选词, 两处 indexOf 全不中, 整行被
        display:none —— 空闲的机器上打一个字, "空闲"两个字跟着表一起
        消失, 只剩一张白表格, 用户会以为页面坏了。
        """
        self.assertIn("var nc=r.querySelector('td.n');",
                      gm._PANEL_SCRIPT)
        self.assertIn("if(!nc){empty=r;return;}",
                      gm._PANEL_SCRIPT,
                      "没有 td.n 的行是空态行: 不当进程行筛, 交给空态逻辑")

    def test_the_hint_denominator_counts_process_rows_only(self):
        """分母原来数 rows.length, 把空态行也算成 1 个进程。

        空闲时提示"显示 1 / 1 行", 而机器上一个进程都没占 GPU;
        托盘那边报的是"显示 0/0 行" —— 同一台机器两个界面两个读数。
        """
        self.assertIn("n=0,t=0;", gm._PANEL_SCRIPT)
        self.assertIn("t++;", gm._PANEL_SCRIPT)
        self.assertIn("+t+' 行'", gm._PANEL_SCRIPT)
        self.assertNotIn("rows.length+' 行'", gm._PANEL_SCRIPT)

    def test_the_idle_snapshot_renders_one_row_without_a_name_cell(self):
        """锁住服务端那份: 空闲态就是一个 colspan 单元格, 不带 class。"""
        html = gm.panel_html({"util_by_pid": {}, "igpu_luids": []}, {})
        self.assertIn("<tbody id=rows><tr><td colspan=8>", html)
        self.assertNotIn("td class=n", html)


class EmptyRowText(unittest.TestCase):
    """空表那一行的文案: "没有进程" 和 "筛选中没匹配" 是两件事。"""

    def test_a_busy_machine_with_no_match_is_not_reported_as_idle(self):
        """托盘曾把"筛选中没匹配"显示成"（当前无进程占用 GPU）"。

        明明有进程在跑, 只是被筛选词挡住了 —— 用户会先怀疑筛选坏了,
        再怀疑机器莫名其妙空了。
        """
        self.assertEqual(gm.empty_row_text(0), "（当前无进程占用 GPU）")
        self.assertEqual(gm.empty_row_text(5), "没有匹配的进程")

    def test_a_machine_that_has_not_been_sampled_is_not_reported_as_idle(self):
        """一轮都还没采到就不该说"当前无进程占用 GPU"。

        启动头一秒、暂停在首轮之前、监控启动就崩,
        三种情况下都还一份数据都没有。和日报里句
        "未采到核显占用数据"同一个道理: 没测和
        测出来是 0 不是一回事。
        """
        self.assertEqual(gm.empty_row_text(0, sampled=False),
                         gm.STARTING_ROW_TEXT)

    def test_a_dead_monitor_is_not_reported_as_idle(self):
        self.assertEqual(gm.empty_row_text(0, stopped=True),
                         gm.STOPPED_ROW_TEXT)

    def test_a_sampled_snapshot_keeps_saying_idle(self):
        """采过了才能说"没人用": 上面两条不能把

        真正空闲的机器也拿来当披风。
        """
        self.assertEqual(gm.empty_row_text(0), gm.IDLE_ROW_TEXT)
        self.assertEqual(gm.empty_row_text(3), gm.NO_MATCH_ROW_TEXT)

    def test_the_web_panel_always_carries_the_empty_row(self):
        """空态行常驻: 只在服务端没行时才渲染, 筛不中就只剩白表格。

        有真实行时这一行必须带 display:none —— JS 被禁用/报错、打印、
        复制页面时, 服务端送出去的 HTML 不能自己挂着一句
        "当前无进程占用 GPU"跟上面的数据打架。把它放出来是前端的事。
        """
        html = gm.panel_html({"util_by_pid": {100: 50.0},
                              "gpu_all_by_pid": {100: 50.0},
                              "igpu_luids": []}, {})
        self.assertIn("<tr style='display:none'><td colspan=8>"
                      "（当前无进程占用 GPU）</td></tr>",
                      html)
        self.assertIn("td class=n", html, "真实行照常渲染")

    def test_the_idle_row_is_visible_only_when_nothing_is_running(self):
        """真的一个进程都没有时, 空态行不许藏着掖着。"""
        html = gm.panel_html({"util_by_pid": {}, "igpu_luids": []}, {})
        self.assertIn("<tr><td colspan=8>（当前无进程占用 GPU）</td></tr>",
                      html)
        self.assertNotIn("display:none", html)

    def test_before_the_first_sample_the_web_panel_says_so(self):
        """启动头一秒 web 线程已经起来了, 那时快照还是 {}:

        老代码送出的是"当前无进程占用 GPU", 而事实是
        一轮都还没采到 —— 和托盘面板同一句空态文案。
        """
        html = gm.panel_html({}, {})
        self.assertIn(f"<td colspan=8>{gm.STARTING_ROW_TEXT}</td>", html)
        self.assertNotIn(gm.IDLE_ROW_TEXT, html)

    def test_a_sampled_but_idle_snapshot_still_says_idle(self):
        """真的采过了、确实一个进程都没有, 该说空闲。"""
        html = gm.panel_html({"util_by_pid": {}, "gpu_all_by_pid": {},
                              "igpu_luids": []}, {})
        self.assertIn(f"<td colspan=8>{gm.IDLE_ROW_TEXT}</td>", html)


    def test_the_web_script_switches_the_row_on_visible_count(self):
        """显隐判据必须是有没有"看得见的进程行"(n), 不是有没有进程行(t)。

        t>0 只说明有进程在跑; 全被筛选挡下时 n==0, 空态行必须露出来。
        上一版写的是 t, 于是筛不中时整张表一个行都不剩。
        t==0(一个进程行都没有)时这句话不归 JS 管:
        那时候服务端可能还一份都没采到, 它送的是
        "正在采样第一份数据…" —— 拿 t? 写会当场盖掉。
        """
        self.assertIn("if(!nc){empty=r;return;}", gm._PANEL_SCRIPT)
        self.assertIn("empty.style.display=n?'none':''", gm._PANEL_SCRIPT)
        self.assertIn("if(!n&&t)empty.cells[0].textContent="
                     "'没有匹配的进程';", gm._PANEL_SCRIPT)


class WebPanelLiveUpdate(unittest.TestCase):
    """页面自己 reload 会把滚动位置弹回顶部, 得换成局部刷新。"""

    def test_the_page_does_not_reload_itself_every_second(self):
        """meta refresh 每秒整页重载: 滚动位置归零、表格闪一下、

        正在看的行被顶跑。监控面板是拿来看的, 不是拿来回首的。
        """
        html = gm.panel_html(ModeDisplay.SNAP, {})
        self.assertNotIn("http-equiv", html)
        self.assertIn("setInterval", gm._PANEL_SCRIPT)
        self.assertIn("fetch(", gm._PANEL_SCRIPT)

    def test_the_updater_swaps_only_the_parts_that_change(self):
        """只换会变的六块, 输入框和滚动位置原封不动。"""
        for part in ("policy", "gpuinfo", "cards", "spark", "rows", "hint"):
            self.assertIn("'%s'" % part, gm._PANEL_SCRIPT)
        self.assertIn("DOMParser", gm._PANEL_SCRIPT)
        self.assertIn("innerHTML", gm._PANEL_SCRIPT)

    def test_every_part_the_script_swaps_really_exists(self):
        """PARTS 里写错的 id 会静默不更新 —— 得上页面挨个找。"""
        import re

        script = gm._PANEL_SCRIPT
        ids = re.findall(r"PARTS=\[([^\]]*)\]", script)
        self.assertEqual(len(ids), 1, "没找到 PARTS 清单")
        parts = re.findall(r"'([a-z]+)'", ids[0])
        self.assertEqual(parts, ["policy", "gpuinfo", "cards", "spark",
                                 "rows", "counters", "hint", "hidden",
                                 "snapts", "paused", "staleafter"],
                         parts)
        # hidden 只有真滤掉了噪声行才渲染, 所以这里用带噪声行的快照
        snap = {**ModeDisplay.SNAP,
                "gpu_all_by_pid": {100: 50.0, 300: 0.0},
                "util_by_pid": {100: 50.0, 300: 0.0},
                "pid_names": {100: "heavy.exe", 300: "idle.exe"}}
        html = gm.panel_html(snap, {})
        for part in parts:
            self.assertIn("id=%s" % part, html,
                          "PARTS 里的 %s 在页面上没有对应元素" % part)

    def test_a_stalled_monitor_is_not_left_looking_alive(self):
        """fetch 还通着但快照停在旧时刻, 页面也不能装活。

        监控线程静默死亡(异常掀翻循环)时 Web 线程还活着: 每秒 200,
        发回来的都是同一份旧快照。那种"连接正常但数字不动"比断连更隐蔽,
        所以数据时刻要服务端渲染进页面, 前端拿本地时钟比。
        """
        import time

        snap = dict(ModeDisplay.SNAP)
        snap["snap_ts"] = time.time() - 600      # 10 分钟前的数据
        html = gm.panel_html(snap, {})
        self.assertIn("id=snapts", html)
        # 毫秒 epoch: 前端直接用 Date() 格式化, 不再让服务端决定时区
        self.assertIn(str(int(snap["snap_ts"] * 1000)), html)
        # 没有时间戳的快照(刚启动, 还没采过一轮)不该伪造一个 1970
        self.assertIn("<span id=snapts hidden>0</span>",
                      gm.panel_html(ModeDisplay.SNAP, {}))
        script = gm._PANEL_SCRIPT
        # snapts 必须跟着局部刷新换, 不然前端永远拿首屏那一个时刻比
        self.assertIn("'snapts'", script)
        self.assertIn("数据已停更", script)
        self.assertIn("监控进程可能已停止", script)
        # 宽限秒数由页面上的 #staleafter 决定(按采样周期算), 不再写死 25
        self.assertIn("stal||25", script)
        self.assertNotIn("dts>25", script)

    def test_a_browser_without_fetch_falls_back_to_reloading(self):
        """老浏览器没有 fetch, 也不能就此变成一张静态截图。"""
        self.assertIn("location.reload()", gm._PANEL_SCRIPT)
        self.assertIn("typeof fetch!=='function'", gm._PANEL_SCRIPT)

    def test_a_dead_monitor_is_not_left_looking_alive(self):
        """监控进程死掉后, 页面不能永远停在最后一份数据上装活。"""
        import re

        html = gm.panel_html(ModeDisplay.SNAP, {})
        # 状态行默认隐藏: 监控正常时页面上看不出来
        self.assertIn("<p id=conn hidden></p>", html)
        script = gm._PANEL_SCRIPT
        # catch 曾是静默的空函数: 断网/进程退出和"这一轮刚好没变"
        # 在页面上一模一样, 用户盯着不动的一屏以为监控还活着
        self.assertNotIn(".catch(function(){})", script)
        self.assertIn("conn.hidden=false", script)
        self.assertIn("连接已断开", script)
        self.assertIn("监控进程可能已退出", script)
        # 连挂 3 次才提示, 单次网络抖动不打扰人
        self.assertIn("++fails>=3", script)
        # 一恢复就清掉, 不能一直挂在页面上
        self.assertIn("connhide()", script)
        # 非 2xx 也按断连算, 不然 502 页面会被当成正常数据刷进表格
        self.assertIn("r.ok", script)
        # 一次都没刷新成功过时文案不能留个空的数据时刻
        self.assertIn("页面加载时", script)
        # conn 是前端自己的状态, 不进 PARTS: 被 innerHTML 换掉会闪
        ids = re.findall(r"PARTS=\[([^\]]*)\]", script)
        self.assertEqual(len(ids), 1, "没找到 PARTS 清单")
        self.assertNotIn("conn", ids[0])


    def test_a_paused_monitor_is_not_reported_as_dead(self):
        u"""暂停是用户自己选的, 不是监控死掉。"""
        snap = dict(ModeDisplay.SNAP)
        snap["paused"] = True
        html = gm.panel_html(snap, {})
        # 暂停标记总得渲染: 恢复时前端要有字段可比,
        # 否则一直卡在上一个状态上
        self.assertIn("<span id=paused hidden>1</span>", html)
        self.assertIn("<span id=paused hidden>0</span>",
                      gm.panel_html(ModeDisplay.SNAP, {}))
        script = gm._PANEL_SCRIPT
        # 暂停时的文案, 不能和“监控进程可能已停止”混用
        self.assertIn("监控已暂停", script)
        self.assertIn("从托盘菜单或热键恢复", script)
        # 暂停与死掉要分开说, 但暂停也要报数据年龄 —— 见下面三条与
        # PanelScriptJsBehaviour 的行为测试
        # 暂停时也要报数据年龄: 老代码暂停分支只给一句数据停在,
        # 暂停三分钟和三小时在页面上长得一模一样
        self.assertIn("staleshow(dts*1000,'已暂停')", script,
                      "暂停超时后要说出数据停了多久")
        self.assertIn("else if(dts&&Date.now()", script,
                      "未暂停的分支不能被暂停分支吃掉")
        # staleshow 的原因由调用方给, 否则暂停时会说成可能已停止
        self.assertIn("function staleshow(ts,why)", script)
        self.assertIn("why||'监控进程可能已停止'", script,
                      "默认原因要留在未暂停那一侧")
        # 暂停标记必须跟局部刷新一起换
        self.assertIn("'paused'", script)

    def test_the_paused_flag_is_injected_when_the_page_is_served(self):
        u"""暂停状态得在读取那一刻注入, 否则面板永远看不到。"""
        snap = {"util_by_pid": {1: 1.0}, "snap_ts": 1.0}
        # 未暂停: 不引入这个键, 快照原样返回
        self.assertIs(gm.web_snapshot_with_pause(snap), snap)
        self.assertIs(gm.web_snapshot_with_pause(snap, lambda: False), snap)
        # 暂停: 复制份加标记, 不改写原快照
        got = gm.web_snapshot_with_pause(snap, lambda: True)
        self.assertTrue(got.get("paused"))
        self.assertNotIn("paused", snap,
                         "别的读者(监控循环/托盘)価值只能侧写")
        self.assertEqual(got["snap_ts"], 1.0, "其余字段得原样带过去")


class NoiseRowFilter(unittest.TestCase):
    """全零行在看板上不该占位, 而且判据两边共用一份。"""

    SNAP = {**ModeDisplay.SNAP,
            "gpu_all_by_pid": {100: 50.0, 300: 0.0},
            "util_by_pid": {100: 50.0, 300: 0.0},
            "pid_names": {100: "heavy.exe", 300: "idle.exe"}}

    def test_the_web_panel_drops_all_zero_rows(self):
        """--list 里那种 0.0% / 0 / 0 的行, 看板上不该占位。"""
        html = gm.panel_html(self.SNAP, {})
        self.assertIn("<td class=n>heavy.exe</td>", html)
        self.assertNotIn("idle.exe", html)

    def test_the_threshold_is_shared_not_duplicated(self):
        """判据必须只有一个出处, 不然改一处漏一处。"""
        import gpu_tray

        self.assertIs(gpu_tray.row_is_noise, gm.row_is_noise)

    def test_the_hidden_count_is_disclosed_not_left_to_mental_math(self):
        """卡片说 40 个进程, 表格只列 34 行 —— 得说清差在哪。"""
        snap = {**ModeDisplay.SNAP,
                "gpu_all_by_pid": {100: 50.0, 300: 0.0},
                "util_by_pid": {100: 50.0, 300: 0.0},
                "pid_names": {100: "heavy.exe", 300: "idle.exe"}}
        html = gm.panel_html(snap, {})
        self.assertIn("已隐藏 1 个", html)
        # 没有零占用行时不该出现这一行, 免得平白多一句废话
        clean = gm.panel_html(ModeDisplay.SNAP, {})
        self.assertNotIn("已隐藏", clean)

    def test_the_card_count_stays_the_true_union(self):
        """汇总卡还是真 union 数, 不能为了跟表格一致就少报。"""
        snap = {**ModeDisplay.SNAP,
                "gpu_all_by_pid": {100: 50.0, 300: 0.0},
                "util_by_pid": {100: 50.0, 300: 0.0}}
        texts = [t for _l, t, _c, _tip in gm.panel_summary(snap)]
        self.assertEqual(texts[4], "2")
        self.assertEqual(gm.hidden_noise_count(snap), 1)


class TrayStartupFailure(unittest.TestCase):
    """开机自启跑的是 pythonw --tray, 托盘起不来时必须留个动静。

    自启 .lnk 指源码: pystray 没装、Python 升级换了 ABI, import gpu_tray 或
    run_tray 都会炸。老代码没有任何保护, pythonw 又没有控制台, 结果就是
    "双击/开机后什么都没发生" - 用户根本看不出是依赖没了还是程序坏了。
    """

    @staticmethod
    def _run(boom, ensure=False):
        """用桩换掉 gpu_tray 跑一遍 main(), 回收 (弹窗列表, stderr, 桩)。"""
        saved_argv, saved_dir = sys.argv, gm._DIR
        saved = (gm.ensure_singleton, gm.user32, sys.modules.get("gpu_tray"))
        # main() 第一件事是 install_fault_dump(), 而这里把 _DIR 指去了
        # 临时目录: 它会在那里开一个 crash log 并把句柄缓存进全局
        # _FAULT_FH。不收回的话, 句柄一直开着, 临时目录删不掉
        # (WinError 32), 而且 faulthandler 还指着那个即将消失的文件。
        saved_fh = gm._FAULT_FH
        sys.argv = ["gpu_monitor.py", "--ensure" if ensure else "--tray"]
        gm.ensure_singleton = lambda: True
        boxes = []
        gm.user32 = type("U", (), {"MessageBoxW": staticmethod(
            lambda *a: boxes.append(a) or 0)})()
        stub = types.ModuleType("gpu_tray")
        stub.called = False

        def _run_tray(_cfg):
            if boom is not None:
                raise boom
            stub.called = True

        stub.run_tray = _run_tray
        sys.modules["gpu_tray"] = stub
        try:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                gm.main()
        finally:
            sys.argv, gm._DIR = saved_argv, saved_dir
            gm.ensure_singleton, gm.user32 = saved[0], saved[1]
            fh = gm._FAULT_FH
            gm._FAULT_FH = saved_fh
            if fh is not None and fh is not saved_fh:
                try:
                    faulthandler.disable()   # 先停, 免得关文件后还往里写
                except Exception:
                    pass
                try:
                    fh.close()
                except OSError:
                    pass
            if saved[2] is None:
                del sys.modules["gpu_tray"]
            else:
                sys.modules["gpu_tray"] = saved[2]
        return boxes, err.getvalue(), stub

    def test_tray_start_failure_tells_the_user(self):
        """ImportError 必须变成弹窗, 不能静默死亡。"""
        boxes, err, _stub = self._run(
            ImportError("No module named 'pystray'"))
        self.assertEqual(len(boxes), 1)
        text = boxes[0][1]
        self.assertIn("启动失败", text)
        self.assertIn("pystray", text)
        self.assertIn("Traceback", err)   # 控制台下仍能看到完整栈

    def test_tray_start_ok_stays_quiet(self):
        """正常起托盘不该弹任何窗, 也不能把 run_tray 吞掉。"""
        boxes, _err, stub = self._run(None)
        self.assertEqual(boxes, [])
        self.assertTrue(stub.called)

    def test_ensure_start_failure_stays_quiet(self):
        """--ensure 是看门狗: 托盘起不来只能写日志, 不能每 2 分钟弹一次窗。

        §45 给托盘启动加了异常保护, 但 --tray 和 --ensure 共用同一段代码,
        弹窗会跟着看门狗每 2 分钟冒一次 - 那比静默死亡更吵。
        """
        saved_dir = gm._DIR
        with tempfile.TemporaryDirectory() as tmp:
            gm._DIR = tmp
            try:
                boxes, _err, _stub = self._run(
                    ImportError("No module named 'pystray'"), ensure=True)
                logp = os.path.join(tmp, "gpu_monitor.log")
                logged = os.path.isfile(logp) and \
                    open(logp, encoding="utf-8").read()
            finally:
                gm._DIR = saved_dir
        self.assertEqual(boxes, [])           # 看门狗一声不吭
        self.assertIn("托盘启动失败", logged)  # 但日志里必须留证据
        self.assertIn("pystray", logged)


class SnapshotIsNormalizedBeforeItIsPublished(unittest.TestCase):
    u"""监控侧少给几个键, 托盘也必须能画(§195)。

    22:48 的实际日志里, 当前实例出过一次 `KeyError: 'igpu_luids'` ——
    `_refresh_tree` 在拼状态行时裸取 `snap["igpu_luids"]`。只要
    `self.snapshot` 里缺这一个键, 状态行以下的表格与计数全都不画,
    而 `_safe_refresh` 只记一次, 用户看到的就是面板"定住了"。

    监控侧的 hook 字典本来就该带全键(有契约测试钉), 但"该带"不等于
    "一定带": 监控刚启动、热重载读到半份配置、以后有人改 hook 的 dict,
    任何一条都会让托盘永久停在一张空表上。所以归一只放在托盘这边。
    """

    CONTRACT = ("util_by_pid", "gpu_all_by_pid", "dgpu_util_by_pid",
                "shared_by_pid", "dedicated_by_pid", "igpu_luids",
                "dgpu_luids")

    def test_a_snapshot_missing_igpu_luids_is_filled_in(self):
        import gpu_tray as gt
        norm = gt.TrayApp._normalize_snapshot(
            {"util_by_pid": {1: 5.0}, "snap_ts": 0})
        for key in self.CONTRACT:
            self.assertIn(key, norm, u"归一化后仍缺 %s" % key)
        self.assertEqual(norm["igpu_luids"], set())
        self.assertEqual(norm["dgpu_luids"], set())

    def test_an_empty_snapshot_is_filled_not_skipped(self):
        u"""空 dict 是假值, 不许被当成"没有快照"直接放过。"""
        import gpu_tray as gt
        norm = gt.TrayApp._normalize_snapshot({})
        self.assertIsNotNone(norm)
        for key in self.CONTRACT:
            self.assertIn(key, norm, u"空快照归一化后缺 %s" % key)

    def test_none_stays_none(self):
        u"""真没有快照时不许伪造一份 —— "还没采到"与"采到但键不全"是两回事。"""
        import gpu_tray as gt
        self.assertIsNone(gt.TrayApp._normalize_snapshot(None))

    def test_existing_values_are_not_overwritten(self):
        u"""补齐只补缺的, 已有的值一个都不许动。"""
        import gpu_tray as gt
        src = {"igpu_luids": {"luid-a"}, "util_by_pid": {7: 42.5},
               "snap_ts": 1234, "threshold": 55}
        norm = gt.TrayApp._normalize_snapshot(src)
        self.assertEqual(norm["igpu_luids"], {"luid-a"})
        self.assertEqual(norm["util_by_pid"], {7: 42.5})
        self.assertEqual(norm["snap_ts"], 1234)
        self.assertEqual(norm["threshold"], 55)

    def test_the_caller_snapshot_is_not_mutated(self):
        u"""归一化返回副本, 别把调用方那份也改掉。"""
        import gpu_tray as gt
        src = {"util_by_pid": {1: 1.0}}
        before = dict(src)
        gt.TrayApp._normalize_snapshot(src)
        self.assertEqual(src, before)

    def test_a_normalized_stripped_snapshot_still_renders(self):
        u"""真建一次面板: 只给 snap_ts 也必须能画出来, 不许抛。"""
        import threading
        import json as _json
        import tkinter as _tk
        import gpu_tray as gt
        tmp = tempfile.mkdtemp(prefix="gpumig_p195_")
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = os.path.join(tmp, "config.json")
        with io.open(cfg, "w", encoding="utf-8") as fh:
            _json.dump({"threshold_percent": 40}, fh)
        root = _tk.Tk()
        root.withdraw()
        saved = (gt._FONT_UI, gt._UI_FILE, gt.pid_to_name)
        try:
            gt._rebuild_fonts()
            gt._apply_fluent_theme()
            gt.pid_to_name = lambda p: ("proc.exe", "C:/proc.exe")
            app = object.__new__(gt.TrayApp)
            app._ui_root = root
            app._ui_windows = 0
            app.panel_open = False
            app.lock = threading.Lock()
            app._last_render_sig = None
            app.config_path = cfg
            app.sort_state = {"col": "auto", "desc": True}
            app.snapshot = gt.TrayApp._normalize_snapshot({"snap_ts": 0})
            app.filter_text = ""
            app._name_cache = {}
            app._name_ts = 0.0
            app._pref_cache = {}
            app._pref_ts = 0.0
            app.monitor_dead = False
            app.paused = False
            app._refresh_err = None
            gt._UI_FILE = os.path.join(tmp, "panel_ui.json")
            app._panel_build()
            self.assertIsNone(app._refresh_err,
                              u"残缺快照归一化后仍让刷新链抛: %r"
                              % (app._refresh_err,))
        finally:
            gt._FONT_UI, gt._UI_FILE, gt.pid_to_name = saved
            root.destroy()


class TrayRefreshFailure(unittest.TestCase):
    """面板刷新失败: 不能抛给 after 链, 也不能一声不吭, 更不能刷屏。"""

    @staticmethod
    def _app():
        import gpu_tray

        app = object.__new__(gpu_tray.TrayApp)
        app.lock = threading.Lock()
        app.snapshot = {"threshold": 42.0}
        app._refresh_err = None
        return app, gpu_tray

    @staticmethod
    def _boom(*_a):
        raise RuntimeError("树炸了")

    def test_refresh_failure_leaves_a_trace_and_keeps_going(self):
        """_refresh_tree 抛异常: 不向上蔓延, traceback 进 tray_debug.log。"""
        app, gt = self._app()
        logged = []
        real_dbg = gt._dbg
        gt._dbg = lambda msg: logged.append(msg)
        try:
            app._refresh_tree = self._boom
            app._safe_refresh(None, None, None, None, None)   # 不许抛出来
        finally:
            gt._dbg = real_dbg
        self.assertEqual(len(logged), 1)
        self.assertIn("RuntimeError", logged[0])
        self.assertIn("树炸了", logged[0])
        self.assertIn("面板刷新失败", logged[0])

    def test_same_failure_is_logged_only_once(self):
        """同一个错每秒只记一次, 不然 tray_debug.log 被刷成噪音。"""
        app, gt = self._app()
        logged = []
        real_dbg = gt._dbg
        gt._dbg = lambda msg: logged.append(msg)
        try:
            app._refresh_tree = self._boom
            app._safe_refresh(None, None, None, None, None)
            app._safe_refresh(None, None, None, None, None)
            app._safe_refresh(None, None, None, None, None)
        finally:
            gt._dbg = real_dbg
        self.assertEqual(len(logged), 1)
        self.assertIsNotNone(app._refresh_err)

    def test_ok_refresh_says_nothing(self):
        """正常刷新不写日志, 并把上一次的出错标记清掉。"""
        app, gt = self._app()
        logged = []
        real_dbg = gt._dbg
        gt._dbg = lambda msg: logged.append(msg)
        calls = []
        try:
            app._refresh_tree = lambda *a: calls.append("tree")
            app._draw_sparkline = lambda *a: calls.append("spark")
            app._refresh_err = "上一轮的错"
            app._safe_refresh(None, None, None, None, None)
        finally:
            gt._dbg = real_dbg
        self.assertEqual(logged, [])
        self.assertEqual(calls, ["tree", "spark"])
        self.assertIsNone(app._refresh_err)



class SamplingWindow(LoopHarness):
    """采样窗口必须跟采样周期等长, 否则是周期性漏采。"""

    def _windows(self, cycles, **over):
        self.run_monitor([{HEAVY_PID: 10}], cycles=cycles,
                         cfg_overrides=over)
        return list(gm.collect_gpu_sample.windows)

    def test_the_window_matches_the_configured_interval(self):
        """interval=5s 时窗口也得是 5s。

        PDH 读的是"窗口内引擎活跃时长 / 墙上时长"的比例; 窗口只有 1 秒
        而周期是 5 秒, 每个周期中间 4 秒的峰值整段不存在, "持续高占用"
        被系统性低估 —— 把周期调大反而看得更少。
        """
        self.assertEqual(self._windows(3, interval_seconds=5),
                         [5.0, 5.0, 5.0])

    def test_the_window_shrinks_with_the_interval(self):
        self.assertEqual(self._windows(2, interval_seconds=0.5), [0.5, 0.5])

    def test_the_window_is_forwarded_every_cycle_not_only_at_startup(self):
        """热重载改了 interval 后, 下一轮窗口就要跟着变。

        cfg 是循环里的局部量, 窗口却已经在采样函数里写死过一次 ——
        这类"启动时算好就不再问"的写法正是热重载最容易漏的一格。
        """
        path = os.path.join(self._tmp, "config.json")
        write_test_config(path, interval_seconds=2)
        seen = []

        def on_sample(_snap):
            seen.append(gm.collect_gpu_sample.windows[-1])
            if len(seen) < 2:
                LoopHarness.write_and_bump(path, interval_seconds=8)
        self.run_monitor([{HEAVY_PID: 10}], cycles=2, config_path=path,
                         hooks={"on_sample": on_sample})
        self.assertEqual(seen, [0.001, 8.0])


class SampleWindowFloor(unittest.TestCase):
    """窗口换算的兜底: 不猜、不炸、不低于下限。"""

    def test_defaults_to_one_second_when_the_interval_is_unusable(self):
        for bad in (None, "abc", "", object()):
            self.assertEqual(gm._sample_window(bad), 1.0, bad)

    def test_never_drops_below_the_floor(self):
        for tiny in (0, -3, 0.001):
            self.assertEqual(gm._sample_window(tiny), gm._WINDOW_MIN, tiny)

    def test_passes_normal_intervals_through_untouched(self):
        for good in (0.5, 1, 2, 5, 10.0):
            self.assertEqual(gm._sample_window(good), float(good))


class CollectGpuSampleWindow(unittest.TestCase):
    """真 collect_gpu_sample 的窗口: 打桩 PDH, 只放行 time.sleep 记录。"""

    PATH = (r"\GPU Engine(pid_1234_luid_0x00000000_0x000135EF_phys_0_eng_0_"
            r"engtype_3D)\Utilization Percentage")

    def setUp(self):
        self._sleep = gm.time.sleep
        self._pdh = gm.pdh
        self._expand = gm.expand_counter_paths
        self._raw = gm._pdh_read_raw
        self._close = gm.kernel32.CloseHandle
        self.slept = []

        def fake_sleep(seconds):
            self.slept.append(seconds)
        gm.time.sleep = fake_sleep
        gm.pdh = type("P", (), {n: (lambda *a, **kw: 0) for n in
                                ("PdhOpenQueryW", "PdhAddCounterW",
                                 "PdhCollectQueryData", "PdhCloseQuery")})()
        gm.expand_counter_paths = (
            lambda spec: [self.PATH] if "Utilization" in spec else [])
        # 第一读 0s/10s, 第二读 5s/20s => 引擎忙了 5s / 墙上过了 10s = 50%
        reads = iter([(0, 10_000_000), (5_000_000, 20_000_000)])
        gm._pdh_read_raw = lambda h: next(reads)
        gm.kernel32.CloseHandle = lambda h: True

    def tearDown(self):
        gm.time.sleep = self._sleep
        gm.pdh = self._pdh
        gm.expand_counter_paths = self._expand
        gm._pdh_read_raw = self._raw
        gm.kernel32.CloseHandle = self._close

    def test_the_query_sleeps_for_the_requested_window(self):
        """window=5 时内部睡眠就是 5 秒, 不是写死的 1 秒。"""
        usage, _sh, _de, _idx = gm.collect_gpu_sample(window=5)
        self.assertEqual(self.slept, [5.0])
        # 窗口本身没被改坏: (6s-1s)/(20s-10s) = 50%
        self.assertEqual(usage, {(1234, "00000000_000135EF", 0): 50.0})

    def test_the_default_window_is_one_second(self):
        gm.collect_gpu_sample()
        self.assertEqual(self.slept, [1.0])
def _wcag_luminance(hexs):
    """WCAG 相对亮度。

    直接调生产实现的 gm._lum: 测试用的尺和生产用的尺必须是同一把。
    以前这里自己抄了一遍公式 —— 三份抄写今天数值一致, 但谁改了生产
    那份, 这条守卫还在按旧公式发合格证。
    """
    return gm._lum(_hex6_rgb(_hex6(hexs)))


def _hex6_rgb(hexs):
    return tuple(int(hexs[i:i + 2], 16) for i in (1, 3, 5))


def _wcag_contrast(fg, bg):
    return gm._ratio(_hex6_rgb(_hex6(fg)), _hex6_rgb(_hex6(bg)))


def _hex6(color):
    """#abc 这种三位缩写展开成 #aabbcc, 免得亮度函数切不出三段。"""
    if len(color) == 7:
        return color
    return "#" + "".join(c * 2 for c in color[1:])


def _css_block(css, selector):
    m = re.search(re.escape(selector) + r"\{([^}]*)\}", css)
    assert m, selector
    return m.group(1)


class WebPanelLegibility(unittest.TestCase):
    """深色面板上的灰字必须看得见: WCAG AA 小字 4.5:1。

    #hint / #hidden / .sparkempty 从前是 #666a80(3.43:1) 和
    #555566(2.51:1), 在 #14141e 上等于没有 —— 提示行、空态文案这些
    恰恰是用户最需要读懂的两行。字号也从 11px 提到 12px。
    """

    COLORED = ("#hint", "#hidden", ".sparkempty", ".card span",
               ".sparkwrap .thr", ".sparkwrap .corner")
    SIZED = ("#hint", "#hidden", ".sparkempty", ".card span", "#conn",
             ".sparkwrap span", "#gpuinfo")

    def setUp(self):
        self.css = gm._PANEL_STYLE
        self.bg = re.search(r"body\{[^}]*background:(#[0-9a-fA-F]{6})",
                            self.css).group(1)

    def test_every_small_text_rule_clears_aa_on_the_page_background(self):
        for selector in self.COLORED:
            block = _css_block(self.css, selector)
            color = re.search(r"color:(#[0-9a-fA-F]{6})", block)
            self.assertIsNotNone(color, "%s 没写颜色" % selector)
            ratio = _wcag_contrast(color.group(1), self.bg)
            self.assertGreaterEqual(
                ratio, 4.5,
                "%s 的 %s 在 %s 上只有 %.2f:1, 小字读不出来"
                % (selector, color.group(1), self.bg, ratio))

    def test_small_text_is_at_least_twelve_pixels(self):
        """11px 的灰字叠在 3.4:1 的对比度上, 是双重难读。"""
        for selector in self.SIZED:
            block = _css_block(self.css, selector)
            size = re.search(r"font-size:(\d+)px", block)
            self.assertIsNotNone(size, "%s 没有字号" % selector)
            self.assertGreaterEqual(int(size.group(1)), 12, selector)

    # 这些规则只可能落在 tbody tr:hover 那一行里(thead 不悬停, 卡片和
    # spark 角标在表格外面), 所以"悬停底"这一档对它们是真实路径。
    # 悬停档一并纳入页面底色那一轮, 免得两份名单走散
    HOVERED = ("td.pref,th.pref", ".hot", ".warm", ".cool")
    COLORED = COLORED + HOVERED

    def test_table_colours_clear_aa_on_the_hover_background(self):
        """悬停行换了底, 同一段颜色得在另一个底上也读得出来。

        只按页面底色查是不够的: `tbody tr:hover` 把行底换成 #23233a, 而
        同一段颜色在两个底上的对比度不是一回事。"迁移状态"那一列
        (`td.pref,th.pref`) 以前压根不在这份名单里, 实际是 #8b8ba0 ——
        页面上 5.48:1, 悬停底上只剩 4.59:1, 贴着 AA 线。用户读表时鼠标
        正掠过那一行, 这一档不是边缘情况。现在它复用表头的 #9a9ab0。

        阈值放到 5.0 而不是 4.5: AA 线是及格线, 4.59 那种"压线过"改一个
        色值就掉下去, 而这里没有任何机制会提醒。留半格余量当护栏。
        """
        hover = re.search(r"tbody tr:hover\{background:(#[0-9a-fA-F]{3,6})",
                          self.css)
        self.assertIsNotNone(hover, "tbody tr:hover 没写 background")
        hover = _hex6(hover.group(1))
        body_color = _hex6(re.search(
            r"body\{[^}]*color:(#[0-9a-fA-F]{3,6})", self.css).group(1))
        for selector in self.HOVERED:
            color = re.search(r"color:(#[0-9a-fA-F]{3,6})",
                              _css_block(self.css, selector))
            self.assertIsNotNone(color, "%s 没写 color" % selector)
            ratio = _wcag_contrast(_hex6(color.group(1)), hover)
            self.assertGreaterEqual(
                ratio, 5.0, "%s 的 %s 在悬停底 %s 上只有 %.2f:1, "
                "鼠标掠过那一行时读不出来"
                % (selector, color.group(1), hover, ratio))
        self.assertGreaterEqual(
            _wcag_contrast(body_color, hover), 5.0,
            "表格正文色在悬停底 %s 上只有 %.2f:1" % (hover, _wcag_contrast(
                body_color, hover)))

    def test_the_pref_column_reuses_the_header_grey(self):
        """"迁移状态"那一列和表头同一个灰: 不新增色值, 也走得开。

        §88 定过"不引入新色值"的调子。这里直接复用 th 已经在用的
        #9a9ab0, 而不是再造一个介于 #8b8ba0 和 #ddd 之间的灰 ——  palette
        里每多一个近邻灰, 下次调亮度就多一处要同步的地方。
        """
        pref = re.search(r"color:(#[0-9a-fA-F]{6})",
                        _css_block(self.css, "td.pref,th.pref")).group(1)
        head = re.search(r"color:(#[0-9a-fA-F]{6})",
                         _css_block(self.css, "th")).group(1)
        self.assertEqual(pref, head,
                         "迁移状态列请复用表头那个灰, 别新造近邻色值")

    def test_numbers_use_tabular_figures_so_they_stop_jittering(self):
        """每秒刷新的数字列若用比例数字, 宽度抖动会让整表左右晃。"""
        for selector in ("table", ".card b"):
            self.assertIn("tabular-nums", _css_block(self.css, selector),
                          "%s 的数字会随位数抖动" % selector)

    def test_every_declared_color_in_the_stylesheet_clears_aa(self):
        r"""全量扫两套主题的 color: 声明, 不靠逐个选择器点名。

        Windows 11 风格是浅色基线 + prefers-color-scheme 深色块, 所以这里把
        样式表从 @media 处一拆两半: 浅色声明必须在浅色页面/卡片底上过线,
        深色声明必须在深色页面/卡片底上过线。原先只有一套暗色 palette, 这条
        用例把所有声明都按暗色底扫 —— 现在两套主题各自裁判。谁再加一档灰
        或改一个色值, 只要在**自己那套主题**的底上低于 4.5:1, 这条就红,
        并报出色值和实测比值。

        (?<![\w-]) 是别把 border-color / background-color 这种属性名后半截
        也抓进来。
        """
        split = self.css.find("@media (prefers-color-scheme:dark)")
        self.assertGreater(split, 0, "深色档的 @media 块没了")
        light_css, dark_css = self.css[:split], self.css[split:]
        # (该主题的 CSS, 该主题的桌面底+卡片底)
        surfaces = ((light_css, (self.bg, "#ffffff")),
                    (dark_css, ("#202020", "#2d2d2d")))
        bad = []
        for css, bgs in surfaces:
            colors = re.findall(r"(?<![\w-])color:(#[0-9a-fA-F]{3,6})", css)
            self.assertGreater(len(colors), 5, "扫到的色值少得不像一个主题")
            for color in sorted(set(colors)):
                hexs = (color if len(color) == 7
                        else "#" + "".join(c * 2 for c in color[1:]))
                for bg in bgs:
                    ratio = _wcag_contrast(hexs, bg)
                    if ratio < 4.5:
                        bad.append((hexs, bg, round(ratio, 2)))
        self.assertEqual(bad, [],
                         "这些文字色在自家主题的底上不达 AA: %s" % bad)


class WebPanelFilterToTableGap(unittest.TestCase):
    u"""Web 面板筛选框与表格之间必须有区块间隙, 且与托盘同数(§185)。

    改之前真浏览器实测(Chrome 开 panel_html 的输出量的):

    | 相邻对 | Web | 托盘 |
    |---|---|---|
    | 趋势图 -> 筛选框 | 10 | — |
    | **筛选框 -> 表格** | **0** | **16** |
    | 表格 -> 提示行 | 8 | — |

    `.tw` 那条规则原来只有 `overflow-x:auto`, 一个 margin 都没有; 而
    `#q` 是 `inline-block`、自己也不带 margin —— 于是筛选框底边与表头
    顶边**贴在一起**, 输入框直接磨在表头上。托盘同一处是 `_BLOCK_GAP`
    (16), 两个面在同一件事上差了一整个区块间隙。

    为什么是缺陷而不是"紧凑":
    - §177 已经把规矩立好了: 区块间隙 = 行距的一半 = 16, 且不许小于
      同一渲染里的视觉行间隙。Web 表格的行盒是 padding 8*2 +
      line-height 15 + border 1 = 32, 视觉行间隙 16px —— 这一处 0px
      连自己的行间隙都赢不过, 与托盘改前的 4/16 是同一类毛病, 更极端。
    - §173/§175/§178 修的都是"相邻控件 0px 磨在一起", 那三轮全在托盘侧;
      Web 侧同一类毛病从来没被扫过。这是第一次。
    - 外部参照同 §162/§174: 反编译 AIDA64 Engineer 5.20 的二进制 DFM 里
      没有一处间距交给默认值, 也没有一处相邻控件 0px 贴在一起。

    属主: `.tw` 声明自己的 margin-top, 不在 `#q` 那边写 margin-bottom。
    每个间隙只许一个属主(§162), 两边都写会叠成 32px。实测两方案都不
    折叠(`#q` 是 inline-block, 不参与相邻块级 margin 折叠), 所以选属主
    看的是语义: 这是"表格区块"的上边距, 不是"输入框"的下边距。

    与仓库既有取舍一致: 不引入浏览器依赖(全套单测只用静态 CSS 解析 +
    真 Tk)。真浏览器那一步是本轮的探针证据, 记在 HANDOFF §185 里;
    这里钉的是「CSS 声明的形状」与「跨面同数」这两件可离线验的事。
    """

    def test_the_table_block_declares_its_own_top_margin(self):
        u""".tw 必须明写 margin-top, 不许落在默认值(0)上。"""
        block = _css_block(gm._PANEL_STYLE, ".tw")
        self.assertIn("overflow-x:auto", block,
                      ".tw 的横向滚动没了: 窄屏上表格会把布局撑破")
        m = re.search(r"margin:(\d+)px 0 0", block)
        self.assertIsNotNone(
            m, ".tw 没有 margin-top: 筛选框底边与表头顶边贴在一起"
               "(实测 0px), 而托盘同一处是 _BLOCK_GAP")
        self.assertGreater(int(m.group(1)), 0,
                           ".tw 的 margin-top 是 0: 等于没写")

    def test_the_gap_matches_the_tray_block_gap(self):
        u"""跨面同数: Web 的 .tw margin-top == 托盘 _BLOCK_GAP。"""
        import gpu_tray as gt
        block = _css_block(gm._PANEL_STYLE, ".tw")
        m = re.search(r"margin:(\d+)px 0 0", block)
        self.assertIsNotNone(m, ".tw 的 margin-top 不见了")
        self.assertEqual(
            int(m.group(1)), gt._BLOCK_GAP,
            "托盘 %dpx / Web %spx: 同一个「筛选栏 -> 表格」两种间距"
            % (gt._BLOCK_GAP, m.group(1)))

    def test_the_gap_beats_the_web_row_gap(self):
        u"""区块间隙必须赢过 Web 表格自己的视觉行间隙(§177 的规矩)。

        行间隙不拿写死的数: 从 th,td 的 padding 现算(padding_y * 2),
        与托盘那边「_ROW_H - linespace」是同一个口径的两面。
        """
        import gpu_tray as gt
        row = _css_block(gm._PANEL_STYLE, "th,td")
        pad = re.search(r"padding:(\d+)px", row)
        self.assertIsNotNone(pad, "th,td 的 padding 不见了")
        row_gap = 2 * int(pad.group(1))
        block = _css_block(gm._PANEL_STYLE, ".tw")
        m = re.search(r"margin:(\d+)px 0 0", block)
        self.assertIsNotNone(m, ".tw 的 margin-top 不见了")
        self.assertGreaterEqual(
            int(m.group(1)), row_gap,
            "区块间隙 %spx 小于表格自己的视觉行间隙 %dpx: 用户会把"
            "「筛选框 -> 表格」读成表格又多了一行(§177)"
            % (m.group(1), row_gap))
        # 顺带钉住比例本身: 与 _FORM_BLOCK_GAP / _BLOCK_GAP 同一把尺。
        self.assertEqual(gt._BLOCK_GAP * 2, gt._ROW_H,
                         "_BLOCK_GAP 不再是行距的一半")

    def test_only_one_owner_declares_this_gap(self):
        u"""#q 不许也写 margin-bottom —— 两边都写会叠成双倍(§162)。"""
        q = _css_block(gm._PANEL_STYLE, "#q")
        self.assertNotIn(
            "margin", q,
            "#q 自己也声明了 margin: 「筛选框 -> 表格」这个间隙有两个"
            "属主, 会叠成 2*_BLOCK_GAP(§162 筛选栏 6/12/6/6 同款坑)")

    def test_the_filter_box_still_precedes_the_table(self):
        u"""结构前提: #q 在 .tw 之前, 否则上面量的不是这一处。

        没有这条, 有人把输入框挪到表格下面, 三条几何断言照样绿, 而
        它们守的那处间隙已经不存在了。
        """
        snap = {"ts": 0, "threshold": 40, "history": [],
                "pid_names": {1: "x.exe"},
                "util_by_pid": {1: 1.0}, "gpu_all_by_pid": {1: 1.0},
                "dgpu_util_by_pid": {1: 1.0},
                "shared_by_pid": {1: 0}, "dedicated_by_pid": {1: 0}}
        html = gm.panel_html(snap, {})
        iq = html.find("id=q")
        itw = html.find("class=tw")
        self.assertGreater(iq, 0, "面板里没有筛选框 #q")
        self.assertGreater(itw, 0, "面板里没有表格容器 .tw")
        self.assertLess(iq, itw,
                        "筛选框不再排在表格之前: 这条契约量的那一处"
                        "间隙已经换了位置")


class WebPanelGpuInfoSpacing(unittest.TestCase):
    u"""#gpuinfo 那两行(核显/独显)必须有自己的规则, 不许落在默认值上。

    从前 _PANEL_STYLE 里没有 #gpuinfo 这条规则, <p id=gpuinfo> 整个吃
    浏览器默认 <p> 样式: 字号 16px(面板其余文字 12/13px), 上下 margin
    各 16px。真渲染实测(Chrome 开本地面板页量的)两处间隙全被默认
    margin 折叠吞掉 —— #policy 底边 -> #gpuinfo 顶边 16px(设计意图
    2px), #gpuinfo 底边 -> 卡片顶边 16px(.cards 写的 margin-top:10px
    与默认 16px 相邻折叠取大者)。§160 记的"那个 10px 是从 #gpuinfo
    底边量的"在那时是句假话: 量出来的是 16px。

    外部参照同 §162: 反编译 AIDA64 Engineer 5.20 的二进制 DFM
    (TFORM_DISKBENCH)里没有一处间距交给默认值 —— 标签<->字段 5px、
    按钮<->按钮 6px、窗体内容区四边 7px, 全是明写的。默认值不可控:
    换个浏览器/UA 样式表, 间隙与字号一起漂, 而没有任何测试量得到。
    """

    def test_the_gpu_info_line_declares_its_own_font_size(self):
        u"""字号必须明写, 且与 #policy / 表格同档(13px)。

        16px 是浏览器默认 <p> 字号, 比面板上任何一行正文都大一号 ——
        这两行显卡名是"这台机器是谁"的正文, 不是标题, 也不是脚注。
        """
        self.assertIn("#gpuinfo{", gm._PANEL_STYLE,
                      "#gpuinfo 没有规则: 又回到浏览器默认 <p> 样式"
                      "(16px 字号 + 16px 上下 margin)")
        block = _css_block(gm._PANEL_STYLE, "#gpuinfo")
        m = re.search("font-size:([0-9]+)px", block)
        self.assertIsNotNone(m, "#gpuinfo 的规则里没有字号")
        self.assertEqual(int(m.group(1)), 13,
                         "#gpuinfo 的字号该与 #policy / 表格同档(13px), "
                         "现在 %s" % m.group(1))

    def test_the_gpu_info_line_drops_the_default_paragraph_margins(self):
        u"""margin 必须清零: 默认那 16px 会把面板的间距阶梯折叠成大数。

        #policy 的 margin-bottom 是 2px, .cards 的 margin-top 是 10px,
        两处都该按写了的数渲染; 夹在中间的默认 16px 取大者, 把 2 和
        10 都吞成 16。简写值逐段查: "0 0" 这种等价写法算清零, 但任何
        一个非零段都算犯规。
        """
        self.assertIn("#gpuinfo{", gm._PANEL_STYLE, "#gpuinfo 没有规则")
        block = _css_block(gm._PANEL_STYLE, "#gpuinfo")
        m = re.search("margin:([^;}]+)", block)
        self.assertIsNotNone(m, "#gpuinfo 没写 margin: 浏览器默认 <p> 的 "
                                "16px 上下 margin 会回来")
        parts = m.group(1).split()
        self.assertTrue(parts and all(x == "0" for x in parts),
                        "#gpuinfo 的 margin 还有非零段 %r: 上下两处间隙会"
                        "被折叠取大者" % (parts,))

    def test_the_gap_below_the_gpu_info_belongs_to_the_cards_alone(self):
        u"""#gpuinfo 不许声明上/下边距, 卡片上方那 10px 归 .cards 一个属主。

        §162 立的规矩: 每个间隙只许有一个属主。#gpuinfo 写了
        margin-top / margin-bottom 就会与邻居的 margin 折叠取大者 ——
        写 6px 得 10px(碰巧看着对), 写 12px 得 12px(静默错), 而没有
        任何测试量得到。这条把"不许写"钉死, 不是把"写几"钉死。
        """
        block = _css_block(gm._PANEL_STYLE, "#gpuinfo")
        for side in ("margin-top", "margin-bottom"):
            self.assertNotIn(side, block,
                             "#gpuinfo 又声明 %s 了: 与邻居的 margin 折叠"
                             "取大者, 间隙成未知数" % side)
        cards = _css_block(gm._PANEL_STYLE, ".cards")
        m = re.search("margin:([0-9]+)px 0 ([0-9]+)px", cards)
        self.assertIsNotNone(m, ".cards 的 margin 不见了")
        self.assertEqual(int(m.group(1)), 10,
                         "卡片上方那 10px 是 #gpuinfo 底边量距的唯一属主")


class TrayPaletteLegibility(unittest.TestCase):
    """托盘那一侧同一把尺: 弱化色也要过 AA。"""

    def test_muted_foreground_clears_aa_on_both_dark_surfaces(self):
        import gpu_tray
        for bg in (gpu_tray._BG, gpu_tray._PANEL_BG):
            self.assertGreaterEqual(
                _wcag_contrast(gpu_tray._MUTED, bg), 4.5,
                "托盘弱化色 %s 在 %s 上看不清" % (gpu_tray._MUTED, bg))



class SparklineTimeAxis(unittest.TestCase):
    """趋势图的时间轴: 窗口按时间裁, x 按时间戳算。

    老代码取"最后 180 点" + x 按序号等距: 休眠唤醒或暂停监控后, 首末两点
    能差出几小时, 空白被画成一段连续曲线, 而角标写着"近 2.0 小时" ——
    一张图自己打自己脸。投影类图表(Grafana/btop)对时间轴都是一条规矩:
    窗口外的点不画, 窗口内的点按真实时刻排布。
    """

    NORMAL = [(float(i * 10), 10.0 + (i % 7)) for i in range(180)]

    @staticmethod
    def gapped():
        """30 分钟正常采样, 然后断 2 小时(休眠/暂停), 再采 6 个点。"""
        pts = [(float(i * 10), 5.0 + i * 0.1) for i in range(180)]
        return pts + [(7200.0 + i * 10, 30.0 + i * 0.1) for i in range(6)]

    @staticmethod
    def polyline_xs(html):
        poly = html.split("class=line points='")[1].split("'")[0]
        return [float(v) for v in poly.split()[0::2]]

    def test_points_outside_the_window_are_not_drawn(self):
        """2 小时的空档之后, 只画窗口内那 6 个点, 不把陈货也铺上去。"""
        pts = gm.spark_points(self.gapped())
        self.assertEqual(len(pts), 6)
        self.assertEqual([t for t, _v in pts],
                         [7200.0 + i * 10 for i in range(6)])
        html = gm.sparkline_html(self.gapped(), 40)
        self.assertEqual(len(self.polyline_xs(html)), 6)

    def test_normal_sampling_still_fills_the_whole_width(self):
        """正常采样(30 分钟 / 180 点)看起来必须和以前一模一样。"""
        pts = gm.spark_points(self.NORMAL)
        self.assertEqual(len(pts), 180)
        html = gm.sparkline_html(self.NORMAL, 40)
        xs = self.polyline_xs(html)
        self.assertEqual((xs[0], xs[-1]), (0.0, 300.0))
        self.assertEqual(gm.spark_corner_text(pts), "近30分钟 峰值16.0%  当前14.0%")

    def test_x_comes_from_the_timestamp_not_the_position(self):
        """3 个点 t=0/10/60: 按时间第二个点在半途, 按序号会在 1/3 处。"""
        coords, _x_last, _x_first = gm.spark_geometry(
            [(0.0, 10.0), (10.0, 20.0), (60.0, 30.0)], 300, 46, 30.0)
        xs = coords[0::2]
        self.assertEqual(xs, [0.0, 50.0, 300.0], "x 必须按时间戳排布")

    def test_a_gap_alone_does_not_stop_the_chart(self):
        """10 秒一点里有几次 11 秒(调度卡了一下), 不算断档, 照画。"""
        hist = [(0.0, 5.0), (10.0, 6.0), (21.0, 7.0), (31.0, 8.0)]
        html = gm.sparkline_html(hist, 40)
        self.assertEqual(len(self.polyline_xs(html)), 4)
        self.assertIn("<svg", html)

    def test_the_empty_state_names_the_reason_instead_of_the_cadence(self):
        """有历史点却全在窗口外: 说"没采到", 别拿"每 10 秒一点"搪塞。"""
        html = gm.sparkline_html([(0.0, 5.0), (9000.0, 9.0)], 40)
        self.assertIn("sparkempty", html)
        self.assertIn("最近 30 分钟无采样数据", html)
        self.assertNotIn("<svg", html)

    def test_the_tray_chart_drops_the_pre_gap_points_too(self):
        """托盘那张图必须一起改, 不然同一串数字在两边画出两张脸。"""
        import gpu_tray
        app = object.__new__(gpu_tray.TrayApp)
        app.history = self.gapped()
        canvas = SparklineThreshold._Canvas()
        app._draw_sparkline(canvas, 40)
        lines = [c for c in canvas.calls if c[0] == "line"]
        trend = [c for c in lines if not c[2].get("dash")]
        self.assertEqual(len(trend), 1, "折线只有一条")
        self.assertEqual(len(trend[0][1][0]), 6 * 2,
                         "2 小时前的点不该出现在这条线上")

    def test_the_tray_empty_text_is_no_longer_near_invisible(self):
        """空态文案的 #555566 在卡底上只有 2.25:1, 换成 _MUTED。"""
        import gpu_tray
        app = object.__new__(gpu_tray.TrayApp)
        app.history = []
        canvas = SparklineThreshold._Canvas()
        app._draw_sparkline(canvas, 40)
        empty = [c for c in canvas.calls if c[0] == "text"][0]
        self.assertEqual(empty[2]["fill"], gpu_tray._MUTED)
        self.assertGreaterEqual(
            _wcag_contrast(empty[2]["fill"], gpu_tray._PANEL_BG), 4.5)


class WebPanelStaleBudget(LoopHarness):
    """"数据已停更"的宽限秒数必须跟着采样周期走。

    原来 JS 里写死 `dts>25`, 只在 interval=5s 附近成立。周期调到
    30s/60s 之后, 健康监控两轮的间隔本身就超过 25 秒 —— 页面会常年挂着
    "数据已停更 (监控进程可能已停止)", 把一台好机器说成坏机器。
    """

    def test_the_budget_scales_with_the_interval(self):
        self.assertEqual(gm.web_stale_after(5), 25.0, "短周期保持原灵敏度")
        self.assertEqual(gm.web_stale_after(10), 25.0)
        self.assertEqual(gm.web_stale_after(30), 65.0)
        self.assertEqual(gm.web_stale_after(60), 125.0)

    def test_an_unusable_interval_falls_back_to_the_default_one(self):
        for bad in (None, "abc", "", object()):
            self.assertEqual(gm.web_stale_after(bad), 25.0, bad)

    def test_never_drops_below_the_floor(self):
        for tiny in (0, -5, 0.001):
            self.assertEqual(gm.web_stale_after(tiny), 25.0, tiny)

    def test_the_snapshot_carries_the_budget_for_the_current_interval(self):
        seen = []
        self.run_monitor([{HEAVY_PID: 10.0}], cycles=1,
                         cfg_overrides={"interval_seconds": 60},
                         hooks={"on_sample": seen.append})
        self.assertEqual(seen[0]["stale_after"], 125.0)

    def test_the_page_publishes_the_budget_to_the_front_end(self):
        snap = dict(ModeDisplay.SNAP)
        snap["stale_after"] = 125.0
        html = gm.panel_html(snap, {})
        self.assertIn("<span id=staleafter hidden>125</span>", html)
        self.assertIn("'staleafter'", gm._PANEL_SCRIPT,
                      "宽限值要跟着局部刷新走, 热重载改周期才不用刷页面")

    def test_the_script_uses_the_published_budget(self):
        self.assertIn("stal||25", gm._PANEL_SCRIPT)
        self.assertNotIn("dts>25", gm._PANEL_SCRIPT)

    def test_a_missing_budget_still_reports_staleness(self):
        """老快照没有这个键时不能因此永远不报(默认 25 秒)。"""
        self.assertIn("stal||25", gm._PANEL_SCRIPT)
        html = gm.panel_html(ModeDisplay.SNAP, {})
        self.assertIn("<span id=staleafter hidden>25</span>", html)
class TrayTextColorGuard(unittest.TestCase):
    """托盘侧写死的文字色也要过 AA —— §80 只量了 Web 面板那一侧。

    _MUTED(#8b8ba0) 在 #14141e / #1e1e2e 上分别是 5.48 / 4.92:1;
    #666 只有 3.18 / 2.86:1, #555566 2.25:1, #99a 3.4:1。
    面板底部那行状态、详情窗的字段名都曾经是 #666: 小字 + 低对比,
    读不出来就等于没写。
    """

    # 历史遗留的具体色值, 逐个点名: 回归了一眼看得出是谁
    BANNED = ("#666", "#666666", "#555566", "#99a", "#9999aa")

    @staticmethod
    def _code_only(src):
        """剥掉注释再扫: 注释里提到旧色值是为了说明为什么换掉它。"""
        return "\n".join(line.split("#", 1)[0]
                          for line in src.splitlines())

    def _tray_source(self):
        import gpu_tray
        return io.open(gpu_tray.__file__, encoding="utf-8").read()

    def test_the_known_bad_greys_are_gone_from_the_tray_source(self):
        src = self._code_only(self._tray_source())
        for bad in self.BANNED:
            self.assertNotIn('"%s"' % bad, src,
                             "%s 又回来了(在深色底上读不出来)" % bad)

    def test_every_hardcoded_text_color_clears_aa_on_both_surfaces(self):
        """扫源码里所有 fg/foreground 写死的色值, 逐个过 WCAG AA。

        只扫 fg/foreground: canvas 的填充色(fill)是面不是字,
        拿背景的尺子量它本来就不该过线。
        """
        import gpu_tray

        src = self._code_only(self._tray_source())
        bad = []
        for m in re.finditer(r'(?:fg|foreground)="(#[0-9a-fA-F]{3,6})"', src):
            c = m.group(1)
            hexs = c if len(c) == 7 else "#" + "".join(x * 2 for x in c[1:])
            for bg in (gpu_tray._BG, gpu_tray._PANEL_BG):
                ratio = _wcag_contrast(hexs, bg)
                if ratio < 4.5:
                    bad.append((hexs, bg, round(ratio, 2)))
        self.assertEqual(bad, [], "这些写死的文字色在深色底上不达 AA")

    def test_the_panel_status_line_uses_the_shared_muted_color(self):
        u"""底部状态行(核显/独显名 + 刷新节奏)是面板上唯一的说明行。

        两行 Label 现在装在 bottom 这个"尺寸不传播"的 Frame 里(见
        TrayPanelStatusFloor), 父控件从 root 换成了 bottom —— 但用的还是
        共享的 _MUTED, 这条契约没变。

        §157 又给这两行加了 font=_FONT_UI: 它们原来是全面板唯一没带
        字体的文本, 落在 TkDefaultFont 上, 与同窗其余文字不是一张脸,
        而且行高 23px 会把 _STATUS_H 的账撑爆。所以这里按名字逐行抓,
        不再匹配整行字面量 —— 一改参数就红的断言没人会去改参数。
        """
        src = self._code_only(self._tray_source())
        for name in ("tip = tk.Label(bottom", "count = tk.Label(bottom"):
            i = src.index(name)
            call = src[i:src.index(")", i) + 1]
            self.assertIn("fg=_MUTED", call,
                          "%s 不再用共享的 _MUTED: 小字低对比, 读不出来"
                          % name)
            self.assertIn("font=_FONT_UI", call,
                          "%s 没带 font=_FONT_UI: 它会落到 TkDefaultFont,"
                          " 行高 23px 而 _STATUS_H 按 22px 算, 第二行被压扁"
                          % name)



class TrayPanelStatusFloor(unittest.TestCase):
    u"""趋势图和底部两行状态不许被 Treeview 挤成 1px。

    实测 1040x470 的默认窗口: 卡片 68 + 筛选栏 32 + 表格 370(12 行) +
    趋势图 46 + 状态区 52 = 568, 缺口 98px。而 Treeview 是 fill=both +
    expand=True, pack 在总量超限时把后面几个部件按剩余空间压扁 ——
    趋势图 Canvas 实测只剩 1px 高, 底部那两行同样 1px。用户根本看不见
    "刷新节奏/快捷键"和"采样 N 轮", 而代码里 height=46 写得明明白白。

    表格少了可以滚动, 趋势图和状态行少了没有任何补救, 所以这道契约要
    有人盯: 纵向预算一不够就得当场红, 而不是等用户说"趋势图不见了"。
    """

    def _budget(self):
        """默认窗口高度下各区块请求高度之和。"""
        import gpu_tray as gt
        return (gt._PANEL_MIN_H,
                gt._PANEL_PAD + gt._CARD_H + gt._BLOCK_GAP,   # cards: pad + h + pad
                28 + gt._BLOCK_GAP,       # fbar
                # tree: 12 行 x 行高 + 表头 + ttk 多留的 2px。表头从
                # _TREE_HEAD_H 取, 别再写死数字: 它由 _HEAD_PAD_Y
                # 线性决定(22 + 2*_HEAD_PAD_Y), 而 _PANEL_MIN_H 的
                # 账面上按同一个数算。
                12 * gt._ROW_H + gt._TREE_HEAD_H + 2,
                gt._BLOCK_GAP,       # 表格自己的下边距: 每个区块只
                # 声明下边距(上边距一律 0), 所以区块间距
                # 恒等于 _BLOCK_GAP, 不会两两相加。少了这一项,
                # 保底高度就少算 4px —— 表格会去压趋势图。
                gt._SPARK_H,
                gt._SPARK_GAP,       # 趋势图与状态区之间的间距
                gt._STATUS_H)

    def test_the_default_window_is_tall_enough_for_every_block(self):
        u"""保底高度装得下全部区块, 且留一点余量给窗口边框。"""
        vals = self._budget()
        min_h, need = vals[0], sum(vals[1:])
        self.assertGreaterEqual(min_h, need,
                               msg="默认窗口比全部区块矮 %dpx: pack 会压扁"
                                    "趋势图和底部状态行" % (need - min_h))

    def test_the_block_gap_is_one_number_used_in_all_three_places(self):
        u"""区块间距必须是命名常量, 而且三处都真的用它。

        这三个 4px 原来是散在 _panel_build 里的裸数字: 改一处不牵动
        另外两处, 区块之间的节奏就这么悄悄歪掉。_budget() 里也跟着
        写死过同一个数 —— §147 修的就是这类漂移。

        §157 又加了一条: 三处必须写成 pady=(0, _BLOCK_GAP) 这种"只
        声明下边距"的形状。表格原来写裸 pady=_BLOCK_GAP(上下各 4),
        与上一块的下边距相加成了 8px —— 只数引用处数不出这种形状,
        所以下面逐处点名。
        """
        import gpu_tray as gt
        src = io.open(gpu_tray.__file__, encoding="utf-8").read()
        self.assertIn("_BLOCK_GAP = ", src,
                      "区块间距没有常量, 又回到裸数字了")
        body = inspect.getsource(gt.TrayApp._panel_build)
        self.assertGreaterEqual(body.count("_BLOCK_GAP"), 3,
                                "区块间距有三处, 必须都用 _BLOCK_GAP: "
                                "现在只有 %d 处" % body.count("_BLOCK_GAP"))
        # 逐个点名, 且必须是 (0, _BLOCK_GAP) 这个形状: 裸 pady=_BLOCK_GAP
        # 会让上下都吃 4px, 与上一块叠成 8px
        # 逐个点名, 且形状必须是"只声明下边距": 裸 pady=_BLOCK_GAP
        # 会让上下都吃 4px, 与上一块的下边距叠成 8px。汇总卡顶部那个
        # _PANEL_PAD 是窗口上沿的外层内边距, 不是区块间距, 所以它是唯一
        # 带非零上边距的一处(§161 才把它从裸 8 提成常量)。
        expect = (("cards.pack(fill=\"x\", padx=_PANEL_PAD,",
                   "pady=(_PANEL_PAD, _BLOCK_GAP)"),
                  ("fbar.pack(fill=\"x\", padx=_PANEL_PAD,",
                   "pady=(0, _BLOCK_GAP)"),
                  ("tree.pack(fill=\"both\", expand=True, padx=_PANEL_PAD,",
                   "pady=(0, _BLOCK_GAP)"))
        for line, want in expect:
            k = body.index(line)
            nxt = body[body.index("\n", k) + 1:body.index("\n", k) + 60]
            self.assertIn(want, nxt,
                          "%s 的 pady 不是 %s: 它只该声明自己的下边距,"
                          "上边距归上一块管(或归窗口上沿)"
                          % (line.split(".")[0], want))
        # 只看代码行: 注释里提一句"原来写裸 pady=_BLOCK_GAP"是留底,
        # 不该被这条误伤。整行注释才剥, 行内的 # 可能在字符串里。
        code = "\n".join(l for l in body.splitlines()
                          if not l.lstrip().startswith("#"))
        self.assertNotIn("pady=_BLOCK_GAP", code,
                         "还有裸 pady=_BLOCK_GAP: 上下各 4 会与上一块"
                         "的下边距叠成 8px, 区块间距又歪了")

    def test_the_first_block_top_pad_is_the_panel_pad(self):
        u"""汇总卡顶上的间距必须用 _PANEL_PAD, 不能再是裸数字。

        汇总卡是 _panel_build 里第一个 pack 的区块, 所以它顶上那个数就是
        窗口上沿的外层内边距, 和左右两边是同一个数。原来这个 8 在七个地方
        各写一遍 —— pack 那句、_PANEL_MIN_H 的账面注释、_budget()、行高等式
        那条, 以及四处真渲染镜像 —— 改一处不牵动别处, 正是 §147/§157 治过的
        那类漂移。

        这条同时把一件事钉住: 别把这个数拿去对 Web 的
        .cards{margin:10px 0 12px}。Web 面板卡片上方还有 h2 / #policy /
        #conn / #gpuinfo 四段, 那个 10px 是从 #gpuinfo 底边量的; 托盘的汇总
        卡是第一个区块, 顶上就是窗口上沿。两个数量的参照物不同, 对不上是应
        该的 —— §160 里"托盘 8/4 vs Web 10/12, 数值也对不上"那句是错的, 本节
        改正。(§174 补: "从 #gpuinfo 底边量"这句话在 §174 前也不成立 ——
        #gpuinfo 当时一条规则都没有, 浏览器默认 <p> 的 16px 下 margin 与
        .cards 的 10px 相邻折叠取大者, 真渲染量出来是 16px。补了
        #gpuinfo{font-size:13px;margin:0} 之后那 10px 才真的是从 gpuinfo
        底边量的, 见 WebPanelGpuInfoSpacing。)
        """
        import tkinter as _tk
        import gpu_tray as gt
        body = inspect.getsource(gt.TrayApp._panel_build)
        self.assertIn("pady=(_PANEL_PAD, _BLOCK_GAP)", body,
                      "汇总卡顶上那 8px 又是裸数字: 它是窗口上沿的外层内边距, "
                      "该用 _PANEL_PAD")
        root = _tk.Tk()
        try:
            root.geometry("1046x%d" % gt._PANEL_MIN_H)
            cards = _tk.Frame(root, bg=gt._BG)
            cards.pack(fill="x", padx=gt._PANEL_PAD,
                       pady=(gt._PANEL_PAD, gt._BLOCK_GAP))
            _tk.Frame(cards, height=gt._CARD_H).pack(fill="x")
            root.update()
            self.assertEqual(cards.winfo_y(), gt._PANEL_PAD,
                             "汇总卡实测离窗口上沿 %dpx, 而 _PANEL_PAD=%d: "
                             "第一个区块的顶部间距和左右内边距对不上"
                             % (cards.winfo_y(), gt._PANEL_PAD))
        finally:
            root.destroy()


    def test_every_block_shares_one_left_and_right_edge(self):
        u"""四个区块的左右边缘必须在同一条竖线上。

        原来是 8/6/0 三套值: 汇总卡和筛选栏 padx=8, 表格和趋势图
        padx=6 —— 表格比卡片左右各宽出 2px, 边缘对不齐, 而 Web 面板
        那边 body{padding:16px 20px} 是所有区块共用一个外层内边距。
        这条按真渲染量, 不查源码: 量的是 pack 之后的 winfo_x。
        """
        import tkinter as _tk
        import gpu_tray as gt
        root = _tk.Tk()
        try:
            root.geometry("1046x590")
            pad = gt._PANEL_PAD
            blocks = []
            for h in (gt._CARD_H, 28):
                w = _tk.Frame(root, height=h)
                w.pack(fill="x", padx=pad, pady=(0, gt._BLOCK_GAP))
                blocks.append(w)
            t = _tk.Frame(root)
            t.pack(fill="both", expand=True, padx=pad,
                   pady=gt._BLOCK_GAP)
            blocks.append(t)
            sp = _tk.Frame(root, height=gt._SPARK_H)
            sp.pack_propagate(False)
            sp.pack(fill="x", padx=pad, pady=(0, gt._SPARK_GAP))
            blocks.append(sp)
            root.update()
            xs = {w.winfo_x() for w in blocks}
            self.assertEqual(len(xs), 1,
                             f"左边缘不齐: {sorted(xs)}")
            rights = {w.winfo_x() + w.winfo_width() for w in blocks}
            self.assertEqual(len(rights), 1,
                             f"右边缘不齐: {sorted(rights)}")
        finally:
            root.destroy()

    def test_the_panel_pad_is_one_number_used_everywhere(self):
        u"""区块左右内边距也必须是命名常量, 且各处都用它。

        和 _BLOCK_GAP 同一个理由: 散落的裸数字改一处不牵动别处。
        底部状态区是例外(外层 0, 由里面两行 Label 各自带), 注释里
        写明了原因。
        """
        import gpu_tray as gt
        self.assertIn("_PANEL_PAD = ",
                      io.open(gpu_tray.__file__, encoding="utf-8").read(),
                      "面板左右内边距没有常量")
        body = inspect.getsource(gt.TrayApp._panel_build)
        self.assertGreaterEqual(body.count("padx=_PANEL_PAD"), 5,
                         "区块内边距有五处, 现在只有 %d 处用了常量"
                         % body.count("padx=_PANEL_PAD"))
        # 注释里也提到 _PANEL_PAD, 上面那个 count 会被它凑数 —— 所以
        # 再逐处点名列名: 表格那处历史上是裸 padx=6, 正是要钉死的。
        self.assertIn("tree.pack(fill=\"both\", expand=True, "
                      "padx=_PANEL_PAD", body,
                      "表格没用 _PANEL_PAD: 它比汇总卡宽出 2px 的老毛病"
                      "会回来")
        self.assertIn("spark_box.pack(fill=\"x\", padx=_PANEL_PAD", body,
                      "趋势图没用 _PANEL_PAD")

    def test_the_status_line_budget_comes_from_the_panel_pad(self):
        u"""底部状态行的截断预算必须从 _PANEL_PAD 算, 不许是脱钩的 16。

        这一行的 Label 在 _panel_build 里是 padx=_PANEL_PAD pack 的,
        左右两边同一个数, 所以文字真正能占的宽度是
        「实占宽度 - 2*_PANEL_PAD」。而 _status_line 原来写死
        avail = width - 16, 只在行尾挂一句「padx=8 两侧」当说明:
        _PANEL_PAD 哪天从 8 改成 12, 那句注释不会报错, 而账目当场说谎 ——
        算出来的可用宽度比真实的大 8px, 于是对一段其实会被右沿切掉的文字
        说「放得下」。用户看到的就是半句话, 而测试全是绿的。

        这条两头钉: 静态钉 _status_line 里的算式, 真渲染钉 Label 实占
        宽度与 2*_PANEL_PAD 的关系。改哪一头, 另一头都红。
        """
        import gpu_tray as gt
        src = io.open(gpu_tray.__file__, encoding="utf-8").read()
        self.assertIn("avail = width - 2 * _PANEL_PAD", src,
                      "状态行的可用宽度又是脱钩的字面量: 它与这个 Label 的 "
                      "padx=_PANEL_PAD 是同一个数, 写死 16 会在 _PANEL_PAD "
                      "改动时悄悄多说 8px, 文字被右沿切成半句话")
        body = inspect.getsource(gt.TrayApp._panel_build)
        self.assertIn("tip.pack(fill=\"x\", padx=_PANEL_PAD", body,
                      "状态行 Label 没有 padx=_PANEL_PAD: 上面那笔账按 "
                      "2*_PANEL_PAD 算, 两边脱钩了")
        # 真渲染: Label 实占宽度与窗口宽度之差必须正好是两侧 padx 之和。
        # 四个宽度都量 —— 只量宽窗的话, 窄窗下被挤变形的那一半正好漏掉。
        import tkinter as _tk
        root = _tk.Tk()
        try:
            gt._rebuild_fonts()
            gt._apply_fluent_theme()
            for width in (1046, 900, 722, 650):
                for w in root.winfo_children():
                    w.destroy()
                root.geometry("%dx200" % width)
                bottom = _tk.Frame(root, bg=gt._BG, height=gt._STATUS_H)
                bottom.pack_propagate(False)
                bottom.pack(fill="x", padx=0, pady=(0, 0))
                tip = _tk.Label(bottom, text="", anchor="w", fg=gt._MUTED,
                                font=gt._FONT_UI)
                tip.pack(fill="x", padx=gt._PANEL_PAD,
                         pady=(0, gt._STATUS_LINE_GAP))
                root.update()
                slack = root.winfo_width() - tip.winfo_width()
                self.assertEqual(
                    slack, 2 * gt._PANEL_PAD,
                    "窗口 %d 宽时状态行 Label 比窗口窄 %dpx, 而两侧 padx "
                    "合计 2*_PANEL_PAD=%d: _status_line 的账就按这个差算, "
                    "对不上就会把放不下的文字当成放得下"
                    % (width, slack, 2 * gt._PANEL_PAD))
        finally:
            root.destroy()

    def test_both_dialogs_share_one_outer_pad(self):
        u"""设置窗与详情窗的外层内边距必须是同一套命名常量。

        这两个窗原来各写一套: 设置窗 padx=12/pady=8, 详情窗
        padx=14/pady=10, 而且都是同一个提交里带进来的, 没有任何理由。
        两个对话框差 2px, 用户在两个窗之间来回时看得见 —— 左边缘不在
        同一条竖线上。

        取设置窗那一套(较小的): 设置窗因此一个像素都不动, 只有详情窗每边
        收 2px, 而它是吃宽度的那一个(要显示没空格的长路径, 见 _detail_build
        里 wraplength 那段账)。

        静态钉两边的 pack 形状; 真渲染钉框架偏移与内容宽度 —— 后者同时是
        详情窗右列折行宽度那笔账的输入(avail = 窗宽 - 2*_DIALOG_PAD_X -
        键名列), 所以 _DIALOG_PAD_X 涨得太多会被现有的折行守卫抓住。
        """
        import gpu_tray as gt
        import tkinter as _tk
        # 数值也钉: 12/8 是设置窗原有的值, 取它就是为了让设置窗一个像素
        # 都不动。改这个数就是重新决定两个对话框的疏密, 不能是随手一敲。
        self.assertEqual(gt._DIALOG_PAD_X, 12,
                         "_DIALOG_PAD_X=%d: 12 是设置窗原有的值, "
                         "取它就是为了让设置窗一个像素都不动"
                         % gt._DIALOG_PAD_X)
        self.assertEqual(gt._DIALOG_PAD_Y, 8,
                         "_DIALOG_PAD_Y=%d: 同上" % gt._DIALOG_PAD_Y)
        sbody = inspect.getsource(gt.TrayApp._settings_build)
        self.assertIn("padx=_DIALOG_PAD_X, pady=_DIALOG_PAD_Y", sbody,
                      "设置窗的外层内边距又是裸数字, 或者又和详情窗"
                      "不是同一套")
        self.assertIn("saver.pack(pady=_DIALOG_PAD_Y)", sbody,
                      "设置窗保存键的上下留白又是裸数字: 它进 460x536"
                      "那笔纵向账")
        dbody = inspect.getsource(gt.TrayApp._detail_build)
        self.assertIn("padx=_DIALOG_PAD_X, pady=_DIALOG_PAD_Y", dbody,
                      "详情窗的外层内边距又是裸数字, 或者又和设置窗"
                      "不是同一套")
        # 真渲染: 两个窗的框架落在同一个偏移上, 内容宽度也按同一套算。
        # 两个几何都量 —— 只量一个的话, 另一个窗改回裸数字正好漏掉。
        root = _tk.Tk()
        try:
            gt._rebuild_fonts()
            gt._apply_fluent_theme()
            for geom in ("460x536", "520x320"):
                for w in root.winfo_children():
                    w.destroy()
                root.geometry(geom)
                frm = _tk.Frame(root)
                # 与两个 _build 同一套: 不 expand(§169)。量宽度虽
                # 然不受影响(fill 只看分配区), 但替身与源码的形状漂
                # 开了就再没人咬得住。
                frm.pack(fill="both",
                         padx=gt._DIALOG_PAD_X, pady=gt._DIALOG_PAD_Y)
                root.update()
                self.assertEqual(
                    frm.winfo_x(), gt._DIALOG_PAD_X,
                    "%s 的窗里内容左边距 %dpx, 而 _DIALOG_PAD_X=%d"
                    % (geom, frm.winfo_x(), gt._DIALOG_PAD_X))
                self.assertEqual(
                    frm.winfo_y(), gt._DIALOG_PAD_Y,
                    "%s 的窗里内容上边距 %dpx, 而 _DIALOG_PAD_Y=%d"
                    % (geom, frm.winfo_y(), gt._DIALOG_PAD_Y))
                self.assertEqual(
                    root.winfo_width() - frm.winfo_width(),
                    2 * gt._DIALOG_PAD_X,
                    "%s 的窗里内容比窗窄 %dpx, 而两侧合计 "
                    "2*_DIALOG_PAD_X=%d: 详情窗右列的折行宽度就按这个"
                    "差算, 对不上长路径会画到窗户外"
                    % (geom, root.winfo_width() - frm.winfo_width(),
                       2 * gt._DIALOG_PAD_X))
        finally:
            root.destroy()

    def test_neither_dialog_form_frame_eats_the_button_gap(self):
        u"""两个对话框的「表单内容底 -> 按钮行顶」间隙必须等于 2*_DIALOG_PAD_Y。

        §169 量到的真缺陷: 两个表单框都写着 pack(fill="both",
        expand=True)。expand 的框会吞掉窗高保底的松弛 —— 设置窗 520 比
        内容高 28px, 详情窗 320 比内容高 8px, 而两个窗的 grid 行都没有
        weight, 松弛全落在表单框底部, 正好落在「最后一行 -> 按钮行」
        那一段里。真渲染实测视觉间隙: 设置窗 44px, 详情窗 22px, 两个
        对话框差 22px, 用户在两个窗之间来回时看得见。

        去掉 expand 之后松弛改落按钮下方(设置窗按钮下 36px, 详情窗
        12px), 间隙回到 2*_DIALOG_PAD_Y: 表单框自己的 pady 下 + 按钮行
        的 pady 上。宽度一个像素都没动 —— Tk 的 fill 只看分配区, 与
        reqwidth 无关(空框架实测也是满宽), 所以这不是拿宽度换间隙。
        两条一起量: 不然「收窄换间隙」那种换法守不住。

        静态钉两个 pack 的形状(不许 expand), 真渲染钉框架贴身、满宽与
        间隙本身。替身按源码同一套参数重建, 只改替身不改源码, 静态那
        一层当场红。
        """
        import gpu_tray as gt
        import tkinter as _tk

        def form_pack(body, decl):
            u"""取 decl 那一行之后那个 pack(...) 调用的全文(括号配对)。

            正则不行: 调用跨两行, 而且参数里还有别的括号。
            """
            # 注释不是调用的一部分: 源码里 pack 之前正好有一段说明
            # 为什么不该写 expand, 不滤掉它取到的是那段注释。
            lines = [l for l in body.splitlines()
                     if not l.lstrip().startswith("#")]
            for i, line in enumerate(lines):
                if line.strip() != decl:
                    continue
                buf, depth = [], 0
                for nxt in lines[i + 1:]:
                    buf.append(nxt.strip())
                    depth += nxt.count("(") - nxt.count(")")
                    if depth <= 0:
                        break
                return " ".join(buf)
            return ""

        cases = (("设置窗", "grid = tk.Frame(root)",
                  inspect.getsource(gt.TrayApp._settings_build)),
                 ("详情窗", "frm = tk.Frame(root)",
                  inspect.getsource(gt.TrayApp._detail_build)))
        for name, decl, body in cases:
            call = form_pack(body, decl)
            self.assertIn(
                '.pack(fill="both",', call,
                "%s 的表单框不是 pack(fill=\"both\", ...): %r"
                % (name, call))
            self.assertNotIn(
                "expand", call,
                "%s 的表单框又写了 expand: 它会吞掉窗高保底的松弛, 把"
                "「最后一行 -> 按钮行」那一段撑成一个洞(§169 实测设置窗 "
                "44px、详情窗 22px)" % name)
            self.assertIn(
                "padx=_DIALOG_PAD_X, pady=_DIALOG_PAD_Y", call,
                "%s 的表单框内边距又不是那两个常量: %r" % (name, call))
        # 按钮行的留白必须等于 _DIALOG_PAD_Y: 不相等的话两个对话框的
        # 「内容 -> 按钮」间隙就差一个数, 而它们在屏幕上是同一种东西。
        self.assertEqual(
            gt._DETAIL_BTN_PAD_Y, gt._DIALOG_PAD_Y,
            "_DETAIL_BTN_PAD_Y=%d 而 _DIALOG_PAD_Y=%d: 两个对话框的"
            "「内容 -> 按钮」间隙必须是同一个数"
            % (gt._DETAIL_BTN_PAD_Y, gt._DIALOG_PAD_Y))
        root = _tk.Tk()
        try:
            gt._rebuild_fonts()
            gt._apply_fluent_theme()
            # 460x536 是设置窗的真尺寸(§176 从 520 提上来的: 区块
            # 间隙 4 -> 16, 内容长 24px, 窗高只提 16px): 比内容高
            # 20px, 有松弛可吞。
            root.geometry("460x536")
            frm = _tk.Frame(root)
            frm.pack(fill="both",
                     padx=gt._DIALOG_PAD_X, pady=gt._DIALOG_PAD_Y)
            for i in range(6):
                _tk.Label(frm, text="第 %d 行" % i, anchor="w",
                          font=gt._FONT_UI).grid(row=i, column=0,
                                                sticky="w")
            saver = _tk.Button(root, text="保存 (热重载立即生效)",
                               font=gt._FONT_UI)
            saver.pack(pady=gt._DIALOG_PAD_Y)
            root.update()
            # 框架必须贴身裹住自己的内容: 高出多少, 吞掉的就是窗高松弛。
            self.assertEqual(
                frm.winfo_height(), frm.winfo_reqheight(),
                "表单框分配高 %d 比自己请求的 %d 高 %dpx: expand 把窗高"
                "保底的松弛吞进表单底部了(§169 修的就是这个)"
                % (frm.winfo_height(), frm.winfo_reqheight(),
                   frm.winfo_height() - frm.winfo_reqheight()))
            self.assertEqual(
                frm.winfo_width(),
                root.winfo_width() - 2 * gt._DIALOG_PAD_X,
                "表单框宽 %d, 而窗宽减两侧内边距是 %d: fill 不依赖 "
                "expand, 窄了就是拿宽度换了间隙"
                % (frm.winfo_width(),
                   root.winfo_width() - 2 * gt._DIALOG_PAD_X))
            gap = saver.winfo_y() - (frm.winfo_y()
                                    + frm.winfo_reqheight())
            self.assertEqual(
                gap, 2 * gt._DIALOG_PAD_Y,
                "「表单内容底 -> 保存键顶」视觉间隙 %dpx, 而 "
                "2*_DIALOG_PAD_Y=%d: 窗高松弛没有落到按钮下方"
                % (gap, 2 * gt._DIALOG_PAD_Y))
        finally:
            root.destroy()

    def test_the_two_tooltips_share_one_pad_and_gap(self):
        u"""汇总卡 tooltip 与表头列头 tooltip 的内边距和间隙必须同一套常量。

        两处 _show 是同一套视觉的两份实现(_bind_tip 给汇总卡,
        _bind_tree_tip 给表头列头), 却各写了一份裸数字 8/6/4/8。
        副本漂开没有任何人会发现: 没有任何一条守卫同时看这两份, 而
        它们在屏幕上是同一个东西 —— 用户不会因为悬停的是表格列头
        就接受一个更胖、离控件更远的弹泡。

        抽常量而不是让两处写同一个数: 弹泡这四个数在行距这一轮已经
        跟着调过几处, 两处硬写同一个数等于把同一件事说两遍, 下次改
        一定只改一边。

        静态钉两份实现各自接回常量; 真渲染钉常量对 Label 尺寸的真实
        贡献。后者用差分量而不是绝对量: tk.Label 自带 bd=2 的边框项,
        绝对量里混着它; 而 _text_px 量出来的字宽与 Label 内部量法
        差 4px(实测 84 vs 88), 拿它直接对 Label 尺寸会假红。
        """
        import tkinter as _tk
        import gpu_tray as gt
        # 数值也钉。这四个数没有外部参照(反编译 AIDA64 那张图没量
        # tooltip), 理由是"同一个组件的两份实现必须同一个数": 改它
        # 就是重新决定弹泡的疏密, 不能是随手一敲。
        self.assertEqual(gt._TIP_PAD_X, 8,
                         "_TIP_PAD_X=%d: 弹泡内容左右内边距, 两处实现"
                         "共用这一个数" % gt._TIP_PAD_X)
        self.assertEqual(gt._TIP_PAD_Y, 6,
                         "_TIP_PAD_Y=%d: 同上" % gt._TIP_PAD_Y)
        self.assertEqual(gt._TIP_GAP_Y, 4,
                         "_TIP_GAP_Y=%d: 弹泡与宿主控件的纵向间隙,"
                         "同一个数" % gt._TIP_GAP_Y)
        self.assertEqual(gt._TIP_EDGE_GAP, 8,
                         "_TIP_EDGE_GAP=%d: 弹泡离屏幕右缘的最小"
                         "间隙, 同一个数" % gt._TIP_EDGE_GAP)
        # 每处只查自己的: 合起来查的话, 其中一处退回裸数字会被另一处
        # 掩盖过去。_bind_tip 与 _bind_tree_tip 是模块级函数。
        for name, fn in (("_bind_tip", gt._bind_tip),
                         ("_bind_tree_tip", gt._bind_tree_tip)):
            body = inspect.getsource(fn)
            self.assertIn("padx=_TIP_PAD_X, pady=_TIP_PAD_Y", body,
                          "%s 的弹泡又是裸数字, 或者又和另一处不是"
                          "同一套" % name)
            # 右缘收敛必须是"判断一次 + 回填一次", 而不是裸数字 8。
            # 早先这里数 _TIP_EDGE_GAP 的出现次数(=2), 但 _bind_tree_tip
            # 后来又加了屏幕**下缘**收敛(数据格的弹泡贴着行, 靠底边时
            # 会掉到屏幕外), 次数变成 4 就误报了 —— 数次数是在数写法,
            # 不是在数行为。改成钉具体的那两个表达式。
            self.assertIn("x + w + _TIP_EDGE_GAP > sw", body,
                          "%s 的右缘判断是裸数字(或根本没判断)" % name)
            self.assertIn("sw - w - _TIP_EDGE_GAP", body,
                          "%s 的右缘回填是裸数字(或根本没回填)" % name)
        btip = inspect.getsource(gt._bind_tip)
        self.assertIn("+ _TIP_GAP_Y", btip,
                      "弹泡与汇总卡的纵向间隙又是裸数字")
        # 列头 tooltip 的 y 贴表格顶边(它悬在表头正上方, 加了间隙会
        # 掉到第一行数据上); 数据格才需要往下的间隙(§192 给数据行加
        # 全名提示之后才有的分支)。两者的分界必须留着, 不许被"统一"。
        btip_t = inspect.getsource(gt._bind_tree_tip)
        self.assertIn("y = tree.winfo_rooty()", btip_t,
                      "列头的 y 不再贴表格顶边了")
        self.assertIn("box[3] + _TIP_GAP_Y", btip_t,
                      "数据格提示没留纵向间隙(会盖住自己那一行)")
        # 贴顶边的那条分支里不许出现间隙。
        head_branch = btip_t.split("box[3] + _TIP_GAP_Y")[-1]
        self.assertIn("y = tree.winfo_rooty()", head_branch,
                      "贴顶边的分支被删了, 列头提示会掉到数据行上")
        # 真渲染: 同一个文本/字体/折行宽度下, 有内边距的 Label 比
        # padx=0,pady=0 的宽 2*_TIP_PAD_X、高 2*_TIP_PAD_Y。短/中/长
        # 三档都量: 长文本下会折行, 只量短文本的话折行路径没人管。
        root = _tk.Tk()
        try:
            gt._rebuild_fonts()
            gt._apply_fluent_theme()
            for text in (u"短", u"占用取最忙进程; 显存取跨适配器求和",
                         u"很长的悬停解释文本" * 6):
                bare = _tk.Label(root, text=text, bg=gt._PANEL_BG,
                                 fg=gt._FG, font=gt._FONT_UI,
                                 justify="left",
                                 wraplength=gt._TIP_WRAP_PX,
                                 padx=0, pady=0)
                pad = _tk.Label(root, text=text, bg=gt._PANEL_BG,
                                fg=gt._FG, font=gt._FONT_UI,
                                justify="left",
                                wraplength=gt._TIP_WRAP_PX,
                                padx=gt._TIP_PAD_X, pady=gt._TIP_PAD_Y)
                root.update()
                self.assertEqual(
                    pad.winfo_reqwidth() - bare.winfo_reqwidth(),
                    2 * gt._TIP_PAD_X,
                    "%r: 内边距对宽度的贡献 %dpx, 而 "
                    "2*_TIP_PAD_X=%d"
                    % (text[:12],
                       pad.winfo_reqwidth() - bare.winfo_reqwidth(),
                       2 * gt._TIP_PAD_X))
                self.assertEqual(
                    pad.winfo_reqheight() - bare.winfo_reqheight(),
                    2 * gt._TIP_PAD_Y,
                    "%r: 内边距对高度的贡献 %dpx, 而 "
                    "2*_TIP_PAD_Y=%d"
                    % (text[:12],
                       pad.winfo_reqheight() - bare.winfo_reqheight(),
                       2 * gt._TIP_PAD_Y))
                # 折行上限: 弹泡最宽就是折行宽度加左右内边距, 超出
                # 说明 wraplength 与内边距脱钩了。
                self.assertLessEqual(
                    pad.winfo_reqwidth(),
                    gt._TIP_WRAP_PX + 2 * gt._TIP_PAD_X,
                    "%r: 弹泡宽 %dpx, 超过折行宽度加两侧内边距的 "
                    "%dpx: wraplength 与 _TIP_PAD_X 脱钩了"
                    % (text[:12], pad.winfo_reqwidth(),
                       gt._TIP_WRAP_PX + 2 * gt._TIP_PAD_X))
                bare.destroy()
                pad.destroy()
        finally:
            root.destroy()

    def test_the_filter_row_controls_share_one_baseline(self):
        u"""筛选栏里五个控件的底边必须对齐。

        Tk 的 pack 默认按各自请求高度顶对齐: 按钮请求 28px、Entry
        只请求 21px、Label 更矮(22px) —— 不带 fill="y"/ipady 的话
        实测 Label 底边 22、输入框底边 25、按钮底边 28, 一行看着
        是歪的。这条按 _panel_build 同样的 pack 方式真渲染出来量。

        五个控件都要进来, 两个 Label 尤其: §155 只盯 entry/pin/srt
        三个, 漏掉左边的"筛选:"和右边的"显示 N/T 行", 它们底边
        停在 25, 比按钮矮 3px —— 那一行依旧是歪的, 只是没人量。
        """
        import re as _re
        import tkinter as _tk
        import gpu_tray as gt
        body = inspect.getsource(gt.TrayApp._panel_build)
        fill_y = ('entry.pack(side="left", padx=(_CTL_GAP, 0), '
                 'fill="y")') in body
        self.assertTrue(fill_y,
                      "筛选输入框没有 fill=\"y\": 它比按钮矮 9px, "
                      "底边差 5px, 这一行是歪的")
        # 两个 Label 必须带 ipady: 这一行的行高由按钮/Entry 定
        # (28px), Label 既没有 fill 也不带 ipady 就停在 22px, 底边
        # 差 6px。hint.pack 跨两行, 且参数里有 padx=(_CTL_GAP, 0) 这种
        # 一层嵌套括号, 所以用"括号配一层"的正则取完整调用 ——
        # [^()] 吃不掉括号, 由 \([^()]*\) 这一支专门吃一层。
        pack_re = _re.compile(r"(\w+)\.pack\("
                              r"((?:[^()]|\([^()]*\))*)\)", _re.S)
        packs = {}
        for m in pack_re.finditer(body):
            packs.setdefault(m.group(1), []).append(m.group(2))
        for name in ("_filter_hint", "hint"):
            self.assertIn(name, packs,
                          "筛选栏找不到 %s.pack: 源码改名了?" % name)
            for args in packs[name]:
                self.assertIn("ipady=", args,
                              "筛选栏的 %s 没带 ipady: 它比 Entry/按钮 "
                              "矮, 底边不齐(§155 漏量的就是这两个)" % name)
                # (?<![a-z_]) 防止 ipady= 里的 pady= 子串误判
                self.assertIsNone(_re.search(r'(?<![a-z_])pady=', args),
                                  "筛选栏的 %s 在用 pady: pady 的行距 "
                                  "依赖邻居, 与设置窗/详情窗的 ipady "
                                  "不是同一招" % name)
        root = _tk.Tk()
        try:
            root.geometry("1046x590")
            # 必须先把运行期字体装上: _ctl_h 量的是**当前字体**下的
            # 自然高度, 默认字体下 Label 23 / 按钮 30, 而 _FONT_UI 下
            # 是 22 / 28 —— 拿默认字体的数去算 ipady, 补出来是 29,
            # 与真实面板差 1px, 这条用例就守了个假象。
            gt._rebuild_fonts()
            gt._apply_fluent_theme()
            fbar = _tk.Frame(root)
            fbar.pack(fill="x", padx=gt._PANEL_PAD,
                      pady=(0, gt._BLOCK_GAP))
            # 与源码逐字同一个算法(连 font= 都带上): 行高由按钮/Entry
            # 定, Label 用 ipady 补齐。ipady 是单侧值, 上下各加一次。
            fbar_ipady = (max(gt._ctl_h(fbar, _tk.Button,
                                      text="置顶: 开", font=gt._FONT_UI),
                                 gt._ctl_h(fbar, _tk.Entry, width=24,
                                          font=gt._FONT_NUM))
                          - gt._ctl_h(fbar, _tk.Label, text="x",
                                     font=gt._FONT_UI)) // 2
            lead = _tk.Label(fbar, text="筛选进程名或 PID",
                             font=gt._FONT_UI)
            lead.pack(side="left", ipady=fbar_ipady)
            entry = _tk.Entry(fbar, width=24, font=gt._FONT_NUM)
            entry.pack(side="left", padx=(gt._CTL_GAP, 0), fill="y")
            hint = _tk.Label(fbar, text="", anchor="w",
                             font=gt._FONT_UI)
            hint.pack(side="right", fill="x", expand=True,
                      padx=(gt._CTL_GAP, 0), ipady=fbar_ipady)
            pin = _tk.Button(fbar, text="置顶: 开", font=gt._FONT_UI)
            pin.pack(side="right", padx=(gt._CTL_GAP, 0))
            srt = _tk.Button(fbar, text="复原排序", font=gt._FONT_UI)
            srt.pack(side="right", padx=(gt._CTL_GAP, 0))
            root.update()
            bottoms = {w.winfo_y() + w.winfo_height()
                       for w in (lead, entry, hint, pin, srt)}
            self.assertEqual(len(bottoms), 1,
                             f"底边不齐: {sorted(bottoms)}")
            heights = {w.winfo_height()
                       for w in (lead, entry, hint, pin, srt)}
            self.assertEqual(len(heights), 1,
                             f"五个控件不同高: {sorted(heights)}")
            self.assertEqual(fbar.winfo_height(), lead.winfo_height(),
                             "筛选栏比自己的控件还高: %d vs %d"
                             % (fbar.winfo_height(), lead.winfo_height()))
        finally:
            root.destroy()

    def test_the_filter_row_gaps_are_all_one_number(self):
        u"""筛选栏五个控件之间的四个间隙必须全都等于 _CTL_GAP。

        这条以前不存在, 而实测是歪的: 输入框写的是 padx=6(左右都声明),
        右边"显示 N/T 行"写的是 padx=(6, 0), 两份叠在一起 —— 同一行四个
        间隙量出来是 6/12/6/6, 1046/900/722/650 四个宽度下一律如此。不是
        窄窗才有的偶发现象, 是每个宽度都错。

        修法是"每个间隙只许有一个属主": 左边的元素不声明自己的右边距,
        右边的元素用 padx=(_CTL_GAP, 0) 声明它左边那一份。修完四个宽度
        全是 6, 而且右边那个 Label 还多出 6px 可用宽度。

        多个宽度都要量: 只有宽窗量过一次的话, "空间一紧就被挤变形"这条
        正好漏掉。
        """
        import tkinter as _tk
        import gpu_tray as gt
        body = inspect.getsource(gt.TrayApp._panel_build)
        # 数值也要钉: Web 面板没有这样的一行, 没有能抠的 margin, 所以
        # 外部参照是反编译 AIDA64 Engineer 5.20 量到的按钮<->按钮 gap
        # 6px(§159), 而筛选栏原来三处间隙本来也是 6。改这个数必须是有
        # 意识的决定, 不能是随手一敲。
        self.assertEqual(gt._CTL_GAP, 6,
                         "控件间隙 %dpx: AIDA64 反编译量到的按钮<->按钮 "
                         "gap 是 6px(§159), 筛选栏原本三处也是 6"
                         % gt._CTL_GAP)
        # 恰好四处: 输入框 + 两个按钮 + 右边那个 Label。少一处说明又
        # 退回裸数字了, 而裸数字分两种死法 —— 只写左边会掉间隙, 左右都写
        # 会与邻居叠成双倍(本轮修的就是后者)。
        # 先剥整行注释: 上面那句"右边的间隙归后面的 hint 管"里也写着
        # padx=(_CTL_GAP, 0), 不剥就会多数一处。
        code = "\n".join(l for l in body.splitlines()
                          if not l.lstrip().startswith("#"))
        self.assertEqual(code.count("padx=(_CTL_GAP, 0)"), 4,
                         "筛选栏该有四处 padx=(_CTL_GAP, 0), 实际 %d 处"
                         % code.count("padx=(_CTL_GAP, 0)"))
        root = _tk.Tk()
        try:
            gt._rebuild_fonts()
            gt._apply_fluent_theme()
            for width in (1046, 900, 722, 650):
                for w in root.winfo_children():
                    w.destroy()
                root.geometry("%dx200" % width)
                fbar = _tk.Frame(root, bg=gt._BG)
                fbar.pack(fill="x", padx=gt._PANEL_PAD,
                          pady=(0, gt._BLOCK_GAP))
                ipady = (max(gt._ctl_h(fbar, _tk.Button, text="置顶: 开",
                                       font=gt._FONT_UI),
                             gt._ctl_h(fbar, _tk.Entry, width=24,
                                       font=gt._FONT_NUM))
                         - gt._ctl_h(fbar, _tk.Label, text="x",
                                    font=gt._FONT_UI)) // 2
                lead = _tk.Label(fbar, text="筛选:", bg=gt._BG,
                                 fg=gt._MUTED, font=gt._FONT_UI)
                lead.pack(side="left", ipady=ipady)
                entry = _tk.Entry(fbar, width=24, font=gt._FONT_NUM)
                entry.pack(side="left", padx=(gt._CTL_GAP, 0), fill="y")
                pin = _tk.Button(fbar, text="置顶: 开", font=gt._FONT_UI)
                pin.pack(side="right", padx=(gt._CTL_GAP, 0))
                srt = _tk.Button(fbar, text="复原排序", font=gt._FONT_UI)
                srt.pack(side="right", padx=(gt._CTL_GAP, 0))
                hint = _tk.Label(fbar, text="显示 59/59 行 (还有 29 行未显示), "
                                            "按 Esc 关闭窗口",
                                 anchor="w", bg=gt._BG, fg=gt._MUTED,
                                 font=gt._FONT_UI)
                hint.pack(side="right", fill="x", expand=True,
                          padx=(gt._CTL_GAP, 0), ipady=ipady)
                root.update()
                row = [lead, entry, hint, srt, pin]
                for a, b in zip(row, row[1:]):
                    gap = b.winfo_x() - (a.winfo_x() + a.winfo_width())
                    self.assertEqual(
                        gap, gt._CTL_GAP,
                        "窗口 %d 宽时控件之间 %dpx, 而 _CTL_GAP=%d: 这一行"
                        "的间隙又歪了(输入框左右都声明 padx 就会和右边的"
                        "叠成双倍)" % (width, gap, gt._CTL_GAP))
        finally:
            root.destroy()

    def test_the_detail_button_gaps_are_all_one_number(self):
        u"""详情窗底部三个按钮: 两个间隙等于 _CTL_GAP, 且整组贴窗心。

        和筛选栏同一个病: 三个按钮都写 padx=6(左右都声明), 实测间隙
        12/12。外部参照是反编译 AIDA64 Engineer 5.20 量到的按钮<->按钮
        gap 6px(§159) —— 同一类"控件之间才分松紧"的间距。

        §167 又抓出第二种歪法: 第一个按钮的 padx=(_CTL_GAP, 0) 左边没有
        邻居, 这一份 6px 是孤儿声明。三个按钮的视觉组在 btns 里于是成了
        左 6 / 右 0, 而 btns 是 pack 默认 anchor=center 按窗心居中的 ——
        整组偏离窗心 2.5px(520 宽窗实测: 视觉组中心 262.5, 窗心 260)。
        §162 立的规矩是"每个间隙只许有一个属主", 最左那个元素的左边
        根本没有间隙可归属, 所以它不该声明 padx(筛选栏那一行同样是最左
        的 _filter_hint 不带 padx)。修完左右留白都是 0, 视觉组中心与窗心
        只差 0.5px —— 那是 213px 奇数宽的四舍五入, 不是缺陷。

        按钮行高度也一起量: 它进详情窗的高度账(2*_DETAIL_BTN_PAD_Y +
        按钮自然高), padx 改动不该牵动高度, 这条顺带钉住。
        """
        import tkinter as _tk
        import gpu_tray as gt
        body = inspect.getsource(gt.TrayApp._detail_build)
        dcode = "\n".join(l for l in body.splitlines()
                           if not l.lstrip().startswith("#"))
        # 恰好两处: 三个按钮只有两个间隙, 每个间隙只许有一个属主。多一处
        # 说明第一个按钮又把左边的孤儿 padx 写回来了(§167 修的就是这个),
        # 少一处说明某个间隙掉成 0。这一处是防"只改替身"的那一层: 下面
        # 真渲染量的是替身的几何, 替身与源码漂开了, 只有这个数字还咬得住。
        # 只数按钮行那三段, 不数整个函数: §173 给"键名列 -> 值列"那一列
        # 也声明了一份 padx=(_CTL_GAP, 0)(归 DetailKeyValueGap 管), 它
        # 在第一个按钮之前, 整个函数数下来会多那一处。
        segs = dcode.split("tk.Button(btns, text=")[1:]
        self.assertEqual(len(segs), 3,
                         "详情窗按钮行该有三个按钮, 实际 %d 个" % len(segs))
        self.assertEqual("".join(segs).count("padx=(_CTL_GAP, 0)"), 2,
                         "详情窗三个按钮该有两处 padx=(_CTL_GAP, 0), "
                         "实际 %d 处"
                         % "".join(segs).count("padx=(_CTL_GAP, 0)"))
        self.assertIn("btns.pack(pady=_DETAIL_BTN_PAD_Y)", body,
                      "详情窗按钮行的上下留白又是裸数字: 它进窗高账, "
                      "该用 _DETAIL_BTN_PAD_Y")
        # 逐个按钮点名, 不按次数: 只数"共两处"数不出"孤儿声明挪到第二个
        # 按钮"—— 计数还是 2, 而第一个间隙当场掉成 0。下面真渲染量的是
        # 替身的几何, 替身与源码漂开了只有这一层还咬得住, 所以三个按钮的
        # pack 各自钉形状: 第一个不许出现 padx, 后两个必须是
        # padx=(_CTL_GAP, 0) 这一个形状。
        for idx, seg in enumerate(segs):
            stmt = seg.split("tk.Button(btns, text=")[0]
            call = stmt[stmt.index(".pack("):]
            if idx == 0:
                self.assertNotIn(
                    "padx", call,
                    "第一个按钮的 pack 里又出现了 padx: 它左边没有邻居, "
                    "这一份是孤儿声明(§167 修的就是这个), 整组会偏离窗心")
            else:
                self.assertIn(
                    "padx=(_CTL_GAP, 0)", call,
                    "第 %d 个按钮没声明 padx=(_CTL_GAP, 0): 它左边的间隙"
                    "归它管, 不声明就掉成 0" % (idx + 1))
        root = _tk.Tk()
        try:
            gt._rebuild_fonts()
            gt._apply_fluent_theme()
            root.geometry("520x320")
            btns = _tk.Frame(root)
            btns.pack(pady=gt._DETAIL_BTN_PAD_Y)
            b1 = _tk.Button(btns, text="立即设为独显", font=gt._FONT_UI)
            b1.pack(side="left")
            row = [b1]
            for text in ("撤销独显设置", "关闭"):
                b = _tk.Button(btns, text=text, font=gt._FONT_UI)
                b.pack(side="left", padx=(gt._CTL_GAP, 0))
                row.append(b)
            root.update()
            for a, b in zip(row, row[1:]):
                gap = b.winfo_x() - (a.winfo_x() + a.winfo_width())
                self.assertEqual(gap, gt._CTL_GAP,
                                 "详情窗按钮之间 %dpx, 而 _CTL_GAP=%d"
                                 % (gap, gt._CTL_GAP))
            # pady 在 Frame 的分配区之外, winfo_height 不含它: 框架自己
            # 贴身裹住按钮, 上下那两份留白体现在 winfo_y 和总占用上。
            # 详情窗的高度账按 2*_DETAIL_BTN_PAD_Y + 按钮自然高算, 所以
            # 这里两头都量: 框架贴身, 且上边距真的是那个常量。
            self.assertEqual(btns.winfo_height(), row[0].winfo_height(),
                             "按钮行比自己的按钮还高: %d vs %d"
                             % (btns.winfo_height(), row[0].winfo_height()))
            self.assertEqual(btns.winfo_y(), gt._DETAIL_BTN_PAD_Y,
                             "按钮行上边距 %dpx, 而 _DETAIL_BTN_PAD_Y=%d"
                             % (btns.winfo_y(), gt._DETAIL_BTN_PAD_Y))
            # 框架必须贴身裹住三个按钮: 宽 == 三个按钮宽 + 两个间隙。宽出
            # 6px 就是第一个按钮又把孤儿 padx 写回来了。
            tight = (row[0].winfo_width() + row[1].winfo_width()
                     + row[2].winfo_width() + 2 * gt._CTL_GAP)
            self.assertEqual(btns.winfo_width(), tight,
                             msg="按钮行宽 %dpx, 而三个按钮加两个间隙只要 "
                                 "%dpx: 多出来的是孤儿 padx(第一个按钮左边"
                                 "没有邻居, 不该声明)"
                                 % (btns.winfo_width(), tight))
            # 左右留白都得是 0。只量"框架贴身"量不出"左右都归零" ——
            # 框架贴身而内容偏在一侧是可能的(把 padx 全挪到右边就是),
            # 所以这两条各自量。
            self.assertEqual(row[0].winfo_x(), 0,
                             msg="第一个按钮左边留了 %dpx: 它左边没有邻居, "
                                 "这一份是孤儿声明" % row[0].winfo_x())
            self.assertEqual(btns.winfo_width(),
                             row[2].winfo_x() + row[2].winfo_width(),
                             msg="第三个按钮右边留了 %dpx: 视觉组该贴身裹"
                                 "在 btns 里"
                                 % (btns.winfo_width()
                                    - (row[2].winfo_x()
                                       + row[2].winfo_width())))
            # btns 按窗心居中(pack 默认 anchor=center), 所以视觉组中心必须
            # 落在窗心上。留 1px 容差: 框架宽是奇数时 winfo_x 四舍五入,
            # 213px 宽的框架实测差 0.5px, 那不是缺陷。
            centre = (btns.winfo_x()
                      + (row[0].winfo_x()
                         + row[2].winfo_x() + row[2].winfo_width()) / 2.0)
            self.assertAlmostEqual(centre, root.winfo_width() / 2.0, delta=1,
                                   msg="按钮组中心 %.1f, 窗心 %.1f: 整组偏离"
                                       "窗心, 用户在详情窗里看得出"
                                       % (centre,
                                          root.winfo_width() / 2.0))
        finally:
            root.destroy()

    def test_the_row_height_and_the_window_floor_move_together(self):
        u"""行高变大必须同时抬高保底高度, 否则表格会把邻居挤扁。

        rowheight 28 -> 32 时 12 行从 336 涨到 384(+48)。只改行高不改
        _PANEL_MIN_H 的话, pack 在总量超限时压后声明的元素 —— 趋势图
        和底部两行状态又会变成 1px, 正是 _PANEL_MIN_H 存在的理由。
        这条把两者的等式钉死: 保底高度 >= 全部区块请求高之和。
        """
        import gpu_tray as gt
        need = (gt._PANEL_PAD + gt._CARD_H + gt._BLOCK_GAP      # cards: pad + h + pad
                + 28 + gt._BLOCK_GAP        # fbar
                + 12 * gt._ROW_H + gt._TREE_HEAD_H + 2   # tree: 12 行 + 表头
                + gt._SPARK_H
                + gt._SPARK_GAP
                + gt._STATUS_H)
        self.assertGreaterEqual(
            gt._PANEL_MIN_H, need,
            "保底高度 %d 装不下全部区块(要 %d): 行高 %d 与 "
            "_PANEL_MIN_H 脱节了, 趋势图/状态行会被压扁"
            % (gt._PANEL_MIN_H, need, gt._ROW_H))

    def test_the_row_height_leaves_room_for_the_text(self):
        u"""行高必须比字号 9 的 linespace 高出留白, 不然文字贴着行边。"""
        import tkinter as _tk
        import tkinter.font as _tkfont
        import gpu_tray as gt
        root = _tk.Tk()
        try:
            f = _tkfont.nametofont("TkDefaultFont")
            ls = f.metrics()["linespace"]
            self.assertGreater(
                gt._ROW_H - ls, 4,
                "行高 %d 只比 linespace %d 高 %d: 文字上下留白不足 "
                "4px, 行与行糊在一起"
                % (gt._ROW_H, ls, gt._ROW_H - ls))
        finally:
            root.destroy()

    def test_the_window_floor_covers_the_table_header(self):
        u"""保底高度的账面上必须真的装下表头, 且表头与 padding 挂钩。"""
        import tkinter as _tk
        from tkinter import ttk as _ttk
        import gpu_tray as gt
        root = _tk.Tk()
        try:
            gt._rebuild_fonts()
            gt._apply_fluent_theme()
            style = _ttk.Style()
            # 表头高 = 22 + 2 * padding_y, 这是 ttk 的线性关系(实测)
            self.assertEqual(
                gt._TREE_HEAD_H, 22 + 2 * gt._HEAD_PAD_Y,
                "_TREE_HEAD_H %d 与 _HEAD_PAD_Y %d 对不上: "
                "表头实际是 %dpx, 保底高度的账面上少算/多算了"
                % (gt._TREE_HEAD_H, gt._HEAD_PAD_Y,
                   22 + 2 * gt._HEAD_PAD_Y))
            # 主题生效后量一遍真值: 常量写错的话这里当场红
            style.configure("Treeview.Heading",
                            padding=(gt._HEAD_PAD_X, gt._HEAD_PAD_Y))
            tree = _ttk.Treeview(root, show="headings",
                                 columns=("a",), style="Treeview")
            tree.heading("a", text="A")
            tree.insert("", "end", values=("x",))
            tree.pack()
            root.update()
            self.assertEqual(tree.bbox(tree.get_children()[0], "a")[1],
                             gt._TREE_HEAD_H,
                             "实测表头高与 _TREE_HEAD_H 不一致")
        finally:
            root.destroy()

    def test_form_rows_carry_their_pitch_on_the_widget(self):
        u"""表单行的目标高度必须写在控件的 ipady 上, 不是 grid pady。

        pady 方案有个算不出来的地方: grid 的行距 = 上一行 pady 下 +
        下一行 pady 上。控件高不一时这个和给不出统一值 —— §155 按
        控件各算一份 pad, 输入行 -> 勾选行那道交界仍然是 29px, 比两边
        窄 2px。ipady 长在控件自己身上, 行高不依赖邻居, 交界处也不差。

        这条把"每个 grid 控件都带 ipady、且不带 pady"钉死: 谁把
        ipady 改回 pady, 当场红。
        """
        import re as _re
        import gpu_tray as gt
        body = inspect.getsource(gt.TrayApp._settings_build)
        # 按 .grid( 切, 再用括号配对取出完整调用。正则不行: 它会被
        # 内层括号提前截断, 量到的是半个调用。
        calls = []
        for chunk in body.split(".grid(")[1:]:
            depth, buf = 1, []
            for ch in chunk:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        break
                buf.append(ch)
            calls.append("".join(buf))
        self.assertTrue(calls, "设置窗里一个 grid 调用都没找到?")
        # 名单 Text 是例外: 它比 pitch 还高, ipady 为 0, 什么都不带
        bare = [c for c in calls
                if "column=" in c and "ipady=" not in c]
        self.assertEqual(len(bare), 2,
                         "不带 ipady 的 grid 调用应该是两个名单 Text,"
                         "实际 %d 个: %s"
                         % (len(bare), [c.strip()[:40] for c in bare]))
        for c in calls:
            if "column=" not in c or c in bare:
                continue
            self.assertIn("ipady=", c,
                          "设置窗有 grid 调用没带 ipady: %r" % c[:60])
            # (?<![a-z_]) 防止 ipady= 里的 pady= 子串误判
            self.assertIsNone(_re.search(r'(?<![a-z_])pady=', c),
                              "设置窗有 grid 调用还在用 pady: %r —— "
                              "pady 的行距依赖邻居, 交界处会差 2px"
                              % c[:60])

    def test_the_three_windows_share_one_row_pitch(self):
        u"""主面板表格、设置窗、详情窗的行距必须是同一个数。

        三个窗口原来是四套值: 主面板表格 28px、设置窗输入行 25px
        (裸 pady=2 + Entry 21)、设置窗勾选行 31px、详情窗 27px ——
        用户在三个窗之间来回切, 疏密感对不上, 而代码里没有任何
        东西保证它们一致。_FORM_ROW_PITCH 就是那把统一的尺。

        §158: 这把尺从 31 换成 32, 与 _ROW_H 相等。31 是迁就出来的
        —— 两个窗的控件没带 font=, 落在 TkDefaultFont 上, Label 23 /
        Checkbutton 27 都是奇数高, 只有奇数行距才补得出整数 ipady。
        换上 _FONT_UI 之后高度变成偶数, 这个迁就就没了。
        """
        import tkinter as _tk
        import gpu_tray as gt
        root = _tk.Tk()
        try:
            gt._rebuild_fonts()
            gt._apply_fluent_theme()
            pitch = gt._FORM_ROW_PITCH
            frm = _tk.Frame(root)
            frm.pack()
            # 1. 常量本身: 正偶数。控件高度全是偶数时, 偶数行距才给
            #    每种控件都补得出整数 ipady(奇数高度配偶数行距, 必有
            #    一个要向下取整, 行距立刻差 1px)。
            self.assertGreater(pitch, 0, "_FORM_ROW_PITCH 要是正数")
            self.assertEqual(pitch % 2, 0,
                             "_FORM_ROW_PITCH %d 是奇数: 现在的控件高度 "
                             "(Label 22 / Entry 20 / Checkbutton 26) 全是 "
                             "偶数, 奇数行距补不出整数 ipady" % pitch)
            # 2. 按 _FONT_UI 现量真控件(不写死数字: 字体一换这条跟着
            #    走)。高度必须是偶数, 且 2*ipady + 控件高正好等于 pitch
            for name, kw in (("Label", dict(text="x", anchor="w")),
                             ("Entry", dict(width=10)),
                             ("Checkbutton", dict(text="x"))):
                h = gt._ctl_h(frm, getattr(_tk, name),
                              font=gt._FONT_UI, **kw)
                self.assertEqual(h % 2, 0,
                                 "%s 在 _FONT_UI 下高 %d 是奇数: ipady "
                                 "要向下取整, 行距会差 1px"
                                 % (name, h))
                ipady = gt._row_ipady(h)
                self.assertEqual(ipady * 2 + h, pitch,
                                 "%s 行(高 %d)配 ipady %d 行距是 %d, "
                                 "不是 _FORM_ROW_PITCH %d"
                                 % (name, h, ipady, ipady * 2 + h, pitch))
            # 3. 控件比目标行距高时 ipady 必须是 0(不是负数): 名单
            #    Text 三行按 _FONT_UI 现量就有 52px
            texth = gt._ctl_h(frm, _tk.Text, width=30, height=3,
                              font=gt._FONT_UI)
            self.assertGreater(texth, pitch, "名单 Text 应该比行距高")
            self.assertEqual(gt._row_ipady(texth), 0,
                             "比 _FORM_ROW_PITCH 高的控件(名单 Text "
                             "%dpx) ipady 必须是 0" % texth)
            self.assertEqual(gt._row_ipady(pitch), 0,
                             "正好等高的控件不该再加 ipady")
            # 4. 主面板表格行高必须和它**相等**。以前只允许差 1px, 因为
            #    _FORM_ROW_PITCH 只能取奇数 31 而表格是 32; §158 之后
            #    控件高度全偶数, 31 这个迁就消失了 —— 差 1px 就是回归。
            self.assertEqual(gt._ROW_H, pitch,
                             "主面板表格行高 %d 与 _FORM_ROW_PITCH %d "
                             "差 %dpx: 三个窗口还是两种密度"
                             % (gt._ROW_H, pitch,
                                abs(gt._ROW_H - pitch)))
        finally:
            root.destroy()

    def test_both_form_windows_set_their_own_font(self):
        u"""设置窗与详情窗的每个文本控件都必须带 font=_FONT_UI。

        这两个窗原来一个 font= 都不传, 全套落在 TkDefaultFont 上:
        Label 23 / Checkbutton 27 都是奇数高, 于是 _FORM_ROW_PITCH
        只能取奇数 31, 与主面板表格的 32 永远差 1px。§158 补上字体
        之后高度变偶数, 才换成 32。谁把某个 font= 删掉, 那个控件立刻
        落回默认字体 —— 高度变奇数, ipady 向下取整, 行距当场裂一道缝,
        而这条用例就是抓这个的。
        """
        import inspect as _inspect
        import gpu_tray as gt
        # 只查这两个窗的文本控件; 主面板自己那套另有 _FONT_NUM(筛选
        # Entry 的数字列要 Consolas 对齐), 不在这把尺里。
        classes = ("Label", "Entry", "Checkbutton", "Button", "Text")
        for fn in (gt.TrayApp._settings_build, gt.TrayApp._detail_build):
            body = _inspect.getsource(fn)
            for cls in classes:
                # 按 tk.X( 切, 再用括号配对取完整调用。正则不行: 它会被
                # 内层括号提前截断, 量到的是半个调用。
                for chunk in body.split("tk.%s(" % cls)[1:]:
                    depth, buf = 1, []
                    for ch in chunk:
                        if ch == "(":
                            depth += 1
                        elif ch == ")":
                            depth -= 1
                            if depth == 0:
                                break
                        buf.append(ch)
                    call = "".join(buf)
                    # _ctl_h(grid, tk.Label, ...) 是探针, 不是构造调用:
                    # 它后面没有紧跟括号, 切不出来。
                    self.assertIn(
                        "font=_FONT_UI", call,
                        "%s 里有个 tk.%s 没带 font=_FONT_UI: %r —— "
                        "它会落回 TkDefaultFont, 高度变奇数, 行距裂一道缝"
                        % (fn.__name__, cls, call[:70]))

    def test_the_detail_window_grows_for_the_gone_row(self):
        u"""gone 分支多插一行, 详情窗必须跟着长, 不然按钮被压成 1px。

        面板每秒刷一次, 双击落在两次刷新之间时进程可能已经退出 ——
        详情窗为此多插一行"注意", 折行的长路径还占两行。按 _FONT_UI
        现量: Label 22 + ipady 5 = 32 一行, 按钮 28。8 行的常规形态
        是 8*32 + padx/pady 16 + 按钮行 12 + 28 = 312, 装得进
        _DETAIL_MIN_H=320; gone 形态多一行(那一行还折成两行), 9 行
        的账是 354 起 —— 写死 320 的话 pack 从后声明的按钮行身上扣,
        三个按钮实测只剩 1px, 用户看得见字点不到键。与 §154 主面板
        470、§157 设置窗 460 是同一个坑: 保底尺寸的账对不上真实请求。

        这条用例**不建真窗**: 全套测试从来不建真 Toplevel ——
        TraySingleInterpreter 要开线程跑 Tcl, 真解释器加线程, Tk 会
        把整个进程带崩(Tcl_AsyncDelete: async handler deleted by the
        wrong thread), 实测建一个真详情窗就够触发。所以这里守的是
        "账算得对 + 代码真的按这个账设窗高"两件事。
        """
        import tkinter as _tk
        import gpu_tray as gt
        root = _tk.Tk()
        try:
            gt._rebuild_fonts()
            gt._apply_fluent_theme()
            frm = _tk.Frame(root)
            frm.pack()
            row = gt._FORM_ROW_PITCH
            btn = gt._ctl_h(frm, _tk.Button, text="立即设为独显",
                            font=gt._FONT_UI)
            self.assertEqual(btn, 28, "详情窗按钮不是满血的 28px")
            # 折行的"注意"那一行: 两行文字, 比一行高
            two = gt._ctl_h(frm, _tk.Label, text="第一行\n第二行",
                            anchor="w", font=gt._FONT_UI)
            # 8 行常规形态: 装得进下限, 一个像素都不该涨
            budget8 = (8 * row + 2 * gt._DIALOG_PAD_Y
                      + 2 * gt._DETAIL_BTN_PAD_Y + btn)
            self.assertLessEqual(
                budget8, gt._DETAIL_MIN_H,
                "8 行的账 %d 超过 _DETAIL_MIN_H %d: 下限设矮了, 常规"
                "形态就会被撑大" % (budget8, gt._DETAIL_MIN_H))
            # gone 形态: 9 行(其中一行折成两行)一定超下限 —— 超得出,
            # 自适应窗高才是活代码; 装得进的话那段代码就是死代码
            budget9 = (8 * row + two + 2 * gt._DIALOG_PAD_Y
                      + 2 * gt._DETAIL_BTN_PAD_Y + btn)
            self.assertGreater(
                budget9, gt._DETAIL_MIN_H,
                "gone 分支的账 %d 居然装得进 _DETAIL_MIN_H %d: 自适应"
                "窗高成了死代码, 没人守得住它" % (budget9,
                                                gt._DETAIL_MIN_H))
        finally:
            root.destroy()
        # 代码必须真的按这个账设窗高, 不能又写死一个数
        body = inspect.getsource(gt.TrayApp._detail_build)
        self.assertIn("winfo_reqheight", body,
                      "详情窗不量自己的请求高度, 窗高又是写死的")
        self.assertIn("_DETAIL_MIN_H", body,
                      "详情窗窗高没有下限了? 常规形态会缩水")
        self.assertRegex(
            body, r'geometry\("520x%d" % ',
            "详情窗没有按量出来的高度设 geometry: 写死窗高的话 gone "
            "分支会把按钮行压成 1px")

    def test_the_status_floor_is_taller_than_its_two_labels(self):
        u"""状态区高度要装得下两行 Label, 不然压扁的还是它自己。

        这条原来写死 22 + 1 + 22 = 45, 而真实需求是 22 + 2 + 22 + 6 =
        52 —— 45 这个数松得能放过任何少算, §157 之前它就一直绿灯,
        而第二行 Label 实测被压成 21px(要 23px)。行高不写死: 按
        _FONT_UI 现量一个真 Label, 字体换了这条跟着走。
        """
        import tkinter as _tk
        import gpu_tray as gt
        root = _tk.Tk()
        try:
            gt._rebuild_fonts()
            gt._apply_fluent_theme()
            probe = _tk.Label(root, text="", anchor="w", fg=gt._MUTED,
                              font=gt._FONT_UI)
            root.update()
            row = probe.winfo_reqheight()
        finally:
            root.destroy()
        need = (row + gt._STATUS_LINE_GAP + row + gt._STATUS_BOTTOM_PAD)
        self.assertEqual(gt._STATUS_H, need,
                         "状态区 %dpx 与两行 Label 的实测量 %dpx 对不上: "
                         "少算的部分会从第二行身上扣(实测压掉 2px)"
                         % (gt._STATUS_H, need))
    def test_every_block_gap_in_the_panel_is_the_same_number(self):
        u"""面板四个区块之间的间距必须恒等于 _BLOCK_GAP。

        pack 的间距是**相加**的: 相邻两个区块的间隔 = 上一个的 pady
        下 + 下一个的 pady 上。§157 之前表格写的是裸 pady=_BLOCK_GAP
        (上下各 4), 与筛选栏底部的 4 叠成 8px, 而汇总卡->筛选栏、
        表格->趋势图两处都是 4px —— 区块间距成了 4/8/4, 一整栏疏密
        不匀, 而没有任何一条用例在量它。

        这条按 _panel_build 同样的 pack 方式真渲染出来量, 不查源码:
        查源码只能证明"写了什么", 量出来才证明"排成了什么"。
        """
        import tkinter as _tk
        import gpu_tray as gt
        root = _tk.Tk()
        try:
            root.geometry("1046x590")
            cards = _tk.Frame(root)
            cards.pack(fill="x", padx=gt._PANEL_PAD, pady=(gt._PANEL_PAD, gt._BLOCK_GAP))
            fbar = _tk.Frame(root)
            fbar.pack(fill="x", padx=gt._PANEL_PAD, pady=(0, gt._BLOCK_GAP))
            tree = _tk.Frame(root)
            tree.pack(fill="both", expand=True, padx=gt._PANEL_PAD,
                      pady=(0, gt._BLOCK_GAP))
            spark_box = _tk.Frame(root, height=gt._SPARK_H)
            spark_box.pack_propagate(False)
            spark_box.pack(fill="x", padx=gt._PANEL_PAD,
                           pady=(0, gt._SPARK_GAP))
            root.update()
            order = (cards, fbar, tree, spark_box)
            gaps = [b.winfo_y() - (a.winfo_y() + a.winfo_height())
                    for a, b in zip(order, order[1:])]
            self.assertEqual(gaps, [gt._BLOCK_GAP] * 3,
                             "区块间距不是清一色 %dpx: %s"
                             % (gt._BLOCK_GAP, gaps))
        finally:
            root.destroy()

    def test_the_status_lines_use_the_panel_font(self):
        u"""底部两行状态文字必须用 _FONT_UI, 不能用系统默认字体。

        这两行原来是全面板唯一没带 font= 的文本, 后果有两个: 一是
        它们落在 TkDefaultFont(Microsoft YaHei UI)上, 与同窗其余文字
        (Segoe UI Variable Text)不是一张脸; 二是那个字体的 Label 行高
        23px, 而 _STATUS_H 的账按 22px 算, 少算的 1px x 2 行正好把
        第二行压掉 2px(实测 23 -> 21, 文字上下各被削 1px)。

        这条把"每个文本控件都显式带字体"钉死, 并且顺带查字体值:
        默认字体在别的机器上可能是另一套, 只有显式写出来才可控。
        """
        import gpu_tray as gt
        body = inspect.getsource(gt.TrayApp._panel_build)
        for name in ("tip = tk.Label(bottom", "count = tk.Label(bottom"):
            i = body.index(name)
            call = body[i:body.index(")", i) + 1]
            self.assertIn("font=_FONT_UI", call,
                          "%s 没带 font=_FONT_UI: 它会落到 TkDefaultFont, "
                          "行高 23px 而 _STATUS_H 按 22px 算, 第二行被压扁"
                          % name)

    def test_the_spark_and_status_boxes_do_not_propagate_their_size(self):
        u"""两个 Frame 必须 pack_propagate(False), 否则高度锁不死。"""
        import gpu_tray as gt
        src = io.open(gpu_tray.__file__, encoding="utf-8").read()
        self.assertIn("spark_box.pack_propagate(False)", src,
                      "趋势图容器会向外传播尺寸, 锁不死高度")
        self.assertIn("bottom.pack_propagate(False)", src,
                      "状态区会向外传播尺寸, 锁不死高度")

    def test_a_short_window_is_raised_to_the_floor(self):
        u"""读到的窗口太矮要提到保底高度(老存档正是 1046x470)。"""
        import gpu_tray as gt
        got = gt._onscreen_geometry("1046x470+55+55", 1512, 949)
        self.assertEqual(got, "1046x680+55+55",
                         "老存档的矮窗口原样还回去, 趋势图就被压成 1px")

    def test_a_tall_window_keeps_the_height_the_user_chose(self):
        u"""工作区装得下的高度不许被动手: 拉高是为了看更多行。

        越过上限的那半归 TrayPanelHeightCeiling(§182)管: 1200x900 在 949
        的屏上底边在屏幕外, 会被收到 869 并把 y 收回 0。
        """
        import gpu_tray as gt
        ceiling = 949 - gt._PANEL_TASKBAR_RESERVE
        self.assertEqual(gt._onscreen_geometry("1040x700+10+10", 1512, 949),
                         "1040x700+10+10")
        self.assertEqual(
            gt._onscreen_geometry("1040x%d+0+0" % ceiling, 1512, 949),
            "1040x%d+0+0" % ceiling)

    def test_the_table_row_box_matches_the_web_panel(self):
        u"""表格行的整个盒子 —— 行高与行内留白 —— 托盘和 Web 得同一个数。

        §153 把托盘 rowheight 从 28 提到 32(文字上下各 8px), Web 侧
        td 还是 padding:6px + 自然行盒, 12 vs 16 分家 4px。更糟的是盯
        着这件事的守卫自己拿写死的 28 在算托盘那份, 托盘真改成 32 之后
        它照样绿: 两边都错, 错得一样。所以两边都从现行来源现取, 一个
        字面量都不留(16 是唯一的例外, 理由见下面第三条)。

        三层, 缺一层就有漏网:
        1. 静态: th,td 规则只许一条带 padding(深色档只覆盖边框色), 多一
           条少一条都说明规则被拆坏, 留白没法对账; 块里必须同时有
           padding 与 line-height, 少后者行高就退化成浏览器自然行盒,
           随 fallback 字体漂移, 不再是钉死的 32。
        2. 等式: 托盘侧读 _ROW_H, Web 侧从抠出来的块算留白(padding_y
           *2)与行盒(padding_y*2 + line-height + border 1px)。留白相等、
           行盒 == _ROW_H, 两个都断言。
        3. linespace 16 是唯一保留的字面量: 单测里没有 Tk 根窗口,
           tkfont.Font 会抛 RuntimeError。16 是表格字体 _FONT_UI(Segoe
           UI Variable Text 9)的实测值; TkDefaultFont 的 17 是另一套字体,
           表格不用它, 别"顺手"改成 17。

        改后的账: padding 8*2 + line-height 15 + border 1 = 32 = _ROW_H,
        留白 32 - 16 = 16 = 8*2, 两个面同一个数。

        表头高度不在此列: 表头由 Treeview.Heading 的 padding 纵向值
        线性决定(实测 22 + 2*padding_y, padding=(6,5) 时是 32px),
        而 Web 的 th 实测 31px(border-collapse 把 th|td 之间那条 1px
        对半劈, th 只落下半条, 圆整比 td 少 1px)。这不是常数能对齐
        的, 硬凑只会把数据行数挤掉。
        """
        import gpu_tray as gt
        import gpu_monitor as gm
        ls = 16
        tray_inner = gt._ROW_H - ls
        # 静态一层: 带 padding 的 th,td 规则只许一条
        blocks = [b for b in re.findall(r"th,td\{[^}]*\}", gm._PANEL_STYLE)
                  if "padding:" in b]
        self.assertEqual(len(blocks), 1,
                         "带 padding 的 th,td 规则不是一条: %r" % (blocks,))
        block = blocks[0]
        pad = re.search(r"padding:(\d+)px", block)
        self.assertIsNotNone(pad, "th,td 的 padding 不见了")
        lh = re.search(r"line-height:(\d+)px", block)
        self.assertIsNotNone(lh,
                             "th,td 的 line-height 不见了: 行高会退化成浏"
                             "览器自然行盒, 随字体漂移")
        web_inner = float(pad.group(1)) * 2
        self.assertEqual(tray_inner, web_inner,
                         "托盘行内留白 %dpx / Web %spx: 表格密度两种手感"
                         % (tray_inner, pad.group(1)))
        web_box = int(pad.group(1)) * 2 + int(lh.group(1)) + 1
        self.assertEqual(gt._ROW_H, web_box,
                         "托盘行盒 %dpx / Web %dpx: 托盘 rowheight 与 Web "
                         "的 padding+line-height+border 不是同一个盒子"
                         % (gt._ROW_H, web_box))



    def test_the_card_label_gap_matches_the_web_panel(self):
        u"""汇总卡里标签与数值之间的间距, 托盘和 Web 得是同一个数。

        托盘原来是 pady=(5,0)/(0,5): 标签底边直接贴上数值顶边, 间隙
        0px, 而 Web 面板 .card b 写着 margin-top:2px —— 六张卡每张都少
        这两像素, 攒成一张卡就是标签糊在数字上。
        §159 补述: 当时卡片总高确实没变(顶部 5 + 底部 3 合计 8), 但"合计
        还是 8"正是毛病本身 —— Web 那边的 .card 上下各 9px, 托盘少 10px,
        见 test_the_card_vertical_padding_matches_the_web_panel。
        """
        import gpu_tray as gt
        import gpu_monitor as gm
        src = io.open(gpu_tray.__file__, encoding="utf-8").read()
        self.assertIn("_CARD_LABEL_GAP = 2", src,
                      "卡片标签间距不再是对齐 Web 的那个数了")
        self.assertIn("pady=(_CARD_PAD_Y, _CARD_LABEL_GAP)", src,
                      "卡片标签没用 _CARD_LABEL_GAP: 间距又退化成 0")
        # Web 侧 .card b{margin-top:2px}, 抠出来和托盘比
        hit = re.search(r"\.card b\{[^}]*margin-top:(\d+)px",
                        gm._PANEL_STYLE)
        self.assertIsNotNone(hit, "Web 面板 .card b 的 margin-top 不见了")
        self.assertEqual(int(hit.group(1)), gt._CARD_LABEL_GAP,
                         "托盘 %dpx / Web %spx: 汇总卡两种行距"
                         % (gt._CARD_LABEL_GAP, hit.group(1)))


    def test_the_card_side_padding_matches_the_web_panel(self):
        u"""汇总卡内部左右内边距, 托盘和 Web 得是同一个数。

        托盘原来左右是 9px, 而 Web 面板 .card{padding:9px 16px} 里文字离
        卡的左右边缘是 16px —— 托盘这边标签贴着卡边, 显得挤。
        (这条 docstring 从前还接着写"上下那半边早就按 9px 对齐了", 假的:
         纵向当时是 5/3, §159 才真对齐。)
        """
        import gpu_tray as gt
        import gpu_monitor as gm
        src = io.open(gpu_tray.__file__, encoding="utf-8").read()
        self.assertIn("_CARD_PAD_X = ", src,
                      "卡片左右内边距没有常量, 又回到裸数字了")
        self.assertEqual(src.count("padx=_CARD_PAD_X"), 2,
                         "卡片里标签与数值各一处, 现在 %d 处"
                         % src.count("padx=_CARD_PAD_X"))
        # Web 侧 .card{padding:9px 16px}, 抠出左右那个数来比
        hit = re.search(r"\.card\{[^}]*padding:9px (\d+)px",
                        gm._PANEL_STYLE)
        self.assertIsNotNone(hit, "Web 面板 .card 的 padding 不见了")
        self.assertEqual(int(hit.group(1)), gt._CARD_PAD_X,
                         "托盘 %dpx / Web %spx: 卡片左右留白两种密度"
                         % (gt._CARD_PAD_X, hit.group(1)))

    def test_the_card_text_still_fits_at_the_narrowest_window(self):
        u"""内边距加到 16 之后, 最窄的窗口里文字不许溢出卡片。

        这条是真渲染: 六张卡等分一行, 窗口拖窄时每张一起缩短。按
        _panel_build 同样的 pack 方式搭出来量, 不查源码。
        """
        import tkinter as _tk
        import gpu_tray as gt
        import gpu_monitor as gm
        # 标签("GPU 进程")和数值("120 MiB")都可能是最宽的那个, 两边
        # 都得量。只拿 panel_summary({}) 的值去量, 会全是最多 34px 的
        # "0.0%" —— 那是空快照, 量不出真实场景下的溢出。
        summary = gm.panel_summary({})
        labels = [lab for lab, _t, _c, _tip in summary]
        import tkinter as _tk
        import gpu_tray as gt
        import gpu_monitor as gm
        # 按真实数据逐卡填自己的标签和数值: 第一版拿最宽的那个值塞进
        # 每一张卡, 结果最后一张被挤成 1px —— 替身比真布局还挤, 量出来
        # 的数没有意义。真实布局里每张卡的值都不一样宽。
        summary = gm.panel_summary({})
        # 再叠一个满载快照: 空快照的值全是 "0.0%" 这种, 最宽才 34px,
        # 量不出 "120 MiB" / "62.7%" 在场时的情形。
        busy = gm.panel_summary({
            "util_by_pid": {1: 62.7}, "dgpu_util_by_pid": {1: 45.2},
            "dedicated_by_pid": {1: 120 * 1024 * 1024},
            "shared_by_pid": {1: 40 * 1024 * 1024},
            "gpu_all_by_pid": {1: 62.7}, "threshold": 40})
        root = _tk.Tk()
        try:
            for width in (1046, 900, 722, 650):
                for w in root.winfo_children():
                    w.destroy()
                root.geometry(f"{width}x200")
                cards = _tk.Frame(root)
                cards.pack(fill="x", padx=gt._PANEL_PAD,
                           pady=(gt._PANEL_PAD, gt._BLOCK_GAP))
                for rows in (summary, busy):
                    cards.destroy()
                    cards = _tk.Frame(root)
                    cards.pack(fill="x", padx=gt._PANEL_PAD,
                               pady=(gt._PANEL_PAD, gt._BLOCK_GAP))
                    last = len(rows) - 1
                    for i, (lab, val, _c, _tip) in enumerate(rows):
                        cell = _tk.Frame(cards)
                        cell.pack(side="left", fill="x", expand=True,
                                  padx=(0, 0 if i == last else gt._CARD_GAP))
                        inner = _tk.Label(cell, text=lab)
                        inner.pack(anchor="w", padx=gt._CARD_PAD_X,
                                   pady=(gt._CARD_PAD_Y, gt._CARD_LABEL_GAP))
                        _tk.Label(cell, text=val).pack(
                            anchor="w", padx=gt._CARD_PAD_X,
                            pady=(0, gt._CARD_PAD_Y))
                root.update()
                for cell in cards.winfo_children():
                    # Label 的 winfo_reqwidth 不含它自己的 padx, 所以
                    # 不能直接和卡片比 —— 两边内边距要自己加上去。
                    for lb in cell.winfo_children():
                        need = lb.winfo_reqwidth() + 2 * gt._CARD_PAD_X
                        self.assertLessEqual(
                            need, cell.winfo_width(),
                            "窗口 %dpx 下卡片只有 %dpx, 文字 %r "
                            "加两边内边距要 %dpx: 内边距 %d 太大"
                            % (width, cell.winfo_width(),
                               lb.cget("text"), need,
                               gt._CARD_PAD_X))
        finally:
            root.destroy()

    def test_the_status_line_gap_matches_the_web_panel(self):
        u"""底部两行灰字的行间距, 托盘和 Web 得是同一个数。

        托盘原来是 pady=(0,1): 两行状态文字之间只空 1px, 几乎贴在一起,
        而 Web 面板 #hidden / #counters 写的是 margin:2px 0 0。
        改间距会多吃 1px, _STATUS_H 同步 51 -> 52, 不然第二行 Label
        会被压掉 1px。
        """
        import gpu_tray as gt
        import gpu_monitor as gm
        src = io.open(gpu_tray.__file__, encoding="utf-8").read()
        self.assertIn("_STATUS_LINE_GAP = 2", src,
                      "底部行间距不再是对齐 Web 的那个数了")
        self.assertIn("pady=(0, _STATUS_LINE_GAP)", src,
                      "第一行没用 _STATUS_LINE_GAP: 行距又退化成 1px")
        # Web 侧 #hidden{...margin:2px 0 0} 与 #counters{...margin:2px 0 0}
        for sel in ("#hidden{", "#counters{"):
            hit = re.search(re.escape(sel) + r"[^}]*margin:(\d+)px 0 0",
                            gm._PANEL_STYLE)
            self.assertIsNotNone(hit, "Web 面板 %s 的 margin 不见了" % sel)
            self.assertEqual(int(hit.group(1)), gt._STATUS_LINE_GAP,
                             "%s 的 margin 与托盘 %dpx 对不上"
                             % (sel, gt._STATUS_LINE_GAP))


    def test_the_spark_gap_matches_the_web_panel(self):
        u"""趋势图与下方区块的间距, 三面得是同一个数。

        原来是 pady=(0,0): 趋势图底边直接贴住底部状态行, 折线和那两行灰字
        之间一点空隙都没有, 而 Web 面板 .sparkwrap 是 margin:0 0 10px。
        同一个"近 30 分钟", 托盘里糊在字上、浏览器里空着 10px。
        间距不写进常量就没人守: 下次有人抄别处的 pady 又抄成 0 了。
        """
        import gpu_tray as gt
        import gpu_monitor as gm
        src = io.open(gpu_tray.__file__, encoding="utf-8").read()
        self.assertIn("pady=(0, _SPARK_GAP)", src,
                      "趋势图容器没用 _SPARK_GAP, 间距又退化成 0 了")
        self.assertIn("_SPARK_GAP = 10", src,
                      "_SPARK_GAP 不再是 10, 纵向预算和 Web 面板都对不上了")
        # Web 面板 .sparkwrap 的 margin:0 0 10px, 抠出来和托盘比
        hit = re.search(r"\.sparkwrap\{[^}]*margin:0 0 (\d+)px",
                        gm._PANEL_STYLE)
        self.assertIsNotNone(hit, "Web 面板 .sparkwrap 的 margin 不见了")
        self.assertEqual(int(hit.group(1)), gt._SPARK_GAP,
                         "托盘 %dpx / Web %spx: 同一个趋势图两种间距"
                         % (gt._SPARK_GAP, hit.group(1)))

class PanelColumnsRefitWhenTheWindowNarrows(unittest.TestCase):
    u"""面板窗口被拖窄之后, 表格列宽必须跟着重算(§191)。

    §189/§190 两轮把列宽收拾干净了: 默认列宽按内容量给, 存档列宽夹在
    区间里。但它们都只算了**建窗那一刻**的表格实占。

    §190 之后所有列都是 `stretch=False`(stretch 列的 width 会被容器改写,
    用户的拖动就永远不生效), 于是列宽成了定死的数。实测: 面板按默认
    1040 打开, 用户把窗口拖到 650 宽 —— name 仍是 593, **七列全被推出
    视口**:

    | 拖到 | 表格实占 | name | 超出视口的列 |
    |---|---|---|---|
    | 900 | 884 | 593 | smem, pref |
    | 722 | 706 | 593 | igpu, dgpu, dmem, smem, pref |
    | 650 | 634 | 593 | **pid, gpu, igpu, dgpu, dmem, smem, pref** |

    用户看到的是一张只有进程名的表 —— PID / GPU% / 内存全部消失, 而
    那正是这张表存在的理由。

    修法: name 列宽随表格实占现算(模块级 `_fit_name_column`), 并绑上
    `<Configure>` 让窗口尺寸一变就重算。

    与 ArchivedColumnWidthsStayOnScreen 的分工: 那条守**存档**越界(建窗
    那一刻的守恒), 这条守**窗口缩放**之后的守恒。
    """

    def _build(self, width=1040, widths=None):
        u"""真建一次面板, 返回 (root, win, tree)。

        `widths` 是要写进 panel_ui.json 的列宽存档(None = 不写存档文件,
        面板按默认布局打开)。不写这个文件的话存档那条路根本没被走到。
        """
        import json as _json
        import tkinter as _tk
        import gpu_tray as gt
        tmp = tempfile.mkdtemp(prefix="gpumig_p191_")
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = os.path.join(tmp, "config.json")
        with io.open(cfg, "w", encoding="utf-8") as fh:
            _json.dump({"threshold_percent": 40}, fh)
        if widths is not None:
            with io.open(os.path.join(tmp, "panel_ui.json"), "w",
                         encoding="utf-8") as fh:
                _json.dump({"geometry": gt._DEFAULT_GEOMETRY,
                            "topmost": False, "filter": "", "sort": {},
                            "widths": widths}, fh)
        root = _tk.Tk()
        root.withdraw()
        saved = (gt._FONT_UI, gt._UI_FILE, gt.pid_to_name)
        try:
            gt._rebuild_fonts()
            gt._apply_fluent_theme()
            gt.pid_to_name = lambda p: ("proc.exe", "C:/dir/proc.exe")
            snap = {"ts": 0, "pid_names": {123456: "proc.exe"},
                    "util_by_pid": {123456: 5.0},
                    "gpu_all_by_pid": {123456: 20.0},
                    "dgpu_util_by_pid": {123456: 20.0},
                    "shared_by_pid": {123456: 8 * 1048576},
                    "dedicated_by_pid": {123456: 64 * 1048576},
                    "summary": {}, "totals": {}, "conn": {}, "policy": {},
                    "disk": {}, "gpuinfo": {}, "session": {}, "history": []}
            app = object.__new__(gt.TrayApp)
            app._ui_root = root
            app._ui_windows = 0
            app.panel_open = False
            app.lock = threading.Lock()
            app._last_render_sig = None
            app.config_path = cfg
            app.sort_state = {"col": "auto", "desc": True}
            app.snapshot = snap
            app.filter_text = ""
            app._name_cache = {}
            app._name_ts = 0.0
            app._pref_cache = {}
            app._pref_ts = 0.0
            gt._UI_FILE = os.path.join(tmp, "panel_ui.json")
            app._panel_build()
            wins = [w for w in root.winfo_children()
                    if isinstance(w, _tk.Toplevel)]
            self.assertTrue(wins, "面板没建出来, 后面全是空转")
            win = wins[-1]
            win.geometry("%dx%d" % (width, gt._PANEL_MIN_H))
            for _ in range(10):
                root.update_idletasks()
            root.update()
            tree = next(c for c in win.pack_slaves()
                        if c.winfo_class() == "Treeview")
            self.assertTrue(tree.get_children(), "表格没刷出行")
            return root, win, tree
        finally:
            gt._FONT_UI, gt._UI_FILE, gt.pid_to_name = saved

    def test_narrowing_the_window_keeps_every_column_visible(self):
        u"""从 1040 一路拖到 650, 每一列都还在视口内。"""
        root, win, tree = self._build(1040)
        try:
            cols = tree.cget("columns")
            for width in (1040, 900, 722, 650):
                win.geometry("%dx%d" % (width, gt_h()))
                for _ in range(8):
                    root.update_idletasks()
                    root.update()
                tree_w = tree.winfo_width()
                kids = tree.get_children()
                for cid in cols:
                    box = tree.bbox(kids[0], cid)
                    self.assertIsNotNone(box, "%s 列拿不到 bbox" % cid)
                    self.assertLessEqual(
                        box[0] + box[2], tree_w,
                        "拖到 %d 宽时 %s 列右缘 %d 越出表格实占 %d: "
                        "用户只看得见进程名, 别的列全消失"
                        % (width, cid, box[0] + box[2], tree_w))
                total = sum(int(tree.column(c, "width")) for c in cols)
                self.assertLessEqual(
                    total, tree_w - 4,
                    "拖到 %d 宽时列宽合计 %d 超过表格实占 %d"
                    % (width, total, tree_w - 4))
                # 每列宽度都必须是**正数**: 守恒写成"从现值里减"时, 极端
                # 情况下会算出负宽度, 而负宽度恰好能让合计对上 —— 布局
                # 却是坏的(负宽的列画不出来)。
                for cid in cols:
                    w = int(tree.column(cid, "width"))
                    self.assertGreater(
                        w, 0,
                        "拖到 %d 宽时 %s 列宽 %d: 列宽不能是负数或零"
                        % (width, cid, w))
                # name 的下限(至少装得下"进程"这个列头)是**保证**给的:
                # 七列守恒时先给它留出 floor, 剩下的预算才由七列分。
                # 写成"从现值里减"的话, 整除的零头会让七列少让一点,
                # name 反而被挤到下限以下。
                import gpu_tray as _gt
                lo, _hi = _gt._col_width_limits()
                floor = lo.get("name", 28) if lo else 28
                self.assertGreaterEqual(
                    int(tree.column("name", "width")), floor,
                    "拖到 %d 宽时 name 列宽 %d 低于下限 %d: 七列守恒时"
                    "没给它留出位置" % (width,
                                        int(tree.column("name", "width")),
                                        floor))
        finally:
            root.destroy()

    def test_a_lopsided_archive_still_leaves_room_for_the_name(self):
        u"""七列的 slack 不一样大时, 也得给 name 留出它的下限。

        存档全填 5000 时七列被夹到同一个上限(lo + 配额), slack 一样大 ——
        两种守恒写法(按比例**重新分配**预算 / 从现值里**减**)结果相同,
        抓不出差别。所以要有一个 slack 不均匀的存档: pref 落在区间中间
        (120, 上下限是 108/148), 其余六列都贴上限。
        """
        import gpu_tray as gt
        cols = ("name", "pid", "gpu", "igpu", "dgpu", "dmem", "smem", "pref")
        widths = {c: 5000 for c in cols}
        widths["pref"] = 120
        root, win, tree = self._build(1040, widths)
        try:
            win.geometry("650x%d" % gt._PANEL_MIN_H)
            for _ in range(8):
                root.update_idletasks()
                root.update()
            lo, _hi = gt._col_width_limits()
            floor = lo.get("name", 28) if lo else 28
            name_w = int(tree.column("name", "width"))
            self.assertGreaterEqual(
                name_w, floor,
                "name 列宽 %d 低于下限 %d: 七列 slack 不均匀时守恒没收好"
                % (name_w, floor))
        finally:
            root.destroy()

    def test_the_name_column_shrinks_with_the_window(self):
        u"""name 列要真的跟着缩 —— 不缩就等于没重算。"""
        root, win, tree = self._build(1040)
        try:
            wide = int(tree.column("name", "width"))
            win.geometry("650x%d" % gt_h())
            for _ in range(8):
                root.update_idletasks()
                root.update()
            narrow = int(tree.column("name", "width"))
            self.assertLess(
                narrow, wide,
                "拖窄之后 name 列宽没变(%d): 余量没跟着让给别的列"
                % wide)
        finally:
            root.destroy()

    def test_widening_the_window_gives_the_space_back_to_the_name(self):
        u"""反过来也要跟着长 —— 窗口拉宽后余量还给进程名。"""
        root, win, tree = self._build(1040)
        try:
            win.geometry("650x%d" % gt_h())
            for _ in range(8):
                root.update_idletasks()
                root.update()
            narrow = int(tree.column("name", "width"))
            win.geometry("1040x%d" % gt_h())
            for _ in range(8):
                root.update_idletasks()
                root.update()
            wide = int(tree.column("name", "width"))
            self.assertGreater(
                wide, narrow,
                "拉宽之后 name 列宽没变(%d): 余量白扔了" % narrow)
        finally:
            root.destroy()

    def test_the_resize_handler_is_bound(self):
        u"""静态: 必须绑上 <Configure>, 否则只在建窗时算一次。"""
        import gpu_tray as gt
        body = inspect.getsource(gt.TrayApp._panel_build)
        self.assertIn('tree.bind("<Configure>"', body,
                      "表格没绑 <Configure>: 窗口尺寸变了不重算 name 列")


def gt_h():
    """面板的保底高度(测试里直接问模块, 不写死)。"""
    import gpu_tray as gt
    return gt._PANEL_MIN_H


class ProcessNamesGetAnEllipsisInsteadOfBeingCut(unittest.TestCase):
    u"""长进程名要被裁成省略号, 而不是硬切(§192)。

    §189 把列宽按内容量重排、§191 让列宽跟着窗口重算, 解决的都是
    "**列**在不在视口里"。剩下的是**文字**: 实测长进程名 232px, 在
    1040/900/722/650 四档窗宽下全部被裁。

    裁的方式是**硬切**(按正确顺序建面板后抓屏量墨迹: 超宽文字被
    Treeview 自己裁在列界内, 不会画到隔壁列里去), 用户看到的进程名
    是半个, 却查不出是哪半个, 也看不出它被截过。
    """

    def test_a_name_that_fits_is_left_alone(self):
        u"""装得下的名字不许被裁 —— 裁了就白裁。"""
        import gpu_tray as gt
        self.assertEqual(gt._clip_to_px("chrome.exe", 500), "chrome.exe")

    def test_a_name_that_does_not_fit_gets_an_ellipsis(self):
        u"""装不下的名字必须以省略号收尾。"""
        import gpu_tray as gt
        out = gt._clip_to_px("a" * 200, 100)
        self.assertTrue(out.endswith(u"…"),
                        u"长名字没有被省略号收尾: %r" % out)
        self.assertLess(len(out), 200)

    def test_the_result_fits_inside_the_budget(self):
        u"""裁完必须真的装得下 —— 这是这一轮的全部目的。"""
        import gpu_tray as gt
        for budget in (40, 80, 150, 300):
            out = gt._clip_to_px("VeryLongProcessName-" * 12, budget)
            self.assertLessEqual(
                gt._text_px(out), budget,
                u"裁完还是 %dpx, 超过预算 %d"
                % (gt._text_px(out), budget))

    def test_chinese_names_are_measured_in_pixels_not_characters(self):
        u"""中文一个字两个列宽, 拿字符数裁会差一倍。"""
        import gpu_tray as gt
        text = u"混" * 40
        out = gt._clip_to_px(text, 120)
        self.assertLessEqual(gt._text_px(out), 120)
        self.assertTrue(out.endswith(u"…"))

    def test_a_zero_budget_yields_nothing(self):
        u"""预算为 0 时不画字(而不是把整列清空成半个词)。"""
        import gpu_tray as gt
        self.assertEqual(gt._clip_to_px("chrome.exe", 0), "")

    def test_the_column_budget_leaves_room_for_the_cell_padding(self):
        u"""文字可用宽 = 列宽 - 左内边距 - 右安全余量。

        两侧不对称: 左内边距是实测的 10.7px, 右边 Treeview 自己会裁,
        只留 2px。按对称算会白扔 10px 的名字(实测墨迹能画到列右界前
        1px), 所以右余量**必须**比左留白小 —— 这条断言就是在钉这个
        不对称, 把它改成 0 或改成和左边一样大都得打红。
        """
        import gpu_tray as gt

        class _Tree:
            def column(self, col, what=None):
                return 100

        self.assertEqual(
            gt._tree_col_px(_Tree(), "name"),
            100 - gt._TREE_CELL_PAD_X - gt._TREE_CELL_PAD_RIGHT)
        self.assertGreater(gt._TREE_CELL_PAD_X, gt._TREE_CELL_PAD_RIGHT,
                           u"左留白必须大于右余量: 右边是 Treeview 自己"
                           u"在裁, 按对称留白会白扔一截名字")
        self.assertLessEqual(gt._TREE_CELL_PAD_RIGHT, 3,
                             u"右余量留太多, 名字尾巴会提前收省略号")
        self.assertEqual(gt._TREE_CELL_PAD_RIGHT, 2,
                         u"右余量被改过了: 实测 Treeview 会自己裁在列界内,"
                         u" 右边只该留 2px 防贴边切半笔")
        self.assertGreaterEqual(gt._TREE_CELL_PAD_X, 10,
                                u"左留白少于实测 10.7px, 第一个字会贴边")
        self.assertEqual(gt._TREE_CELL_PAD_X, 12,
                         u"左留白被改过了: 实测 10.7px, 取 12 留一点富余")

    def test_a_real_cell_draws_the_clipped_name_inside_the_column(self):
        u"""真建一次: 裁过的名字画出来不越过列右界, 也不浪费半列。"""
        import json as _json
        import tkinter as _tk
        import gpu_tray as gt
        tmp = tempfile.mkdtemp(prefix="gpumig_p192pad_")
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = os.path.join(tmp, "config.json")
        with io.open(cfg, "w", encoding="utf-8") as fh:
            _json.dump({"threshold_percent": 40}, fh)
        long_name = "VeryLongProcessNameForTesting-" * 4
        root = _tk.Tk()
        root.withdraw()
        saved = (gt._FONT_UI, gt._UI_FILE, gt.pid_to_name)
        try:
            gt._rebuild_fonts()
            gt._apply_fluent_theme()
            gt.pid_to_name = lambda p: (long_name, "C:/dir/%s" % long_name)
            snap = {"ts": 0, "pid_names": {123456: long_name},
                    "util_by_pid": {123456: 5.0},
                    "gpu_all_by_pid": {123456: 20.0},
                    "dgpu_util_by_pid": {123456: 20.0},
                    "shared_by_pid": {123456: 8 * 1048576},
                    "dedicated_by_pid": {123456: 64 * 1048576},
                    "summary": {}, "totals": {}, "conn": {}, "policy": {},
                    "disk": {}, "gpuinfo": {}, "session": {}, "history": []}
            app = object.__new__(gt.TrayApp)
            app._ui_root = root
            app._ui_windows = 0
            app.panel_open = False
            app.lock = threading.Lock()
            app._last_render_sig = None
            app.config_path = cfg
            app.sort_state = {"col": "auto", "desc": True}
            app.snapshot = snap
            app.filter_text = ""
            app._name_cache = {}
            app._name_ts = 0.0
            app._pref_cache = {}
            app._pref_ts = 0.0
            gt._UI_FILE = os.path.join(tmp, "panel_ui.json")
            app._panel_build()
            win = [w for w in root.winfo_children()
                   if isinstance(w, _tk.Toplevel)][-1]
            win.geometry("650x%d" % gt._PANEL_MIN_H)
            for _ in range(10):
                root.update_idletasks()
                root.update()
            tree = next(c for c in win.pack_slaves()
                        if c.winfo_class() == "Treeview")
            iid = tree.get_children()[0]
            shown = tree.item(iid, "values")[0]
            col_w = int(tree.column("name", "width"))
            budget = gt._tree_col_px(tree, "name")
            used = gt._text_px(shown)
            self.assertLessEqual(used, budget,
                                 u"裁完 %dpx 超过可用宽 %d" % (used, budget))
            # 不能被裁得太狠: 至少用掉可用宽的一半, 否则等于白扔列宽。
            self.assertGreater(used, budget * 0.5,
                               u"只用了可用宽的 %d/%d, 省略号收得太早"
                               % (used, budget))
            self.assertLessEqual(used, col_w,
                                 u"文字比整列还宽")
        finally:
            gt._FONT_UI, gt._UI_FILE, gt.pid_to_name = saved
            root.destroy()

    def test_an_unknown_column_is_not_guessed(self):
        u"""问不到列宽就返回 0, 调用方据此"不裁"。"""
        import gpu_tray as gt

        class _Tree:
            def column(self, col, what=None):
                raise KeyError(col)

        self.assertEqual(gt._tree_col_px(_Tree(), "name"), 0)

    def test_a_long_name_is_rendered_with_an_ellipsis(self):
        u"""真建一次面板: 长进程名在窄窗口下要带省略号。"""
        import json as _json
        import tkinter as _tk
        import gpu_tray as gt
        tmp = tempfile.mkdtemp(prefix="gpumig_p192_")
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = os.path.join(tmp, "config.json")
        with io.open(cfg, "w", encoding="utf-8") as fh:
            _json.dump({"threshold_percent": 40}, fh)
        long_name = "VeryLongProcessNameForTesting-" * 4
        root = _tk.Tk()
        root.withdraw()
        saved = (gt._FONT_UI, gt._UI_FILE, gt.pid_to_name)
        try:
            gt._rebuild_fonts()
            gt._apply_fluent_theme()
            gt.pid_to_name = lambda p: (long_name, "C:/dir/%s" % long_name)
            snap = {"ts": 0, "pid_names": {123456: long_name},
                    "util_by_pid": {123456: 5.0},
                    "gpu_all_by_pid": {123456: 20.0},
                    "dgpu_util_by_pid": {123456: 20.0},
                    "shared_by_pid": {123456: 8 * 1048576},
                    "dedicated_by_pid": {123456: 64 * 1048576},
                    "summary": {}, "totals": {}, "conn": {}, "policy": {},
                    "disk": {}, "gpuinfo": {}, "session": {}, "history": []}
            app = object.__new__(gt.TrayApp)
            app._ui_root = root
            app._ui_windows = 0
            app.panel_open = False
            app.lock = threading.Lock()
            app._last_render_sig = None
            app.config_path = cfg
            app.sort_state = {"col": "auto", "desc": True}
            app.snapshot = snap
            app.filter_text = ""
            app._name_cache = {}
            app._name_ts = 0.0
            app._pref_cache = {}
            app._pref_ts = 0.0
            gt._UI_FILE = os.path.join(tmp, "panel_ui.json")
            app._panel_build()
            wins = [w for w in root.winfo_children()
                    if isinstance(w, _tk.Toplevel)]
            win = wins[-1]
            win.geometry("650x%d" % gt._PANEL_MIN_H)
            for _ in range(10):
                root.update_idletasks()
                root.update()
            tree = next(c for c in win.pack_slaves()
                        if c.winfo_class() == "Treeview")
            kids = tree.get_children()
            self.assertTrue(kids, u"表格没刷出行")
            shown = tree.item(kids[0], "values")[0]
            self.assertTrue(
                shown.endswith(u"…"),
                u"窄窗口下长进程名没有被裁成省略号: %r" % shown)
            # 裁完必须真的比原名短, 且还在 name 列的宽度里。
            self.assertLess(len(shown), len(long_name))
            name_w = int(tree.column("name", "width"))
            self.assertLessEqual(
                gt._text_px(shown), name_w,
                u"裁完的名字 %dpx 还是超过 name 列宽 %d"
                % (gt._text_px(shown), name_w))
        finally:
            gt._FONT_UI, gt._UI_FILE, gt.pid_to_name = saved
            root.destroy()

    def test_the_tree_render_clips_the_name_column(self):
        u"""静态: 渲染链里必须有这一步, 否则 helper 写了也不生效。"""
        import gpu_tray as gt
        body = inspect.getsource(gt.TrayApp._refresh_tree)
        self.assertIn("_clip_to_px", body,
                      u"渲染链里没有裁名字: 长进程名还是会被硬切")
        self.assertIn("_tree_col_px", body,
                      u"渲染链没问 name 列的实际宽度: 裁的长度没依据")


class ProcessNamesFollowTheColumnWhenTheWindowShrinks(unittest.TestCase):
    u"""窗口拖窄之后, 名字必须跟着新列宽重裁(§192)。

    这一条守的是用户报的那个症状本身: **文字叠在一起**。

    插入行时裁的名字是按那一刻的列宽算的; 窗口拖窄之后列宽小了一圈,
    行里的名字还是老宽度裁出来的结果 —— 装不下, 而 Treeview 不做省略,
    装不下的尾巴直接画到隔壁列里去, 于是进程名和 PID / GPU% 叠在一起。

    修法两条腿:
      1. 重裁写回时不能用 tree.set(iid, "values", ...) —— ttk 的 set 把
         第二参当**列名**传下去("values" 不是列名), 抛 TclError:
         Invalid column index "values"; 异常被 except 吞了, 于是重裁
         看着跑了, 其实一个字都没改。必须用 item(values=...)。
      2. 原始名字要留着(pid -> 全名), 裁过一遍的名字再裁就找不回原文。
    """

    def _build(self, width=1040):
        u"""真建一次面板, 返回 (root, win, tree)。"""
        import json as _json
        import tkinter as _tk
        import gpu_tray as gt
        tmp = tempfile.mkdtemp(prefix="gpumig_p192r_")
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = os.path.join(tmp, "config.json")
        with io.open(cfg, "w", encoding="utf-8") as fh:
            _json.dump({"threshold_percent": 40}, fh)
        long_name = "VeryLongProcessNameForTesting-" * 4
        root = _tk.Tk()
        root.withdraw()
        saved = (gt._FONT_UI, gt._UI_FILE, gt.pid_to_name)
        try:
            gt._rebuild_fonts()
            gt._apply_fluent_theme()
            gt.pid_to_name = lambda p: (long_name, "C:/dir/%s" % long_name)
            snap = {"ts": 0, "pid_names": {123456: long_name},
                    "util_by_pid": {123456: 5.0},
                    "gpu_all_by_pid": {123456: 20.0},
                    "dgpu_util_by_pid": {123456: 20.0},
                    "shared_by_pid": {123456: 8 * 1048576},
                    "dedicated_by_pid": {123456: 64 * 1048576},
                    "summary": {}, "totals": {}, "conn": {}, "policy": {},
                    "disk": {}, "gpuinfo": {}, "session": {}, "history": []}
            app = object.__new__(gt.TrayApp)
            app._ui_root = root
            app._ui_windows = 0
            app.panel_open = False
            app.lock = threading.Lock()
            app._last_render_sig = None
            app.config_path = cfg
            app.sort_state = {"col": "auto", "desc": True}
            app.snapshot = snap
            app.filter_text = ""
            app._name_cache = {}
            app._name_ts = 0.0
            app._pref_cache = {}
            app._pref_ts = 0.0
            gt._UI_FILE = os.path.join(tmp, "panel_ui.json")
            app._panel_build()
            wins = [w for w in root.winfo_children()
                    if isinstance(w, _tk.Toplevel)]
            self.assertTrue(wins, u"面板没建出来")
            win = wins[-1]
            win.geometry("%dx%d" % (width, gt._PANEL_MIN_H))
            for _ in range(10):
                root.update_idletasks()
                root.update()
            tree = next(c for c in win.pack_slaves()
                        if c.winfo_class() == "Treeview")
            self.assertTrue(tree.get_children(), u"表格没刷出行")
            return root, win, tree
        finally:
            gt._FONT_UI, gt._UI_FILE, gt.pid_to_name = saved

    def test_the_name_never_overflows_into_the_next_column(self):
        u"""四档窗宽: name 列的右缘不得越过 pid 列的起点(不叠字)。"""
        import gpu_tray as gt
        for width in (1040, 900, 722, 650):
            root, win, tree = self._build(width)
            try:
                iid = tree.get_children()[0]
                nbox = tree.bbox(iid, "name")
                pbox = tree.bbox(iid, "pid")
                self.assertIsNotNone(nbox, u"name 列拿不到 bbox")
                self.assertIsNotNone(pbox, u"pid 列拿不到 bbox")
                self.assertLessEqual(
                    nbox[0] + nbox[2], pbox[0],
                    u"窗宽 %d: name 列右缘 %d 越过了 pid 列起点 %d, 字要叠上去了"
                    % (width, nbox[0] + nbox[2], pbox[0]))
            finally:
                root.destroy()

    def test_the_name_is_reclipped_to_the_new_column_width(self):
        u"""拖窄之后名字要真的变短, 而不是还留着老宽度那一版。"""
        import gpu_tray as gt
        root, win, tree = self._build(1040)
        try:
            iid = tree.get_children()[0]
            wide = tree.item(iid, "values")[0]
            win.geometry("650x%d" % gt._PANEL_MIN_H)
            for _ in range(10):
                root.update_idletasks()
                root.update()
            narrow = tree.item(iid, "values")[0]
            self.assertLess(
                len(narrow), len(wide),
                u"拖窄之后名字还是老长度: %r -> %r" % (wide, narrow))
            self.assertTrue(narrow.endswith(u"…"),
                            u"拖窄之后名字没收成省略号: %r" % narrow)
            avail = gt._tree_col_px(tree, "name")
            self.assertLessEqual(
                gt._text_px(narrow), avail,
                u"拖窄之后名字 %dpx 还是超过 name 列可用宽 %d"
                % (gt._text_px(narrow), avail))
        finally:
            root.destroy()


class ExcludingAProcessWritesItsRealName(unittest.TestCase):
    u""""永不迁移"写进名单的必须是**真名**, 不是单元格里那个裁过的短名(§192)。

    §192 之后单元格第 0 列存的是 "VeryLongProcessName…" 这种带省略号的
    显示文本。若右键菜单还拿它去调 _never_migrate, config.json 的
    exclude_processes 里就会出现一条永远匹配不上的假名字:

      - 监控侧比对是 x.lower() 精确匹配(gpu_monitor.py), 省略号不在
        真进程名里, 于是下一轮照样把该进程判成候选;
      - 用户在设置窗里看到一条从没见过的进程名, 也删不干净。

    所以名单必须按 pid 从 _full_names 取原文。
    """

    def _app(self, tmp):
        import gpu_tray as gt
        app = object.__new__(gt.TrayApp)
        app.config_path = os.path.join(tmp, "config.json")
        with io.open(app.config_path, "w", encoding="utf-8") as fh:
            fh.write(u'{"threshold_percent": 40}')
        app._full_names = {"4242": "VeryLongProcessNameForTesting.exe"}
        return app

    def _run_never_add(self, app, values):
        u"""走产品代码: _excluded_name 解析 -> _never_migrate 落盘。

        不在这里重抄一遍"取全名"的逻辑 —— 抄出来的替身会和产品一起
        改对, 守卫就永远打不红(§192 的变异验证抓到过)。
        """
        class _Tip:
            def __init__(self):
                self.text = None

            def config(self, text=None):
                self.text = text

        tip = _Tip()
        pname = app._excluded_name(values)
        if pname is not None:
            app._never_migrate(pname, tip)
        return tip

    def test_the_exclude_list_gets_the_untruncated_name(self):
        import json as _json
        import gpu_tray as gt
        tmp = tempfile.mkdtemp(prefix="gpumig_p192x_")
        self.addCleanup(shutil.rmtree, tmp, True)
        app = self._app(tmp)
        short = u"VeryLongProcessName…"
        tip = self._run_never_add(app, (short, "4242", "1.0%", "0.0%",
                                        "0.0%", "1", "1", ""))
        with io.open(app.config_path, encoding="utf-8") as fh:
            saved = _json.load(fh)
        names = [str(x) for x in saved.get("exclude_processes") or []]
        self.assertIn("VeryLongProcessNameForTesting.exe", names,
                      u"名单里没有真名: %r" % (names,))
        self.assertNotIn(short, names,
                         u"名单里写进了带省略号的显示名: %r" % (names,))
        self.assertIn("VeryLongProcessNameForTesting.exe", tip.text or u"",
                      u"提示里没写被加入的真名: %r" % (tip.text,))
        self.assertNotIn(u"…", tip.text or u"",
                         u"提示文案里带了省略号, 说明写进名单的是短名: %r"
                         % (tip.text,))

    def test_a_row_without_a_pid_is_never_added(self):
        u"""占位行(没有 pid)不许往名单里写东西。"""
        tmp = tempfile.mkdtemp(prefix="gpumig_p192y_")
        self.addCleanup(shutil.rmtree, tmp, True)
        app = self._app(tmp)
        self.assertIsNone(
            app._excluded_name((u"没有进程在占 GPU", "-", "-", "-",
                                "-", "-", "-", "-")),
            u"占位行被当成进程解析出了名字")

    def test_an_unknown_pid_falls_back_to_the_cell_text(self):
        u"""pid 查不到原文(缓存还没填)时, 退回单元格文本而不是空。"""
        import gpu_tray as gt
        tmp = tempfile.mkdtemp(prefix="gpumig_p192z_")
        self.addCleanup(shutil.rmtree, tmp, True)
        app = self._app(tmp)
        app._full_names = {}
        self.assertEqual(
            app._excluded_name(("fallback.exe", "9999", "-", "-",
                                "-", "-", "-", "-")),
            "fallback.exe")
        _ = gt


class HeaderTipsDoNotHijackDataRows(unittest.TestCase):
    u"""列头解释只该在**表头**弹, 数据行悬停要留给全名(§192)。

    Treeview 的列头没有独立控件, 只能在一个 <Motion> 里按坐标分发。
    上一版只查 identify_column, 于是鼠标停在数据格上也会弹列头那句
    "进程名"的解释 —— 用户想看被省略号截掉的全名, 得到的却是列释义。
    """

    def test_the_motion_handler_checks_the_region(self):
        import gpu_tray as gt
        body = inspect.getsource(gt._bind_tree_tip)
        self.assertIn("identify_region", body,
                      u"列头提示没按区域过滤: 数据行也会弹列头解释")
        self.assertIn('"heading"', body,
                      u"没有区分表头区")
        self.assertIn('"cell"', body,
                      u"数据格没有单独的处理分支")

    def test_a_motion_on_a_data_cell_does_not_show_the_header_text(self):
        u"""行为测试: 同一列, 表头弹解释, 数据格不弹解释(弹全名)。"""
        import tkinter as _tk
        import gpu_tray as gt

        root = _tk.Tk()
        root.withdraw()
        saved = gt._FONT_UI
        try:
            gt._apply_fluent_theme()
            tree = _tk.ttk.Treeview(root, columns=("name", "pid"),
                                    show="headings", height=4)
            tree.heading("name", text=u"进程")
            tree.column("name", width=200)
            tree.column("pid", width=60)
            tree.insert("", "end", iid="r0", values=(u"chrome.exe", "1234"))
            tree.pack()
            root.deiconify()
            for _ in range(8):
                root.update_idletasks()
                root.update()
            seen = []
            cell = gt._bind_tree_tip(
                tree, "name", u"进程名解释",
                cell_of=lambda vals: u"完整名字:" + vals[0])

            def _pump():
                for _ in range(6):
                    root.update_idletasks()
                    root.update()

            hx = tree.bbox("r0", "name")
            self.assertIsNotNone(hx, u"拿不到单元格 bbox")
            heading_y = 8
            tree.event_generate("<Motion>", x=hx[0] + 10, y=heading_y)
            _pump()
            seen.append(("heading", cell.get("pending")))
            cell["hide"]()
            # 数据行: y 落在第一行的 bbox 中间
            tree.event_generate("<Motion>", x=hx[0] + 10,
                                y=hx[1] + hx[3] // 2)
            _pump()
            seen.append(("cell", cell.get("pending")))
            self.assertEqual(seen[0][1], u"进程名解释",
                             u"表头上没弹列头解释: %r" % (seen[0][1],))
            self.assertEqual(seen[1][1], u"完整名字:chrome.exe",
                             u"数据格弹的还是列头解释/什么都没弹: %r"
                             % (seen[1][1],))
            self.assertNotEqual(seen[0][1], seen[1][1],
                                u"表头与数据格弹了同一句话, 区域没分流")
            cell["hide"]()
        finally:
            gt._FONT_UI = saved
            root.destroy()

    def test_the_name_column_is_given_a_cell_lookup(self):
        import gpu_tray as gt
        body = inspect.getsource(gt.TrayApp._panel_build)
        self.assertIn("cell_of", body,
                      u"名字列没挂全名查找: 悬停看不到被裁掉的那截")

    def test_the_cell_lookup_returns_the_full_name_not_the_cell_text(self):
        import gpu_tray as gt
        body = inspect.getsource(gt.TrayApp._panel_build)
        self.assertIn("_full_names", body,
                      u"全名查找没走 _full_names, 会把省略号当全名返回")


class ResizingDoesNotReclipOnEveryConfigure(unittest.TestCase):
    u"""拖动窗口会连发几十次 <Configure>: 不许每次都整表重写(§192/§181)。

    重裁本身必须发生(列宽变了, 名字要跟着变), 但只能在**宽度真的变了**
    时发生一次; 每来一次就清渲染闸, 等于把 §181 的"值没变就不重绘"
    整个废掉 —— 拖动时面板每秒整树重画。
    """

    def test_the_resize_hook_remembers_the_last_width(self):
        import gpu_tray as gt
        body = inspect.getsource(gt.TrayApp._panel_build)
        self.assertIn("_last_name_w", body,
                      u"resize 没记住上次列宽, 每次 Configure 都会重裁")
        self.assertIn("if cur_w == _last_name_w[0]", body,
                      u"没有「宽度没变就返回」的短路")

    def test_the_resize_hook_releases_the_render_gate(self):
        import gpu_tray as gt
        body = inspect.getsource(gt.TrayApp._panel_build)
        self.assertIn("_last_render_sig = None", body,
                      u"重裁后没放行下一轮整树重画, 其余列会停在旧帧")


class ArchivedColumnWidthsStayOnScreen(unittest.TestCase):
    u"""panel_ui.json 里存档的列宽不许把别的列推出视口(§190)。

    §189 修的是"默认列宽按内容量给"; 但存档的列宽是另一条路 —— 用户拖过
    之后存在 panel_ui.json, 下次开面板直接覆盖默认值。原来的读档只过滤
    "正整数", 于是两个极端都合法:

    | 存档 | 改前列宽合计 | 表格实占 | 后果 |
    |---|---|---|---|
    | name=5000 | 5427 | 1024 | **八列全部推到视口外** |
    | all=1 | 8 | 1024 | 七列压成 1px, 内容一个字都看不见 |

    实测 bbox(5000 那档): name 起 x=1、pid 起 x=5001, 而表格实占 1040 ——
    用户看到的是一张**空表**, 得横着拖很久才找得到数据。

    第二条缺陷同样重要: **用户拖动的 name 宽度从来没生效过**。ttk 的
    stretch 列 width 会被容器改写(实测: 请求 200 -> 实占 748), 所以 §189
    让 name 独占 stretch(True) 之后, 存档里的 name 宽度存了、记了, 下次
    开面板就被容器改回去。现在所有列 stretch=False, name 的宽度由收尾
    按「表格实占减去其余列」与「用户存的那个数」取小者现算。

    与 §189 那个类分工: 那条守**默认**列宽, 这条守**存档**列宽。
    """

    def _build(self, widths, width=1040):
        u"""真建一次面板(带 widths 存档), 返回 (root, win, tree)。"""
        import json as _json
        import tkinter as _tk
        import gpu_tray as gt
        tmp = tempfile.mkdtemp(prefix="gpumig_p190_")
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = os.path.join(tmp, "config.json")
        with io.open(cfg, "w", encoding="utf-8") as fh:
            _json.dump({"threshold_percent": 40}, fh)
        ui = os.path.join(tmp, "panel_ui.json")
        with io.open(ui, "w", encoding="utf-8") as fh:
            _json.dump({"geometry": "%dx%d" % (width, gt._PANEL_MIN_H),
                        "topmost": False, "filter": "", "sort": {},
                        "widths": widths}, fh)
        root = _tk.Tk()
        root.withdraw()
        saved = (gt._FONT_UI, gt._UI_FILE, gt.pid_to_name)
        try:
            gt._rebuild_fonts()
            gt._apply_fluent_theme()
            gt.pid_to_name = lambda p: ("proc.exe", "C:/proc.exe")
            snap = {"ts": 0, "pid_names": {1: "proc.exe"},
                    "util_by_pid": {1: 5.0},
                    "gpu_all_by_pid": {1: 20.0},
                    "dgpu_util_by_pid": {1: 20.0},
                    "shared_by_pid": {1: 8 * 1048576},
                    "dedicated_by_pid": {1: 64 * 1048576},
                    "summary": {}, "totals": {}, "conn": {}, "policy": {},
                    "disk": {}, "gpuinfo": {}, "session": {}, "history": []}
            app = object.__new__(gt.TrayApp)
            app._ui_root = root
            app._ui_windows = 0
            app.panel_open = False
            app.lock = threading.Lock()
            app._last_render_sig = None
            app.config_path = cfg
            app.sort_state = {"col": "auto", "desc": True}
            app.snapshot = snap
            app.filter_text = ""
            app._name_cache = {}
            app._name_ts = 0.0
            app._pref_cache = {}
            app._pref_ts = 0.0
            gt._UI_FILE = ui
            app._panel_build()
            wins = [w for w in root.winfo_children()
                    if isinstance(w, _tk.Toplevel)]
            self.assertTrue(wins, "面板没建出来, 后面全是空转")
            win = wins[-1]
            for _ in range(10):
                root.update_idletasks()
            root.update()
            tree = next(c for c in win.pack_slaves()
                        if c.winfo_class() == "Treeview")
            self.assertTrue(tree.get_children(), "表格没刷出行")
            return root, win, tree
        finally:
            gt._FONT_UI, gt._UI_FILE, gt.pid_to_name = saved

    def test_no_column_is_pushed_out_of_the_viewport(self):
        u"""四种越界存档 x 四档窗宽: 每一列都还看得见。"""
        cols = ("name", "pid", "gpu", "igpu", "dgpu", "dmem", "smem", "pref")
        for widths in ({"name": 5000}, {"name": 5000, "pid": 5000},
                       {c: 5000 for c in cols}, {c: 1 for c in cols}):
            for width in (1040, 900, 722, 650):
                root, win, tree = self._build(widths, width)
                try:
                    tw = tree.winfo_width()
                    for cid in tree.cget("columns"):
                        box = tree.bbox(tree.get_children()[0], cid)
                        self.assertIsNotNone(box, "%s 列拿不到 bbox" % cid)
                        self.assertLessEqual(
                            box[0] + box[2], tw,
                            "存档 %r / 窗宽 %d: %s 列右缘 %d 越出表格实占 %d"
                            % (widths, width, cid, box[0] + box[2], tw))
                finally:
                    root.destroy()

    def test_the_total_never_exceeds_the_table(self):
        u"""列宽合计不得超过表格实占(减 ttk 的 4px 边框)。"""
        cols = ("name", "pid", "gpu", "igpu", "dgpu", "dmem", "smem", "pref")
        for widths in ({}, {"name": 5000}, {c: 5000 for c in cols},
                       {c: 1 for c in cols}, {"name": 300, "pid": 300}):
            for width in (1040, 900, 722, 650):
                root, win, tree = self._build(widths, width)
                try:
                    total = sum(int(tree.column(c, "width"))
                                for c in tree.cget("columns"))
                    self.assertLessEqual(
                        total, tree.winfo_width() - 4,
                        "存档 %r / 窗宽 %d: 列宽合计 %d 超过表格实占 %d"
                        % (widths, width, total, tree.winfo_width() - 4))
                    # 列宽必须是正数: 负宽度恰好能让"合计"对上, 布局却
                    # 是坏的(负宽的列画不出来)。
                    for cid in tree.cget("columns"):
                        w = int(tree.column(cid, "width"))
                        self.assertGreater(
                            w, 0,
                            "存档 %r / 窗宽 %d: %s 列宽 %d, 不能是负数或零"
                            % (widths, width, cid, w))
                finally:
                    root.destroy()

    def test_a_saved_name_width_is_actually_honoured(self):
        u"""用户拖出来的 name 宽度必须真的生效。

        这是 §190 的第二条缺陷: ttk 的 stretch 列 width 会被容器改写, 所以
        §189 让 name 独占 stretch 之后, 存档的宽度存了也从没被用上。
        """
        for saved in (250, 400, 500):
            root, win, tree = self._build({"name": saved}, 1040)
            try:
                got = int(tree.column("name", "width"))
                self.assertEqual(
                    got, saved,
                    "存档的 name 宽度 %d 没生效(实占 %d): 用户拖了等于没拖"
                    % (saved, got))
            finally:
                root.destroy()

    def test_a_saved_name_width_is_capped_by_the_available_space(self):
        u"""存档的 name 宽度超过可用空间时取可用空间, 不把别的列挤出去。"""
        root, win, tree = self._build({"name": 5000}, 722)
        try:
            others = sum(int(tree.column(c, "width"))
                         for c in tree.cget("columns") if c != "name")
            room = tree.winfo_width() - 4 - others
            got = int(tree.column("name", "width"))
            self.assertLessEqual(
                got, room,
                "name 占 %d 超过可用 %d: 别的列被挤出视口" % (got, room))
        finally:
            root.destroy()

    def test_no_column_stretches(self):
        u"""没有列 stretch —— stretch 列的 width 会被容器改写, 存档失效。"""
        root, win, tree = self._build({"name": 400}, 1040)
        try:
            for cid in tree.cget("columns"):
                self.assertEqual(
                    int(tree.column(cid, "stretch")), 0,
                    "%s 列仍然 stretch: 它的 width 会被容器改写, "
                    "存档的列宽永远不生效" % cid)
        finally:
            root.destroy()

    def test_the_archive_is_clamped_when_read(self):
        u"""静态 + 函数级: 读档那一步就把越界值夹住, 不放行到布局里。

        真渲染那条能抓到"结果不对", 抓不到"是读档没夹还是收尾削的"。
        这条钉的是机制: 守恒发生在**读档**时, 收尾那一步只按真实窗宽补刀。
        """
        import tkinter as _tk
        import gpu_tray as gt
        # _col_width_limits 要量当前字体的像素, 需要一个活的 Tk root
        # (tkfont.Font(font=...) 没有 root 会抛)。单开一个隐藏的。
        probe = _tk.Tk()
        probe.withdraw()
        try:
            # 量字体与解析都要活着的 Tk root, 所以放在同一个 root 的
            # 生命周期里 —— destroy 之后再调, 量不到字体就返回空区间。
            lo, hi = gt._col_width_limits()
            self.assertTrue(lo and hi, "列宽区间没算出来")
            for cid in lo:
                self.assertLessEqual(lo[cid], hi[cid],
                                     "%s 的下限 %d 高于上限 %d"
                                     % (cid, lo[cid], hi[cid]))
            # 下限必须**来自内容量**: 写成 1 的话固定列能被压成一个像素,
            # 内容一个字都看不见(实测 all=1 那档)。下限至少要装得下列头。
            import tkinter.font as _tkfont
            font = _tkfont.Font(font=gt._FONT_UI)
            for cid in lo:
                if cid == "name":
                    continue
                header_px = font.measure(gm.COL_LABELS[cid])
                self.assertGreaterEqual(
                    lo[cid], header_px,
                    "%s 的下限 %d 装不下它的列头 %dpx: 固定列被压到"
                    "看不见内容" % (cid, lo[cid], header_px))
            # name 的上限必须来自"表格实占减去其余列": 写成 100000 的话
            # 一个 name=5000 的存档就能把其余七列全推出视口。
            tree_w = 1040 - 2 * gt._PANEL_PAD - 4
            others_lo = sum(v for c, v in lo.items() if c != "name")
            self.assertLessEqual(
                hi["name"], tree_w - others_lo + 7 * gt._COL_W_DRAG_QUOTA + 1,
                "name 的上限 %d 不受表格实占约束: 越界存档能把别的列"
                "推出视口" % hi["name"])
            # 越界值夹回区间内
            tree_w = 1040 - 2 * gt._PANEL_PAD - 4
            w = gt._resolve_col_widths({"name": 5000, "pid": 1},
                                       tree_w,
                                       gt._DEFAULT_COL_WIDTHS)
        finally:
            probe.destroy()
        self.assertLessEqual(w["name"], hi["name"],
                             "name=5000 没被夹回上限")
        self.assertGreaterEqual(w["pid"], lo["pid"],
                                "pid=1 没被夹回下限")
        # 总量守恒
        base = dict(gt._DEFAULT_COL_WIDTHS)
        base.update(w)
        self.assertLessEqual(sum(base.values()), tree_w,
                             "存档夹完总量仍超过表格实占")

    def test_the_layout_is_clamped_against_the_real_window_width(self):
        u"""静态: 按**真实**树宽现算 name 宽度这条机制不许消失。

        读档时守的是默认窗宽(1040)的账, 而用户可能开着 650 宽的窗 —— 那一档
        实测会漏: all=5000 在 650 宽下 pref 出视口。按真实树宽补刀才补得上。

        §191 把这段搬进了模块级的 `_fit_name_column`(因为它还得在窗口
        尺寸变化时重跑), 所以这里查的是那个 helper 而不是 `_panel_build`。
        """
        import gpu_tray as gt
        body = inspect.getsource(gt._fit_name_column)
        self.assertIn("tree.winfo_width()", body,
                      "不再按真实树宽算 name 的可用空间")
        self.assertIn("budget", body,
                      "不再按真实树宽给其余列守恒")
        self.assertIn('tree.column("name", width=width)', body,
                      "name 列宽度不再现算")
        # 而且建窗处必须真的调它, 还要绑上 <Configure>(§191: 窗口被拖窄
        # 之后要重算, 否则七列被推出视口)。
        pbody = inspect.getsource(gt.TrayApp._panel_build)
        self.assertIn("_fit_name_column(tree, cols", pbody,
                      "建窗时不再按真实树宽算 name 列")
        self.assertIn('tree.bind("<Configure>"', pbody,
                      "窗口尺寸变化时不再重算 name 列: 用户把面板拖窄, "
                      "七列会被推出视口(实测 650 宽下 pid..pref 全部出界)")


class TreeColumnWidthsFitTheirContent(unittest.TestCase):
    u"""表格列宽必须按内容量出来, 且余量只给进程名那一列(§189)。

    改前默认宽度是一个裸字典 `{"name":180, "pid":55, ..., "pref":160}`,
    没有任何守卫, 也没按内容量过。真渲染实测两处错配:

    | 列 | 改前默认 | 列头 px | 内容上界 px | 真正需要 |
    |---|---|---|---|---|
    | pref | **160** | 48 | **104**(PREF_HIGH_TEXT) | 116 |
    | dmem/smem | **75** 各 | 45 | 41(七位整数) | 57 |
    | pid | 55 | 18 | 41(七位) | 53 |
    | gpu/igpu/dgpu | 55 各 | 34 | 36("100.0%") | 48 |
    | name | 180 | 24 | 无上限(长进程名) | 剩下的全部 |

    `pref` 白占 44px, 而它多数行还是**空字符串**(只有设过独显首选项的进程
    才有字); 两个显存列各白占 18px。与此同时长进程名(实测 232px)在
    1040/900/722/650 四档窗宽下**全部被裁**。

    还有第二层: ttk 的 `stretch` 默认**每一列都是 True**, 窗口拉宽时余量
    按当前列宽按比例摊给所有列 —— 内容宽度恒定的 pid/百分比/显存跟着一起
    变胖, 而真正需要空间的 name 只分到其中一份。改前 1040 宽窗下 name 只有
    218px。固定列 `stretch=False` 之后它们一像素不缩不涨, 余量全归 name
    (实测 593/453/275/203)。

    与仓库既有取舍一致: 真 Tk 渲染 + 静态源码钉, 不引入外部依赖。
    """

    def _build(self, width=1040, name="proc.exe"):
        u"""真建一次面板并刷出一行, 返回 (root, win, tree)。

        快照要用 *_by_pid 字典(_refresh_tree 读的是那个, 不是 procs 列表);
        object.__new__ 绕过 __init__, _name_cache / _pref_cache 得自己补,
        否则 _safe_refresh 静默吞掉 AttributeError, 一行都刷不出来。
        """
        import json as _json
        import tkinter as _tk
        import gpu_tray as gt
        tmp = tempfile.mkdtemp(prefix="gpumig_p189_")
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = os.path.join(tmp, "config.json")
        with io.open(cfg, "w", encoding="utf-8") as fh:
            _json.dump({"threshold_percent": 40}, fh)
        root = _tk.Tk()
        root.withdraw()
        saved = (gt._FONT_UI, gt._UI_FILE, gt.pid_to_name)
        try:
            gt._rebuild_fonts()
            gt._apply_fluent_theme()
            gt.pid_to_name = lambda p: (name, "C:/dir/" + name)
            snap = {"ts": 0, "pid_names": {123456: name},
                    "util_by_pid": {123456: 5.0},
                    "gpu_all_by_pid": {123456: 100.0},
                    "dgpu_util_by_pid": {123456: 100.0},
                    "shared_by_pid": {123456: 64 * 1048576},
                    "dedicated_by_pid": {123456: 128 * 1048576},
                    "summary": {}, "totals": {}, "conn": {}, "policy": {},
                    "disk": {}, "gpuinfo": {}, "session": {}, "history": []}
            app = object.__new__(gt.TrayApp)
            app._ui_root = root
            app._ui_windows = 0
            app.panel_open = False
            app.lock = threading.Lock()
            app._last_render_sig = None
            app.config_path = cfg
            app.sort_state = {"col": "auto", "desc": True}
            app.snapshot = snap
            app.filter_text = ""
            app._name_cache = {}
            app._name_ts = 0.0
            app._pref_cache = {}
            app._pref_ts = 0.0
            gt._UI_FILE = os.path.join(tmp, "panel_ui.json")
            # 先设窗宽，再建面板：name 列宽依窗宽而定（stretch=False），
            # 必须在 _panel_build 里按真实窗宽算一次，否则窄窗下 name
            # 仍按 1040 的宽度固定，固定列 + name 就会超出表格实占。
            root.geometry("%dx%d" % (width, gt._PANEL_MIN_H))
            for _ in range(10):
                root.update_idletasks()
            app._panel_build()
            wins = [w for w in root.winfo_children()
                    if isinstance(w, _tk.Toplevel)]
            self.assertTrue(wins, "面板没建出来, 后面全是空转")
            win = wins[-1]
            for _ in range(10):
                root.update_idletasks()
            root.update()
            tree = next(c for c in win.pack_slaves()
                        if c.winfo_class() == "Treeview")
            self.assertTrue(tree.get_children(),
                            "表格一行都没刷出来, 列宽断言全是空转")
            return root, win, tree
        finally:
            gt._FONT_UI, gt._UI_FILE, gt.pid_to_name = saved

    def test_every_fixed_column_fits_its_header_and_content(self):
        u"""每个固定列都装得下自己的列头与最宽可能内容。"""
        import tkinter.font as _tkfont
        import gpu_tray as gt
        root, win, tree = self._build()
        try:
            font = _tkfont.Font(font=gt._FONT_UI)
            widest = {"pid": "1234567", "gpu": "100.0%", "igpu": "100.0%",
                      "dgpu": "100.0%", "dmem": "1048576", "smem": "1048576",
                      "pref": gm.PREF_HIGH_TEXT}
            for cid, sample in widest.items():
                want = max(font.measure(gm.COL_LABELS[cid]),
                           font.measure(sample))
                got = tree.column(cid, "width")
                self.assertGreater(
                    got, want,
                    "%s 列宽 %d 装不下所需 %d(列头 %r / 内容 %r)"
                    % (cid, got, want, gm.COL_LABELS[cid], sample))
        finally:
            root.destroy()

    def test_no_column_stretches(self):
        u"""所有列都不 stretch —— stretch=True 的列会被容器改写 width,
        存档的 name 宽度就永远不生效。"""
        import gpu_tray as gt
        root, win, tree = self._build()
        try:
            for cid in tree.cget("columns"):
                self.assertEqual(
                    int(tree.column(cid, "stretch")), 0,
                    "%s 列仍然 stretch: 它的 width 会被容器改写, "
                    "存档的 name 宽度就永远不生效" % cid)
        finally:
            root.destroy()


    def test_fixed_columns_do_not_move_when_the_window_resizes(self):
        u"""真渲染: 四档窗宽下固定列一像素不动, 差额全进 name。"""
        import gpu_tray as gt
        seen = {}
        for width in (1040, 900, 722, 650):
            root, win, tree = self._build(width)
            try:
                cols = tree.cget("columns")
                ws = {c: tree.column(c, "width") for c in cols}
                fixed = {c: w for c, w in ws.items() if c != "name"}
                if seen:
                    self.assertEqual(
                        fixed, seen,
                        "%d 宽窗下固定列宽变了: %r != %r"
                        % (width, fixed, seen))
                else:
                    seen = fixed
                self.assertEqual(
                    fixed, seen,
                    "%d 宽窗下固定列宽变了: %r != %r"
                    % (width, fixed, seen))
                # name 列吃掉全部剩余空间，固定列和 name 的总和不得超过
                # 表格实占（减 ttk 的 4px 边框）。
                self.assertLessEqual(
                    sum(ws.values()), tree.winfo_width() - 4,
                    "%d 宽窗下列宽合计 %d 超过表格实占 %d"
                    % (width, sum(ws.values()), tree.winfo_width() - 4))
            finally:
                root.destroy()

    def test_a_long_process_name_fits_at_the_default_width(self):
        u"""长进程名在默认窗宽下必须完整显示 —— 这是本轮的用户可见结果。"""
        import tkinter.font as _tkfont
        import gpu_tray as gt
        long_name = "SomeVeryLongApplicationProcessName.exe"
        root, win, tree = self._build(1040, long_name)
        try:
            font = _tkfont.Font(font=gt._FONT_UI)
            need = font.measure(long_name)
            got = tree.column("name", "width")
            self.assertGreaterEqual(
                got, need,
                "默认窗宽下 name 列 %dpx 装不下 %dpx 的进程名 %r"
                % (got, need, long_name))
        finally:
            root.destroy()

    def test_the_name_column_is_left_aligned(self):
        u"""进程名左对齐: 居中会让长短名字首字母参差, 扫一列名字眼睛要跳。"""
        root, win, tree = self._build()
        try:
            self.assertEqual(str(tree.column("name", "anchor")), "w",
                             "name 列不是左对齐")
            for cid in tree.cget("columns"):
                if cid != "name":
                    self.assertEqual(
                        str(tree.column(cid, "anchor")), "center",
                        "%s 列不是居中: 数字列居中才便于逐位比对" % cid)
        finally:
            root.destroy()

    def test_the_widths_come_from_named_constants(self):
        u"""静态: 默认宽度表不许再写裸数字。"""
        import gpu_tray as gt
        body = inspect.getsource(gt.TrayApp._panel_build)
        self.assertIn("defaults = dict(_DEFAULT_COL_WIDTHS)", body,
                      "列宽默认表又写回裸数字了")
        import inspect as _inspect
        src = _inspect.getsource(gt)
        for const in ("_COL_W_PID", "_COL_W_PCT", "_COL_W_MEM", "_COL_W_PREF"):
            self.assertTrue(hasattr(gt, const), "%s 常量不见了" % const)
            self.assertIn(const, src,
                          "%s 没有出现在 gpu_tray.py 里" % const)
        self.assertIn('stretch=False', body,
                      "不再只有 name 列 stretch")

    def test_no_fixed_column_hoards_space(self):
        u"""每个固定列都不许比"所需 + 留白上限"更宽 —— 囤的地该给进程名。

        只有 pref 那条上界守卫是不够的: 显存列退回 75(所需 45)时它照样绿,
        而那是本轮修掉的同一处浪费。这条把上界推广到**所有**固定列。

        留白上限取 _COL_PAD_X 的两倍: 左右各一份的宽松上界。超过它就不是
        "留白", 是在替一个内容宽度恒定的列囤地, 而那些像素 name 永远缺。
        """
        import tkinter.font as _tkfont
        import gpu_tray as gt
        root, win, tree = self._build()
        try:
            font = _tkfont.Font(font=gt._FONT_UI)
            widest = {"pid": "1234567", "gpu": "100.0%", "igpu": "100.0%",
                      "dgpu": "100.0%", "dmem": "1048576", "smem": "1048576",
                      "pref": gm.PREF_HIGH_TEXT}
            cap = 2 * gt._COL_PAD_X
            for cid, sample in widest.items():
                need = max(font.measure(gm.COL_LABELS[cid]),
                           font.measure(sample))
                got = tree.column(cid, "width")
                self.assertLessEqual(
                    got, need + cap,
                    "%s 列 %dpx 比所需 %dpx 宽出 %dpx(上限 %d): "
                    "内容宽度恒定的列囤地, 进程名那边永远缺"
                    % (cid, got, need, got - need, cap))
        finally:
            root.destroy()

    def test_the_pref_column_is_not_wider_than_its_only_text(self):
        u"""pref 列不许比它唯一可能的文案宽出一大截。

        改前 160px vs 文案 104px, 白占 56px —— 而多数行是空的。留白上限
        取 _COL_PAD_X 的两倍(左右各一份的宽松上界), 超过就是又在囤地。
        """
        import tkinter.font as _tkfont
        import gpu_tray as gt
        root, win, tree = self._build()
        try:
            font = _tkfont.Font(font=gt._FONT_UI)
            text_px = font.measure(gm.PREF_HIGH_TEXT)
            got = tree.column("pref", "width")
            self.assertLessEqual(
                got, text_px + 2 * gt._COL_PAD_X,
                "pref 列 %dpx 比文案 %dpx 宽出 %dpx: 多数行是空的, "
                "这些像素该给进程名"
                % (got, text_px, got - text_px))
        finally:
            root.destroy()


class PanelStopsAtTheRealWorkArea(unittest.TestCase):
    u"""面板下界必须用**真实工作区**, 不是"屏幕高减固定预留"(§193)。

    上一版写死 `_PANEL_TASKBAR_RESERVE = 80`(照 48px 任务栏 + 32 余量)。
    任务栏高度本身随 DPI 变(120dpi 下 60px, 175% 下约 84px), 于是这个
    数在两个方向都会错, 实测:

    | 任务栏 | 固定预留的上限 | 真实工作区底 | 差 |
    |---|---|---|---|
    | 60px(本机 120dpi) | 1000 | 1020 | 少 20px(白矮一截) |
    | 48px(800x600) | 520 | 552 | 少 32px |
    | 96px(平板模式) | 1000 | 984 | 多 16px(压任务栏) |
    | 120px(超大图标) | 1000 | 960 | 多 40px |

    多出来的那几 px 就是趋势图/状态行被任务栏盖住的那一截。
    """

    def _stub(self, area, phys_h):
        u"""把工作区与物理屏高**成对**替身。

        两个必须一起替: 换算比例 = 传入屏高 / 物理屏高, 只替工作区
        的话比例会拿真机的分母来算, 用例就跟着跑测试的机器变。
        """
        import gpu_tray as gt
        saved = (gt._screen_work_area, gt._physical_screen_h)
        gt._screen_work_area = lambda: area
        gt._physical_screen_h = lambda: phys_h

        def _restore():
            gt._screen_work_area, gt._physical_screen_h = saved
        self.addCleanup(_restore)

    def test_the_ceiling_comes_from_the_work_area(self):
        import gpu_tray as gt
        self._stub((0, 0, 1920, 984), 1080)
        self.assertEqual(gt._panel_ceiling(1080), 984,
                         u"上限没取工作区底边")

    def test_the_ceiling_falls_back_when_the_area_is_missing(self):
        import gpu_tray as gt
        self._stub(None, 1080)
        self.assertEqual(
            gt._panel_ceiling(1080), 1080 - gt._PANEL_TASKBAR_RESERVE,
            u"取不到工作区时没退回固定预留")

    def test_a_top_docked_taskbar_pushes_the_window_down(self):
        u"""任务栏停在屏幕顶部时, 窗口 y=0 会压住它。"""
        import gpu_tray as gt
        self._stub((0, 96, 1920, 1080), 1080)
        self.assertEqual(gt._panel_top(1080), 96,
                         u"上界没取工作区 top")
        out = gt._onscreen_geometry("1040x680+0+0", 1920, 1080)
        self.assertEqual(out, "1040x680+0+96",
                         u"停在顶部的任务栏被窗口盖住了: %r" % out)

    def test_a_window_taller_than_the_work_area_is_shortened(self):
        import gpu_tray as gt
        self._stub((0, 0, 1920, 984), 1080)
        out = gt._onscreen_geometry("1040x1050+0+0", 1920, 1080)
        self.assertEqual(out, "1040x984+0+0",
                         u"比工作区高的窗口没被收: %r" % out)

    def test_a_window_pushed_past_the_bottom_is_pulled_back(self):
        import gpu_tray as gt
        self._stub((0, 0, 1920, 984), 1080)
        out = gt._onscreen_geometry("1040x680+0+600", 1920, 1080)
        self.assertEqual(out, "1040x680+0+304",
                         u"贴底的窗口没被拉回工作区内: %r" % out)

    def test_the_no_taskbar_case_keeps_the_full_screen(self):
        u"""全屏(自动隐藏任务栏)时工作区就是整块屏, 不该白扣 80px。"""
        import gpu_tray as gt
        self._stub((0, 0, 1920, 1080), 1080)
        self.assertEqual(gt._panel_ceiling(1080), 1080,
                         u"工作区等于整屏时仍被扣了固定预留")

    def test_the_work_area_is_converted_when_the_scales_differ(self):
        u"""Tk 屏高 < 物理屏高时, 工作区要按同一比例换算。

        进程若没赶上在第一个 Tk 窗口之前声明 DPI 感知(被拒/老系统),
        Tk 报的屏高就小于物理屏高。不换算的话 1020 的上限会被塞进一个
        只有 864 高的 Tk 世界 —— 面板底部照样出屏。实测差 0.8 倍:
        1020 -> 816。
        """
        import gpu_tray as gt
        self._stub((0, 0, 1920, 1020), 1080)
        self.assertEqual(gt._panel_ceiling(864), 816,
                         u"物理工作区没换算到 Tk 图的尺度")
        self.assertEqual(gt._panel_top(864), 0,
                         u"top 也该跟着换算")

    def test_a_equal_scale_is_not_converted(self):
        u"""尺度一致时换算必须是恒等 —— 否则会引入取整误差。"""
        import gpu_tray as gt
        self._stub((0, 0, 1920, 1020), 1080)
        self.assertEqual(gt._panel_ceiling(1080), 1020,
                         u"尺度一致时不该换算")

    def test_a_degenerate_area_is_ignored(self):
        u"""工作区比上边还矮时当无效(别算出负上限)。"""
        import gpu_tray as gt
        self._stub((0, 500, 1920, 500), 1080)
        self.assertIsNone(gt._work_area_in_tk(1080),
                          u"退化工作区没被丢弃")
        self.assertEqual(
            gt._panel_ceiling(1080), 1080 - gt._PANEL_TASKBAR_RESERVE,
            u"退化工作区没退回固定预留")

    def test_the_reserve_constant_is_only_a_fallback(self):
        u"""固定预留只许在取不到工作区时用, 不许再直接参与计算。"""
        import gpu_tray as gt
        body = inspect.getsource(gt._panel_ceiling)
        self.assertIn("_work_area_in_tk", body,
                      u"上限没走工作区")
        self.assertIn("_PANEL_TASKBAR_RESERVE", body,
                      u"退化分支被删了: 取不到工作区时没有上限")
        onscreen = inspect.getsource(gt._onscreen_geometry)
        self.assertNotIn("screen_h - _PANEL_TASKBAR_RESERVE", onscreen,
                         u"_onscreen_geometry 还在自己算固定预留")
        build = inspect.getsource(gt.TrayApp._panel_build)
        self.assertIn("_panel_ceiling", build,
                      u"面板建窗收尾没走工作区上限")


class PanelFloorFollowsTheDpiScaling(unittest.TestCase):
    u"""面板保底高度必须跟着当前 DPI 缩放走, 不许写死默认档的账面(§188)。

    `_PANEL_MIN_H = 680` 是**默认缩放**下按各块请求高加出来的账面。而
    `tk scaling` 一变, 卡片/筛选栏/表头的请求高就跟着变, 680 就不够了 ——
    pack 从后声明的区块身上扣, 状态区首当其冲。真渲染实测(改前):

    | tk scaling | 状态区实占/请求 | 第二行 Label 实占/请求 |
    |---|---|---|
    | 1.335(本机 133%) | 52/52 | 22/22 |
    | 1.501(150%) | 52/52 | 22/22 |
    | **1.748(175%)** | **49/52** | **19/22** |
    | **2.000(200%)** | **42/52** | **12/22** |
    | **2.497(250%)** | **28/52** | **1/22** |

    175% / 200% 是 Windows 笔记本的常见档位, 不是构造场景。第二行
    "本次启动: 采样 N 轮 / 命中 M 次 / 迁移 K 个"是用户判断监控到底有没有
    在干活的唯一依据 —— 250% 下它只剩 1px, 等于没有。

    与 §14391ee 记的 630 那一档是同一个症状(状态区被压 48/52, 第二行下半截
    被切), 只是触发条件从"保底数字写小了"换成"缩放把内容放大了"。

    修法与两个对话框同源(§184/§187): 建窗收尾按 reqheight 现算一遍。
    但面板**只涨不收** —— 它可以拖大, 用户摆的尺寸算数; 也不越过 §182
    那道屏幕上界(宁可少几行表格, 不把底部搬出屏幕)。

    注意本类**不复用** PanelBlockGapBeatsTableRowGap._build: 那个 helper
    在建窗之后又 `win.geometry("1040x_PANEL_MIN_H")` 覆盖一次, 正好把现算
    的结果抹掉 —— 拿它量这件事永远是绿的。
    """

    def _build(self, scaling=None):
        u"""真建一次面板, **不覆盖**源码设好的 geometry。"""
        import json as _json
        import tkinter as _tk
        import gpu_tray as gt
        tmp = tempfile.mkdtemp(prefix="gpumig_p188_")
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = os.path.join(tmp, "config.json")
        with io.open(cfg, "w", encoding="utf-8") as fh:
            _json.dump({"threshold_percent": 40}, fh)
        root = _tk.Tk()
        root.withdraw()
        saved = (gt._FONT_UI, gt._UI_FILE, root.tk.call("tk", "scaling"))
        try:
            gt._rebuild_fonts()
            if scaling is not None:
                root.tk.call("tk", "scaling", scaling)
            procs = [{"pid": 1000 + i, "name": "proc%02d.exe" % i,
                      "igpu": 5.0, "dgpu": 20.0, "igpu_mem": 1048576,
                      "dgpu_mem": 64 * 1048576, "smem": 8 * 1048576,
                      "pref": 0, "adapter": "", "engine": ""}
                     for i in range(12)]
            app = object.__new__(gt.TrayApp)
            app._ui_root = root
            app._ui_windows = 0
            app.panel_open = False
            app.lock = threading.Lock()
            app._last_render_sig = None
            app.config_path = cfg
            app.sort_state = {"col": "auto", "desc": True}
            app.snapshot = {"ts": 0, "procs": procs, "summary": {},
                            "totals": {}, "conn": {}, "policy": {},
                            "disk": {}, "gpuinfo": {}, "session": {}}
            gt._UI_FILE = os.path.join(tmp, "panel_ui.json")
            app._panel_build()
            wins = [w for w in root.winfo_children()
                    if isinstance(w, _tk.Toplevel)]
            self.assertTrue(wins, "面板没建出来, 后面全是空转")
            win = wins[-1]
            for _ in range(10):
                root.update_idletasks()
            root.update()
            return root, win
        finally:
            gt._FONT_UI, gt._UI_FILE = saved[0], saved[1]
            try:
                root.tk.call("tk", "scaling", saved[2])
            except Exception:
                pass

    def test_no_block_is_squeezed_at_any_scaling(self):
        u"""五档缩放下, 每个区块都不许被 pack 压扁。"""
        for scaling in (1.0, 1.25, 1.5, 2.0, 2.5):
            root, win = self._build(scaling)
            try:
                for c in win.pack_slaves():
                    self.assertGreaterEqual(
                        c.winfo_height(), c.winfo_reqheight(),
                        "scaling=%.2f 下 %s 被压扁: 实占 %d < 请求 %d"
                        % (scaling, c.winfo_class(), c.winfo_height(),
                           c.winfo_reqheight()))
            finally:
                root.destroy()

    def test_both_status_lines_stay_full_height(self):
        u"""状态区那两行灰字在高 DPI 下也必须是完整高度。

        区块整体没被压不等于里面没被裁: Frame 锁了高度, 里面的 Label
        仍可能被 pack 压。这一条直接量到 Label 上 —— 用户看不见的是字,
        不是框。
        """
        import gpu_tray as gt
        for scaling in (1.0, 1.5, 1.75, 2.0, 2.5):
            root, win = self._build(scaling)
            try:
                bottom = win.pack_slaves()[-1]
                labs = bottom.pack_slaves()
                self.assertEqual(len(labs), 2,
                                 "状态区不是两行, 这条用例的前提变了")
                for idx, lab in enumerate(labs):
                    self.assertEqual(
                        lab.winfo_height(), lab.winfo_reqheight(),
                        "scaling=%.2f 下状态区第 %d 行被裁: 实占 %d < "
                        "请求 %d(那行是用户判断监控有没有在干活的依据)"
                        % (scaling, idx + 1, lab.winfo_height(),
                           lab.winfo_reqheight()))
                # 框高不许小于账面(低 DPI 下就是 52), 高 DPI 下按内容
                # 长 —— 钉死 == _STATUS_H 是错的, 那正是本轮修的东西。
                self.assertGreaterEqual(
                    bottom.winfo_height(), gt._STATUS_H,
                    "scaling=%.2f 下状态区高度 %d < _STATUS_H=%d"
                    % (scaling, bottom.winfo_height(), gt._STATUS_H))
                need = sum(lab.winfo_reqheight() for lab in labs) \
                    + gt._STATUS_LINE_GAP + gt._STATUS_BOTTOM_PAD
                self.assertGreaterEqual(
                    bottom.winfo_height(), need,
                    "scaling=%.2f 下状态区框高 %d 装不下两行所需的 %d"
                    % (scaling, bottom.winfo_height(), need))
            finally:
                root.destroy()

    def test_the_floor_grows_past_the_static_budget(self):
        u"""高 DPI 下窗高必须真的超过写死的 _PANEL_MIN_H。

        没有这条, 有人把现算改成"永远设成 _PANEL_MIN_H"也能让上面两条
        在低 DPI 下绿 —— 而高 DPI 那几档才是本轮修的东西。
        """
        import gpu_tray as gt
        root, win = self._build(2.5)
        try:
            self.assertGreater(
                win.winfo_height(), gt._PANEL_MIN_H,
                "250%% 缩放下窗高仍是 %d(== _PANEL_MIN_H): 保底没有跟着"
                "内容涨" % win.winfo_height())
            self.assertGreaterEqual(win.winfo_height(),
                                    win.winfo_reqheight())
        finally:
            root.destroy()

    def test_the_panel_recomputes_its_floor_in_code(self):
        u"""静态: 建窗收尾必须有按 reqheight 提升保底的循环。"""
        import gpu_tray as gt
        body = inspect.getsource(gt.TrayApp._panel_build)
        tail = body[body.find('root.protocol("WM_DELETE_WINDOW", on_close)'):]
        self.assertIn("winfo_reqheight()", tail,
                      "面板不再按内容现算保底高度: 高 DPI 下状态区会被裁")
        self.assertIn("_panel_ceiling", tail,
                      "现算没有尊重屏幕上界: 高 DPI 下会把底部顶出屏幕")
        self.assertIn("_work_area_in_tk", inspect.getsource(gt._panel_ceiling),
                      "上界又退回固定预留了: 任务栏高一点就会盖住底部(§193)")

    def test_the_recompute_respects_the_screen_ceiling(self):
        u"""现算不许把窗口顶过 §182 那道屏幕上界。

        高 DPI 下内容可以比屏幕还高(250% 时账面 800+), 无条件按 reqheight
        设窗高的话, 底部状态区又被搬到屏幕外 —— 与本轮修的症状一模一样,
        只是从"被 pack 压扁"换成"开在视口外"。两条规矩必须同时成立:
        装得下内容, 且整窗在屏内。

        真渲染 + 静态双钉: 静态那条抓"有人把 min() 钳制删了但本机屏幕
        恰好够高"; 真渲染那条量实际结果。
        """
        import gpu_tray as gt
        body = inspect.getsource(gt.TrayApp._panel_build)
        tail = body[body.find("need = -1"):]
        self.assertIn("_ceil = _panel_ceiling(_sh)", tail,
                      "现算没有算屏幕上界(或又退回固定预留了)")
        self.assertIn("_new = min(got, max(_ceil, _PANEL_MIN_H))", tail,
                      "现算没有把新窗高钳到屏幕上界: 高 DPI 下底部会开在"
                      "屏幕外(§182)")
        for scaling in (2.0, 2.5):
            root, win = self._build(scaling)
            try:
                _sw, _sh = gt._screen_size(root)
                ceiling = max(_sh - gt._PANEL_TASKBAR_RESERVE,
                              gt._PANEL_MIN_H)
                self.assertLessEqual(
                    win.winfo_height(), ceiling,
                    "scaling=%.2f 下窗高 %d 越过屏幕上界 %d"
                    % (scaling, win.winfo_height(), ceiling))
            finally:
                root.destroy()

    def test_the_panel_never_shrinks_a_user_sized_window(self):
        u"""只涨不收: 用户拖大过的窗口不许被现算缩回去。

        面板与两个对话框不同 —— 那两个不可拖, 窗高就该等于内容; 面板
        可以拖大, 用户摆的尺寸算数。写成无条件 geometry(reqheight) 的话,
        每次开面板都把用户拉高的窗口缩回一屏。

        这条只钉源码形状, 不做真渲染: 面板的窗高同时受 §182 那道
        屏幕上界钳制(屏高 - _PANEL_TASKBAR_RESERVE), 在本机 864 高的
        屏上"内容 + 200"必然越过上界, 量到的 845 是**钳制**的结果而不是
        "缩回用户尺寸" —— 拿它当判据会把两条正确的规矩判成互相矛盾。
        """
        import gpu_tray as gt
        body = inspect.getsource(gt.TrayApp._panel_build)
        tail = body[body.find("need = -1"):]
        self.assertIn("if cur and got > cur[1]:", tail,
                      "面板现算不再是只涨不收: 用户拖大的窗口会被缩回去")
        self.assertIn("_new > _h", tail,
                      "提升那一支没有方向判断: 会把窗口往小里设")


class PanelBlockGapBeatsTableRowGap(unittest.TestCase):
    u"""面板的区块间隙不许窄于表格自己的视觉行间隙(§177)。

    _BLOCK_GAP 从前是 4px, 而表格的视觉行间隙是 16px: 行高 _ROW_H=32,
    表格字体(_FONT_UI, Segoe UI Variable Text 9)的 linespace 实测 16px,
    文字在行里垂直居中, 相邻两行**文字**之间空着 16px。区块边界只有
    4px, 是最窄那条行边界的四分之一 —— 用户把「表格 -> 趋势图」读成表格
    又多了几行, 没有人会把它当成另一个区块的开始, 而那里确实换了控件
    类型(表格 -> 画布)。

    外部参照(反编译 AIDA64 Engineer 5.20 的二进制 DFM, 脱壳后 63 个窗体
    1986 个对象, 兄弟间隙全量统计见 HANDOFF §177): 窗体根级子控件之间的
    区块间隙与**同一窗体自己的行间隙相等**(比例 1.0)是常态 ——
    Form_CPUID 9/9、Form_CacheMemBenchSuite 25/25、Form_GPGPUBenchSuite
    15/15、Form_DRAMTimings 15/15; 唯一成规模的「内容区 -> 按钮行」形态
    (TTabControl -> TButton)量到 6px, 而那个程序的行间隙是 7px。也就是
    说 AIDA64 没有任何一处区块间隙小于自己的行间隙。我们改前是 4/16 =
    0.25, 是全程序最难看的一处。

    取值 16 = 行距的一半(_ROW_H // 2), 与 _FORM_BLOCK_GAP 同一个数:
    不是不巧相等, 是同一把尺的同一个输出 —— _ROW_H 与 _FORM_ROW_PITCH
    都是 32。写成 15 或 17 都是按感觉调数, 行高一改这个数必须跟着走。

    趋势图 -> 状态区那一处**不在**这条契约里: 它是 _SPARK_GAP(10), 对着
    Web 面板的 .sparkwrap{margin:0 0 10px}, 有自己的跨面参照
    (TrayPanelStatusFloor.test_the_spark_gap_matches_the_web_panel 盯着)。
    """

    def _build(self):
        u"""真建一次面板, 返回 (root, win)。"""
        import json as _json
        import tkinter as _tk
        import gpu_tray as gt
        tmp = tempfile.mkdtemp(prefix="gpumig_p177_")
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = os.path.join(tmp, "config.json")
        with io.open(cfg, "w", encoding="utf-8") as fh:
            _json.dump({"threshold_percent": 40, "game_processes": [],
                        "exclude_processes": []}, fh)
        root = _tk.Tk()
        root.withdraw()
        saved_font = gt._FONT_UI
        saved_ui = gt._UI_FILE
        try:
            gt._rebuild_fonts()
            procs = [{"pid": 1000 + i, "name": "proc%02d.exe" % i,
                      "igpu": 5.0, "dgpu": 20.0, "igpu_mem": 1048576,
                      "dgpu_mem": 64 * 1048576, "smem": 8 * 1048576,
                      "pref": 0, "adapter": "", "engine": ""}
                     for i in range(12)]
            app = object.__new__(gt.TrayApp)
            app._ui_root = root
            app._ui_windows = 0
            app.panel_open = False
            # §181 的周期刷新闸(_panel_render_due)过 self.lock 读快照、
            # 拿 self._last_render_sig 比签名: 生产里两个都由 __init__ 给,
            # object.__new__ 绕过了 __init__ 就得自己补。少任何一个, 面板
            # 都会建到一半被 AttributeError 拆掉, 这里一个 Toplevel 都摸不到。
            app.lock = threading.Lock()
            app._last_render_sig = None
            app.config_path = cfg
            app.sort_state = {"col": "auto", "desc": True}
            app.snapshot = {"ts": 0, "procs": procs, "summary": {},
                            "totals": {}, "conn": {}, "policy": {},
                            "disk": {}, "gpuinfo": {}, "session": {}}
            gt._UI_FILE = os.path.join(tmp, "panel_ui.json")
            app._panel_build()
            win = [w for w in root.winfo_children()
                   if isinstance(w, _tk.Toplevel)][-1]
            win.geometry(gt._DEFAULT_GEOMETRY)
            for _ in range(10):
                root.update_idletasks()
            root.update()
            return root, win
        finally:
            gt._FONT_UI = saved_font
            gt._UI_FILE = saved_ui

    def _blocks(self, win):
        u"""顶层 pack 子件 [(class, y, h)], 按 pack 顺序。

        用 pack_slaves() 而不是 winfo_children(): 后者按叠放序返回, 而且
        趋势图 Canvas 与它的容器 spark_box 几何完全一样(y/高/宽都一样) ——
        靠几何去重会把两个一起滤掉(互相包含), 量出来只剩 4 个区块。
        pack_slaves() 只列直接 slave, 容器里头的 Canvas 压根不在列表里。
        """
        return [(c.winfo_class(), c.winfo_y(), c.winfo_height())
                for c in win.pack_slaves()]

    def _canvas(self, win):
        u"""整棵树里那个趋势图画布(面板只有一个 Canvas)。"""
        stack = list(win.winfo_children())
        while stack:
            c = stack.pop(0)
            if c.winfo_class() == "Canvas":
                return c
            stack.extend(c.winfo_children())
        return None

    def test_the_gap_is_nailed_down_in_code(self):
        u"""静态: 区块间隙 = 行距的一半, 且与表单的区块间隙同数。

        比例是正文: 行高一改这个数必须跟着走。与 _FORM_BLOCK_GAP 相等这
        件事单独钉 —— §176 当时钉的是"表单必须大于面板的 4px"(防回退成
        两边一个 4), §177 把面板也提到半个行距之后两边同数; 现在回退成
        两个不同的数(表单 16 / 面板 12)同样当场红。
        """
        import gpu_tray as gt
        self.assertTrue(hasattr(gt, "_ROW_H"), "表格行高没有命名常量了?")
        self.assertEqual(
            gt._BLOCK_GAP * 2, gt._ROW_H,
            "_BLOCK_GAP=%d 不是 _ROW_H=%d 的一半: 区块间隙必须跟着行高走"
            % (gt._BLOCK_GAP, gt._ROW_H))
        self.assertEqual(
            gt._BLOCK_GAP, gt._FORM_BLOCK_GAP,
            "_BLOCK_GAP=%d 与 _FORM_BLOCK_GAP=%d 不是一个数: _ROW_H 与"
            "_FORM_ROW_PITCH 同为 32(全程序一把尺), 一半只有一个"
            % (gt._BLOCK_GAP, gt._FORM_BLOCK_GAP))

    def test_the_block_gaps_beat_the_table_row_gap(self):
        u"""真渲染: 三处区块间隙都不窄于表格的视觉行间隙。

        表格的视觉行间隙不拿写死的数: 从活着的 Tk 里量 _FONT_UI 的
        linespace, 行高减它就是文字之间的空隙 —— 字体一换这条跟着变。
        区块间隙从顶层 pack 子件的实测 y/高度逐段相减, 不数引用处。
        """
        import tkinter.font as _tkfont
        import gpu_tray as gt
        root, win = self._build()
        try:
            blocks = self._blocks(win)
            self.assertGreaterEqual(
                len(blocks), 5,
                "顶层区块应该至少有 5 个(卡片/筛选栏/表格/趋势图/状态区),"
                "实际 %d 个: %s" % (len(blocks), blocks))
            gaps = [b[1] - (a[1] + a[2]) for a, b in zip(blocks, blocks[1:])]
            font = _tkfont.Font(root=root, font=gt._FONT_UI)
            linespace = int(font.metrics("linespace"))
            row_gap = gt._ROW_H - linespace
            self.assertGreater(
                row_gap, 0,
                "表格行高 %d 不大于字体 linespace %d: 行距这把尺塌了"
                % (gt._ROW_H, linespace))
            # 前三处是 _BLOCK_GAP; 第四处是 _SPARK_GAP(自己的跨面参照)
            self.assertEqual(
                gaps[:3], [gt._BLOCK_GAP] * 3,
                "前三处区块间隙 %s 不恒等于 _BLOCK_GAP=%d"
                % (gaps[:3], gt._BLOCK_GAP))
            for i, got in enumerate(gaps[:3]):
                self.assertGreaterEqual(
                    got, row_gap,
                    "第 %d 处区块间隙 %dpx 窄于表格的视觉行间隙 %dpx"
                    "(行高 %d - linespace %d): 区块边界读不出来, 用户会把"
                    "下一个区块当成这个区块又多了几行"
                    % (i, got, row_gap, gt._ROW_H, linespace))
        finally:
            root.destroy()

    def test_the_window_floor_covers_the_bigger_block_gaps(self):
        u"""保底高度装得下三处 16px 的区块间隙, 趋势图与状态区不满血就红。

        §177 把三处区块间隙各涨 12px, 账面 640 -> 676。_PANEL_MIN_H 按
        老的账面/保底之差(4px)留成 680。这条在真渲染下量: 底部状态区被
        pack 压扁正是历史上那个坑(470 实测压成 1px)。
        """
        import gpu_tray as gt
        root, win = self._build()
        try:
            blocks = self._blocks(win)
            # 趋势图画布是 pack 在 spark_box 里头的, 不在顶层子件里 ——
            # 所以它按"哪个 Frame 装着一个 Canvas"找, 不按类名找。
            spark = self._canvas(win)
            self.assertIsNotNone(spark, "趋势图画布没建出来")
            self.assertEqual(
                spark.winfo_height(), gt._SPARK_H,
                "趋势图实测 %dpx, 需求 %dpx: 保底高度 %d 装不下三处 16px "
                "的区块间隙" % (spark.winfo_height(), gt._SPARK_H,
                                gt._PANEL_MIN_H))
            self.assertEqual(
                blocks[-1][2], gt._STATUS_H,
                "底部状态区实测 %dpx, 需求 %dpx: 保底高度 %d 装不下三处 "
                "16px 的区块间隙" % (blocks[-1][2], gt._STATUS_H,
                                     gt._PANEL_MIN_H))
        finally:
            root.destroy()


class TrayPanelCardGeometry(unittest.TestCase):
    u"""汇总卡的纵向内边距: 上下必须一样, 且必须等于 Web 面板那个数。

    §159 之前托盘卡片是 pady=(5, _CARD_LABEL_GAP) / pady=(0, 5 -
    _CARD_LABEL_GAP): 标签离卡顶 5px、数值离卡底 3px, 同一张卡两种留白,
    而 Web 面板 .card{padding:9px 16px} 是上下各 9px —— 托盘这边一张卡比
    浏览器里矮 10px。两处注释还都写着"早就按 9px 对齐了", 账面对不上,
    正是这个项目最恨的那类。

    外部样本: 反编译 AIDA64 Engineer 5.20(Delphi, 二进制 DFM 窗体资源)
    那个 790x503 的结果窗体, 内容区四边内边距是同一个数(7px), 没有哪
    一边是另算的。上下对称不是审美偏好, 是成熟工具的通例。

    五条分别守: 与 Web 同数(纵向内边距、横向 gap 各一条)、上下对称、
    _CARD_H 的账面等于实测、相邻卡片的实测间隔等于 _CARD_GAP。
    """

    def _cards(self, root, rows):
        u"""按 _panel_build 同样的 pack 方式搭一行汇总卡。"""
        import tkinter as _tk
        import gpu_tray as gt
        cards = _tk.Frame(root, bg=gt._BG)
        cards.pack(fill="x", padx=gt._PANEL_PAD, pady=(gt._PANEL_PAD, gt._BLOCK_GAP))
        last = len(rows) - 1
        out = []
        for i, (lab, val, cls, _tip) in enumerate(rows):
            cell = _tk.Frame(cards, bg=gt._PANEL_BG, highlightthickness=1,
                             highlightbackground=gt._LINE)
            cell.pack(side="left", fill="x", expand=True,
                      padx=(0, 0 if i == last else gt._CARD_GAP))
            lb = _tk.Label(cell, text=lab, bg=gt._PANEL_BG, fg=gt._MUTED,
                           font=gt._FONT_UI)
            lb.pack(anchor="w", padx=gt._CARD_PAD_X,
                    pady=(gt._CARD_PAD_Y, gt._CARD_LABEL_GAP))
            v = _tk.Label(cell, text=val, bg=gt._PANEL_BG,
                          fg=gt._heat_color(cls), font=gt._FONT_UI_BOLD)
            v.pack(anchor="w", padx=gt._CARD_PAD_X,
                   pady=(0, gt._CARD_PAD_Y))
            out.append((cell, lb, v))
        root.update()
        return out

    def test_the_card_vertical_padding_matches_the_web_panel(self):
        u"""卡片的上下内边距必须和 Web 面板 .card{padding:9px 16px} 同数。

        这条以前不存在: 标签间距和左右内边距都各有守卫, 唯独纵向没有,
        于是 5/3 与 9/9 的分歧可以一直藏着, 而注释还自称已经对齐。
        """
        import gpu_tray as gt
        import gpu_monitor as gm
        src = io.open(gpu_tray.__file__, encoding="utf-8").read()
        self.assertIn("_CARD_PAD_Y = ", src,
                      "卡片纵向内边距没有常量, 又回到裸数字了")
        hit = re.search(r"\.card\{[^}]*padding:(\d+)px (\d+)px",
                        gm._PANEL_STYLE)
        self.assertIsNotNone(hit, "Web 面板 .card 的 padding 不见了")
        top, side = int(hit.group(1)), int(hit.group(2))
        self.assertEqual(top, gt._CARD_PAD_Y,
                         "托盘上下 %dpx / Web %dpx: 汇总卡两种高度"
                         % (gt._CARD_PAD_Y, top))
        self.assertEqual(side, gt._CARD_PAD_X,
                         "托盘左右 %dpx / Web %dpx: 汇总卡两种宽度"
                         % (gt._CARD_PAD_X, side))
        # 上下必须是同一个数: 只和 Web 对齐还不够, 5/5 仍然是自己不对称
        for shape in ("pady=(_CARD_PAD_Y, _CARD_LABEL_GAP)",
                      "pady=(0, _CARD_PAD_Y)"):
            self.assertIn(shape, src,
                          "卡片里找不到 %s: 上下内边距又不对称了" % shape)

    def test_the_card_padding_is_symmetric_top_and_bottom(self):
        u"""按真渲染量: 标签离卡顶 == 数值离卡底, 且都含那 1px 边框。"""
        import tkinter as _tk
        import gpu_tray as gt
        import gpu_monitor as gm
        root = _tk.Tk()
        try:
            cells = self._cards(root, gm.panel_summary({}))
            for cell, lb, val in cells:
                top = lb.winfo_y()
                bottom = cell.winfo_height() - (val.winfo_y()
                                                + val.winfo_height())
                self.assertEqual(top, bottom,
                                 "卡片上下内边距不对称: 上 %d / 下 %d"
                                 % (top, bottom))
                self.assertEqual(top, 1 + gt._CARD_PAD_Y,
                                 "上内边距 %dpx: 1px highlight 边框加 "
                                 "_CARD_PAD_Y=%d 应该是 %d"
                                 % (top, gt._CARD_PAD_Y,
                                    1 + gt._CARD_PAD_Y))
                gap = val.winfo_y() - (lb.winfo_y() + lb.winfo_height())
                self.assertEqual(gap, gt._CARD_LABEL_GAP,
                                 "标签与数值之间 %dpx, Web .card b 的 "
                                 "margin-top 是 %dpx"
                                 % (gap, gt._CARD_LABEL_GAP))
        finally:
            root.destroy()

    def test_the_card_height_matches_its_parts(self):
        u"""_CARD_H 的账面必须等于实测卡片高度。

        这个数只服务 _PANEL_MIN_H 的纵向预算: 账面矮一点, pack 就把趋势图
        和底部两行状态压掉一截(§14391ee 记过 48px 那回)。所以字号、内边距
        一改, 这里必须当场红, 并提示去同步 _PANEL_MIN_H。
        """
        import tkinter as _tk
        import gpu_tray as gt
        import gpu_monitor as gm
        root = _tk.Tk()
        try:
            cells = self._cards(root, gm.panel_summary({}))
            for cell, lb, val in cells:
                parts = (2 + 2 * gt._CARD_PAD_Y + lb.winfo_height()
                         + gt._CARD_LABEL_GAP + val.winfo_height())
                self.assertEqual(cell.winfo_height(), parts,
                                 "卡片实测 %dpx, 按 2px 边框 + 2x%d 内边距 "
                                 "+ 标签 %d + 间距 %d + 数值 %d 算出来是 %d"
                                 % (cell.winfo_height(), gt._CARD_PAD_Y,
                                    lb.winfo_height(), gt._CARD_LABEL_GAP,
                                    val.winfo_height(), parts))
                self.assertEqual(cell.winfo_height(), gt._CARD_H,
                                 "卡片实测 %dpx 而 _CARD_H=%d: 同步它, "
                                 "并跟着同步 _PANEL_MIN_H 的账面"
                                 % (cell.winfo_height(), gt._CARD_H))
        finally:
            root.destroy()

    def test_the_card_gap_matches_the_web_panel(self):
        u"""卡片之间的横向间距必须和 Web 面板 .cards{gap:8px} 同数。

        这条以前不存在: 标签间距、上下内边距、左右内边距都各有跨面对照的守卫,
        唯独卡片之间的横向 gap 是裸 8 —— pack 那句写作
        padx=(0, 0 if i == last else 8), 既没有名字也说不出来历。于是 Web 那边
        把 .cards 的 gap 一改, 托盘这边六张卡的疏密会悄悄分家, 而没有任何
        测试看得见。
        """
        import gpu_tray as gt
        import gpu_monitor as gm
        src = io.open(gpu_tray.__file__, encoding="utf-8").read()
        self.assertIn("_CARD_GAP = ", src,
                      "卡片横向间距没有常量, 又回到裸数字了")
        hit = re.search(r"\.cards\{[^}]*gap:(\d+)px", gm._PANEL_STYLE)
        self.assertIsNotNone(hit, "Web 面板 .cards 的 gap 不见了")
        gap = int(hit.group(1))
        self.assertEqual(gap, gt._CARD_GAP,
                         "托盘卡片间距 %dpx / Web %dpx: 六张卡的疏密对不上"
                         % (gt._CARD_GAP, gap))
        self.assertIn("padx=(0, 0 if i == last else _CARD_GAP)", src,
                      "pack 那句没用 _CARD_GAP: 横向间距又是裸数字了")

    def test_the_card_gap_is_what_the_render_shows(self):
        u"""按真渲染量: 相邻两张卡的间隔就是 _CARD_GAP。

        上面那条只证明源码里写了常量, 这条证明常量没有说谎 —— 量出来的间隔
        和 _CARD_GAP 不相等, 说明 pack 那句的写法(或者 expand/fill 的组合)
        已经和常量的含义对不上了。
        """
        import tkinter as _tk
        import gpu_tray as gt
        import gpu_monitor as gm
        root = _tk.Tk()
        try:
            cells = self._cards(root, gm.panel_summary({}))
            self.assertGreaterEqual(len(cells), 2, "汇总卡少于两张, 量不出间隔")
            for a, b in zip(cells, cells[1:]):
                space = b[0].winfo_x() - (a[0].winfo_x() + a[0].winfo_width())
                self.assertEqual(space, gt._CARD_GAP,
                                 "相邻卡片之间 %dpx, 而 _CARD_GAP=%d"
                                 % (space, gt._CARD_GAP))
        finally:
            root.destroy()


class NormalizePerAdapter(unittest.TestCase):
    """normalize_total 按适配器归一: 独显忙不许把核显的读数压小。

    老实现把**所有进程**(不分显卡)的利用率加成一个总和, 超过 100% 就
    全体乘同一个系数。本机实测独显侧总和 166.5% + 核显侧 105.5% =
    272.6%, 于是整表被乘 0.367: 面板上手写着 30.35% 的进程, 任务管理器
    里是 82.8%; 更糟的是迁移阈值拿的也是缩水后的数, 该迁的进程一个都不迁。
    核显和独显是两块卡, 各算各的账才说得通。
    """

    IGPU = "00000000_000135EF"
    DGPU = "00000000_00013A83"
    TICKS = 10_000_000        # 1 秒 = 1e7 个 100ns
    # 独显侧两台机器在跑(90% + 80%), 核显侧只有两台轻的(30% + 20%)
    BUSY = [(111, IGPU, 0.30), (222, IGPU, 0.20),
            (333, DGPU, 0.90), (444, DGPU, 0.80)]
    QUIET = [(111, IGPU, 0.40), (222, IGPU, 0.30), (333, DGPU, 0.60)]

    def setUp(self):
        self._sleep = gm.time.sleep
        self._pdh = gm.pdh
        self._expand = gm.expand_counter_paths
        self._raw = gm._pdh_read_raw
        gm.time.sleep = lambda _s: None
        gm.pdh = type("P", (), {n: (lambda *a, **kw: 0) for n in
                                ("PdhOpenQueryW", "PdhAddCounterW",
                                 "PdhCollectQueryData", "PdhCloseQuery")})()

    def tearDown(self):
        gm.time.sleep = self._sleep
        gm.pdh = self._pdh
        gm.expand_counter_paths = self._expand
        gm._pdh_read_raw = self._raw

    @staticmethod
    def _path(pid, luid):
        """实例名和 PDH 真实吐出来的一模一样: luid 两段各自带 0x。"""
        hi, lo = luid.split("_")
        return (r"\GPU Engine(pid_%d_luid_0x%s_0x%s_phys_0_eng_0_engtype_3D)"
                r"\Utilization Percentage" % (pid, hi, lo))

    def _install(self, engines):
        """engines: [(pid, luid, 窗口内忙碌秒数)]; 忙碌秒数 = 利用率/100。"""
        paths = [self._path(pid, luid) for pid, luid, _b in engines]
        gm.expand_counter_paths = (
            lambda spec: list(paths) if "Utilization" in spec else [])
        reads = iter([(0, 0)] * len(engines)
                     + [(int(b * self.TICKS), self.TICKS)
                        for _p, _l, b in engines])
        gm._pdh_read_raw = lambda _h: next(reads)

    def _usage(self, **kw):
        return gm.collect_gpu_sample(**kw)[0]

    def test_the_integrated_card_is_left_alone_when_the_discrete_one_is_busy(self):
        """独显侧总和早超过 100%, 核显侧 50% 却一个数都不该动。"""
        self._install(self.BUSY)
        usage = self._usage(normalize=True)
        self.assertEqual(usage[(111, self.IGPU, 0)], 30.0)
        self.assertEqual(usage[(222, self.IGPU, 0)], 20.0)

    def test_each_adapter_is_normalized_against_its_own_sum(self):
        """独显侧 90/80 总和 170 -> 缩到 100; 占比不变。"""
        self._install(self.BUSY)
        dgpu = [v for (p, l, _ph), v in self._usage(normalize=True).items()
                if l == self.DGPU]
        self.assertEqual(len(dgpu), 2)
        self.assertAlmostEqual(sum(dgpu), 100.0, places=6)
        self.assertAlmostEqual(dgpu[0] / dgpu[1], 9.0 / 8.0, places=6)

    def test_the_scale_factor_matches_the_adapter_it_belongs_to(self):
        """同一份采样里两块卡各用自己的系数, 不再共用一个。"""
        self._install(self.BUSY)
        usage = self._usage(normalize=True)
        self.assertAlmostEqual(usage[(333, self.DGPU, 0)], 90.0 * 10 / 17,
                               places=6)
        self.assertAlmostEqual(usage[(444, self.DGPU, 0)], 80.0 * 10 / 17,
                               places=6)
        self.assertAlmostEqual(usage[(111, self.IGPU, 0)], 30.0, places=6)

    def test_nothing_is_rescaled_when_every_adapter_stays_under_100(self):
        """两块卡都没超: normalize=True 也必须是恒等变换。"""
        self._install(self.QUIET)
        # 忙碌秒数 0.40/0.30/0.60 -> 40%/30%/60%, 一块卡都没超 100%
        self.assertEqual(sorted(self._usage(normalize=True).values()),
                         [30.0, 40.0, 60.0])

    def test_normalize_off_keeps_the_task_manager_numbers(self):
        """默认关闭: 单进程读数一个数都不动, 90% 就是 90%。"""
        self._install(self.BUSY)
        usage = self._usage()
        self.assertEqual(usage[(333, self.DGPU, 0)], 90.0)
        self.assertEqual(usage[(444, self.DGPU, 0)], 80.0)

    def test_the_monitor_loop_still_forwards_the_flag_to_the_sampler(self):
        """归一化只发生在采样器里: 循环必须还把它按配置传进去。"""
        with io.open(gm.__file__, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn('normalize=cfg.get("normalize_total", False)', src)


class ListWindowFollowsConfig(unittest.TestCase):
    """--list 的采样窗口要跟 config 的 interval_seconds 一致。

    PDH 读的是"窗口内引擎忙了多久 / 墙上时间": 窗口只看 1 秒而面板看满
    一个周期, 同一个进程在两边能差出数倍(实测 pid 1380: 1s 读 83.2%,
    3s 只读 28.0%)。命令行是诊断用的, 更得跟面板说同一件事。
    """

    NAMES = {1: ("a.exe", r"D:\a.exe"), 2: ("b.exe", r"D:\b.exe")}

    def setUp(self):
        self._collect = gm.collect_gpu_sample
        self._names = gm.pid_to_name
        self._luid = gm.luid_to_name
        self.seen = []
        usage = {(1, "L0", 0): 40.0, (2, "L0", 0): 5.0}
        index = {("L0", 0): None}

        def fake_collect(allowed_luids=None, normalize=False, window=None):
            self.seen.append(window)
            return usage, {}, {}, index

        gm.collect_gpu_sample = fake_collect
        gm.pid_to_name = self.NAMES.get
        gm.luid_to_name = {"L0": "Test GPU"}.get

    def tearDown(self):
        gm.collect_gpu_sample = self._collect
        gm.pid_to_name = self._names
        gm.luid_to_name = self._luid

    def _run(self, cfg=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            gm.cmd_list(cfg)
        return out.getvalue()

    def test_the_table_is_sampled_over_the_configured_interval(self):
        self._run({"interval_seconds": 5})
        # 最后一次采样是占用表, 它必须用满一个配置周期
        self.assertEqual(self.seen[-1], 5.0)

    def test_the_enumeration_pass_does_not_wait_a_full_window(self):
        """枚举只要实例清单, 等满一个窗口纯属白等。"""
        self._run({"interval_seconds": 30})
        self.assertEqual(self.seen[0], gm._WINDOW_MIN)

    def test_no_config_falls_back_to_one_second(self):
        self._run()
        self.assertEqual(self.seen[-1], 1.0)

    def test_a_broken_interval_falls_back_to_one_second(self):
        self._run({"interval_seconds": "abc"})
        self.assertEqual(self.seen[-1], 1.0)
        self._run({"interval_seconds": 0})
        self.assertEqual(self.seen[-1], gm._WINDOW_MIN)

    def test_the_header_says_which_window_it_used(self):
        """窗口决定了这些数字的含义, 得在表头旁边说出来。"""
        text = self._run({"interval_seconds": 7})
        self.assertIn("\u7a97\u53e3 7 \u79d2", text)
        self.assertIn("interval_seconds", text)

    def test_one_shot_commands_read_the_config_before_listing(self):
        """main() 得把配置喂给 cmd_list, 否则窗口永远是默认那 1 秒。"""
        with io.open(gm.__file__, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("cmd_list(load_config(args.config))", src)
        self.assertNotIn("        cmd_list()", src)


class OutputEncodingGuard(unittest.TestCase):
    """stdout/stderr 重定向时也得是 UTF-8, 且不许被一个 emoji 打断。

    控制台这条路 Windows 按 PEP 528 走 UTF-8, 没事; 但 `--list > out.txt`
    或别的程序捕捉输出时, Python 换成当前代码页(cp936): 进程名里进了
    emoji 或生偏字就 UnicodeEncodeError, 整张表扔在半道上。
    """

    class _FakeStream:
        def __init__(self):
            self.calls = []

        def reconfigure(self, **kw):
            self.calls.append(kw)

    def test_both_streams_are_switched_to_utf8(self):
        out, err = self._FakeStream(), self._FakeStream()
        with mock.patch.object(sys, "stdout", out), \
                mock.patch.object(sys, "stderr", err):
            gm.ensure_utf8_output()
        self.assertEqual(out.calls, [{"encoding": "utf-8",
                                      "errors": "backslashreplace"}])
        self.assertEqual(out.calls, err.calls)

    def test_a_windowed_frozen_process_has_nothing_to_reconfigure(self):
        """pythonw 下 stdout 是 None, 这也是唯一允许的形状。"""
        with mock.patch.object(sys, "stdout", None), \
                mock.patch.object(sys, "stderr", None):
            gm.ensure_utf8_output()      # 不许抛

    def test_a_stream_without_reconfigure_is_left_alone(self):
        """io.StringIO 之类没有 reconfigure: 跳过, 不是崩。"""
        with mock.patch.object(sys, "stdout", io.StringIO()):
            gm.ensure_utf8_output()

    def test_a_dead_stream_does_not_take_the_command_down(self):
        broken = self._FakeStream()

        def boom(**_kw):
            raise ValueError("underlying buffer detached")
        broken.reconfigure = boom
        with mock.patch.object(sys, "stdout", broken):
            gm.ensure_utf8_output()      # 接管不了的流, 不强求

    def test_main_switches_encoding_before_anything_prints(self):
        with io.open(gm.__file__, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("def main():\n    ensure_utf8_output()", src)

    def test_a_redirected_survives_a_process_name_no_code_page_has(self):
        """子进程真跑一遍: cp936 的表达不了的字符也不能让命令死掉。"""
        code = ("import sys; sys.path.insert(0, %r);"
                "import gpu_monitor as gm;"
                "gm.ensure_utf8_output();"
                "print('\U0001F600 \u82f9\u679c \uD83D\uDE00')" % os.getcwd())
        env = dict(os.environ, PYTHONIOENCODING="cp936", PYTHONUTF8="0")
        r = subprocess.run([sys.executable, "-X", "utf8", "-c", code],
                           cwd=os.getcwd(), env=env, capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        # 出去的字节是 UTF-8: 中文原样, emoji 也还在(不是问号也不是乱码)
        got = r.stdout.decode("utf-8").replace("\r\n", "\n")
        self.assertEqual(got,
                         "\U0001F600 \u82f9\u679c \U0001F600\n")


class TrayRowZebraStriping(unittest.TestCase):
    """托盘表格的隔行浅色: 奇数行垫一层浅底, 长列表扫读不串行。

    整表同一种深底时, 横向读数容易串行, 热度色再把几行染红之后更明显。
    隔行是一个只设 background 的 tag, 和只设 foreground 的热度 tag 叠在
    同一行上, 各管一头: 换底色不会洗掉热度色, 换热度色也不会掀掉条纹。
    """

    def setUp(self):
        import gpu_tray
        self.tray = gpu_tray
        self.app = object.__new__(gpu_tray.TrayApp)
        self.app.sort_state = {"col": "gpu", "desc": True}
        self.app.filter_text = ""
        self.app.lock = threading.Lock()
        self.app._name_cache = {}
        self.app.snapshot = None
        self.rows = []
        self.saved = gpu_tray.pid_to_name
        gpu_tray.pid_to_name = lambda _pid: None

    def tearDown(self):
        self.tray.pid_to_name = self.saved

    class _Tree:
        """只记 insert 的 values 和 tags。"""

        def __init__(self, sink):
            self.sink = sink

        def delete(self, *_items):
            self.sink.append(("delete", _items, None))

        def insert(self, _parent, _pos, values=None, tags=None):
            self.sink.append(("insert", values, tags))

        def get_children(self):
            return ()

    class _Label:
        def config(self, text=None, fg=None):
            pass

    @staticmethod
    def _snap(util):
        snap = {"util_by_pid": {}, "gpu_all_by_pid": {},
                "dgpu_util_by_pid": {}, "shared_by_pid": {},
                "dedicated_by_pid": {}, "igpu_luids": [0], "dgpu_luids": []}
        for pid, gpu_all in util.items():
            snap["gpu_all_by_pid"][pid] = gpu_all
            snap["dedicated_by_pid"][pid] = 64 * 1024 * 1024
        return snap

    def _prepare(self, names):
        self.app._pid_name = lambda pid: names[pid]
        self.app._pref_of = lambda _p: False
        self.app._gpu_name = lambda luid: f"gpu{luid}"

    def _tags(self):
        return [tags for kind, _v, tags in self.rows if kind == "insert"]

    def _refresh(self):
        self.app._refresh_tree(self._Tree(self.rows), self._Label())

    def test_every_other_row_gets_the_alt_background(self):
        """隔行从第一行起算: 下标偶数保持表格底, 奇数才垫浅底。"""
        util = {100: 90.0, 200: 70.0, 300: 40.0, 400: 10.0}
        self.app.snapshot = self._snap(util)
        self._prepare({p: f"p{p}.exe" for p in util})
        self._refresh()
        self.assertEqual(self._tags(),
                         [("hot",), ("hot", "rowalt"),
                          ("warm",), ("cool", "rowalt")],
                         "四行热度是 hot/hot/warm/cool, 只有奇数行带隔行 tag")

    def test_the_alt_tag_never_washes_out_the_heat_colour(self):
        """隔行 tag 只管背景: 每行第一个 tag 必须还是热度类。"""
        util = {100: 90.0, 200: 70.0, 300: 40.0, 400: 10.0}
        self.app.snapshot = self._snap(util)
        self._prepare({p: f"p{p}.exe" for p in util})
        self._refresh()
        want = ["hot", "hot", "warm", "cool"]
        for idx, tags in enumerate(self._tags()):
            self.assertEqual(tags[0], want[idx],
                             "第 %d 行的热度被隔行 tag 顶掉了" % idx)
            self.assertEqual(list(tags[1:]),
                             [self.tray._ROW_ALT_TAG] if idx % 2 else [],
                             "第 %d 行的隔行 tag 不对" % idx)

    def test_filtered_rows_restart_the_stripes_from_the_top(self):
        """筛选后剩下的行从第一行重新隔行, 不沿用筛选前的下标。

        沿用旧下标的话, 筛掉第一行会让整表条纹错位半行, 看着像渲染错了。
        这里留下的两行原本排在第 3、第 5 位, 重启后应当是无条纹 + 有条纹。
        """
        util = {100: 90.0, 200: 70.0, 350: 40.0, 400: 20.0, 550: 10.0}
        self.app.snapshot = self._snap(util)
        self._prepare({100: "a.exe", 200: "b.exe", 350: "c.exe",
                       400: "d.exe", 550: "e.exe"})
        self.app._set_filter("5")
        self._refresh()
        self.assertEqual([v[0] for kind, v, _t in self.rows
                          if kind == "insert"], ["c.exe", "e.exe"])
        self.assertEqual(self._tags(), [("warm",), ("cool", "rowalt")],
                         "筛选后剩下的行要从头开始隔行")

    def test_every_heat_colour_still_clears_aa_on_the_alt_row(self):
        """隔行底比表格底亮一半, 热度色叠上去不能掉到 AA 以下。

        实测: _FG 10.88 / hot 5.33 / warm 8.08 / cool 7.56, 最紧的 hot
        也有 5.33:1。这是将来换底色时的刹车: 再亮一档 hot 就跌破 4.5。
        """
        for cls, color in self.tray._HEAT_COLOR.items():
            ratio = _wcag_contrast(color, self.tray._ROW_ALT_BG)
            self.assertGreaterEqual(
                ratio, 4.5,
                "热度 %r 的 %s 在隔行底 %s 上只有 %.2f:1"
                % (cls, color, self.tray._ROW_ALT_BG, ratio))

    def test_the_alt_row_is_far_enough_from_the_table_background(self):
        """两底亮度差太小的条纹等于没画, 反而像脏屏。

        Fluent 的分层方向跟主题走: 浅色主题里隔行底比表格底**暗**一档
        (白 -> #f1f1f1, 约 10%), 深色主题里比表格底**亮**一档(#2d2d2d ->
        #343434, 约 26%)。所以阈值按当前主题的方向取, 不再永远要求
        "更亮" —— 那样浅色主题下这条会永远红, 或者干脆没人跑浅色。
        """
        base = _wcag_luminance(self.tray._PANEL_BG)
        alt = _wcag_luminance(self.tray._ROW_ALT_BG)
        self.assertNotEqual(self.tray._ROW_ALT_BG, self.tray._PANEL_BG,
                            "隔行底和表格底同一个色, 条纹白画")
        light = self.tray._PALETTE is self.tray._FLUENT_LIGHT
        delta = (alt - base) / base * 100
        if light:
            # 白底上 #f1f1f1 只有约 10% 的差, 阈值定 6%: 再小就看不出
            self.assertLessEqual(delta, -6.0,
                                 "浅色主题里隔行要更暗, 现在只差 %.0f%%" % delta)
        else:
            self.assertGreaterEqual(delta, 25.0,
                                     "隔行底只比表格底亮 %.0f%%, 肉眼分不出来"
                                     % delta)

    def test_the_alt_tag_is_registered_background_only(self):
        """注册隔行 tag 时写 foreground, 会把整片条纹的热度色洗成灰。"""
        body = inspect.getsource(self.tray.TrayApp._panel_build)
        m = re.search(r"tag_configure\(\s*_ROW_ALT_TAG[^)]*\)", body)
        self.assertIsNotNone(m, "隔行 tag 没有在 _panel_build 里注册")
        self.assertIn("background=", m.group(0), "隔行 tag 要设背景")
        self.assertNotIn("foreground", m.group(0),
                         "前景是热度 tag 的地盘, 隔行 tag 不许碰")


class TrayPanelUiIsolation(unittest.TestCase):
    """跑测试不许冲掉仓库里那份真实的 panel_ui.json。

    `TraySingleInterpreter` 只把 config.json 指到临时目录，_UI_FILE 还指着
    仓库里那一份；而 `test_closing_a_window_frees_the_slot` 会真的走一遍
    `on_close`，于是每跑一遍全套测试，列宽/筛选词/排序列/置顶就被替身数据
    覆盖：列宽全是替身 `tree.column` 的返回值，geometry 是替身 `Toplevel`
    的返回值。用户自己的面板布局没有任何恢复办法，属于"跑测试顺手毁数据"。

    这条用例把两件事钉死：用例跑的时候 `_UI_FILE` 必须在临时目录里；
    跑完之后模块级的 `_UI_FILE` 和磁盘上那份都要原样不动。
    """

    def test_closing_the_panel_writes_only_inside_the_temp_dir(self):
        import gpu_tray
        real = gpu_tray._UI_FILE
        had = os.path.exists(real)
        with open(real, "rb") as f:
            before = f.read()

        case = TraySingleInterpreter("test_closing_a_window_frees_the_slot")
        case.setUp()
        try:
            self.assertTrue(case.gt._UI_FILE.startswith(case.dir),
                            "_UI_FILE 还指着仓库: %s" % case.gt._UI_FILE)
            self.assertNotEqual(case.gt._UI_FILE, real,
                               "关窗会往这个路径写布局, 不能是仓库那份")
        finally:
            case.tearDown()

        self.assertEqual(gpu_tray._UI_FILE, real, "_UI_FILE 没被还原")
        if had:
            with open(real, "rb") as f:
                self.assertEqual(f.read(), before,
                                 "跑测试把仓库里的 panel_ui.json 改写了")

    def test_the_state_file_still_lives_next_to_the_exe(self):
        """目录隔离归隔离, 真跑起来还是要落在 exe 旁边(读的是同一份)。

        比的是 `_EXE_DIR` —— 套件顶层把 `gpu_tray._DIR` 指去了临时目录(见
        TrayDebugLogIsolation), 而 `_UI_FILE` 是 import 时按真实目录算好的,
        两者本来就该不同; 这条要守的是"默认状态文件与 import 时同目录"。
        """
        import gpu_tray
        self.assertTrue(gpu_tray._UI_FILE.endswith("panel_ui.json"))
        self.assertEqual(os.path.dirname(gpu_tray._UI_FILE), _EXE_DIR)


class TrayPanelGeometryGuard(unittest.TestCase):
    """手改坏的 geometry 不许把面板打死, 越界的位置不许把窗口藏起来。

    `panel_ui.json` 是人也能改的文件。老代码只校验了"geometry 是不是
    字符串", 而 Tcl 要的是严格的 `宽x高[+X[+Y]]`：存成 "abc" / "1040x" /
    "-10x-10" 一律 `TclError: bad geometry`，被 `_panel_build` 的总 except
    吞掉之后窗口建一半扔下，用户看到的是"打开面板点了没反应"。反过来，
    形状合法但整窗在屏幕外（面板拖到副屏、副屏拔了）Tcl 一声不吭，
    窗口就是开在看不见的地方 —— 两种故障长得一模一样。
    """

    WANT = {"1040x470": (1040, 470, 0, 0),
            "1020x360+100+200": (1020, 360, 100, 200),
            "1020x360+100-200": (1020, 360, 100, -200),
            "800x600-100+50": (800, 600, -100, 50),
            "1920x1080+1920+0": (1920, 1080, 1920, 0),
            "1020x360+0+0": (1020, 360, 0, 0)}

    def test_well_formed_geometry_survives_a_round_trip(self):
        import gpu_tray as gt
        for text, want in self.WANT.items():
            self.assertEqual(gt._parse_geometry(text), want,
                             "形状合法的不许被改坏: %s" % text)

    def test_every_malformed_shape_falls_back_to_the_default(self):
        import gpu_tray as gt
        for junk in ("abc", "1040x", "x470", "1040 x 470", "-10x-10", "",
                     "1040x590+1+2+3", "1040x590++100", "1020X360",
                     "1040x590+", "   ", None, 5, [], {}):
            got = gt._onscreen_geometry(junk, 1280, 720)
            self.assertEqual(got, gt._DEFAULT_GEOMETRY,
                             "%r 喂给 root.geometry() 会炸, 该退回默认" % (junk,))

    def test_a_geometry_saved_off_the_current_desktop_is_dropped(self):
        u"""副屏拔了之后, 屏幕里一点都抓不到的窗口要退回默认。

        判据是"屏幕上还留没留下一个能下手的条带"(_MIN_GRAB_PX), 不是
        "有没有 1px 重叠": 只在角上露出 20px 的窗口点不到标题栏也拖不动,
        和完全在屏幕外是一回事。

        `1020x360+1200+40` 在 1280 宽的屏上露出 80px —— 够抓, 所以它
        不在这条里(见 test_a_window_with_a_grabbable_edge_is_kept)。
        """
        import gpu_tray as gt
        for gone in ("1020x360+5000+5000", "1020x360-3000+0",
                     "1020x360+0+900", "1020x360+1250+40",
                     "1020x360+600+700"):
            self.assertEqual(gt._onscreen_geometry(gone, 1280, 720),
                             gt._DEFAULT_GEOMETRY,
                             "%s 屏幕里抓不到, 开出来等于没有" % gone)

    def test_a_window_with_a_grabbable_edge_is_kept(self):
        u"""露出一个够抓的条带就保留用户的位置, 不许当成"越界"丢掉。

        1020x360 在 1280 宽的屏上 x=1200: 右边露出 80px。上一版按
        "标题栏至少留 120px" 判, 80 < 120 就整个丢弃、位置退回默认 ——
        用户把窗口推出右缘一点点, 关掉再开就跳回屏幕中央。80px 足够
        点到边框并拖回来, 该保留。
        """
        import gpu_tray as gt
        got = gt._onscreen_geometry("1020x360+1200+40", 1280, 720)
        self.assertNotEqual(got, gt._DEFAULT_GEOMETRY,
                            u"够抓的窗口被当成越界丢掉了")
        # 宽 1020 在 1280 的屏上, 右缘 2220 越界 -> x 收回 260;
        # 高 360 提到保底 680, 40+680 > 720 -> y 收到 0。
        self.assertEqual(got, "1020x%d+260+0" % gt._PANEL_MIN_H,
                         u"位置没保留/没收回屏内: %r" % got)

    def test_the_grab_threshold_is_nailed_down(self):
        u"""48px 是「最小可抓条带」, 它决定什么样的窗口算能看到。"""
        import gpu_tray as gt
        self.assertEqual(gt._MIN_GRAB_PX, 48,
                         u"可抓阈值被改过: 它决定露多少才算看得见")

    def test_a_window_too_short_to_show_everything_is_raised(self):
        u"""矮窗口要提到保底高度, 否则趋势图和底部两行被压扁。

        panel_ui.json 是人也能改的文件, 而老版本存下来的正是 1046x470 那种
        装不下一屏内容的高度(实测缺口 97px, 趋势图 Canvas 只剩 1px)。
        "用户故意把窗口拖矮"这个场景不存在: 拖矮时内容是被挤掉的,
        没有人在追求那个结果。位置照旧算数, 只提高度。
        """
        import gpu_tray as gt
        self.assertEqual(gt._onscreen_geometry("1046x470+55+55", 1512, 949),
                         "1046x680+55+55",
                         "老存档的矮窗口原样还回去, 趋势图就被压成 1px")
        self.assertEqual(gt._onscreen_geometry("1040x300+0+0", 1512, 949),
                         "1040x%d+0+0" % gt._PANEL_MIN_H)
        self.assertGreaterEqual(gt._PANEL_MIN_H, 590,
                                 "保底高度不够装下全部区块")

    def test_a_tall_enough_window_keeps_the_height_the_user_chose(self):
        u"""工作区装得下的高度不许被动手: 用户拉高了是为了看更多行。

        "装得下"的上限是屏幕减任务栏保留(_PANEL_TASKBAR_RESERVE, 见
        TrayPanelHeightCeiling); 这条只钉"没越过上限的不许收"—— 正好等于
        上限的窗口是高个子的合法极值, 也不许被收。
        """
        import gpu_tray as gt
        ceiling = 949 - gt._PANEL_TASKBAR_RESERVE
        self.assertEqual(gt._onscreen_geometry("1040x700+10+10", 1512, 949),
                         "1040x700+10+10")
        self.assertEqual(
            gt._onscreen_geometry("1040x%d+0+0" % ceiling, 1512, 949),
            "1040x%d+0+0" % ceiling,
            "正好等于上限的窗口也不许被收")

    def test_a_partially_offscreen_window_is_kept(self):
        """往左探出半截是用户自己摆的, 整个窗装得下就不该动它。

        底部越界的那半边归 TrayPanelHeightCeiling 管: 保底高度 680 在 720
        的屏上放不到 y=100, 那条会把 y 收回 0。这里换成装得下的屏幕。
        """
        import gpu_tray as gt
        floor = gt._PANEL_MIN_H
        self.assertEqual(gt._onscreen_geometry("1020x360-50+100", 1512, 949),
                         "1020x%d-50+100" % floor)
        self.assertEqual(gt._onscreen_geometry("1020x360+100+150", 1512, 949),
                         "1020x%d+100+150" % floor)

    def test_a_window_that_cannot_report_its_screen_is_not_fatal(self):
        """拿不到桌面尺寸只是少一层保险, 不许让面板打不开。

        winfo_vrootwidth 在替身窗口上返回的不是数字, 在主屏都没映射时也可能
        返回 0。这种时候越界判定退化成"不判"就是了, 抛异常会让整个
        _panel_build 半路死掉 —— 那比窗口位置偏了严重得多。
        """
        import gpu_tray as gt

        class _Dumb:
            def winfo_vrootwidth(self):
                return None

            def winfo_vrootheight(self):
                return None

            def winfo_screenwidth(self):
                return None

            def winfo_screenheight(self):
                return None

        class _Boom:
            def winfo_vrootwidth(self):
                raise RuntimeError("boom")

            def winfo_vrootheight(self):
                raise RuntimeError("boom")

            def winfo_screenwidth(self):
                raise RuntimeError("boom")

            def winfo_screenheight(self):
                raise RuntimeError("boom")

        class _Zero:
            def winfo_vrootwidth(self):
                return 0

            def winfo_vrootheight(self):
                return 0

            def winfo_screenwidth(self):
                return 0

            def winfo_screenheight(self):
                return 0

        for cls in (_Dumb, _Boom, _Zero):
            self.assertEqual(gt._screen_size(cls()), (1280, 800),
                             "%s 拿不到尺寸也要给个能用的兜底" % cls.__name__)

    def test_the_panel_routes_geometry_through_the_guard(self):
        """源码守卫: _panel_build 必须过筛子, 不许把 ui 里的值直接喂 Tcl。"""
        import gpu_tray as gt
        import inspect
        body = inspect.getsource(gt.TrayApp._panel_build)
        self.assertIn("_onscreen_geometry(", body,
                      "geometry 要过 _onscreen_geometry 再生产")
        self.assertNotIn('root.geometry(ui.get("geometry"', body,
                           "直接把 ui 里的 geometry 喂给 Tcl 了")
        self.assertIn("_screen_size(", body, "越界判定要知道桌面尺寸")


class TrayPanelHeightCeiling(unittest.TestCase):
    """窗口比"屏幕减任务栏保留"还高时, 趋势图和状态行整块在屏幕外。

    保底高度(_PANEL_MIN_H)只管"太矮挤爆内容"一个方向; 现网实例的
    panel_ui.json 存的是 1636x1050, 屏只有 1707x960 —— 之后每次开面板,
    趋势图和底部两行状态都在屏幕外, 用户看到的是"面板少了一半"。和矮窗口
    被 pack 压扁是同一种毛病、另一个方向, 所以上限也归 _onscreen_geometry
    一道管。
    """

    def setUp(self):
        u"""把工作区钉成(0, 0, 800, 540), 与下面各用例的"屏幕"分开。

        §193 之后上限取自 SPI_GETWORKAREA, 不替身的话每条用例的结果
        都跟着跑测试的机器变(上一轮就踩过: 同一份代码在 1920x1080 和
        1536x864 上结论不同)。这里给一个两套坐标同尺度的中性工作区,
        用例自己再传 screen_h。
        """
        import gpu_tray as gt
        self._saved = (gt._screen_work_area, gt._physical_screen_h)
        gt._screen_work_area = lambda: (0, 0, 800, 540)
        gt._physical_screen_h = lambda: 600

    def tearDown(self):
        import gpu_tray as gt
        gt._screen_work_area, gt._physical_screen_h = self._saved

    def test_a_window_taller_than_the_work_area_is_clamped(self):
        """现网存档原样: 1636x1050 在 1707x960 的屏上。

        工作区替身成 960-80=880: 与旧版的固定预留同值, 这样这条用例
        继续钉"收高度 + 收位置"的行为, 而不用跟着跑测试的机器变
        (§193 之后上限取自 SPI_GETWORKAREA)。
        """
        import gpu_tray as gt
        saved = (gt._screen_work_area, gt._physical_screen_h)
        gt._screen_work_area = lambda: (0, 0, 1707, 880)
        gt._physical_screen_h = lambda: 960
        try:
            got = gt._onscreen_geometry("1636x1050+271+271", 1707, 960)
        finally:
            gt._screen_work_area, gt._physical_screen_h = saved
        # 1050 -> 880; 271+880 越过工作区底 -> y 收回 0; 宽 1636 在
        # 1707 的屏上右边只放得下 71px, x 跟着收。
        self.assertEqual(got, "1636x880+71+0")

    def test_a_window_that_fits_the_work_area_is_untouched(self):
        u"""装得下的窗口一个像素都不动。

        这里的"装得下"按 **SPI_GETWORKAREA 的真实工作区**算, 不再按
        "屏高 - 80": §193 之后 960 的屏上留 96px 任务栏, 上限就是 864。
        """
        import gpu_tray as gt
        saved = (gt._screen_work_area, gt._physical_screen_h)
        gt._screen_work_area = lambda: (0, 0, 1707, 864)
        gt._physical_screen_h = lambda: 960
        try:
            for txt in ("1040x700+10+10", "1040x864+0+0"):
                self.assertEqual(gt._onscreen_geometry(txt, 1707, 960), txt)
            # 高 1px 就得被收
            self.assertEqual(gt._onscreen_geometry("1040x865+0+0", 1707, 960),
                             "1040x864+0+0")
        finally:
            gt._screen_work_area, gt._physical_screen_h = saved

    def test_the_floor_beats_the_ceiling_on_a_short_screen(self):
        """屏幕比保底高度还矮时不收: 内容被挤掉比底部压任务栏严重。"""
        import gpu_tray as gt
        got = gt._onscreen_geometry("1040x300+0+0", 1280, 720)
        self.assertEqual(got, "1040x%d+0+0" % gt._PANEL_MIN_H)

    def test_a_window_below_the_bottom_edge_is_pulled_up(self):
        """y 贴着屏底时只收高度不收位置, 底部照样溢出 —— 位置跟着收。"""
        import gpu_tray as gt
        got = gt._onscreen_geometry("1020x360-50+100", 1280, 720)
        self.assertEqual(got, "1020x%d-50+0" % gt._PANEL_MIN_H)

    def test_pulling_up_never_hides_the_title_bar(self):
        """屏幕装不下整个窗口时保留 y >= 0: 顶部被顶出屏幕更糟。"""
        import gpu_tray as gt
        got = gt._onscreen_geometry("1020x360+100+650", 1280, 720)
        self.assertEqual(got, "1020x%d+100+0" % gt._PANEL_MIN_H)

    def test_a_window_wider_than_the_screen_is_clamped(self):
        """宽过虚拟屏就收到虚拟屏; x 跟着收, 右边不留任务栏。"""
        import gpu_tray as gt
        self.assertEqual(gt._onscreen_geometry("2000x700+0+0", 1512, 949),
                         "1512x700+0+0")
        self.assertEqual(gt._onscreen_geometry("1600x700+100+0", 1512, 949),
                         "1512x700+0+0")

    def test_the_reserve_is_nailed_down_in_code(self):
        u"""80 只是**取不到工作区时**的退化值(48px 任务栏 + 32px 余量)。

        §193 之后正常路径一律走 SPI_GETWORKAREA; 这个常量还留着是为了
        老系统/调用失败时别彻底没有上限 —— 所以值本身仍要钉住, 免得
        有人顺手改成 200 把面板压矮。
        """
        import gpu_tray as gt
        self.assertEqual(gt._PANEL_TASKBAR_RESERVE, 80)
        import inspect as _inspect
        self.assertIn("_work_area_in_tk",
                      _inspect.getsource(gt._panel_ceiling),
                      u"正常路径不走工作区了")


class SavedGeometryIsAlreadyLegal(unittest.TestCase):
    u"""存盘时必须过一遍和读档同一道筛子(§194)。

    `on_close` 原来把 `root.geometry()` 原样写进 panel_ui.json, 而读档
    那一侧才过 `_onscreen_geometry`。于是用户把窗口拖出屏幕(或拖到已拔
    掉的副屏)之后关窗, 文件里就落下一个越界坐标:

      - 人眼去看 panel_ui.json, 读到的是 "1040x680+2500+300" 这种根本
        开不出来的值;
      - 读档侧那道筛子本来只是"防手改", 现在成了唯一防线; 一旦读档路径
        变了(比如某个平台提前 return), 脏值就直接生效。

    写的时候就写成合法值, 读的那一侧才只剩兜底作用。
    """

    def test_the_close_handler_clamps_before_writing(self):
        import gpu_tray as gt
        body = inspect.getsource(gt.TrayApp._panel_build)
        tail = body[body.find("def on_close():"):]
        self.assertIn("_onscreen_geometry", tail,
                      u"存盘没走读档那道筛子: 越界坐标会落进文件")

    def test_the_clamped_value_matches_what_the_reader_would_accept(self):
        u"""写进去的值, 读回来必须一字不改(idempotent)。"""
        import gpu_tray as gt
        for raw in ("1040x680+2500+300", "1040x1400+0+0",
                    "1040x680+1500+900", "1040x703+64+64"):
            once = gt._onscreen_geometry(raw, 1920, 1080)
            twice = gt._onscreen_geometry(once, 1920, 1080)
            self.assertEqual(once, twice,
                             u"%r -> %r -> %r: 筛子不稳定"
                             % (raw, once, twice))


class TrayPanelBuildFailureIsLoud(unittest.TestCase):
    """面板建不起来必须留证据, 而且不许漏窗口。

    `_panel_build` 的总 except 以前是这个形状:

        except Exception:
            if counted: self._ui_windows -= 1
            self.panel_open = False

    计数退了、标志也复位了, 看着很周全 —— 但异常本身被吞得干干净净,
    `tray_debug.log` 里一个字都没有, 半建的 Toplevel 也没人 destroy。
    真出问题时用户看到的是"打开实时面板点了没反应", 而日志里连一行痕迹
    都没有, 想排查都没有抓手; 并且每点一次菜单就漏一个看不见的窗口。
    """

    def setUp(self):
        import gpu_tray
        self.gt = gpu_tray
        self.saved = (gpu_tray.tk, gpu_tray.ttk, gpu_tray._dbg,
                      gpu_tray._UI_FILE)
        self.fake_tk = mock.MagicMock(name="tk")
        self.host = self.fake_tk.Tk.return_value
        self.windows = []

        def toplevel(*_args, **_kwargs):
            win = mock.MagicMock(name="toplevel")
            self.windows.append(win)
            return win

        self.fake_tk.Toplevel.side_effect = toplevel
        gpu_tray.tk = self.fake_tk
        gpu_tray.ttk = mock.MagicMock(name="ttk")
        self.notes = []
        gpu_tray._dbg = lambda msg: self.notes.append(msg)
        # 和 §89 同一个教训: _UI_FILE 必须指去临时目录, 不然 setUp 里
        # 谁走一次关窗就把仓库里那份布局冲了
        self.dir = tempfile.mkdtemp(prefix="gpumig-buildfail-")
        self.ui_file = os.path.join(self.dir, "panel_ui.json")
        with open(self.ui_file, "w", encoding="utf-8") as f:
            json.dump({"geometry": "1040x470"}, f)
        gpu_tray._UI_FILE = self.ui_file

        app = object.__new__(gpu_tray.TrayApp)
        app._ui_root = self.host
        app._ui_windows = 0
        app.panel_open = False
        app.paused = False
        app.stop = False
        app.filter_text = ""
        app.sort_state = {"col": "auto", "desc": True}
        app.snapshot = None
        app.lock = threading.Lock()
        # 同 PanelBlockGap 的 _build: §181 的渲染闸要读它, __init__ 被绕过
        # 就得手工补。
        app._last_render_sig = None
        app._name_cache = {}
        app._root_ref = None
        app._pref_of = lambda _full: False
        app._pid_name = lambda _pid: "probe.exe"
        app._gpu_name = lambda _luid: "gpu"
        app._title_base = "GPU probe"
        self.app = app

    def tearDown(self):
        self.gt.tk, self.gt.ttk, self.gt._dbg, self.gt._UI_FILE = self.saved
        shutil.rmtree(self.dir, ignore_errors=True)

    def _build(self):
        self.app.panel_open = True
        self.app._panel_build()
        self.assertTrue(self.windows, "_panel_build 连窗口都没建")
        return self.windows[0]

    def test_a_failed_build_leaves_a_traceback_behind(self):
        """面板建失败不许静默: 日志里必须留下罪证。"""
        import gpu_tray
        saved = gpu_tray._apply_fluent_theme

        def boom():
            raise RuntimeError("injected panel failure")

        gpu_tray._apply_fluent_theme = boom
        try:
            self._build()
        finally:
            gpu_tray._apply_fluent_theme = saved
        # _dbg 在 setUp 里已被替换成记账, 不用碰真实日志文件
        joined = "\n".join(self.notes)
        self.assertIn("面板建立失败", joined,
                      "面板建失败居然一个字都没记, 出问题时无从排查")
        self.assertIn("injected panel failure", joined,
                      "记是记了, 但没有 traceback 正文")

    def test_a_failed_build_reclaims_the_half_built_window(self):
        """半建的窗口要 destroy: 不然每点一次面板就漏一个不可见窗口。"""
        import gpu_tray
        saved = gpu_tray._apply_fluent_theme
        gpu_tray._apply_fluent_theme = lambda: (_ for _ in ()).throw(
            RuntimeError("injected"))
        try:
            win = self._build()
        finally:
            gpu_tray._apply_fluent_theme = saved
        self.assertTrue(win.destroy.called,
                        "面板建失败时没有回收半建的窗口")
        self.assertEqual(self.app._ui_windows, 0, "窗口计数没退还")
        self.assertFalse(self.app.panel_open, "打开标志没复位")

    def test_a_healthy_build_never_destroys_its_own_window(self):
        """保险丝: 上面两条不许把正常路径也带坏。"""
        win = self._build()
        win.destroy.assert_not_called()
        self.assertEqual(self.app._ui_windows, 1)
        self.assertTrue(self.app.panel_open)
        self.assertNotIn("面板建立失败", "\n".join(self.notes))

class MonitorLoopSurvivesExceptions(LoopHarness):
    """监控循环靠底: 一轮里任何没接住的异常都不许把循环(甚至托盘)带崩。

    老代码只在 collect_gpu_sample 外接了 OSError; 聚合/进程名/注册表回读/
    NVML/迁移/面板回调任意一步抛个非 OSError, 就一路冒到 _monitor_thread,
    再把整个托盘退掉。循环现在整段兜底: traceback 落盘 + 睡一个周期 +
    继续下一轮。这里把"异常不致命、循环照转"钉死。
    """

    def _raiser(self, boom_on=2):
        calls = {"n": 0}

        def hook(_snapshot):
            calls["n"] += 1
            if calls["n"] == boom_on:
                raise ValueError("boom-from-on-sample")
        return hook, calls

    def test_loop_survives_non_oserror_and_keeps_going(self):
        hook, calls = self._raiser()
        done = self.run_monitor([{100: 80.0}] * 8, cycles=5,
                                hooks={"on_sample": hook})
        # on_sample 被调满 5 次: 第 2 次抛了非 OSError, 后面 3/4/5 次照常
        # 跑到 —— 说明那一轮异常被吃掉后循环没停, 也没往外冒。
        self.assertEqual(calls["n"], 5)
        self.assertGreaterEqual(done, 5)

    def test_exception_logs_traceback_and_keeps_sampling(self):
        hook, calls = self._raiser()
        self.run_monitor([{100: 80.0}] * 8, cycles=4,
                         hooks={"on_sample": hook})
        self.assertEqual(calls["n"], 4)          # 抛过异常之后仍跑满 4 轮
        joined = "\n".join(self.log_lines)
        self.assertIn("监控循环异常", joined)
        self.assertIn("ValueError", joined)
        self.assertIn("Traceback (most recent call last)", joined)

class IntervalBoundsGuard(unittest.TestCase):
    """采样周期要有上界，一个手误不能让整套采集停摆/把 --list 挂死。

    config.json 是人也能改的文件。interval_seconds 敲成 3600 这类值时,
    老代码只在 _NUMBER_RULES 里给了下限 0.5、没有上限, _sample_window 也只有下限:
    监控变成一小时一采、--list 先打表头再干等一小时才退出——用户只会以为程序
    卡死/崩溃。这里把"上限夹到 60s、中间值原样、下限仍是 0.05s 不被上限波及"
    在合并配置与窗口函数两侧都钉死。
    """

    def _merged(self, seconds):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cfg = gm.merged_config({"interval_seconds": seconds})
        return cfg, buf.getvalue()

    def test_huge_interval_clamped_to_max(self):
        cfg, _out = self._merged(3600)
        self.assertEqual(cfg["interval_seconds"], gm._INTERVAL_MAX)
        self.assertEqual(gm._INTERVAL_MAX, 60.0)

    def test_normal_interval_untouched(self):
        cfg, _out = self._merged(3.5)
        self.assertEqual(cfg["interval_seconds"], 3.5)

    def test_sample_window_is_capped(self):
        self.assertEqual(gm._sample_window(3600), gm._INTERVAL_MAX)

    def test_sample_window_mid_value_passes_through(self):
        self.assertEqual(gm._sample_window(30), 30)

    def test_sample_window_floor_still_wins(self):
        # 上界不许把下界盖掉: 0.001 仍被抬到 0.05 的地板
        self.assertEqual(gm._sample_window(0.001), gm._WINDOW_MIN)


class FaultDumpGuard(unittest.TestCase):
    """原生故障留现场, 但这份日志读错了会把活程序当成在崩。

    faulthandler 挂的是向量化异常处理器, 在被调方自己的 SEH 之前先跑: 访问
    冲突即使被对方接住、ctypes 照常返回、Python 收不到任何异常, 这里也照样
    落一条 "Windows fatal exception"。install_fault_dump() 打开 exe 旁的
    gpu_monitor_crash.log 并装 faulthandler(all_threads=True)。这里钉死:
    装了且启用、重复调用复用同一句柄、栈能落盘、main() 在解析命令行之前就
    装好(早期崩也有现场)、新建的日志开头带一行"转储不等于死亡"的说明、
    已存在的日志一个字节都不许多写、超限的旧日志先滚成 .1 而不是无限长。
    """

    def setUp(self):
        # _DIR 指向 exe 所在目录, 测试必须重定向到临时目录, 别污染仓库/
        # 线上 exe 目录; faulthandler 是进程级全局, 用完必须还原并关闭。
        self._orig_dir = gm._DIR
        self._orig_fh = gm._FAULT_FH
        self._enabled_before = faulthandler.is_enabled()
        gm._FAULT_FH = None
        self._tmp = tempfile.mkdtemp(prefix="gpumig-fault-")
        gm._DIR = self._tmp

    def tearDown(self):
        fh = gm._FAULT_FH
        gm._FAULT_FH = self._orig_fh
        gm._DIR = self._orig_dir
        try:
            faulthandler.disable()   # 先停, 免得文件关掉后还被往里写
        except Exception:
            pass
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_install_opens_crash_log_and_enables(self):
        fh = gm.install_fault_dump()
        self.assertIsNotNone(fh)               # 打开成功, 句柄被缓存
        self.assertIs(fh, gm._FAULT_FH)
        self.assertTrue(os.path.isfile(
            os.path.join(self._tmp, "gpu_monitor_crash.log")))
        self.assertTrue(faulthandler.is_enabled())

    def test_repeated_call_reuses_the_same_handle(self):
        first = gm.install_fault_dump()
        second = gm.install_fault_dump()
        self.assertIs(first, second)            # 不重复打开/重复 enable

    def test_dump_traceback_lands_in_the_crash_log(self):
        fh = gm.install_fault_dump()
        faulthandler.dump_traceback(file=fh)
        try:
            fh.flush()
        except (OSError, ValueError):
            pass
        with io.open(os.path.join(self._tmp, "gpu_monitor_crash.log"),
                     encoding="utf-8") as f:
            body = f.read()
        # dump_traceback 把当前 Python 栈写进目标文件: 有栈帧说明
        # "装 handler + 指向该文件"这条路是通的, 真崩时栈能落盘。
        self.assertIn("File", body)

    def _read_crash_log(self, name="gpu_monitor_crash.log"):
        with io.open(os.path.join(self._tmp, name), encoding="utf-8") as f:
            return f.read()

    def test_a_fresh_log_opens_with_a_note_that_a_dump_is_not_a_death(self):
        """说明必须落盘: 光有文件名 "crash" 就会把人引向错误的结论。

        线上真实的一次误读: 165 条 "Windows fatal exception" 全来自同一个
        存活了 17.5 小时的实例(线程 ID 全程一致、期间没重启), 而上一轮交接
        据此前判过"该文件 0 字节 = 上线版至今没崩"。两头都是把条数当死活。
        """
        fh = gm.install_fault_dump()
        fh.flush()
        body = self._read_crash_log()
        self.assertIn("不等于进程已死", body)
        self.assertIn("启动监控", body)
        self.assertIn("有没有重启", body)

    def test_an_existing_log_gets_not_a_single_extra_byte(self):
        """说明只给新建的文件: 每实例追加一行的写法会被子进程用例打穿。

        有的用例是拿 subprocess 真跑 gpu_monitor.py 的, 那种进程的 _DIR 就是
        仓库目录。只要每次启动都往 crash log 追加一行, "跑测试不许动仓库里的
        状态文件"这条契约当场破 —— 首版就是这么写坏的, 一轮测试给线上文件
        插进 3 行。
        """
        path = os.path.join(self._tmp, "gpu_monitor_crash.log")
        with io.open(path, "w", encoding="utf-8") as f:
            f.write("Windows fatal exception: access violation\n")
        before = os.stat(path).st_size
        gm.install_fault_dump().flush()
        self.assertEqual(os.stat(path).st_size, before)
        self.assertEqual(self._read_crash_log(),
                         "Windows fatal exception: access violation\n")

    def test_an_oversized_log_rolls_before_the_new_instance_writes(self):
        """只 append 不滚动的日志会一直长: 实测已经长到 295KB/165 段。

        滚走之后新文件里只该有说明, 旧内容整段进 .1。
        """
        path = os.path.join(self._tmp, "gpu_monitor_crash.log")
        old = "x" * (gm._CRASH_LOG_MAX + 1)
        with io.open(path, "w", encoding="utf-8") as f:
            f.write(old)
        fh = gm.install_fault_dump()
        fh.flush()
        self.assertEqual(self._read_crash_log("gpu_monitor_crash.log.1"),
                         old)
        self.assertIn("不等于进程已死", self._read_crash_log())

    def test_a_log_at_the_cap_is_left_where_it_is(self):
        """边界: 恰好到上限不算超, 不该把还在写的文件搬走。"""
        path = os.path.join(self._tmp, "gpu_monitor_crash.log")
        with io.open(path, "w", encoding="utf-8") as f:
            f.write("y" * gm._CRASH_LOG_MAX)
        fh = gm.install_fault_dump()
        fh.flush()
        self.assertFalse(os.path.exists(path + ".1"))
        self.assertTrue(self._read_crash_log().startswith("y" * 64))

    def test_main_installs_fault_dump_before_arg_parsing(self):
        # 用 AST 而非源码子串: 注释/字符串里出现"install_fault_dump()"
        # 不算, 必须是 main() 里一次真实的 Call, 且在 ap.parse_args 之前
        # (之后才装的话, 解析/启动早期崩了就没现场)。
        def callee(func):
            if isinstance(func, ast.Name):
                return func.id
            if isinstance(func, ast.Attribute):
                return func.attr
            return None

        tree = ast.parse(inspect.getsource(gm))
        main = next(n for n in tree.body
                    if isinstance(n, ast.FunctionDef) and n.name == "main")
        install_lineno = parse_lineno = None
        for call in (c for c in ast.walk(main) if isinstance(c, ast.Call)):
            name = callee(call.func)
            if name == "install_fault_dump" and install_lineno is None:
                install_lineno = call.lineno
            elif name == "parse_args":
                parse_lineno = call.lineno
        self.assertIsNotNone(install_lineno)
        self.assertIsNotNone(parse_lineno)
        self.assertLess(install_lineno, parse_lineno)



class RuntimeLogsAreIgnored(unittest.TestCase):
    """代码往 _DIR 旁边写的每个 .log 都必须登记进 .gitignore。

    漏一个就多一份未跟踪噪声: gpu_monitor_crash.log 挂着 295KB 的 ?? 在
    git status 里, 谁都可能顺手把它 commit 进去。这里不点名, 从源码扫
    os.path.join(_DIR, "...log"), 以后新加日志忘了登记就当场红。
    """

    ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def _logs_the_code_writes(self):
        names = set()
        for mod in ("gpu_monitor.py", "gpu_tray.py"):
            with io.open(os.path.join(self.ROOT, mod),
                         encoding="utf-8") as f:
                tree = ast.parse(f.read())
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "join"
                        and len(node.args) >= 2
                        and isinstance(node.args[0], ast.Name)
                        and node.args[0].id == "_DIR"
                        and isinstance(node.args[1], ast.Constant)
                        and isinstance(node.args[1].value, str)
                        and node.args[1].value.endswith(".log")):
                    names.add(node.args[1].value)
        return names

    def test_the_scan_finds_the_logs_we_know_about(self):
        # 扫不到东西 = 守卫自己空转, 必须比"全绿"先响
        self.assertIn("gpu_monitor.log", self._logs_the_code_writes())
        self.assertIn("tray_error.log", self._logs_the_code_writes())

    def test_every_runtime_log_is_gitignored(self):
        with io.open(os.path.join(self.ROOT, ".gitignore"),
                     encoding="utf-8") as f:
            ignored = {line.strip() for line in f if line.strip()}
        missing = sorted(self._logs_the_code_writes() - ignored)
        self.assertEqual(missing, [],
                         f"这些运行期日志没进 .gitignore: {missing}")


# 倒序跑必须在**子进程**里, 原因见下面那条用例的 docstring。脚本用 -c
# 传进去, 省得在 tests/ 里多放一个不是用例的 .py(discover 会导入它)。
_REVERSE_SCRIPT = r"""
import io, os, sys, unittest
here, exclude = sys.argv[1], sys.argv[2]


def flat(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flat(item)
        else:
            yield item


tests = [t for t in flat(unittest.TestLoader().discover(here))
         if type(t).__name__ != exclude]
print("count=%d" % len(tests))
if len(tests) <= 400:
    sys.exit(3)
tests.reverse()
out = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(
    unittest.TestSuite(tests))
if not out.wasSuccessful():
    for t, tb in (out.failures + out.errors)[:3]:
        print("红:", t.id())
        print(tb[-1200:])
    sys.exit(1)
"""


class SuiteRunsInReverseOrder(unittest.TestCase):
    """整套用例倒着再跑一遍也必须全绿 —— “顺序无关”不能只写在 README 里。

    README 那句“全套 N 条用例四种跑法全绿”从 488 条起就没人复验过: 加用例
    只跑正序, 于是 TrayDpiAwareness 里一条把 gpu_tray.enable_dpi_awareness
    换成替身却不还原的用例潜伏了下来 —— 正序时同类里断言返回值的那条按字母序
    排在它前面, 永远咬不到; 倒序一跑就红(拿到 None 而不是 False)。详见
    HANDOFF.md §111。

    所以把倒序跑做成一条正式用例。但**必须在子进程里跑**: 本模块顶层有副作用
    (建 _SUITE_TMP、把 gpu_tray._DIR 指过去), 同进程再 discover 一次会把
    test_gpu_monitor 导入成第二个模块实例 —— 又建一个临时目录、又把 _DIR 指
    过去。守卫按字母序排在所有 Tray* 前面(S<T), 它跑完之后
    TrayDebugLogIsolation / TrayPanelUiIsolation 就拿自己那份 _SUITE_TMP 去
    比被换掉的 _DIR, 全红; pystray 的窗口类原子也会在同进程注册第二次。首版
    正是这么写的, 实测还引出 mock 递归到 C 栈溢出、faulthandler 往仓库的
    gpu_monitor_crash.log 多写一段。见 HANDOFF.md §112。

    两道防线防止套娃: 子进程按类名把自己排除, 并且带着
    GPU_MIG_REVERSE_CHILD 环境变量, 万一类名对不上也不会再生一个进程。
    代价是整套耗时翻倍(实测 +4s 左右)。
    """

    def test_the_whole_suite_passes_when_run_backwards(self):
        if os.environ.get("GPU_MIG_REVERSE_CHILD"):
            self.skipTest("已经在倒序子进程里, 不再套娃")
        here = os.path.dirname(os.path.abspath(__file__))
        mine = type(self).__name__     # 动态取: 改了类名也不会漏排除
        env = dict(os.environ, GPU_MIG_REVERSE_CHILD="1")
        try:
            done = subprocess.run(
                [sys.executable, "-X", "utf8", "-c", _REVERSE_SCRIPT,
                 here, mine],
                cwd=os.path.dirname(here), env=env, capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=300)
        except subprocess.TimeoutExpired:
            self.fail("倒序跑 300s 没结束 —— 十有八九是哪条用例真起了"
                      "线程或服务器又没关掉")
        text = (done.stdout or "") + (done.stderr or "")
        hit = re.search(r"^count=(\d+)$", done.stdout or "", re.M)
        if not hit:
            self.fail("倒序子进程没报条数, 输出末尾:"
                      f"\n{text[-2000:]}")
        # 条数下限是防空转的元守卫: discover 拿不到东西时(start_dir 写错、
        # 文件名不再匹配 test*.py)倒序跑一个空列表照样"全绿"。
        self.assertGreater(int(hit.group(1)), 400,
                           f"只 discover 到 {hit.group(1)} 条, 守卫名存实亡")
        if done.returncode:
            self.fail(f"倒序跑红了(退出码 {done.returncode}), 说明有用例"
                      "依赖执行顺序 —— 十有八九是换了模块属性没还原。"
                      f"\n输出末尾:\n{text[-2500:]}")


def _fake_power_dll(line_status, ret=1):
    """假 kernel32: 往调用方给的结构体指针写 ACLineStatus, 再返回 ret。

    line_status 可以给单个字节, 也可以给一串 —— 给一串时按调用顺序依次取,
    取完就停在最后一个, 于是"先拔电再插回"这种翻转也能演出来。
    ret=0 表示 API 失败: 这时结构体一个字节都不写, 而且调用方不该采信它。
    """
    status_type = ctypes.POINTER(gm._POWER_STATUS)
    queue = (list(line_status) if isinstance(line_status, (list, tuple))
             else [line_status])

    def win_dll(_name):
        def get_system_power_status(ptr):
            if ret:
                value = queue.pop(0) if len(queue) > 1 else queue[0]
                ctypes.cast(ptr, status_type).contents \
                    .ACLineStatus = value
            return ret

        return mock.MagicMock(GetSystemPowerStatus=get_system_power_status)

    return win_dll


class OnBatteryGate(unittest.TestCase):
    """on_battery() 的 ctypes 真值: ACLineStatus 三态与两条 fail-safe。

    它是 power_aware 的入口, 但此前从没被真值驱动过 —— LoopHarness 一律
    `gm.on_battery = lambda: ...`, PowerAwarePolicy 那几条也是桩。真实实现里
    对 GetSystemPowerStatus 的调用、ACLineStatus 的三态语义、两条 fail-safe,
    一次都没跑过。拔电源是用户真会做的事, 这里读错就得到一整套错的迁移门槛,
    而界面上没有任何一处会提示"现在到底按哪个数在判"。
    """

    def setUp(self):
        # 先确认正在驱动的确实是源码里那个函数, 而不是别处遗留的替身 ——
        # 否则下面几条即使全绿也是空转。
        self.assertIs(gm.on_battery.__globals__, gm.__dict__,
                      "gm.on_battery 被换成了别处的函数, 先查测试卫生")
        self.assertEqual(gm.on_battery.__name__, "on_battery")

    def _drive(self, **kw):
        patcher = mock.patch.object(gm.ctypes, "WinDLL",
                                    _fake_power_dll(**kw))
        patcher.start()
        self.addCleanup(patcher.stop)
        return gm.on_battery()

    def test_unplugged_reports_battery(self):
        self.assertTrue(self._drive(line_status=0))

    def test_plugged_in_reports_not_battery(self):
        self.assertFalse(self._drive(line_status=1))

    def test_unknown_status_is_not_battery(self):
        """除 0 之外一律算"不在电池上", 未知态尤其不行。

        Win32 的 ACLineStatus 是 0=电池 / 1=外接 / 255=未知, 但结构体
        用的是 c_byte(有符号): 255 写进去读回来是 -1。所以这里按"结构体
        里实际会出现的值"来钉: 未知态的两种写法、外接、以及任何别的数,
        都不该被当成电池 —— 按在电池上处理的话, 一台报告不出电源状态的
        机器就会把性能用户无故按省电阈值砍迁移。
        """
        for value in (1, 2, 42, 127, -1, -128):
            with self.subTest(ac_line_status=value):
                self.assertFalse(self._drive(line_status=value))

    def test_a_failed_call_does_not_trust_the_structure(self):
        # 返回 0 = API 失败。只盯着结构体看的话, 读到的是一块没填过的内存
        self.assertFalse(self._drive(line_status=0, ret=0))

    def test_an_exception_is_swallowed_rather_than_propagated(self):
        """拿不到 kernel32 时, 上层只该得到一句"不在电池上"。"""
        def boom(_ptr):
            raise OSError("no kernel32 here")

        patcher = mock.patch.object(
            gm.ctypes, "WinDLL",
            lambda _name: mock.MagicMock(GetSystemPowerStatus=boom))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertFalse(gm.on_battery())

    def test_the_status_layout_matches_the_windows_struct(self):
        """_POWER_STATUS 的内存布局必须和 Win32 那个对得上。

        ctypes 结构体对不齐不报错, 只会默默读到隔壁字段的字节 —— 这里钉死
        字段顺序与偏移, 免得有人插个字段就把 ACLineStatus 读成 BatteryFlag
        ("电池/外接"于是永远判反)。上面几条用例写结构体用的也是同一个定义,
        布局真错了它们照样全绿, 所以这条不能省。
        """
        fields = gm._POWER_STATUS._fields_
        self.assertEqual([f[0] for f in fields],
                         ["ACLineStatus", "BatteryFlag",
                          "BatteryLifePercent", "Reserved1",
                          "BatteryLifeTime", "BatteryFullLifeTime"])
        self.assertEqual(gm._POWER_STATUS.ACLineStatus.offset, 0)
        self.assertEqual(gm._POWER_STATUS.BatteryFlag.offset, 1)
        self.assertEqual(gm._POWER_STATUS.BatteryLifeTime.offset, 4)
        self.assertEqual(gm._POWER_STATUS.BatteryFullLifeTime.offset, 8)


class PolicyTextBattery(unittest.TestCase):
    """"电池供电中"这半句: Web 面板页眉和托盘悬停必须说同一句话。

    policy_text 的第四个参数此前从没被非默认值驱动过: 它的真实调用只在
    gpu_monitor / gpu_tray 里, 测试一律隔着桩看。电池下真正生效的阈值是
    battery_threshold_percent, 用户想确认"现在按哪个数在判", 唯一看得见的
    地方就是这两个界面上的这一行字。
    """

    def _snap(self, **over):
        snap = {"util_by_pid": {100: 45.0}, "gpu_all_by_pid": {100: 45.0},
                "dgpu_util_by_pid": {}, "shared_by_pid": {},
                "dedicated_by_pid": {}, "igpu_luids": {IGPU_LUID},
                "dgpu_luids": {DGPU_LUID}, "kind_cache": {},
                "pid_names": {100: "heavy.exe"}, "pid_prefs": {},
                "mode": "smart", "threshold": 40.0,
                "power_saver_auto": True, "on_battery": True,
                "history": [], "dgpu_temp": None}
        snap.update(over)
        return snap

    def test_battery_appends_the_word_and_ac_power_does_not(self):
        self.assertTrue(gm.policy_text("smart", 40, True, True)
                        .endswith(", 电池供电中"))
        self.assertFalse(gm.policy_text("smart", 40, True, False)
                         .endswith(", 电池供电中"))

    def test_the_word_is_a_suffix_not_a_substitution(self):
        """后缀只是追加: 模式/阈值/自动切回那三段一个字都不许变。"""
        plain = gm.policy_text("smart", 40, True, False)
        self.assertEqual(gm.policy_text("smart", 40, True, True),
                         plain + ", 电池供电中")

    def test_the_default_is_not_battery(self):
        # 不给第四个参数的调用点不该凭空多出半句话
        self.assertEqual(gm.policy_text("smart", 40, True),
                         gm.policy_text("smart", 40, True, False))

    def test_the_panel_header_carries_the_word(self):
        self.assertIn("电池供电中", gm.panel_html(self._snap(), {}))

    def test_the_tray_tooltip_carries_the_same_word(self):
        import gpu_tray
        app = object.__new__(gpu_tray.TrayApp)
        app.lock = threading.Lock()
        app._refresh_title = lambda: None
        app._gpu_name = lambda _luid: "gpu"
        app.icon = type("I", (), {"icon": None})()
        app._on_sample(self._snap())
        self.assertIn("电池供电中", app._title_base)


class PowerAwareRealPowerStatus(LoopHarness):
    """拔电源/插电源的整条链: 内核 API -> 电源判定 -> 阈值 -> 迁移决定。

    PowerAwarePolicy 那几条是 `gm.on_battery = lambda: True/False`, 验的是
    "判定已经成立时会怎样"。这里把 stub 摘掉, 给 ctypes.WinDLL 放假内核, 让
    真实 on_battery() 在循环里上场 —— 从 GetSystemPowerStatus 的返回值一路
    走到"这个进程迁不迁"。中间任何一环断了(字段错位、30s 闸门不生效、取错
    阈值字段), 用户看到的就是"该迁的时候没迁", 而且只在电池上发生。
    """

    def setUp(self):
        super().setUp()
        # LoopHarness.setUp 把 on_battery 换成了 lambda: False, 换回真身
        gm.on_battery = self.saved["on_battery"]

    def _drive(self, line_status):
        patcher = mock.patch.object(gm.ctypes, "WinDLL",
                                    _fake_power_dll(line_status))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _step_clock(self, step=15.0):
        """每次 time.time() 往前跳 step 秒。

        电源块有 30s 闸门, 而一轮循环里 time.time() 要被调 5 次 —— 每次跳
        15s 等于每轮过去 75s, 闸门每轮都开。否则一次运行只问一次内核, 电源
        状态的翻转就永远看不到了。
        """
        clock = [1_000_000.0]

        def fake_time():
            clock[0] += step
            return clock[0]

        self.addCleanup(setattr, gm.time, "time", gm.time.time)
        gm.time.time = fake_time

    def _first(self, needle):
        for i, line in enumerate(self.log_lines):
            if needle in line:
                return i
        self.fail("日志里没有 %r: %r" % (needle, self.log_lines))

    def test_unplugged_migrates_under_the_battery_threshold(self):
        self._drive(0)
        self._step_clock()
        self.run_monitor([{100: 45.0}] * 2,
                         cfg_overrides={"power_aware": True,
                                        "threshold_percent": 50.0,
                                        "battery_threshold_percent": 40.0,
                                        "sustain_samples": 1})
        self.assertTrue(any("切换到电池" in l for l in self.log_lines),
                        self.log_lines)
        self.assertEqual(gm._LAST_SNAPSHOT["threshold"], 40.0,
                         "快照要报电池阈值, 不是 config 里的交流阈值")
        self.assertTrue(gm._LAST_SNAPSHOT["on_battery"])
        self.assertEqual(self.prefs.get(HEAVY), "GpuPreference=2;",
                         "45% 越过电池阈值 40%, 这一轮该迁")

    def test_plugging_the_adapter_back_restores_the_ac_threshold(self):
        self._drive([0, 1])         # 先拔电, 之后插回
        self._step_clock()
        self.run_monitor([{100: 45.0}] * 3,
                         cfg_overrides={"power_aware": True,
                                        "threshold_percent": 50.0,
                                        "battery_threshold_percent": 40.0,
                                        "sustain_samples": 1})
        self.assertLess(self._first("切换到电池"),
                        self._first("已接通电源"),
                        "先拔后插, 日志顺序要跟真实时序一致")
        self.assertEqual(gm._LAST_SNAPSHOT["threshold"], 50.0,
                         "插回电源就该恢复 config 里的交流阈值")
        self.assertFalse(gm._LAST_SNAPSHOT["on_battery"])
        self.assertEqual(self.prefs.get(HEAVY), "GpuPreference=2;",
                         "电池那一轮已经按 40% 迁过, 插回电源不该再动它")


class HostileNamesInPanel(unittest.TestCase):
    """进程名/显卡名是外来文本: 尖括号与 & 必须被转义, 面板不许被塞标签。

    `_html_escape` 这个守卫函数此前**零覆盖** —— 全库一次都没直接调它, 只有
    `panel_html` 内部在用, 于是"它是否正确"只活在 docstring 里。而它守的
    恰恰是最不该出事的地方: 进程名来自系统进程表, 显卡名来自 D3DKMT 查询
    结果, 两边都不受我们控制。更要紧的是 Web 面板的局部刷新走的是
    `_PANEL_SCRIPT` 里那句 `a.innerHTML = b.innerHTML` —— 服务端这一处转义
    是整条链上唯一的屏障, 漏一个字符就是把面板变成注入点。

    这里用敌意名字驱动真实的 `panel_html`, 把"名字永远只是文字"钉死。
    """

    MB = 1024 * 1024
    NAMES = {
        100: "<script>alert(1)</script>",
        200: "a & b </table><img src=x onerror=alert(1)>",
        300: "</p><td class=n>伪造行",
        400: "＆全角＆",
    }

    def _snap(self):
        return {
            "util_by_pid": {100: 45.0, 200: 30.0, 300: 20.0, 400: 10.0},
            "gpu_all_by_pid": {100: 45.0, 200: 30.0, 300: 20.0, 400: 10.0},
            "dgpu_util_by_pid": {},
            "shared_by_pid": {100: 50 * self.MB, 300: 10 * self.MB},
            "dedicated_by_pid": {200: 10 * self.MB, 400: 5 * self.MB},
            "igpu_luids": {"L0"}, "dgpu_luids": {"L1"}, "kind_cache": {},
            "pid_names": self.NAMES, "pid_prefs": {}, "mode": "smart",
            "threshold": 40.0, "power_saver_auto": False, "on_battery": False,
            "history": [], "dgpu_temp": None, "snap_ts": 0,
        }

    def _html(self):
        return gm.panel_html(self._snap(),
                             {"L0": "Intel & <b>Core</b>", "L1": "独显<>"})

    def test_a_tag_in_a_process_name_never_becomes_a_tag(self):
        html = self._html()
        self.assertNotIn("<script>alert", html)
        self.assertNotIn("<img", html)
        # 名字本身还得看得见, 只是变成文本
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)

    def test_an_ampersand_is_escaped_exactly_once(self):
        # 先转 & 再转尖括号才不会二次转义: "&amp;amp;" 就是顺序写反了
        html = self._html()
        self.assertIn("a &amp; b", html)
        self.assertIn("Intel &amp; &lt;b&gt;Core&lt;/b&gt;", html)
        self.assertNotIn("&amp;amp;", html)

    def test_a_name_that_closes_the_table_cannot_add_rows(self):
        # 名字里塞 </table> / </tr> / <td>: 结构标签一条都不许多
        html = self._html()
        self.assertEqual(html.count("<tr"), 6,
                         "1 表头 + 4 数据行 + 1 空态行, 名字不许再变出行来")
        self.assertEqual(html.count("</table>"), 1)
        self.assertEqual(html.count("<tbody"), 1)

    def test_the_fake_row_cannot_impersonate_a_real_one(self):
        # "</p><td class=n>伪造行" 若不被转义, 前端 querySelector('td.n')
        # 会多抓到一行, 筛选计数 "显示 N / M 行" 当场说谎
        html = self._html()
        self.assertEqual(html.count("<td class=n>"), len(self.NAMES),
                         "每个真进程名只贡献一个 td.n; 空态行用 colspan"
                         " 不带 class=n, 名字里的假行不许混进来")
        self.assertIn("&lt;/p&gt;&lt;td class=n&gt;伪造行", html)

    def test_full_width_characters_pass_through_untouched(self):
        # 全角 & 不是 ASCII &, 转义不该碰它 —— 中文进程名是常态
        self.assertIn("＆全角＆", self._html())

    def test_the_escape_helper_handles_the_three_characters(self):
        self.assertEqual(gm._html_escape("a<b>c&d"), "a&lt;b&gt;c&amp;d")
        # 已转义的输入会被再转一次: 这是文本节点的正确语义(显示字面量)
        self.assertEqual(gm._html_escape("&lt;"), "&amp;lt;")

    def test_non_string_input_is_coerced_not_raised(self):
        # panel_html 里有 `pid_names.get(pid) or f"pid {pid}"` 这类兜底,
        # 但 _html_escape 自己也得扛住非字符串, 不然一处脏数据就 500
        self.assertEqual(gm._html_escape(None), "None")
        self.assertEqual(gm._html_escape(7), "7")

    def test_only_the_three_characters_are_touched(self):
        """引号不在转义名单里 —— 所有调用点都必须是文本节点。

        `_html_escape` 只转 & < >。目前三个调用点(进程名、核显名、独显名)
        拼进去的都是 `<td>` / `<p>` 的**文本内容**, 不进属性, 所以引号不转
        是对的; 但这条得留个话在这儿: 谁将来把名字塞进
        `title="..."` / `value="..."` 这类属性, 就得先来这里加 " 和 '。
        """
        self.assertEqual(gm._html_escape('a"b\'c'), 'a"b\'c')


class TrayPollRateMenu(unittest.TestCase):
    """托盘采样率菜单(AIDA64 Poll Rate 启示, §183)。

    AIDA64 的实时监测窗各有一条 Poll Rate 菜单(100~500 msec 五档随点随换):
    常驻监控程序把"采样多快"当用户当场能拧的旋钮。我们这边 interval_seconds
    虽然能热重载(cmd_monitor 每轮查 mtime), 但改它要手开 config.json。菜单
    只做一件事: 把预设写进 config.json, 剩下交给已有的热重载。
    """

    def setUp(self):
        import gpu_tray
        self.tray = gpu_tray
        self.dir = tempfile.mkdtemp(prefix="gpumig-rate-")
        self.path = os.path.join(self.dir, "config.json")
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"threshold_percent": 20.0,
                       "interval_seconds": 5,
                       "ignore_processes": ["old.exe"]}, f)
        self.app = object.__new__(gpu_tray.TrayApp)
        self.app.config_path = self.path
        self.app.paused = False

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _rate_items(self):
        """菜单里带选中态的项就是采样率那几项(别的项 checked 是 None)。"""
        return [it for it in self.app._build_menu().items
                if it.checked is not None]

    def test_every_preset_gets_one_radio_item(self):
        items = self._rate_items()
        self.assertEqual([it.text for it in items],
                         [self.tray._rate_label_text(s)
                          for s in self.tray._POLL_RATES])
        for it in items:
            # it.radio 是公共属性(会求值); it._radio 是包装后的
            # callable, 对函数对象 assertTrue 恒真, 什么都咬不住。
            self.assertTrue(it.radio, "采样率是单选, 不是复选框")

    def test_only_the_current_rate_is_checked(self):
        self.app._apply_rate(2)
        marks = [it.checked for it in self._rate_items()]
        self.assertEqual(marks, [False, True, False, False])

    def test_clicking_an_item_writes_that_rate(self):
        """点菜单项 -> config.json; 别的键不许被顺手重写。"""
        for it in self._rate_items():
            it(None)
            cfg = gm.read_json_dict(self.path)
            self.assertEqual(cfg["interval_seconds"],
                             float(it.text.split()[0]))
            self.assertEqual(cfg["threshold_percent"], 20.0)
            self.assertEqual(cfg["ignore_processes"], ["old.exe"])

    def test_menu_header_reads_back_what_was_written(self):
        self.app._apply_rate(10)
        self.assertEqual(self.app._rate_text(), "10 秒")

    def test_rate_switch_creates_a_missing_config(self):
        os.remove(self.path)
        self.app._apply_rate(1)
        self.assertEqual(gm.read_json_dict(self.path)["interval_seconds"], 1)

    def test_rate_switch_does_not_clobber_a_corrupt_config(self):
        broken = '{"threshold_percent": 20.0, "interval_seconds": '
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(broken)
        self.app._apply_rate(1)
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(f.read(), broken)

    def test_every_preset_is_inside_the_legal_interval_range(self):
        """预设落在 _NUMBER_RULES 的区间外的话, 写了也会被 load_config 改掉。"""
        lo, hi, _int = gm._NUMBER_RULES["interval_seconds"]
        for secs in self.tray._POLL_RATES:
            self.assertTrue(lo <= secs <= hi,
                            "%r 不在 %r..%r" % (secs, lo, hi))

    def test_the_menu_is_wired_into_the_icon(self):
        import inspect
        body = inspect.getsource(self.tray.TrayApp.__init__)
        self.assertIn("menu=self._build_menu()", body,
                      "图标没用 _build_menu, 菜单就单测不到")

    def test_the_settings_window_refreshes_the_tray_menu(self):
        """设置窗改 interval_seconds 后, 托盘菜单的选中点要跟着重建。

        pystray 的菜单是右键时才建的; 设置窗走另一条路改了配置, 不主动
        update_menu 的话勾号还停在旧率上。
        """
        import inspect
        body = inspect.getsource(self.tray.TrayApp._settings_build)
        self.assertIn("update_menu()", body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
