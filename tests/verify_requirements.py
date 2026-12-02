"""新需求专项自测（纯标准库，直接驱动存储引擎）。

覆盖任务书的四项硬性核对：
  A. 单条录入同步次数：每条 append 恰好 1 次 os.fsync，且 fd 指向 faults.dat；
     读/统计/重开恢复路径 0 次 fsync。
  B. 录入不写临时元数据、不 rename/换文件：70 条追加期间目录条目不变，
     无 meta.tmp，os.replace/os.rename/unlink 与 O_CREAT 新建均为 0。
  C. 旧卷直接挂载：用 tests/oldformat_v1.py（git HEAD f2e6951 的基线引擎，
     字节原样 vendored）造出 130 条旧格式卷，新引擎直接挂载，记录与下一
     序号全对，续写/重启一致；旧引擎仍能读回新引擎刷新的 meta.dat。
  D. 满窗断电恢复矩阵：BASE∈{64,70,130,200} 条已确认后，对"下一条追加"的
     目标槽注入 前缀截断 / 逐字节撕裂 / 512B 扇区混合 / 完整写入 / meta
     损坏 等各种落盘不全镜像，重启后窗口必须是追加前或追加后的完整 64 条。
  E. 112 KiB 预算：200 条满长记录充分回绕后，整卷（含目录与人为放入的
     meta.tmp）实际磁盘占用仍 ≤ 112 KiB。
  F. 真实 SIGKILL 多轮混沌：预填 66 条后，反复启动追加 worker 并在
     0.1~0.6s 后 kill -9，每轮重启校验连续完整窗口、内容与序号对齐、续接。

用法: python3 tests/verify_requirements.py
"""
import json
import os
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import traceback
import zlib

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.abspath(os.path.join(TESTS_DIR, "..", "app"))
sys.path.insert(0, APP_DIR)
sys.path.insert(0, TESTS_DIR)

import logstore as newlog          # noqa: E402
import oldformat_v1 as oldlog     # noqa: E402  (基线 v1 引擎，原样副本)

BUDGET = 112 * 1024
_passed = 0
_failures = []


def check(cond, msg):
    global _passed
    if not cond:
        raise AssertionError(msg)
    _passed += 1
    print("    ok -", msg)


def section(name, fn):
    print(f"\n=== {name} ===")
    try:
        fn()
        print(f"  [{name}] PASS")
    except Exception:
        _failures.append((name, traceback.format_exc()))
        print(f"  [{name}] FAIL\n{traceback.format_exc()}")


# ---------------------------------------------------------------- A. 同步次数

def t_sync_count():
    d = tempfile.mkdtemp(prefix="gsb_sync_")
    try:
        s = newlog.LogStore(d)
        orig_fsync = os.fsync
        orig_fdatasync = getattr(os, "fdatasync", None)
        fsync_calls = []
        fdatasync_calls = []

        def spy_fsync(fd):
            fsync_calls.append(fd)
            return orig_fsync(fd)

        def spy_fdatasync(fd):
            fdatasync_calls.append(fd)
            return orig_fdatasync(fd) if orig_fdatasync else None

        os.fsync = spy_fsync
        if orig_fdatasync is not None:
            os.fdatasync = spy_fdatasync
        try:
            for i in range(1, 6):
                fsync_calls.clear()
                seq = s.append(f"SW-{i}", f"单同步第{i}条")
                check(seq == i, f"第{i}条序号={i}")
                check(len(fsync_calls) == 1,
                      f"第{i}条 append 恰好 1 次 fsync（实际 {len(fsync_calls)}）")
                check(fsync_calls[0] == s._fd,
                      "该次 fsync 作用于 faults.dat 的 fd")
                check(len(fdatasync_calls) == 0, "没有 fdatasync")

            fsync_calls.clear()
            for i in range(6, 76):  # 跨第一次回绕（seq 65 写空闲槽64）
                s.append(f"SW-W{i}", f"回绕段{i}")
            check(len(fsync_calls) == 70,
                  f"70 条追加累计 70 次 fsync（实际 {len(fsync_calls)}）")
            check(all(fd == s._fd for fd in fsync_calls),
                  "70 次 fsync 全部作用于 faults.dat")

            # 读路径 / 统计 / 再开恢复：不得触发任何持久化同步
            fsync_calls.clear()
            s.read_page(0, 64)
            s.read_page(10, 10)
            s.stats()
            check(len(fsync_calls) == 0, "读与 stats 路径 0 次 fsync")
            s.close()
            s2 = newlog.LogStore(d)
            check(len(fsync_calls) == 0, "已有卷重开恢复 0 次 fsync（准备同步只在新建卷）")
            s2.read_page(0, 64)
            s2.close()
        finally:
            os.fsync = orig_fsync
            if orig_fdatasync is not None:
                os.fdatasync = orig_fdatasync
        files = sorted(os.listdir(d))
        check(files == ["faults.dat", "meta.dat"], f"卷内只有两个既有文件: {files}")
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------- B. 无换文件

