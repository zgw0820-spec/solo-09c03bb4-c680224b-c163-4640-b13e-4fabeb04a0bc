# 交换机故障本地留存网页（单同步提交版）

网关与中心失联期间，在网关侧单进程留存新发生的交换机故障，恢复后由中心续读。

本版针对"每记一条都写临时元数据再换文件、磁盘同步过多"的问题重写了提交
协议：**卷准备好后，每次录入只改写已有文件内容，整条录入最多 1 次
`fsync`，确认落盘后才返回序号**；掉电导致新写入只落盘一部分时，重启仍
恢复出"追加前或追加后"的完整 64 条窗口；旧版卷可直接挂载，记录与下一
序号原样保留。

## 运行

```bash
docker compose up --build     # 打开 http://localhost:8000 （含 /healthz 健康检查）
```

无 Docker 时也可直接跑（与 Dockerfile 同一启动命令、同一依赖版本）：

```bash
pip install -r app/requirements.txt
cd app && DATA_DIR=./data uvicorn main:app --host 0.0.0.0 --port 8000 --workers 1
```

> 本开发沙箱内没有 Docker CLI / daemon（仅有 Node 镜像自带的
> `docker-entrypoint.sh`，无 `/var/run/docker.sock`），因此 Compose 未在
> 此环境实际拉起；已做的替代验证见下文"自测结果"：compose YAML 解析通过、
> Dockerfile 静态核对，并把 `app/requirements.txt` 的**精确锁定版本**
> （fastapi 0.165.0 / uvicorn[standard] 0.55.0）装进隔离目录后用同一
> uvicorn 命令实跑了网页与接口冒烟。

## 接口（契约不变）

| 接口 | 说明 |
|---|---|
| `POST /faults` | 录入 `{device, summary}`，两项 UTF-8 字节合计 ≤ 1024（1 KiB），返回分配的序号 `{"seq": N}` |
| `GET /faults?after=N&limit=L` | 续读：按同一窗口返回 N 之后最多 L 条（L≤64），并给出 `missed`（因覆盖漏掉的序号区间）、`window`、`next_after` |
| `GET /` | 值班员网页：录入表单（实时字节计数）+ 填最后读到的序号翻页 |
| `GET /healthz` | 健康检查（Dockerfile HEALTHCHECK 使用） |
| `GET /stats` | 窗口、下一序号、协议字段、各文件字节/磁盘块、整卷占用与 112 KiB 预算校验 |

## 存储设计（`app/logstore.py`）

- 日志从 1 连续编号；逻辑窗口 = 最近 64 条，物理槽位 = 65 个（64 + 1 空闲槽）。
  槽位映射 `slot(seq) = (seq-1) % 65`：任意 64 个连续序号占满 64 个不同
  槽位，唯一空闲槽恰好是 `slot(next_seq)`。追加永远写空闲槽，已提交的 64
  个槽位在写入期间绝不被触碰（回绕时目标槽里只是一条已滚出窗口的旧记录）。
- **每条槽记录本身就是提交记录**：16 B 头（magic `FS` + 序号 + payload
  长度 + payload CRC32）+ payload（Unix 秒时间戳 + 设备号长度 + 设备号
  + 摘要）。每个槽尾 4 B 另有"头封条" `CRC32(16B 头)`（槽布局 1056 B，
  最大 payload 只用 1034 B，槽尾 4 B 在旧格式中从不写入、恒为 0，故旧卷
  按"无封条旧记录"兼容读取）。封条用于识别头部被撕裂/新旧混杂的目标槽，
  防止残缺追加被误判成追加后的完整记录。
- **录入协议（每条恰好 1 次持久化同步）**：
  1. 一次 `pwrite` 把完整 1056 B 槽镜像（头+记录+零填充+封条）写入空闲槽
      ——只改写已存在的 `faults.dat`；
  2. 把兼容用 `meta.dat`（旧 `<H Q>+CRC` 的 14 B 格式）就地 `pwrite` 成
     新 `next_seq`——**不写 meta.tmp、不 rename、不 fsync**，它只是提示
     副本，恢复权威是槽位扫描；
  3. `os.fsync(faults.dat 的 fd)` —— 本条唯一的同步；返回成功后记录才
     确认，随后 `append()` 才返回序号、HTTP 才应答。
  对比旧协议每条 `fsync(数据)` + `fsync(meta.tmp)` + `rename` +
  `fsync(目录)` 共 3 次同步和一次临时文件换名；新协议每条 1 次 fsync、
  0 次 rename/临时文件。卷的首次创建准备（ftruncate、建 meta.dat、
  一次性 fsync 数据文件与目录）只在 `LogStore()` 初始化新卷时发生，
  不属于录入路径。
