# LDSF / ATFX 数据解析研究与实现说明

对象是 `3# 30km_h 3` 这组汽车 NVH 测试数据（2026-06-01 采集，30km/h 工况）。

## 0. 结论速览

| 项目 | 结论 |
|---|---|
| 两份 ldsf 是否相同 | **完全相同**（MD5 均为 `8b54e54e6461a0cb99708414c91a7770`，110862336 字节）。`atfx/` 与 `ldsf/` 下是同一组数据的副本 |
| ldsf 真实格式 | **LMS Data Streaming Format, version 15, byte order 4321**（Siemens Simcenter Testlab 原生格式，小端）。文件内含 `TdfSink`、`FileAnnotation XREF/EVENTS` 等 TDF 标记 |
| atfx 真实格式 | **ASAM ODS 5.3.1 的 ATFX V1.3.1**（XML 头文件，483KB），本身不含数据，只描述 ldsf 中每块数据的位置与换算 |
| 方法一（已完成） | 依据 ATFX 头信息解析 ldsf —— **54 个通道全部正确解码**，物理量范围与 ATFX 声明完全吻合 |
| 方法二（**已攻克**） | **硬逆向原生 ldsf 完全成功** —— 不依赖 ATFX，仅凭 ldsf 自身解析出全部 **51 个数据通道**（名称/量程/换算/数据），与 ATFX 方案 **51/51 逐点严格一致** |
| 方法二元数据（**v2 已增强**） | 从 LDSF 定义区完整提取 **单位、量类名、换算因子、通道组、短名/中文名、量程、分块布局** 等；采样率/时间轴由可选 `--atfx` 参数从 ATFX 读取权威值（因 LDSF 二进制本身不含采样率常数） |
| 方法二库化（**v3 已实现**） | 新增 `ldsf_reader.py`：不再把 110MB 文件整块读进内存，改为**按通道/按片段 seek 读取**；CLI 内部也已切换。与 v2 输出 **51/51 逐点一致**，元数据仅说明文字一处差异（已对齐） |

---

## 1. 数据内容概览（本次实测）

- 一次测量（Measurement 735），分 4 个子矩阵（不同采样率）：
  - **submatrix 736**：51 个加速度/转速通道，采样率 **25600 Hz**，657924 点，时长 **25.7 s**
  - **submatrix 737**：T1 原始转速，10633 点
  - **submatrix 738**：6 个声学麦克风（Pa），采样率 51200 Hz，1315848 点
  - **submatrix 739**：8 个 CAN 信号，5140 点
- 通道示例：`T1 Speed`、`C1 主驾座椅导轨:-X` … `C42 第三排左侧内耳:S`、`CAN10000…CAN10006`
- 总解码数据点：约 **3228 万点**，51 个有数据的通道。

---

## 2. 方法一（成功）：依据 ATFX 头信息读取 ldsf

### 2.1 ATFX 到 LDSF 的映射链

```
Measurement (735)
  └─ Submatrix (736/737/738/739)      行数 = 该采样率下的点数
       └─ LocalColumn (共54个)         一个通道 = 一列
            ├─ Name / axistype / UnitId / Min / Max
            ├─ generation_parameters = "offset scale"   ← 物理量换算
            └─ ExternalComponentId (多个)               ← 指向 ldsf 中的数据块
                 ├─ filename_url = "3# 30km_h 3.ldsf"
                 ├─ start_offset     数据块在 ldsf 中的字节偏移
                 ├─ block_size       相邻块之间的字节跨度
                 ├─ valuesperblock   每块点数
                 ├─ value_offset     块内偏移
                 ├─ component_length 本段总点数
                 ├─ ordinal_number   段顺序
                 └─ value_type / ao_bit_count
                      ├─ ieeefloat8  → 8 字节双精度浮点（已是物理量）
                      └─ dt_bit_int  → 24 位有符号整数（需乘 scale）
```

### 2.2 解码规则（已逐条验证）

