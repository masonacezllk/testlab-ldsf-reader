# LDSF Reader (Python)

**纯 Python 读取 Siemens Simcenter Testlab `LDSF` 数据文件** —— 无需 Windows、无需官方 DLL。

通过逆向 `libLDSF.dll` / `LDSFManaged_v1.dll` 严格还原官方读取语义，支持从 `.ldsf` 中解析
**域 / 通道全量元数据** + **采样值**，并提供库式 API、批量导出（CSV / NPZ）以及基于同名 `.atfx` 的逐值校验工具。

> Unofficial, community reverse-engineering project. 与 Siemens / Simcenter 官方无关，仅用于互操作与研究用途。

---

## 特性

- 📦 **零依赖核心**：解析/读值只用 Python 标准库；仅导出 NPZ 或取 `numpy` 数组时需要 `numpy`。
- 🧬 **严格移植**：字段布局、TLV 编码、块表、帧内偏移、数据类型与换算均对照官方反编译逐函数还原。
- 📊 **全量元数据**：域、通道、单位、量程、数据类型、scale/offset、采样率、起始时间、每通道值数等。
- 🎯 **逐位精确**：在 3 个真实样本、共约 **2157 万个采样值** 上与官方 ATFX 真值 **逐位零误差**。
- 🚀 **易用**：`data = ldsf_read_fun("x.ldsf")` 一行拿到结构化结果；`data["C1"].values` 直接取物理值。
- 🧰 **附带工具**：CLI、批量导出 CSV/NPZ、ATFX 校验、TLV 元数据校验。

---

## 背景

`LDSF`（LMS Data Streaming Format）是 Simcenter Testlab 的私有二进制格式。官方只提供 Windows DLL。
本项目通过 Ghidra 反编译 `libLDSF.dll`（保留 MSVC mangled 导出名）还原了完整读取链：

```
FileReaderImpl::readHeader            # 累积解析 header 块(可多次, 后覆盖前)
  └─ DomainReaderImpl::readHeader     # 域子头 0x53/0x55/0x57
       └─ ChannelReaderImpl::readHeader  # 通道子头 0x54/0x56/0x58
ReadClosureImpl::readSlice
  └─ getNextAndPrepareFurther → ChannelReaderImpl::getAddr → DomainReaderImpl::getFrameAddr
       └─ AsyncFile::getIOBuffers / prepareIOBuffers      # 物理读
  └─ <DataType>SliceReader::getValuesToArray              # 解码 + 单位换算
```

核心结论：数据不是"一个通道一段连续字节"，而是**按帧组交织存储**；每个通道第 `i` 个值的文件地址
`= indexTable[i/N] + 通道帧内偏移`。

> 详细逆向记录见 [`逆向笔记_数据读取链.md`](逆向笔记_数据读取链.md)，移植计划见 [`移植计划_MIGRATION_PLAN.md`](移植计划_MIGRATION_PLAN.md)。

---

## 安装

```bash
# 可选：创建虚拟环境（导出 NPZ / 使用 .arr() 需要 numpy）
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate

# 国内可用清华源
pip install numpy -i https://pypi.tuna.tsinghua.edu.cn/simple
```

> 只做解析/读值/CSV 导出时，无需任何第三方包，直接用系统 Python 即可。

---

## 快速开始

### 1) 库式 API（推荐）

```python
from ldsf_api import ldsf_read_fun

data = ldsf_read_fun("path/to/file.ldsf")          # 纯 LDSF，读取全部测量通道
print(data)                                         # <LdsfData file.ldsf: N 域, M 通道>
print(data.measurement_name, data.sample_rates())   # 测量名 / {域id: 采样率Hz}

# 取通道（按短名 / 名称 / 通道号均可）
c = data["C1"]            # 或 data[12] / data.channel("主驾座垫:-Y")
print(c.name, c.unit, c.sample_rate, c.n_values)
print(c.values[:5])       # 物理值(SI/用户单位)
print(c.raw[:5])          # 原始存储值
print(c.arr().shape)      # -> numpy 数组（需 numpy）
```

