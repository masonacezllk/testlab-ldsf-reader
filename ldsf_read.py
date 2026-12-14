# -*- coding: utf-8 -*-
"""
ldsf_read.py —— LDSF 纯 Python 读取器（严格移植官方 libLDSF 读取语义）

链路对应（地址见 逆向笔记_数据读取链.md）：
  FileReaderImpl::readHeader          累积解析 header 块(可多次, 后覆盖前)
    DomainReaderImpl::readHeader      域子头 0x53/0x55/0x57
      ChannelReaderImpl::readHeader   通道子头 0x54/0x56/0x58
  DomainReaderImpl::getFrameAddr(i) = indexTable[i / N]        (indexTable = 属性 0x27)
  ChannelReaderImpl::getAddr(i)     = getFrameAddr(i) + 通道帧内偏移
  DataType::toSI(raw)               = scale*raw + offset       (DataTypeIntegral)
每个数据块 = 一个"帧组": [ch0: vpb×size][ch1: vpb×size]... (通道主序, 每通道16B对齐)

用法:
  python3 ldsf_read.py <file.ldsf> --list
  python3 ldsf_read.py <file.ldsf> --channel 12 --n 100 [--si]
  python3 ldsf_read.py <file.ldsf> --dump-json out.json --n 100
"""
import sys, os, struct, json, argparse

# ---- 文件骨架 ----
START_HEADER = b'\xff' * 8
DATA_BLOCK_MARKER = b'\xfd' + b'\xff' * 7 + b'\xfe'
DOMAIN_TAGS = {0x53, 0x55, 0x57}
CHANNEL_TAGS = {0x54, 0x56, 0x58}

# DataType code -> (名称, 每值字节数)   （getSizeOfValue，见笔记 §6.2）
DATATYPE = {
    0: ('equidistant', 8),   # Equidistant: 实际值由 start+inc 生成
    1: ('binary_u8', 1),
    2: ('binary_u16', 2),
    3: ('integral_i16', 2),
    4: ('integral_int3', 3),
    5: ('integral_i32', 4),
    6: ('integral_i64', 8),
    7: ('numeric_f32', 4),
    8: ('numeric_f64', 8),
    9: ('numeric_rat8', 16),  # RAT64: 两个 int64
    10:('compound_u64', 8),
    11:('integral_i8', 1),
}


def read_len(data, p, limit):
    """变长整数（id/len 通用）: <0xFD 单字节; 0xFD->u16; 0xFE->u32; 0xFF->u64"""
    if p < 0 or p >= limit:
        return None
    b = data[p]
    if b == 0xFD:
        if p + 3 > limit: return None
        return struct.unpack_from('<H', data, p+1)[0], p+3
    if b == 0xFE:
        if p + 5 > limit: return None
        return struct.unpack_from('<I', data, p+1)[0], p+5
    if b == 0xFF:
        if p + 9 > limit: return None
        return struct.unpack_from('<Q', data, p+1)[0], p+9
    return b, p + 1


def iter_tlv(data, cs, ce):
    """顺序迭代 [cs,ce) 内 TLV: (id, content_start, content_end)；无法解析处停止"""
    out = []; p = cs
    while p < ce:
        r = read_len(data, p, ce)
        if r is None: break
        ident, q = r
        r2 = read_len(data, q, ce)
        if r2 is None: break
        ln, c0 = r2
        c1 = c0 + ln
        if c1 > ce or c1 <= p: break
        out.append((ident, c0, c1))
        p = c1
    return out


def as_int(data, cs, ce):
    raw = data[cs:ce]
    return int.from_bytes(raw, 'little', signed=False) if raw else None


def as_double(data, cs, ce):
    if ce - cs == 8: return struct.unpack_from('<d', data, cs)[0]
    if ce - cs == 4: return float(struct.unpack_from('<f', data, cs)[0])
    return None


