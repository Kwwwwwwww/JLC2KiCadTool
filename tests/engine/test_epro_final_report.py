import unittest
from jlc2kicad_tool.verify.epro_final_report import goal_counts

class FinalReportTests(unittest.TestCase):
    def test_each_error_counted_once_without_removing_raw_multiplicity(self):
        error={'severity':'error'}
        rows=[dict(violation=error,classification='SOURCE_MFG_CONFIRMED',additional_classifications=['KICAD_ONLY'])]*3
        rows += [dict(violation=error,classification='RULE_ALIGNED'),dict(violation={'severity':'warning'},classification='UNRESOLVED')]
        r=goal_counts(rows)
        self.assertEqual(r['raw_errors'],4);self.assertEqual(r['excluded_by_user_goal_policy'],3);self.assertEqual(r['remaining_errors'],1)
