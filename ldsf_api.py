# -*- coding: utf-8 -*-
"""
ldsf_api.py —— LDSF 读取的 Pythonic 接口（面向在其它脚本中直接调用）

用法：
    from ldsf_api import ldsf_read_fun, read_ldsf
    data = ldsf_read_fun("x.ldsf")                 # 读全部数据通道
    data = ldsf_read_fun("x.ldsf", channels=[12,15])   # 只读指定通道号
    data = ldsf_read_fun("x.ldsf", channels="C1")      # 按短名/名称
    c = data["C1"]          # 或 data[12]
    c.values                # 物理值(SI/用户单位) list
    c.raw                   # 原始存储值 list
    c.arr()                 # numpy 数组(需 numpy)
    c.unit, c.name, c.scale, c.offset, c.n_values, ...
    for ch in data: ...     # 遍历通道
    data.domains            # 域信息

返回的 `LdsfData` / `ChannelData` / `DomainInfo` 均为 dataclass，字段齐全、可直接属性访问；
另提供 `.info()` 返回 dict 便于序列化。
"""
import os
from dataclasses import dataclass, field
from typing import Optional, List, Dict, Union, Iterator

from ldsf_read import LdsfReader, DATATYPE


# ---------------- 数据结构 ----------------
@dataclass
class DomainInfo:
    id: int
    tags: List[int]
    values_per_block: Optional[int]        # N (0x59)
    n_blocks: int
    channel_numbers: List[int]
    blocks: List[dict]                     # [{data_start, vpb, typ, seq}, ...]
    # —— ATFX 富化信息（可选）——
    sample_rate: Optional[float] = None            # 采样率(Hz)
    start_time: Optional[float] = None             # 起始时间(s, equidistant 轴 start)
    number_of_rows: Optional[int] = None           # 该采集组样本数
    submatrix_id: Optional[str] = None             # ATFX Submatrix Id
    submatrix_name: Optional[str] = None
    measurement_name: Optional[str] = None
    parameters: Dict[str, str] = field(default_factory=dict)   # 采集组参数(name->value)

    def info(self):
        return dict(id=self.id, tags=self.tags, values_per_block=self.values_per_block,
                    n_blocks=self.n_blocks, channel_numbers=self.channel_numbers,
                    blocks=self.blocks, sample_rate=self.sample_rate,
                    start_time=self.start_time,
                    number_of_rows=self.number_of_rows, submatrix_id=self.submatrix_id,
                    submatrix_name=self.submatrix_name, measurement_name=self.measurement_name,
                    parameters=self.parameters)


@dataclass
class ChannelData:
    number: int
    short_name: Optional[str]
    name: Optional[str]
    unit: Optional[str]
    data_type: str
    data_type_code: int
    value_size: int
    scale: Optional[float]
    offset: Optional[float]
    range_pos: Optional[float]
    range_neg: Optional[float]
    n_values: int
    domain_id: int
    values: List[float] = field(default_factory=list)   # 物理值(SI/用户单位)
    raw: List[float] = field(default_factory=list)       # 原始存储值
    raw_min: Optional[float] = None
    raw_max: Optional[float] = None
    value_min: Optional[float] = None                    # 物理值最小值
    value_max: Optional[float] = None
    # —— ATFX 富化信息（可选）——
    sample_rate: Optional[float] = None                  # 采样率(Hz)
    submatrix_id: Optional[str] = None
    parameters: Dict[str, str] = field(default_factory=dict)   # 该通道参数(name->value)

    # 便捷别名
    @property
    def si(self): return self.values
    @property
    def label(self):
        return '%s:%s' % (self.number, self.short_name or self.name or 'ch')

    def __len__(self): return len(self.values)
    def __getitem__(self, i): return self.values[i]

    def arr(self, raw=False):
        """返回 numpy 数组（需 numpy）"""
        import numpy as np
        return np.asarray(self.raw if raw else self.values)

    def first(self, n=10): return self.values[:n]

    def info(self):
        return dict(number=self.number, short_name=self.short_name, name=self.name,
                    unit=self.unit, data_type=self.data_type, data_type_code=self.data_type_code,
                    value_size=self.value_size, scale=self.scale, offset=self.offset,
                    range_pos=self.range_pos, range_neg=self.range_neg,
                    n_values=self.n_values, domain_id=self.domain_id,
                    raw_min=self.raw_min, raw_max=self.raw_max,
                    value_min=self.value_min, value_max=self.value_max,
                    sample_rate=self.sample_rate, submatrix_id=self.submatrix_id,
                    parameters=self.parameters)