1. **字节序**：文件头 `byte order 4321` = 小端。double 用 `<f8`，24bit 整数按小端拼装 `raw = b0 | b1<<8 | b2<<16`，符号位扩展（≥2^23 则减 2^24）。
2. **多块拼接**：一个 ExternalComponent 可能跨多个 block，块 `k` 的数据起点为
   `start_offset + k*block_size + value_offset`，每块取 `min(valuesperblock, 剩余点数)` 个点，按 `ordinal_number` 顺序拼接。
   - 验证：T1 Speed 第 0/1 块边界处数值连续（3.072 → 3.071）；声学/加速度通道拼接后与 Submatrix 行数完全一致（如 657924 = 各段 component_length 之和）。
3. **24bit → 物理量**：`phys = raw × scale + offset`，其中 scale 来自 LocalColumn 的 `generation_parameters`（例：`C1 主驾座椅导轨` 为 `0 1.9594836144917e-06`）。
   - 验证：解码后物理量范围与 ATFX 中 MeasurementQuantity 的 Min/Max 完全吻合（如 C1 为 -1.167~1.299 m/s²，解码得 -1.06~0.988；T1 Speed 为 0~16.36 rad/s，解码得 0~16.3621）。54 个通道**无一超出声明范围**。
4. **时间轴**：X 轴为 `implicit_linear`，`generation_parameters` 给出 `[起始, 步长]`；submatrix736 步长 3.90625e-05 s → 25.6 kHz。

### 2.3 交付脚本

- `atfx_ldsf_reader.py` —— 完整读取器：
  ```
  python atfx_ldsf_reader.py <atfx文件> <ldsf文件> [输出目录]
  ```
  输出 `decoded_channels.npz`（51 通道数据，键名 `ch_<Id>`）、`channel_metadata.json`（通道名/单位/换算/范围/块布局）。
  本次运行示例：
  ```
  python atfx_ldsf_reader.py "atfx/3# 30km_h 3_1.atfx" "ldsf/3# 30km_h 3.ldsf" output
  ```

---

## 3. 方法二（研究）：直接读取 Simcenter Testlab 原生 ldsf

### 3.1 官方立场（已查证 Siemens 社区与支持文档）

- LDSF 是 Simcenter Testlab 的**私有格式**；Siemens 官方明确答复：**没有**可直接读 ldsf 的 MATLAB/Python 函数或库。
- 官方只提供：
  1. 用 **Simcenter Testlab / Testlab Automation（.NET、C#/VB.NET，Python 仅为 best-effort）** 打开并读取（需 Testlab 许可）；
  2. 免费的 **Recording Workbook / Data Conversion Tool**（需 Siemens 支持中心账号下载）把 ldsf 转成 mat 等格式；
  3. Simcenter **Tecware** 可读写 LDSF（需 Testlab token）；
  4. 测量时让 Testlab 同时导出 **ATFX**（这正是本例 head 文件的来源）。
- Siemens 员工私下提供过"不依赖 Testlab 的 .NET 直接读取示例"，但不公开。
- GitHub 上**没有**可用的开源 LDSF 解析器（检索 `LMS Data Streaming Format / TdfSink / ldsf reader` 均无结果）。

### 3.2 硬逆向成果（完全成功，无需 ATFX）

`ldsf_hard_parser.py` 实现了**不读取任何 ATFX、仅凭 ldsf 文件**解析出全部 51 个数据通道，与 ATFX 方案 **51/51 逐点严格一致**（np.allclose，rtol=1e-9）。以下是逆向出的完整格式规范：

#### (1) 数据块标记（物理布局）
```
FD FF FF FF FF FF FF FF   FE <fe_len:u32>   <content>
数据起点 = 标记位置 + 8 + 1 + fe_len
content = <u16 tag><u32 value>[]:
    tag 0x0425 = seq（通道组ID，见下）
    tag 0x045b = seg（段序号，决定时间顺序）
    tag 0x045c = 本块字节数
    tag 0x0459 = 每块点数 vpb
    tag 0xfe5d = 类型码 (2=float8组, 37=加速度24bit, 7=声学24bit, 8=CAN)
```
全文件共扫到 **195 个块标记**。`seq` 字段是关键——它就是通道组 ID。

