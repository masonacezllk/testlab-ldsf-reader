# -*- coding: utf-8 -*-
"""
LDSF 原生格式硬解析器 v2 —— 完全不依赖 ATFX，完整提取通道元数据

逆向得到的 LDSF 格式要点 (LMS Data Streaming Format v15, 小端):
  1) 数据块标记: FD FF*7 FE <fe_len:u32> <content>
     content 为 <u16 tag><u32 value>[]:
        0x0425=块序号, 0x045b=段号, 0x045c=块字节数, 0x0459=每块点数, 0xfe5d=类型码
     数据起点 = 标记位置 + 8 + 1 + fe_len
  2) 每个物理块内多通道按"按通道连续分块"交织:
     通道 ch 的字节偏移 = ch_index * (vpb*bytes_per_sample + pad)
     24bit 交织: pad=2 (stride=vpb*3+2); float8: stride=vpb*8+8
  3) 通道定义以 TLV 存储 (<u8 tag>; len<0x80 用1字节, 否则 FD+u16LE):
     0x4a=通道ID(1字节模拟/声学/T1, 2字节CAN), 0x6f=短名, 0x3b=名称,
     0x36=单位, 0x82/0x83=+/-量程, 0x33=单位换算因子(double),
     0x29=量类名, 0x70=组名, 0x94=备选单位换算组
     24bit 换算: scale = 量程double / 8192000
  4) 24bit 小端有符号整数: raw=b0|b1<<8|b2<<16, 符号扩展; phys = raw*scale

关于采样率:
  LDSF 二进制本身**不含**采样率常数。采样率 ("acquisition sample rate"=25600Hz)
  只存在于 ATFX 的 measurement ParameterSet 中, 时间轴 scale=1/25600 也只在 ATFX。
  本解析器按块类型给出经验采样率 (见 DEFAULT_RATES), 可通过 sample_rates 参数覆盖,
  并在元数据里明确标注来源为"ATFX 交叉验证 / 非 LDSF 内嵌"。

用法: python ldsf_hard_parser.py <ldsf文件> [输出目录] [--rate 类型=Hz ...] [--atfx <atfx文件>]
在 Python 中按通道/片段读取请用 ldsf_reader.py:
    from ldsf_reader import LDSFReader
"""
import sys, os, re, json, struct
import xml.etree.ElementTree as ET
from collections import Counter
import numpy as np

DENOM = 8192000.0  # 量程 -> scale 的换算分母

# 采样率默认提示 (LDSF 不含此常数; 来自该数据 ATFX 交叉验证)
DEFAULT_RATES = {37: 25600.0, 7: 51200.0, 2: 25600.0, 8: 200.0}
RATE_SOURCE = "ATFX measurement ParameterSet / 交叉验证 (LDSF 二进制未内嵌采样率)"

# ATFX LocalColumn id 映射 (仅供对照输出, 非解码依赖)
ATFX_LC = {**{i: i + 794 for i in range(3, 39)},  # 模拟 C1..C36 -> LC797..832
           39: 833, 40: 835, 41: 836, 42: 837, 43: 838, 44: 839,  # 声学 C37..C42
           # CAN LDSF id 10000..10006 -> LC840/842/843/844/845/846/847
           10000: 840, 10001: 842, 10002: 843, 10003: 844,
           10004: 845, 10005: 846, 10006: 847}


# ---------------- 基础：块扫描 ----------------
def scan_blocks(data):
    """扫描所有数据块标记，返回块列表"""
    pat = re.compile(rb'\xfd\xff{7}\xfe([\x00-\xff]{4})')
    blocks = []
    for m in pat.finditer(data):
        fe_len = struct.unpack('<I', m.group(1))[0]
        start = m.start() + 8 + 1 + fe_len
        c = data[m.start() + 13:m.start() + 13 + fe_len]
        f = {}
        for o in range(0, len(c) - 6, 6):
            t = struct.unpack_from('<H', c, o)[0]
            v = struct.unpack_from('<I', c, o + 2)[0]
            f[t] = v
        if 0x45c in f and 0x459 in f:
            blocks.append(dict(start=start, seq=f.get(0x425), seg=f.get(0x45b),
                               nbytes=f[0x45c], vpb=f[0x459], typ=f.get(0xfe5d)))
    blocks.sort(key=lambda b: b['start'])
    return blocks