选择通道 / 开关：

```python
ldsf_read_fun("x.ldsf", channels=[12, 15])          # 指定通道号
ldsf_read_fun("x.ldsf", channels="C1")              # 按短名/名称
ldsf_read_fun("x.ldsf", si=False)                   # 只取原始值
ldsf_read_fun("x.ldsf", include_annotation=True)    # 含标注通道(tag 0x57)
ldsf_read_fun("x.ldsf", include_overview=True)      # 含概览通道(tag 0x55)
ldsf_read_fun("x.ldsf", atfx="x.atfx")              # 可选：合并 ATFX 采集参数(采样率仍以 LDSF 为准)
```

### 2) 命令行

```bash
# 列出域 / 通道
python ldsf_read.py path/to/file.ldsf --list

# 读某通道前 100 个物理值
python ldsf_read.py path/to/file.ldsf --channel 12 --n 100 --si

# 批量导出全部测量通道 → CSV + NPZ
python ldsf_read.py path/to/file.ldsf --all --si
python ldsf_read.py path/to/file.ldsf --all --si --n 2000 --csv out.csv --npz out.npz
```

### 3) 用同名 ATFX 校验（离线、逐组件逐值）

```bash
python verify_atfx.py path/to/file_1.atfx            # 自动使用同名 .ldsf
python verify_atfx.py path/to/file_1.atfx path/to/file.ldsf --full
```

> 说明：`filename_url` 指向同名 `.ldsf`，其 `start_offset` 等于 LDSF 的 `indexTable(0x27)`，
> `value_offset`/`valuesperblock`/`value_type` 给出通道偏移、值数与元素类型，因而可完全离线构造真值。

---

## 返回的数据结构

`ldsf_read_fun()` 返回 `LdsfData`（均为 `dataclass`，属性直接访问）：

**`LdsfData`**
| 字段 | 说明 |
|---|---|
| `path, magic, version, byte_order, file_size` | 文件信息 |
| `domains: List[DomainInfo]` | 域列表 |
| `channels: Dict[int, ChannelData]` | 通道（按通道号） |
| `atfx_path, atfx, measurement_name` | 可选 ATFX 信息 |
| `.channel(key)` / `data[key]` / `for ch in data` / `.keys()` / `.items()` | 访问 |
| `.sample_rates()` | `{域id: 采样率Hz}` |
| `.arrays(raw=False)` | `{短名: numpy 数组}` |

**`ChannelData`**
`number, short_name, name, unit, data_type, data_type_code, value_size, scale, offset,
range_pos, range_neg, n_values, domain_id, values(物理值), raw(原始值), raw_min, raw_max,
value_min, value_max, sample_rate, submatrix_id, parameters`；
方法 `arr(raw=False)`, `first(n)`, `info()`。

**`DomainInfo`**
`id, tags, values_per_block, n_blocks, channel_numbers, blocks[{data_start,vpb,typ,seq}],
sample_rate, start_time, number_of_rows, submatrix_id, submatrix_name, measurement_name, parameters`。

---

## 采样率 / 时间轴（纯 LDSF）

采样率来自 LDSF 内 **equidistant(等距)轴通道** 的 DataType：

- `0x19` = start（RAT8），`0x1a` = increment（RAT8）
- RAT8 盘上编码：`[numLen:u8][num LE][denLen:u8][den LE]`
- **`sample_rate = den/num`**（即 1/increment），**`start_time = num/den`**

```python
data = ldsf_read_fun("x.ldsf")
data.sample_rates()     # {域id: Hz}
dom = data.domains[0]; dom.sample_rate, dom.start_time, dom.number_of_rows
```

> 少数只有 Tacho 轴、axis 无 increment 的域，LDSF 内确实没有速率信息，返回 `None`。

---

## 验证

- **元数据**：`verify_tlv.py` 对 3 个样本的通道名与 ATFX 100% 匹配。
- **采样值**：`verify_atfx.py` 逐组件逐值对比（INT/FLOAT 均 bit-exact）。

