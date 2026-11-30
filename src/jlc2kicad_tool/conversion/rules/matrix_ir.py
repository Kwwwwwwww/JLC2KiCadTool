"""Compile adjacent equal-valued SAFE relations before object-role adaptation.

Values stay on the row; this IR records object pairs and dynamic scope separately.
Only contiguous runs in each constraint's priority sequence are combined. Boolean
distributivity is sufficient even when object classes overlap: no different value
or unknown row is crossed. Other constraint kinds have independent winner lists.
"""
from collections import Counter, defaultdict
from copy import deepcopy
from itertools import groupby


def remember(row, *, pours, all_pours, qualifier, relation):
    i, j = row['cell']
    if row['constraint'] not in ('clearance', 'hole_clearance') or (i, j) == (7, 7):
        return
    row['matrix_ir'] = dict(schema=1, cell=[i, j], pours=list(pours), relation=relation,
                            guards=[qualifier] if qualifier else [],
                            expected_condition=row['condition'])


def guard(row, condition):
    """Keep the descriptor only across known AND scope operations."""
    ir = row.get('matrix_ir')
    current = row['condition']
    rendered = f'({current}) && ({condition})' if current else condition
    if ir and ir['expected_condition'] == current:
        ir = deepcopy(ir)
        row['matrix_ir'] = ir
        ir['guards'].append(condition)
        ir['expected_condition'] = rendered
    row['condition'] = rendered


def identity(row):
    ir = row.get('matrix_ir')
    if (not ir or ir.get('schema') != 1 or row.get('type') != 'SAFE'
            or row.get('condition') != ir['expected_condition']
            or row.get('cell') != ir['cell'] or row.get('gui_members')):
        return None
    # Conditions rewritten by geometry adapters are opaque barriers, even when
    # their source cell and minimum happen to coincide with an ordinary cell.
    return (row['source_rule'], row['source_line'], row['layer'], row.get('source_scope'),
            row['status'], tuple(sorted(row['bounds'].items())), ir['relation'],
            tuple(ir['pours']), tuple(ir['guards']))


def joined(terms, operator):
    terms = list(dict.fromkeys(terms))
    return terms[0] if len(terms) == 1 else '(' + operator.join(terms) + ')'


def lower(cells, pours, guards):
    from .epro2_map import rowscope
    partners = defaultdict(set)
    for i, j in cells:
        partners[i].add(j)
        partners[j].add(i)
    rectangles = defaultdict(list)
    for a, bs in sorted(partners.items()):
        rectangles[tuple(sorted(bs))].append(a)
    terms = []
    for bs, aa in rectangles.items():
        a = joined([rowscope(i, 'A', pours) for i in aa], ' || ')
        b = joined([rowscope(j, 'B', pours) for j in bs], ' || ')
        terms.append(f'({a} && {b})')
    result = joined(terms, ' || ')
    for scope in guards:
        result = f'({result}) && ({scope})'
    return result


def compile_matrices(plan, *, shadow=None):
    # Resolve equal, unguarded zone definitions first. Factoring each zone's
    # object pairs first would hide the relation from the existing zone union
    # pass and multiply its output. This pass has its own scope/priority proof;
    # combined zone rows are opaque barriers to the pair compiler below.
    from .epro2_gui_pours import combine_zone_definitions
    input_rules = len(plan.rules)
    plan.rules = combine_zone_definitions(plan.rules, {'pours': plan.pours}, shadow=shadow)
    zone_groups = [dict(name=r['name'], source_names=r['gui_members'],
                       condition=r['condition'], bounds=r['bounds'], layer=r['layer'])
                   for r in plan.rules if r.get('gui_members')]
    before = len(plan.rules)
    removed, replacements, groups = set(), {}, []
    rejected = Counter()
    for kind in ('clearance', 'hole_clearance'):
        sequence = ((i, r) for i, r in enumerate(plan.rules) if r['constraint'] == kind)
        for key, run in groupby(sequence, lambda entry: identity(entry[1])):
            if key is None:
                rejected['opaque_or_modified_condition'] += sum(1 for _ in run)
                continue
            run = list(run)
            if len(run) < 2:
                continue
            index, first = run[0]
            # The descriptor describes one source cell. Only the compiled row's
            # surviving metadata needs a private copy for later adapters.
            merged = deepcopy({field: value for field, value in first.items() if field != 'matrix_ir'})
            ir = first['matrix_ir']
            cells = [r['cell'] for _, r in run]
            merged['condition'] = lower(cells, ir['pours'], ir['guards'])
            members = [r['name'] for _, r in run]
            merged['gui_members'] = members
            merged['compiled_matrix'] = dict(cells=cells, source_names=members,
                priority_indices=[i for i, _ in run], scope_guards=ir['guards'],
                proof='adjacent equal bounds; OR of symmetric pairs, factored by Boolean distributivity')
            if shadow is not None:
                shadow.merge_rows(merged, [row for _, row in run])
            replacements[index] = merged
            removed.update(i for i, _ in run[1:])
            for _, row in run:
                row['compiled_matrix_target'] = first['name']
                row['condition_stage'] = 'source relation before structural compilation and object adaptation'
            groups.append(dict(name=first['name'], constraint=kind, **merged['compiled_matrix'],
                before_chars=sum(len(r['condition']) for _, r in run), after_chars=len(merged['condition'])))
    plan.rules = [replacements.get(i, r) for i, r in enumerate(plan.rules) if i not in removed]
    return dict(schema=1, input_rules=input_rules, zone_definition_removed=input_rules-before, zone_groups=zone_groups,
                before_rules=before, after_rules=len(plan.rules), removed_rules=len(removed),
                groups=groups, retained=dict(rejected), dynamic_scope_preserved=True,
                priority_policy='contiguous equal-bound runs per native constraint; opaque rows are barriers')
