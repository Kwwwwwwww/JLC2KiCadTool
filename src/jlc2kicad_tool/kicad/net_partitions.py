# 通过同网的引脚集合对照源端和目标端的电气连通。
"""Shared pin-partition comparison, moved unchanged from pads_backend."""
# 为每个引脚记录所属网络的完整引脚集合。
def _partition(groups: list[dict]) -> dict[tuple, frozenset]:
    result: dict[tuple, frozenset] = {}
    for group in groups:
        members = frozenset((str(pin[0]).strip(), str(pin[1]).strip()) for pin in group['pins'])
        for pin in members:
            result[pin] = members
    return result


# 精确模式报告多连和少连，子集模式检查源端明确给出的连接是否都保留。
def compare_net_partitions(source_nets: list[dict], imported_nets: list[dict],
                           *, mode: str = 'exact') -> list[dict]:
    """Compare connected-pin partitions; PADS and KiCad net labels may legitimately differ.

    'exact' suits a source *NET* netlist, which states full membership. 'subset' suits
    membership recovered from *ROUTE*, which lists routed connections only: pins tied
    together by a copper pour never appear there, so the source group is a lower bound.
    A dropped connection still shows up, an extra imported member does not.
    """
    if mode not in ('exact', 'subset'):
        raise ValueError('Unknown net comparison mode')
    left, right = _partition(source_nets), _partition(imported_nets)
    differences = []
    for pin in sorted(set(left) | set(right)) if mode == 'exact' else sorted(left):
        source = left.get(pin, frozenset({pin}))
        imported = right.get(pin, frozenset({pin}))
        lost = sorted(source - imported)
        gained = sorted(imported - source)
        if lost or (gained and mode == 'exact'):
            differences.append({'pin': list(pin), 'source_only': lost, 'imported_only': gained})
    return differences