@dataclass
class LdsfData:
    path: str
    magic: str
    version: Optional[int]
    byte_order: Optional[str]
    file_size: int
    domains: List[DomainInfo]
    channels: Dict[Union[int, str], ChannelData]   # 主键为通道号；同时可按名索引
    _by_name: Dict[str, int] = field(default_factory=dict, repr=False)
    atfx_path: Optional[str] = None
    atfx: Optional[dict] = None
    measurement_name: Optional[str] = None

    # -- 访问 --
    def __getitem__(self, key):
        return self.channel(key)

    def channel(self, key):
        if isinstance(key, int):
            return self.channels[key]
        # 字符串：短名或名称（不区分大小写）
        if key in self._by_name:
            return self.channels[self._by_name[key]]
        lk = key.lower()
        for nm, num in self._by_name.items():
            if nm.lower() == lk:
                return self.channels[num]
        raise KeyError('channel %r not found' % (key,))

    def __iter__(self) -> Iterator[ChannelData]:
        return iter(self.channels.values())

    def __len__(self): return len(self.channels)

    def keys(self): return list(self.channels.keys())
    def items(self): return self.channels.items()
    def channel_numbers(self): return list(self.channels.keys())

    def info(self):
        return dict(path=self.path, magic=self.magic, version=self.version,
                    byte_order=self.byte_order, file_size=self.file_size,
                    n_domains=len(self.domains), n_channels=len(self.channels),
                    domains=[d.info() for d in self.domains],
                    channels=[c.info() for c in self.channels.values()])

    def arrays(self, raw=False):
        """{短名(或ch号): numpy数组} —— 方便直接喂给 numpy/绘图/保存"""
        out = {}
        for num, c in self.channels.items():
            key = c.short_name or ('ch%d' % num)
            out[key] = c.arr(raw=raw)
        return out

    def sample_rates(self):
        """{域id: 采样率Hz}（来自 ATFX acquisition sample rate）"""
        return {d.id: d.sample_rate for d in self.domains if d.sample_rate is not None}

    def to_dict(self):
        """轻量 dict 汇总（不含海量值，用于打印/存元数据）"""
        return self.info()

    def __repr__(self):
        return '<LdsfData %s: %d 域, %d 通道>' % (
            os.path.basename(self.path), len(self.domains), len(self.channels))


# ---------------- ATFX 参数解析（补充采样率/采集参数） ----------------
def _find_atfx(ldsf_path: str) -> Optional[str]:
    """根据 ldsf 路径猜同名 .atfx（同目录 / atfx 子目录 / _1 后缀）"""
    d = os.path.dirname(os.path.abspath(ldsf_path))
    base = os.path.splitext(os.path.basename(ldsf_path))[0]
    cands = [
        os.path.join(d, base + '.atfx'),
        os.path.join(d, base + '_1.atfx'),
        os.path.join(os.path.dirname(d), 'atfx', base + '_1.atfx'),
        os.path.join(os.path.dirname(d), 'atfx', base + '.atfx'),
    ]
    for c in cands:
        if os.path.exists(c):
            return c
    # 同目录任意 .atfx
    if os.path.isdir(d):
        for fn in os.listdir(d):
            if fn.lower().endswith('.atfx'):
                return os.path.join(d, fn)
    return None


