# -*- coding: utf-8 -*-
"""临时验证脚本（验证后删除）：读取Excel导出表头与样例数据"""
import glob
import os
from openpyxl import load_workbook

f = sorted(glob.glob("output/*评论明细*.xlsx"), key=os.path.getmtime)[-1]
print("最新导出文件:", f)
wb = load_workbook(f, read_only=True)
ws = wb["评论明细"]
rows = ws.iter_rows(min_row=1, max_row=2, values_only=True)
header = next(rows)
print("表头(%d列):" % len(header))
for i, h in enumerate(header, 1):
    print(f"  {i}. {h}")
sample = next(rows)
print("\n首行数据(新列相关):")
for name, val in zip(header, sample):
    if name in ("文档名称", "PR分支", "PR创建时间", "PR关闭时间", "PR存活时间"):
        print(f"  {name} = {val!r}")
wb.close()