- **崩溃恢复**：打开卷时扫描 65 个槽并做全链校验（magic/序号-槽映射/
  长度/payload CRC/头封条/UTF-8 结构），取最高的"完整连续窗口"边界作为
  `next_seq`，再把 meta.dat 就地修到同一值。断电时若新槽完整落盘，恢复
  追加后窗口 `[S-63, S]`；若新槽缺失/撕裂/封条不符，则目标槽要么仍是
  滚出的旧记录 `S-65`（映射相同且合法），要么被判无效，恢复追加前窗口
  `[S-64, S-1]`。两种结果都是序号连续、无损坏条目的完整窗口；已应答的
  记录都经过 fsync，必然完整且不会被后续追加覆盖。旧协议崩溃残留的
  `meta.tmp` 在打开时清理；meta.dat 损坏/被篡改同样退回槽位扫描重建。
- **旧卷兼容**：磁盘格式与基线（git `f2e6951` 的 `app/logstore.py`）
  完全一致，旧卷可直接挂载；扫描得到的下一序号与旧 meta.dat 一致。
  新引擎会把 meta.dat 就地刷新为同一格式，旧版引擎也仍能解析并续写
  （专项测试做了新旧引擎交替写）。
- **磁盘预算**：`faults.dat` 恒定 65×1056 = 68640 B；`meta.dat` 14 B；
  新协议运行期不产生 `meta.tmp`。200 条满长记录充分回绕后实测：
  数据文件磁盘块 69632 B + meta 4096 B = 73728 B；计入目录自身整卷
  77824 B（76 KiB）；即使再放入一个 14 B 临时文件，`os.walk` 独立核算
  整卷 81920 B（80 KiB），均 ≤ 112 KiB（114688 B）。`/stats` 的
  `within_budget` 按整卷磁盘块实时判定。

## 自测结果

所有核对在本沙箱（Linux 7.0，Python 3.11.2，gcc 可用，无 Docker）完成；
脚本均在 `tests/` 下，可重复执行。

### 1. 新需求专项：`python3 tests/verify_requirements.py`（纯标准库）

六个节全部 PASS，共 **44766 项断言**（计数含矩阵中逐槽、逐条内容核对）：

- **A 单条同步次数**：monkeypatch `os.fsync/os.fdatasync`，前 5 条逐条
  断言每次 `append` 恰好 1 次 fsync 且 fd 就是 `faults.dat`；再连续 70 条
  （跨过 seq 65 第一次回绕）累计恰好 70 次；读页、`/stats`、以及在已有
  卷上重开恢复均为 0 次 fsync。
- **B 无临时文件/换文件**：80 条追加（跨回绕）前后目录条目恒为
  `['faults.dat','meta.dat']`；`os.replace/os.rename/os.unlink` 与
  `O_CREAT` 新建事件均为 0；始终无 `meta.tmp`。
- **C 旧卷直接挂载**：用字节原样 vendored 的基线引擎
  `tests/oldformat_v1.py`（= git `f2e6951:app/logstore.py`）按旧协议写
  130 条。新引擎挂载后 `meta_hint_at_open=131`、扫描 `next_seq=131`、
  窗口 `[67,130]`、`missed=[[1,66]]`、64 条原内容逐条一致；续写
  seq 131 并重启读回；旧引擎能读新引擎刷新的 meta.dat（next=132）并
  按旧协议写 seq 132，新引擎再读回（next=133）；另验证残留
  `meta.tmp` 被清理、meta.dat 被 `0xff` 毁掉后扫描重建 `[67,130]`。
- **D 满窗断电恢复矩阵**：在 BASE = 64 / 70 / 130 / 200（即窗口已写满、
  分别处于首次满窗/回绕初期/深回绕）时，对下一条 seq 65/71/131/201 的
  目标槽注入数百种"部分落盘"镜像：完整 1056 B 槽镜像的关键前缀长度
  （头区 0–24、中段与 512 B 扇区边界、封条区 1050–1056、全长）、
  大 payload 前缀、按 512 B 扇区枚举的新旧混合（每基址 8 种 mask）、
  半槽撕裂叠加 meta.dat 损坏。每个用例重启后断言：窗口只能是追加前
  `[BASE-63, BASE]` 或追加后 `[BASE-62, BASE+1]`；序号连续、无
  corrupt；仍在窗口内的已确认种子记录内容与写入时完全一致；从恢复边界
  续写并再次重启确认持久。全部通过。
- **E 112 KiB 预算**：200 条、设备号+摘要合计正好 1024 B 的记录充分
  回绕后，`volume_disk_bytes=77824`；人为放入 14 B `meta.tmp` 后
  `volume_disk_bytes=81920`，`os.walk` 独立核算同为 81920，均
  ≤ 114688；`faults.dat` 恒为 68640 B。
- **F 真实 kill -9 多轮混沌**：`tests/chaos_worker.py` 用新引擎无限
  追加（摘要自带所分配序号），父进程预填 66 条后连续 6 轮启动 worker
  并在 0.12–0.9 s 后 `SIGKILL`，每轮重开校验窗口连续完整、无损坏、
  每条摘要与序号对齐、父进程哨兵续写并重启持久；第 6 轮崩溃前序号已
  推进到 1254，6 轮全部满足不变量。