# ---------------- 增强：通道定义扫描 ----------------
def _decode_str(buf):
    """UTF-8 优先, 失败回退 latin1"""
    try:
        return buf.decode('utf-8')
    except UnicodeDecodeError:
        return buf.decode('latin1')


def _read_len_field(data, p, limit):
    """读取 TLV 长度字段, 返回 (content_start, content_end) 或 None"""
    if p + 1 >= limit:
        return None
    ln = data[p + 1]
    if ln == 0xFD:
        if p + 4 > limit:
            return None
        ln = struct.unpack_from('<H', data, p + 2)[0]
        cs = p + 4
    else:
        cs = p + 2
    if cs + ln > limit:
        return None
    return cs, cs + ln


def _extract_channel(data, k, idlen, cid, name_hint=None, rng_hint=None):
    """从 0x4a 通道ID标记处提取完整定义 (调用方已完成双锚点验证)。
    name_hint/rng_hint 为调用方已提取的名称/量程, 避免重复扫描。
    """
    n = len(data)
    lo = max(0, k - 300)
    hi = min(n, k + 1000)

    # 名称: 0x3b <中文/ascii>
    name = name_hint
    if not name:
        for p in range(k - 1, lo, -1):
            if data[p] == 0x3b:
                r = _read_len_field(data, p, min(n, p + 130))
                if not r:
                    continue
                cs, ce = r
                raw = data[cs:ce].rstrip(b'\x00')
                if 1 <= len(raw) <= 100:
                    t = _decode_str(raw)
                    if t and any(ord(x) > 127 for x in t):
                        name = t
                        break

    # 短名 0x6f
    short = None
    for p in range(k, min(n, k + 1100)):
        if data[p] != 0x6f:
            continue
        r = _read_len_field(data, p, min(n, p + 40))
        if not r:
            continue
        cs, ce = r
        ss = data[cs:ce].rstrip(b'\x00')
        if 1 <= len(ss) <= 16 and all(32 <= x < 127 for x in ss):
            short = ss.decode('ascii')
            break

    # 单位 0x36: 纯 ascii 即接受
    unit = None
    for p in range(k, min(n, k + 400)):
        if data[p] != 0x36:
            continue
        r = _read_len_field(data, p, min(n, p + 30))
        if not r:
            continue
        cs, ce = r
        ss = data[cs:ce].rstrip(b'\x00')
        if 1 <= len(ss) <= 20 and all(32 <= x < 127 for x in ss):
            unit = ss.decode('ascii')
            break

    # 量类名 0x29
    quantity = None
    for p in range(k, min(n, k + 400)):
        if data[p] != 0x29:
            continue
        r = _read_len_field(data, p, min(n, p + 60))
        if not r:
            continue
        cs, ce = r
        ss = data[cs:ce].rstrip(b'\x00')
        if 1 <= len(ss) <= 40 and all(32 <= x < 127 for x in ss):
            quantity = ss.decode('ascii')
            break

    # 量程 0x82 / 负量程 0x83
    def _read_range(tag):
        for p in range(k, hi):
            if data[p] != tag:
                continue
            ln = data[p + 1]
            try:
                if ln == 8 and p + 10 <= n:
                    v = struct.unpack_from('<d', data, p + 2)[0]
                elif ln == 2 and p + 4 <= n:
                    v = float(struct.unpack_from('<H', data, p + 2)[0])
                elif ln == 1 and p + 3 <= n:
                    v = float(data[p + 2])
                else:
                    continue
            except struct.error:
                continue
            if v == v and abs(v) > 0:
                return v
        return None

    rng = rng_hint if rng_hint is not None else _read_range(0x82)
    rng_neg = _read_range(0x83)

    # 换算因子 0x33 08 <double>
    conv = None
    for p in range(k, min(n, k + 500)):
        if data[p] == 0x33 and data[p + 1] == 8 and p + 10 <= n:
            v = struct.unpack_from('<d', data, p + 2)[0]
            if v == v and 0 < abs(v) < 1e9:
                conv = v
                break

    # 组名 0x70
    group = None
    for p in range(k, min(n, k + 300)):
        if data[p] != 0x70:
            continue
        r = _read_len_field(data, p, min(n, p + 30))
        if not r:
            continue
        cs, ce = r
        ss = data[cs:ce].rstrip(b'\x00')
        if 1 <= len(ss) <= 20 and all(32 <= x < 127 for x in ss):
            group = ss.decode('ascii')
            break

    # 备选单位换算组 0x94
    alt_units = []
    for p in range(k, min(n, k + 1100)):
        if data[p] != 0x94:
            continue
        r = _read_len_field(data, p, min(n, p + 120))
        if not r:
            continue
        cs, ce = r
        blk = data[cs:ce]
        for q in range(len(blk) - 2):
            if blk[q] == 0x36 and 1 <= blk[q + 1] <= 20 and q + 2 + blk[q + 1] <= len(blk):
                ss = blk[q + 2:q + 2 + blk[q + 1]]
                if all(32 <= x < 127 for x in ss):
                    alt_units.append(ss.decode('ascii'))
                    break
    alt_units = list(dict.fromkeys(alt_units))[:12]

    return dict(id=cid, short=short, name=name, unit=unit, quantity=quantity,
                range=rng, range_neg=rng_neg, conv=conv, group=group,
                alt_units=alt_units, idlen=idlen, def_off=k)