def t_no_temp_or_rename():
    d = tempfile.mkdtemp(prefix="gsb_notmp_")
    try:
        s = newlog.LogStore(d)
        events = []
        orig_replace = os.replace
        orig_rename = os.rename
        orig_unlink = os.unlink
        orig_open = os.open

        def spy_replace(*a, **k):
            events.append(("replace", a))
            return orig_replace(*a, **k)

        def spy_rename(*a, **k):
            events.append(("rename", a))
            return orig_rename(*a, **k)

        def spy_unlink(*a, **k):
            events.append(("unlink", a))
            return orig_unlink(*a, **k)

        def spy_open(path, flags, *a, **k):
            if flags & os.O_CREAT:
                events.append(("open_creat", (path, flags)))
            return orig_open(path, flags, *a, **k)

        os.replace = spy_replace
        os.rename = spy_rename
        os.unlink = spy_unlink
        os.open = spy_open
        try:
            before = sorted(os.listdir(d))
            for i in range(1, 81):  # 跨回绕
                s.append(f"SW-NT-{i}", f"不换文件{i}")
            after = sorted(os.listdir(d))
        finally:
            os.replace = orig_replace
            os.rename = orig_rename
            os.unlink = orig_unlink
            os.open = orig_open
        check(before == after == ["faults.dat", "meta.dat"],
              f"80 条追加前后目录条目不变: {before} -> {after}")
        check(not any(e[0] in ("replace", "rename", "unlink") for e in events),
              f"追加路径无 rename/replace/unlink（事件: {[e[0] for e in events]}）")
        check(not any(e[0] == "open_creat" for e in events),
              f"追加路径无 O_CREAT 新建文件（事件: {[e[0] for e in events]}）")
        check(not os.path.exists(os.path.join(d, "meta.tmp")), "始终不存在 meta.tmp")
        s.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------- C. 旧卷

def build_old_volume(d, n):
    o = oldlog.LogStore(d)
    content = {}
    for i in range(1, n + 1):
        dev = f"SW-OLD-{i % 9}"
        summ = f"旧卷故障{i:04d}-" + "y" * 20
        seq = o.append(dev, summ)
        content[seq] = (dev, summ)
    o.close()
    return content


