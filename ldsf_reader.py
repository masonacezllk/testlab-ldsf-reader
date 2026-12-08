# -*- coding: utf-8 -*-
"""
LDSF 按需读取库 —— 按通道读取，不把整个数据文件载入内存。

设计要点
--------
1. 初始化只做两件轻量工作：
   - 读取文件头部定义区（默认前 8 MB，本例最大通道定义偏移 5.12 MB）提取通道元数据；
   - 用 mmap 扫描数据块标记，只解析块头 TLV 建立块索引（195 个块索引约 50 KB），
     操作系统按需分页，Python 侧不持有 110 MB 样本数据。
2. read_channel() 只 seek 到目标通道在目标块内的字节位置，读取该通道的样本；
   支持 start/count 片段读取，多个通道互不干扰。
3. 采样率常数不在 LDSF 二进制里，可用 --atfx 或 atfx_path 参数从 ATFX 读取权威值；
   否则用交叉验证的默认值（见 DEFAULT_RATES）。

典型用法
--------
    from ldsf_reader import LDSFReader, read_ldsf_channel

    with LDSFReader('3# 30km_h 3.ldsf') as r:
        print(r.keys())                       # 所有可读取通道
        print(r.channel_info('C1')['unit'])   # m/s^2
        x = r.read_channel('C1')              # 完整通道，float64 物理量
        seg = r.read_channel(3, start=1000, count=5000)   # 只读片段

    # 只读一个通道的最简调用（单次使用；多次读取请复用 LDSFReader 实例）
    x = read_ldsf_channel('3# 30km_h 3.ldsf', 'CAN10004')
"""
import os
import re
import struct
import mmap
from collections import Counter
import numpy as np

import ldsf_hard_parser as P

# 24bit 交织组: (typ, vpb, stride, id0, id1, target点数, 组名, representation)
GROUPS24 = [
    (37, 43722, 131168, 3, 38, 657924, 'accel', 'raw_linear_external'),
    (7, 43914, 131744, 39, 44, 1315848, 'mic', 'raw_linear_external'),
]
T1_ITEMS = [
    (1, 'T1Speed', 'T1 Speed', 657924, 794),
    (4, 'T1raw', 'T1 raw:Speed', 10633, 796),
]
CAN_ID0, CAN_ID1 = 10000, 10006
CAN_N = 5140
CAN_STRIDE = 131648
MARKER = b'\xfd' + b'\xff' * 7 + b'\xfe'  # 9 字节


# ---------------- 块索引（只解析块头，不读样本） ----------------
def scan_blocks_index(fh, file_size):
    """用 mmap 扫描块标记并建立索引；返回按文件位置排序的块列表。

    每个块只解析 55/87 字节的块头 TLV，不触碰块内样本数据。
    """
    blocks = []
    mm = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
    pos = 0
    try:
        while True:
            p = mm.find(MARKER, pos)
            if p < 0:
                break
            fe_len = struct.unpack_from('<I', mm, p + 9)[0]
            c_start = p + 13
            c_end = c_start + fe_len
            # 与旧版 scan_blocks 完全一致的数据起点公式
            data_start = p + 8 + 1 + fe_len
            if 0 < fe_len and c_end <= file_size:
                f = {}
                for o in range(c_start, c_end - 6, 6):
                    t = struct.unpack_from('<H', mm, o)[0]
                    v = struct.unpack_from('<I', mm, o + 2)[0]
                    f[t] = v
                if 0x45c in f and 0x459 in f:
                    blocks.append(dict(
                        marker=p, start=data_start, seq=f.get(0x425),
                        seg=f.get(0x45b), nbytes=f[0x45c],
                        vpb=f[0x459], typ=f.get(0xfe5d), fe_len=fe_len))
                    pos = c_end
                    continue
            # 误匹配：从下一个字节继续，避免漏掉真实块
            pos = p + 1
    finally:
        mm.close()
    blocks.sort(key=lambda b: b['start'])
    return blocks


