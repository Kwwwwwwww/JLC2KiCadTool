"""Independent GKO stroke-envelope gate using the already vendored Gerbonara.

Limited to dark circular-aperture lines/arcs in the source mil coordinate frame.
No registration is inferred, and no unknown Gerber object is silently dropped.
This proves centerline containment, not equality of exported stroke areas.
"""
from decimal import Decimal
from hashlib import sha256
import math
from pathlib import Path

from .epro_outline import parse_outline, covered, arc_geometry

MIL = Decimal('0.0254')


def reference_primitives(path):
    try:
        from gerbonara import GerberFile
    except ModuleNotFoundError as exc:
        if exc.name!='gerbonara':raise
        # Reuse the interpreter's existing offline vendor bundle. No dependency
        # installation, alternate parser or alternate KiCad runtime is involved.
        import sys
        bundled=Path(sys.executable).resolve().parent.parent/'vendor'
        if not (bundled/'gerbonara/__init__.py').is_file():raise
        sys.path.append(str(bundled))
        from gerbonara import GerberFile
    from gerbonara.utils import MM
    from gerbonara.graphic_primitives import Line, Arc
    result = []
    for obj in GerberFile.open(path).objects:
        for primitive in obj.to_primitives(unit=MM):
            if not isinstance(primitive, (Line, Arc)) or not primitive.polarity_dark:
                raise ValueError('unsupported GKO primitive/polarity: '+type(primitive).__name__)
            p = dict(source_id='gko:'+str(len(result)), index=0, kind='line',
                     start=tuple(Decimal(str(v))/MIL for v in (primitive.x1, primitive.y1)),
                     end=tuple(Decimal(str(v))/MIL for v in (primitive.x2, primitive.y2)),
                     width=Decimal(str(primitive.width))/MIL, angle=None)
            if p['width'] <= 0 or p['start'] == p['end']:
                raise ValueError('unsupported zero width/length or full-circle GKO')
            if isinstance(primitive, Arc):
                a = math.atan2(primitive.y1-primitive.cy, primitive.x1-primitive.cx)
                b = math.atan2(primitive.y2-primitive.cy, primitive.x2-primitive.cx)
                sweep = -((a-b) % math.tau) if primitive.clockwise else (b-a) % math.tau
                if not sweep or abs(sweep) >= math.tau:
                    raise ValueError('unsupported GKO full/degenerate arc')
                p.update(kind='arc', angle=Decimal(str(math.degrees(sweep))))
                # Gerber endpoint rounding may give unequal radii. Bound the
                # reconstructed circular curve's displacement by center/radius
                # and angular-direction perturbations; shrink, never grow, the
                # reference band by this conservative numerical uncertainty.
                center, radius, _, _ = arc_geometry(p)
                actual_center = (primitive.cx/.0254, primitive.cy/.0254)
                r1 = math.dist(p['start'], actual_center)
                r2 = math.dist(p['end'], actual_center)
                uncertainty = 2*math.dist(center, actual_center)+2*abs(radius-r1)+abs(r1-r2)
                p['width'] -= Decimal(str(2*uncertainty))
                p['reconstruction_bound_mm'] = uncertainty*.0254
            if p['width'] <= 0:
                raise ValueError('GKO stroke narrower than reconstruction uncertainty')
            result.append(p)
    if not result:
        raise ValueError('empty GKO reference')
    return result


def verify_outline_reference(original_rows, planned_rows, gerber_path):
    path = Path(gerber_path)
    report = dict(status='blocked', reference=str(path),
                  coordinate_transform='source mil * 0.0254 = GKO mm; no inferred translation',
                  evidence_status='UNVERIFIED', checks=[])
    try:
        report['reference_sha256'] = sha256(path.read_bytes()).hexdigest()
        source, planned = parse_outline(original_rows), parse_outline(planned_rows)
        reference = reference_primitives(path)
        if not source or not planned:
            raise ValueError('empty source/planned outline')
        # Bidirectional source/reference checks reject a wrong origin/reference.
        for label, pieces, owners in [('source_in_gko', source, reference),
                                      ('gko_in_source', reference, source),
                                      ('planned_in_source', planned, source),
                                      ('planned_in_gko', planned, reference)]:
            for p in pieces:
                report['checks'].append(dict(check=label, source_id=p['source_id'],
                    index=p['index'], contained=covered(p, owners)))
        report.update(source_primitives=len(source), planned_primitives=len(planned),
                      gko_primitives=len(reference),
                      max_arc_reconstruction_bound_mm=max((p.get('reconstruction_bound_mm',0) for p in reference),default=0))
        report['status'] = 'success' if all(c['contained'] for c in report['checks']) else 'blocked'
        if report['status'] == 'success':
            report['evidence_status'] = 'SOURCE_SEMANTICS_VERIFIED'
        if report['status'] != 'success':
            report['reason'] = 'centerline outside verified source/GKO stroke envelope'
    except (ValueError, OSError, ImportError) as exc:
        report['reason'] = str(exc)
    return report