def t_old_volume():
    d = tempfile.mkdtemp(prefix="gsb_old_")
    try:
        content = build_old_volume(d, 130)
        check(sorted(os.listdir(d)) == ["faults.dat", "meta.dat"],
              "旧版干净关闭后只有 faults.dat + meta.dat")
        check(os.path.getsize(os.path.join(d, "meta.dat")) == 14,
              "旧 meta.dat 为 14 字节")

        s = newlog.LogStore(d)
        check(s._meta_hint_at_open == 131,
              f"新引擎读到旧 meta 的 next_seq=131（实际 {s._meta_hint_at_open}）")
        check(s.next_seq == 131, f"槽位扫描恢复下一序号=131（实际 {s.next_seq}）")
        p = s.read_page(0, 64)
        check(p["window"] == [67, 130], f"旧卷挂载窗口=[67,130]（实际 {p['window']}）")
        check(p["missed"] == [[1, 66]], f"漏号提示=[[1,66]]（实际 {p['missed']}）")
        check([e["seq"] for e in p["entries"]] == list(range(67, 131)),
              "窗口内 67..130 连续")
        bad = [e["seq"] for e in p["entries"]
               if (e.get("device"), e.get("summary")) != content[e["seq"]]]
        check(not bad, f"旧卷 64 条原内容逐条读回一致（不符: {bad[:5]}）")
        p2 = s.read_page(66, 64)
        check(p2["missed"] == [] and p2["entries"][0]["seq"] == 67,
              "after=66 无漏号且首条=67")

        seq = s.append("SW-NEW", "新引擎在旧卷上续写131")
        check(seq == 131, f"旧卷续写分配序号 131（实际 {seq}）")
        s.close()

        s2 = newlog.LogStore(d)
        check(s2.next_seq == 132, "续写后重启 next=132")
        e = s2._read_slot(131)
        check((e["device"], e["summary"]) == ("SW-NEW", "新引擎在旧卷上续写131"),
              "新写的 131 重启后原内容可读")
        s2.close()

        # 格式双向兼容：旧基线引擎应能解析新引擎就地刷新的 meta.dat 并续写
        o2 = oldlog.LogStore(d)
        check(o2.next_seq == 132,
              f"旧引擎读取新引擎刷新的 meta.dat 得 next=132（实际 {o2.next_seq}）")
        o2.append("SW-OLD2", "旧引擎反向续写132")
        o2.close()
        s3 = newlog.LogStore(d)
        check(s3.next_seq == 133, "新旧引擎交替写后新引擎恢复 next=133")
        e = s3._read_slot(132)
        check(e["summary"] == "旧引擎反向续写132", "旧引擎写入的 132 新引擎可读回")
        s3.close()

        # 旧协议崩溃残留 meta.tmp：新引擎启动清理且不受影响
        d3 = tempfile.mkdtemp(prefix="gsb_oldtmp_")
        try:
            build_old_volume(d3, 10)
            with open(os.path.join(d3, "meta.tmp"), "wb") as f:
                f.write(b"garbage-residue!!")  # 17 字节残留
            s4 = newlog.LogStore(d3)
            check(not os.path.exists(os.path.join(d3, "meta.tmp")),
                  "启动清理旧版残留 meta.tmp")
            check(s4.next_seq == 11 and s4.read_page(0, 64)["window"] == [1, 10],
                  "有 meta.tmp 残留的旧卷恢复 [1,10]/next=11")
            s4.close()
        finally:
            shutil.rmtree(d3, ignore_errors=True)

        # 旧 meta.dat 被毁掉：槽位重建仍然成立
        d4 = tempfile.mkdtemp(prefix="gsb_oldmeta_")
        try:
            build_old_volume(d4, 130)
            with open(os.path.join(d4, "meta.dat"), "wb") as f:
                f.write(b"\xff" * 14)
            s5 = newlog.LogStore(d4)
            check(s5.next_seq == 131 and s5.read_page(0, 64)["window"] == [67, 130],
                  "旧 meta.dat 损坏时扫描重建 [67,130]/next=131")
            check(s5.append("SW-R", "meta毁后续写131") == 131, "重建后续写=131")
            s5.close()
        finally:
            shutil.rmtree(d4, ignore_errors=True)
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------- D. 断电矩阵

def _make_seed(base):
    d = tempfile.mkdtemp(prefix=f"gsb_seed{base}_")
    s = newlog.LogStore(d)
    content = {}
    for i in range(1, base + 1):
        dev = f"SW-SEED-{i % 7}"
        summ = f"SEED seq={i} 内容-" + "z" * 12
        seq = s.append(dev, summ)
        assert seq == i
        content[seq] = (dev, summ)
    s.close()
    return d, content


def _inflight_slot(seq, large=False):
    """构造一次真实新追加对应的完整槽镜像（与引擎同一构造函数，含头封条）。"""
    dev_b = b"SW-CRASH"
    summ_b = (b"T" * 1000) if large else (b"T" * 30)
    img = newlog.build_slot_image(seq, dev_b, summ_b, ts=1700000000)
    return dev_b.decode(), summ_b.decode(), img


def apply_sector_mix(case_dir, slot_off, img, mask):
    """在全新种子副本上，按 512B 扇区把整个槽镜像混成新/旧扇区。

    mask 第 si 位为 1 表示覆盖该槽的第 si 个扇区落的是新槽字节，否则
    保留种子里该扇区的旧内容（模拟掉电时各扇区写回先后/部分丢失）。
    """
    data_path = os.path.join(case_dir, newlog.DATA_FILE)
    fd = os.open(data_path, os.O_RDWR)
    try:
        first_sec = slot_off // 512
        start_in_sec = slot_off % 512
        sec_count = (start_in_sec + len(img) + 511) // 512
        for si in range(sec_count):
            sec_file_off = (first_sec + si) * 512
            sec_old = os.pread(fd, 512, sec_file_off)
            sec_new = bytearray(sec_old)
            for j in range(len(img)):
                file_pos = slot_off + j
                if file_pos // 512 == first_sec + si:
                    sec_new[file_pos % 512] = img[j]
            chosen = bytes(sec_new) if (mask >> si) & 1 else sec_old
            os.pwrite(fd, chosen, sec_file_off)
        return sec_count
    finally:
        os.close(fd)


