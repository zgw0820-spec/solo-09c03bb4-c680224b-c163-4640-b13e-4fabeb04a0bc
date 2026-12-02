"""崩溃安全的定长槽位环形日志存储（单同步提交版）。

背景
----
旧版每录入一条都要 ``写 meta.tmp -> fsync -> rename 覆盖 meta.dat ->
fsync 目录``，再加上数据文件自身的一次 fsync，每条记录产生 3 次持久化
同步和一次"临时元数据换文件"。本版把提交点收敛到数据文件本身：

* 逻辑窗口 = 最近 64 条已提交记录；物理槽位 = 65 个（窗口 64 + 1 个空闲槽）。
  追加永远写当前空闲槽；已提交的 64 个槽位在追加期间绝不被触碰。
  槽位映射 ``slot(seq) = (seq - 1) % 65``：任意 64 个连续序号占 64 个不同
  槽位，唯一空闲槽恰好是 ``slot(next_seq)``。
* 每条记录自带 magic + 序号 + payload CRC32，槽位记录本身就是提交记录，
  不需要额外的原子元数据换文件。此外每个槽尾 4 字节保存"头封条"
  （CRC32(16 字节头)；旧格式该位置恒为 0，按无封条旧记录兼容），
  保证只落盘一部分的撕裂/新旧混杂目标槽不会被误判成追加后的完整记录。
  录入协议只有三步：

      1. pwrite 新记录到空闲槽（只改写已有 faults.dat 的内容）；
      2. 把兼容用 meta.dat 就地 pwrite 成新 next_seq（不建临时文件、
         不 rename、不 fsync——它只是提示，不是恢复权威）；
      3. os.fsync(faults.dat 的 fd) —— 整条录入唯一的持久化同步；
         fsync 返回后记录才视为落盘，此时才向调用方返回序号。

  因此每次录入恰好 1 次 fsync、0 次 rename/临时文件；卷在 ``__init__``
  准备阶段（首次建卷时的 ftruncate/fsync/目录 fsync）不属于录入路径。

崩溃恢复
--------
掉电/ kill -9 时新写入可能只落盘一部分。重启后扫描全部 65 个槽位并逐条
校验 magic/序号映射/CRC：

* 新槽位完整有效 -> 扫描到追加后的序号 S，恢复出追加后的完整窗口；
* 新槽位缺失/撕裂/CRC 不符 -> 该槽位要么仍是上一轮滚出的旧记录（序号
  S-65，映射相同且本身合法），要么无效；扫描启发式取最高的完整连续
  窗口，必然是追加前的窗口 [S-64, S-1]。

两种结果都是"追加前或追加后的完整窗口"，窗口内序号连续、无损坏条目；
已确认（fsync 已返回、序号已应答）的记录一定完整落在盘上且不会被覆盖。

旧卷兼容
--------
磁盘格式与旧版完全一致：faults.dat 仍是 65×(16+1040)=68640 字节定长槽，
meta.dat 仍是 ``<H Q>`` magic+next_seq 再加 4 字节 CRC 的 14 字节文件。
旧版写出的卷可直接用本类打开：恢复以槽位扫描为准，得到的 next_seq 与
旧 meta.dat 一致；随后本版会把 meta.dat 就地修到同一值，旧工具/旧版本
也仍能解析。旧协议崩溃残留的 meta.tmp 会在打开时清理。

磁盘占用
--------
faults.dat 恒定 68640 B；meta.dat 14 B；新协议运行期不产生 meta.tmp。
按 4 KiB 块计，整卷（含目录与任何残留临时文件）最坏约 80 KiB，
低于 112 KiB（114688 B）预算；``/stats`` 实时核算。
"""

import os
import struct
import threading
import time
import zlib

WINDOW = 64                 # 对外开放续读的最近条数
SLOTS = WINDOW + 1          # 物理槽位数（多 1 个空闲槽用于崩溃安全追加）
MAX_FIELD_BYTES = 1024      # 设备号 + 故障摘要合计上限（1 KiB）

_HEADER = struct.Struct("<H Q H I")   # magic, seq, payload_len, crc32(payload)
_MAGIC = 0x4653                       # 'FS'
_PAYLOAD_CAP = 1040                   # ts(8) + dev_len(2) + 1024 = 1034，取整
SLOT_SIZE = _HEADER.size + _PAYLOAD_CAP
DATA_FILE = "faults.dat"

