"""A page filter draft names exactly one kind of applied-read attestation."""
import unittest

from web_operation_agent.goal.page_filters import PageFilterDraft, PageFilterField


class PageFilterContractTests(unittest.TestCase):
    def test_a_draft_names_exactly_one_kind_of_attestation(self):
        field=(PageFilterField('Name','Ada'),)
        for parameters,read_fields in (((),()),((('name','Ada'),),(('name',('a'*64,)),)),
                                       ((),(('name',('not-a-digest',)),)),((),(('name',()),))):
            with self.assertRaises(ValueError):
                PageFilterDraft('/contacts','form:search','instance-1',field,'Search','/contacts/query',
                                parameters,read_fields)
        with self.assertRaises(ValueError):
            PageFilterField('Name','Ada',ordinal=5)


if __name__ == "__main__":
    unittest.main()