def scan_channels(data):
    """扫描全部通道定义 —— 双锚点(量程double+名称)精确定位, 排除数据区误匹配。
    返回 (sim, can):
      sim: 1字节ID通道 (模拟/声学), 键=整数ID 3..44
      can: 2字节ID通道 (CAN),      键=整数ID 16..22
    """
    sim = {}
    can = {}
    n = len(data)

    # ---- 1字节 ID: 4a 01 <id> (模拟/声学) ----
    for k in range(0, n - 3):
        if data[k] != 0x4a or data[k + 1] != 1:
            continue
        cid = data[k + 2]
        if not (0 < cid < 200) or cid in sim:
            continue
        # 锚点1: 向后找 0x82 08 <合理double量程>
        rng = None
        for p in range(k + 1, min(k + 1000, n - 10)):
            if data[p] == 0x82 and data[p + 1] == 8:
                v = struct.unpack_from('<d', data, p + 2)[0]
                if v == v and 0.01 < abs(v) < 100000:
                    rng = v
                    break
        if rng is None:
            continue
        # 锚点2: 向前找 0x3b <中文名>
        nm = None
        for p in range(max(0, k - 250), k):
            if data[p] == 0x3b and p + 2 < n:
                ln = data[p + 1]
                if 2 <= ln <= 60:
                    try:
                        t = data[p + 2:p + 2 + ln].rstrip(b'\x00').decode('utf-8')
                        if any(ord(x) > 127 for x in t):
                            nm = t
                            break
                    except UnicodeDecodeError:
                        pass
        if not nm:
            continue
        sim[cid] = _extract_channel(data, k, 1, cid, name_hint=nm, rng_hint=rng)

    # ---- T1 转速通道: 无中文名, 用 0x6f 'T1' 短名 + 0x82 08 量程锚点 ----
    for m in re.finditer(rb'\x6f\x03T1\x00', data):
        k = m.start()
        # 向后找 0x82 08 <double 量程>
        rng = None
        for p2 in range(k, min(n, k + 120)):
            if data[p2] == 0x82 and data[p2 + 1] == 8 and p2 + 10 <= n:
                v = struct.unpack_from('<d', data, p2 + 2)[0]
                if v == v and 0.01 < abs(v) < 100000:
                    rng = v
                    break
        if rng is None:
            continue
        # 找 4a 01 01 (id=1)
        cid = None
        for p2 in range(max(0, k - 120), k):
            if data[p2] == 0x4a and data[p2 + 1] == 1 and data[p2 + 2] == 1:
                cid = p2
                break
        if cid is None:
            cid = k
        t1d = _extract_channel(data, cid, 1, 1, name_hint='T1', rng_hint=rng)
        sim[1] = t1d
        break

    # ---- 2字节 ID: 4a 02 <u16> (CAN) ----
    # CAN 通道 id 实际为 10000..10006 (与短名 CAN10000..CAN10006 对应)
    for m in re.finditer(rb'\x4a\x02(..)', data):
        cid = struct.unpack('<H', m.group(1))[0]
        if not (10000 <= cid <= 10006) or cid in can:
            continue
        k = m.start()
        # 锚点: 向后 30 字节内有 CAN1000x 短名 (6f 09 'CAN10000')
        ok = False
        for p in range(k, min(n, k + 30)):
            if data[p] == 0x6f and data[p + 1] == 9 and data[p + 2:p + 9] == b'CAN1000':
                ok = True
                break
        if not ok:
            continue
        nm = None
        for q in range(max(0, k - 300), k):
            if data[q] == 0x3b:
                r = _read_len_field(data, q, min(n, q + 80))
                if r and r[1] > r[0]:
                    try:
                        t = data[r[0]:r[1]].rstrip(b'\x00').decode('ascii')
                        if 'XSI' in t or '::' in t:
                            nm = t
                            break
                    except UnicodeDecodeError:
                        pass
        can[cid] = _extract_channel(data, k, 2, cid, name_hint=nm)

    return sim, can