# 槽尾 4 字节"头封条"：CRC32(整个 16 字节头)。最大 payload 仅 1034 字节，
# 记录最多写到槽内偏移 1050，故槽尾 [1052,1056) 旧格式从不写入（恒为 0）。
# 新引擎每条记录把封条写在槽尾；恢复时封条不符说明头部被撕裂/新旧混杂，
# 该槽不得算作追加后的完整记录。封条为 0 时按旧版无封条记录兼容读取。
SEAL_SIZE = 4
SEAL_OFFSET = SLOT_SIZE - SEAL_SIZE
_PAYLOAD_MIN = 10                     # payload 固定前缀 ts(8)+dev_len(2)

_META_BODY = struct.Struct("<H Q")    # magic, next_seq
_META_MAGIC = 0x4D54                  # 'MT'
META_FILE = "meta.dat"
META_TMP = "meta.tmp"
_META_BLOB_SIZE = _META_BODY.size + 4  # 10 字节体 + 4 字节 CRC = 14

_DISK_BUDGET = 112 * 1024             # 日志+元数据+临时文件+目录合计上限


def build_slot_image(seq, dev_b, sum_b, ts=None):
    """构造一个完整 1056 字节槽镜像：头 + payload + 零填充 + 槽尾头封条。

    录入时一次 pwrite 整槽，保证头、payload、封条同批进入页缓存；
    测试注入撕裂镜像时也复用本函数构造"真实的新写入"。
    """
    if ts is None:
        ts = int(time.time())
    payload = struct.pack("<q H", ts, len(dev_b)) + dev_b + sum_b
    header = _HEADER.pack(_MAGIC, seq, len(payload), zlib.crc32(payload))
    seal = struct.pack("<I", zlib.crc32(header) & 0xFFFFFFFF)
    img = bytearray(SLOT_SIZE)
    img[0:_HEADER.size] = header
    img[_HEADER.size:_HEADER.size + len(payload)] = payload
    img[SEAL_OFFSET:SEAL_OFFSET + SEAL_SIZE] = seal
    return bytes(img)