def _assert_recovery(case_dir, base, s_seq, inj_dev, inj_summ, case_name):
    pre_lo, pre_hi = base - 63, base          # 追加前窗口 [BASE-63, BASE]
    post_lo, post_hi = base - 62, base + 1    # 追加后窗口 [BASE-62, BASE+1]
    s = newlog.LogStore(case_dir)
    try:
        p = s.read_page(0, 64)
        lo, hi = p["window"]
        check((lo, hi) in ((pre_lo, pre_hi), (post_lo, post_hi)),
              f"[{case_name}] 恢复窗口 {(lo, hi)} 必须是追加前 {(pre_lo, pre_hi)} "
              f"或追加后 {(post_lo, post_hi)} 的完整窗口")
        seqs = [e["seq"] for e in p["entries"]]
        check(seqs == list(range(lo, hi + 1)),
              f"[{case_name}] 窗口序号连续 {lo}..{hi}")
        check(not any(e.get("corrupt") for e in p["entries"]),
              f"[{case_name}] 窗口内无损坏条目")
        check(s.next_seq == hi + 1, f"[{case_name}] next_seq={hi + 1}")
        # 已确认种子记录：凡仍在窗口内的，原内容必须读回
        seed_dir = getattr(_assert_recovery, "_seed_content", {})
        for seq in range(lo, hi + 1):
            e = s._read_slot(seq)
            check(not e.get("corrupt"), f"[{case_name}] seq={seq} 可读且 CRC 合法")
            if seq in seed_dir and seq != s_seq:
                check((e["device"], e["summary"]) == seed_dir[seq],
                      f"[{case_name}] 已确认 seq={seq} 原内容完整")
            if seq == s_seq:
                check((e.get("device"), e.get("summary")) == (inj_dev, inj_summ),
                      f"[{case_name}] 完整落入的新记录 seq={s_seq} 内容正确（追加后分支）")
        # 从恢复边界继续录入并重启确认
        cont_seq = s.append("AFTER-RECOVERY", f"cont after {lo}-{hi}")
        check(cont_seq == hi + 1, f"[{case_name}] 恢复后续写序号={hi + 1}")
    finally:
        s.close()
    s2 = newlog.LogStore(case_dir)
    try:
        check(s2.next_seq == (hi + 1) + 1, f"[{case_name}] 续写后重启 next={hi + 2}")
        e = s2._read_slot(hi + 1)
        check(e.get("summary") == f"cont after {lo}-{hi}",
              f"[{case_name}] 恢复后新写记录重启可读")
    finally:
        s2.close()