def parse_rat8(data, cs, ce):
    """解析 LDSF 变长有理数 RAT8: [numLen:u8][num LE][denLen:u8][den LE] -> (num, den)"""
    b = data[cs:ce]; i = 0
    try:
        nl = b[i]; i += 1
        num = int.from_bytes(b[i:i+nl], 'little'); i += nl
        dl = b[i]; i += 1
        den = int.from_bytes(b[i:i+dl], 'little')
        return num, den
    except Exception:
        return 0, 0


def as_str(data, cs, ce):
    raw = data[cs:ce].rstrip(b'\x00')
    if not raw:
        return None
    try:
        if raw[:2] == b'\xff\xfe':
            return raw[2:].decode('utf-16-le', 'ignore').rstrip('\x00')
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return raw.decode('latin-1', 'ignore')


class Channel:
    __slots__ = ('number','short','name','dtype','size','scale','offset','unit',
                 'range_pos','range_neg','domain_id','in_block_offset','nvalues','min_raw','max_raw',
                 'start_value','increment_value','sample_rate')
    def __init__(self):
        self.number=None; self.short=None; self.name=None
        self.dtype=None; self.size=None; self.scale=None; self.offset=None
        self.unit=None; self.range_pos=None; self.range_neg=None
        self.domain_id=None; self.in_block_offset=None
        self.nvalues=None; self.min_raw=None; self.max_raw=None
        self.start_value=None; self.increment_value=None; self.sample_rate=None

class Domain:
    __slots__ = ('id','tags','N','channels','blocks','stub_meta')
    def __init__(self):
        self.id=None; self.tags=set(); self.N=None; self.channels=[]; self.blocks=[]
        self.stub_meta={}   # 通道序号(0x26) -> {nvalues(0x11), min(0x37), max(0x38)}

class Block:
    __slots__ = ('data_start','marker','seq','vpb','nbytes','typ')
    def __init__(self):
        self.data_start=None; self.marker=None; self.seq=None
        self.vpb=None; self.nbytes=None; self.typ=None


