# -*- coding: utf-8 -*-
"""韩译中的保守后处理：只修「确定是模型口癖」的错误，不改语义。

NLLB-600M 的 ko→zh 质量一般，但有些错误是稳定的、可识别的：
  · 同一句重复输出好几遍（beam search 没在 EOS 停住）；
  · 个别句子吐出私用区字符（PUA），整句变乱码；
  · 少数韩语敬称被固定译错（선배 → 船长、잠깐만 → 待点）。

这里只处理这三类。判断依据必须来自**原文**：原文没出现선배，就绝不会
把译文里的「船长」改成「前辈」——不然误伤正常台词比漏翻更糟。
要加自己的规则，在 models/ko_terms.txt 里每行写一条：
    韩语原文词=误译正则=>正确译法
"""
from __future__ import annotations

import os
import re
from typing import Dict, List, Tuple

BASE = os.path.dirname(os.path.abspath(__file__))
TERMS_FILE = os.path.join(BASE, "models", "ko_terms.txt")

# 原文词 -> [(译文误译正则, 正确译法)]
DEFAULT_FIXES: Dict[str, List[Tuple[str, str]]] = {
    # 선배 在漫画里是「前辈」，NLLB 常按「船长」的汉字词硬翻
    "선배": [(r"船长|舰长|艇长|上尉|学长|师兄", "前辈")],
    "잠깐만": [(r"待点|待一点|等一下点|一个小时|一小时", "等等")],
    "괜찮아요": [(r"没有问题[。.]?", "没关系")],
    "그만 좀": [(r"放弃", "住手")],
    "신경 쓰지 마세요": [(r"别担心|不要担心", "别放在心上")],
    # 「你是(个)骗子」整句换掉，不能只换词——否则会产出「你是个烦死了」这种病句
    "짜증나": [(r"你是(一个|个|一)?骗子|你就是(一个|个)?骗子|骗子", "烦死了")],
}

# 私用区 / CJK 兼容汉字：正常中文译文里不会出现，出现即视为乱码
_PUA_RE = re.compile(r"[\ue000-\uf8ff]")


def _load_fixes() -> Dict[str, List[Tuple[str, str]]]:
    fixes = {k: list(v) for k, v in DEFAULT_FIXES.items()}
    try:
        with open(TERMS_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=>" not in line or "=" not in line:
                    continue
                left, right = line.split("=>", 1)
                if "=" not in left:
                    continue
                src_term, bad = left.split("=", 1)
                src_term, bad, good = src_term.strip(), bad.strip(), right.strip()
                if src_term and bad and good:
                    fixes.setdefault(src_term, []).append((bad, good))
    except OSError:
        pass
    return fixes


_FIXES: Dict[str, List[Tuple[str, str]]] | None = None


def _fixes() -> Dict[str, List[Tuple[str, str]]]:
    global _FIXES
    if _FIXES is None:
        _FIXES = _load_fixes()
    return _FIXES


def dedupe_repeated(zh: str) -> str:
    """「嘿,你去哪儿? 嘿,你去哪儿? 嘿,你去哪儿?」-> 一句。"""
    if not zh:
        return zh
    # 整句重复（允许中间有空格/换行）
    parts = [p.strip() for p in re.split(r"[\n　 ]+", zh.strip()) if p.strip()]
    if len(parts) > 1 and len(set(parts)) == 1:
        return parts[0]
    # 半句粘连重复：前一半是后一半的前缀，且后一半不短于前一半
    n = len(zh)
    for k in range(2, n // 2 + 1):
        head = zh[:k]
        if zh[k:] and zh[k:].startswith(head) and len(zh[k:]) <= len(head) + 1:
            return head
    return zh


def strip_garbage(zh: str) -> str:
    """去掉私用区乱码；整句都是乱码就返回空串（由调用方决定是否放弃这句）。"""
    if not zh:
        return zh
    cleaned = _PUA_RE.sub("", zh)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ,，。.、;；")
    return cleaned


def fix_korean_translation(src: str, zh: str) -> str:
    """原文驱动的保守修正。输入为空时原样返回。"""
    if not zh:
        return zh
    out = dedupe_repeated(zh)
    out = strip_garbage(out)
    if not out:
        return ""
    for term, rules in _fixes().items():
        if term not in (src or ""):
            continue
        for bad, good in rules:
            try:
                out = re.sub(bad, good, out)
            except re.error:
                continue
    return out