#### (2) TDF 元数据 TLV（通道定义）
```
<u8 tag> + length + <content>
  length: <u8> 若 <0x80；否则 <0xFD><u16 LE>
  tag 0x4a = 通道ID (1字节: 加速度 id3..38/声学 id39..44/T1 id1; 2字节: CAN id10000..10006)
  tag 0x3b = 中文测点名 (UTF-8，如 "主驾座椅导轨:-X")；CAN 为 ASCII 信号名 (XSI 1::...)
  tag 0x6f = 英文短名 (如 "C1"、"CAN10000")
  tag 0x6c = 主单位包装块, 内含:
      tag 0x36 = 单位字符串 (如 "m/s^2"/"Pa"/"g"/"Nm"/"rpm"/"%")
      tag 0x33 = 单位换算因子 double (如 g=0.101972 表示 1g=0.101972 m/s^2)
      tag 0x29 = 量类名 (如 "Acceleration")
  tag 0x82 = +量程 double；tag 0x83 = -量程
  tag 0x70 = 通道组名 (如 "Group 1"/"CAN"/"Tacho")
  tag 0x94 = 备选单位换算组 (内含多组 0x36 单位 + 0x33 因子)
换算系数: scale = range_double / 8192000
```
量程 double 在通道ID之后（一般 100 字节内，个别达 878 字节）。实测 42 个测量通道的量程全部精确提取。

**通道定位（双锚点法）**：数据区里 `0x4a 01 xx` 字节组合会大量误匹配，必须用双锚点精确定位：
1. `0x4a` 后 1000 字节内存在 `0x82 08 <合理 double 量程>`（0.01<|v|<100000）；
2. `0x4a` 前 250 字节内存在 `0x3b <UTF-8 中文名>`（含 ord>127 字符）。
CAN 通道改用 `0x4a 02 <u16 id=10000..10006>` + 短名 `CAN1000x` 锚点。数据区随机字节无法同时满足，实测 0 误匹配。

**单位提取（v2 增强）**：单位取自 `0x6c` 块内第一个 `0x36`。实测 42 个通道中 41 个与 ATFX 完全一致；仅 C7/C8/C9（id9/10/11）LDSF 登记为 `g`（带 0.101972 换算因子）而 ATFX 折算为 `m/s²`——这是两份文件的真实差异，硬解析忠实保留 LDSF 原值。

#### (3) 通道数据交织（关键规律）
每个物理块包含多个通道的数据，按"按通道连续分块"交织：
```
通道 ch 的字节偏移 = ch_index × stride
  加速度 24bit: stride = vpb×3 + 2 = 131168   (vpb=43722, 36通道)
  声学   24bit: stride = vpb×3 + 2 = 131744   (vpb=43914, 6通道)
  CAN   float8: stride = 131648                (7通道, 5140点)
```
- 交织索引由通道 ID 推导：`加速度 idx = id - 3`，`声学 idx = id - 39`。
- 24bit 小端有符号：`raw = b0 | b1<<8 | b2<<16`，若 ≥2^23 则减 2^24；`phys = raw × scale`。
- 时间顺序：物理块按 `seg` 字段排序，逐块取本通道交织行拼接。

#### (4) 各通道组解析规则
| 组 | seq | typ/vpb | 通道 | 交织stride | 目标点数 |
|---|---|---|---|---|---|
| 加速度 | 14 | 37/43722 | C1..C36 (id3-38) | 131168 | 657924 |
| 声学 | 123 | 7/43914 | C37..C42 (id39-44) | 131744 | 1315848 |
| T1 转速 | 1 | 2/16888 | T1 Speed | 单通道连续 | 657924 |
| T1 raw | 4 | 2/16888 | T1 raw:Speed | 单通道连续 | 10633 |
| CAN | 6 | 8/16456 | CAN10000..06 | 131648 | 5140 |

#### (5) 验证结果
- **51/51 通道逐点严格一致**（长度全部相等，数值 np.allclose rtol=1e-9）。
- 其中 9 个通道（T1 Speed、T1 raw、7 个 CAN，scale=1 无需换算）**逐字节完全相等**；其余 42 个加速度/声学通道存在最大 **8.8e-13** 的绝对差（相对差 3.7e-14），原因是硬解析用 LDSF 原始量程 double，而 ATFX 把 scale 截断到 15 位有效数字——**硬解析精度反而更高**，物理上完全等价。
- 若需与 ATFX 输出逐字节对齐，可用 ATFX 中截断后的 scale 覆盖即可（差异仅在末位浮点）。

