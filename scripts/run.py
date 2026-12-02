"""富途税表 → 境外所得申报底稿。

用法: python -I scripts/run.py --data <税表目录> --out <输出目录> [--adjust adjustments.json]
退出码: 0=全部“必须”级核对通过; 1=有“必须”级核对不通过(底稿仍会生成, 需人工排查); 2=输入/识别错误(未生成底稿)
"""
import argparse, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pandas as pd
import futu_io, engine, report

SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def md_table(df):
    cols = list(df.columns)
    fmt = lambda v: f'{v:,.2f}' if isinstance(v, float) else str(v)
    lines = ['| ' + ' | '.join(map(str, cols)) + ' |', '|' + '---|' * len(cols)]
    lines += ['| ' + ' | '.join(fmt(v) for v in row) + ' |' for row in df.itertuples(index=False)]
    return '\n'.join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--data', required=True, help='富途税表所在目录（含从开户年起每年的年度账单）')
    ap.add_argument('--out', required=True, help='输出目录')
    ap.add_argument('--adjust', help='推算调整文件，默认 <data>/adjustments.json（不存在则无调整）')
    ap.add_argument('--policy', default=os.path.join(SKILL_DIR, 'config', 'policy.json'))
    ap.add_argument('--fx', default=os.path.join(SKILL_DIR, 'config', 'fx_rates.json'))
    a = ap.parse_args()

    os.makedirs(a.out, exist_ok=True)
    io = futu_io
    io.cache = os.path.join(a.out, '.cache')
    fx = json.load(open(a.fx, encoding='utf-8'))
    policy = {k: v for k, v in json.load(open(a.policy, encoding='utf-8')).items() if not k.startswith('_')}
    user_pol = os.path.join(a.data, 'policy.json')      # 个人口径覆盖（放在税表目录，不进仓库）
    if os.path.exists(user_pol):
        policy.update({k: v for k, v in json.load(open(user_pol, encoding='utf-8')).items() if not k.startswith('_')})
    adj_path = a.adjust or os.path.join(a.data, 'adjustments.json')
    adjustments = json.load(open(adj_path, encoding='utf-8'))['adjustments'] if os.path.exists(adj_path) else []

    try:
        files = io.discover(a.data)
        stmts = {y: io.read_xlsx(p, io.cache) for y, p in sorted(files['annual'].items())}
        eng = engine.run(stmts)
        rp = report.Report(eng, stmts, files, fx, policy, adjustments, io).run()
    except (io.InputError, engine.EngineError, ValueError) as ex:
        print(f'[输入/识别错误] {ex}', file=sys.stderr)
        sys.exit(2)

    y0, y1 = eng['years'][0], eng['years'][-1]
    CK, hard_fail = rp.CK, rp.CK[(rp.CK.级别 == '必须') & (rp.CK.结果 != '通过')]
    ref_fail = rp.CK[(rp.CK.级别 == '参考') & (rp.CK.结果 != '通过')]
    fp = rp.fingerprint()
    fx_lines = rp.fx_statement()
    def pol_desc(k, v):
        if k == '境外预扣税':
            return f'- 境外预扣税: {"按净额计税(被预扣部分未到手不计所得, 也不抵免)" if v == "净额" else "股息按税前计税, 预扣税在限额内抵免"}'
        if k == '基金代码覆盖':
            return f'- 基金代码覆盖: ' + ('，'.join(f'{c}→{p}' for c, p in v.items()) or '无')
        return f'- {k}: 计入“{v}”' if v != '不计' else f'- {k}: 不计入两部分'
    pol_lines = [pol_desc(k, v) for k, v in policy.items() if k != 'tax_rate'] + \
                [f'- 个人口径覆盖文件: {user_pol if os.path.exists(user_pol) else "无"}']
    adj_df = pd.DataFrame(rp.adj_amt) if rp.adj_amt else pd.DataFrame(columns=['type', 'cash_year', 'income_year', 'currency', 'value', 'note'])

    note_t1 = ['表1 境外财产转让所得（单位：美元，税率按 policy）',
               '股票及ETF/期权/期货：移动加权平均成本，买卖佣金及交易费用已含在成交净额内；期权到期按0价平仓，被行权/指派时权利金计入期权，正股按行权价另计。',
               '附加项按 policy 计入：' + '、'.join(rp.p1x) + '。年度按券商年度账单（美东交易日）归属。']
    note_t2 = ['表2 境外利息、股息、红利所得（单位：美元）',
               '税前合计=股息+票息+借券利息(+policy 附加项)；境外已扣税为美国股息预扣(含退税冲回)；“减:买债垫付应计利息”来自 adjustments 推算，在收到首期票息的年度抵减。']
    sheets = [
        ('说明', pd.DataFrame({'内容': [f'数据范围 {y0}-{y1}，数据指纹 {fp}', '—— 归类口径(policy) ——'] + pol_lines +
                                         ['—— 汇率说明 ——'] + fx_lines +
                                         ['—— 核对 ——', f'必须级 {int((CK.级别 == "必须").sum())} 项，不通过 {len(hard_fail)} 项；参考级 {int((CK.级别 == "参考").sum())} 项，不通过 {len(ref_fail)} 项']}), []),
        ('表1_财产转让所得', rp.T1, note_t1),
        ('表2_利息股息红利所得', rp.T2, note_t2),
        ('税额测算', rp.TAX, ['两部分分别按税率计算；某年某部分合计为负则该部分不交税，亏损不跨年、不跨部分抵减；境外已扣税以股息项中国应纳税额为限抵免。仅为测算。']),
        ('核对', CK, ['必须级不通过=底稿有问题需排查；参考级=外部资料比对/提示']),
        ('未列入项目', rp.OTH, ['不在两部分中、但构成账户盈亏的项目']),
        ('条目覆盖', rp.INV, ['每个工作表每类记录的笔数、金额、处理方式和去向（一=财产转让所得，二=利息股息红利所得）']),
        ('股息与预扣对照', rp.DW, ['按日期+代码逐笔匹配股息与美国预扣税']),
        ('推算调整', adj_df, [f'来源: {adj_path if adjustments else "无"}']),
        ('汇率', pd.DataFrame([dict(年份=int(k), **v) for k, v in fx.items() if not k.startswith('_') and int(k) in eng['years']]), []),
        ('按标的已实现盈亏', pd.DataFrame([dict(年份=y, 类别=c, 币种=cc, 标的=s, 已实现盈亏=round(v, 2))
                                         for (y, c, cc, s), v in sorted(eng['realized_sym'].items(), key=str) if abs(v) > 0.004]), ['原币']),
        ('资金流水分类', rp.CI, ['账单“资金进出”逐笔分类']),
    ]
    xlsx = os.path.join(a.out, f'富途境外所得申报底稿_{y0}-{y1}.xlsx')
    with pd.ExcelWriter(xlsx, engine='openpyxl') as w:
        for name, df, notes in sheets:
            df.to_excel(w, sheet_name=name, index=False, startrow=len(notes) + (1 if notes else 0))
            ws = w.sheets[name]
            for i, n in enumerate(notes):
                ws.cell(row=i + 1, column=1, value=n)
            for col in ws.iter_cols(min_row=len(notes) + 1):
                ws.column_dimensions[col[0].column_letter].width = max(10, min(60, max(len(str(c.value or '')) for c in col) * 1.5))
                for c in col:
                    if isinstance(c.value, float): c.number_format = '#,##0.00'

    md = [f'# 富途境外所得申报底稿 {y0}-{y1}', '', f'数据指纹：`{fp}`（同一输入重跑应完全相同）', '',
          '## 归类口径', *pol_lines, f'- 税率: {policy["tax_rate"]:.0%}', '', '## 汇率说明', *[f'- {l}' for l in fx_lines], '',
          '## 表1 境外财产转让所得（美元）', md_table(rp.T1[['年份'] + [c for c in rp.T1.columns if c in ('股票及ETF', '期权', '期货', *rp.p1x, '合计', '合计_笔数', '合计_成交金额')]]), '',
          '## 表2 境外利息、股息、红利所得（美元）', md_table(rp.T2[[c for c in rp.T2.columns if '笔数' not in c]]), '',
          '## 税额测算（美元）', md_table(rp.TAX[['年份', '一_所得', '一_应纳税', '二_合计所得', '二_应纳税', '二_减:境外已扣税抵免', '二_抵免后应补税', '全年应补税(抵免后)']]), '',
          '## 未列入项目', md_table(rp.OTH), '',
          f'## 核对：必须级 {int((CK.级别 == "必须").sum())} 项不通过 {len(hard_fail)}；参考级 {int((CK.级别 == "参考").sum())} 项不通过 {len(ref_fail)}']
    if len(hard_fail): md += ['', '### 必须级不通过', md_table(hard_fail)]
    if len(ref_fail): md += ['', '### 参考级不通过', md_table(ref_fail)]
    open(os.path.join(a.out, 'summary.md'), 'w', encoding='utf-8').write('\n'.join(md) + '\n')

    print(f'输出: {xlsx}\n      {os.path.join(a.out, "summary.md")}')
    print(f'核对: 必须级不通过 {len(hard_fail)} 项, 参考级不通过 {len(ref_fail)} 项')
    print(f'数据指纹: {fp}')
    sys.exit(1 if len(hard_fail) else 0)


if __name__ == '__main__':
    main()
