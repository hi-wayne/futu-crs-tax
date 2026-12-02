"""发现并读取富途税表文件（年度账单 xlsx / 利息股息及其他收入汇总 xlsx / CRS 自动交换资料 pdf）。

读取结果按文件内容 sha256 缓存，保证同一输入得到同一数据。
"""
import os, re, hashlib, pickle
import openpyxl, pandas as pd

PATTERNS = {
    'annual': re.compile(r'^(\d{4})_年度账单_.*\.xlsx$'),
    'income': re.compile(r'^(\d{4})_利息股息及其他收入汇总_.*\.xlsx$'),
    'crs': re.compile(r'^(\d{4})_自动交换财务账户资料_.*\.pdf$'),
}
NUM = {'数量/面值', '价格', '成交金额', '总费用', '变动金额', '数量', '金额', '市值', '应计利息', '乘数',
       '开仓成本', '未实现盈亏', '权利金市值', '持有数量'}


class InputError(Exception):
    pass


def discover(data_dir):
    found = {k: {} for k in PATTERNS}
    for name in sorted(os.listdir(data_dir)):
        for kind, pat in PATTERNS.items():
            m = pat.match(name)
            if m:
                y = int(m.group(1))
                if y in found[kind]:
                    raise InputError(f'{y} 年有多个{kind}文件: {found[kind][y]} / {name}')
                found[kind][y] = os.path.join(data_dir, name)
    if not found['annual']:
        raise InputError(f'{data_dir} 下没有找到 “YYYY_年度账单_*.xlsx”')
    years = sorted(found['annual'])
    missing = [y for y in range(years[0], years[-1] + 1) if y not in found['annual']]
    if missing:
        raise InputError(f'年度账单不连续，缺少 {missing}。成本需要从开户年起逐年连续重建。')
    return found


def _sha(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''):
            h.update(b)
    return h.hexdigest()


def read_xlsx(path, cache_dir):
    """返回 {sheet名: DataFrame}，首行为表头；数值列转为 float。"""
    os.makedirs(cache_dir, exist_ok=True)
    pk = os.path.join(cache_dir, _sha(path) + '.pkl')
    if os.path.exists(pk):
        with open(pk, 'rb') as f:
            return pickle.load(f)
    wb = openpyxl.load_workbook(path, data_only=True)
    out = {}
    for ws in wb.worksheets:
        rows = [r for r in ws.iter_rows(values_only=True) if any(c is not None for c in r)]
        if not rows:
            out[ws.title] = pd.DataFrame()
            continue
        df = pd.DataFrame(rows[1:], columns=rows[0])
        for c in df.columns:
            if c in NUM:
                df[c] = pd.to_numeric(df[c], errors='coerce')
        out[ws.title] = df
    with open(pk, 'wb') as f:
        pickle.dump(out, f)
    return out


def read_raw_rows(path, sheet):
    wb = openpyxl.load_workbook(path, data_only=True)
    return [r for r in wb[sheet].iter_rows(values_only=True)]