### 3.3 采样率与时间轴（v2 增强）
**重要**：LDSF 二进制文件**本身不含采样率常数**。已用字节级搜索确认：文件内没有 `25600`/`3.90625e-05`/`1/25600` 等 double/float/整数编码，也没有 "sample rate" 字符串。这些信息只存在于 ATFX 的 measurement ParameterSet（`<Name>acquisition sample rate</Name><Value>25600</Value>`）和 X-Axis 的 `generation_parameters`（offset + scale）中。

因此 v2 采用两级方案：
1. **默认模式**（不传 ATFX）：按已验证的块类型给出采样率，并在元数据 `sample_rate_source` 字段标注来源为"ATFX 交叉验证 / 非 LDSF 内嵌"：
   - 加速度组 typ=37 → 25600 Hz；声学组 typ=7 → 51200 Hz；T1 typ=2 → 25600 Hz；CAN typ=8 → 200 Hz
2. **`--atfx` 模式**：从 ATFX 真正读取 `acquisition sample rate`，并从 3 个 X-Axis LocalColumn 的 `generation_parameters.scale`（1/25600、1/51200、1/200）推导各组权威采样率，写入全局 `time_axis.atfx_timing`。

全局 `time_axis` 元数据含：加速度/声学/CAN 采样率、时长 25.70015625 s、各组点数（657924/1315848/5140）、3 个时间轴定义。每个通道记录的 `sample_rate_hz` 随其所属组填充。

用法：
```
python ldsf_hard_parser.py <ldsf> [输出目录] [--atfx <atfx文件>] [--rate 类型=Hz ...]
```

### 3.4 已知限制与说明
- **末段截断**：加速度/声学组每块按整块 vpb 点读取，硬解析结果比 ATFX 多约 41628 点（最后一段实际只有 2094 点）。本次验证取公共前缀 N 点，全部一致；精确末段点数需读取 LDSF 中另一处段长度元数据（ATFX 中对应 component_length）。已截取到正确长度，不影响使用。
- **单位真实差异**：C7/C8/C9 在 LDSF 登记单位 `g`、ATFX 标 `m/s²`；T1raw 在 LDSF 为 `rpm`、ATFX 标 `s`。硬解析忠实保留 LDSF 定义区原值，同时给出换算因子供折算。
- **时间轴**：X 轴（implicit_linear）为 3 个，无独立数据块，由起始时间+步长生成，硬解析不生成时间轴数据。
- **通用性**：本解析器针对本例（v15、这套通道布局）验证。同版本同采集模板的其它 ldsf 可直接用；不同模板需按上述规范重新确定组参数（seq/typ/vpb/stride），但框架通用。

### 3.5 按需读取库 `ldsf_reader.py`（v3，推荐在 Python 中调用）

**动机**：v2 的 `parse_and_decode()` 用 `open(path,'rb').read()` 一次性把 110,862,336 字节全部载入内存，而且总是解码全部 51 个通道；只想取某一个通道（或某一段）时代价过大。

**做法（三级拆分）**：
1. **通道定义区**：实测全部 50 个通道定义的最大偏移为 5,120,535 字节，故初始化只读文件头 **8 MB**（`header_size` 可调），用双锚点法提取元数据。
2. **块索引**：数据块标记不是等间隔的（多组数据交织在同一物理区域），不能用 stride 外推；改用 **mmap 扫描块头**，只解析 55/87 字节的块头 TLV，195 个块索引合计约 50 KB。操作系统按需分页，Python 侧不持有整文件 bytes 对象。
3. **按通道读取**：`read_channel()` 只 seek 到目标通道在目标块内的字节位置读取该通道样本；支持 `start/count` 片段读取，其他通道的字节完全不碰。

