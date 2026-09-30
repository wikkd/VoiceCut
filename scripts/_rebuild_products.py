# -*- coding: utf-8 -*-
p = "app/gptsovits.py"
s = open(p, encoding="utf-8").read()
add = '''

# ── 预处理产物清单（Mac 分流解包后的完整性校验；7-sv_cn 由调用方按版本附加） ──
_PREPROCESS_PRODUCTS = ["4-cnhubert", "5-wav32k", "6-name2semantic.tsv"]
'''
s = s.rstrip() + add
open(p, "w", encoding="utf-8").write(s)
print("products ok")