def read_atfx_params(atfx_path: str) -> dict:
    """解析 ATFX，返回按 Submatrix / LocalColumn 组织的参数与采样率。"""
    import xml.etree.ElementTree as ET

    def strip_ns(t): return t.split('}')[-1]

    def txt(e, n):
        for c in e:
            if strip_ns(c.tag) == n:
                return (c.text or '').strip()
        return None

    root = ET.parse(atfx_path).getroot()

    # 参数集: setid -> {name: value}
    pset = {}
    for e in root.iter():
        if strip_ns(e.tag) == 'Parameter':
            sid = txt(e, 'ParameterSetId')
            nm = txt(e, 'Name'); val = txt(e, 'Value')
            if sid is not None and nm is not None:
                pset.setdefault(sid, {})[nm] = val
    # Parameter-Set: setid -> mqid
    set2mq = {}
    for e in root.iter():
        if strip_ns(e.tag) == 'Parameter-Set':
            sid = txt(e, 'Id'); mq = txt(e, 'MeasurementQuantityId')
            if sid is not None: set2mq[sid] = mq
    # MeasurementQuantity: mqid -> {localcolumn, setid, name, min,max,unit}
    mq = {}
    lc2mq = {}
    for e in root.iter():
        if strip_ns(e.tag) == 'MeasurementQuantity':
            mid = txt(e, 'Id')
            rec = dict(name=txt(e, 'Name'), lc=txt(e, 'LocalColumnId'),
                       setid=txt(e, 'Parameter-SetId'), min=txt(e, 'Min'),
                       max=txt(e, 'Max'), unitid=txt(e, 'UnitId'),
                       qty=txt(e, 'QuantityId'), mime=txt(e, 'MimeType'))
            mq[mid] = rec
            if rec['lc']: lc2mq[rec['lc']] = mid
    # LocalColumn: lc -> name, submatrix
    lc_name = {}; lc_sub = {}
    for e in root.iter():
        if strip_ns(e.tag) == 'LocalColumn':
            lid = txt(e, 'Id')
            lc_name[lid] = txt(e, 'Name'); lc_sub[lid] = txt(e, 'SubmatrixId')
    # Submatrix: id -> {name, nrows, columns}
    subs = {}
    for e in root.iter():
        if strip_ns(e.tag) == 'Submatrix':
            sid = txt(e, 'Id')
            cols = (txt(e, 'LocalColumnId') or '').split()
            subs[sid] = dict(name=txt(e, 'Name'), nrows=txt(e, 'number_of_rows'), columns=cols)
    # Measurement name
    meas_name = {}
    for e in root.iter():
        if strip_ns(e.tag) == 'Measurement':
            meas_name[txt(e, 'Id')] = txt(e, 'Name')

    def to_rate(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    # 每个 LocalColumn 的参数（经 MQ -> ParameterSet）
    lc_info = {}
    for lid, name in lc_name.items():
        m = lc2mq.get(lid)
        setid = mq.get(m, {}).get('setid') if m else None
        params = dict(pset.get(setid, {})) if setid else {}
        rate = to_rate(params.get('acquisition sample rate'))
        lc_info[lid] = dict(name=name, mq=m, sub=lc_sub.get(lid), params=params,
                            sample_rate=rate,
                            vmin=to_rate(mq.get(m, {}).get('min')) if m else None,
                            vmax=to_rate(mq.get(m, {}).get('max')) if m else None)
    # 每个 Submatrix 的采样率：取组内任一通道的 acquisition sample rate
    for sid, s in subs.items():
        rate = None; agg = {}
        for lid in s['columns']:
            li = lc_info.get(lid)
            if not li: continue
            for k, v in li['params'].items():
                agg.setdefault(k, v)
            if rate is None and li['sample_rate'] is not None:
                rate = li['sample_rate']
        s['sample_rate'] = rate
        s['params'] = agg
    # 把 submatrix 采样率回填给组内缺省通道
    for lid, li in lc_info.items():
        if li['sample_rate'] is None and li['sub'] in subs:
            li['sample_rate'] = subs[li['sub']]['sample_rate']

    # 测量级兜底：全文件只有一个采样率时，回填到所有缺失的 sub/通道
    uniq = {s['sample_rate'] for s in subs.values() if s.get('sample_rate') is not None}
    fallback = next(iter(uniq)) if len(uniq) == 1 else None
    if fallback is not None:
        for s in subs.values():
            if s.get('sample_rate') is None:
                s['sample_rate'] = fallback
        for li in lc_info.values():
            if li['sample_rate'] is None:
                li['sample_rate'] = fallback

    by_name = {}
    for lid, nm in lc_name.items():
        if nm: by_name.setdefault(nm.strip(), lid)

    return dict(submatrices=subs, lc=lc_info, by_name=by_name,
                measurement_name=next(iter(meas_name.values()), None))


def _match_lc_by_name(ch, lc_by_name):
    """把 LDSF 通道名匹配到 ATFX LocalColumn 名"""
    cands = []
    if ch.name: cands.append(ch.name.strip())
    if ch.short and ch.name: cands.append((ch.short.strip() + ' ' + ch.name.strip()))
    if ch.short: cands.append(ch.short.strip())
    for c in cands:
        if c in lc_by_name:
            return lc_by_name[c]
    # 后缀匹配（取最长）
    best = None; bl = -1
    for nm, lid in lc_by_name.items():
        for c in cands:
            if nm.endswith(c) or nm.endswith(' ' + c):
                if len(c) > bl:
                    best = lid; bl = len(c)
    return best


def _enrich_from_atfx(data: 'LdsfData', atfx_info: dict):
    lc_by_name = atfx_info.get('by_name', {})
    lc = atfx_info.get('lc', {})
    subs = atfx_info.get('submatrices', {})

    # 通道级
    for num, cd in data.channels.items():
        ch = _LdsfChannelRef(data, num)   # 轻量壳，取 name/short
        lid = _match_lc_by_name(ch, lc_by_name)
        if lid is None:
            continue
        li = lc.get(lid)
        if not li:
            continue
        cd.parameters = dict(li.get('params', {}))
        cd.submatrix_id = li.get('sub')
        if cd.sample_rate is None:
            cd.sample_rate = li.get('sample_rate')

    # 域级
    for dom in data.domains:
        chs = [data.channels[n] for n in dom.channel_numbers if n in data.channels]
        sub_ids = {c.submatrix_id for c in chs if c.submatrix_id}
        rates = [c.sample_rate for c in chs if c.sample_rate is not None]
        if sub_ids:
            # 取最常见的 submatrix
            sid = None
            for s in sub_ids:
                sid = s; break
            dom.submatrix_id = sid
            si = subs.get(sid, {})
            dom.submatrix_name = si.get('name')
            if dom.number_of_rows is None and si.get('nrows') and str(si['nrows']).isdigit():
                dom.number_of_rows = int(si['nrows'])
            dom.parameters = dict(si.get('params', {}))
            if dom.sample_rate is None and si.get('sample_rate') is not None:
                dom.sample_rate = si['sample_rate']
        if dom.sample_rate is None and rates:
            dom.sample_rate = rates[0]
        # 参数里补 sample_rate / nrows 便于查看
        if dom.sample_rate is not None:
            dom.parameters.setdefault('acquisition sample rate', '%g' % dom.sample_rate)
        if dom.number_of_rows is not None:
            dom.parameters.setdefault('number of rows', str(dom.number_of_rows))


class _LdsfChannelRef:
    """用于在富化时复用 name/short 匹配的最小对象"""
    __slots__ = ('name', 'short')
    def __init__(self, data, num):
        c = data.channels[num]
        self.name = c.name; self.short = c.short_name


# ---------------- 主入口 ----------------
def ldsf_read_fun(path: str,
                  channels: Union[None, int, str, List[Union[int, str]]] = None,
                  si: bool = True,
                  max_n: Optional[int] = None,
                  include_overview: bool = False,
                  include_annotation: bool = False,
                  domain_tags: Optional[List[int]] = None,
                  atfx: Union[None, str, bool] = None) -> LdsfData:
    """读取 LDSF 文件，返回结构化数据对象（纯 LDSF，无需 ATFX）。

    参数:
      path              : .ldsf 文件路径
      channels          : None=全部数据通道；int=通道号；str=短名/名称；list=多个
      si                : True 返回物理值(SI/用户单位)，False 仅原始值
      max_n             : 每通道最多读取值数（None=全部）
      include_overview  : 是否包含 overview 域(0x55)通道（默认否）
      include_annotation: 是否包含 annotation 域(0x57)通道（默认否）
      domain_tags       : 自定义域 tag 过滤（如 [0x53]）；给定时覆盖上面两个开关
      atfx              : 可选；None=纯 LDSF（默认）。给路径则额外合并 ATFX 采集参数
                          （采样率等已由 LDSF 自身计算，不依赖 ATFX）

    采样率/起始时间：来自 LDSF 内 equidistant 轴通道 DataType 的 increment/start（RAT8），
    即 rate = den/num，start = num/den。
    """
    r = LdsfReader(path)

    # 纯 LDSF: 用等距(equidistant)轴通道的 increment 计算各域采样率/起始时间/行数
    dom_rate = {}; dom_start = {}; dom_nrows = {}
    for did, dom in r.domains.items():
        axis = None
        for c in dom.channels:
            if c.dtype == 0 and getattr(c, 'sample_rate', None) is not None:
                axis = c; break
        if axis is not None:
            dom_rate[did] = axis.sample_rate
            dom_start[did] = axis.start_value
        nv = [c.nvalues for c in dom.channels if c.dtype not in (0, None) and c.nvalues]
        if nv:
            dom_nrows[did] = max(nv)
    # 纯 LDSF 兜底：若全文件仅一个采样率，回填到有数据块但缺采样的域
    _ur = set(dom_rate.values())
    if len(_ur) == 1:
        _one = next(iter(_ur))
        for did, dom in r.domains.items():
            if did not in dom_rate and dom.blocks:
                dom_rate[did] = _one

    # 全量通道号 -> 名称映射
    by_name = {}
    for num, ch in r.channels.items():
        if ch.short: by_name.setdefault(ch.short, num)
        if ch.name:  by_name.setdefault(ch.name, num)

    # 解析选择
    selected = _resolve_selection(channels, r, include_overview, include_annotation, domain_tags)

    chans = {}
    for num in selected:
        ch = r.channels[num]
        dom = r.domains.get(ch.domain_id)
        raw = r.read_raw(num, max_n)
        if si and ch.dtype not in (7, 8):
            vals = [r.to_si(ch, v) for v in raw]
        else:
            vals = list(raw)
        # 物理 min/max
        vmin = vmax = None
        if vals:
            try:
                vmin = min(vals); vmax = max(vals)
            except TypeError:
                vmin = vmax = None
        cd = ChannelData(
            number=num,
            short_name=ch.short, name=ch.name, unit=ch.unit,
            data_type=DATATYPE.get(ch.dtype, ('unknown', None))[0],
            data_type_code=ch.dtype if ch.dtype is not None else -1,
            value_size=ch.size or 0,
            scale=ch.scale, offset=ch.offset,
            range_pos=ch.range_pos, range_neg=ch.range_neg,
            n_values=len(raw), domain_id=ch.domain_id,
            values=vals, raw=list(raw),
            raw_min=ch.min_raw, raw_max=ch.max_raw,
            value_min=vmin, value_max=vmax,
            sample_rate=dom_rate.get(ch.domain_id),
        )
        chans[num] = cd

    # 域信息
    dom_infos = []
    for did in sorted(r.domains):
        dom = r.domains[did]
        blocks = []
        for bs in dom.blocks:
            bi = r._parse_block(bs)
            blocks.append(dict(data_start=bs,
                               vpb=(bi.vpb if bi else None),
                               typ=(bi.typ if bi else None),
                               seq=(bi.seq if bi else None)))
        dom_infos.append(DomainInfo(
            id=did, tags=sorted(dom.tags), values_per_block=dom.N,
            n_blocks=len(dom.blocks),
            channel_numbers=[c.number for c in dom.channels],
            blocks=blocks,
            sample_rate=dom_rate.get(did),
            start_time=dom_start.get(did),
            number_of_rows=dom_nrows.get(did)))

    # 文件头信息
    version = None; byte_order = None
    try:
        parts = r.magic.split(',')
        for p in parts:
            if 'version' in p: version = int(p.split()[-1])
            if 'byte order' in p: byte_order = p.split()[-1]
    except Exception:
        pass

    by_name_sel = {}
    for num, cd in chans.items():
        if cd.short_name: by_name_sel.setdefault(cd.short_name, num)
        if cd.name: by_name_sel.setdefault(cd.name, num)

    data = LdsfData(path=path, magic=r.magic, version=version, byte_order=byte_order,
                    file_size=r.size, domains=dom_infos, channels=chans,
                    _by_name=by_name_sel)
    if not data.measurement_name:
        data.measurement_name = os.path.splitext(os.path.basename(path))[0]

    # —— ATFX 富化：补充采样率 / 采集参数 / Submatrix 信息 ——
    atfx_path = None
    if atfx is True or atfx == 'auto':
        atfx_path = _find_atfx(path)
    elif isinstance(atfx, str) and atfx:
        atfx_path = atfx
    if atfx_path and os.path.exists(atfx_path):
        try:
            info = read_atfx_params(atfx_path)
            data.atfx_path = atfx_path
            data.atfx = info
            data.measurement_name = info.get('measurement_name')
            _enrich_from_atfx(data, info)
        except Exception as ex:
            data.atfx_path = atfx_path
            data.atfx = {'error': str(ex)}
    return data


def _resolve_selection(channels, r, include_overview=False, include_annotation=False, domain_tags=None):
    """把 channels 选择解析成通道号列表（只含可解码的数据通道）"""
    if domain_tags is not None:
        allowed = set(domain_tags)
    else:
        allowed = {0x53}
        if include_overview: allowed.add(0x55)
        if include_annotation: allowed.add(0x57)

    def dom_tag(ch):
        dom = r.domains.get(ch.domain_id)
        if not dom: return None
        return min(dom.tags) if dom.tags else None

    decodable = []
    for num in sorted(r.channels):
        ch = r.channels[num]
        if ch.dtype in (0, None) or not ch.size or ch.in_block_offset is None:
            continue
        dom = r.domains.get(ch.domain_id)
        if not dom or not dom.blocks:
            continue
        decodable.append(num)

    # 默认数据域过滤（若过滤后为空则回退全部可解码通道）
    filtered = [n for n in decodable if dom_tag(r.channels[n]) in allowed]
    if filtered:
        decodable = filtered

    if channels is None:
        return decodable

    # channels 指定时，在“全部可解码”范围内解析（不受域过滤限制）
    full = []
    for num in sorted(r.channels):
        ch = r.channels[num]
        if ch.dtype in (0, None) or not ch.size or ch.in_block_offset is None:
            continue
        dom = r.domains.get(ch.domain_id)
        if not dom or not dom.blocks:
            continue
        full.append(num)

    items = channels if isinstance(channels, (list, tuple, set)) else [channels]
    out = []
    for it in items:
        if isinstance(it, int):
            if it in r.channels: out.append(it)
        else:
            hit = None
            lk = str(it).lower()
            for num in full:
                ch = r.channels[num]
                for cand in (ch.short, ch.name):
                    if cand and cand.lower() == lk:
                        hit = num; break
                if hit is None:
                    for cand in (ch.short, ch.name):
                        if cand and lk in cand.lower():
                            hit = num; break
                if hit is not None: break
            if hit is not None: out.append(hit)
    seen = set(); res = []
    for x in out:
        if x not in seen:
            seen.add(x); res.append(x)
    return res


# 别名，方便直接用 read_ldsf(...)
read_ldsf = ldsf_read_fun


if __name__ == '__main__':
    import sys
    path = sys.argv[1] if len(sys.argv) > 1 else 'datas/pure ldsf/监测路 60kph 1.ldsf'
    data = ldsf_read_fun(path)
    print(data)
    print('file:', data.magic, '| version', data.version, '| byte_order', data.byte_order)
    print('measurement:', data.measurement_name, '| atfx:', data.atfx_path)
    print('domains:', len(data.domains), '  channels:', len(data.channels))
    print('sample_rates(Hz):', data.sample_rates())
    for i, ch in enumerate(data):
        print('  %-6s %-8s %-14s n=%-7d unit=%-6s rate=%-8s name=%s' % (
            ch.number, ch.short_name, ch.data_type, ch.n_values, ch.unit, ch.sample_rate, ch.name))
        if i >= 12:
            break
    c = data[data.keys()[0]]
    print('示例通道', c.label, '前5物理值:', c.values[:5])