### 2. syscall 边界同步计数：`bash tests/run_syscall_sync_check.sh`

用 gcc 编译 `tests/sync_trace.c`（LD_PRELOAD 拦截 `fsync/fdatasync` 并
打印目标 `/proc/self/fd` 路径）。先准备好卷，再在**已有卷**上追加 5 条：
进程总计 `fsync=5`、`fdatasync=0`，5 次 fsync 全部指向
`.../faults.dat`——即系统调用层面也是每条录入恰好一次持久化同步，
打开/恢复/关闭路径无隐藏同步。

另有 HTTP 全链路版本 `bash tests/run_http_sync_check.sh python3 /tmp/dockerlibs`：
在拦截器下用 Dockerfile 锁定依赖启动真实 uvicorn，新建卷启动时有 2 次
准备同步（数据文件 + 目录），随后**一次 `POST /faults` 仅新增 1 次 fsync
且指向 `faults.dat`**，响应 `{"seq":1}`。

### 3. 原有端到端回归：`PYTHONPATH=<含 fastapi,uvicorn> python3 tests/test_e2e.py`

`tests/test_e2e.py`（8 组场景：编号、1 KiB 边界、64 窗口与漏号翻页、
非法追加保窗、磁盘预算、kill -9 已确认不丢、写入中 kill -9、meta 损坏
重建）在新引擎上全部通过。使用与 Dockerfile 相同的锁定版本
（fastapi 0.165.0 + uvicorn 0.55.0，Python 3.11）运行时输出
"全部通过：106 项检查"，其中写入中 kill -9 一组在 0.4 s 写入窗口内
已有 **177 条**确认记录，重启后窗口连续、内容逐条一致、序号续接。
（该脚本的计数含崩溃组按已确认条数展开的断言，机器负载高时计数会
变化，但任何断言失败都会以非零退出。）

### 4. 网页冒烟（精确锁定依赖栈）

用 `/tmp/dockerlibs`（按 `app/requirements.txt` 精确版本安装）执行
`DATA_DIR=/tmp/gsb_smoke_data python -m uvicorn main:app --port 8011`：
`GET /healthz` → `{"ok":true}`；`POST /faults` 两条中文故障返回
`seq=1,2` 且 UTF-8 内容完整读回；`GET /` 返回 200 且包含录入表单、
1024 字节计数、"仅最近 64 条"续读与漏号提示脚本；`GET /stats` 返回
`protocol=single-fsync-slot-commit`、`fsync_per_append=1`、预算
`within_budget=true`。

## 文件说明

| 文件 | 说明 |
|---|---|
| `app/logstore.py` | 重写后的单同步槽位环形日志引擎（格式向后兼容） |
| `app/main.py` | FastAPI 网页与接口（未改动，契约不变） |
| `app/Dockerfile` | 增加 `/healthz` HEALTHCHECK；启动命令不变 |
| `docker-compose.yml` | 单服务 + 命名卷 `faultdata:/data`（未改动，YAML 已解析校验） |
| `tests/test_e2e.py` | 原有 8 组端到端回归（未改动，全部通过） |
| `tests/verify_requirements.py` | 本次新需求专项核对（A–F 六节） |
| `tests/oldformat_v1.py` | 基线 v1 引擎的字节原样副本，用于旧卷兼容测试 |
| `tests/chaos_worker.py` | kill -9 混沌测试的追加工作进程 |
| `tests/sync_trace.c` / `sync_driver.py` / `run_syscall_sync_check.sh` | syscall 级 fsync 计数核对（直驱引擎） |
| `tests/run_http_sync_check.sh` | syscall 级 fsync 计数核对（真实 uvicorn + 一次 POST） |

## 未完成 / 注意事项

- **本沙箱无 Docker 运行时**，`docker compose up --build` 未实际执行；
  已用 YAML 解析、Dockerfile 静态核对、精确依赖版本 + 同一 uvicorn
  命令实跑替代验证。在有 Docker 的环境中应先跑一次
  `docker compose up --build` 做最终确认（镜像构建需能访问 PyPI）。
- 未做认证/鉴权，假定部署在网关侧受信网络；暴露到非受信网络前应加
  反向代理与访问控制。
- 单进程设计：存储引擎靠进程内 `threading.Lock` 保证一致性，
  Compose/uvicorn 必须保持 `--workers 1`（Dockerfile 已固定）；
  多进程/多副本不能共用同一卷。
- 时间戳为服务器本地 Unix 秒，未做时钟回拨防护；序号由槽位扫描与
  进程内计数器维护，不依赖时钟，不影响正确性。
- 正确性假设底层文件系统为本地持久化卷（ext4/xfs/overlay 等）且
  fsync/扇区写语义正常；整盘坏块、文件系统不保证写入顺序等极端情况
  超出设计假设。头封条与 CRC 能识别撕裂，但无法抵御介质级静默损坏。
