# -*- coding: utf-8 -*-
"""
ATFX + LDSF 读取器 —— 依据 ASAM ODS ATFX 头信息解析 Siemens Simcenter Testlab 的
LMS Data Streaming Format (.ldsf) 二进制数据。

用法:
    python atfx_ldsf_reader.py <atfx文件> <ldsf文件> [输出目录]

原理:
  ATFX (ASAM ODS 5.3.1 XML) 的 <ExternalComponent> 元素给出了每个数据块在 ldsf 中的
  起始字节偏移(start_offset)、块大小(block_size)、每块值数(valuesperblock)、块内偏移
  (value_offset)、值类型(value_type)与位深(ao_bit_count)。同一通道(LocalColumn)由多个
  ExternalComponent 按 ordinal_number 顺序拼接; 通道的物理量换算由 LocalColumn 的
  generation_parameters = "offset scale" 给出:  phys = raw * scale + offset。
"""
import sys, os, math, json
import xml.etree.ElementTree as ET
import numpy as np

def strip(t):
    return t.split('}')[-1]

def txt(e, n):
    for c in e:
        if strip(c.tag) == n:
            return c.text
    return None

def num(s, default=0.0):
    try:
        return float(s)
    except (TypeError, ValueError):
        return default

# ---------- 1. 解析 ATFX 头 ----------
def parse_atfx(path):
    root = ET.parse(path).getroot()
    idx = {}
    for e in root.iter():
        t = strip(e.tag)
        i = txt(e, 'Id')
        if i and t in ('ExternalComponent', 'LocalColumn', 'Submatrix',
                       'MeasurementQuantity', 'Unit'):
            idx.setdefault(t, {})[i.strip()] = e

    units = {u: txt(e, 'Name') for u, e in idx.get('Unit', {}).items()}
    subrows = {s: int(txt(e, 'number_of_rows')) for s, e in idx.get('Submatrix', {}).items()}

    channels = []
    for lc in idx.get('LocalColumn', {}).values():
        rep = txt(lc, 'sequence_representation')
        mqid = txt(lc, 'MeasurementQuantityId')
        mq = idx.get('MeasurementQuantity', {}).get(mqid.strip()) if mqid else None
        unit = units.get(txt(mq, 'UnitId')) if mq is not None else None
        gp = (txt(lc, 'generation_parameters') or '').split()
        off, scale = (num(gp[0]), num(gp[1])) if len(gp) >= 2 else (0.0, 1.0)
        ch = {
            'id': txt(lc, 'Id'), 'name': txt(lc, 'Name'),
            'axistype': txt(lc, 'axistype'), 'representation': rep,
            'submatrix': txt(lc, 'SubmatrixId'),
            'rows': subrows.get(txt(lc, 'SubmatrixId')),
            'unit': unit, 'offset': off, 'scale': scale,
            'min': num(txt(mq, 'Min')) if mq is not None else None,
            'max': num(txt(mq, 'Max')) if mq is not None else None,
            'components': [],
        }
        ecs = (txt(lc, 'ExternalComponentId') or '').split()
        for eid in ecs:
            e = idx['ExternalComponent'][eid]
            ch['components'].append({
                'id': eid, 'name': txt(e, 'Name'),
                'start': int(txt(e, 'start_offset')),
                'block': int(txt(e, 'block_size')),
                'vpb': int(txt(e, 'valuesperblock')),
                'voff': int(txt(e, 'value_offset')),
                'length': int(txt(e, 'component_length')),
                'ordinal': int(txt(e, 'ordinal_number')),
                'value_type': txt(e, 'value_type'),
                'bits': int(txt(e, 'ao_bit_count')) if txt(e, 'ao_bit_count') else None,
                'bitoff': int(txt(e, 'ao_bit_offset') or 0),
            })
        ch['components'].sort(key=lambda c: c['ordinal'])
        channels.append(ch)
    return channels

# ---------- 2. 解码二进制 ----------
def decode_component(fh, c):
    nblk = math.ceil(c['length'] / c['vpb'])
    parts = []
    vt = c['value_type']
    for k in range(nblk):
        n = min(c['vpb'], c['length'] - k * c['vpb'])
        pos = c['start'] + k * c['block'] + c['voff']
        fh.seek(pos)
        if vt == 'ieeefloat8':
            buf = fh.read(n * 8)
            parts.append(np.frombuffer(buf, dtype='<f8'))
        elif vt == 'dt_bit_int':
            bits = c['bits'] or 24
            nbytes = bits // 8
            buf = fh.read(n * nbytes)
            v = np.frombuffer(buf, dtype=np.uint8).reshape(-1, nbytes).astype(np.int64)
            x = np.zeros(len(v), dtype=np.int64)
            for b in range(nbytes):
                x |= v[:, b].astype(np.int64) << (8 * b)   # 小端 4321
            sign = 1 << (bits - 1)
            x = np.where(x >= sign, x - (1 << bits), x)
            parts.append(x)
        else:
            raise ValueError('未知 value_type: %s' % vt)
    return np.concatenate(parts)

def read_channel(fh, ch):
    if ch['representation'] == 'implicit_linear':
        gp = ch['components']  # implicit 无 components, scale/off 已解析
        return None  # 时间轴由外部按 start + k*step 生成
    if not ch['components']:
        return None
    raw = np.concatenate([decode_component(fh, c) for c in ch['components']])
    phys = raw.astype(np.float64) * ch['scale'] + ch['offset']
    return phys

def read_all(atfx_path, ldsf_path):
    channels = parse_atfx(atfx_path)
    result = []
    with open(ldsf_path, 'rb') as fh:
        for ch in channels:
            data = read_channel(fh, ch)
            rec = dict(ch)
            rec['data'] = data
            result.append(rec)
    return result

if __name__ == '__main__':
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(1)
    atfx, ldsf = sys.argv[1], sys.argv[2]
    outdir = sys.argv[3] if len(sys.argv) > 3 else os.path.dirname(os.path.abspath(ldsf))
    os.makedirs(outdir, exist_ok=True)
    chans = read_all(atfx, ldsf)
    print('成功解析 %d 个通道' % len(chans))
    print('%-4s %-30s %-8s %-10s %8s %12s %12s' % ('Id','Name','Unit','Rep','N','Min','Max'))
    for ch in chans:
        if ch['data'] is None:
            print('%-4s %-30s %-8s %-10s %8s %12s %12s' % (
                ch['id'], ch['name'][:30], str(ch['unit']), ch['representation'], '-', '-', '-'))
            continue
        d = ch['data']
        flag = ''
        if ch['min'] is not None and ch['max'] is not None and ch['min'] < ch['max']:
            tol = (ch['max']-ch['min'])*0.05
            if d.min() < ch['min']-tol or d.max() > ch['max']+tol:
                flag = '  <== 超出ATFX声明范围!'
        print('%-4s %-30s %-8s %-10s %8d %12.4g %12.4g%s' % (
            ch['id'], ch['name'][:30], str(ch['unit']), ch['representation'],
            len(d), d.min(), d.max(), flag))
    np.savez_compressed(os.path.join(outdir, 'decoded_channels.npz'),
        **{'ch_'+c['id']: c['data'] for c in chans if c['data'] is not None})
    meta = [{k: v for k, v in c.items() if k != 'data'} for c in chans]
    with open(os.path.join(outdir, 'channel_metadata.json'), 'w', encoding='utf-8') as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    print('\n已保存: decoded_channels.npz, channel_metadata.json ->', outdir)
