"""满窗断电恢复混沌工作进程：用新引擎在同一卷上无限追加，直到被 SIGKILL。

每条记录的摘要自带它被分配到的序号（worker 在单进程锁内先读 next_seq
再 append，二者一致），父进程重启后可逐条核对"内容↔序号"是否对齐，
从而发现撕裂/错槽/窗口混杂。
"""
import os
import sys

APP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
sys.path.insert(0, os.path.abspath(APP_DIR))

from logstore import LogStore  # noqa: E402


def main():
    data_dir = sys.argv[1]
    run_id = sys.argv[2]
    store = LogStore(data_dir)
    i = 0
    while True:
        expected = store.next_seq
        seq = store.append(
            f"SW-{expected % 13}-{run_id}",
            f"CHAOS run={run_id} seq={expected} i={i}",
        )
        if seq != expected:
            raise AssertionError(f"seq mismatch: got {seq}, expected {expected}")
        i += 1


if __name__ == "__main__":
    main()