class LogStore:
    def __init__(self, directory):
        self.dir = os.path.abspath(directory)
        os.makedirs(self.dir, exist_ok=True)
        self._lock = threading.Lock()
        self._data_path = os.path.join(self.dir, DATA_FILE)
        self._meta_path = os.path.join(self.dir, META_FILE)

        # 清理旧版"临时元数据换文件"协议可能残留的 meta.tmp。
        # 新协议本身不再创建任何临时文件。
        try:
            os.unlink(os.path.join(self.dir, META_TMP))
        except FileNotFoundError:
            pass

        new_data = not os.path.exists(self._data_path)
        self._fd = os.open(self._data_path, os.O_RDWR | os.O_CREAT, 0o600)
        if new_data:
            os.ftruncate(self._fd, SLOTS * SLOT_SIZE)

        # 兼容元数据文件：旧卷自带；新卷在准备阶段创建。
        # 它只保存 next_seq 提示，崩溃恢复不依赖它（见模块文档）。
        self._meta_fd = os.open(self._meta_path, os.O_RDWR | os.O_CREAT, 0o600)

        # 槽位扫描为唯一权威，恢复窗口与下一序号，并把 meta 提示修一致。
        self._meta_hint_at_open = self._read_meta_hint()
        self.next_seq = self._recover_next()
        self._write_meta_hint(self.next_seq)

        # 仅在首次创建数据卷时做一次性卷准备同步；每次录入的 fsync
        # 发生在 append() 内，与此处无关。
        if new_data:
            os.fsync(self._fd)
            self._fsync_dir()

    # ---------- 基础工具 ----------

    def _fsync_dir(self):
        dirfd = os.open(self.dir, os.O_DIRECTORY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)

    def _read_meta_hint(self):
        """读取旧格式 meta.dat；缺失/撕裂/CRC 错一律返回 None。"""
        try:
            if os.fstat(self._meta_fd).st_size != _META_BLOB_SIZE:
                return None
            blob = os.pread(self._meta_fd, _META_BLOB_SIZE, 0)
        except OSError:
            return None
        if len(blob) != _META_BLOB_SIZE:
            return None
        body, crc = blob[:_META_BODY.size], blob[_META_BODY.size:]
        if zlib.crc32(body) != struct.unpack("<I", crc)[0]:
            return None
        magic, nxt = _META_BODY.unpack(body)
        if magic != _META_MAGIC or nxt < 1:
            return None
        return nxt

    def _write_meta_hint(self, next_seq):
        """就地刷新 meta.dat（14 字节定长覆盖，无临时文件、无 rename、无 fsync）。

        该文件只是兼容/提示副本：掉电撕裂后由 CRC 识别并退回槽位扫描，
        因此这里的写入失败或未即时落盘都不影响日志正确性。
        """
        body = _META_BODY.pack(_META_MAGIC, next_seq)
        blob = body + struct.pack("<I", zlib.crc32(body))
        try:
            os.pwrite(self._meta_fd, blob, 0)
        except OSError:
            pass

    # ---------- 崩溃恢复 ----------

    def _decode_slot(self, k):
        """完整校验第 k 个槽，返回 (seq, ts, device, summary)；任何不一致返回 None。

        校验链：magic/序号-槽位映射/长度下界与上界 -> payload CRC32 ->
        槽尾头封条（新引擎记录必须匹配；全 0 视为旧版无封条记录）->
        payload 结构与 UTF-8 解码。这样任意部分落盘造成的撕裂/新旧混杂
        目标槽都不会被误判为追加后的完整记录。
        """
        off = k * SLOT_SIZE
        hdr = os.pread(self._fd, _HEADER.size, off)
        if len(hdr) < _HEADER.size:
            return None
        magic, seq, plen, crc = _HEADER.unpack(hdr)
        if magic != _MAGIC or plen < _PAYLOAD_MIN or plen > _PAYLOAD_CAP:
            return None
        if (seq - 1) % SLOTS != k:
            return None
        payload = os.pread(self._fd, plen, off + _HEADER.size)
        if len(payload) != plen or zlib.crc32(payload) != crc:
            return None
        seal_blob = os.pread(self._fd, SEAL_SIZE, off + SEAL_OFFSET)
        if len(seal_blob) == SEAL_SIZE:
            stored_seal = struct.unpack("<I", seal_blob)[0]
            if stored_seal != 0 and stored_seal != zlib.crc32(hdr) & 0xFFFFFFFF:
                return None
        try:
            ts, dlen = struct.unpack("<q H", payload[:10])
            if dlen > plen - 10:
                return None
            device = payload[10:10 + dlen].decode("utf-8")
            summary = payload[10 + dlen:].decode("utf-8")
        except (struct.error, UnicodeDecodeError):
            return None
        return seq, ts, device, summary

    def _scan_valid_seqs(self):
        """扫描 65 个槽位，返回完整合法的记录序号集合。"""
        valid = set()
        for k in range(SLOTS):
            decoded = self._decode_slot(k)
            if decoded is not None:
                valid.add(decoded[0])
        return valid

    @staticmethod
    def _next_from_valid(valid):
        """取最高的完整连续窗口末尾序号 +1 作为下一序号。

        65 槽 + 64 窗口 + 唯一空闲槽的不变量保证：一次未完成追加只会让
        目标槽在"旧滚出记录 / 撕裂 / 完整新记录"之间变化，所以本函数
        的结果必然是追加前或追加后的完整窗口边界。
        """
        if not valid:
            return 1
        for s in sorted(valid, reverse=True):
            lo = max(1, s - WINDOW + 1)
            if all(x in valid for x in range(lo, s + 1)):
                return s + 1
        return 1

    def _recover_next(self):
        return self._next_from_valid(self._scan_valid_seqs())

    # ---------- 追加（每条恰好一次 fsync） ----------

    def append(self, device, summary):
        """追加一条记录，返回分配的序号。

        只有一次 os.fsync（数据文件）；fsync 成功即落盘确认，之后才返回
        序号。编码/校验失败在触碰槽位之前抛出，原窗口不变。
        """
        dev_b = device.encode("utf-8")
        sum_b = summary.encode("utf-8")
        if len(dev_b) + len(sum_b) > MAX_FIELD_BYTES:
            raise ValueError("设备号+故障摘要合计超过 1 KiB")
        with self._lock:
            seq = self.next_seq
            slot = (seq - 1) % SLOTS
            # 1. 一次 pwrite 写完整空闲槽镜像（头+记录+槽尾封条）；
            #    已提交的 64 个槽位不受影响。
            os.pwrite(self._fd, build_slot_image(seq, dev_b, sum_b),
                      slot * SLOT_SIZE)
            # 2. 兼容元数据就地刷新（已有文件内容改写；无临时文件/换名/同步）。
            self._write_meta_hint(seq + 1)
            # 3. 唯一的持久化同步：返回前确认记录已落盘。
            os.fsync(self._fd)
            self.next_seq = seq + 1
            return seq

    # ---------- 读取 ----------

    def _read_slot(self, seq):
        k = (seq - 1) % SLOTS
        decoded = self._decode_slot(k)
        if decoded is None or decoded[0] != seq:
            return {"seq": seq, "corrupt": True}
        got_seq, ts, device, summary = decoded
        return {"seq": got_seq, "ts": ts, "device": device, "summary": summary}

    def read_page(self, after, limit):
        """按同一窗口返回一页：after 之后最多 limit 条 + 因覆盖漏掉的区间。"""
        limit = max(1, min(WINDOW, limit))
        after = max(0, after)
        with self._lock:
            hi = self.next_seq - 1
            lo = max(1, hi - WINDOW + 1)
            missed = []
            start = after + 1
            if start < lo:
                missed.append([start, lo - 1])   # 这些序号已被覆盖，无法补读
                start = lo
            entries = []
            end = min(hi, start + limit - 1)
            for seq in range(start, end + 1):
                entries.append(self._read_slot(seq))
            next_after = entries[-1]["seq"] if entries else after
            return {
                "window": [lo, hi],       # 本页所依据的窗口
                "missed": missed,         # 因覆盖漏掉的序号区间
                "entries": entries,
                "next_after": next_after, # 翻下一页时填入的 after
            }

    # ---------- 统计 ----------

    def stats(self):
        files = {}
        total_apparent = 0
        total_blocks = 0
        for name in (DATA_FILE, META_FILE, META_TMP):
            p = os.path.join(self.dir, name)
            try:
                st = os.stat(p)
            except FileNotFoundError:
                continue
            files[name] = {"bytes": st.st_size, "disk_bytes": st.st_blocks * 512}
            total_apparent += st.st_size
            total_blocks += st.st_blocks * 512

        # 整个日志卷的真实占用：目录内所有普通文件（含任何残留临时文件）
        # 加上目录自身的磁盘块。
        volume_apparent = 0
        volume_disk = 0
        dir_entries = []
        try:
            for name in os.listdir(self.dir):
                p = os.path.join(self.dir, name)
                try:
                    st = os.stat(p)
                except FileNotFoundError:
                    continue
                dir_entries.append(name)
                if os.path.isfile(p):
                    volume_apparent += st.st_size
                    volume_disk += st.st_blocks * 512
            dst = os.stat(self.dir)
            volume_disk += dst.st_blocks * 512
            volume_apparent += dst.st_size
        except OSError:
            pass

        with self._lock:
            hi = self.next_seq - 1
            lo = max(1, hi - WINDOW + 1)
            next_seq = self.next_seq

        return {
            "window": [lo, hi],
            "next_seq": next_seq,
            "protocol": "single-fsync-slot-commit",
            "fsync_per_append": 1,
            "meta_hint_next_at_open": self._meta_hint_at_open,
            "files": files,
            "dir_entries": sorted(dir_entries),
            "total_bytes": total_apparent,          # 三个已知日志文件的表观字节
            "total_disk_bytes": total_blocks,       # 三个已知日志文件的磁盘块
            "volume_bytes": volume_apparent,        # 整卷（含目录/临时文件）表观
            "volume_disk_bytes": volume_disk,        # 整卷实际磁盘占用
            "disk_budget_bytes": _DISK_BUDGET,
            "within_budget": volume_disk <= _DISK_BUDGET
                             and total_blocks <= _DISK_BUDGET,
        }

    def close(self):
        for fd in (self._fd, self._meta_fd):
            try:
                os.close(fd)
            except OSError:
                pass
