import unittest
from cogs.stocks import allocated_basis, sparkline

class StockMathTests(unittest.TestCase):
    def test_partial_sale_preserves_total_basis(self):
        initial=100
        first=allocated_basis(initial,3,1)
        last=allocated_basis(initial-first,2,2)
        self.assertEqual(first,33)
        self.assertEqual(first+last,initial)

    def test_invalid_sales(self):
        for args in [(100,3,0),(100,3,4),(-1,3,1)]:
            with self.assertRaises(ValueError):
                allocated_basis(*args)

    def test_chart_represents_gaps(self):
        self.assertEqual(sparkline([20,None,40]),"▁·█")
        self.assertEqual(sparkline([10,10,None]),"▄▄·")
        self.assertEqual(sparkline([None,None]),"··")