class LdsfReader:
    def __init__(self, path):
        self.path = path
        self.size = os.path.getsize(path)
        with open(path, 'rb') as f:
            self.data = f.read()
        self.byteorder_le = True
        self.domains = {}      # id -> Domain
        self.channels = {}     # number -> Channel
        self._parse_magic()
        self._parse_headers()
        self._finalize()

    # -- 文件骨架 --
    def _parse_magic(self):
        d = self.data
        magic = d[:64].split(b'\x00')[0].decode('latin-1', 'ignore')
        self.magic = magic
        # "byte order 4321" -> little endian storage
        self.byteorder_le = '4321' in magic

    def _header_blocks(self):
        d = self.data; n = len(d); out = []; p = 0
        while True:
            s = d.find(START_HEADER, p)
            if s < 0: break
            p = s + 1
            if s + 13 > n or d[s+8] != 0xFE: continue
            ln = struct.unpack_from('<I', d, s+9)[0]
            if ln <= 0 or s + 13 + ln > n: continue
            out.append((s, s+13, s+13+ln))
        return out

    def _parse_headers(self):
        d = self.data
        for (s, cs, ce) in self._header_blocks():
            for ident, a, b in iter_tlv(d, cs, ce):
                if ident in DOMAIN_TAGS:
                    self._parse_domain(ident, a, b)

    def _parse_domain(self, tag, cs, ce):
        d = self.data
        dom_id = None; N = None; block_addrs = []
        sub = iter_tlv(d, cs, ce)
        # 先找 domain id (0x25) / N (0x59) / 块表 (0x27)
        for ident, a, b in sub:
            if ident == 0x25:
                dom_id = as_int(d, a, b)
            elif ident == 0x59:
                v = as_int(d, a, b)
                if v is not None: N = v
            elif ident == 0x27:
                ln = (b - a) // 8
                if ln > 0 and (b - a) % 8 == 0:
                    block_addrs = list(struct.unpack_from('<%dq' % ln, d, a))
        if dom_id is None:
            return
        dom = self.domains.get(dom_id)
        if dom is None:
            dom = Domain(); dom.id = dom_id; self.domains[dom_id] = dom
        dom.tags.add(tag)
        if N is not None: dom.N = N
        if block_addrs: dom.blocks = block_addrs        # 最终 header 覆盖为完整表
        # 解析通道子头
        for ident, a, b in sub:
            if ident in CHANNEL_TAGS:
                self._parse_channel(ident, a, b, dom)

    def _parse_channel(self, tag, cs, ce, dom):
        d = self.data
        ch = Channel(); ch.domain_id = dom.id
        index = None; nvalues = None; mn = None; mx = None
        for ident, a, b in iter_tlv(d, cs, ce):
            if ident == 0x0f:
                ch.number = as_int(d, a, b)
            elif ident == 0x26:
                index = as_int(d, a, b)
            elif ident == 0x11:
                nvalues = as_int(d, a, b)
            elif ident == 0x37:
                v = as_int(d, a, b)
                if v is not None and (b - a) == 4 and v >= 0x80000000: v -= 0x100000000
                mn = v
            elif ident == 0x38:
                v = as_int(d, a, b)
                if v is not None and (b - a) == 4 and v >= 0x80000000: v -= 0x100000000
                mx = v
            elif ident == 0x5a:
                self._parse_datatype(ch, a, b)
            elif ident == 0x6f and ch.short is None:
                ch.short = as_str(d, a, b)
            elif ident == 0x3b and ch.name is None:
                ch.name = as_str(d, a, b)
            elif ident == 0x0d and ch.name is None:
                ch.name = as_str(d, a, b)
            elif ident == 0x82 and ch.range_pos is None:
                ch.range_pos = as_double(d, a, b)
            elif ident == 0x83 and ch.range_neg is None:
                ch.range_neg = as_double(d, a, b)
            elif ident in (0x6c, 0x84) and ch.unit is None:
                ch.unit = self._parse_unit(a, b)
        if ch.number is None:
            # 最终 header 的"通道桩": 只有 0x26(序) + 0x11(值数) + 0x37/0x38(min/max)
            if index is not None:
                m = dom.stub_meta.get(index, {})
                if nvalues is not None: m['nvalues'] = nvalues
                if mn is not None: m['min'] = mn
                if mx is not None: m['max'] = mx
                dom.stub_meta[index] = m
            return
        # 合并到全局（同号通道可能在多个 header 块出现：补全空字段）
        ex = self.channels.get(ch.number)
        if ex is None:
            self.channels[ch.number] = ch
        else:
            for f in ('short','name','dtype','scale','offset','unit','range_pos','range_neg','nvalues'):
                if getattr(ex, f) is None and getattr(ch, f) is not None:
                    setattr(ex, f, getattr(ch, f))
            if ex.size is None and ch.size is not None: ex.size = ch.size
            if ex.domain_id is None: ex.domain_id = ch.domain_id

    def _parse_datatype(self, ch, cs, ce):
        d = self.data
        for ident, a, b in iter_tlv(d, cs, ce):
            if ident == 0x28 and ch.dtype is None and b - a >= 1:
                ch.dtype = d[a]
                ch.size = DATATYPE.get(ch.dtype, ('?', None))[1]
            elif ident == 0x1b and ch.scale is None:
                ch.scale = as_double(d, a, b)
            elif ident == 0x1c and ch.offset is None:
                ch.offset = as_double(d, a, b)
            elif ident == 0x19:      # Equidistant start (RAT8)
                num, den = parse_rat8(d, a, b)
                if den: ch.start_value = num / den
            elif ident == 0x1a:      # Equidistant increment (RAT8); 采样率 = den/num
                num, den = parse_rat8(d, a, b)
                if num:
                    ch.increment_value = num / den if den else None
                    ch.sample_rate = den / num

    def _parse_unit(self, cs, ce):
        d = self.data
        for ident, a, b in iter_tlv(d, cs, ce):
            if ident == 0x36:
                return as_str(d, a, b)
        return None

    # -- 收官: 归属域、算帧内偏移 --
    def _finalize(self):
        # 把通道挂到域
        for num, ch in self.channels.items():
            dom = self.domains.get(ch.domain_id)
            if dom is not None:
                dom.channels.append(ch)
        # 解析每个块头 + 计算帧内偏移
        for dom in self.domains.values():
            if dom.N is None:
                # 从块头推断 N
                for bs in dom.blocks:
                    bi = self._parse_block(bs)
                    if bi and bi.vpb:
                        dom.N = bi.vpb; break
            dom.channels.sort(key=lambda c: (c.number if c.number is not None else 0))
            # 最终 header 通道桩 0x26 = 域内全部通道(含时间轴)的序号 -> 0x11 值数
            for i, ch in enumerate(dom.channels):
                m = dom.stub_meta.get(i)
                if m:
                    if 'nvalues' in m: ch.nvalues = m['nvalues']
                    if 'min' in m: ch.min_raw = m['min']
                    if 'max' in m: ch.max_raw = m['max']
            off = 0
            for ch in dom.channels:
                if ch.dtype == 0:
                    # equidistant(时间轴): 由 start+increment 生成, 不占数据块空间, 不计入偏移
                    ch.in_block_offset = None
                    continue
                ch.in_block_offset = off
                if ch.size and dom.N:
                    off += ch.size * dom.N
                    if off % 16:
                        off = (off // 16 + 1) * 16

    def _parse_block(self, data_start):
        d = self.data
        lo = max(0, data_start - 300)
        m = d.rfind(DATA_BLOCK_MARKER, lo, data_start + 1)
        if m < 0:
            return None
        bi = Block(); bi.data_start = data_start; bi.marker = m
        p = m + 9
        if p + 4 > self.size: return bi
        plen = struct.unpack_from('<I', d, p)[0]
        q = p + 4; end = q + plen
        if end > self.size: end = self.size
        while q + 6 <= end:
            ident = struct.unpack_from('<H', d, q)[0]
            val = struct.unpack_from('<I', d, q+2)[0]
            q += 6
            if ident == 0x425: bi.seq = val
            elif ident == 0x459: bi.vpb = val
            elif ident == 0x45c: bi.nbytes = val
            elif ident == 0xfe5d: bi.typ = val
        return bi

    # -- 值读取 --
    def _decode_element(self, off, code):
        d = self.data
        if code == 4:      # INT3 24bit signed
            v = d[off] | (d[off+1] << 8) | (d[off+2] << 16)
            if v & 0x800000: v -= 0x1000000
            return v
        if code == 8:  return struct.unpack_from('<d', d, off)[0]
        if code == 7:  return struct.unpack_from('<f', d, off)[0]
        if code == 3:  return struct.unpack_from('<h', d, off)[0]
        if code == 5:  return struct.unpack_from('<i', d, off)[0]
        if code == 6:  return struct.unpack_from('<q', d, off)[0]
        if code == 1:  return d[off]
        if code == 2:  return struct.unpack_from('<H', d, off)[0]
        if code == 11:
            v = d[off]
            return v - 256 if v >= 128 else v
        if code == 10: return struct.unpack_from('<Q', d, off)[0]
        if code == 9:
            return struct.unpack_from('<qq', d, off)
        raise ValueError('unsupported datatype %s' % code)

    def read_raw(self, channel_num, max_n=None):
        """读通道原始值（按块顺序拼接，按通道 0x11 值数截断）"""
        ch = self.channels.get(channel_num)
        if ch is None: raise KeyError('no channel %s' % channel_num)
        dom = self.domains.get(ch.domain_id)
        if dom is None: return []
        cap = ch.nvalues
        base_off = ch.in_block_offset or 0
        out = []
        for bs in dom.blocks:
            if cap is not None and len(out) >= cap:
                break
            bi = self._parse_block(bs)
            if bi is None or not bi.vpb:
                continue
            cnt = bi.vpb
            if cap is not None:
                cnt = min(cnt, cap - len(out))
            if cnt <= 0:
                continue
            base = bi.data_start + base_off
            for i in range(cnt):
                out.append(self._decode_element(base + i * ch.size, ch.dtype))
                if max_n is not None and len(out) >= max_n:
                    return out
        return out

    def to_si(self, ch, raw):
        if ch.dtype in (7, 8):     # float 已是物理值
            return raw
        if ch.dtype == 9:
            return raw
        scale = ch.scale if ch.scale is not None else 1.0
        offset = ch.offset if ch.offset is not None else 0.0
        if isinstance(raw, tuple):
            return raw
        return scale * raw + offset

    def read_si(self, channel_num, max_n=None):
        ch = self.channels[channel_num]
        return [self.to_si(ch, v) for v in self.read_raw(channel_num, max_n)]

    # -- 展示 --
    def list_channels(self):
        rows = []
        for num in sorted(self.channels):
            c = self.channels[num]
            rows.append(dict(number=num, short=c.short, name=c.name,
                             dtype=DATATYPE.get(c.dtype, ('?', None))[0],
                             size=c.size, scale=c.scale, offset=c.offset,
                             unit=c.unit, range_pos=c.range_pos, range_neg=c.range_neg,
                             domain=c.domain_id))
        return rows

    def domains_info(self):
        out = []
        for did in sorted(self.domains):
            dom = self.domains[did]
            out.append(dict(id=did, tags=sorted(dom.tags), N=dom.N,
                            nblocks=len(dom.blocks), nchannels=len(dom.channels),
                            blocks=dom.blocks[:4]))
        return out


def _csv_fmt(v):
    if isinstance(v, tuple):
        return ';'.join(str(x) for x in v)
    if isinstance(v, float):
        return '%.10g' % v
    return v


def _channel_key(ch):
    import re
    base = ch.short or ch.name or ('ch%s' % ch.number)
    base = re.sub(r'[^0-9A-Za-z_]+', '_', base).strip('_') or 'ch'
    return '%s_%s' % (ch.number, base)


def collect_channels(r):
    out = []
    for num in sorted(r.channels):
        ch = r.channels[num]
        if ch.dtype == 0 or ch.dtype is None or not ch.size:
            continue
        if ch.in_block_offset is None:
            continue
        dom = r.domains.get(ch.domain_id)
        if not dom or not dom.blocks:
            continue
        out.append(ch)
    return out


def export_all(r, si, csv_path=None, npz_path=None, max_n=None):
    """批量导出所有数据通道到 CSV / NPZ"""
    cols = []   # (key, label, ch, values, floating)
    used = {}
    for ch in collect_channels(r):
        vals = r.read_si(ch.number, max_n) if si else r.read_raw(ch.number, max_n)
        key = _channel_key(ch)
        if key in used:
            used[key] += 1; key = '%s_%d' % (key, used[key])
        else:
            used[key] = 0
        label = '%s:%s' % (ch.number, (ch.short or ch.name or 'ch'))
        floating = si or (ch.dtype in (7, 8))
        cols.append((key, label, ch, vals, floating))

    if csv_path:
        import csv as _csv
        maxlen = max((len(v) for _, _, _, v, _ in cols), default=0)
        with open(csv_path, 'w', newline='', encoding='utf-8') as f:
            w = _csv.writer(f)
            w.writerow(['index'] + [c[1] for c in cols])
            for i in range(maxlen):
                row = [i]
                for _, _, _, v, _ in cols:
                    row.append(_csv_fmt(v[i]) if i < len(v) else '')
                w.writerow(row)
        print('wrote CSV :', csv_path, '(%d 通道 × %d 行)' % (len(cols), maxlen))

    if npz_path:
        import numpy as np
        arrs = {}
        for key, label, ch, vals, floating in cols:
            if vals and isinstance(vals[0], tuple):
                arrs[key] = np.array(vals, dtype=np.int64)
            elif floating:
                arrs[key] = np.array(vals, dtype=np.float64)
            else:
                arrs[key] = np.array(vals, dtype=np.int64)
        np.savez_compressed(npz_path, **arrs)
        print('wrote NPZ :', npz_path, '(%d 通道)' % len(arrs))
    return len(cols)


def export_one(r, num, si, csv_path=None, npz_path=None, max_n=None):
    ch = r.channels[num]
    vals = r.read_si(num, max_n) if si else r.read_raw(num, max_n)
    key = _channel_key(ch); label = '%s:%s' % (num, ch.short or ch.name or 'ch')
    floating = si or (ch.dtype in (7, 8))
    if csv_path:
        import csv as _csv
        with open(csv_path, 'w', newline='', encoding='utf-8') as f:
            w = _csv.writer(f); w.writerow(['index', label])
            for i, v in enumerate(vals):
                w.writerow([i, _csv_fmt(v)])
        print('wrote CSV :', csv_path, '(%d 值)' % len(vals))
    if npz_path:
        import numpy as np
        if vals and isinstance(vals[0], tuple):
            arr = np.array(vals, dtype=np.int64)
        elif floating:
            arr = np.array(vals, dtype=np.float64)
        else:
            arr = np.array(vals, dtype=np.int64)
        np.savez_compressed(npz_path, **{key: arr})
        print('wrote NPZ :', npz_path)


def main():
    ap = argparse.ArgumentParser(description='LDSF pure-Python reader')
    ap.add_argument('file')
    ap.add_argument('--list', action='store_true')
    ap.add_argument('--domains', action='store_true')
    ap.add_argument('--channel', type=int)
    ap.add_argument('--n', type=int, default=None)
    ap.add_argument('--si', action='store_true')
    ap.add_argument('--all', action='store_true', help='批量导出全部数据通道')
    ap.add_argument('--csv', help='CSV 输出路径')
    ap.add_argument('--npz', help='NPZ 输出路径')
    ap.add_argument('--dump-json')
    args = ap.parse_args()

    r = LdsfReader(args.file)
    print('# %s  size=%.1f MB  %s' % (os.path.basename(args.file), r.size/1048576, r.magic))
    if args.domains or args.list:
        for d in r.domains_info():
            print('  domain id=%-3s tags=%s N=%-6s blocks=%-3d channels=%d %s' % (
                d['id'], d['tags'], d['N'], d['nblocks'], d['nchannels'], d['blocks']))
    if args.list:
        print('%-6s %-8s %-14s %-10s %-8s %-22s %-8s' % ('num','short','dtype','size','scale','name','unit'))
        for c in r.list_channels():
            print('%-6s %-8s %-14s %-10s %-8s %-22s %-8s' % (
                c['number'], (c['short'] or '')[:8], c['dtype'], c['size'],
                ('%.4g' % c['scale']) if c['scale'] is not None else '',
                (c['name'] or '')[:22], (c['unit'] or '')[:8]))

    # --all: 批量导出
    if args.all:
        base = os.path.splitext(args.file)[0]
        csvp = args.csv or (base + ('.si.csv' if args.si else '.csv'))
        npzp = args.npz or (base + ('.si.npz' if args.si else '.npz'))
        n = export_all(r, args.si, csvp, npzp, args.n)
        print('导出完成: %d 个数据通道, %s=%s' % (n, 'SI' if args.si else 'raw', '全部值' if args.n is None else '前%d值' % args.n))
        return

    if args.channel is not None:
        if args.csv or args.npz:
            export_one(r, args.channel, args.si, args.csv, args.npz, args.n)
        else:
            ch = r.channels[args.channel]
            m = args.n if args.n is not None else 20
            vals = r.read_si(args.channel, m) if args.si else r.read_raw(args.channel, m)
            print('channel %s (%s / %s) dtype=%s n=%d:' % (
                args.channel, ch.short, ch.name, DATATYPE.get(ch.dtype, ('?',))[0], len(vals)))
            for v in vals:
                print('   %s' % v)
    if args.dump_json:
        out = dict(file=args.file, magic=r.magic, domains=r.domains_info(),
                   channels=r.list_channels())
        if args.channel is not None:
            m = args.n if args.n is not None else 20
            out['values'] = r.read_si(args.channel, m) if args.si else r.read_raw(args.channel, m)
        with open(args.dump_json, 'w', encoding='utf-8') as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
        print('wrote', args.dump_json)


if __name__ == '__main__':
    main()