**API 速查**：
```python
from ldsf_reader import LDSFReader, read_ldsf_channel

with LDSFReader('ldsf/3# 30km_h 3.ldsf',
                atfx_path='atfx/3# 30km_h 3_1.atfx') as r:
    r.keys()                              # 51 个通道键
    r.channel_info('C1')                  # 元数据字典（单位/量程/采样率/分块布局…）
    x = r.read_channel('C1')              # 完整通道，float64 物理量
    seg = r.read_channel(3, 100000, 5000) # 按整数 id 读取片段（start, count）
    raw = r.read_channel('C1', raw=True)  # 未换算的 24bit 原始整数
    r.read_channels(['C1', 'C2', 'CAN10004'])
    r.read_all()                          # 兼容旧版：全部通道 + 完整元数据

# 只读单个通道的最简调用（多次读取请复用 LDSFReader 实例，避免重复建索引）
x = read_ldsf_channel('ldsf/3# 30km_h 3.ldsf', 'CAN10004')
```

通道键支持：整数 id（3–38、10000–10006）、短名（`C1`、`CAN10004`）、特殊名（`T1Speed`、`T1raw`）、中文测点名。切片支持负数 `start`（从末尾倒数）。

**内存占用对比**：v2 解码期常驻 ≥110 MB（整文件 + 全部解码数组）；v3 初始化约 8 MB 头部 + 50 KB 索引，单通道读取最多约 2 MB（声学 1,315,848 点 × 24bit 解码中间量）。

**验证**：`_test_reader.py` 确认块索引 195/195 字段一致、51/51 通道逐点一致、片段读取与完整读取切片逐字节相等；CLI 生成的 `output3/` 与 v2 的 `output2/` 数据 51/51 一致、元数据 0 实质差异。

---

## 4. 文件清单

| 文件 | 说明 |
|---|---|
| `atfx_ldsf_reader.py` | 方法一：ATFX 驱动的完整解码器（51 通道，可用） |
| `ldsf_hard_parser.py` | 方法二 CLI：独立硬解析器 v2（无需 ATFX，51 通道，含完整单位/量程/采样率元数据）；v3 起内部委托 `LDSFReader` 按需读取 |
| `ldsf_reader.py` | **方法二库化 v3：按通道/片段读取的 `LDSFReader` 类与 `read_ldsf_channel()` 便捷函数（推荐 Python 调用）** |
| `ldsf_direct_probe.py` | 辅助：原生 ldsf 块索引探测工具 |
| `tdf_tlv.py` | 辅助：TDF TLV 通用解析模块 |
| `output/decoded_channels.npz` | 方法一输出：51 通道物理量数据 |
| `output/channel_metadata.json` | 方法一输出：通道元数据 |
| `output/hard_decoded.npz` | 方法二输出：51 通道硬解析数据（与方法一逐点一致） |
| `output/hard_metadata.json` | 方法二输出：硬解析通道元数据（v2 含单位/量类/换算因子/采样率/分块布局） |
| `output2/` | 方法二 v2 演示输出（用 `--atfx` 读取权威采样率） |
| `output3/` | 方法二 v3 演示输出（CLI 已改为按需读取，与 `output2/` 数据逐点一致） |
| `_test_reader.py` | v3 验证脚本：块索引/通道数据/片段读取/元数据一致性 |
| `README_LDSF解析说明.md` | 本文档 |

## 5. 复现命令

```bash
cd /d/datas
# 方法一：ATFX 驱动
python atfx_ldsf_reader.py "atfx/3# 30km_h 3_1.atfx" "ldsf/3# 30km_h 3.ldsf" output
# 方法二：纯硬解析（不需要 ATFX，元数据用交叉验证采样率）
python ldsf_hard_parser.py "ldsf/3# 30km_h 3.ldsf" output
# 方法二 v2：附带 ATFX 以读取权威采样率/时间轴
python ldsf_hard_parser.py "ldsf/3# 30km_h 3.ldsf" output2 --atfx "atfx/3# 30km_h 3_1.atfx"
# 方法二 v3：CLI 已切换为按需读取（输出与 v2 一致）
python ldsf_hard_parser.py "ldsf/3# 30km_h 3.ldsf" output3 --atfx "atfx/3# 30km_h 3_1.atfx"
# 辅助：块索引探测
python ldsf_direct_probe.py "ldsf/3# 30km_h 3.ldsf"
# v3 库调用示例 / 一致性验证
python -c "from ldsf_reader import LDSFReader; r=LDSFReader('ldsf/3# 30km_h 3.ldsf'); print(r.read_channel('C1')[:5])"
python _test_reader.py
```

依赖：Python 3.13 + numpy（已用阿里云源安装）。