def t_torn_matrix():
    header_zone = list(range(0, 25))                 # 头部 16B 及其邻近
    seal_zone = list(range(newlog.SEAL_OFFSET - 2, newlog.SLOT_SIZE + 1))  # 封条区
    middle = [32, 64, 128, 256, 511, 512, 513, 768, 1024, 1040, 1048]
    prefix_lengths = sorted(set(header_zone + seal_zone + middle))

    for base in (64, 70, 130, 200):
        seed_dir, content = _make_seed(base)
        _assert_recovery._seed_content = content
        s_seq = base + 1
        slot_off = (base % newlog.SLOTS) * newlog.SLOT_SIZE
        print(f"  -- BASE={base} 中断追加 seq={s_seq} 目标槽偏移={slot_off}")
        try:
            # 1) 小载荷完整槽镜像：关键前缀长度逐个注入（头区/中段/封条区/全长）
            inj_dev, inj_summ, img = _inflight_slot(s_seq, large=False)
            for n in prefix_lengths:
                case = tempfile.mkdtemp(prefix=f"gsb_torn{base}_p{n}_")
                shutil.copytree(seed_dir, case, dirs_exist_ok=True)
                fd = os.open(os.path.join(case, newlog.DATA_FILE), os.O_RDWR)
                try:
                    if n:
                        os.pwrite(fd, img[:n], slot_off)
                finally:
                    os.close(fd)
                _assert_recovery(case, base, s_seq, inj_dev, inj_summ, f"prefix{n}")
                shutil.rmtree(case, ignore_errors=True)

            # 2) 大载荷槽镜像：同样的前缀关键点（payload 跨扇区）
            inj_dev2, inj_summ2, img2 = _inflight_slot(s_seq, large=True)
            for n in prefix_lengths:
                if n < 16 and n not in (0, 1, 15, 16):
                    continue
                case = tempfile.mkdtemp(prefix=f"gsb_torn{base}_big{n}_")
                shutil.copytree(seed_dir, case, dirs_exist_ok=True)
                fd = os.open(os.path.join(case, newlog.DATA_FILE), os.O_RDWR)
                try:
                    if n:
                        os.pwrite(fd, img2[:n], slot_off)
                finally:
                    os.close(fd)
                _assert_recovery(case, base, s_seq, inj_dev2, inj_summ2, f"big-prefix{n}")
                shutil.rmtree(case, ignore_errors=True)

            # 3) 512B 扇区新旧混合：整个 1056B 槽通常跨 3 个扇区，全枚举 8 种
            nsec = None
            for mask in range(8):
                case = tempfile.mkdtemp(prefix=f"gsb_torn{base}_mix{mask}_")
                shutil.copytree(seed_dir, case, dirs_exist_ok=True)
                nsec = apply_sector_mix(case, slot_off, img, mask)
                _assert_recovery(case, base, s_seq, inj_dev, inj_summ,
                                 f"sector-mix mask={mask:03b} nsec={nsec}")
                shutil.rmtree(case, ignore_errors=True)
            check(nsec == 3, f"BASE={base} 槽镜像跨 {nsec} 个 512B 扇区（期望3）")

            # 4) 槽位撕裂 + meta.dat 也被毁掉（模拟元数据同样落盘不全）
            case = tempfile.mkdtemp(prefix=f"gsb_torn{base}_meta_")
            shutil.copytree(seed_dir, case, dirs_exist_ok=True)
            fd = os.open(os.path.join(case, newlog.DATA_FILE), os.O_RDWR)
            try:
                os.pwrite(fd, img[:len(img) // 2], slot_off)
            finally:
                os.close(fd)
            with open(os.path.join(case, newlog.META_FILE), "wb") as f:
                f.write(b"\x00" * 7 + b"\xff" * 7)  # 撕裂/CRC 错
            _assert_recovery(case, base, s_seq, inj_dev, inj_summ, "torn+meta-bad")
            shutil.rmtree(case, ignore_errors=True)
        finally:
            shutil.rmtree(seed_dir, ignore_errors=True)


# ---------------------------------------------------------------- E. 预算

def t_budget():
    d = tempfile.mkdtemp(prefix="gsb_budget_")
    try:
        s = newlog.LogStore(d)
        dev = "SW-BUDGET-0001"          # 14 字节
        summ = "x" * (newlog.MAX_FIELD_BYTES - len(dev.encode()))  # 1010
        assert len(dev.encode()) + len(summ.encode()) == 1024
        for i in range(1, 201):        # 充分回绕 3 圈
            s.append(dev, f"{summ}-{i}"[:1024 - len(dev.encode())])  # 仍 ≤1024
        st = s.stats()
        print(f"    stats: files={json.dumps(st['files'], ensure_ascii=False)}")
        print(f"    total_bytes={st['total_bytes']} total_disk={st['total_disk_bytes']} "
              f"volume_disk={st['volume_disk_bytes']} budget={BUDGET}")
        check(st["files"]["faults.dat"]["bytes"] == 65 * (16 + 1040),
              "数据文件恒为 68640 字节")
        check(st["total_bytes"] <= BUDGET, f"已知文件表观合计 {st['total_bytes']} ≤ 112KiB")
        check(st["total_disk_bytes"] <= BUDGET, f"已知文件磁盘块 {st['total_disk_bytes']} ≤ 112KiB")
        check(st["volume_disk_bytes"] <= BUDGET,
              f"整卷磁盘占用 {st['volume_disk_bytes']} ≤ 112KiB")
        # 人为放入一个 14B 临时文件（最坏按 4KiB 块占），预算仍成立
        with open(os.path.join(d, newlog.META_TMP), "wb") as f:
            f.write(b"m" * 14)
        st2 = s.stats()
        check(newlog.META_TMP in st2["files"], "stats 能统计临时文件")
        check(st2["volume_disk_bytes"] <= BUDGET,
              f"含 meta.tmp 后整卷 {st2['volume_disk_bytes']} ≤ 112KiB")
        # 用 du 语义独立复核
        total_blocks = 0
        for root, _dirs, names in os.walk(d):
            total_blocks += os.stat(root).st_blocks * 512
            for n in names:
                total_blocks += os.stat(os.path.join(root, n)).st_blocks * 512
        check(total_blocks <= BUDGET, f"os.walk 独立核算整卷块占用 {total_blocks} ≤ 112KiB")
        s.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------- F. kill -9 混沌

def t_chaos_kill():
    d = tempfile.mkdtemp(prefix="gsb_chaos_")
    worker = os.path.join(TESTS_DIR, "chaos_worker.py")
    try:
        s = newlog.LogStore(d)
        for i in range(1, 67):   # 先填满并越过第一次回绕
            s.append(f"SW-SEED-{i % 7}", f"SEED seq={i} 初始")
        check(s.next_seq == 67, f"预填 66 条后 next=67（实际 {s.next_seq}）")
        s.close()

        sleeps = [0.12, 0.22, 0.35, 0.5, 0.7, 0.9]
        for r, sleep_s in enumerate(sleeps):
            proc = subprocess.Popen(
                [sys.executable, worker, d, f"r{r}"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            time.sleep(sleep_s)
            proc.send_signal(signal.SIGKILL)
            out, err = proc.communicate(timeout=10)
            check(proc.returncode == -signal.SIGKILL, f"第{r+1}轮 worker 被 SIGKILL")

            s = newlog.LogStore(d)
            try:
                p = s.read_page(0, 64)
                lo, hi = p["window"]
                seqs = [e["seq"] for e in p["entries"]]
                check(seqs == list(range(lo, hi + 1)),
                      f"第{r+1}轮恢复窗口连续 [{lo},{hi}]")
                check(not any(e.get("corrupt") for e in p["entries"]),
                      f"第{r+1}轮窗口无损坏")
                for e in p["entries"]:
                    check(f"seq={e['seq']}" in (e.get("summary") or ""),
                          f"第{r+1}轮 seq={e['seq']} 内容与序号对齐")
                check(s.next_seq == hi + 1, f"第{r+1}轮 next={hi + 1}")
                sentinel_seq = hi + 1
                sentinel = s.append("PARENT", f"round-{r}-sentinel seq={sentinel_seq}")
                check(sentinel == sentinel_seq, f"第{r+1}轮父进程续写 seq={sentinel_seq}")
            finally:
                s.close()
            s2 = newlog.LogStore(d)
            try:
                check(s2.next_seq == hi + 2, f"第{r+1}轮哨兵重启后 next={hi + 2}")
                e = s2._read_slot(hi + 1)
                check(e.get("summary") == f"round-{r}-sentinel seq={hi + 1}",
                      f"第{r+1}轮哨兵内容持久")
            finally:
                s2.close()
            if err:
                err_txt = err.decode("utf-8", "replace")
                if "Traceback" in err_txt:
                    raise AssertionError(f"worker 第{r+1}轮异常:\n{err_txt}")
        print("    6 轮 kill -9 混沌恢复全部满足完整窗口不变量")
    finally:
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    section("A 单条同步次数（monkeypatch os.fsync）", t_sync_count)
    section("B 录入路径无临时文件/rename/新建", t_no_temp_or_rename)
    section("C 旧卷直接挂载与双向兼容", t_old_volume)
    section("D 满窗断电部分落盘恢复矩阵", t_torn_matrix)
    section("E 112 KiB 整卷预算", t_budget)
    section("F 真实 kill -9 多轮混沌", t_chaos_kill)
    print(f"\n########################################")
    print(f"专项自测通过检查数: {_passed}，失败节: {len(_failures)}")
    if _failures:
        for name, tb in _failures:
            print("FAILED SECTION:", name)
        sys.exit(1)
    print("全部专项核对通过")
