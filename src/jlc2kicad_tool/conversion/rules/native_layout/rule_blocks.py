"""Work only on rule blocks and statements produced by the EPRO2 writer."""
from collections import defaultdict
from dataclasses import dataclass
from itertools import groupby
import re


@dataclass
class Block:
    name: str
    text: str

    @property
    def kinds(self):
        return tuple(re.findall(r"^  \(constraint ([\w_]+)", self.text, re.M))

    def string(self, key):
        match = re.search(r'^  \(' + key + r' "([^"\\]*)"\)$', self.text, re.M)
        return match.group(1) if match else None


def parse(text):
    pieces = re.split(r'(?=^\(rule ")', text, flags=re.M)
    blocks = []
    for body in pieces[1:]:
        name = re.match(r'^\(rule "([^"\\]+)"\s*$', body.splitlines()[0])
        if not name:
            raise ValueError("unexpected rule header in generated file")
        blocks.append(Block(name[1], body))
    if len({b.name for b in blocks}) != len(blocks):
        raise ValueError("duplicate generated rule titles")
    return pieces[0], blocks


def source_rows(coverage):
    by_name = defaultdict(list)
    aliases = coverage["graphical_editor"]["rule_names"]
    for rec in coverage["rules"]:
        for row in rec["fields"]:
            if row.get("constraint") and row["name"] in aliases:
                by_name[aliases[row["name"]]].append(row)
    for row in coverage.get('footprint_regions', {}).get('rules', []):
        if row.get('constraint') and row['name'] in aliases:
            by_name[aliases[row['name']]].append(row)
    return by_name


def joined(terms, op):
    terms = list(dict.fromkeys(terms))
    return terms[0] if len(terms)==1 else "(" + op.join("("+t+")" for t in terms) + ")"


def split_outer(expr, operator):
    if not (expr.startswith("(") and expr.endswith(")")):
        raise ValueError(expr)
    depth = 0
    quote = False
    inner = expr[1:-1]
    for i, ch in enumerate(inner):
        if ch == "'":
            quote = not quote
        if quote:
            continue
        depth += (ch=="(") - (ch==")")
        if depth == 0 and inner.startswith(operator, i):
            return inner[:i], inner[i+len(operator):]
    raise ValueError(expr)


def matrix_union(conditions):
    partners = defaultdict(set)
    for expr in conditions:
        for term in split_outer(expr, " || "):
            a,b = split_outer(term, " && ")
            if "B." in a:
                a,b = b,a
            if "A." not in a or "B." in a or "B." not in b or "A." in b:
                raise ValueError(expr)
            partners[a].add(b)
    left = defaultdict(list)
    for a, bs in partners.items():
        left[tuple(sorted(bs))].append(a)
    return joined([joined([joined(v, " || "),joined(k, " || ")]," && ")
                   for k,v in left.items()], " || ")


def compact_matrix(blocks, coverage):
    rows = source_rows(coverage)
    aliases = {}
    removed = set()
    kinds = ("clearance","edge_clearance","hole_clearance")
    for kind in kinds:
        candidates = [b for b in blocks if kind in b.kinds]
        def identity(b):
            r = rows[b.name]
            if b.kinds!=(kind,) or not r or any(f["type"]!="SAFE" for f in r) or not b.string("condition"):
                return b.name
            keys = {(v["source_rule"],v["source_line"],v["layer"],tuple(sorted(v["bounds"].items()))) for v in r}
            return (next(iter(keys)),tuple(sorted({v.get("source_scope") or "" for v in r}))) if len(keys)==1 else b.name
        for key, it in groupby(candidates, identity):
            group = list(it)
            if len(group)<2 or isinstance(key,str):
                continue
            expr = [b.string("condition") for b in group]
            try:
                union = matrix_union(expr)
            except ValueError:
                continue
            first = group[0]
            first.text = first.text.replace(f'(condition "{expr[0]}")', f'(condition "{union}")',1)
            for peer in group[1:]:
                removed.add(peer.name)
                aliases[peer.name] = first.name
    return [b for b in blocks if b.name not in removed], aliases


def remap(coverage, changes):
    gui = coverage["graphical_editor"]
    gui["rule_names"] = {key:changes.get(name,name) for key,name in gui["rule_names"].items()
                         if changes.get(name,name) is not None}
