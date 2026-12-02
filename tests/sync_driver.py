"""syscall 同步计数驱动：在已准备好的卷上追加 N 条。

用法: python3 tests/sync_driver.py <data_dir> <n>
配合 LD_PRELOAD=/tmp/sync_trace.so 使用：卷由第一次运行预先建好，
本次运行打开已有卷（初始化路径不应有 fsync），N 条追加应恰好产生 N 次
fsync 系统调用，且全部指向 faults.dat。
"""
import os
import sys

APP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
sys.path.insert(0, os.path.abspath(APP_DIR))

from logstore import LogStore  # noqa: E402


def main():
    data_dir = sys.argv[1]
    n = int(sys.argv[2]) if len(sys.argv) > 2 else 5
    store = LogStore(data_dir)
    start = store.next_seq
    for i in range(n):
        seq = store.append("SW-SYNC", f"sync-driver seq={start + i} i={i}")
        assert seq == start + i
    store.close()
    print(f"DRIVER_DONE dir={data_dir} start={start} n={n}")


if __name__ == "__main__":
    main()