# ---------------- 解码原语 ----------------
def decode_24(buf):
    """24bit 小端有符号整数 -> int64"""
    v = np.frombuffer(buf, dtype=np.uint8)
    if len(v) < 3:
        return np.array([], dtype=np.int64)
    m = (len(v) // 3) * 3
    v = v[:m].reshape(-1, 3).astype(np.int64)
    x = (v[:, 0] | (v[:, 1] << 8) | (v[:, 2] << 16)).astype(np.int64)
    return np.where(x >= 1 << 23, x - (1 << 24), x)


def _make_record(cid, d, phys, typ, vpb, group_kind, representation,
                 scale, stride, value_type, bits, comps, rate, atfx_id,
                 name_override=None, unit_override=None):
    """构造统一的通道元数据记录"""
    name = name_override or (f"{d['short']} {d['name']}" if d and d.get('name') else
                             (d['short'] if d else str(cid)))
    rec = dict(
        id=cid,
        name=name,
        short=d['short'] if d else None,
        name_cn=d['name'] if d else None,
        unit=unit_override or (d.get('unit') if d else None),
        quantity=d.get('quantity') if d else None,
        axistype='Yaxis',
        representation=representation,
        submatrix=group_kind,
        rows=int(len(phys)),
        offset=0.0,
        scale=float(scale),
        range=d.get('range') if d else None,
        range_neg=d.get('range_neg') if d else None,
        conv_factor=d.get('conv') if d else None,
        channel_group=d.get('group') if d else None,
        alt_units=d.get('alt_units', []) if d else [],
        sample_rate_hz=rate,
        sample_rate_source=RATE_SOURCE if rate else None,
        atfx_lcid=atfx_id,
        typ=typ,
        vpb=vpb,
        stride=stride,
        value_type=value_type,
        bits=bits,
        group=group_kind,
        data_min=float(phys.min()) if len(phys) else None,
        data_max=float(phys.max()) if len(phys) else None,
        components=comps,
        data=phys,
    )
    return rec


# ---------------- 完整解码 ----------------
def full_decode(data, blocks, sim, can, verbose=True, sample_rates=None):
    """从 LDSF 自身解码全部通道 (无需 ATFX), 并输出完整元数据"""
    rates = dict(DEFAULT_RATES)
    if sample_rates:
        rates.update(sample_rates)
    results = {}

    # ---- A. 24bit 交织组: 加速度(typ37) + 声学(typ7) ----
    groups24 = [
        (37, 43722, 131168, 3, 38, 657924, 'accel', 'raw_linear_external'),
        (7,  43914, 131744, 39, 44, 1315848, 'mic',  'raw_linear_external'),
    ]
    for typ, vpb, stride, id0, id1, target, gname, rep in groups24:
        gb = sorted([b for b in blocks if b['typ'] == typ and b['vpb'] == vpb],
                    key=lambda b: b['start'])
        starts = [b['start'] for b in gb]
        blk_gap = (starts[1] - starts[0]) if len(starts) > 1 else 0
        for cid in range(id0, id1 + 1):
            d = sim.get(cid)
            if not d:
                continue
            idx = cid - id0
            scale = (d['range'] or 1.0) / DENOM
            parts = []
            comps = []
            acc = 0
            for j, s in enumerate(starts):
                pos = s + idx * stride
                raw = decode_24(data[pos:pos + vpb * 3])
                parts.append(raw)
                ln = min(vpb, max(0, target - acc))
                comps.append(dict(start=pos, block=blk_gap, vpb=vpb, voff=idx * stride,
                                  length=ln, ordinal=j + 1, value_type='dt_bit_int',
                                  bits=24, bitoff=0))
                acc += ln
            raw = np.concatenate(parts)[:target] if parts else np.array([], dtype=np.int64)
            phys = raw.astype(np.float64) * scale
            results[cid] = _make_record(
                cid, d, phys, typ, vpb, gname, rep, scale, stride,
                'dt_bit_int', 24, comps, rates.get(typ), ATFX_LC.get(cid))

    # ---- B. float8 转速组: seq=1 (T1 Speed), seq=4 (T1 raw:Speed) ----
    t1blocks = [b for b in blocks if b['typ'] == 2 and b['vpb'] == 16888]
    t1def = next((d for d in sim.values() if d['short'] == 'T1'), None)
    for seq, key, nm, target, atfx_id in [
        (1, 'T1Speed', 'T1 Speed', 657924, 794),
        (4, 'T1raw', 'T1 raw:Speed', 10633, 796),
    ]:
        gb = sorted([b for b in t1blocks if b['seq'] == seq], key=lambda b: b['start'])
        parts = []
        comps = []
        acc = 0
        for j, b in enumerate(gb):
            s = b['start']
            raw = np.frombuffer(data[s:s + b['vpb'] * 8], dtype='<f8')
            parts.append(raw)
            ln = min(b['vpb'], max(0, target - acc))
            comps.append(dict(start=s, block=0, vpb=b['vpb'], voff=0,
                              length=ln, ordinal=j + 1, value_type='ieeefloat8',
                              bits=None, bitoff=0))
            acc += ln
        raw = np.concatenate(parts)[:target] if parts else np.array([], dtype=np.float64)
        results[key] = _make_record(
            key, t1def, raw, 2, 16888, 'tacho', 'external_component',
            1.0, 16888 * 8 + 8, 'ieeefloat8', None, comps,
            rates.get(2), atfx_id, name_override=nm)

    # ---- C. CAN 组: typ=8, 7通道交织, stride=131648 ----
    can_blocks = sorted([b for b in blocks if b['typ'] == 8 and b['vpb'] == 16456],
                        key=lambda b: b['start'])
    if can_blocks:
        can_start = can_blocks[0]['start']
        stride = 131648
        # LDSF 2字节ID 10000..10006 -> CAN10000..10006 -> ATFX LC840..847
        for idx, cid in enumerate(range(10000, 10007)):
            d = can.get(cid)
            nm = d['short'] if d and d.get('short') else f'CAN{10000 + idx}'
            pos = can_start + idx * stride
            arr = np.frombuffer(data[pos:pos + 5140 * 8], dtype='<f8')
            comps = [dict(start=pos, block=0, vpb=5140, voff=idx * stride,
                          length=len(arr), ordinal=1, value_type='ieeefloat8',
                          bits=None, bitoff=0)]
            key = f'CAN{idx}'
            results[key] = _make_record(
                key, d, arr, 8, 5140, 'can', 'external_component',
                1.0, stride, 'ieeefloat8', None, comps,
                rates.get(8), ATFX_LC.get(cid), name_override=nm,
                unit_override=(d.get('unit') if d else None))

    if verbose:
        print('%-10s %-30s %-10s %9s %12s %12s' % ('Key', 'Name', 'Unit', 'N', 'Min', 'Max'))
        for cid, r in sorted(results.items(), key=lambda x: str(x[0])):
            print('%-10s %-30s %-10s %9d %12.4g %12.4g' % (
                str(cid), r['name'][:30], str(r['unit']), r['rows'],
                r['data_min'] or 0, r['data_max'] or 0))
    return results


def parse_and_decode(path, outdir=None, sample_rates=None, atfx_path=None):
    """CLI 入口：内部改用 LDSFReader 按需读取，不把整个文件载入内存"""
    from ldsf_reader import LDSFReader
    r = LDSFReader(path, sample_rates=sample_rates, atfx_path=atfx_path)
    try:
        timing = r.timing
        if timing and timing.get('sample_rate_hz'):
            print(f'从 ATFX 读取: acquisition sample rate = {timing["sample_rate_hz"]:g} Hz, '
                  f'时间轴 {len(timing["time_axes"])} 个')
        print(f'文件: {r.size} 字节, {len(r.blocks)} 数据块, '
              f'{len(r.sim)} 模拟/声学/T1 定义, {len(r.can)} CAN 定义')
        print('块类型分布:', dict(Counter((b['typ'], b['vpb']) for b in r.blocks)))
        print('\n通道定义 (全部来自 LDSF 自身):')
        for cid, c in sorted(r.sim.items()):
            print(f"  id={cid:3d} {str(c['short'] or '-'):8s} {str(c['unit'] or '-'):10s} "
                  f"{(c['name'] or '')[:22]:22s} range={str(c['range']):>12s}")
        for cid, c in sorted(r.can.items()):
            print(f"  CAN id={cid:3d} {str(c['short'] or '-'):10s} {str(c['unit'] or '-'):10s} "
                  f"{(c['name'] or '')[:30]:30s}")
        print('\n解码全部数据通道:')
        results = r.read_all(verbose=True)

        if outdir:
            os.makedirs(outdir, exist_ok=True)
            np.savez_compressed(os.path.join(outdir, 'hard_decoded.npz'),
                                **{'ch_%s' % str(cid): rec['data']
                                   for cid, rec in results.items()})
            meta = dict(
                _global=r.global_metadata(),
                **{str(cid): {k: v for k, v in rec.items() if k != 'data'}
                   for cid, rec in results.items()},
            )
            with open(os.path.join(outdir, 'hard_metadata.json'), 'w', encoding='utf-8') as f:
                json.dump(meta, f, ensure_ascii=False, indent=2)
            print('\n已保存 hard_decoded.npz / hard_metadata.json ->', outdir)
        return results
    finally:
        r.close()


def read_atfx_timing(atfx_path):
    """从 ATFX 读取 measurement 级时序元数据 (LDSF 二进制不含这些信息)。
    返回 dict: sample_rate_hz, time_axes, measurement_params, duration_s
    """
    if not atfx_path or not os.path.exists(atfx_path):
        return None
    root = ET.parse(atfx_path).getroot()
    def strip(t):
        return t.split('}')[-1]
    def txt(e, n):
        for c in e:
            if strip(c.tag) == n:
                return c.text
        return None

    # measurement 参数 (acquisition sample rate 等)
    params = {}
    for e in root.iter():
        if strip(e.tag) != 'Parameter':
            continue
        nm = txt(e, 'Name')
        v = txt(e, 'Value')
        if nm and v is not None:
            params[nm] = v
    rate = None
    for key in ('acquisition sample rate', 'sample rate', 'SampleRate'):
        if key in params:
            try:
                rate = float(params[key])
                break
            except ValueError:
                pass

    # 时间轴 LocalColumn (implicit_linear): unit='s', generation_parameters='offset scale'
    time_axes = []
    for lc in root.iter():
        if strip(lc.tag) != 'LocalColumn':
            continue
        rep = txt(lc, 'sequence_representation') or ''
        if rep != 'implicit_linear':
            continue
        gp = (txt(lc, 'generation_parameters') or '').split()
        off = float(gp[0]) if len(gp) >= 1 else 0.0
        scale = float(gp[1]) if len(gp) >= 2 else 1.0
        time_axes.append(dict(id=txt(lc, 'Id'), name=txt(lc, 'Name'),
                              offset=off, scale=scale,
                              sample_rate_hz=(1.0 / scale if scale else None)))

    return dict(sample_rate_hz=rate, time_axes=time_axes,
                measurement_params=params,
                duration_s=(657924 / rate if rate else None))


def _parse_rate_args(args):
    rates = {}
    for a in args:
        if '=' in a:
            k, v = a.split('=', 1)
            try:
                rates[int(k)] = float(v)
            except ValueError:
                pass
    return rates


if __name__ == '__main__':
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    args = sys.argv[1:]
    path = args[0]
    outdir = None
    atfx_path = None
    rate_args = []
    i = 1
    while i < len(args):
        if args[i] == '--rate' and i + 1 < len(args):
            rate_args.append(args[i + 1])
            i += 2
        elif args[i] == '--atfx' and i + 1 < len(args):
            atfx_path = args[i + 1]
            i += 2
        else:
            outdir = args[i]
            i += 1
    parse_and_decode(path, outdir, sample_rates=_parse_rate_args(rate_args),
                     atfx_path=atfx_path)