# ---------------- Reader ----------------
class LDSFReader:
    """LDSF 按通道读取器。

    参数
    ----
    path: ldsf 文件路径
    header_size: 头部定义区读取字节数（默认 8 MB；本例最大定义偏移 5.12 MB）
    sample_rates: 覆盖采样率的字典 {typ: Hz}，如 {37: 25600}
    atfx_path: 可选 ATFX 路径，用于读取权威采样率/时间轴
    verbose: 初始化时打印摘要
    """

    def __init__(self, path, header_size=8 * 1024 * 1024,
                 sample_rates=None, atfx_path=None, verbose=False):
        self.path = path
        self._fh = open(path, 'rb')
        self.size = os.fstat(self._fh.fileno()).st_size
        self._head = self._fh.read(min(header_size, self.size))
        self.sim, self.can = P.scan_channels(self._head)
        self.blocks = scan_blocks_index(self._fh, self.size)
        self.catalog = self._build_catalog()

        # 采样率：LDSF 内不含该常数，优先 ATFX，其次用户覆盖，最后交叉验证默认值
        self.timing = P.read_atfx_timing(atfx_path)
        rates = dict(P.DEFAULT_RATES)
        if self.timing and self.timing.get('sample_rate_hz'):
            for ax in self.timing.get('time_axes', []):
                sr = ax.get('sample_rate_hz')
                if not sr:
                    continue
                if sr >= 40000:
                    rates[7] = sr
                elif sr >= 1000:
                    rates[37] = sr
                    rates[2] = sr
                else:
                    rates[8] = sr
        if sample_rates:
            rates.update(sample_rates)
        self.rates = rates
        self.atfx_path = atfx_path
        if verbose:
            print('LDSFReader: %s, %.1f MB, %d 块, %d 通道' % (
                os.path.basename(path), self.size / 1048576,
                len(self.blocks), len(self.catalog)))

    # ---- 上下文管理 ----
    def close(self):
        if self._fh and not self._fh.closed:
            self._fh.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    # ---- 通道目录 ----
    def keys(self):
        """返回可读取的通道键（整数 id 或字符串键）"""
        return list(self.catalog.keys())

    def _resolve_key(self, channel):
        if channel in self.catalog:
            return channel
        if isinstance(channel, int) and CAN_ID0 <= channel <= CAN_ID1:
            return 'CAN%d' % (channel - CAN_ID0)
        if isinstance(channel, str):
            if channel.isdigit():
                k = int(channel)
                if k in self.catalog:
                    return k
            for key, c in self.catalog.items():
                d = c['def'] or {}
                names = (str(key), d.get('short') or '', d.get('name') or '',
                         c.get('name') or '')
                if channel in names:
                    return key
        raise KeyError('未知通道 %r；可用通道: %s' % (channel, self.keys()))

    def _build_catalog(self):
        """把块索引 + 通道定义整理成每个通道的读取计划"""
        cat = {}
        blocks = self.blocks

        # A. 24bit 交织组
        for typ, vpb, stride, id0, id1, target, gname, rep in GROUPS24:
            gb = sorted([b for b in blocks if b['typ'] == typ and b['vpb'] == vpb],
                        key=lambda b: b['start'])
            if not gb:
                continue
            gap = gb[1]['start'] - gb[0]['start'] if len(gb) > 1 else 0
            for cid in range(id0, id1 + 1):
                d = self.sim.get(cid)
                if not d:
                    continue
                idx = cid - id0
                scale = (d.get('range') or 1.0) / P.DENOM
                comps, acc = [], 0
                for j, b in enumerate(gb):
                    ln = min(vpb, max(0, target - acc))
                    comps.append(dict(start=b['start'] + idx * stride, block=gap,
                                      vpb=vpb, voff=idx * stride, length=ln,
                                      ordinal=j + 1, value_type='dt_bit_int',
                                      bits=24, bitoff=0))
                    acc += ln
                cat[cid] = dict(
                    kind='24', **{'def': d}, typ=typ, vpb=vpb, stride=stride, idx=idx,
                    scale=scale, target=target, group=gname, rep=rep,
                    value_type='dt_bit_int', bits=24, blocks=gb, comps=comps,
                    atfx_id=P.ATFX_LC.get(cid), name=None, unit=None)

        # B. float8 转速组 (T1 Speed / T1 raw:Speed)
        t1def = next((d for d in self.sim.values() if d.get('short') == 'T1'), None)
        t1blocks = [b for b in blocks if b['typ'] == 2 and b['vpb'] == 16888]
        for seq, key, nm, target, atfx_id in T1_ITEMS:
            gb = sorted([b for b in t1blocks if b['seq'] == seq],
                        key=lambda b: b['start'])
            if not gb:
                continue
            comps, acc = [], 0
            for j, b in enumerate(gb):
                ln = min(b['vpb'], max(0, target - acc))
                comps.append(dict(start=b['start'], block=0, vpb=b['vpb'], voff=0,
                                  length=ln, ordinal=j + 1,
                                  value_type='ieeefloat8', bits=None, bitoff=0))
                acc += ln
            cat[key] = dict(
                kind='f8', **{'def': t1def}, typ=2, vpb=16888, stride=16888 * 8 + 8,
                seq=seq, scale=1.0, target=target, group='tacho',
                rep='external_component', value_type='ieeefloat8', bits=None,
                blocks=gb, comps=comps, atfx_id=atfx_id, name=nm, unit=None)

        # C. CAN 组
        cb = sorted([b for b in blocks if b['typ'] == 8 and b['vpb'] == 16456],
                    key=lambda b: b['start'])
        if cb:
            base = cb[0]['start']
            for idx, cid in enumerate(range(CAN_ID0, CAN_ID1 + 1)):
                d = self.can.get(cid)
                nm = d['short'] if d and d.get('short') else 'CAN%d' % (CAN_ID0 + idx)
                pos = base + idx * CAN_STRIDE
                comps = [dict(start=pos, block=0, vpb=CAN_N, voff=idx * CAN_STRIDE,
                              length=CAN_N, ordinal=1, value_type='ieeefloat8',
                              bits=None, bitoff=0)]
                key = 'CAN%d' % idx
                cat[key] = dict(
                    kind='can', **{'def': d}, typ=8, vpb=CAN_N, stride=CAN_STRIDE,
                    idx=idx, scale=1.0, target=CAN_N, group='can',
                    rep='external_component', value_type='ieeefloat8', bits=None,
                    blocks=cb, comps=comps, atfx_id=P.ATFX_LC.get(cid),
                    name=nm, unit=(d.get('unit') if d else None))
        return cat

    # ---- 底层定点读取 ----
    def _read_at(self, pos, nbytes):
        if nbytes <= 0:
            return b''
        self._fh.seek(pos)
        buf = self._fh.read(nbytes)
        if len(buf) < nbytes:
            raise IOError('读取越界: pos=%d 需要 %d 字节, 实际 %d 字节' %
                          (pos, nbytes, len(buf)))
        return buf

    @staticmethod
    def _slice(start, count, total):
        """把用户请求的 [start, count) 归一化为 [lo, hi)"""
        if start is None:
            start = 0
        if start < 0:
            start += total
        if start < 0 or start >= total:
            return 0, 0
        hi = total if count is None else min(total, start + count)
        return start, max(start, hi)

    # ---- 按通道读取 ----
    def read_channel(self, channel, start=0, count=None, raw=False):
        """读取单个通道，返回 numpy.ndarray（float64 物理量）。

        参数
        ----
        channel: 通道键，支持整数 id（3/10000）、短名（'C1'/'CAN10000'）、
                 特殊名（'T1Speed'/'T1raw'）或中文测点名
        start:   起始样本索引（默认 0，负数表示从末尾倒数）
        count:   读取样本数（默认读到末尾）
        raw:     True 时返回未换算的原始整数/浮点（24bit 通道为 int64）

        只读取覆盖请求区间的块内对应字节，不加载其他通道的数据。
        """
        key = self._resolve_key(channel)
        c = self.catalog[key]
        lo, hi = self._slice(start, count, c['target'])
        if lo >= hi:
            return np.array([], dtype=np.int64 if raw else np.float64)
        parts = []
        acc = 0

        if c['kind'] == '24':
            vpb, stride, idx = c['vpb'], c['stride'], c['idx']
            for b in c['blocks']:
                a, z = max(lo, acc), min(hi, acc + vpb)
                if a < z:
                    skip = a - acc
                    pos = b['start'] + idx * stride + skip * 3
                    parts.append(P.decode_24(self._read_at(pos, (z - a) * 3)))
                acc += vpb
                if acc >= hi:
                    break
            arr = np.concatenate(parts) if parts else np.array([], dtype=np.int64)
            if raw:
                return arr
            return arr.astype(np.float64) * c['scale']

        if c['kind'] == 'f8':
            for b in c['blocks']:
                a, z = max(lo, acc), min(hi, acc + b['vpb'])
                if a < z:
                    skip = a - acc  # 块内偏移，不是全局样本位置
                    pos = b['start'] + skip * 8
                    parts.append(np.frombuffer(
                        self._read_at(pos, (z - a) * 8), dtype='<f8'))
                acc += b['vpb']
                if acc >= hi:
                    break
            return np.concatenate(parts) if parts else np.array([], dtype=np.float64)

        if c['kind'] == 'can':
            base = c['blocks'][0]['start'] + c['idx'] * CAN_STRIDE
            buf = self._read_at(base + lo * 8, (hi - lo) * 8)
            return np.frombuffer(buf, dtype='<f8')

        raise ValueError('未知通道类型: %s' % c['kind'])

    def read_channels(self, channels, start=0, count=None):
        """批量读取多个通道，返回 {channel: ndarray}"""
        return {ch: self.read_channel(ch, start, count) for ch in channels}

    # ---- 元数据 ----
    def _record(self, c, phys=None):
        """构造与 ATFX 方案对齐的通道元数据字典"""
        d = c['def']
        rec = P._make_record(
            c['id'] if 'id' in c else 0, d,
            phys if phys is not None else np.array([], dtype=np.float64),
            c['typ'], c['vpb'], c['group'], c['rep'], c['scale'], c['stride'],
            c['value_type'], c['bits'], c['comps'], self.rates.get(c['typ']),
            c['atfx_id'], name_override=c['name'], unit_override=c['unit'])
        rec['rows'] = c['target']
        if phys is None:
            rec.pop('data', None)
            rec['data_min'] = rec['data_max'] = None
        else:
            rec['data_min'] = float(phys.min()) if len(phys) else None
            rec['data_max'] = float(phys.max()) if len(phys) else None
        return rec

    def channel_info(self, channel):
        """返回通道元数据（不含数据数组），字段名与 ATFX 方案对齐"""
        key = self._resolve_key(channel)
        c = dict(self.catalog[key])
        # _make_record 需要 id 字段；catalog 的键即 id
        c['id'] = key
        return self._record(c)

    def read_all(self, verbose=False):
        """读取全部通道（兼容原 CLI 用法），返回 {key: record}，record['data'] 为数组"""
        results = {}
        for key, c in self.catalog.items():
            cc = dict(c)
            cc['id'] = key
            arr = self.read_channel(key)
            results[key] = self._record(cc, arr)
        if verbose:
            print('%-10s %-30s %-10s %9s %12s %12s' %
                  ('Key', 'Name', 'Unit', 'N', 'Min', 'Max'))
            for key, r in sorted(results.items(), key=lambda x: str(x[0])):
                print('%-10s %-30s %-10s %9d %12.4g %12.4g' % (
                    str(key), r['name'][:30], str(r['unit']), r['rows'],
                    r['data_min'] or 0, r['data_max'] or 0))
        return results

    def global_metadata(self):
        """返回全局元数据（与原 hard_metadata.json 的 _global 一致）"""
        t = self.timing or {}
        return dict(
            file=os.path.basename(self.path),
            file_size=self.size,
            header=P._decode_str(self._head[:60].split(b'\x00')[0]),
            n_blocks=len(self.blocks),
            n_channels=len(self.catalog),
            block_types={'%s/%s' % (t, v): n for (t, v), n in
                         Counter((b['typ'], b['vpb']) for b in self.blocks).items()},
            time_axis=dict(
                scale=3.90625e-05, sample_rate_hz=25600.0,
                acoustic_sample_rate_hz=51200.0, can_sample_rate_hz=200.0,
                duration_s=657924 * 3.90625e-05,
                n_samples_accel=657924, n_samples_acoustic=1315848,
                n_samples_can=CAN_N, source=P.RATE_SOURCE,
                atfx_source=self.atfx_path, atfx_timing=t or None),
            note='采样率/时间轴常数不在 LDSF 二进制中; 默认值为 ATFX 交叉验证结果, '
                 '用 --atfx 参数可提供 ATFX 以读取权威值')


def read_ldsf_channel(path, channel, start=0, count=None, **kwargs):
    """便捷函数：打开一次文件读取单个通道（多次读取请复用 LDSFReader）"""
    with LDSFReader(path, **kwargs) as r:
        return r.read_channel(channel, start, count)