| 样本 | 组件数 | 比对值数 | 结果 |
|---|---:|---:|---|
| 监测路 60kph 1 | 40 | 894,688 | ✅ PASS |
| 3# 30km_h 3 | 447 | 17,240,409 | ✅ PASS |
| guanghualiqinglu 0-120 3 | 92 | 3,436,449 | ✅ PASS |
| **合计** | **579** | **≈2157 万** | **全 PASS** |

采样率（纯 LDSF）：监测路 2048 Hz；3# 分域 25600 / 200 / 51200 Hz；光华 20480 Hz。

---

## 支持的格式细节

- 文件头：`LMS Data Streaming Format, version <13|15>, byte order 4321`
- Header 块：`FF*8` + `FE` + `<u32 payloadLen>` + TLV；`id/len` 变长（`0xFD→u16, 0xFE→u32, 0xFF→u64`）
- 域子头 `0x53/0x55/0x57`，通道子头 `0x54/0x56/0x58`
- 数据块：`FD FF*7 FE` + `<u32 hdrLen>` + `<id:u16, value:u32>` 串（`0x459=vpb`、`0x45c=nbytes`、`0xfe5d=typ`）
- 块表：域属性 **`0x27` = `vector<int64>`**，为各数据块数据区文件地址（在文件末尾"最终 header"块中）
- 每通道值数：通道属性 **`0x11`**；通道在块内**通道主序**排列，每通道 16 字节对齐
- 数据类型（`0x5a`）：
  `0=Equidistant(RAT8)`, `1/2=Binary<u8/u16>`, `3/4/5/6=Integral<i16/INT3/i32/i64>`,
  `7/8/9=Numeric<f32/f64/RAT8>`, `10=Compound<u64>`, `11=Integral<i8>`
- 物理换算：`value = scale * raw + offset`（INT 类）；浮点直读
- 等距轴：`0x19=start`、`0x1a=increment`（RAT8）

---

## 项目结构

```
.
├─ ldsf_api.py              # ★ 库式 API（ldsf_read_fun / read_ldsf，返回 dataclass 结构体）
├─ ldsf_read.py             # 读取引擎 LdsfReader + CLI(--list/--channel/--all/--csv/--npz)
├─ verify_atfx.py           # 用同名 ATFX 逐组件逐值校验
├─ ldsf_tlv.py              # [早期] 仅解析 Header TLV 元数据
├─ verify_tlv.py            # [早期] 用 ATFX 校验 TLV 元数据
├─ 逆向笔记_数据读取链.md      # 逆向记录（调用链/结构体/公式/剩余项）
├─ 移植计划_MIGRATION_PLAN.md  # 移植路线与阶段验证
├─ ghidra_projects/         # Ghidra 工程、符号表、反编译 C 伪码、p0 关键函数
└─ datas/                   # 样本（示例数据，可能不在仓库中）
```

---

## 环境与依赖

- Python ≥ 3.8（开发/验证使用 3.13）
- 可选：`numpy`（仅 `--npz` 与 `ChannelData.arr()` / `LdsfData.arrays()` 需要）
- 逆向工具（仅研究用途）：Ghidra ≥ 12、JDK、ILSpy

---

## 已知限制 / Roadmap

- 等距轴时间序列可由 `start_time + i*(1/sample_rate)` 生成（未内置为通道数组）。
- RAT8 / Compound 类型的物理解释仅做了基础支持。
- Overview(tag 0x55) / Annotation(tag 0x57) 通道默认不作为数据通道返回，可用开关打开。
- 极少数无 increment 的 Tacho 轴域无法给出采样率。

**计划**：内置等距轴时间生成、批量导出并行化、更多版本/边界样本回归。

---

## 免责声明

本项目为**非官方**的社区逆向工程成果，用于与合法获取的自有数据文件做**互操作**与**研究**。
"Simcenter"、"Testlab"、"LMS" 等为其各自权利人商标。请在遵守相关许可与法律的前提下使用本项目，
不对任何因使用造成的数据损失或合规问题负责。

## License

建议在发布仓库时补充 LICENSE（如 MIT）。若希望我添加，请告知。
