"""Unknown form values never authorize clearing or an approval dispatch."""
import unittest
from web_operation_agent.goal.index import ApplicationIndex, IndexEntity, IndexField

INDEX = ApplicationIndex(entities=(IndexEntity('people', 'People', fields=(
    IndexField('email', 'Email', 'text', aliases=('邮箱',)),
    IndexField('phone', 'Phone', 'text', aliases=('电话',)),
    IndexField('secondary', 'Secondary Email', 'text', aliases=('备用邮箱',)))),), pages=(), source_digest='synthetic')

class Values(unittest.TestCase):

    def test_scope_offers_only_requested_record_subpages(self):
        from web_operation_agent.goal.narrow import summaries
        from dataclasses import replace
        index=replace(INDEX,entities=(replace(INDEX.entities[0],sections=("Terms", "Contacts", "合同")),))
        self.assertIn("record subpages: 合同", summaries(index,"打开Ada的合同页",()))
        self.assertNotIn("record subpages:", summaries(index,"Ada的Email是什么",()))
        self.assertIn("record subpages: Terms", summaries(index,"Open Ada’s Terms page",()))

if __name__=='__main__':unittest.main()
