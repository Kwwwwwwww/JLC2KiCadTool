"""Parse actual stock KiCad trace timings; absent evidence stays unavailable."""
import re

PROVIDER=re.compile(r"\(KICAD_DRC_PROFILE\) DRC provider '([^']+)' took ([0-9]+(?:\.[0-9]+)?) ms")
TOTAL=re.compile(r'\(KICAD_DRC_PROFILE\) DRC took ([0-9]+(?:\.[0-9]+)?) ms')


def profile_environment(environment):
    result=dict(environment);result['KICAD_ENABLE_WXTRACE']='1'
    masks=[v for v in result.get('WXTRACE','').split(',') if v]
    if 'KICAD_DRC_PROFILE' not in masks:masks.append('KICAD_DRC_PROFILE')
    result['WXTRACE']=','.join(masks)
    return result


def parse_timing(stderr):
    stages=[dict(provider=m.group(1),wall_seconds=float(m.group(2))/1000) for m in PROVIDER.finditer(stderr)]
    totals=[float(m.group(1))/1000 for m in TOTAL.finditer(stderr)]
    if not stages or len(totals)!=1 or len({r['provider'] for r in stages})!=len(stages):
        return dict(status='unavailable',reason='missing or ambiguous native DRC trace',providers=stages)
    outside=totals[0]-sum(r['wall_seconds'] for r in stages)
    if outside<-.001:return dict(status='unavailable',reason='inconsistent native trace totals',providers=stages)
    return dict(status='available',source='stock KiCad KICAD_DRC_PROFILE trace',providers=stages,
                engine_wall_seconds=totals[0],engine_outside_providers_seconds=max(0,outside),
                scope='engine wall times; exclude file load, rule initialization, optional refill and final serialization')
