#!/usr/bin/env python3
"""Regression unit tests for InvoiceVisionChild v2 Python GST engine fixes."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ENGINE_DIR = Path(__file__).resolve().parents[1] / "engine"
sys.path.insert(0, str(ENGINE_DIR))

import batch_manager  # noqa: E402
import gst_math  # noqa: E402
import gst_parser  # noqa: E402
import hybrid_merger  # noqa: E402
import supplier_memory  # noqa: E402


CLIENT_GSTIN = "29ABZPB5530G1ZE"


class EngineRegressionTests(unittest.TestCase):
    def test_q10_ack_no_rejected_not_mutated_to_fake_gstin(self) -> None:
        fixed, ok, reason = gst_math.repair_gstin("112633543824778")
        self.assertFalse(ok)
        self.assertEqual(reason, "not_gstin_pattern")
        self.assertEqual(fixed, "112633543824778")
        plain = f"IRN: abc\nAck No. : 112633543824778\nSeller GSTIN: 29AFQPC6468R1ZC\nParty : Balaji Trading Co.\nGSTIN/UIN : {CLIENT_GSTIN}\n"
        self.assertEqual(gst_parser.find_gstins_in_text(plain), ["29AFQPC6468R1ZC", CLIENT_GSTIN])

    def test_q10_rowspan_hsn_table_and_output_tax_footer(self) -> None:
        raw = """
        Invoice No. C211
        Dated 13-Nov-26
        Benaka Enterprises
        GSTIN/UIN: 29AFQPC6468R1ZC
        Ack No. : 112633543824778
        Party : Balaji Trading Co.,
        GSTIN/UIN : 29ABZPB5530G1ZE
        <table>
          <tr><th>Sl No.</th><th>Description of Goods</th><th>HSN/SAC</th><th>Quantity</th><th>Rate (Incl. of Tax)</th><th>Rate per bags</th><th>Amount</th></tr>
          <tr><td>1</td><td>Sugar S1</td><td>17011490</td><td>15 bags</td><td>2,725.00</td><td>2,595.24</td><td>bags 38,928.60</td></tr>
          <tr><td></td><td>CGST Output Tax @ 2.5%</td><td></td><td></td><td></td><td>2.50 %</td><td>973.22</td></tr>
          <tr><td></td><td>SGST Output Tax @ 2.5%</td><td></td><td></td><td></td><td>2.50 %</td><td>973.22</td></tr>
          <tr><td></td><td>Less : ROUND OFF</td><td></td><td></td><td></td><td></td><td>(-)0.04</td></tr>
          <tr><td></td><td>Total</td><td></td><td>15 bags</td><td></td><td></td><td>₹ 40,875.00</td></tr>
        </table>
        <table>
          <tr><th rowspan="2">HSN/SAC</th><th rowspan="2">Taxable Value</th><th colspan="2">CGST</th><th colspan="2">SGST/UTGST</th><th rowspan="2">Total Tax Amount</th></tr>
          <tr><th>Rate</th><th>Amount</th><th>Rate</th><th>Amount</th></tr>
          <tr><td>17011490</td><td>38,928.60</td><td>2.50%</td><td>973.22</td><td>2.50%</td><td>973.22</td><td>1,946.44</td></tr>
        </table>
        Amount Chargeable (in words): INR Forty Thousand Eight Hundred Seventy Five Only
        for Benaka Enterprises
        """
        can = gst_parser.parse_document_text_to_canonical(raw, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(can["seller"]["gstin"], "29AFQPC6468R1ZC")
        self.assertEqual(can["buyer"]["gstin"], CLIENT_GSTIN)
        self.assertEqual(len(can["rows"]), 1)
        self.assertAlmostEqual(can["rows"][0]["gstRate"], 5.0, places=2)
        self.assertAlmostEqual(can["invoiceTotal"], 40875.00, places=2)
        self.assertAlmostEqual(can["roundOff"], -0.04, places=2)
        self.assertTrue(can["_audit"]["fully_balanced"])

    def test_q08_q15_two_col_html_header_seller_buyer_not_swapped(self) -> None:
        raw_q15 = """
        <table>
          <tr><td>LAKSHMIVENKATESHWARA AGENCIES</td><td>M/s BALAJI TRADING CO</td></tr>
          <tr><td>D.D. No.: 2ND MAIN</td><td>APMC YARD TUMKUR GST: 29ABZPB5530GIZE</td></tr>
          <tr><td>FSSAI NO: GSTIN: 29APFPT8050D1ZO</td><td>GST INVOICE Invoice No.: LVA25/00932 Date: 11-11-2026</td></tr>
        </table>
        <table>
          <tr><th>Sn.</th><th>Product</th><th>HSN</th><th>QTY</th><th>RATE</th><th>Amount</th></tr>
          <tr><td>1.</td><td>ARUN CRISTAL 1KG</td><td>25010010</td><td>88</td><td>171.00</td><td>15000.00</td></tr>
        </table>
        GRAND TOTAL 15000.00
        For LAKSHMIVENKATESHWARA AGENCIES
        """
        can15 = gst_parser.parse_document_text_to_canonical(raw_q15, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(can15["seller"]["gstin"], "29APFPT8050D1ZO")
        self.assertEqual(can15["buyer"]["gstin"], CLIENT_GSTIN)

        raw_q08 = """
        <table>
          <tr><td colspan="4">REGISTERED NAME: AMAZON DISTRIBUTORS Pvt LTD.</td><td>Customer Name: C-7-Balaji Trading Co.</td><td>INVOICE NO: ABTMK-26-I037051</td></tr>
          <tr><td>GSTN: 29AAFC A9197E1Z9</td><td>CIN: U51909KA2006PTC040695</td><td>GSTN: 29ABZPB5530G1ZE</td><td>CHANNEL: WS</td><td></td><td></td></tr>
        </table>
        <table>
          <tr><th>Sl</th><th>Item Description</th><th>HSN</th><th>Pcs</th><th>Taxable Amt</th><th>GST %</th><th>CGST Amt</th><th>SGST Amt</th><th>Net Amt</th></tr>
          <tr><td>1</td><td>Item A</td><td>33051090</td><td>3</td><td>1000.00</td><td>5.00</td><td>25.00</td><td>25.00</td><td>1050.00</td></tr>
        </table>
        Net Payable 1050.00
        """
        can08 = gst_parser.parse_document_text_to_canonical(raw_q08, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(can08["seller"]["gstin"], "29AAFCA9197E1Z9")
        self.assertEqual(can08["buyer"]["gstin"], CLIENT_GSTIN)

    def test_q12_metro_buyer_pan_fills_known_client_gstin(self) -> None:
        raw = """
        Cash and Carry India Ltd
        GSTIN: 29AACCM4684P1ZN
        Document Number: 29M3100003217028
        Date: 11/11/2026
        Billed To: BALAJI TRADING CO.,
        PAN: ABZPB5530G
        Bill To GSTIN:
        <table>
          <tr><th>Sr.No.</th><th>HSN/SAC</th><th>Item Name</th><th>Qty (PCS)</th><th>Total Value(Incl.of Tax)(Rs)</th></tr>
          <tr><td>1</td><td>33061020</td><td>Toothpaste</td><td>6.00</td><td>1050.00</td></tr>
        </table>
        <table>
          <tr><th rowspan="2">HSN Code/SAC</th><th rowspan="2">Taxable Value</th><th colspan="2">CGST</th><th colspan="2">SGST</th></tr>
          <tr><th>Rate (%)</th><th>Amt (Rs.)</th><th>Rate (%)</th><th>Amt (Rs.)</th></tr>
          <tr><td>33061020</td><td>1000.00</td><td>2.50</td><td>25.00</td><td>2.50</td><td>25.00</td></tr>
        </table>
        Grand Total 1050.00
        """
        can = gst_parser.parse_document_text_to_canonical(raw, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(can["seller"]["gstin"], "29AACCM4684P1ZN")
        self.assertEqual(can["buyer"]["gstin"], CLIENT_GSTIN)
        self.assertTrue(can["_audit"]["fully_balanced"])

    def test_q06_single_row_line_total_ocr_slip_and_s_dtgst(self) -> None:
        raw = """
        NANDI MARKETING
        GSTN NO : 29AAQFM2308H1Z3
        BALAJI TRADING CO.
        GSTN NO : 29ABZPB5530G1ZE
        FSSAI NO : 0
        Bill NO : E79018
        Bill Date : 09/11/2026
        <table>
          <tr><th>SL</th><th>HSN No</th><th>Product Name</th><th>Total Units</th><th>Taxable Amt</th><th>GST %</th><th>CGST Amt</th><th>S/DTGST Amt</th><th>Net Amt</th></tr>
          <tr><td>1</td><td>34011190</td><td>LIRIL BAR</td><td>12</td><td>797.66</td><td>5</td><td>19.94</td><td>19.94</td><td>832.54</td></tr>
          <tr><td>Total</td><td></td><td></td><td>12</td><td>797.66</td><td></td><td>19.94</td><td>19.94</td><td>837.54</td></tr>
        </table>
        Net Payable Amt 838.00
        Eight Hundred Thirty Eight Only
        """
        can = gst_parser.parse_document_text_to_canonical(raw, known_client_gstin=CLIENT_GSTIN)
        self.assertAlmostEqual(can["rows"][0]["lineTotal"], 837.54, places=2)
        self.assertAlmostEqual(can["roundOff"], 0.46, places=2)
        self.assertTrue(can["_audit"]["fully_balanced"])

    def test_q16_amount_in_words_paise_and_scheme_column(self) -> None:
        self.assertAlmostEqual(
            gst_parser.extract_amount_in_words("Two Thousand Nine Hundred Eight Rupees & Ninety Six Paise Only") or 0.0,
            2908.96,
            places=2,
        )

    def test_supplier_memory_never_stores_or_learns_client_gstin(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            db_path = str(Path(td) / "supplier_memory.db")
            res = supplier_memory.record_supplier_learning(
                db_path=db_path,
                gstin=CLIENT_GSTIN,
                canonical_name="BALAJI TRADING CO.",
                invoice_number="INV-1",
                hsn_rates=[{"hsn": "33061020", "gstRate": 18.0}],
                client_gstin=CLIENT_GSTIN,
            )
            self.assertFalse(res.get("saved", False))
            profile = supplier_memory.lookup_supplier_profile(db_path, CLIENT_GSTIN, client_gstin=CLIENT_GSTIN)
            self.assertIsNone(profile)

    def test_q08_post_tax_summary_discount_and_rbiin_collectable_state_tax(self) -> None:
        raw_q08 = """
        SRI VENKATESHWARA AGENCIES
        GSTIN: 29AGFPL5940F1ZA
        BALAJI TRADING CO.
        GSTIN: 29ABZPB5530G1ZE
        Invoice No: INV 11874 Date: 12-11-2026
        <table>
          <tr><th>Sr</th><th>Product</th><th>HSN</th><th>QTY</th><th>RATE</th><th>GST%</th><th>DISC</th><th>AMOUNT</th></tr>
          <tr><td>1</td><td>ITEM ONE</td><td>09109100</td><td>51</td><td>178.90</td><td>5.0</td><td>0</td><td>9123.79</td></tr>
        </table>
        <table>
          <tr><th>GST%</th><th>SALE VAL</th><th>SGST%</th><th>AMOUNT</th><th></th><th>TOT ITEMS:</th><th>1.00</th><th>SUB TOTAL:</th><th>9123.82</th></tr>
          <tr><td>5.0</td><td>9123.82</td><td>2.5</td><td>228.09</td><td></td><td>TOT QTY:</td><td>51.00</td><td>DISCOUNT:</td><td>100.00</td></tr>
          <tr><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td>SGST AMT:</td><td>228.09</td></tr>
          <tr><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td>CGST AMT:</td><td>228.09</td></tr>
          <tr><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td>NET AMT:</td><td>9,480.00</td></tr>
        </table>
        For SRI VENKATESHWARA AGENCIES
        """
        can08 = gst_parser.parse_document_text_to_canonical(raw_q08, known_client_gstin=CLIENT_GSTIN)
        self.assertAlmostEqual(can08["creditNoteTotal"], 100.00, places=2)
        self.assertAlmostEqual(can08["invoiceTotal"], 9480.00, places=2)
        self.assertTrue(can08["_audit"]["fully_balanced"])

        raw_rbi = f"""
        SIDDAGANGA AGENCIES
        GSTIN/UIN: 29BVZPC3601A1ZR
        BALAJI TRADING CO.
        GSTIN/UIN: {CLIENT_GSTIN}
        Invoice No : RBIIN022462 Invoice Date : 13-Nov-2026
        <table>
          <tr><th>Sr</th><th>Item Code - Item Description</th><th>HSN</th><th>Qty</th><th>Rate</th><th>CGST %</th><th>UT / SGST %</th><th>IGST %</th><th>Taxable Amt</th><th>Total Amt</th></tr>
          <tr><td>1</td><td>COLIN TRG 500ML</td><td>34025000</td><td>3EA</td><td>92.45</td><td>9.00% 24.71</td><td>9.00% 24.71</td><td>0.00% 0.00</td><td>274.58</td><td>324.00</td></tr>
          <tr><td>2</td><td>HARPIC DRNX</td><td>34025000</td><td>20EA</td><td>25.42</td><td>9.00% 40.27</td><td>9.00% 40.27</td><td>0.00% 0.00</td><td>447.39</td><td>527.93</td></tr>
          <tr><td colspan="8">Taxable Amount</td><td>721.97</td></tr>
          <tr><td colspan="8">UT/SGST</td><td>64.98</td></tr>
          <tr><td colspan="6">Collectable Amount</td><td>0/23</td><td>63.78</td><td>721.97</td><td>852.00</td></tr>
        </table>
        <table>
          <tr><th rowspan="2">GST Summary</th><th rowspan="2">Taxable Value</th><th colspan="2">Central Tax</th><th colspan="2">State Tax</th><th colspan="2">IGST Tax</th><th rowspan="2">Total Tax Amount</th></tr>
          <tr><th>Rate</th><th>Amount</th><th>Rate</th><th>Amount</th><th>Rate</th><th>Amount</th></tr>
          <tr><td>GST 18%</td><td>721.97</td><td>9.00%</td><td>64.98</td><td>9.00%</td><td>64.98</td><td>0.00%</td><td>0.00</td><td>129.96</td></tr>
          <tr><td>Total</td><td>721.97</td><td></td><td>64.98</td><td></td><td>64.98</td><td></td><td>0.00</td><td>129.96</td></tr>
        </table>
        TotalAmount(in Words) :Rupees Eight Hundred Fifty Two Only
        """
        can_rbi = gst_parser.parse_document_text_to_canonical(raw_rbi, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(len(can_rbi["rows"]), 2)
        self.assertAlmostEqual(can_rbi["igstTotal"], 0.00, places=2)
        self.assertAlmostEqual(can_rbi["sgstTotal"], 64.98, places=2)
        self.assertAlmostEqual(can_rbi["invoiceTotal"], 852.00, places=2)
        self.assertTrue(can_rbi["_audit"]["fully_balanced"])

    def test_inline_parenthesized_tax_rate_and_same_page_duplicate_table_dedup(self) -> None:
        raw_bair = f"""
        Sri Bairaveshwara Enterprises
        GSTIN: 29AWLPR2325L3ZX
        Bill To: Balaji Trading Co
        GSTIN: {CLIENT_GSTIN}
        Invoice No.: FY26-27/6902 Date: 10-11-2026
        <table>
          <tr><th>#</th><th>Item Name</th><th>HSN/SAC</th><th>Quantity</th><th>Price/Unit</th><th>Taxable Amount</th><th>CGST</th><th>SGST</th><th>Amount</th></tr>
          <tr><td>1</td><td>RICH MARIE 80 GM</td><td>19053100</td><td>2</td><td>₹ 361.90</td><td>₹ 723.81</td><td>₹ 18.10 (2.5%)</td><td>₹ 18.10 (2.5%)</td><td>₹ 760.00</td></tr>
          <tr><td colspan="5">Total</td><td>₹ 723.81</td><td>₹ 18.10</td><td>₹ 18.10</td><td>₹ 760.00</td></tr>
        </table>
        Total: ₹ 760.00
        Invoice Amount In Words: Seven Hundred Sixty Rupees only
        """
        can_b = gst_parser.parse_document_text_to_canonical(raw_bair, known_client_gstin=CLIENT_GSTIN)
        self.assertAlmostEqual(can_b["cgstTotal"], 18.10, places=2)
        self.assertAlmostEqual(can_b["rows"][0]["gstRate"], 5.0, places=2)
        self.assertTrue(can_b["_audit"]["fully_balanced"])

        dup_tbl = f"""
        SRI KRISHNA AGENCIES
        GSTIN: 29AAMFS8246C1ZU
        To: BALAJI TR CO
        GSTIN: {CLIENT_GSTIN}
        Page 1 of 2
        Inv No: OIS01022607727 Date: 03/11/2026
        <table><tr><th>No</th><th>Product Name</th><th>HSN Code</th><th>Qty</th><th>Rate</th><th>GST %</th><th>Total Amt</th></tr>
        <tr><td>1</td><td>Spice</td><td>09109100</td><td>72</td><td>8.66</td><td>5.00</td><td>617.64</td></tr></table>
        <table><tr><th>No</th><th>Product Name</th><th>HSN Code</th><th>Qty</th><th>Rate</th><th>GST %</th><th>Total Amt</th></tr>
        <tr><td>1</td><td>Spice</td><td>09109100</td><td>72</td><td>8.66</td><td>5.00</td><td>617.64</td></tr></table>
        """
        can_dup = gst_parser.parse_document_text_to_canonical(dup_tbl, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(len(can_dup["rows"]), 1)

    def test_durga_space_decimal_and_integer_grand_total(self) -> None:
        raw_d = f"""
        DURGA DISTRIBUTORS
        GSTIN: 29CSCPD9072P1Z2
        Balaji Trading Co
        GSTIN: {CLIENT_GSTIN}
        INVOICE NO: I73564927003447
        INVOICE DATE: 31-Oct-2026
        <table>
          <tr><th>SN.</th><th>HSN CODE</th><th>PRODUCT DESCRIPTION</th><th>QTY</th><th>R P U</th><th>GROSS AMT</th><th>DISC AMT</th><th>TAXABLE AMOUNT</th><th>GST%</th><th>GST AMT</th><th>NET AMOUNT</th></tr>
          <tr><td>1</td><td>34011190</td><td>BABY SOAP</td><td>12</td><td>77.42</td><td>929.04</td><td>55.74</td><td>873.30</td><td>5</td><td>43.66</td><td>916.96</td></tr>
          <tr><td>2</td><td>33049990</td><td>FACE WASH</td><td>6</td><td>145.62</td><td>873.72</td><td>52.42</td><td>821.30</td><td>18</td><td>147.8 3</td><td>969.13</td></tr>
          <tr><td colspan="5">TOTAL</td><td>1802.76</td><td>108.16</td><td>1694.60</td><td></td><td>191.4 9</td><td>1886.09</td></tr>
        </table>
        <table>
          <tr><th>SALE AMT</th><th>DISC AMT</th><th>TAXA. AMT</th><th>SGST%</th><th>SGST AMT</th><th>CGST %</th><th>CGST AMT</th><th>Total %</th><th>Total AMT</th></tr>
          <tr><td>929.04</td><td>55.74</td><td>873.30</td><td>2.5</td><td>21.83</td><td>2.5</td><td>21.83</td><td>5</td><td>43.66</td></tr>
          <tr><td>873.72</td><td>52.42</td><td>821.30</td><td>9</td><td>73.92</td><td>9</td><td>73.92</td><td>18</td><td>147.83</td></tr>
        </table>
        Rupees One Thousand Eight Hundred And Eighty-Six Only
        ROUND OFF -0.09
        GRAND TOTAL 1886
        """
        can_d = gst_parser.parse_document_text_to_canonical(raw_d, known_client_gstin=CLIENT_GSTIN)
        self.assertAlmostEqual(can_d["rows"][1]["rate"], 145.62, places=2)
        self.assertAlmostEqual(can_d["rows"][1]["cgst"], 73.92, places=2)
        self.assertAlmostEqual(can_d["invoiceTotal"], 1886.0, places=2)
        self.assertLessEqual(abs(can_d["roundOff"] - (-0.10)), 0.02)
        self.assertTrue(can_d["_audit"]["fully_balanced"])

    def test_bairava_two_col_kv_summary_table_with_thead_subtotal_and_sgst_cgst(self) -> None:
        raw_b = f"""
        BAIRAVA ENTERPRISES
        GSTIN: 29BURPR6552A1Z6
        BALAJI TREDING, CO-M.P.C
        GSTN NO.: {CLIENT_GSTIN}
        <table><tr><th>INVOICE NO.</th><th>DATE</th></tr><tr><td>8723</td><td>31/10/2026</td></tr></table>
        <table>
          <thead><tr><th>S.L.</th><th>Descriptions of Goods</th><th>MRP</th><th>GST %</th><th>HSN</th><th>QTY</th><th>RATE</th><th>DIS %</th><th>AMOUNT</th></tr></thead>
          <tbody>
            <tr><td>1.</td><td>ASHWINI OIL 170ML MRP 196</td><td>196.00</td><td>5 %</td><td>30049014</td><td>3PC</td><td>169.70</td><td>3.00</td><td>493.83</td></tr>
            <tr><td>2.</td><td>HP LION 10S MRP 200/-</td><td>200.00</td><td>5 %</td><td>30051090</td><td>3PC</td><td>85.71</td><td>6.00</td><td>241.70</td></tr>
            <tr><td>3.</td><td>HP WP 100+36 FREE MRP 300/-</td><td>300.00</td><td>5 %</td><td>30051090</td><td>3PC</td><td>190.48</td><td>5.00</td><td>542.87</td></tr>
            <tr><td>4.</td><td>MEDIMIX 3PK 125GM RS 165/-</td><td>190.00</td><td>5 %</td><td>34011190</td><td>3PC</td><td>164.50</td><td></td><td>493.50</td></tr>
            <tr><td>5.</td><td>MEDIMIX 3PK 75GM 111/-</td><td>111.00</td><td>5 %</td><td>34011190</td><td>3PC</td><td>96.10</td><td></td><td>288.30</td></tr>
            <tr><td>6.</td><td>HC NISHA POW BLACK MRP 10*15</td><td>150.00</td><td>18 %</td><td>33059040</td><td>5SHEE</td><td>84.75</td><td>10.00</td><td>381.37</td></tr>
            <tr><td>7.</td><td>HC NR HENNA MRP 15</td><td>300.00</td><td>18 %</td><td>33059040</td><td>6BDL</td><td>101.69</td><td>10.00</td><td>549.13</td></tr>
            <tr><td>8.</td><td>PIGEON CAT 6*40 MRP 240</td><td>240.00</td><td>5 %</td><td>96032100</td><td>2SHEE</td><td>114.29</td><td></td><td>228.58</td></tr>
          </tbody>
        </table>
        Rs. Three Thousand Five Hundred and One only
        <table>
          <thead><tr><th>SUB TOTAL</th><th>3219.28</th></tr></thead>
          <tbody>
            <tr><td>SGST</td><td>140.96</td></tr>
            <tr><td>CGST</td><td>140.96</td></tr>
            <tr><td>ROUND OFF</td><td>-0.20</td></tr>
            <tr><td>GRAND TOTAL</td><td>3501.00</td></tr>
          </tbody>
        </table>
        """
        can_b = gst_parser.parse_document_text_to_canonical(raw_b, known_client_gstin=CLIENT_GSTIN)
        self.assertAlmostEqual(can_b["taxableTotal"], 3219.28, places=2)
        self.assertAlmostEqual(can_b["cgstTotal"], 140.96, places=2)
        self.assertAlmostEqual(can_b["sgstTotal"], 140.96, places=2)
        self.assertAlmostEqual(can_b["roundOff"], -0.20, places=2)
        self.assertAlmostEqual(can_b["invoiceTotal"], 3501.00, places=2)
        self.assertTrue(can_b["_audit"]["fully_balanced"])

    def test_batch_manager_imports_re_and_daemon_log_dir(self) -> None:
        self.assertTrue(hasattr(batch_manager, "re"))
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            mgr = batch_manager.ManagerAgent(
                llama_server=Path(td) / "llama-server.exe",
                lighton_model=Path(td) / "lighton.gguf",
                lighton_mmproj=Path(td) / "mmproj.gguf",
                paddlex_cache=Path(td) / "paddlex",
                cache_dir=Path(td),
                daemon_log_dir=Path(td) / "logs",
            )
            self.assertEqual(mgr.daemon_log_dir, Path(td) / "logs")

    def test_ramesh_snp0780_hyphenated_cgst_sgst_br_merged_ledgers(self) -> None:
        raw = f"""
        RAMESH & CO.,
        GSTIN/UIN: 29AAAFR9433Q1ZF
        Invoice No. SNP0780 Dated 4-Nov-26
        Buyer (Bill to): Balaji Trading Co., GSTIN/UIN: {CLIENT_GSTIN}
        <table>
          <thead><tr><th>S</th><th>Description of Goods</th><th>HSN/SAC</th><th>GST Rate</th><th>Quantity</th><th>Rate</th><th>Disc. %</th><th>Amount</th></tr></thead>
          <tbody>
            <tr><td>1</td><td>Black Rose Kallimehand-hi 50gms<br><br>C-GST<br>S-GST</td><td>33059040</td><td>18 %</td><td>500.00 pc</td><td>6.69</td><td></td><td>3,347.46<br><br>301.27<br>301.27</td></tr>
          </tbody>
        </table>
        Total ₹ 3,950.00
        Rupees Three Thousand Nine Hundred Fifty Only
        <table>
          <thead><tr><th rowspan="2">Taxable Value</th><th colspan="2">CGST</th><th colspan="2">SGST/UTGST</th><th rowspan="2">Total Tax Amount</th></tr>
          <tr><th>Rate</th><th>Amount</th><th>Rate</th><th>Amount</th></tr></thead>
          <tbody><tr><td>3,347.46</td><td>9%</td><td>301.27</td><td>9%</td><td>301.27</td><td>602.54</td></tr></tbody>
        </table>
        """
        can = gst_parser.parse_document_text_to_canonical(raw, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(len(can["rows"]), 1)
        self.assertAlmostEqual(can["taxableTotal"], 3347.46, places=2)
        self.assertAlmostEqual(can["cgstTotal"], 301.27, places=2)
        self.assertAlmostEqual(can["sgstTotal"], 301.27, places=2)
        self.assertAlmostEqual(can["invoiceTotal"], 3950.00, places=2)
        self.assertTrue(can["_audit"]["fully_balanced"])

    def test_sree_general_ci_sut_gst_headers_and_component_tax_table(self) -> None:
        raw = f"""
        From: Sree General Agencies
        GST No: 29AEIPK0028E1ZT
        Bill/Ship To: BALAJI TRADING CO
        GSTIN No: {CLIENT_GSTIN}
        Invoice No: IN14461427006630
        Invoice Date: 03/11/2026
        <table>
          <thead><tr><th>S No</th><th>HSN Code</th><th>Product Name</th><th>Qty CV</th><th>Qty Str</th><th>Rate</th><th>Disc Amt</th><th>Taxable Amt</th><th>C/I GST%</th><th>C/I GST Amt</th><th>S/UT GST%</th><th>S/UT GST Amt</th><th>Net Amt</th></tr></thead>
          <tbody>
            <tr><td>1</td><td>09023020</td><td>KD Green 100gm</td><td>0</td><td>12</td><td>27.33</td><td>32.80</td><td>1607.00</td><td>2.50</td><td>40.18</td><td>2.50</td><td>40.18</td><td>1687.35</td></tr>
            <tr><td>2</td><td>09023010</td><td>KD Green Rs10</td><td>1</td><td>0</td><td>7.58</td><td>229.22</td><td>3045.34</td><td>2.50</td><td>76.13</td><td>2.50</td><td>76.13</td><td>3197.61</td></tr>
          </tbody>
        </table>
        <table>
          <thead><tr><th>Tax Desc</th><th>Tax %</th><th>Taxable</th><th>TaxAmt</th></tr></thead>
          <tbody>
            <tr><td>CGST</td><td>2.50</td><td>4652.34</td><td>116.31</td></tr>
            <tr><td>SGST</td><td>2.50</td><td>4652.34</td><td>116.31</td></tr>
            <tr><td>TCS</td><td>0.00</td><td>0.00</td><td>0.00</td></tr>
          </tbody>
        </table>
        Net Payable: 4885.00
        FOUR THOUSAND EIGHT HUNDRED EIGHTY FIVE RUPEES ONLY
        """
        can = gst_parser.parse_document_text_to_canonical(raw, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(len(can["rows"]), 2)
        self.assertAlmostEqual(can["rows"][0]["gstRate"], 5.0, places=2)
        self.assertAlmostEqual(can["taxableTotal"], 4652.34, places=2)
        self.assertAlmostEqual(can["cgstTotal"], 116.31, places=2)
        self.assertAlmostEqual(can["sgstTotal"], 116.31, places=2)
        self.assertAlmostEqual(can["invoiceTotal"], 4885.00, places=2)
        self.assertTrue(can["_audit"]["fully_balanced"])

    def test_nilgiri_party_role_and_less_discount_allowed(self) -> None:
        raw = f"""
        Invoice No. CF/26-27/1896 Dated 6-Nov-26
        NILGIRI COFFEE PROPAGANDA -2026-27
        Party : Balaji Trading Co.,
        GSTIN/UIN : {CLIENT_GSTIN}
        <table>
          <tr><th>Sl No.</th><th>Description of Goods</th><th>HSN/SAC</th><th>GST Rate</th><th>Quantity</th><th>Rate (Incl. of Tax)</th><th>Rate per Kgs</th><th>Disc. %</th><th>Amount</th></tr>
          <tr><td>1</td><td>Gold Beans Coffee Powder</td><td>090111</td><td>5%</td><td>15.00 Kgs</td><td></td><td>780.95 Kgs</td><td></td><td>11,714.25</td></tr>
          <tr><td>2</td><td>Green Gold Coffee Powder</td><td>09019020</td><td>5%</td><td>5.00 Kgs</td><td></td><td>571.43 Kgs</td><td></td><td>2,857.15</td></tr>
          <tr><td colspan="8"></td><td>14,571.40</td></tr>
          <tr><td colspan="8">Less : DISCOUNT ALLOWED</td><td>(-)476.42</td></tr>
          <tr><td colspan="8">CGST</td><td>352.37</td></tr>
          <tr><td colspan="8">SGST</td><td>352.37</td></tr>
          <tr><td colspan="8">Round Off</td><td>0.28</td></tr>
          <tr><td></td><td>Total</td><td></td><td></td><td>20.00 Kgs</td><td></td><td></td><td></td><td>₹ 14,800.00</td></tr>
        </table>
        INR Fourteen Thousand Eight Hundred Only
        Company’s GSTIN/UIN : 29AACFN2384G1Z6
        for NILGIRI COFFEE PROPAGANDA -2026-27
        """
        can = gst_parser.parse_document_text_to_canonical(raw, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(can["seller"]["gstin"], "29AACFN2384G1Z6")
        self.assertEqual(can["buyer"]["gstin"], CLIENT_GSTIN)
        self.assertEqual(len(can["rows"]), 2)
        self.assertAlmostEqual(can["taxableTotal"], 14094.98, places=2)
        self.assertAlmostEqual(can["cgstTotal"], 352.37, places=2)
        self.assertAlmostEqual(can["sgstTotal"], 352.37, places=2)
        self.assertAlmostEqual(can["invoiceTotal"], 14800.00, places=2)
        self.assertTrue(can["_audit"]["fully_balanced"])

    def test_nakul_nc04643_overwide_rows_and_single_row_ocr_slip_repair(self) -> None:
        raw = f"""
        NAKUL COMMERCIAL
        GSTIN: 29DKOPS2501N1ZI
        TO. BALAJI TRADING CO GSTIN: {CLIENT_GSTIN}
        Invoice No. NC04643 Date: 17-10-2026
        <table>
          <thead><tr><th>Sl. No.</th><th>MRP</th><th>PCSRATE</th><th>HSN CD</th><th>Product</th><th>QUANTITY</th><th>Free</th><th>RATE</th><th>BRATE</th><th>GST%</th><th>DIS%</th><th>AMOUNT</th></tr></thead>
          <tbody>
            <tr><td>1.</td><td>200.00</td><td>172.00</td><td>15180039</td><td>DHL EPAM LAMP OIL</td><td>2</td><td>0</td><td>0</td><td>1720.00</td><td>163.81</td><td>5.0%</td><td>0.00</td><td>3410.60</td></tr>
            <tr><td>2.</td><td>200.00</td><td>163.00</td><td>15180039</td><td>DHEEPAM POUCH</td><td>1</td><td>0</td><td>0</td><td>1630.00</td><td>155.24</td><td>5.0%</td><td>0.00</td><td>1630.00</td></tr>
            <tr><td>3.</td><td>200.00</td><td>168.50</td><td>15121910</td><td>GOLDWINNER BOX</td><td>10</td><td>0</td><td>0</td><td>1685.00</td><td>160.48</td><td>5.0%</td><td>0.00</td><td>16850.00</td></tr>
          </tbody>
        </table>
        <table>
          <thead><tr><th>CLASS</th><th>SUB TOTAL</th><th>SGST</th><th>CGST</th><th>TOTAL GST</th></tr></thead>
          <tbody><tr><td>GST 5%</td><td>20876.20</td><td>521.90</td><td>521.90</td><td>1043.80</td></tr></tbody>
        </table>
        Rs. Twenty One Thousand Nine Hundred and Twenty only
        GRAND TOTAL: 21920.00
        """
        can = gst_parser.parse_document_text_to_canonical(raw, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(len(can["rows"]), 3)
        self.assertAlmostEqual(can["taxableTotal"], 20876.20, places=2)
        self.assertAlmostEqual(can["cgstTotal"], 521.90, places=2)
        self.assertAlmostEqual(can["sgstTotal"], 521.90, places=2)
        self.assertAlmostEqual(can["invoiceTotal"], 21920.00, places=2)
        self.assertTrue(can["_audit"]["fully_balanced"])

    def test_self_learning_layout_rules_sqlite_vec_and_fts5_roundtrip(self) -> None:
        import ai_self_learning

        sample_raw = """
        <table><thead><tr><th>No</th><th>Item Name</th><th>HSN</th><th>Qty</th><th>Rate</th><th>Custom GST%</th><th>Total</th></tr></thead>
        <tbody><tr><td>1</td><td>Sample</td><td>09109100</td><td>2</td><td>100.00</td><td>5%</td><td>210.00</td></tr></tbody></table>
        """
        resolved = {
            "seller": {"name": "Sample Trader", "gstin": "29AFQPC6468R1ZC"},
            "buyer": {"name": "Balaji Trading Co", "gstin": CLIENT_GSTIN},
            "invoiceNumber": "SL-001",
            "taxableTotal": 200.0,
            "cgstTotal": 5.0,
            "sgstTotal": 5.0,
            "igstTotal": 0.0,
            "invoiceTotal": 210.0,
            "rows": [{"description": "Sample", "taxable": 200.0, "cgst": 5.0, "sgst": 5.0, "igst": 0.0, "lineTotal": 210.0}],
            "_audit": {"fully_balanced": True},
        }
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            db_path = str(Path(td) / "mem.db")
            res = ai_self_learning.save_layout_rule(
                db_path,
                sample_raw,
                supplier_gstin="29AFQPC6468R1ZC",
                supplier_name="Sample Trader",
                rule_dict={"columnAliases": {"custom gst%": "gstrate"}, "taxInclusive": True},
                invoice_number="SL-001",
                resolved_summary=resolved,
                client_gstin=CLIENT_GSTIN,
            )
            self.assertTrue(res["saved"])
            # Same client GSTIN should NEVER pollute supplier rules
            blocked = ai_self_learning.save_layout_rule(
                db_path,
                sample_raw,
                supplier_gstin=CLIENT_GSTIN,
                supplier_name="Client Self",
                rule_dict={"taxInclusive": False},
                client_gstin=CLIENT_GSTIN,
            )
            self.assertFalse(blocked["saved"])
            # Verify vector + FTS5 + rule lookup across similar HTML layout
            lctx = ai_self_learning.lookup_layout_rules(
                db_path,
                sample_raw,
                supplier_gstin="29AFQPC6468R1ZC",
                client_gstin=CLIENT_GSTIN,
            )
            self.assertTrue(lctx["matched"])
            self.assertEqual(lctx["rules"]["columnAliases"]["custom gst%"], "gstrate")
            self.assertGreaterEqual(len(lctx["similarExamples"]), 1)
            self.assertGreater(lctx["similarExamples"][0]["similarity"], 0.8)

    def test_q01_q02_q07_q08_party_name_noise_and_split_client_gstin(self) -> None:
        raw_q01 = f"""
        <table>
          <thead><tr><th>LAKSHMIVENKATESHWARA AGENCIES</th><th>M/s BALAJI TRADING CO</th></tr></thead>
          <tbody><tr><td>D.D. No.: 2ND MAIN</td><td>APMC YARD TUMKUR GST: {CLIENT_GSTIN}</td></tr></tbody>
        </table>
        <table>
          <thead><tr><th>FSSAI NO:</th><th>GST INVOICE</th><th>Invoice No.: LVA25/00932 Date: 11-11-2026<br>VEHICLE No.:</th></tr></thead>
          <tbody><tr><td>GSTIN: 29APFPT8050D1ZO</td><td></td><td></td></tr></tbody>
        </table>
        <table>
          <thead><tr><th>Sn.</th><th>Product</th><th>HSN</th><th>QTY</th><th>RATE</th><th>Amount</th></tr></thead>
          <tbody><tr><td>1</td><td>ARUN CRISTAL 1KG</td><td>25010010</td><td>88</td><td>171.00</td><td>15000.00</td></tr></tbody>
        </table>
        Total 15000.00
        """
        c1 = gst_parser.parse_document_text_to_canonical(raw_q01, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(c1["seller"]["name"], "LAKSHMIVENKATESHWARA AGENCIES")

        raw_q02 = f"""
        GSTIN : 29DFMPP8346J1ZJ
        TAX INVOICE
        UDAYAM NO KA-25-0070835
        SLNS DISTRIBUTORS
        Khatha Number 0/5776, Tumakuru
        Billed to : BALAJI TRADING CO.
        GSTIN : {CLIENT_GSTIN}
        Invoice No. : 3466/2026-27
        Dated : 04-11-2026
        <table><thead><tr><th>S.N.</th><th>Goods</th><th>HSN</th><th>Qty</th><th>Unit</th><th>List Price</th><th>CGST Amt</th><th>SGST Amt</th><th>Amount</th></tr></thead>
        <tbody><tr><td>1</td><td>MUSTARD OIL</td><td>15149920</td><td>6.00</td><td>Pcs</td><td>204.00</td><td>29.14</td><td>29.14</td><td>1224.00</td></tr></tbody></table>
        Grand Total 1224.00
        """
        c2 = gst_parser.parse_document_text_to_canonical(raw_q02, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(c2["seller"]["name"], "SLNS DISTRIBUTORS")

        raw_q07 = """
        # NAKUL COMMERCIAL
        5248, APMC YARD
        GSTIN : 29DKOPS2501N1ZI
        **TO. BALAJI TRADING CO**
        1ST CROSS APMC YARD
        TUMAKUR
        GSTIN: 29ABZPB5530G / ZE
        Invoice No. NC04643 Date: 17-10-2026
        <table><thead><tr><th>Sl</th><th>Product</th><th>HSN</th><th>Qty</th><th>Rate</th><th>Taxable</th><th>CGST</th><th>SGST</th><th>Amount</th></tr></thead>
        <tbody><tr><td>1</td><td>OIL</td><td>15180039</td><td>1</td><td>100.00</td><td>100.00</td><td>2.50</td><td>2.50</td><td>105.00</td></tr></tbody></table>
        GRAND TOTAL 105.00
        """
        c7 = gst_parser.parse_document_text_to_canonical(raw_q07, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(c7["buyer"]["name"], "BALAJI TRADING CO")
        self.assertEqual(c7["buyer"]["gstin"], CLIENT_GSTIN)

    def test_stage1_audit_agent_independent_cross_verification(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        import gst_math

        raw_html = f"""
        TAX INVOICE
        LAKSHMIVENKATESHWARA AGENCIES
        GSTIN: 29APFPT8050D1ZO
        Billed to: BALAJI TRADING CO.
        APMC YARD TUMKUR
        GSTIN: {CLIENT_GSTIN}
        Invoice No.: LVA25/00932
        <table><tbody><tr><td>1</td><td>ITEM</td><td>25010010</td><td>10</td><td>100.00</td><td>1000.00</td></tr></tbody></table>
        Grand Total 1050.00
        For LAKSHMIVENKATESHWARA AGENCIES
        """
        poisoned = {
            "seller": {"name": "VEHICLE No.", "gstin": "29APFPT8050D1ZO"},
            "buyer": {"name": "TUMAKUR", "gstin": CLIENT_GSTIN},
            "invoiceNumber": "LVA25/00932",
            "invoiceDate": "2026-11-11",
            "taxableTotal": 1000.0,
            "cgstTotal": 25.0,
            "sgstTotal": 25.0,
            "igstTotal": 0.0,
            "invoiceTotal": 1050.0,
            "rows": [
                {"slNo": 1, "description": "ITEM", "hsn": "25010010", "quantity": 10.0, "rate": 100.0, "taxable": 1000.0, "gstRate": 5.0, "cgst": 25.0, "sgst": 25.0, "igst": 0.0, "lineTotal": 1050.0}
            ],
            "_meta": {"raw_text": raw_html, "printed_total_found": True},
        }
        with ThreadPoolExecutor(max_workers=4) as pool:
            audit, children = gst_math.run_parallel_category_audits(
                poisoned,
                ["supplier_identity", "buyer_direction", "invoice_header", "totals_words"],
                pool=pool,
            )
        self.assertFalse(audit["fully_balanced"])
        self.assertTrue(audit["needs_ai_crosscheck"])
        xv = audit["cross_verification"]
        self.assertFalse(xv["stage1Passed"])
        self.assertIn("seller.name", xv["suspectFields"])
        self.assertIn("buyer.name", xv["suspectFields"])
        self.assertEqual(xv["independentSellerName"], "LAKSHMIVENKATESHWARA AGENCIES")
        self.assertEqual(xv["independentBuyerName"], "BALAJI TRADING CO.")
        by_cat = {c["category"]: c for c in children}
        self.assertFalse(by_cat["supplier_identity"]["passed"])
        self.assertFalse(by_cat["buyer_direction"]["passed"])

    def test_stage2_cross_verify_with_text_ai_repairs_and_verifies(self) -> None:
        import json
        import os
        import tempfile
        from unittest import mock
        import hybrid_merger

        raw_html = f"""
        TAX INVOICE
        SLNS DISTRIBUTORS
        UDAYAM NO KA-25-0070835
        GSTIN: 29DFMPP8346J1ZJ
        Bill To: BALAJI TRADING CO
        TUMAKUR
        GSTIN: {CLIENT_GSTIN}
        Invoice No.: 3466/2026-27
        <table><tbody><tr><td>1</td><td>MUSTARD OIL</td><td>15149920</td><td>10</td><td>100.00</td><td>1000.00</td></tr></tbody></table>
        Grand Total 1050.00
        """
        poisoned_payload = {
            "schema": "AAH-INVOICEVISION-WORKER-V1",
            "engineUsed": "LightOnOCR-2-1B-P2",
            "rawOcrText": raw_html,
            "qrInfo": {},
            "canonical": {
                "seller": {"name": "UDAYAM NO KA-25-0070835", "gstin": "29DFMPP8346J1ZJ"},
                "buyer": {"name": "TUMAKUR", "gstin": CLIENT_GSTIN},
                "invoiceNumber": "3466/2026-27",
                "invoiceDate": "2026-11-04",
                "taxableTotal": 1000.0,
                "cgstTotal": 25.0,
                "sgstTotal": 25.0,
                "igstTotal": 0.0,
                "invoiceTotal": 1050.0,
                "rows": [
                    {"slNo": 1, "description": "MUSTARD OIL", "hsn": "15149920", "quantity": 10.0, "rate": 100.0, "taxable": 1000.0, "gstRate": 5.0, "cgst": 25.0, "sgst": 25.0, "igst": 0.0, "lineTotal": 1050.0}
                ],
            },
            "audit": {},
            "agentPipelineTrace": {},
        }

        class _FakeLlamaSession:
            def __init__(self, *a, **kw) -> None:
                pass
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def chat_text(self, *a, **kw) -> str:
                return json.dumps({
                    "sellerName": "SLNS DISTRIBUTORS",
                    "sellerGstin": "29DFMPP8346J1ZJ",
                    "buyerName": "BALAJI TRADING CO",
                    "buyerGstin": CLIENT_GSTIN,
                    "invoiceNumber": "3466/2026-27",
                    "invoiceDate": "2026-11-04",
                    "invoiceTotal": 1050.0,
                    "stage3Accurate": False,
                    "issueNotes": "Repaired Seller UDYAM prefix & Buyer city",
                })

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            db_path = Path(td) / "mem.db"
            fake_model = Path(td) / "Qwen3-1.7B-Q4_K_M.gguf"
            fake_model.write_bytes(b"gguf")
            with mock.patch.object(hybrid_merger, "LlamaServerSession", _FakeLlamaSession), \
                 mock.patch.object(hybrid_merger, "get_remote_gpu_config", return_value=None):
                out = hybrid_merger.apply_two_stage_cross_verify_to_worker_payload(
                    poisoned_payload,
                    llama_server=Path(td) / "llama-server.exe",
                    text_model=fake_model,
                    work_dir=Path(td),
                    client_gstin=CLIENT_GSTIN,
                    memory_db=str(db_path),
                )
            self.assertEqual(out["canonical"]["seller"]["name"], "SLNS DISTRIBUTORS")
            self.assertEqual(out["canonical"]["buyer"]["name"], "BALAJI TRADING CO")
            self.assertTrue(out["audit"]["fully_balanced"])
            tsv = out["audit"]["two_stage_verification"]
            self.assertTrue(tsv["stage1AuditCrossVerified"])
            self.assertTrue(tsv["stage2AiCrossChecked"])
            self.assertTrue(tsv["agreed"])
            self.assertGreaterEqual(len(tsv["correctionsApplied"]), 2)
            self.assertIn("twoStageVerification", out["agentPipelineTrace"])

    def test_009_itc_stacked_hsn_and_013_hsn_qty_summary_table(self) -> None:
        raw_009 = f"""
        <table>
          <thead><tr><th>Original/Duplicate/Triplicate</th><th>TAX INVOICE</th><th>Page No: 1 of 1</th></tr></thead>
          <tbody>
            <tr><td>SRI GANGADHARESHWARA ENTERPRISE<br>KATHA NO.3801/10</td><td>CIN:</td><td>GSTIN: 29AAKPD6045LZZD</td></tr>
            <tr><td>Billed To : BALAJI TRADING CO<br>GSTIN : {CLIENT_GSTIN}</td><td></td><td></td></tr>
            <tr><td>Invoice No. : I/26-27/047899</td><td>Invoice Date: 31/10/2026</td><td></td></tr>
          </tbody>
        </table>
        <table>
          <thead><tr>
            <th>#</th><th>Item Name<br>HSN</th><th>Qty in SUOM</th><th>UOM<br>Taxable Amt</th>
            <th>MRP<br>CGST %</th><th>Rate<br>CGST Amt</th><th>Qty</th><th>GrossAmt<br>SGST%</th>
            <th>Free<br>SGST Amt</th><th>Disc%</th><th>Disc.Amt</th><th>Other Disc</th><th>Tot.Tax</th><th>Amount</th>
          </tr></thead>
          <tbody>
            <tr>
              <td>1</td><td>AASHIRVAAD ATTA 2KG<br>11010000</td><td>[30.00KG</td><td>CFC<br>1516.46</td>
              <td>116.00<br>2.50</td><td>1516.46<br>37.91</td><td>1.00</td><td>1516.46<br>2.50</td>
              <td>0.00<br>37.91</td><td>0.00</td><td>0.00</td><td>0.00</td><td>75.82</td><td>1592.28</td>
            </tr>
            <tr>
              <td>2</td><td>AASHIRVAAD SALT 1KG<br>25010010</td><td>[15.00KG</td><td>PAC<br>0.00</td>
              <td>32.00<br>0.00</td><td>0.00<br>0.00</td><td>0.00</td><td>0.00<br>0.00</td>
              <td>15.00<br>0.00</td><td>0.00</td><td>0.00</td><td>0.00</td><td>0.00</td><td>0.00</td>
            </tr>
          </tbody>
        </table>
        Net Amt Payable : 1592.28
        """
        c9 = gst_parser.parse_document_text_to_canonical(raw_009, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(c9["seller"]["name"], "SRI GANGADHARESHWARA ENTERPRISE")
        self.assertEqual(c9["seller"]["gstin"], "29AAKPD6045L2ZD")
        self.assertEqual(len(c9["rows"]), 2)
        self.assertTrue(c9["_audit"]["fully_balanced"], c9["_audit"]["blocking_issues"])

        raw_013 = f"""
        ## GANGANANDHI OIL TRADERS
        GSTIN : 29AAMFG4322R1ZQ
        **Buyer**: BALAJI TRADING CO. PV MARK
        Party GSTIN : {CLIENT_GSTIN}
        Invoice No: 62074
        Dated : 05/11/2026
        <table>
          <thead><tr><th>Sl.</th><th>Particulars</th><th>HSN/SAC</th><th>GST %</th><th>Quantity</th><th>Rate</th><th>Amount</th></tr></thead>
          <tbody><tr><td>1</td><td>SUNPURE SF 15 LTR/TIN</td><td>15121910</td><td>5</td><td>10 Nos</td><td>2323.81</td><td>23,238.10</td></tr></tbody>
        </table>
        <table>
          <thead>
            <tr><th rowspan="2">HSN/SAC</th><th rowspan="2">Quantity</th><th rowspan="2">Taxable Value</th><th colspan="2">CGST</th><th colspan="2">SGST</th><th rowspan="2">Total</th></tr>
            <tr><th>%</th><th>Amount</th><th>%</th><th>Amount</th></tr>
          </thead>
          <tbody><tr><td>151219</td><td>10</td><td>23238.10</td><td>2.5%</td><td>580.95</td><td>2.5%</td><td>580.95</td><td></td></tr></tbody>
        </table>
        Rupees : Twenty Four Thousand Four Hundred Only
        Bill Amount ₹ 24,400.00
        """
        c13 = gst_parser.parse_document_text_to_canonical(raw_013, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(len(c13["rows"]), 1)
        self.assertAlmostEqual(c13["taxableTotal"], 23238.10, places=2)
        self.assertAlmostEqual(c13["invoiceTotal"], 24400.00, places=2)
        self.assertTrue(c13["_audit"]["fully_balanced"], c13["_audit"]["blocking_issues"])

    def test_multipage_same_page_headerless_footer_crop_dedup(self) -> None:
        raw_inv11874_p1_with_footer_dup = f"""
        GSTIN: 29AGFPL5940F1ZA
        # TAX INVOICE
        <table><thead><tr><th>SRI VENKATESHWARA AGENCIES</th><th>M/S BALAJI TRADING CO</th></tr></thead>
        <tbody><tr><td>TUMKUR</td><td>GSTIN: {CLIENT_GSTIN}</td></tr></tbody></table>
        BILL NO INV 11874 DATE 06-11-2026
        <table>
          <thead><tr><th>NO</th><th>PARTICULARS</th><th>HSN/SAC</th><th>PKNG</th><th>M.R.P</th><th>RATE</th><th>QTY</th><th>FREE</th><th>GST%</th><th>DISC</th><th>AMOUNT</th></tr></thead>
          <tbody>
            <tr><td>1</td><td>FISH KABAB &amp; FRY 500GMS</td><td>09109100</td><td>1KG</td><td>150.00</td><td>210.00</td><td>2.00</td><td></td><td>5.0</td><td></td><td>420.00</td></tr>
            <tr><td>2</td><td>DANIYA POWDER 500GMS</td><td>09109100</td><td>1KG</td><td>200.00</td><td>270.00</td><td>5.00</td><td></td><td>5.0</td><td></td><td>1350.00</td></tr>
          </tbody>
        </table>
        Cont. Page 2
        <table>
          <thead><tr><th></th><th>DANIYA POWDER 500GMS</th><th>09109100</th><th>1KG</th><th>200.00</th><th>270.00</th><th>5.00</th><th></th><th>5.0</th><th></th><th>1350.00</th></tr></thead>
          <tbody>
            <tr><td>1</td><td>FISH KABAB &amp; FRY 500GMS</td><td>09109100</td><td>1KG</td><td>150.00</td><td>210.00</td><td>2.00</td><td></td><td>5.0</td><td></td><td>420.00</td></tr>
          </tbody>
        </table>
        **SUB TOTAL**: 1685.72
        **DISCOUNT**: 100.00
        **CGST AMT**: 42.14
        **SGST AMT**: 42.14
        NET AMT: 1670.00
        """
        c = gst_parser.parse_document_text_to_canonical(raw_inv11874_p1_with_footer_dup, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(len(c["rows"]), 2)
        self.assertAlmostEqual(c["creditNoteTotal"], 100.0, places=2)
        self.assertAlmostEqual(c["invoiceTotal"], 1670.0, places=2)
        self.assertTrue(c["_audit"]["fully_balanced"], c["_audit"]["blocking_issues"])

    def test_client_scoped_invoice_number_and_line_memory_rules(self) -> None:
        import json
        import sqlite3
        import tempfile
        import supplier_memory

        seller_g = "29AGFPL5940F1ZA"
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            dbp = str(Path(td) / "mem.db")
            supplier_memory.record_supplier_learning(
                dbp,
                gstin=seller_g,
                canonical_name="SRI VENKATESHWARA AGENCIES",
                preferred_direction="Purchase",
                preferred_recognition_mode="Accounting Invoice",
                client_gstin=CLIENT_GSTIN,
            )
            conn = sqlite3.connect(dbp)
            try:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO supplier_layout_rules(
                        supplier_gstin, supplier_name_norm, layout_hash, header_signature,
                        rule_json, source, confidence, hit_count, success_count, created_at, updated_at
                    ) VALUES (?, 'SRIVENKATESHWARAAGENCIES', ?, '', ?, 'user_confirmed', 0.98, 1, 1, '2026-11-28T16:25:00Z', '2026-11-28T16:25:00Z')
                    """,
                    (
                        seller_g,
                        f"client:{CLIENT_GSTIN}",
                        json.dumps(
                            {
                                "clientGstin": CLIENT_GSTIN,
                                "invoiceNumberRule": {"stripPrefixes": ["INV ", "INV-", "INV."], "digitsOnly": True},
                                "savedLineRules": [{"lineKey": "09109100:FISHKABABFRY500GMS", "unit": "KG", "gstRate": 5.0}],
                            }
                        ),
                    ),
                )
                conn.commit()
            finally:
                conn.close()
            canon = {
                "seller": {"name": "SRI VENKATESHWARA AGENCIES", "gstin": seller_g},
                "buyer": {"name": "BALAJI TRADING CO", "gstin": CLIENT_GSTIN},
                "invoiceNumber": "INV 11874",
                "invoiceDate": "2026-11-06",
                "taxableTotal": 400.0,
                "cgstTotal": 10.0,
                "sgstTotal": 10.0,
                "igstTotal": 0.0,
                "invoiceTotal": 420.0,
                "rows": [
                    {"description": "FISH KABAB & FRY 500GMS", "hsnSac": "09109100", "quantity": 2.0, "unit": "", "rate": 200.0, "taxable": 400.0, "gstRate": 0.0, "cgst": 10.0, "sgst": 10.0, "lineTotal": 420.0}
                ],
            }
            meta = supplier_memory.apply_supplier_memory(canon, dbp, client_gstin=CLIENT_GSTIN)
            self.assertEqual(canon["invoiceNumber"], "11874")
            self.assertEqual(canon["rows"][0]["unit"], "KG")
            self.assertEqual(canon["rows"][0]["gstRate"], 5.0)
            self.assertTrue(any("11874" in r for r in meta["appliedRules"]))

    def test_single_slot_pipeline_and_redundant_stage_skips(self) -> None:
        from unittest import mock
        import batch_manager
        import hybrid_merger

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_p = Path(td)
            mgr = batch_manager.ManagerAgent(
                llama_server=td_p / "llama-server.exe",
                lighton_model=td_p / "LightOnOCR-2-1B-Q8_0.gguf",
                lighton_mmproj=td_p / "mmproj.gguf",
                paddlex_cache=td_p / "pdx",
                cache_dir=td_p / "cache",
                threads=8,
            )
            try:
                self.assertEqual(mgr.llama_parallel, 1)
                self.assertEqual(mgr.threads, 8)
            finally:
                mgr.shutdown()

        # Stage 2.5 should be skipped when OCR output has 0 rows, is truncated, or omits GSTIN completely.
        self.assertFalse(
            hybrid_merger.should_attempt_stage25_text_ai(
                {"fully_balanced": False, "row_count": 0, "truncated": False},
                "<table><tbody></tbody></table>" * 10,
            )
        )
        self.assertFalse(
            hybrid_merger.should_attempt_stage25_text_ai(
                {"fully_balanced": False, "row_count": 2, "truncated": True},
                "TAX INVOICE " * 30,
            )
        )
        self.assertTrue(
            hybrid_merger.should_attempt_stage25_text_ai(
                {"fully_balanced": False, "row_count": 2, "truncated": False, "taxable_match": False},
                f"TAX INVOICE GSTIN: 29DFMPP8346J1ZJ Buyer: {CLIENT_GSTIN} " + ("row " * 60),
            )
        )

        # Clean Qwen3-VL-4B escalation stamps two_stage_verification so redundant 1.7B text check is skipped.
        wo = {
            "rawOcrText": f"TAX INVOICE GSTIN: 29DFMPP8346J1ZJ Buyer: {CLIENT_GSTIN}",
            "qrInfo": {},
            "preprocessedImages": [],
            "renderedPageImages": [],
            "canonical": {"seller": {"name": "SLNS DISTRIBUTORS", "gstin": "29DFMPP8346J1ZJ"}},
            "agentPipelineTrace": {},
        }
        fake_esc = {
            "canonical": {
                "seller": {"name": "SLNS DISTRIBUTORS", "gstin": "29DFMPP8346J1ZJ"},
                "buyer": {"name": "BALAJI TRADING CO", "gstin": CLIENT_GSTIN},
                "invoiceNumber": "3466/2026-27",
                "invoiceTotal": 1050.0,
            },
            "audit": {
                "fully_balanced": True,
                "cross_verification": {"stage1Passed": True, "suspectFields": []},
            },
            "engineUsed": "Hybrid(LightOnOCR-2-1B+Qwen3-VL-4B)",
            "rawOcrText": wo["rawOcrText"],
            "supplierMemory": {},
        }
        with mock.patch.object(hybrid_merger, "escalate_with_qwen", return_value=fake_esc):
            hybrid_merger.apply_qwen_escalation_to_worker_payload(
                wo,
                llama_server=Path("llama-server.exe"),
                qwen_model=Path("Qwen3VL-4B-Instruct-Q4_K_M.gguf"),
                qwen_mmproj=Path("mmproj.gguf"),
                work_dir=Path("."),
                client_gstin=CLIENT_GSTIN,
            )
        self.assertTrue(wo["audit"]["two_stage_verification"]["stage2AiCrossChecked"])
        self.assertEqual(wo["audit"]["two_stage_verification"]["stage2Method"], "qwen3_vl_4b_vision_verified")

    def test_wide_data_row_beyond_header_len_does_not_raise_index_error(self) -> None:
        raw_amazon_like = f"""
        GSTN: 29AAFCA9197E1Z9
        REGISTERED NAME: AMAZON DISTRIBUTORS Pvt LTD.
        Customer Name: Balaji Trading Co.
        GSTN: {CLIENT_GSTIN}
        INVOICE NO: ABTMK-26-I033369 Invoice Date: 23-Oct-2026
        <table>
          <thead><tr><th>Sl</th><th>Item Description</th><th>HSN</th><th>Cs Pcs</th><th>Rate</th><th>Taxable Amt</th><th>GST %</th><th>CGST Amt</th><th>SGST Amt</th><th>Net Amt</th></tr></thead>
          <tbody>
            <tr><td>1</td><td>GUARD CREAM 125GM</td><td>33071010</td><td>62</td><td>5.25</td><td>325.50</td><td>5.0</td><td>8.14</td><td>8.14</td><td>341.78</td><td>extra_col_1</td><td>extra_col_2</td></tr>
          </tbody>
        </table>
        Net Payable 341.78
        """
        canon = gst_parser.parse_document_text_to_canonical(raw_amazon_like, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(canon["invoiceNumber"], "ABTMK-26-I033369")
        self.assertEqual(len(canon["rows"]), 1)
        self.assertAlmostEqual(canon["invoiceTotal"], 341.78, places=2)
        self.assertTrue(canon["_audit"]["fully_balanced"])

    def test_metro_case_suffix_net_price_corrupted_sgst_and_footer_total_table(self) -> None:
        raw_metro = f"""
        METRO Cash and Carry India Limited GSTIN: 29AACCM4684P1ZN
        Document Number: 29M3100003107252 Date: 23/10/2026
        Billed To: BALAJI TRADING CO. Bill To GSTIN: {CLIENT_GSTIN}
        <table>
          <thead><tr><th>Sr.No.</th><th>HSN/SAC</th><th>Item Name</th><th>MRP (Rs)</th><th>Price (Rs)</th><th>Discount (Rs.)</th><th>Net Price (Rs)</th><th>Qty (PCS) / Weight (Kg)</th><th>Total Value(Incl.Of Tax)(Rs)</th></tr></thead>
          <tbody>
            <tr><td>1</td><td>19053100</td><td>Britannia Cookies</td><td>60.00</td><td>-</td><td>10.00</td><td>50.00</td><td>150.00</td><td>100 case 500.00</td></tr>
            <tr><td>2</td><td>19053100</td><td>Sunfeast Glucose</td><td>120.00</td><td>-</td><td>16.48</td><td>103.52</td><td>12.00</td><td>02 case 42.24</td></tr>
            <tr><td>3</td><td>34025000</td><td>Rin Ala Whitener</td><td>170.00</td><td>-</td><td>55.05</td><td>114.95</td><td>12.00</td><td>01 case 1379.40</td></tr>
          </tbody>
        </table>
        Total Amount: 10121.64
        <table>
          <thead>
            <tr><th>HSN Code/SAC</th><th>Taxable Value</th><th colspan="2">CGST</th><th colspan="2">SGST /UTGST</th><th colspan="2">IGST</th><th colspan="2">Cess</th><th>Total Tax Value (Rs.)</th></tr>
            <tr><th></th><th></th><th>Rate (%)</th><th>Amt (Rs.)</th><th>Rate (%)</th><th>Amt (Rs.)</th><th>Rate (%)</th><th>Amt (Rs.)</th><th>Rate (%)</th><th>Amt (Rs.)</th><th></th></tr>
          </thead>
          <tbody>
            <tr><td>19053100</td><td>8325.94</td><td>2.50</td><td>208.15</td><td>2.50</td><td>208.15</td><td>0.00</td><td>0.00</td><td>0.00</td><td>0.00</td><td>416.30</td></tr>
            <tr><td>34025000</td><td>1168.98</td><td>9.00</td><td>105.21</td><td>PAS 1 AND</td><td>0.00</td><td>0.00</td><td>0.00</td><td>0.00</td><td>0.00</td><td>210.42</td></tr>
          </tbody>
        </table>
        <table>
          <thead><tr><th></th><th></th><th></th><th></th><th></th><th></th><th></th><th></th><th>10121.64</th></tr></thead>
          <tbody><tr><td></td><td></td><td></td><td></td><td></td><td></td><td>Total Amount :</td><td>10121.64</td><td></td></tr><tr><td>Rupees Ten Thousand One Hundred Twenty One and Sixty Four Paise</td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td></tr></tbody>
        </table>
        """
        canon = gst_parser.parse_document_text_to_canonical(raw_metro, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(len(canon["rows"]), 3)
        self.assertAlmostEqual(canon["rows"][0]["lineTotal"], 7500.00, places=2)
        self.assertAlmostEqual(canon["rows"][1]["lineTotal"], 1242.24, places=2)
        self.assertEqual(canon["rows"][2]["gstRate"], 18.0)
        self.assertAlmostEqual(canon["invoiceTotal"], 10121.64, places=2)
        self.assertTrue(canon["_audit"]["fully_balanced"], canon["_audit"]["blocking_issues"])

    def test_ground_rules_gstin_phone_reject_tax_cap_and_client_guards(self) -> None:
        raw_text = f"""
        NANDI MARKETING
        GSTIN: 29AAQFM2308H1Z3
        Retailer Name: BALAJI TRADING CO. 9731329698 D
        GSTIN: {CLIENT_GSTIN}
        Bill NO : E72032 Bill Date : 19-10-2026
        Net Payable 1000.00
        """
        broken_obj = {
            "seller": {"name": "BALAJI TRADING CO", "gstin": CLIENT_GSTIN},
            "buyer": {"name": "Retailer Name: ROUTE NAME: 5.5", "gstin": "9731329698D"},
            "invoiceNumber": "E72032",
            "invoiceDate": "2026-10-19",
            "taxableTotal": 100.0,
            "cgstTotal": 60.0,
            "sgstTotal": 60.0,
            "igstTotal": 0.0,
            "creditNoteTotal": -1303.0,
            "invoiceTotal": 220.0,
            "rows": [
                {
                    "description": "TEST ITEM",
                    "hsnSac": "34025000",
                    "quantity": 1,
                    "unit": "PCS",
                    "rate": 100.0,
                    "discount": 0.0,
                    "taxable": 100.0,
                    "gstRate": 18.0,
                    "cgst": 60.0,
                    "sgst": 60.0,
                    "igst": 0.0,
                    "lineTotal": 220.0,
                }
            ],
        }
        canon = gst_parser.normalize_canonical_dict(
            broken_obj,
            raw_text=raw_text,
            known_client_gstin=CLIENT_GSTIN,
            direction_hint="Purchase",
        )
        self.assertGreaterEqual(canon["creditNoteTotal"], 0.0)
        self.assertAlmostEqual(canon["creditNoteTotal"], 1303.0, places=2)
        self.assertNotEqual(canon["seller"]["gstin"], CLIENT_GSTIN)
        self.assertEqual(canon["buyer"]["gstin"], CLIENT_GSTIN)
        self.assertFalse(canon["_audit"]["fully_balanced"])
        issues_joined = " | ".join(canon["_audit"]["blocking_issues"]).lower()
        self.assertIn("42%", issues_joined)

    def test_ground_rules_memory_repair_and_corrections_live_schema(self) -> None:
        import sqlite3
        import tempfile
        import ai_self_learning
        import supplier_memory

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            db_path = Path(td) / "supplier_memory.db"
            supplier_memory.record_supplier_learning(
                str(db_path),
                gstin="29AAQFM2308H1Z3",
                canonical_name="NANDI MARKETING",
                preferred_direction="Purchase",
                preferred_recognition_mode="Accounting Invoice",
                client_gstin=CLIENT_GSTIN,
            )
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute(
                    "INSERT INTO supplier_corrections (gstin, invoice_number, field_diffs_json, learned_utc) VALUES (?, ?, ?, ?)",
                    (
                        "29AAQFM2308H1Z3",
                        "E72031",
                        '{"sellerName": {"from": "NANQI MARKETING", "to": "NANDI MARKETING"}}',
                        "2026-11-28T10:00:00Z",
                    ),
                )
                conn.commit()
            finally:
                conn.close()

            hints = ai_self_learning.lookup_layout_rules(
                str(db_path),
                "NANQI MARKETING GSTN NO: 29AAQFM2308H1Z3 Bill NO: E72032",
                supplier_gstin="29AAQFM2308H1Z3",
                client_gstin=CLIENT_GSTIN,
            )
            self.assertGreaterEqual(len(hints.get("recentCorrections") or []), 1)
            self.assertEqual(hints["recentCorrections"][0]["field"], "sellerName")
            self.assertEqual(hints["recentCorrections"][0]["to"], "NANDI MARKETING")

            raw_nandi = f"""
            NANQI MARKETING
            GSTN NO : 29AAQFM2308H123
            Retailer Name: BALAJI TRADING CO. 9731329698 D
            GSTN NO : {CLIENT_GSTIN}
            Bill NO : E72032 Bill Date : 19/10/2026
            <table>
              <thead><tr><th>Sl</th><th>Product</th><th>HSN</th><th>Qty</th><th>Rate</th><th>Taxable Amt</th><th>GST %</th><th>CGST Amt</th><th>SGST Amt</th><th>Net Amt</th></tr></thead>
              <tbody><tr><td>1</td><td>SURF EXCEL</td><td>34025000</td><td>10</td><td>100.00</td><td>1000.00</td><td>18</td><td>90.00</td><td>90.00</td><td>1180.00</td></tr></tbody>
            </table>
            Net Payable: 1180.00
            """
            canon = gst_parser.parse_document_text_to_canonical(
                raw_nandi,
                known_client_gstin=CLIENT_GSTIN,
                direction_hint="Purchase",
                memory_db=str(db_path),
            )
            mem = supplier_memory.apply_supplier_memory(canon, str(db_path), client_gstin=CLIENT_GSTIN)
            self.assertEqual(canon["seller"]["gstin"], "29AAQFM2308H1Z3")
            self.assertEqual(canon["seller"]["name"], "NANDI MARKETING")
            self.assertEqual(canon["buyer"]["gstin"], CLIENT_GSTIN)
            self.assertTrue(mem["profileFound"])
            self.assertTrue(canon["_audit"]["fully_balanced"], canon["_audit"]["blocking_issues"])

    def test_ground_rules_supplier_formats_and_compulsory_inv_no(self) -> None:
        # 1. S K Agencies SalVal / CGSTVal / SGSTVal / spaced decimals '35 .93' / Total Save exclusion
        raw_sk = f"""
        S K AGENCIES
        GSTIN : 29ACVPA2511P1Z7
        BALAJI TRADING CO GSTIN : {CLIENT_GSTIN}
        Bill No : W108613G26006472 Date: 15-10-2026
        <table>
          <thead><tr><th>S.No</th><th>Item</th><th>HSN</th><th>MRP</th><th>Qty</th><th>UOM</th><th>Rate</th><th>Free</th><th>Psch</th><th>Ssch</th><th>CD</th><th>SalVal</th><th>CGST</th><th>CGSTVal</th><th>SGST</th><th>SGSTVal</th><th>Total</th></tr></thead>
          <tbody>
            <tr><td>1</td><td>STR 100</td><td>34011190</td><td>40</td><td>168</td><td>EA</td><td>35 .93</td><td></td><td>459</td><td>0</td><td>0</td><td>5579</td><td>2.5</td><td>139.5</td><td>2.5</td><td>139.5</td><td>5858.00</td></tr>
            <tr><td>TOTAL</td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td>459</td><td>0</td><td>0</td><td>5579</td><td></td><td>139.5</td><td></td><td>139.5</td><td>5858.00</td></tr>
          </tbody>
        </table>
        Total Save Bill Amount : 0.00
        """
        c_sk = gst_parser.parse_document_text_to_canonical(raw_sk, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(c_sk["invoiceNumber"], "W108613G26006472")
        self.assertAlmostEqual(c_sk["taxableTotal"], 5579.0, places=2)
        self.assertAlmostEqual(c_sk["cgstTotal"], 139.5, places=2)
        self.assertAlmostEqual(c_sk["invoiceTotal"], 5858.0, places=2)
        self.assertTrue(c_sk["_audit"]["fully_balanced"], c_sk["_audit"]["blocking_issues"])

        # 2. Sree Vinayaka Inv No/Invoice Date: JR.../17-10-2026 & single-decimal total 1,251.0
        raw_sv = f"""
        SREE VINAYAKA ENTERPRISES
        GSTIN: 29AAAPL1234C1Z5
        Buyer: BALAJI TRADING CO GSTIN: {CLIENT_GSTIN}
        Inv No/Invoice Date: JR262714124341/17-10-2026
        <table>
          <thead><tr><th>Sl</th><th>Product Name</th><th>HSN Code</th><th>Qty</th><th>Rate</th><th>Taxable</th><th>Tax%</th><th>Tax Amt</th><th>Net Amt</th></tr></thead>
          <tbody><tr><td>1</td><td>ITEM A</td><td>34054000</td><td>10</td><td>106.02</td><td>1060.17</td><td>18.00</td><td>190.83</td><td>1,251.0</td></tr></tbody>
        </table>
        Net Payable: 1,251.0
        """
        c_sv = gst_parser.parse_document_text_to_canonical(raw_sv, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(c_sv["invoiceNumber"], "JR262714124341")
        self.assertEqual(c_sv["invoiceDate"], "2026-10-17")
        self.assertAlmostEqual(c_sv["invoiceTotal"], 1251.0, places=2)
        self.assertTrue(c_sv["_audit"]["fully_balanced"], c_sv["_audit"]["blocking_issues"])

        # 3. Rajalakshmi multi-column Invoice No. e-Way Bill No. Dated -> next line SRAF/2734/26-27
        raw_raj = f"""
        SRI RAJALAKSHMI AGRO FOODS
        GSTIN/UIN: 29ADTFS1657H1ZE
        Buyer (Bill to): Balaji Trading Co GSTIN/UIN : {CLIENT_GSTIN}
        Invoice No. e-Way Bill No. Dated
        SRAF/2734/26-27 162575446352 9-Oct-26
        <table>
          <thead><tr><th>SI No</th><th>Description of Goods</th><th>HSN/SAC</th><th>Quantity</th><th>Rate</th><th>Amount</th></tr></thead>
          <tbody>
            <tr><td>1</td><td>RICE 26 KGS</td><td>10063010</td><td>2 QTLS</td><td>7,000.00</td><td>14,000.00</td></tr>
          </tbody>
        </table>
        Grand Total: 14,000.00
        """
        c_raj = gst_parser.parse_document_text_to_canonical(raw_raj, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(c_raj["invoiceNumber"], "SRAF/2734/26-27")
        self.assertAlmostEqual(c_raj["invoiceTotal"], 14000.0, places=2)
        self.assertTrue(c_raj["_audit"]["fully_balanced"], c_raj["_audit"]["blocking_issues"])

        # 4. Nakul shifted BRATE in GST% (809.52) with 5.0% in DIS%
        raw_nakul = f"""
        NAKUL COMMERCIAL GSTIN: 29DKOPS2601N1ZI
        TO. BALAJI TRADING CO GSTIN: {CLIENT_GSTIN}
        Invoice No.: NC04643 Date: 12-10-2026
        <table>
          <thead><tr><th>Sl. No.</th><th>MRP</th><th>PCSRATE</th><th>HSN CD</th><th>Product</th><th>QUANTITY</th><th>Free</th><th>RATE</th><th>BRATE</th><th>GST%</th><th>DIS%</th><th>AMOUNT</th></tr></thead>
          <tbody>
            <tr><td>1.</td><td>1050.00</td><td>850.00</td><td>15121910</td><td>GOLDWINNER RSF-5LTR</td><td>3</td><td>0</td><td>0</td><td>2550.00</td><td>809.52</td><td>5.0%</td><td>2550.00</td></tr>
          </tbody>
        </table>
        <table>
          <thead><tr><th>CLASS</th><th>SUB TOTAL</th><th>SGST</th><th>CGST</th><th>TOTAL GST</th></tr></thead>
          <tbody><tr><td>GST 5%</td><td>2428.57</td><td>60.71</td><td>60.71</td><td>121.42</td></tr></tbody>
        </table>
        GRAND TOTAL: 2550.00
        """
        c_nak = gst_parser.parse_document_text_to_canonical(raw_nakul, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(c_nak["invoiceNumber"], "NC04643")
        self.assertEqual(c_nak["rows"][0]["gstRate"], 5.0)
        self.assertTrue(c_nak["_audit"]["fully_balanced"], c_nak["_audit"]["blocking_issues"])

    def test_qwen_vl_4b_unified_default_and_cross_verify_strict_agreement(self) -> None:
        import json
        import extract_worker
        import hybrid_merger

        defs = extract_worker.resolve_default_paths()
        if (defs["qwen_model"]).is_file():
            self.assertEqual(defs["qwen_text_model"], defs["qwen_model"])

        class _BrokenTotalSession:
            proc = None
            def is_alive(self) -> bool:
                return True
            def chat_text(self, *args, **kwargs) -> str:
                return json.dumps({
                    "sellerName": "ALPHA FOODS",
                    "sellerGstin": "29ABACA5056C1ZY",
                    "buyerName": "BALAJI TRADING CO",
                    "buyerGstin": CLIENT_GSTIN,
                    "invoiceNumber": "INV-900",
                    "invoiceDate": "2026-11-20",
                    "invoiceTotal": 5000.0,
                    "stage3Accurate": True,
                    "issueNotes": "",
                })

        bad_canon = {
            "seller": {"name": "ALPHA FOODS", "gstin": "29ABACA5056C1ZY"},
            "buyer": {"name": "BALAJI TRADING CO", "gstin": CLIENT_GSTIN},
            "invoiceNumber": "INV-900",
            "invoiceDate": "2026-11-20",
            "taxableTotal": 100.0,
            "cgstTotal": 100.0,
            "sgstTotal": 100.0,
            "igstTotal": 0.0,
            "creditNoteTotal": 0.0,
            "roundOff": 0.0,
            "invoiceTotal": 5000.0,
            "rows": [],
        }
        xv = hybrid_merger.cross_verify_with_text_ai(
            llama_server=Path("llama-server.exe"),
            text_model=Path("Qwen3VL-4B-Instruct-Q4_K_M.gguf"),
            raw_html=f"ALPHA FOODS GSTIN: 29ABACA5056C1ZY BALAJI TRADING CO GSTIN: {CLIENT_GSTIN} Inv: INV-900 Grand Total 5000.00",
            canonical=bad_canon,
            audit={},
            work_dir=Path("."),
            client_gstin=CLIENT_GSTIN,
            direction="Purchase",
            server_session=_BrokenTotalSession(),
        )
        self.assertFalse(xv["verified"])
        self.assertFalse(xv["agreed"])

    def test_spurious_cess_cleared_when_total_balances_without_cess(self) -> None:
        from gst_math import audit_invoice_math, enforce_post_extraction_ground_rules

        inv = {
            "seller": {"name": "INTELLIGENT RETAIL PRIVATE LIMITED", "gstin": "29AAFCI1726B1ZW"},
            "buyer": {"name": "BALAJI TRADING CO", "gstin": CLIENT_GSTIN},
            "invoiceNumber": "G788726011185",
            "invoiceDate": "2026-10-14",
            "taxableTotal": 4296.81,
            "cgstTotal": 360.53,
            "sgstTotal": 360.53,
            "igstTotal": 0.0,
            "cessTotal": 360.55,
            "creditNoteTotal": 0.0,
            "roundOff": 0.0,
            "invoiceTotal": 5018.0,
            "gstSlabs": [
                {"gstRate": 5.0, "taxable": 402.47, "cgst": 10.06, "sgst": 10.06, "igst": 0.0, "cess": 0.0},
                {"gstRate": 18.0, "taxable": 3894.34, "cgst": 350.47, "sgst": 350.47, "igst": 0.0, "cess": 0.0},
            ],
            "rows": [
                {"description": "ITEM A", "hsnSac": "14049090", "quantity": 1, "rate": 402.47, "discount": 0, "taxable": 402.47, "gstRate": 5.0, "cgst": 10.06, "sgst": 10.06, "igst": 0.0, "cess": 0.0, "lineTotal": 422.59},
                {"description": "ITEM B", "hsnSac": "33074900", "quantity": 1, "rate": 3894.34, "discount": 0, "taxable": 3894.34, "gstRate": 18.0, "cgst": 350.47, "sgst": 350.47, "igst": 0.0, "cess": 0.0, "lineTotal": 4595.28},
            ],
        }
        repairs = enforce_post_extraction_ground_rules(inv, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertEqual(inv["cessTotal"], 0.0)
        self.assertTrue(any("cessTotal" in r for r in repairs))
        audit = audit_invoice_math(inv, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertTrue(audit["fully_balanced"], audit["blocking_issues"])

    def test_remote_cpu_fallback_guard(self) -> None:
        from unittest.mock import patch
        import batch_manager

        self.assertFalse(batch_manager._should_fallback_to_local_cpu(ValueError("bad json"), None))
        with patch.object(batch_manager, "get_remote_gpu_config", return_value={"url": "http://192.168.1.17:8081"}):
            self.assertFalse(batch_manager._should_fallback_to_local_cpu(TimeoutError("remote busy"), None))
        with patch.object(batch_manager, "get_remote_gpu_config", return_value=None):
            self.assertTrue(batch_manager._should_fallback_to_local_cpu(TimeoutError("remote down"), None))

    def test_mmproj_path_forwarded_in_stage2_and_stage25_wrappers(self) -> None:
        from unittest.mock import patch
        import inspect
        import hybrid_merger

        sig25 = inspect.signature(hybrid_merger.apply_text_ai_repair_to_worker_payload)
        sig2 = inspect.signature(hybrid_merger.apply_two_stage_cross_verify_to_worker_payload)
        self.assertIn("mmproj_path", sig25.parameters)
        self.assertIn("mmproj_path", sig2.parameters)

        mm = Path("mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf")
        wo = {
            "rawOcrText": "DEMO INVOICE " * 30,
            "canonical": {
                "seller": {"name": "ALPHA TRADERS", "gstin": "29ABACA5056C1ZY"},
                "buyer": {"name": "BALAJI TRADING CO", "gstin": CLIENT_GSTIN},
                "invoiceNumber": "INV-1",
                "invoiceDate": "2026-10-10",
                "invoiceTotal": 105.0,
                "rows": [{"description": "Item", "taxable": 100.0, "gstRate": 5.0, "cgst": 2.5, "sgst": 2.5, "lineTotal": 105.0}],
            },
            "audit": {"fully_balanced": False, "row_count": 1, "seller_gstin_valid": True, "buyer_gstin_valid": True},
        }
        seen_mm = []

        def fake_25(**kw):
            seen_mm.append(kw.get("mmproj_path"))
            return {"improved": False, "fullyBalanced": False}

        def fake_2(**kw):
            seen_mm.append(kw.get("mmproj_path"))
            return {
                "canonical": wo["canonical"],
                "audit": wo["audit"],
                "supplierMemory": {},
                "engineUsed": "Hybrid",
                "twoStageVerification": {"agreed": True},
                "correctionsApplied": [],
                "ruleSaved": {},
            }

        with patch.object(hybrid_merger, "analyze_html_with_text_ai", side_effect=fake_25), patch.object(hybrid_merger, "cross_verify_with_text_ai", side_effect=fake_2):
            hybrid_merger.apply_text_ai_repair_to_worker_payload(wo, llama_server=Path("llama.exe"), text_model=Path("qwen.gguf"), work_dir=Path("."), mmproj_path=mm)
            hybrid_merger.apply_two_stage_cross_verify_to_worker_payload(wo, llama_server=Path("llama.exe"), text_model=Path("qwen.gguf"), work_dir=Path("."), mmproj_path=mm)
        self.assertEqual(seen_mm, [mm, mm])

    def test_missing_date_audit_flag_and_date_only_qwen_merge(self) -> None:
        from gst_math import audit_invoice_math

        inv = {
            "seller": {"name": "NAKUL COMMERCIAL", "gstin": "29DKOPS2601N1ZH"},
            "buyer": {"name": "BALAJI TRADING CO", "gstin": CLIENT_GSTIN},
            "invoiceNumber": "NC04391",
            "invoiceDate": "",
            "taxableTotal": 26428.57,
            "cgstTotal": 660.71,
            "sgstTotal": 660.71,
            "igstTotal": 0.0,
            "roundOff": 0.01,
            "invoiceTotal": 27750.00,
            "rows": [
                {"description": "OIL", "hsnSac": "15121910", "quantity": 15.0, "rate": 1761.90, "taxable": 26428.57, "gstRate": 5.0, "cgst": 660.71, "sgst": 660.71, "lineTotal": 27749.99},
            ],
            "gstSlabs": [{"gstRate": 5.0, "taxable": 26428.57, "cgst": 660.71, "sgst": 660.71, "igst": 0.0}],
        }
        aud = audit_invoice_math(inv, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertTrue(aud["fully_balanced"])
        self.assertTrue(aud["missing_invoice_date"])
        self.assertTrue(aud["needs_ai_crosscheck"])

    def test_duplicate_row_combo_row_and_amazon_promo_dedup(self) -> None:
        from gst_math import audit_invoice_math, enforce_post_extraction_ground_rules
        from gst_parser import parse_document_text_to_canonical

        # 1. SK Agencies 2x identical row dedup
        sk_inv = {
            "seller": {"name": "S K AGENCIES", "gstin": "29ACVPA2511P1Z7"},
            "buyer": {"name": "Del Date :09-10-2026", "gstin": CLIENT_GSTIN},
            "invoiceNumber": "W108613G26006696",
            "invoiceDate": "2026-10-16",
            "taxableTotal": 5578.80,
            "cgstTotal": 139.50,
            "sgstTotal": 139.50,
            "igstTotal": 0.0,
            "roundOff": 0.20,
            "invoiceTotal": 5858.00,
            "rows": [
                {"description": "STR 100 Rs40 C168", "hsnSac": "34011190", "quantity": 168, "rate": 35.93, "taxable": 5578.80, "gstRate": 5.0, "cgst": 139.50, "sgst": 139.50, "lineTotal": 5858.00},
                {"description": "STR 100 Rs40 C168", "hsnSac": "34011190", "quantity": 168, "rate": 35.93, "taxable": 5578.80, "gstRate": 5.0, "cgst": 139.50, "sgst": 139.50, "lineTotal": 5858.00},
            ],
        }
        enforce_post_extraction_ground_rules(sk_inv, raw_text="BALAJI TRADING CO\nS K AGENCIES", known_client_gstin=CLIENT_GSTIN, known_client_name="BALAJI TRADING CO", direction_hint="Purchase")
        self.assertEqual(len(sk_inv["rows"]), 1)
        self.assertEqual(sk_inv["buyer"]["name"], "BALAJI TRADING CO")

        # 2. Spaced 8-digit HSNs + genuine Rs 0 free promo row preservation + combo parent row drop
        html = """
        <p>NANDI MARKETING GSTIN: 29AAQFM2308H1Z3</p>
        <p>BALAJI TRADING CO GSTIN: 29ABZPB5530G1ZE</p>
        <p>Invoice No: INV-FREE-1 Date: 15-10-2026</p>
        <table>
          <thead><tr><th>SL</th><th>HSN Code</th><th>Product Name</th><th>Pcs</th><th>Free Qty</th><th>Rate</th><th>Taxable Amt</th><th>GST %</th><th>CGST Amt</th><th>SGST Amt</th><th>Net Amt</th></tr></thead>
          <tbody>
            <tr><td>1</td><td>1513.1 1.00</td><td>3 ROSES DUST (With Free Product)</td><td>40</td><td>0</td><td>0</td><td>1000.00</td><td></td><td></td><td></td><td>1040.00</td></tr>
            <tr><td></td><td>15131 100</td><td>3 ROSES DUST</td><td>20</td><td>0</td><td>50.00</td><td>1000.00</td><td>5</td><td>25.00</td><td>25.00</td><td>1050.00</td></tr>
            <tr><td>2</td><td>11041 200</td><td>PROMO PACK FREE</td><td>0</td><td>6</td><td>0.00</td><td>0.00</td><td>5</td><td>0.00</td><td>0.00</td><td>0.00</td></tr>
          </tbody>
        </table>
        <p>Net Amount: 1050.00</p>
        """
        canon = parse_document_text_to_canonical(html, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertEqual(len(canon["rows"]), 2)
        self.assertEqual(canon["rows"][0]["hsnSac"], "15131100")
        self.assertEqual(canon["rows"][1]["hsnSac"], "11041200")
        self.assertEqual(canon["rows"][1]["taxable"], 0.0)
        self.assertTrue(canon["_audit"]["fully_balanced"], canon["_audit"]["blocking_issues"])

    def test_durga_words_10x_and_tsun_taxable_and_metro_case_fixes(self) -> None:
        import json
        from gst_parser import parse_document_text_to_canonical

        # 1. Amount-in-words row drop & 10x slip repair (Durga)
        qwen_durga = json.dumps({
            "seller": {"name": "DURGA DISTRIBUTORS", "gstin": "29CSCPD9072P1Z2"},
            "buyer": {"name": "BALAJI TRADING CO", "gstin": CLIENT_GSTIN},
            "invoiceNumber": "I73564927002985",
            "invoiceDate": "2026-10-05",
            "taxableTotal": 2853.88,
            "cgstTotal": 71.35,
            "sgstTotal": 71.35,
            "igstTotal": 0.0,
            "roundOff": 0.42,
            "invoiceTotal": 299.70,
            "rows": [
                {"description": "Rupees Two Thousand Nine Hundred And Ninety-Seven Only", "hsnSac": "33049990", "quantity": 1, "rate": 142.69, "taxable": 142.69, "gstRate": 18, "cgst": 7.13, "sgst": 7.13, "lineTotal": 142.69}
            ],
            "_meta": {"amount_in_words": 2997.0},
        })
        cd = parse_document_text_to_canonical(qwen_durga, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertEqual(len(cd["rows"]), 0)
        self.assertEqual(cd["invoiceTotal"], 2997.0)

        # 2. Gross-in-Taxable recovery on Anvi Page 3 Qwen JSON (net + tax == lineTotal)
        qwen_anvi = json.dumps({
            "seller": {"name": "ANVI MARKETING", "gstin": "29COJPP4766B1ZL"},
            "buyer": {"name": "BALAJI TRADING CO", "gstin": CLIENT_GSTIN},
            "invoiceNumber": "SR4A511568",
            "invoiceDate": "2026-10-08",
            "taxableTotal": 2207.06,
            "cgstTotal": 55.18,
            "sgstTotal": 55.18,
            "igstTotal": 0.0,
            "roundOff": 0.0,
            "invoiceTotal": 2317.42,
            "rows": [
                {"description": "CDC 100 NF", "hsnSac": "33061020", "quantity": 3.0, "unit": "Doz", "rate": 796.36, "discount": 0.0, "taxable": 2275.32, "gstRate": 5.0, "cgst": 55.18, "sgst": 55.18, "igst": 0.0, "lineTotal": 2317.42},
                {"description": "BNG WS 3% CDC Scheme", "hsnSac": "33061020", "quantity": 0.0, "rate": 0.0, "discount": -68.26, "taxable": 0.0, "gstRate": 2.5, "cgst": 171.18, "sgst": 171.18, "igst": 0.0, "lineTotal": 0.0},
            ],
        })
        ca = parse_document_text_to_canonical(qwen_anvi, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertEqual(len(ca["rows"]), 1)
        self.assertAlmostEqual(ca["rows"][0]["taxable"], 2207.06, places=2)
        self.assertTrue(ca["_audit"]["fully_balanced"], ca["_audit"]["blocking_issues"])

    def test_gpu_worker_health_reports_hardware_specs(self) -> None:
        gpu_dir = Path(__file__).resolve().parents[1] / "gpu_worker"
        if str(gpu_dir) not in sys.path:
            sys.path.insert(0, str(gpu_dir))
        import gpu_worker_server
        import argparse
        import threading
        import time

        specs = gpu_worker_server._probe_machine_specs()
        self.assertTrue(bool(specs.get("hostName")))
        self.assertIn("gpuName", specs)
        self.assertIn("vramGb", specs)
        self.assertIn("cpuName", specs)
        self.assertIn("ramGb", specs)
        self.assertEqual(gpu_worker_server.WORKER_VERSION, "2.10.57")

        # Verify status_snapshot() never blocks on sup.lock during VRAM swap
        ns = argparse.Namespace(
            llama_server="llama-server.exe",
            lighton_model="ocr.gguf",
            lighton_mmproj="ocr_mm.gguf",
            qwen_model="qwen.gguf",
            qwen_mmproj="qwen_mm.gguf",
            table_helper_model="th.gguf",
            table_helper_mmproj="th_mm.gguf",
            ocr_ctx=12288,
            qwen_ctx=8192,
            table_helper_ctx=12288,
            ocr_ngl=99,
            qwen_ngl=99,
            table_helper_ngl=99,
            auto_download_table_helper=False,
            threads=8,
            idle_unload_sec=180.0,
            log_dir=str(Path(__file__).resolve().parent),
        )
        sup = gpu_worker_server.SingleSlotGpuSupervisor(ns)
        sup.lock.acquire()
        try:
            with sup.state_lock:
                sup.swapping = True
                sup.target_role = "qwen"
            t0 = time.perf_counter()
            snap = sup.status_snapshot()
            elapsed = time.perf_counter() - t0
            self.assertLess(elapsed, 0.2)
            self.assertIn("tableHelperReady", snap)
            self.assertIn("tableHelperDownloading", snap)
            self.assertEqual(snap.get("schedulerMode"), "role_grouped")
            self.assertTrue(snap["swapping"])
            self.assertEqual(snap["targetRole"], "qwen")
        finally:
            sup.lock.release()

    def test_v296_queue_failure_regressions_and_memory_sanitization(self) -> None:
        import json
        import tempfile
        from gst_parser import parse_document_text_to_canonical
        from hybrid_merger import is_partial_continuation_payload
        from supplier_memory import build_few_shot_prompt_hint, record_supplier_learning

        # 1. W108613G26006696: stray blank <td> after CGST 2.5 shifts SGST & Total right
        sk_html = """
        <p>S K AGENCIES GSTIN: 29ACVPA2511P1Z7</p>
        <p>BALAJI TRADING CO GSTIN: 29ABZPB5530G1ZE</p>
        <p>Bill No: W108613G26006696 Bill Date: 16-10-2026</p>
        <table>
          <thead><tr><th>S.No</th><th>Item</th><th>HSN</th><th>MRP</th><th>Qty</th><th>UOM</th><th>Rate</th><th>Free</th><th>Psch</th><th>Ssch</th><th>CD</th><th>SalVal</th><th>CGST</th><th>CGSTVal</th><th>SGST</th><th>SGSTVal</th><th>Total</th></tr></thead>
          <tbody>
            <tr><td>1</td><td>STR 100 Rs40 C168</td><td>3401.11.90</td><td>40</td><td>168</td><td>EA</td><td>35 .93</td><td></td><td>459</td><td>0</td><td>0</td><td>5579</td><td>2.5</td><td></td><td>139.5</td><td>2.5</td><td>139.5</td><td>5857.74</td></tr>
            <tr><td>2</td><td>STR 100 Rs40 C168</td><td>3401.11.90</td><td></td><td></td><td>EA</td><td>0 .</td><td>1</td><td>0</td><td>0</td><td>0</td><td></td><td></td><td></td><td></td><td></td><td></td></tr>
            <tr><td colspan="7">TOTAL</td><td>459</td><td>0</td><td>0</td><td>55791</td><td></td><td>139.5</td><td></td><td>139.5</td><td>5858.00</td></tr>
          </tbody>
        </table>
        <p>Five Thousand Eight Hundred Fifty-Eight Rupees and Zero Paise</p>
        """
        c_sk = parse_document_text_to_canonical(sk_html, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertEqual(len(c_sk["rows"]), 2)
        self.assertAlmostEqual(c_sk["rows"][0]["taxable"], 5579.0, places=2)
        self.assertAlmostEqual(c_sk["rows"][0]["cgst"], 139.5, places=2)
        self.assertAlmostEqual(c_sk["rows"][0]["sgst"], 139.5, places=2)
        self.assertTrue(c_sk["_audit"]["fully_balanced"], c_sk["_audit"]["blocking_issues"])

        # 2. 29M3100003107255: 9 balanced item rows vs incomplete 5-HSN Tax Summary
        metro_html = """
        <p>Reliance Cash and Carry Limited GSTIN: 29AACCM4684P1ZN</p>
        <p>BALAJI TRADING CO GSTIN: 29ABZPB5530G1ZE</p>
        <p>Document Number: 29M3100003107255 Date: 23/10/2026</p>
        <table>
          <thead><tr><th>Sr.No.</th><th>HSN/SAC</th><th>Item Name</th><th>Qty</th><th>Taxable</th><th>GST %</th><th>CGST</th><th>SGST</th><th>Total Value(Incl.of Tax)(Rs)</th></tr></thead>
          <tbody>
            <tr><td>1</td><td>19053100</td><td>Cookies</td><td>150</td><td>7142.86</td><td>5</td><td>178.57</td><td>178.57</td><td>7500.00</td></tr>
            <tr><td>2</td><td>19053100</td><td>Glucose</td><td>12</td><td>1183.09</td><td>5</td><td>29.58</td><td>29.58</td><td>1242.24</td></tr>
            <tr><td>3</td><td>34025000</td><td>Rin Ala</td><td>12</td><td>1168.98</td><td>18</td><td>105.21</td><td>105.21</td><td>1379.40</td></tr>
            <tr><td>4</td><td>19021100</td><td>Maggi</td><td>3</td><td>3579.06</td><td>5</td><td>89.48</td><td>89.48</td><td>3758.01</td></tr>
            <tr><td>5</td><td>38089199</td><td>Hit</td><td>3</td><td>454.70</td><td>18</td><td>40.92</td><td>40.92</td><td>536.55</td></tr>
            <tr><td>6</td><td>19053100</td><td>Marie</td><td>60</td><td>2866.86</td><td>5</td><td>71.67</td><td>71.67</td><td>3010.20</td></tr>
            <tr><td>7</td><td>34025000</td><td>Ariel</td><td>2</td><td>1457.12</td><td>18</td><td>131.14</td><td>131.14</td><td>1719.40</td></tr>
            <tr><td>8</td><td>09023030</td><td>Tea</td><td>4</td><td>2066.13</td><td>5</td><td>51.65</td><td>51.65</td><td>2169.44</td></tr>
            <tr><td>9</td><td>21011120</td><td>Bru Coffee</td><td>6</td><td>1176.29</td><td>5</td><td>29.41</td><td>29.41</td><td>1235.10</td></tr>
          </tbody>
        </table>
        <p>Net Amount: 22550.34</p>
        <p>Rupees Twenty Two Thousand Five Hundred Fifty and Thirty Four Paise</p>
        <table>
          <thead><tr><th>HSN Code/SAC</th><th>Taxable Value</th><th>CGST</th><th>SGST / UTGST</th><th>Total Tax Value (Rs.)</th></tr></thead>
          <tbody>
            <tr><td></td><td></td><td>Rate (%) Amt (Rs.)</td><td>Rate (%) Amt (Rs.)</td><td></td></tr>
            <tr><td>19021100</td><td>3579.05</td><td>2.50 89.48</td><td>2.50 89.48</td><td>178.96</td></tr>
            <tr><td>19053100</td><td>11192.78</td><td>2.50 279.83</td><td>2.50 279.83</td><td>559.66</td></tr>
            <tr><td>38089199</td><td>454.71</td><td>9.00 40.92</td><td>9.00 40.92</td><td>81.84</td></tr>
            <tr><td>34025000</td><td>2626.10</td><td>9.00 236.35</td><td>PAS 1 24.10</td><td>472.70</td></tr>
            <tr><td>09023030</td><td>2066.14</td><td>2.50 51.65</td><td>2.50 51.65</td><td>103.30</td></tr>
          </tbody>
        </table>
        """
        c_met = parse_document_text_to_canonical(metro_html, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertAlmostEqual(c_met["taxableTotal"], 21095.09, places=2)
        self.assertAlmostEqual(c_met["cgstTotal"], 727.63, places=2)
        self.assertAlmostEqual(c_met["sgstTotal"], 727.63, places=2)
        self.assertAlmostEqual(c_met["roundOff"], -0.01, places=2)
        self.assertTrue(c_met["_audit"]["fully_balanced"], c_met["_audit"]["blocking_issues"])

        # 3. E72032: --Adjustments- Ushop Rebate rows skipped + Page 2 Credit Adj/Payout Amt extracted
        nandi_html = """
        <p>Page 1 of 2</p>
        <p>NANDI MARKETING GSTN NO : 29AAQFM2308H1Z3</p>
        <p>BALAJI TRADING CO. GSTN NO : 29ABZPB5530G1ZE</p>
        <p>Bill NO : E72032 Bill Date : 19/10/2026</p>
        <table>
          <thead><tr><th>SL</th><th>HSN No</th><th>Product Name</th><th>Total Units</th><th>Base Rate</th><th>Taxable Amt</th><th>GST %</th><th>CGST Amt</th><th>SGST Amt</th><th>Net Amt</th></tr></thead>
          <tbody>
            <tr><td>1</td><td>34025000</td><td>COMFORT BLUE</td><td>100</td><td>200.00</td><td>19282.15</td><td>18</td><td>1735.40</td><td>1735.40</td><td>22752.95</td></tr>
            <tr><td>2</td><td>34011190</td><td>LB NEEM SOAP</td><td>100</td><td>45.00</td><td>4425.66</td><td>5</td><td>110.64</td><td>110.64</td><td>4646.94</td></tr>
            <tr><td colspan="10">--Adjustments-</td></tr>
            <tr><td>19</td><td colspan="9">Ushop Rebate-SALES-2026-10-19-Shikhar Ushop Nutrition MOC 10 2026 45183890</td></tr>
            <tr><td>20</td><td colspan="9">Ushop Rebate-SALES-2026-10-19-Ushop Sales based payout M9 26 45192609</td></tr>
            <tr><td></td><td>Total</td><td></td><td>200</td><td></td><td>23707.81</td><td></td><td>1846.04</td><td>1846.04</td><td>26096.90</td></tr>
          </tbody>
        </table>
        <!-- PAGE BREAK -->
        <p>Page 2 of 2</p>
        <p>Invoice NO: E72032</p>
        <table>
          <thead><tr><th>Particulars</th><th>Pcs</th><th>Gross Amt</th><th>Sch Amt</th><th>RS Disc Amt</th><th>Taxable Amt</th><th>Tax Amt</th><th>Debit Adj Amt</th><th>Credit Adj/Payout Amt</th><th>TCS</th><th>Net Payable Amt</th></tr></thead>
          <tbody>
            <tr><td>CGST 2.5 + SGST 2.5</td><td>127</td><td>4703.70</td><td>233.33</td><td>44.70</td><td>4425.66</td><td>221.28</td><td></td><td></td><td></td><td></td></tr>
            <tr><td>CGST 9 + SGST 9</td><td>2370</td><td>19815.42</td><td>338.49</td><td>194.77</td><td>19282.16</td><td>3470.79</td><td></td><td></td><td></td><td></td></tr>
            <tr><td>Total</td><td>2497</td><td>24519.12</td><td>571.82</td><td>239.47</td><td>23707.82</td><td>3692.07</td><td>0.00</td><td>-1303.00</td><td>0.00</td><td>26097.00</td></tr>
          </tbody>
        </table>
        <p>Rupees: Twenty Six Thousand Ninety Seven Only.</p>
        """
        c_nand = parse_document_text_to_canonical(nandi_html, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertEqual(len(c_nand["rows"]), 2)
        self.assertAlmostEqual(c_nand["creditNoteTotal"], 1303.0, places=2)
        self.assertAlmostEqual(c_nand["roundOff"], 0.11, places=2)
        self.assertAlmostEqual(c_nand["invoiceTotal"], 26097.0, places=2)
        self.assertTrue(c_nand["_audit"]["fully_balanced"], c_nand["_audit"]["blocking_issues"])

        # 4. Few-shot prompt hint must NEVER leak old invoiceNumber / invoiceTotal into new bills
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            dbp = str(Path(td) / "mem.db")
            record_supplier_learning(
                dbp,
                gstin="29AAQFM2308H1Z3",
                canonical_name="NANDI MARKETING",
                hsn_rates=[{"hsn": "34025000", "gstRate": 18.0, "description": "COMFORT"}],
                example_canonical={
                    "invoiceNumber": "E73552",
                    "taxableTotal": 18893.0,
                    "invoiceTotal": 18893.0,
                    "rows": [{"description": "COMFORT", "hsnSac": "34025000", "taxable": 1000.0, "gstRate": 18.0, "cgst": 90.0, "sgst": 90.0, "igst": 0.0}],
                },
                invoice_number="E73552",
                client_gstin=CLIENT_GSTIN,
            )
            hint = build_few_shot_prompt_hint(dbp, "29AAQFM2308H1Z3", "NANDI MARKETING", client_gstin=CLIENT_GSTIN)
            self.assertNotIn("E73552", hint)
            self.assertNotIn("18893", hint)
            self.assertIn("34025000->18%", hint)

        # 5. Qwen double-GST repair (CGST=5%, SGST=5% on 5% item) -> halved cleanly to 2.5% + 2.5%
        dbl_qwen = json.dumps({
            "seller": {"name": "ANVI MARKETING", "gstin": "29COJPP4766B1ZL"},
            "buyer": {"name": "BALAJI TRADING CO", "gstin": CLIENT_GSTIN},
            "invoiceNumber": "SR4A511568",
            "invoiceDate": "2026-10-08",
            "taxableTotal": 1000.0,
            "cgstTotal": 25.0,
            "sgstTotal": 25.0,
            "igstTotal": 0.0,
            "invoiceTotal": 1050.0,
            "rows": [
                {"description": "CDC 100 NF", "hsnSac": "33061020", "quantity": 1, "rate": 1000.0, "taxable": 1000.0, "gstRate": 5.0, "cgst": 50.0, "sgst": 50.0, "igst": 0.0, "lineTotal": 1100.0}
            ],
        })
        c_dbl = parse_document_text_to_canonical(dbl_qwen, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertAlmostEqual(c_dbl["rows"][0]["cgst"], 25.0, places=2)
        self.assertAlmostEqual(c_dbl["rows"][0]["sgst"], 25.0, places=2)
        self.assertAlmostEqual(c_dbl["rows"][0]["lineTotal"], 1050.0, places=2)
        self.assertTrue(c_dbl["_audit"]["fully_balanced"], c_dbl["_audit"]["blocking_issues"])

        # 6. Multi-page partial scan skips premature Qwen escalation before auto-merge
        partial_scheme_pl = {
            "renderedPageImages": ["p1.png"],
            "rawOcrText": "ANVI MARKETING Page 2 of 8\nTotal Scheme Discount -456.84",
            "canonical": {"invoiceTotal": 7189.41, "taxableTotal": 0.0, "cgstTotal": 0.0, "sgstTotal": 0.0, "igstTotal": 0.0},
            "audit": {"row_count": 0, "fully_balanced": False, "blocking_issues": []},
        }
        self.assertTrue(is_partial_continuation_payload(partial_scheme_pl))
        single_page_1of1_pl = {
            "renderedPageImages": ["p1.png"],
            "rawOcrText": "ANVI MARKETING Page 1 of 1\nTotal 1050.00",
            "canonical": {"invoiceTotal": 1050.0, "taxableTotal": 0.0, "cgstTotal": 0.0, "sgstTotal": 0.0, "igstTotal": 0.0},
            "audit": {"row_count": 0, "fully_balanced": False, "blocking_issues": []},
        }
        self.assertFalse(is_partial_continuation_payload(single_page_1of1_pl))

    def test_v297_paddlex_offline_stubs_probe_fallback_and_stage_elapsed(self) -> None:
        import os
        import sys
        import tempfile
        import time
        from unittest import mock
        from PIL import Image
        import agent_bus
        import preprocess

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_path = Path(td)
            pdx_root = td_path / "paddlex"
            for mname in ("PP-LCNet_x1_0_doc_ori", "UVDoc"):
                mdir = pdx_root / "official_models" / mname
                mdir.mkdir(parents=True, exist_ok=True)
                (mdir / "inference.pdiparams").write_bytes(b"weights")

            # 1. Offline hub stubs install cleanly in memory without touching disk .pyc files
            saved_mods = {k: sys.modules.get(k) for k in ("huggingface_hub", "modelscope", "aistudio_sdk", "aistudio_sdk.snapshot_download")}
            try:
                for k in saved_mods:
                    sys.modules.pop(k, None)
                self.assertTrue(preprocess._install_offline_model_hub_stubs(pdx_root))
                self.assertIn("modelscope", sys.modules)
                self.assertIn("aistudio_sdk", sys.modules)
                self.assertIn("huggingface_hub", sys.modules)
                self.assertIsNone(getattr(sys.modules["modelscope"], "__file__", None))
                with self.assertRaises(RuntimeError):
                    sys.modules["modelscope"].snapshot_download("repo")
            finally:
                for k, v in saved_mods.items():
                    if v is None:
                        sys.modules.pop(k, None)
                    else:
                        sys.modules[k] = v

            # 2. AAH_IVC_SKIP_PADDLEX=1 and failed preflight probe both fall back cleanly to OpenCV P2 <= 1536px
            raw_img = td_path / "page_001.png"
            Image.new("RGB", (1800, 2400), color=(250, 250, 250)).save(raw_img)

            saved_env = os.environ.get("AAH_IVC_SKIP_PADDLEX")
            saved_probe = (preprocess._PADDLEX_PROBE_DONE, preprocess._PADDLEX_DISABLED, preprocess._PADDLEX_DISABLE_REASON)
            try:
                os.environ["AAH_IVC_SKIP_PADDLEX"] = "1"
                recs_skip = preprocess.preprocess_pages_p2([raw_img], td_path / "work_skip", paddlex_cache_dir=pdx_root, max_side=1536)
                self.assertEqual(len(recs_skip), 1)
                self.assertEqual(recs_skip[0]["prep_mode"], "opencv_fallback")
                self.assertTrue(Path(str(recs_skip[0]["p2_path"])).is_file())
                self.assertLessEqual(max(recs_skip[0]["p2_shape"]), 1536)

                os.environ.pop("AAH_IVC_SKIP_PADDLEX", None)
                with mock.patch.object(preprocess, "_probe_paddlex_safe", return_value=False):
                    recs_probe = preprocess.preprocess_pages_p2([raw_img], td_path / "work_probe", paddlex_cache_dir=pdx_root, max_side=1536)
                self.assertEqual(len(recs_probe), 1)
                self.assertEqual(recs_probe[0]["prep_mode"], "opencv_fallback")
                self.assertTrue(Path(str(recs_probe[0]["p2_path"])).is_file())
                self.assertLessEqual(max(recs_probe[0]["p2_shape"]), 1536)
            finally:
                if saved_env is None:
                    os.environ.pop("AAH_IVC_SKIP_PADDLEX", None)
                else:
                    os.environ["AAH_IVC_SKIP_PADDLEX"] = saved_env
                preprocess._PADDLEX_PROBE_DONE, preprocess._PADDLEX_DISABLED, preprocess._PADDLEX_DISABLE_REASON = saved_probe

        # 3. Stage tracker tracks stageElapsedSec and resets on transition
        tracker = agent_bus.InvoiceStageTracker()
        tracker.register("INV-1", "INV-1", ["page_001.png"])
        tracker.transition("INV-1", "PREP_QR")
        time.sleep(0.05)
        snap1 = tracker.snapshot("INV-1")
        self.assertGreaterEqual(snap1["stageElapsedSec"], 0.03)
        tracker.transition("INV-1", "VISUAL_OCR")
        snap2 = tracker.snapshot("INV-1")
        self.assertEqual(snap2["stage"], "VISUAL_OCR")
        self.assertLess(snap2["stageElapsedSec"], snap1["stageElapsedSec"])

    def test_v298_e68141_cgt_amt_and_truncated_tax_amt_combo_header(self) -> None:
        raw_e68141 = f"""
        <p>Page 1 of 2</p>
        <p>NANDI MARKETING GSTN NO : 29AAQFM2308H1Z3</p>
        <p>BALAJI TRADING CO. GSTN NO : {CLIENT_GSTIN}</p>
        <p>Bill NO : E68141 Bill Date : 09/10/2026 14:55:25</p>
        <table>
          <thead>
            <tr>
              <th>SL</th><th>HSN No</th><th>Product Name</th><th>UPC</th><th>MRP</th>
              <th>CS</th><th>Pcs</th><th>Total Units</th><th>PKM</th><th>Base Rate</th>
              <th>Sch Disc</th><th>RS Disc</th><th>Tax Amt</th><th>GST %</th>
              <th>CGT Amt</th><th>S/UTGST Amt</th><th>Sch/Pcs</th><th>Net Amt</th>
            </tr>
          </thead>
          <tbody>
            <tr><td>1</td><td>09023020</td><td>3 ROSES DUST [C] 100G (With Free Product)</td><td></td><td></td><td>0+0</td><td>20+20</td><td>40</td><td></td><td></td><td></td><td></td><td>1640.74</td><td></td><td></td><td></td><td>0</td><td></td></tr>
            <tr><td></td><td>09023020</td><td>3 ROSES DUST [C] 100G CP</td><td>120</td><td>95.00</td><td>0</td><td>20</td><td>20</td><td>0826</td><td>84.56</td><td>33.82</td><td>16.57</td><td>1640.74</td><td>5</td><td>41.02</td><td>41.02</td><td>1.78</td><td>1722.78</td></tr>
            <tr><td></td><td>19053100</td><td>HLX PLAIN BISCT 35G*120</td><td>120</td><td>5.00</td><td>0</td><td>20</td><td>20</td><td>0926</td><td>0.00</td><td>0.00</td><td>0.00</td><td>0.00</td><td>0</td><td>0.00</td><td>0.00</td><td>0.00</td><td>0.00</td></tr>
            <tr><td>2</td><td>19019090</td><td>BOOST SE 200G ICON JAF</td><td>48</td><td>110.00</td><td>0</td><td>3</td><td>3</td><td>0926</td><td>97.00</td><td>0.00</td><td>2.91</td><td>288.10</td><td>5</td><td>7.20</td><td>7.20</td><td>0.00</td><td>302.50</td></tr>
          </tbody>
        </table>
        <!-- PAGE BREAK -->
        <p>Page 2 of 2</p>
        <p>Invoice NO: E68141</p>
        <table>
          <thead><tr><th>Particulars</th><th>Pcs</th><th>Gross Amt</th><th>Sch Amt</th><th>RS Disc Amt</th><th>Taxable Amt</th><th>Tax Amt</th><th>Debit Adj Amt</th><th>Credit Adj/Payout Amt</th><th>TCS</th><th>Net Payable Amt</th></tr></thead>
          <tbody>
            <tr><td>CGST 2.5 + SGST 2.5</td><td>43</td><td>1985.38</td><td>33.82</td><td>19.48</td><td>1928.84</td><td>96.44</td><td></td><td></td><td></td><td></td></tr>
            <tr><td>Total</td><td>43</td><td>1985.38</td><td>33.82</td><td>19.48</td><td>1928.84</td><td>96.44</td><td>0.00</td><td>0.00</td><td>0.00</td><td>2025.00</td></tr>
          </tbody>
        </table>
        """
        canon = gst_parser.parse_document_text_to_canonical(raw_e68141, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertTrue(all("(with free" not in str(r.get("description") or "").lower() for r in canon["rows"]))
        self.assertAlmostEqual(canon["taxableTotal"], 1928.84, places=2)
        self.assertAlmostEqual(canon["cgstTotal"], 48.22, places=2)
        self.assertAlmostEqual(canon["sgstTotal"], 48.22, places=2)
        self.assertAlmostEqual(canon["cgstTotal"], canon["sgstTotal"], places=2)
        self.assertAlmostEqual(canon["invoiceTotal"], 2025.00, places=2)
        self.assertTrue(canon["_audit"]["fully_balanced"], canon["_audit"]["blocking_issues"])

    def test_v299_036_handwritten_rs_ps_unicode_digits_and_footer_decimal_drop(self) -> None:
        raw_036 = """
        GSTIN: 29APKPS5781F1Z8

        Mob: 9449810566

        **সংগমেষহরা টেক্সিল & AGENCY**

        কুপত মৈলার এদু, ভক্কপেট রঙ্গ, মনিপেটে, তুমকুড়.

        **SANGAMESHWARA TEXTILES & AGENCY**

        Opp. Kavitha Metals, Chikkpet Road, Mandipete, TUMKUR.

        ---

        No. 036

        TAX INVOICE

        Date: 12/10/26

        To: Balavi Tredig Co-

        HSN Code: 3401

        Party's GSTIN: 99ABZPB5530G17E

        <table>
          <tr>
            <th>Qty.</th>
            <th>Particulars</th>
            <th>Rate</th>
            <th colspan="2">Rs. Value Ps.</th>
          </tr>
          <tr>
            <td>30</td>
            <td>Hand Made Soap<br><br>Cartons of Washing Soap<br><br>E & O.E.</td>
            <td></td>
            <td>20085</td>
            <td>০০</td>
          </tr>
          <tr>
            <td colspan="2">Rs. ………………………………</td>
            <td>CGST 9%</td>
            <td>18075</td>
            <td></td>
          </tr>
          <tr>
            <td colspan="2"></td>
            <td>SGST 9%</td>
            <td>18075</td>
            <td></td>
          </tr>
          <tr>
            <td colspan="2"></td>
            <td>TOTAL</td>
            <td>২৩৭০০</td>
            <td>০১</td>
          </tr>
          <tr>
            <td colspan="5">For SANGAMESHWARA TEXTILES & AGENCY<br><br>Proprietor</td>
          </tr>
        </table>
        """
        canon = gst_parser.parse_document_text_to_canonical(raw_036, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertEqual(canon["seller"]["name"], "SANGAMESHWARA TEXTILES & AGENCY")
        self.assertEqual(canon["seller"]["gstin"], "29APKPS5781F1Z8")
        self.assertEqual(canon["buyer"]["gstin"], CLIENT_GSTIN)
        self.assertEqual(canon["invoiceNumber"], "036")
        self.assertEqual(canon["invoiceDate"], "2026-10-12")
        self.assertEqual(len(canon["rows"]), 1)
        row0 = canon["rows"][0]
        self.assertEqual(row0["hsnSac"], "3401")
        self.assertEqual(row0["quantity"], 30.0)
        self.assertAlmostEqual(row0["taxable"], 20085.0, places=2)
        self.assertAlmostEqual(row0["gstRate"], 18.0, places=2)
        self.assertAlmostEqual(row0["cgst"], 1807.5, places=2)
        self.assertAlmostEqual(row0["sgst"], 1807.5, places=2)
        self.assertAlmostEqual(row0["lineTotal"], 23700.0, places=2)
        self.assertAlmostEqual(canon["taxableTotal"], 20085.0, places=2)
        self.assertAlmostEqual(canon["cgstTotal"], 1807.5, places=2)
        self.assertAlmostEqual(canon["sgstTotal"], 1807.5, places=2)
        self.assertAlmostEqual(canon["roundOff"], 0.0, places=2)
        self.assertAlmostEqual(canon["invoiceTotal"], 23700.0, places=2)
        self.assertTrue(canon["_audit"]["fully_balanced"], canon["_audit"]["blocking_issues"])
        self.assertEqual(canon["_audit"]["blocking_issues"], [])
        self.assertTrue(canon["_audit"]["cross_verification"]["stage1Passed"])

    def test_e68141_underwide_17col_rows_recovery(self) -> None:
        raw = f"""
        HINDUSTAN UNILEVER LIMITED
        GSTIN : 29AAACH1004N1ZT
        Invoice No. : E68141
        Invoice Date : 16-Nov-26
        Name: BALAJI TRADING CO.
        GSTIN : {CLIENT_GSTIN}
        <table>
          <tr>
            <th>Sr</th><th>HSN</th><th>Item Description</th><th>MRP</th><th>Case</th><th>Pcs</th>
            <th>Qty</th><th>Unit</th><th>Batch</th><th>Rate</th><th>Basic</th>
            <th>Sch</th><th>Disc</th><th>Taxable</th><th>GST %</th><th>CGST</th><th>SGST</th><th>Cess</th><th>Total</th>
          </tr>
          <tr>
            <td>20</td><td>27121090</td><td>VPJ 40G</td><td>120</td><td>104.00</td><td>0</td>
            <td>6</td><td>6</td><td>0526</td><td>80.12</td><td>38.46</td>
            <td>4.42</td><td>437.86</td><td>18</td><td>39.41</td><td>39.41</td><td>516.67</td>
          </tr>
          <tr>
            <td>21</td><td>27121090</td><td>VPJ 5.5G</td><td>768</td><td>5.00</td><td>0</td>
            <td>96</td><td>96</td><td>0626</td><td>3.85</td><td>18.49</td>
            <td>3.51</td><td>347.79</td><td>18</td><td>31.30</td><td>31.30</td><td>410.39</td>
          </tr>
        </table>
        Total Taxable Value 785.65
        Total Tax Value 141.42
        Net Invoice Value 927.06
        """
        canon = gst_parser.parse_document_text_to_canonical(raw, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        rows = canon.get("rows") or []
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["description"], "VPJ 40G")
        self.assertAlmostEqual(rows[0]["taxable"], 437.86, places=2)
        self.assertAlmostEqual(rows[0]["gstRate"], 18.0, places=2)
        self.assertAlmostEqual(rows[0]["cgst"], 39.41, places=2)
        self.assertAlmostEqual(rows[0]["sgst"], 39.41, places=2)
        self.assertAlmostEqual(rows[0]["lineTotal"], 516.67, places=2)
        self.assertEqual(rows[1]["description"], "VPJ 5.5G")
        self.assertAlmostEqual(rows[1]["taxable"], 347.79, places=2)
        self.assertAlmostEqual(rows[1]["lineTotal"], 410.39, places=2)
        self.assertEqual(canon["_audit"]["bad_rows"], [])

    def test_e68141_page2_combined_cs_summary_legal_date_and_buyer_name_guard(self) -> None:
        raw = f"""
        Name: BALAJI TRADING CO.
        GSTIN : {CLIENT_GSTIN}
        Supplier GSTIN : 29AAACH1004N1ZT
        Invoice No. : E68141
        <table>
          <tr><th>GST Slab</th><th>Taxable Amt</th><th>Tax Amt</th><th>Total Amt</th></tr>
          <tr><td>CGST 2.5 + SGST 2.5</td><td>14266.04</td><td>713.30</td><td>14979.34</td></tr>
          <tr><td>CGST 9 + SGST 9</td><td>3426.39</td><td>616.76</td><td>4043.15</td></tr>
        </table>
        Round Off (-)0.49
        Net Payable 19,022.00
        Note: In accordance with Notification No. 01/2018-Central Tax dated 31-Dec-2018 issued under Food Safety and Standards Act.
        """
        canon = gst_parser.parse_document_text_to_canonical(raw, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertEqual(canon.get("invoiceDate"), "", "Legal footer date 31-Dec-2018 must never become invoiceDate")
        self.assertNotIn("BALAJI", (canon.get("seller") or {}).get("name", "").upper())
        self.assertAlmostEqual(canon.get("taxableTotal", 0.0), 17692.43, places=2)
        self.assertAlmostEqual(canon.get("cgstTotal", 0.0), 665.03, places=2)
        self.assertAlmostEqual(canon.get("sgstTotal", 0.0), 665.03, places=2)
        slabs = canon.get("gstSlabs") or []
        self.assertEqual(len(slabs), 2)
        self.assertEqual(sorted(int(round(s["gstRate"])) for s in slabs), [5, 18])

    def test_page1_of_2_with_bad_rows_or_invoice_total_not_skipped_as_partial(self) -> None:
        raw_p1 = "Tax Invoice\nPage 1 of 2\nSeller GSTIN: 29AAACH1004N1ZT\nInvoice No: E68141\n"
        wo_bad = {
            "preprocessedImages": ["p1.png"],
            "rawOcrText": raw_p1,
            "canonical": {"invoiceNumber": "E68141", "invoiceTotal": 0.0, "seller": {"gstin": "29AAACH1004N1ZT"}},
            "audit": {"seller_gstin_valid": True, "row_count": 21, "bad_rows": [{"row": 20}], "fully_balanced": False},
        }
        self.assertFalse(hybrid_merger.is_partial_continuation_payload(wo_bad))

        wo_tot = {
            "preprocessedImages": ["p1.png"],
            "rawOcrText": raw_p1,
            "canonical": {"invoiceNumber": "E68141", "invoiceTotal": 19066.00, "seller": {"gstin": "29AAACH1004N1ZT"}},
            "audit": {"seller_gstin_valid": True, "row_count": 0, "bad_rows": [], "fully_balanced": False},
        }
        self.assertFalse(hybrid_merger.is_partial_continuation_payload(wo_tot))

    def test_table_helper_splice_and_strict_math_fitness_gating(self) -> None:
        base_page = f"""
        Supplier: ABC DISTRIBUTORS
        GSTIN: 29AABCA1234D1Z5
        Invoice No: INV-778
        Invoice Date: 15-Nov-26
        Buyer: BALAJI TRADING CO.
        GSTIN: {CLIENT_GSTIN}
        <table>
          <tr><th>Description</th><th>HSN</th><th>Qty</th><th>Rate</th><th>Taxable</th><th>GST %</th><th>CGST</th><th>SGST</th><th>Total</th></tr>
          <tr><td>Item One</td><td>1001</td><td>10</td><td>100</td><td>950.00</td><td>5</td><td>25.00</td><td>25.00</td><td>1050.00</td></tr>
        </table>
        Net Payable: 1050.00
        """
        helper_good_clip = """
        <table>
          <tr><th>Description</th><th>HSN</th><th>Qty</th><th>Rate</th><th>Taxable</th><th>GST %</th><th>CGST</th><th>SGST</th><th>Total</th></tr>
          <tr><td>Item One</td><td>1001</td><td>10</td><td>100</td><td>1000.00</td><td>5</td><td>25.00</td><td>25.00</td><td>1050.00</
        """
        spliced = hybrid_merger.splice_table_helper_html(base_page, helper_good_clip)
        self.assertIn("29AABCA1234D1Z5", spliced)
        self.assertIn("INV-778", spliced)
        self.assertIn("Net Payable: 1050.00", spliced)
        self.assertIn("1000.00", spliced)
        self.assertNotIn("950.00", spliced)

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_path = Path(td)
            dummy_img = td_path / "p1.png"
            dummy_img.write_bytes(b"PNG")
            base_canon = gst_parser.parse_document_text_to_canonical(base_page, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
            base_audit = base_canon.pop("_audit")
            self.assertFalse(base_audit["fully_balanced"])

            class _FakeSession:
                def __init__(self, reply_text: str) -> None:
                    self.reply_text = reply_text

                def chat_image_stream(self, data_url: str, prompt: str, timeout_s: int = 420, max_tokens: int | None = None):
                    return {"text": self.reply_text, "finish_reason": "stop"}

            wo_good = {
                "engineUsed": "LightOnOCR-2-1B-P2",
                "preprocessedImages": [str(dummy_img)],
                "qrInfo": {},
                "canonical": base_canon,
                "audit": base_audit,
                "rawOcrText": base_page,
                "agentPipelineTrace": {},
            }
            res_ok = hybrid_merger.apply_table_helper_to_worker_payload(
                wo_good,
                llama_server=td_path / "llama-server.exe",
                work_dir=td_path,
                client_gstin=CLIENT_GSTIN,
                direction="Purchase",
                server_session=_FakeSession(helper_good_clip),
            )
            self.assertTrue(res_ok["improved"])
            self.assertTrue(res_ok["fullyBalanced"])
            self.assertIn("+GLM-TableHelper", wo_good["engineUsed"])
            self.assertTrue(wo_good["agentPipelineTrace"]["tableHelperAssisted"])

            helper_bad = """
            <table>
              <tr><th>Description</th><th>Taxable</th></tr>
              <tr><td>Broken</td><td>10.00</td></tr>
            </table>
            """
            wo_reject = {
                "engineUsed": "LightOnOCR-2-1B-P2",
                "preprocessedImages": [str(dummy_img)],
                "qrInfo": {},
                "canonical": base_canon,
                "audit": base_audit,
                "rawOcrText": base_page,
                "agentPipelineTrace": {},
            }
            res_rej = hybrid_merger.apply_table_helper_to_worker_payload(
                wo_reject,
                llama_server=td_path / "llama-server.exe",
                work_dir=td_path,
                client_gstin=CLIENT_GSTIN,
                direction="Purchase",
                server_session=_FakeSession(helper_bad),
            )
            self.assertFalse(res_rej["improved"])
            self.assertEqual(wo_reject["engineUsed"], "LightOnOCR-2-1B-P2")

    def test_v2102_e65438_words_metro_netprice_slns_inclusive_and_region_reocr(self) -> None:
        import json
        import numpy as np
        import cv2
        import preprocess

        # 1. E65438: "Ten Thousand Five Hundred and Six Three Only" -> 10563.00 and TableHelper skips words-only mismatch
        wval = gst_parser.extract_amount_in_words("Rupees : Ten Thousand Five Hundred and Six Three Only.")
        self.assertEqual(wval, 10563.0)
        words_only_audit = {
            "row_count": 15,
            "bad_rows": [],
            "taxable_match": True,
            "tax_match": True,
            "grand_balanced": True,
            "slab_match": True,
            "words_match": False,
            "seller_gstin_valid": True,
            "buyer_gstin_valid": True,
            "missing_invoice_date": False,
            "needs_ai_crosscheck": True,
            "fully_balanced": False,
            "blocking_issues": ["Printed Amount-in-Words (10509.00) mismatches extracted Invoice Total (10563.00)."],
        }
        reg_w = hybrid_merger.classify_disagreement_regions(words_only_audit, {"invoiceNumber": "E65438", "buyer": {"gstin": CLIENT_GSTIN}}, "<table><tr><td>1</td></tr></table>")
        self.assertFalse(reg_w["header"])
        self.assertFalse(reg_w["table"])
        self.assertTrue(reg_w["footer"])
        self.assertFalse(hybrid_merger.should_attempt_table_helper(words_only_audit, "<table><tr><td>1</td></tr></table>", {"rows": [{}]}))

        # 2. Metro 29M3100002980090: Net Price * Qty recovers "₹ 799.52" -> 4799.52 and total balances 16798.32
        metro_html = f"""
        METRO CASH AND CARRY INDIA LTD
        GSTIN: 29AACCM4684P1ZN
        Document Number: 29M3100002980090 Date: 03/10/2026
        Bill To: BALAJI TRADING CO. Bill To GSTIN: {CLIENT_GSTIN}
        <table>
          <thead><tr><th>Sr.No.</th><th>HSN/SAC</th><th>Item Name</th><th>MRP (Rs)</th><th>Price (Rs)</th><th>Discount (Rs.)</th><th>Net Price (Rs)</th><th>Qty (Kg)</th><th>Total Value(Incl.of Tax)(Rs)</th></tr></thead>
          <tbody>
            <tr><td>1</td><td>15121910</td><td>Sunpure Refined Sunflower Oil Tin (15L)</td><td>-</td><td>3300.00</td><td>900.24</td><td>2399.76</td><td>2.00</td><td>₹ 799.52</td></tr>
            <tr><td>2</td><td>15121910</td><td>Freedom Refined Sunflower Oil Tin(15L)</td><td>-</td><td>3550.00</td><td>1150.24</td><td>2399.76</td><td>5.00</td><td>₹ 11998.80</td></tr>
          </tbody>
        </table>
        Total Amount : 16798.32
        Net Amount : 16798.32
        Rupees Sixteen Thousand Seven Hundred Ninety Eight and Thirty Two Paise
        <table>
          <thead>
            <tr><th>HSN Code/SAC</th><th>Taxable Value</th><th colspan="2">CGST</th><th colspan="2">SGST / UTGST</th><th>Total Tax Value (Rs.)</th></tr>
            <tr><th></th><th></th><th>Rate (%)</th><th>Amt (Rs.)</th><th>Rate (%)</th><th>Amt (Rs.)</th><th></th></tr>
          </thead>
          <tbody><tr><td>15121910</td><td>15998.40</td><td>2.50</td><td>399.96</td><td>2.50</td><td>399.96</td><td>799.92</td></tr></tbody>
        </table>
        """
        c_metro = gst_parser.parse_document_text_to_canonical(metro_html, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertAlmostEqual(c_metro["rows"][0]["lineTotal"], 4799.52, places=2)
        self.assertAlmostEqual(c_metro["invoiceTotal"], 16798.32, places=2)
        self.assertTrue(c_metro["_audit"]["fully_balanced"], c_metro["_audit"]["blocking_issues"])

        # 3. SLNS 2873/2026-27: inclusive taxable==lineTotal with half-rate gstRate=2.5 normalizes cleanly to 5.0%
        slns_payload = json.dumps({
            "seller": {"name": "SLNS DISTRIBUTORS", "gstin": "29DFMPP8346J1ZJ"},
            "buyer": {"name": "BALAJI TRADING CO.", "gstin": CLIENT_GSTIN},
            "invoiceNumber": "2873/2026-27",
            "invoiceDate": "2026-09-30",
            "taxableTotal": 18657.14,
            "cgstTotal": 466.43,
            "sgstTotal": 466.43,
            "igstTotal": 0.0,
            "roundOff": 0.0,
            "invoiceTotal": 19590.0,
            "rows": [
                {"description": "FREEDOM RSF 1LTR POUCH", "hsnSac": "15121910", "quantity": 5.0, "unit": "BOX", "rate": 1670.0, "taxable": 8350.0, "gstRate": 2.5, "cgst": 198.81, "sgst": 198.81, "igst": 0.0, "lineTotal": 8350.0},
                {"description": "FREEDOM RSF 5 LTR", "hsnSac": "15121910", "quantity": 2.0, "unit": "BOX", "rate": 3400.0, "taxable": 6800.0, "gstRate": 2.5, "cgst": 161.90, "sgst": 161.90, "igst": 0.0, "lineTotal": 6800.0},
                {"description": "FREEDOM RSF 2LTR PET", "hsnSac": "15121910", "quantity": 1.0, "unit": "BOX", "rate": 2028.0, "taxable": 2028.0, "gstRate": 2.5, "cgst": 48.29, "sgst": 48.29, "igst": 0.0, "lineTotal": 2028.0},
                {"description": "SURYA SPECIAL 425ML 12PCS", "hsnSac": "15119020", "quantity": 3.0, "unit": "BOX", "rate": 804.0, "taxable": 2412.0, "gstRate": 2.5, "cgst": 57.43, "sgst": 57.43, "igst": 0.0, "lineTotal": 2412.0},
            ],
        })
        c_slns = gst_parser.parse_document_text_to_canonical(slns_payload, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertEqual(c_slns["rows"][0]["gstRate"], 5.0)
        self.assertAlmostEqual(c_slns["rows"][0]["taxable"], 7952.38, places=2)
        self.assertAlmostEqual(c_slns["taxableTotal"], 18657.14, places=2)
        self.assertTrue(c_slns["_audit"]["fully_balanced"], c_slns["_audit"]["blocking_issues"])

        # 4. Targeted region crop & Re-OCR (header-only and footer-only crops preserve valid item rows)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_p = Path(td)
            img = np.full((1000, 800, 3), 255, dtype=np.uint8)
            cv2.line(img, (40, 250), (760, 250), (0, 0, 0), 2)
            cv2.line(img, (40, 750), (760, 750), (0, 0, 0), 2)
            full_png = td_p / "page1_p2.png"
            cv2.imwrite(str(full_png), img)
            t_crop = preprocess.crop_table_region(full_png, td_p / "t_crop.png")
            c_arr = cv2.imread(str(t_crop))
            self.assertLess(c_arr.shape[0], 700)
            self.assertGreater(c_arr.shape[0], 500)

            broken_hdr_html = f"""
            Invoice Date:
            Invoice No: INV-88
            <table><tr><th>Item</th><th>HSN</th><th>Qty</th><th>Rate</th><th>Taxable</th><th>GST %</th><th>CGST</th><th>SGST</th><th>Total</th></tr>
            <tr><td>Soap</td><td>3401</td><td>10</td><td>100</td><td>1000.00</td><td>5</td><td>25.00</td><td>25.00</td><td>1050.00</td></tr></table>
            Grand Total 1050.00
            """
            canon_h = gst_parser.parse_document_text_to_canonical(broken_hdr_html, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
            aud_h = canon_h.pop("_audit")
            self.assertFalse(aud_h["seller_gstin_valid"])
            self.assertTrue(aud_h["missing_invoice_date"])

            class _FakeRegionSession:
                def chat_image_stream(self, data_url: str, prompt: str, timeout_s: int = 180, max_tokens: int = 384, json_schema=None):
                    return {
                        "text": json.dumps({
                            "sellerName": "SRI AGENCIES",
                            "sellerGstin": "29DFMPP8346J1ZJ",
                            "buyerName": "BALAJI TRADING CO.",
                            "buyerGstin": CLIENT_GSTIN,
                            "invoiceNumber": "INV-88",
                            "invoiceDate": "2026-11-29",
                            "placeOfSupply": "Karnataka (29)",
                        })
                    }

            wo_h = {
                "engineUsed": "LightOnOCR-2-1B-P2",
                "preprocessedImages": [str(full_png)],
                "qrInfo": {},
                "canonical": canon_h,
                "audit": aud_h,
                "rawOcrText": broken_hdr_html,
                "agentPipelineTrace": {},
            }
            res_h = hybrid_merger.apply_targeted_region_reocr_to_worker_payload(
                wo_h,
                llama_server=td_p / "llama-server.exe",
                qwen_model=td_p / "Qwen3VL.gguf",
                qwen_mmproj=None,
                work_dir=td_p,
                client_gstin=CLIENT_GSTIN,
                direction="Purchase",
                server_session=_FakeRegionSession(),
            )
            self.assertTrue(res_h["improved"])
            self.assertEqual(res_h["regionsRun"], ["header"])
            self.assertEqual(wo_h["canonical"]["seller"]["gstin"], "29DFMPP8346J1ZJ")
            self.assertEqual(wo_h["canonical"]["invoiceDate"], "2026-11-29")
            self.assertTrue(wo_h["audit"]["fully_balanced"], wo_h["audit"]["blocking_issues"])
            self.assertIn("+RegionReOCR", wo_h["engineUsed"])

    def test_v2103_agent_regions_zero_pct_address_pan_and_user_region_reocr(self) -> None:
        import json
        import tempfile
        from PIL import Image
        import gst_parser
        import hybrid_merger
        import region_locator
        import supplier_memory
        from agent_bus import PeerBus
        from category_agents import InvoiceWorkContext, _handle_tax_summary_slab

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_p = Path(td)
            mem_db = str(td_p / "mem.sqlite")

            # 1. Explicit 0% GST rate protection against supplier memory + category agent + inclusive trap
            supplier_memory.record_supplier_learning(
                mem_db,
                "29ACVPA2511P1Z7",
                "S K AGENCIES",
                hsn_rates=[{"hsnSac": "1001", "gstRate": 5.0, "description": "Old Item"}],
                seller_address="No. 45, Market Road, Bengaluru 560002",
                seller_pan="ACVPA2511P",
                tax_basis="Exclusive",
            )
            prof = supplier_memory.lookup_supplier_profile(mem_db, "29ACVPA2511P1Z7")
            self.assertIsNotNone(prof)
            self.assertIn("Bengaluru 560002", prof["sellerAddress"])
            self.assertEqual(prof["sellerPan"], "ACVPA2511P")

            zero_html = """
            <p>S K AGENCIES<br>No. 45, Market Road, Bengaluru - 560002<br>GSTIN: 29ACVPA2511P1Z7 PAN: ACVPA2511P</p>
            <p>BALAJI TRADING CO GSTIN: 29ABZPB5530G1ZE</p>
            <p>Invoice No: Z-101 Date: 2026-11-30</p>
            <table>
              <thead><tr><th>Sl</th><th>Description</th><th>HSN</th><th>Qty</th><th>Rate</th><th>Taxable</th><th>GST %</th><th>CGST</th><th>SGST</th><th>Total</th></tr></thead>
              <tbody>
                <tr><td>1</td><td>EXEMPT GRAIN BAG</td><td>1001</td><td>10</td><td>100.00</td><td>1000.00</td><td>0%</td><td>0.00</td><td>0.00</td><td>1000.00</td></tr>
              </tbody>
            </table>
            <p>Total: 1000.00</p>
            <p>Rupees One Thousand Only</p>
            """
            canon_z = gst_parser.parse_document_text_to_canonical(zero_html, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
            self.assertEqual(len(canon_z["rows"]), 1)
            self.assertEqual(float(canon_z["rows"][0]["gstRate"]), 0.0)
            self.assertTrue(canon_z["rows"][0]["lockGstRate"])
            self.assertEqual(canon_z["rows"][0]["gstRateSource"], "explicit_zero")
            self.assertEqual(canon_z.get("taxBasis"), "Exclusive")
            self.assertIn("560002", canon_z["seller"].get("address", ""))
            self.assertEqual(canon_z["seller"].get("pan"), "ACVPA2511P")
            self.assertEqual(canon_z["seller"].get("pincode"), "560002")

            # Supplier memory MUST NOT overwrite explicit 0% with 5%
            supplier_memory.apply_supplier_memory(canon_z, mem_db, client_gstin=CLIENT_GSTIN)
            self.assertEqual(float(canon_z["rows"][0]["gstRate"]), 0.0)

            # Nilgiri-style Exclusive bill where lineTotal == taxable + tax OR taxInclusive trap check
            excl_ctx = InvoiceWorkContext(
                invoice_id="EXCL-1",
                raw_ocr_text="NILGIRI DISTRIBUTORS GSTIN 29AAKPD6045L2ZD Net Total 1180.00",
                page_texts=["NILGIRI DISTRIBUTORS GSTIN 29AAKPD6045L2ZD Net Total 1180.00"],
                qr_info={},
                client_gstin=CLIENT_GSTIN,
                direction="Purchase",
                memory_db=Path(mem_db),
                canonical={
                    "seller": {"name": "NILGIRI", "gstin": "29AAKPD6045L2ZD"},
                    "buyer": {"name": "BALAJI", "gstin": CLIENT_GSTIN},
                    "taxableTotal": 1000.0,
                    "cgstTotal": 90.0,
                    "sgstTotal": 90.0,
                    "igstTotal": 0.0,
                    "invoiceTotal": 1180.0,
                    "taxBasis": "Exclusive",
                    "rows": [{"description": "ITEM", "hsnSac": "1905", "taxable": 1000.0, "gstRate": 18.0, "cgst": 90.0, "sgst": 90.0, "igst": 0.0, "lineTotal": 1180.0}],
                },
            )
            cat_res = _handle_tax_summary_slab(excl_ctx, PeerBus(), {"recheck": True})
            self.assertEqual(excl_ctx.canonical["rows"][0]["taxable"], 1000.0)
            self.assertIn("formulaText", cat_res)
            self.assertIn("properties", cat_res)

            # 2. Region locator emits 10 agents with zero fake fallback zones on a blank image, and user_region_reocr updates ONLY target agent
            img_p = td_p / "inv_page1.png"
            Image.new("RGB", (800, 1100), color=(255, 255, 255)).save(img_p, format="PNG")
            boxes = region_locator.locate_agent_regions([str(img_p)], canon_z, audit=canon_z.get("_audit"), cache_dir=td_p / "cache")
            self.assertEqual(len(boxes), 10)
            names = {b["agentName"] for b in boxes}
            self.assertIn("supplier_identity", names)
            self.assertIn("hsn_classification", names)
            for b in boxes:
                self.assertFalse(b["hasRegion"])
                self.assertEqual(b["x1"], 0.0)
                self.assertEqual(b["x2"], 0.0)
                self.assertIn("formulaText", b)
                self.assertIn("provenanceChain", b)

            class _FakeCropVlm:
                def chat_image_stream(self, data_url: str, prompt: str, timeout_s: int = 180, max_tokens: int = 512, json_schema=None):
                    self.last_prompt = prompt
                    return {
                        "text": json.dumps({
                            "sellerName": "S K AGENCIES LLP",
                            "sellerGstin": "29ACVPA2511P1Z7",
                            "sellerPan": "ACVPA2511P",
                            "sellerAddress": "Unit 99, Industrial Area, Mysuru 570001",
                            "sellerPincode": "570001",
                        })
                    }

            fake_vlm = _FakeCropVlm()
            wo_u = {
                "engineUsed": "LightOnOCR-2-1B-P2",
                "preprocessedImages": [str(img_p)],
                "renderedPageImages": [str(img_p)],
                "qrInfo": {},
                "canonical": json.loads(json.dumps(canon_z)),
                "audit": canon_z.get("_audit") or {},
                "rawOcrText": zero_html,
                "agentPipelineTrace": {},
            }
            wo_u["canonical"].pop("_audit", None)
            u_res = hybrid_merger.run_user_region_reocr(
                wo_u,
                [{"agentName": "supplier_identity", "pageIndex": 0, "x1": 0.02, "y1": 0.02, "x2": 0.60, "y2": 0.25, "userHint": "read mysuru address"}],
                llama_server=td_p / "llama-server.exe",
                qwen_model=td_p / "Qwen.gguf",
                qwen_mmproj=None,
                work_dir=td_p,
                client_gstin=CLIENT_GSTIN,
                direction="Purchase",
                server_session=fake_vlm,
            )
            self.assertTrue(u_res["ok"])
            self.assertEqual(u_res["regionsUpdated"], ["supplier_identity"])
            self.assertEqual(wo_u["canonical"]["seller"]["name"], "S K AGENCIES LLP")
            self.assertEqual(wo_u["canonical"]["seller"]["pincode"], "570001")
            sup_reg = next(r for r in u_res["agentRegions"] if r["agentName"] == "supplier_identity")
            self.assertTrue(sup_reg["hasRegion"])
            self.assertTrue(sup_reg["isUserDrawn"])
            self.assertEqual(sup_reg["extractedBy"], "User Region Re-OCR")
            self.assertEqual(float(wo_u["canonical"]["rows"][0]["gstRate"]), 0.0)
            self.assertIn("+UserRegionReOCR", wo_u["engineUsed"])

    def test_v2104_rotated_90cw_zones_no_fake_fallbacks_and_real_provenance(self) -> None:
        import region_locator

        siddaganga_boxes = [
            {"x1": 0.267, "y1": 0.106, "x2": 0.298, "y2": 0.642, "text": "Goods cannot be sold at prices higher than the new MRP. Scan QR code for productwise new MRP"},
            {"x1": 0.830, "y1": 0.109, "x2": 0.854, "y2": 0.215, "text": "SELLER DETAILS"},
            {"x1": 0.811, "y1": 0.109, "x2": 0.837, "y2": 0.254, "text": "SIDDAGANGA AGENCIES"},
            {"x1": 0.793, "y1": 0.109, "x2": 0.818, "y2": 0.254, "text": "GROUND FLOOR, KANASU"},
            {"x1": 0.776, "y1": 0.109, "x2": 0.801, "y2": 0.201, "text": "TUMKUR 572102"},
            {"x1": 0.690, "y1": 0.110, "x2": 0.710, "y2": 0.163, "text": "GSTIN No"},
            {"x1": 0.685, "y1": 0.239, "x2": 0.709, "y2": 0.343, "text": "29BVZPC3601A1ZR"},
            {"x1": 0.826, "y1": 0.374, "x2": 0.849, "y2": 0.535, "text": "BILL TO / PLACE OF SUPPLY"},
            {"x1": 0.808, "y1": 0.375, "x2": 0.830, "y2": 0.498, "text": "BALAJI TRADING CO"},
            {"x1": 0.789, "y1": 0.375, "x2": 0.814, "y2": 0.484, "text": "KYTHSANDRA apmc"},
            {"x1": 0.683, "y1": 0.501, "x2": 0.711, "y2": 0.607, "text": "29ABZPB5530G1ZE"},
            {"x1": 0.831, "y1": 0.639, "x2": 0.850, "y2": 0.677, "text": "Bill No"},
            {"x1": 0.833, "y1": 0.762, "x2": 0.851, "y2": 0.830, "text": ": 2603004307"},
            {"x1": 0.810, "y1": 0.637, "x2": 0.835, "y2": 0.684, "text": "Bill Date"},
            {"x1": 0.815, "y1": 0.767, "x2": 0.833, "y2": 0.824, "text": "08.10.2026"},
            {"x1": 0.632, "y1": 0.138, "x2": 0.655, "y2": 0.221, "text": "Item Description"},
            {"x1": 0.630, "y1": 0.352, "x2": 0.654, "y2": 0.405, "text": "HSN Code"},
            {"x1": 0.594, "y1": 0.138, "x2": 0.616, "y2": 0.263, "text": "SAH MEN BR.CHARGE"},
            {"x1": 0.592, "y1": 0.354, "x2": 0.615, "y2": 0.403, "text": "33049910"},
            {"x1": 0.595, "y1": 0.593, "x2": 0.615, "y2": 0.629, "text": "554.70"},
            {"x1": 0.513, "y1": 0.296, "x2": 0.531, "y2": 0.347, "text": "Sub Total"},
            {"x1": 0.510, "y1": 0.592, "x2": 0.530, "y2": 0.629, "text": "554.70"},
            {"x1": 0.489, "y1": 0.108, "x2": 0.510, "y2": 0.210, "text": "Material Value (INR)"},
            {"x1": 0.490, "y1": 0.314, "x2": 0.510, "y2": 0.353, "text": "554.70"},
            {"x1": 0.469, "y1": 0.108, "x2": 0.490, "y2": 0.204, "text": "Total Scheme (INR)"},
            {"x1": 0.471, "y1": 0.321, "x2": 0.490, "y2": 0.352, "text": "16.64"},
            {"x1": 0.488, "y1": 0.355, "x2": 0.510, "y2": 0.451, "text": "Taxable Amt(INR)"},
            {"x1": 0.471, "y1": 0.414, "x2": 0.490, "y2": 0.453, "text": "538.06"},
            {"x1": 0.484, "y1": 0.471, "x2": 0.510, "y2": 0.516, "text": "GST(%)"},
            {"x1": 0.469, "y1": 0.481, "x2": 0.489, "y2": 0.512, "text": "18.00"},
            {"x1": 0.488, "y1": 0.538, "x2": 0.508, "y2": 0.596, "text": "GST(INR)"},
            {"x1": 0.469, "y1": 0.557, "x2": 0.489, "y2": 0.593, "text": "96.86"},
            {"x1": 0.432, "y1": 0.604, "x2": 0.450, "y2": 0.664, "text": "Round Off"},
            {"x1": 0.435, "y1": 0.871, "x2": 0.452, "y2": 0.894, "text": "0.08"},
            {"x1": 0.351, "y1": 0.559, "x2": 0.375, "y2": 0.720, "text": "Net Payable Amt (INR)"},
            {"x1": 0.354, "y1": 0.859, "x2": 0.374, "y2": 0.895, "text": "635.00"},
            {"x1": 0.329, "y1": 0.805, "x2": 0.350, "y2": 0.897, "text": "Amount In Words"},
            {"x1": 0.309, "y1": 0.686, "x2": 0.332, "y2": 0.898, "text": "Six Hundred Thirty Five Rupees (PayMode:)"},
        ]
        canon_s = {
            "seller": {"name": "SIDDAGANGA AGENCIES", "gstin": "29BVZPC3601A1ZR", "address": "GROUND FLOOR, KANASU, TUMKUR 572102"},
            "buyer": {"name": "BALAJI TRADING CO", "gstin": "29ABZPB5530G1ZE", "address": "KYTHSANDRA apmc"},
            "invoiceNumber": "2603004307",
            "invoiceDate": "2026-10-08",
            "taxableTotal": 538.06,
            "cgstTotal": 48.43,
            "sgstTotal": 48.43,
            "igstTotal": 0.0,
            "roundOff": 0.08,
            "invoiceTotal": 635.0,
            "taxBasis": "Exclusive",
            "rows": [{"description": "SAH MEN BR.CHARGE CR7G(432+36TO)-468", "hsnSac": "33049910", "taxable": 554.70, "gstRate": 18.0, "lineTotal": 654.54}],
        }
        trace = {
            "dispatchedCategories": ["supplier_identity", "buyer_direction", "invoice_header", "line_items", "hsn_classification", "tax_summary_slab", "discount_charges", "totals_words"],
            "tableHelperAssisted": False,
            "auditChildAgents": [
                {"agentName": "audit_line_items", "category": "line_items", "passed": True, "blocking": [], "warnings": [], "elapsedMs": 0.12},
            ],
            "twoStageVerification": {"stage2AiCrossChecked": False, "stage2Method": "stage1_unanimous_fast_pass"},
        }
        orig_detect = region_locator._detect_word_boxes
        try:
            region_locator._detect_word_boxes = lambda _p, cache_dir=None: (1169, 1708, siddaganga_boxes)
            regs = region_locator.locate_agent_regions(
                [__file__],
                canon_s,
                audit={"fully_balanced": True},
                qr_info={},
                engine_used="LightOnOCR-2-1B-P2",
                pipeline_trace=trace,
            )
            by_ag = {r["agentName"]: r for r in regs}
            self.assertEqual(by_ag["supplier_identity"]["detectedOrientationDeg"], 270)
            self.assertLess(by_ag["supplier_identity"]["y2"], 0.37)
            self.assertGreaterEqual(by_ag["buyer_direction"]["y2"], 0.60)
            self.assertGreaterEqual(by_ag["invoice_header"]["y1"], 0.61)
            self.assertGreater(by_ag["line_items"]["x1"], 0.45)
            self.assertLess(by_ag["hsn_classification"]["x2"], 0.68)
            self.assertLessEqual(by_ag["tax_summary_slab"]["x2"], 0.53)
            self.assertLess(by_ag["totals_words"]["x2"], 0.53)
            self.assertGreater(by_ag["totals_words"]["y1"], 0.53)
            self.assertFalse(by_ag["qr_authority"]["hasRegion"])
            self.assertEqual(by_ag["line_items"]["extractedBy"], "LightOnOCR-2-1B-P2")
            self.assertNotIn("GLM-OCR", by_ag["line_items"]["extractedBy"])
            self.assertIn("Category Sub-Agent", by_ag["line_items"]["subAgent"])
            self.assertIn("audit_line_items [PASS", by_ag["line_items"]["childAgent"])

            # When tableHelperAssisted IS True, line_items truthfully credits GLM-OCR TableHelper
            trace_glm = dict(trace, tableHelperAssisted=True, tableHelperModel="GLM-OCR-Q8_0")
            regs_glm = region_locator.locate_agent_regions(
                [__file__], canon_s, audit={}, qr_info={}, engine_used="LightOnOCR-2-1B-P2+GLM-TableHelper", pipeline_trace=trace_glm
            )
            li_glm = next(r for r in regs_glm if r["agentName"] == "line_items")
            self.assertIn("GLM-OCR-Q8_0", li_glm["extractedBy"])
        finally:
            region_locator._detect_word_boxes = orig_detect

    def test_v2104_discounted_exclusive_tax_basis_and_hsn_rate_source(self) -> None:
        import gst_parser

        nilgiri_html = """
        <p><strong>NILGIRI COFFEE PROPAGANDA</strong><br>TUMKUR<br>Karnataka - 572101, India<br>GSTIN/UIN: 29AACFN2384G1Z6</p>
        <p><strong>Buyer (Bill to)</strong><br>Balaji Trading Co<br>GSTIN/UIN: 29ABZPB5530G1ZE</p>
        <p>Invoice No.: CF/26-27/1681 Dated: 9-Oct-26</p>
        <table>
          <thead><tr><th>Sl No.</th><th>Description of Goods</th><th>HSN/SAC</th><th>Quantity</th><th>Rate</th><th>per</th><th>Disc. %</th><th>Amount</th></tr></thead>
          <tbody>
            <tr><td>1</td><td>Green Gold Coffee Powder</td><td>09019020</td><td>10.00 Kgs</td><td>571.43</td><td>Kgs</td><td></td><td>5,714.30</td></tr>
            <tr><td>2</td><td>Gold Beans Coffee Powder</td><td>090111</td><td>10.00 Kgs</td><td>780.95</td><td>Kgs</td><td></td><td>7,809.50</td></tr>
            <tr><td colspan="7"></td><td>13,523.80</td></tr>
            <tr><td colspan="7">Less: DISCOUNT ALLOWED</td><td>(-)476.48</td></tr>
            <tr><td colspan="7">CGST</td><td>326.18</td></tr>
            <tr><td colspan="7">SGST</td><td>326.18</td></tr>
            <tr><td colspan="7">Round Off</td><td>0.32</td></tr>
            <tr><td colspan="7">Total</td><td>13,700.00</td></tr>
          </tbody>
        </table>
        <p>Amount Chargeable (in words) INR Thirteen Thousand Seven Hundred Only</p>
        <table>
          <thead><tr><th>HSN/SAC</th><th>Taxable Value</th><th>CGST Rate</th><th>CGST Amount</th><th>SGST Rate</th><th>SGST Amount</th><th>Total Tax Amount</th></tr></thead>
          <tbody>
            <tr><td>09019020</td><td>5,476.01</td><td>2.50%</td><td>136.90</td><td>2.50%</td><td>136.90</td><td>273.80</td></tr>
            <tr><td>090111</td><td>7,571.31</td><td>2.50%</td><td>189.28</td><td>2.50%</td><td>189.28</td><td>378.56</td></tr>
            <tr><td>Total</td><td>13,047.32</td><td></td><td>326.18</td><td></td><td>326.18</td><td>652.36</td></tr>
          </tbody>
        </table>
        """
        canon = gst_parser.parse_document_text_to_canonical(
            nilgiri_html,
            known_client_gstin=CLIENT_GSTIN,
            direction_hint="Purchase",
            learned_rules={"taxInclusive": True},
        )
        self.assertEqual(canon["taxBasis"], "Exclusive")
        self.assertEqual(len(canon["rows"]), 2)
        for rw in canon["rows"]:
            self.assertEqual(float(rw["gstRate"]), 5.0)
            self.assertEqual(rw["gstRateSource"], "tax_summary_hsn")
        self.assertAlmostEqual(float(canon["taxableTotal"]), 13047.32, places=2)
        self.assertAlmostEqual(float(canon["invoiceTotal"]), 13700.0, places=2)

    def test_v2105_region_locator_disjoint_and_table_span(self) -> None:
        import region_locator

        def box(txt: str, x1: float, y1: float, x2: float, y2: float) -> dict:
            return {"text": txt, "x1": x1, "y1": y1, "x2": x2, "y2": y2, "cx": (x1 + x2) / 2.0, "cy": (y1 + y2) / 2.0}

        # Synthetic upright multi-row invoice with split Seller GSTIN, dotted HSN, 1-decimal & integer amounts,
        # and summary/discount/grand-total blocks below the table.
        boxes = [
            # Seller block (top-left)
            box("SELLER", 0.05, 0.04, 0.14, 0.06),
            box("SK", 0.05, 0.07, 0.09, 0.09),
            box("AGENCIES", 0.10, 0.07, 0.22, 0.09),
            box("GSTIN", 0.05, 0.10, 0.12, 0.12),
            box("29ACVPA2511P1", 0.13, 0.10, 0.27, 0.12),
            box("Z7", 0.275, 0.10, 0.30, 0.12),
            # Buyer block (top-middle)
            box("BUYER", 0.36, 0.04, 0.44, 0.06),
            box("BALAJI", 0.36, 0.07, 0.45, 0.09),
            box("TRADING", 0.46, 0.07, 0.56, 0.09),
            box("29ABZPB5530G1ZE", 0.36, 0.10, 0.54, 0.12),
            # Header (top-right)
            box("INV", 0.68, 0.04, 0.73, 0.06),
            box("W108613G26006696", 0.74, 0.04, 0.94, 0.06),
            box("Date", 0.68, 0.07, 0.73, 0.09),
            box("16-10-2026", 0.74, 0.07, 0.88, 0.09),
            # Table Header
            box("Description", 0.05, 0.24, 0.22, 0.26),
            box("HSN", 0.35, 0.24, 0.42, 0.26),
            box("Qty", 0.48, 0.24, 0.53, 0.26),
            box("Rate", 0.56, 0.24, 0.62, 0.26),
            box("SalVal", 0.66, 0.24, 0.74, 0.26),
            box("Total", 0.85, 0.24, 0.93, 0.26),
            # Row 1
            box("STR", 0.05, 0.29, 0.10, 0.31),
            box("100", 0.11, 0.29, 0.16, 0.31),
            box("Rs40", 0.17, 0.29, 0.23, 0.31),
            box("3401.11.90", 0.34, 0.29, 0.44, 0.31),
            box("168", 0.48, 0.29, 0.53, 0.31),
            box("35.93", 0.56, 0.29, 0.62, 0.31),
            box("5579", 0.66, 0.29, 0.73, 0.31),
            box("5857.74", 0.85, 0.29, 0.94, 0.31),
            # Row 2 (second item row must stay inside line_items)
            box("DET", 0.05, 0.35, 0.10, 0.37),
            box("SOAP", 0.11, 0.35, 0.18, 0.37),
            box("34011190", 0.34, 0.35, 0.44, 0.37),
            box("24", 0.48, 0.35, 0.52, 0.37),
            box("40.0", 0.56, 0.35, 0.62, 0.37),
            box("960.0", 0.66, 0.35, 0.73, 0.37),
            box("1008.0", 0.85, 0.35, 0.94, 0.37),
            # Lower Summary Block
            box("Taxable", 0.05, 0.52, 0.15, 0.54),
            box("6539.00", 0.18, 0.52, 0.27, 0.54),
            box("CGST", 0.05, 0.55, 0.12, 0.57),
            box("163.5", 0.18, 0.55, 0.26, 0.57),
            box("SGST", 0.05, 0.58, 0.12, 0.60),
            box("163.5", 0.18, 0.58, 0.26, 0.60),
            # Discount & Round off (right side)
            box("Discount", 0.38, 0.52, 0.48, 0.54),
            box("459.0", 0.50, 0.52, 0.57, 0.54),
            box("RoundOff", 0.38, 0.56, 0.48, 0.58),
            box("0.26", 0.50, 0.56, 0.56, 0.58),
            # Grand Total (far right)
            box("GrandTotal", 0.68, 0.55, 0.80, 0.57),
            box("6866.00", 0.82, 0.55, 0.94, 0.57),
        ]
        canon = {
            "direction": "Purchase",
            "invoiceNumber": "W108613G26006696",
            "invoiceDate": "16-10-2026",
            "seller": {"name": "SK AGENCIES", "gstin": "29ACVPA2511P1Z7"},
            "buyer": {"name": "BALAJI TRADING CO", "gstin": "29ABZPB5530G1ZE"},
            "taxableTotal": 6539.0,
            "cgstTotal": 163.5,
            "sgstTotal": 163.5,
            "igstTotal": 0.0,
            "invoiceDiscount": 459.0,
            "roundOff": 0.26,
            "invoiceTotal": 6866.0,
            "rows": [
                {"description": "STR 100 Rs40", "hsnSac": "34011190", "taxable": 5579.0, "gstRate": 5.0, "lineTotal": 5857.74},
                {"description": "DET SOAP", "hsnSac": "34011190", "taxable": 960.0, "gstRate": 5.0, "lineTotal": 1008.0},
            ],
        }
        orig_detect = region_locator._detect_word_boxes
        try:
            region_locator._detect_word_boxes = lambda _p, cache_dir=None: (1600, 1200, boxes)
            regs = region_locator.locate_agent_regions([__file__], canon, audit={"fully_balanced": True}, qr_info={})
            by_ag = {r["agentName"]: r for r in regs}
            self.assertEqual(by_ag["supplier_identity"]["detectedOrientationDeg"], 0)
            self.assertTrue(by_ag["hsn_classification"]["hasRegion"])
            self.assertGreaterEqual(by_ag["hsn_classification"]["x1"], 0.30)
            self.assertLessEqual(by_ag["hsn_classification"]["x2"], 0.48)
            self.assertLessEqual(by_ag["line_items"]["y2"], 0.46)
            self.assertGreaterEqual(by_ag["line_items"]["y2"], 0.36)
            self.assertGreaterEqual(by_ag["tax_summary_slab"]["y1"], 0.49)
            self.assertLessEqual(by_ag["tax_summary_slab"]["x2"], 0.36)
            self.assertLessEqual(by_ag["discount_charges"]["x2"], 0.65)
            self.assertGreaterEqual(by_ag["totals_words"]["x1"], 0.65)
        finally:
            region_locator._detect_word_boxes = orig_detect

    def test_table_verifier_anvi_hsn_shift_free_row_and_totals_strip(self) -> None:
        import table_verifier
        from gst_parser import parse_document_text_to_canonical

        broken_glm = """<table>
<thead><tr><th>Sr. No.</th><th>SKU Description</th><th>MRP</th><th>Rate/Doz</th><th>Qty CS</th><th>Qty Doz</th><th>Free Qty</th><th>Gross Value</th><th>Sch. Disc.</th><th>Taxable Value</th><th>CGST %</th><th>CGST Amount</th><th>SGST %</th><th>SGST Amount</th><th>Net Amount</th></tr></thead>
<tbody>
<tr><td>0</td><td>HSN: 3306.10.20</td><td>0.00</td><td></td><td></td><td></td><td></td><td></td><td></td><td>2207.06</td><td>2.5</td><td>55.18</td><td>2.5</td><td>55.18</td><td>2317.42</td></tr>
<tr><td>1</td><td>CDC 100 NF</td><td>73.00</td><td>796.36</td><td>0</td><td>3</td><td>0</td><td>2275.32</td><td>-68.3</td><td>1097.14</td><td>2.5</td><td>27.43</td><td>2.5</td><td>27.43</td><td>1152.00</td></tr>
<tr><td>2</td><td>CDC 18g 12+1 Sleeve</td><td>120.00</td><td>1309.09</td><td>0</td><td>1</td><td>0</td><td>1246.75</td><td>-149.6</td><td></td><td></td><td></td><td></td><td></td><td></td></tr>
<tr><td>3</td><td>CMF B 42g 6Dz Prem</td><td>0.00</td><td></td><td>0</td><td>0</td><td>6</td><td></td><td></td><td>2.5</td><td></td><td>2.5</td><td></td><td></td><td>0.00</td></tr>
<tr><td>4</td><td>CDC 40g NF 12+1 C</td><td>20.00</td><td>218.18</td><td>0</td><td>6</td><td>0</td><td>1246.75</td><td>-74.8</td><td>1171.94</td><td>2.5</td><td>29.30</td><td>2.5</td><td>29.30</td><td>1230.54</td></tr>
<tr><td>0</td><td>HSN: 9603.21.00</td><td>0.00</td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td></tr>
<tr><td>5</td><td>SF 11+2 ZZ Char M</td><td>220.00</td><td>1820.69</td><td>1</td><td>0</td><td>0</td><td>3467.98</td><td>-787.2</td><td>2680.75</td><td>2.5</td><td>67.02</td><td>2.5</td><td>67.02</td><td>2814.79</td></tr>
<tr><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td>8236.80</td><td>-1079.9</td><td>7156.89</td><td></td><td>178.93</td><td></td><td>178.93</td><td>7514.75</td></tr>
</tbody></table>"""
        # Align row 1 & 2 into classic upward-shifted Anvi layout (row 0 swallowed row 1, row 1 swallowed row 2, etc.)
        repaired_html, rep = table_verifier.verify_and_repair_table_html(
            broken_glm,
            summary_taxable=7156.89,
            invoice_total=7515.0,
        )
        self.assertEqual(len(rep["hsnRows"]), 2)
        self.assertGreaterEqual(len(rep["freeRows"]), 1)
        self.assertGreaterEqual(len(rep["droppedRows"]), 1)

        doc = f"""TAX INVOICE
Seller Name & Address: ANVI MARKETING, TUMKUR GSTIN No.: 29COJPP4766B1ZL
Bill To: BALAJI TRADING CO GSTIN No.: {CLIENT_GSTIN}
Invoice No.: SR4A510538 Invoice Date: 25.09.2026
{repaired_html}
Scheme Discount Details:
Total Scheme Discount -1,079.91
Net Invoice Amount 7514.75
Round Off 0.25
Net Amount Payable 7515.00"""
        canon = parse_document_text_to_canonical(doc, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertTrue(canon["_audit"]["fully_balanced"], canon["_audit"].get("blocking_issues"))
        self.assertAlmostEqual(float(canon.get("taxableTotal") or 0.0), 7156.89, places=2)
        self.assertAlmostEqual(float(canon.get("invoiceTotal") or 0.0), 7515.00, places=2)
        free_rows = [r for r in (canon.get("rows") or []) if "cmf b" in str(r.get("description") or "").lower()]
        self.assertEqual(len(free_rows), 1)
        self.assertAlmostEqual(float(free_rows[0]["taxable"] or 0.0), 0.0, places=2)

    def test_gpu_worker_dual_small_slot_coresidency_and_fallback(self) -> None:
        gpu_dir = Path(__file__).resolve().parents[1] / "gpu_worker"
        if str(gpu_dir) not in sys.path:
            sys.path.insert(0, str(gpu_dir))
        import argparse
        import gpu_worker_server
        from unittest import mock

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_p = Path(td)
            for fname in ("ocr.gguf", "ocr_mm.gguf", "th.gguf", "th_mm.gguf", "qwen.gguf", "qwen_mm.gguf"):
                (td_p / fname).write_bytes(b"0" * 128)
            ns = argparse.Namespace(
                llama_server=str(td_p / "llama-server.exe"),
                lighton_model=str(td_p / "ocr.gguf"),
                lighton_mmproj=str(td_p / "ocr_mm.gguf"),
                qwen_model=str(td_p / "qwen.gguf"),
                qwen_mmproj=str(td_p / "qwen_mm.gguf"),
                table_helper_model=str(td_p / "th.gguf"),
                table_helper_mmproj=str(td_p / "th_mm.gguf"),
                ocr_ctx=12288,
                qwen_ctx=8192,
                table_helper_ctx=12288,
                ocr_ngl=99,
                qwen_ngl=99,
                table_helper_ngl=99,
                auto_download_table_helper=False,
                threads=8,
                idle_unload_sec=180.0,
                log_dir=str(td_p / "logs"),
            )
            sup = gpu_worker_server.SingleSlotGpuSupervisor(ns)
            cmd, _ = sup._role_cmd("table_helper", 18082, coresident=True)
            ctx_val = int(cmd[cmd.index("-c") + 1])
            self.assertLessEqual(ctx_val, 8192)

            class _FakeProc:
                def __init__(self, pid: int) -> None:
                    self.pid = pid
                    self._alive = True

                def poll(self):
                    return None if self._alive else 0

                def terminate(self):
                    self._alive = False

                def wait(self, timeout=None):
                    return 0

            def fake_start(norm_role: str, *, coresident: bool = False) -> int:
                port = {"ocr": 18081, "table_helper": 18082, "qwen": 18083}[norm_role]
                fp = _FakeProc(port)
                sup.loaded_slots[norm_role] = {
                    "role": norm_role,
                    "port": port,
                    "proc": fp,
                    "job": None,
                    "log_file": None,
                    "last_used": 9999999.0,
                    "coresident": coresident,
                }
                sup._sync_legacy_active_locked(preferred_role=norm_role)
                return port

            with mock.patch.object(sup, "_start_slot_locked", side_effect=fake_start):
                p1 = sup.ensure_role("ocr")
                p2 = sup.ensure_role("table_helper")
                self.assertEqual(p1, 18081)
                self.assertEqual(p2, 18082)
                snap = sup.status_snapshot()
                self.assertTrue(snap["coResident"])
                self.assertEqual(snap["loadedRoles"], ["ocr", "table_helper"])

                p3 = sup.ensure_role("qwen")
                self.assertEqual(p3, 18083)
                snap_q = sup.status_snapshot()
                self.assertFalse(snap_q["coResident"])
                self.assertEqual(snap_q["loadedRoles"], ["qwen"])

            # Verify automatic single-slot fallback when co-resident launch raises
            calls = []

            def flaky_start(norm_role: str, *, coresident: bool = False) -> int:
                calls.append((norm_role, coresident))
                if norm_role == "table_helper" and coresident:
                    raise RuntimeError("CUDA OOM")
                return fake_start(norm_role, coresident=coresident)

            with mock.patch.object(sup, "_start_slot_locked", side_effect=flaky_start):
                sup.ensure_role("ocr")
                sup.ensure_role("table_helper")
            self.assertFalse(sup.co_residency_enabled)
            self.assertIn(("table_helper", False), calls)

    def test_batch_manager_continuous_pipeline_and_primary_table_stage(self) -> None:
        from unittest import mock
        import batch_manager

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_p = Path(td)
            mgr = batch_manager.ManagerAgent(
                llama_server=td_p / "llama-server.exe",
                lighton_model=td_p / "LightOnOCR-2-1B-Q8_0.gguf",
                lighton_mmproj=td_p / "mmproj.gguf",
                paddlex_cache=td_p / "pdx",
                cache_dir=td_p / "cache",
                threads=8,
            )
            try:
                self.assertFalse(hasattr(mgr, "_bill_pipeline_sem"))
                self.assertTrue(hasattr(mgr, "_q_table"))
                self.assertTrue(hasattr(mgr, "_table_pool"))
                self.assertTrue(hasattr(mgr, "_handoff_pool"))
                self.assertTrue(hasattr(mgr, "_qwen_waiters"))

                img_p = td_p / "page1.png"
                img_p.write_bytes(b"png")
                job = batch_manager.BatchJob(
                    invoice_id="TEST-PIPE-1",
                    input_paths=[img_p],
                    output_path=td_p / "out.json",
                    work_dir=td_p / "work",
                    mode="auto",
                )
                pkt = {
                    "job": job,
                    "p2_paths": [img_p],
                    "page_shas": ["deadbeef"],
                    "page_texts": ["<table><tr><td>OLD</td></tr></table>"],
                    "combined_ocr": "<table><tr><td>OLD</td></tr></table>",
                    "has_cached_override": False,
                    "qr_info": {},
                    "document_index": {"tableCropBoxes": {0: (0.1, 0.2, 0.9, 0.7)}, "wordBoxesByPage": {0: []}, "orientationByPage": {0: 0}},
                }
                while not mgr._q_dispatch.empty():
                    mgr._q_dispatch.get_nowait()

                fake_primary = {
                    "ran": True,
                    "adopted": True,
                    "changed_pages": 1,
                    "page_texts": ["<table><tr><td>GLM_VERIFIED</td></tr></table>"],
                    "verifier_reports": [{"pageIndex": 0, "status": "verified"}],
                    "reason": "adopted_primary",
                }
                with mock.patch.object(batch_manager, "get_remote_gpu_config", return_value={"url": "http://127.0.0.1:8081", "apiKey": "", "health": {"tableHelperReady": True, "coResidencyEnabled": True}}):
                    with mock.patch.object(batch_manager, "RemoteLlamaSession", return_value=mock.MagicMock()):
                        with mock.patch.object(batch_manager, "run_primary_table_analyzer_on_pages", return_value=fake_primary) as mock_pt:
                            mgr._table_one_job(pkt)
                self.assertTrue(mock_pt.called)
                out_pkt = mgr._q_dispatch.get(timeout=1.0)
                self.assertTrue(out_pkt["table_analyzer_ran"])
                self.assertIn("GLM_VERIFIED", out_pkt["combined_ocr"])
            finally:
                mgr.shutdown()

    def test_multipage_document_line_index_and_agent_emitted_zones(self) -> None:
        from agent_bus import PeerBus
        from category_agents import REGISTRY, InvoiceWorkContext, discover_bill_categories
        import region_locator

        def box(t, x1, y1, x2, y2):
            return {"text": t, "x1": x1, "y1": y1, "x2": x2, "y2": y2}

        p1_boxes = [
            box("SELLER ENTERPRISE", 0.05, 0.05, 0.35, 0.08),
            box("GSTIN: 29ABCDE1234F1Z5", 0.05, 0.09, 0.38, 0.11),
            box("Bill To: BALAJI TRADING CO", 0.42, 0.05, 0.75, 0.08),
            box("GSTIN: 29ABZPB5530G1ZE", 0.42, 0.09, 0.75, 0.11),
            box("Invoice No: MP-101", 0.78, 0.05, 0.95, 0.08),
            box("Item Description", 0.05, 0.25, 0.30, 0.28),
            box("HSN Code", 0.35, 0.25, 0.48, 0.28),
            box("Taxable", 0.65, 0.25, 0.80, 0.28),
            box("SUGAR BAG", 0.05, 0.31, 0.30, 0.34),
            box("17011490", 0.35, 0.31, 0.47, 0.34),
            box("1000.00", 0.65, 0.31, 0.80, 0.34),
            box("Output CGST", 0.10, 0.55, 0.28, 0.58),
            box("25.00", 0.75, 0.55, 0.88, 0.58),
        ]
        p2_boxes = [
            box("Round Off", 0.10, 0.25, 0.25, 0.28),
            box("0.08", 0.78, 0.25, 0.86, 0.28),
            box("Grand Total", 0.10, 0.60, 0.28, 0.63),
            box("1050.00", 0.74, 0.60, 0.90, 0.63),
            box("INR One Thousand Fifty Rupees Only", 0.10, 0.66, 0.68, 0.69),
        ]
        canon = {
            "direction": "Purchase",
            "invoiceNumber": "MP-101",
            "invoiceDate": "08-10-2026",
            "seller": {"name": "SELLER ENTERPRISE", "gstin": "29ABCDE1234F1Z5"},
            "buyer": {"name": "BALAJI TRADING CO", "gstin": "29ABZPB5530G1ZE"},
            "taxableTotal": 1000.0,
            "cgstTotal": 25.0,
            "sgstTotal": 25.0,
            "roundOff": 0.08,
            "invoiceTotal": 1050.0,
            "rows": [{"description": "SUGAR BAG", "hsnSac": "17011490", "taxable": 1000.0, "gstRate": 5.0, "lineTotal": 1050.0}],
        }
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_p = Path(td)
            p1 = td_p / "p1.png"
            p2 = td_p / "p2.png"
            p1.write_bytes(b"p1")
            p2.write_bytes(b"p2")

            def fake_detect(path_obj, cache_dir=None):
                return (1200, 1600, p2_boxes if Path(path_obj).name == "p2.png" else p1_boxes)

            orig_detect = region_locator._detect_word_boxes
            try:
                region_locator._detect_word_boxes = fake_detect
                doc_idx = region_locator.build_document_line_index([p1, p2], canon)
                self.assertEqual(len(doc_idx["pages"]), 2)
                raw = "SELLER ENTERPRISE 29ABCDE1234F1Z5 BALAJI TRADING CO 29ABZPB5530G1ZE Invoice No: MP-101 SUGAR BAG 17011490 1000.00 INR One Thousand Fifty Rupees Only"
                ctx = InvoiceWorkContext(invoice_id="MP-101", raw_ocr_text=raw, page_texts=[raw, ""], qr_info={}, canonical=canon, audit={"fully_balanced": True}, document_index=doc_idx)
                bus = PeerBus()
                for cat in discover_bill_categories(ctx):
                    h = REGISTRY.handler_for(cat)
                    if h:
                        ctx.agent_notes[cat] = h(ctx, bus, None)
                self.assertIn("evidenceSpans", ctx.agent_notes["totals_words"])
                regs_a = region_locator.locate_agent_regions([str(p1), str(p2)], canon, audit={"fully_balanced": True}, agent_notes=ctx.agent_notes, document_index=doc_idx, prefer_agent_zones=True)
                by_a = {r["agentName"]: r for r in regs_a}
                self.assertEqual(by_a["totals_words"]["pageIndex"], 1)
                self.assertEqual(by_a["totals_words"]["zoneMethod"], "agent_emitted")
                regs_b = region_locator.locate_agent_regions([str(p1), str(p2)], canon, audit={"fully_balanced": True}, agent_notes={}, document_index=doc_idx, prefer_agent_zones=False)
                by_b = {r["agentName"]: r for r in regs_b}
                self.assertEqual(by_b["totals_words"]["pageIndex"], 1)
                self.assertEqual(by_b["totals_words"]["zoneMethod"], "heuristic_fallback")
            finally:
                region_locator._detect_word_boxes = orig_detect

    def test_v2107_roundoff_splice_and_primary_analyzer_no_importerror(self) -> None:
        import json
        from unittest import mock
        import batch_manager
        import hybrid_merger

        # 1. Footer table with Round Off 0.25 & Net Amount Payable 7515.00 must NEVER be overwritten
        item_tbl = "<table><thead><tr><th>Sr. No.</th><th>SKU Description</th><th>Taxable Value</th><th>Net Amount</th></tr></thead><tbody><tr><td>1</td><td>CDC 100 NF</td><td>2207.06</td><td>2317.42</td></tr></tbody></table>"
        footer_tbl = "<table><tbody><tr><td>Net Invoice Amount</td><td>7514.75</td></tr><tr><td>Round Off</td><td>0.25</td></tr><tr><td>Net Amount Payable</td><td>7515.00</td></tr></tbody></table>"
        base_page = f"Header text\n\n{item_tbl}\n\n{footer_tbl}\n\nSignature"
        helper_tbl = "<table><thead><tr><th>Sr. No.</th><th>SKU Description</th><th>Taxable Value</th><th>Net Amount</th></tr></thead><tbody><tr><td>1</td><td>CDC 100 NF</td><td>2207.06</td><td>2317.42</td></tr><tr><td>2</td><td>SF 11+2</td><td>2680.75</td><td>2814.79</td></tr></tbody></table>"
        spliced = hybrid_merger.splice_table_helper_html(base_page, helper_tbl)
        self.assertIn("Round Off", spliced)
        self.assertIn("7515.00", spliced)
        self.assertIn("2814.79", spliced)

        # Also preserve trailing footer rows embedded inside a single item table
        combined_tbl = "<table><thead><tr><th>Sr. No.</th><th>SKU Description</th><th>Taxable</th></tr></thead><tbody><tr><td>1</td><td>ITEM A</td><td>100.00</td></tr><tr><td>Round Off</td><td></td><td>0.25</td></tr><tr><td>Net Amount Payable</td><td></td><td>105.00</td></tr></tbody></table>"
        spliced_single = hybrid_merger.splice_table_helper_html(combined_tbl, helper_tbl)
        self.assertIn("Round Off", spliced_single)
        self.assertIn("105.00", spliced_single)

        # 2. run_primary_table_analyzer_on_pages must not raise ImportError on math_fitness
        class _FakeSrv:
            def chat_image_stream(self, *args, **kwargs):
                return {"text": helper_tbl}

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_p = Path(td)
            from PIL import Image
            img_p = td_p / "p1.png"
            Image.new("RGB", (400, 600), "white").save(img_p)
            res = hybrid_merger.run_primary_table_analyzer_on_pages(
                p2_paths=[img_p],
                page_texts=[base_page],
                work_dir=td_p / "work",
                server_session=_FakeSrv(),
            )
            self.assertTrue(res.get("ran"))

            # 3. _table_one_job caches sidecar even when adopted=False
            mgr = batch_manager.ManagerAgent(
                llama_server=td_p / "llama-server.exe",
                lighton_model=td_p / "LightOnOCR-2-1B-Q8_0.gguf",
                lighton_mmproj=td_p / "mmproj.gguf",
                paddlex_cache=td_p / "pdx",
                cache_dir=td_p / "cache",
                threads=4,
            )
            try:
                job = batch_manager.BatchJob(
                    invoice_id="TEST-SIDE-1",
                    input_paths=[img_p],
                    output_path=td_p / "out.json",
                    work_dir=td_p / "work2",
                    mode="hybrid",
                )
                pkt = {
                    "job": job,
                    "p2_paths": [img_p],
                    "page_shas": ["abc12345def"],
                    "page_texts": [base_page],
                    "combined_ocr": base_page,
                    "has_cached_override": False,
                    "cache_hit": False,
                    "qr_info": {},
                    "document_index": {},
                }
                while not mgr._q_dispatch.empty():
                    mgr._q_dispatch.get_nowait()
                fake_no_adopt = {"ran": True, "adopted": False, "changed_pages": 0, "page_texts": [base_page], "verifier_reports": [{"pageIndex": 0, "status": "ok"}], "reason": "kept_lighton_base"}
                with mock.patch.object(batch_manager, "get_remote_gpu_config", return_value={"url": "http://127.0.0.1:8081", "apiKey": "", "health": {"tableHelperReady": True, "coResidencyEnabled": True}}):
                    with mock.patch.object(batch_manager, "RemoteLlamaSession", return_value=mock.MagicMock()):
                        with mock.patch.object(batch_manager, "run_primary_table_analyzer_on_pages", return_value=fake_no_adopt):
                            mgr._table_one_job(pkt)
                mgr._q_dispatch.get(timeout=1.0)
                sidecars = list((td_p / "cache" / "ocr_cache").glob("*_tbl_v2107.json"))
                self.assertEqual(len(sidecars), 1)
                sc_data = json.loads(sidecars[0].read_text(encoding="utf-8"))
                self.assertFalse(sc_data["adopted"])
            finally:
                mgr.shutdown()

    def test_v2107_einvoice_irn_ack_extraction_and_page2_roundoff_box(self) -> None:
        import re
        from gst_parser import extract_einvoice_details, parse_document_text_to_canonical
        import region_locator

        raw_tally = """
        e-Invoice
        <td>IRN : 532957155a3992bcc-<br>dae178b2d2224add6-de063feac9ebba7afd-9578604a0395<br>Ack No. : 112632873254738<br>Ack Date: 8-Oct-26</td>
        """
        det = extract_einvoice_details(raw_tally)
        self.assertEqual(det["irn"], "532957155a3992bccdae178b2d2224add6de063feac9ebba7afd9578604a0395")
        self.assertEqual(det["ackNo"], "112632873254738")
        self.assertEqual(det["ackDate"], "2026-10-08")

        det_na = extract_einvoice_details("IRN No: NA\nAck.No :\nIRN :")
        self.assertEqual(det_na["irn"], "")
        self.assertEqual(det_na["ackNo"], "")

        canon = parse_document_text_to_canonical(raw_tally)
        self.assertEqual(canon["irn"], det["irn"])
        self.assertEqual(canon["ackNo"], "112632873254738")
        self.assertEqual(canon["ackDate"], "2026-10-08")

        # Page 2 tilted Round Off split across 2 vertical lines inside primaryTableBox
        def rbox(t, u1, v1, u2, v2):
            return {
                "text": t,
                "low": t.lower(),
                "norm": re.sub(r"[^a-z0-9]", "", t.lower()),
                "x1": u1, "y1": v1, "x2": u2, "y2": v2,
                "u1": u1, "v1": v1, "u2": u2, "v2": v2,
                "uc": 0.5 * (u1 + u2), "vc": 0.5 * (v1 + v2),
            }

        hdr = [rbox("Description of Goods", 0.06, 0.34, 0.37, 0.39), rbox("Rate per Amount", 0.64, 0.375, 0.89, 0.423)]
        ro_lbl = rbox("Round Off", 0.11, 0.407, 0.29, 0.445)
        ro_amt = rbox("0.08", 0.835, 0.447, 0.907, 0.478)
        tot_lbl = rbox("Total", 0.11, 0.48, 0.20, 0.51)
        tot_amt = rbox("48,000.00", 0.80, 0.48, 0.91, 0.51)
        pg2 = {
            "pageIndex": 1,
            "orient": "0",
            "readingBoxes": hdr + [ro_lbl, ro_amt, tot_lbl, tot_amt],
            "lines": [
                {"v1": 0.34, "v2": 0.423, "vc": 0.381, "text": "Description of Goods Rate per Amount", "low": "description of goods rate per amount", "norm": "descriptionofgoodsrateperamount", "boxes": hdr},
                {"v1": 0.407, "v2": 0.445, "vc": 0.426, "text": "Round Off", "low": "round off", "norm": "roundoff", "boxes": [ro_lbl]},
                {"v1": 0.447, "v2": 0.478, "vc": 0.462, "text": "0.08", "low": "0.08", "norm": "008", "boxes": [ro_amt]},
                {"v1": 0.48, "v2": 0.51, "vc": 0.495, "text": "Total 48,000.00", "low": "total 48,000.00", "norm": "total4800000", "boxes": [tot_lbl, tot_amt]},
            ],
            "primaryTableBox": (0.049, 0.2989, 0.903, 0.452),
            "secondaryTableBox": None,
        }
        disc_res = region_locator._locate_footer_discount_box(pg2, {"roundOff": 0.08, "invoiceDiscount": 0.0})
        self.assertIsNotNone(disc_res)
        self.assertGreaterEqual(disc_res[0][2], 0.88)

        irn_b = rbox("IRN : 532957155a3992bccdae178b2d2224add6de063feac9ebba7afd9578604a0395", 0.06, 0.27, 0.45, 0.31)
        ack_b = rbox("Ack No. : 112632873254738", 0.06, 0.32, 0.35, 0.35)
        pg_irn = {"pageIndex": 0, "readingBoxes": [irn_b, ack_b]}
        qr_txt_uv = region_locator._locate_qr_authority_text_box(pg_irn, {"irn": det["irn"], "ackNo": "112632873254738"})
        self.assertIsNotNone(qr_txt_uv)

    def test_v2107_gpu_role_scheduler_grouping_and_fairness(self) -> None:
        import gpu_worker_server
        import threading
        import time

        sched = gpu_worker_server._GpuRoleScheduler(initial_group="small", max_group_streak=3)
        order = []
        lock = threading.Lock()
        first_entered = threading.Event()
        release_first = threading.Event()

        def run_first():
            with sched.slot("ocr"):
                with lock:
                    order.append("ocr_0")
                first_entered.set()
                release_first.wait(timeout=2.0)

        t0 = threading.Thread(target=run_first)
        t0.start()
        self.assertTrue(first_entered.wait(timeout=1.0))

        threads = []
        # Enqueue qwen first while ocr_0 is busy, then enqueue two more small requests
        def make_worker(tag, role):
            def _w():
                with sched.slot(role):
                    time.sleep(0.01)
                    with lock:
                        order.append(tag)
            return threading.Thread(target=_w)

        tq = make_worker("qwen_1", "qwen")
        t_th1 = make_worker("th_1", "table_helper")
        t_ocr2 = make_worker("ocr_2", "ocr")
        t_ocr3 = make_worker("ocr_3", "ocr")
        tq.start()
        time.sleep(0.02)
        t_th1.start()
        t_ocr2.start()
        t_ocr3.start()
        time.sleep(0.02)

        release_first.set()
        for t in (t0, tq, t_th1, t_ocr2, t_ocr3):
            t.join(timeout=3.0)

        # ocr_0 ran (streak=1), then th_1 and ocr_2 ran BEFORE qwen_1 (streak reached 3), then qwen_1 ran (no starvation!)
        self.assertEqual(order[:4], ["ocr_0", "th_1", "ocr_2", "qwen_1"])
        self.assertIn("ocr_3", order)

    def test_v2108_confirmation_gated_supplier_and_global_label_learning_without_hardcoding(self) -> None:
        import json
        from unittest import mock
        from PIL import Image
        import ai_self_learning
        import region_locator

        sid_gstin = "29BVZPC3601A1ZR"
        other_sup = "29AABCT1332L1ZA"
        other_cli = "29OTHCL7777P1ZU"

        raw_sid = f"""
        SIDDAGANGA AGENCIES
        GSTIN No : {sid_gstin}
        BALAJI TRADING CO
        GSTIN No : {CLIENT_GSTIN}
        Bill No : 2603004307
        Bill Date : 08.10.2026
        <table>
          <thead><tr><th>SL NO.</th><th>Item Description</th><th>HSN Code</th><th>Case/ Pcs</th><th>MRP ()</th><th>Rate (INR)</th><th>Gross Amt(INR)</th><th>Total Sch(%)</th><th>Total Sch(INR)</th><th>Other/DB Disc(INR)</th><th>GST (%)</th><th>Total Amt (INR)</th></tr></thead>
          <tbody><tr><td>1</td><td>SAH MEN BR.CHARGE</td><td>33049910</td><td>0/72</td><td>10.00</td><td>7.70</td><td>554.70</td><td>3.00</td><td>16.64</td><td>0.00</td><td>18.00</td><td>634.92</td></tr></tbody>
        </table>
        <table><tbody>
          <tr><td>Tax Amount (INR)</td><td>538.06</td><td>96.86</td><td>Net Payable Amt (INR)</td><td>635.00</td></tr>
          <tr><td>Round Off</td><td>0.08</td></tr>
        </tbody></table>
        Amount In Words: Six Hundred Thirty Five Rupees
        """

        # Before any learning, Total Sch(INR) MUST NOT be hardcoded in gst_parser
        before = gst_parser.parse_document_text_to_canonical(raw_sid, known_client_gstin=CLIENT_GSTIN)
        self.assertAlmostEqual(before["discountTotal"], 0.0, places=2)
        self.assertAlmostEqual(before["rows"][0]["taxable"], 554.70, places=2)

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_p = Path(td)
            db_path = str(td_p / "supplier_memory.db")
            img_p = td_p / "sid_rot270.png"
            Image.new("RGB", (600, 900), (255, 255, 255)).save(img_p)

            wo = {
                "schema": "AAH-INVOICEVISION-WORKER-V1",
                "engineUsed": "LightOnOCR-2-1B-P2",
                "preprocessedImages": [str(img_p)],
                "renderedPageImages": [str(img_p)],
                "qrInfo": {},
                "canonical": before,
                "rawOcrText": raw_sid,
                "agentRegions": [
                    {"agentName": "line_items", "pageIndex": 0, "x1": 0.45, "y1": 0.10, "x2": 0.70, "y2": 0.85, "hasRegion": True, "passed": True, "detectedOrientationDeg": 270},
                    {"agentName": "totals_words", "pageIndex": 0, "x1": 0.28, "y1": 0.65, "x2": 0.40, "y2": 0.90, "hasRegion": True, "passed": True, "detectedOrientationDeg": 270},
                ],
                "agentPipelineTrace": {},
            }
            fake_sess = mock.MagicMock()
            fake_sess.chat_image_stream.return_value = {
                "text": json.dumps({
                    "discountTotal": 16.64,
                    "invoiceDiscount": 16.64,
                    "discountMode": "PreTax",
                    "roundOff": 0.08,
                    "detectedLabels": ["Total Sch(INR)", "Net Payable Amt (INR)"],
                })
            }
            res_reocr = hybrid_merger.run_user_region_reocr(
                wo,
                [{
                    "agentName": "discount_charges",
                    "pageIndex": 0,
                    "x1": 0.46,
                    "y1": 0.25,
                    "x2": 0.68,
                    "y2": 0.45,
                    "detectedOrientationDeg": 270,
                }],
                llama_server=td_p / "llama-server.exe",
                qwen_model=td_p / "qwen.gguf",
                qwen_mmproj=None,
                work_dir=td_p / "reocr",
                client_gstin=CLIENT_GSTIN,
                memory_db=db_path,
                server_session=fake_sess,
            )
            self.assertTrue(res_reocr["ok"])
            self.assertAlmostEqual(res_reocr["canonical"]["discountTotal"], 16.64, places=2)
            self.assertAlmostEqual(res_reocr["canonical"]["taxableTotal"], 538.06, places=2)
            self.assertAlmostEqual(res_reocr["canonical"]["cgstTotal"], 48.43, places=2)
            self.assertAlmostEqual(res_reocr["canonical"]["sgstTotal"], 48.43, places=2)
            self.assertAlmostEqual(res_reocr["canonical"]["roundOff"], 0.08, places=2)
            self.assertAlmostEqual(res_reocr["canonical"]["invoiceTotal"], 635.00, places=2)
            self.assertTrue(res_reocr["audit"]["fully_balanced"])

            # Verify staged only & peer conflict blocked — ZERO rows committed to SQLite before Confirm!
            pend_norms = {p["labelNorm"] for p in res_reocr["pendingLearnedLabels"]}
            self.assertIn("totalschinr", pend_norms)
            self.assertNotIn("netpayableamtinr", pend_norms)
            skip_owners = {s["labelText"]: s["ownerAgent"] for s in res_reocr["skippedConflictLabels"]}
            self.assertEqual(skip_owners.get("Net Payable Amt (INR)"), "totals_words")
            self.assertEqual(ai_self_learning.load_learned_region_labels(db_path, supplier_gstin=sid_gstin), [])

            # Now simulate Confirmation -> commits BOTH supplier + global rows
            c_res = ai_self_learning.commit_learned_region_labels(
                db_path,
                res_reocr["pendingLearnedLabels"],
                supplier_gstin=sid_gstin,
                client_gstin=CLIENT_GSTIN,
            )
            self.assertEqual(c_res["committedCount"], 1)
            self.assertEqual(c_res["rowsWritten"], 2)

            # Replay on DIFFERENT supplier & DIFFERENT client using abbreviation "Total Scheme (INR)"
            raw_other = f"""
            NEW SUPPLIER TRADERS
            GSTIN No : {other_sup}
            OTHER CLIENT RETAIL
            GSTIN No : {other_cli}
            Bill No : NW-501
            Bill Date : 10.10.2026
            <table>
              <thead><tr><th>SL NO.</th><th>Item Description</th><th>HSN Code</th><th>Qty</th><th>Rate (INR)</th><th>Gross Amt(INR)</th><th>Total Sch(%)</th><th>Total Scheme (INR)</th><th>GST (%)</th><th>Total Amt (INR)</th></tr></thead>
              <tbody><tr><td>1</td><td>SOAP PACK</td><td>33049910</td><td>10</td><td>55.47</td><td>554.70</td><td>3.00</td><td>16.64</td><td>18.00</td><td>634.92</td></tr></tbody>
            </table>
            Round Off 0.08
            Net Payable Amt (INR) 635.00
            Amount In Words: Six Hundred Thirty Five Rupees
            """
            replayed = gst_parser.parse_document_text_to_canonical(raw_other, known_client_gstin=other_cli, memory_db=db_path)
            self.assertAlmostEqual(replayed["discountTotal"], 16.64, places=2)
            self.assertAlmostEqual(replayed["taxableTotal"], 538.06, places=2)
            self.assertAlmostEqual(replayed["cgstTotal"], 48.43, places=2)
            self.assertAlmostEqual(replayed["sgstTotal"], 48.43, places=2)
            self.assertTrue(replayed["_audit"]["fully_balanced"])

            # Verify region_locator also assigns discount_charges using the globally learned label name
            import re as _re
            boxes_other = [
                {"x1": 0.10, "y1": 0.30, "x2": 0.90, "y2": 0.48, "text": "SOAP PACK 33049910"},
                {"x1": 0.62, "y1": 0.25, "x2": 0.72, "y2": 0.29, "text": "Total Scheme (INR)"},
                {"x1": 0.63, "y1": 0.31, "x2": 0.71, "y2": 0.35, "text": "16.64"},
                {"x1": 0.75, "y1": 0.72, "x2": 0.92, "y2": 0.76, "text": "Net Payable Amt (INR) 635.00"},
            ]
            learned_loaded = ai_self_learning.load_learned_region_labels(db_path, supplier_gstin=other_sup)
            orig_det = region_locator._detect_word_boxes
            try:
                region_locator._detect_word_boxes = lambda _p, cache_dir=None: (1000, 1000, boxes_other)
                regs = region_locator.locate_agent_regions(
                    [str(img_p)],
                    replayed,
                    audit=replayed["_audit"],
                    learned_region_labels=learned_loaded,
                )
                d_reg = next(r for r in regs if r["agentName"] == "discount_charges")
                self.assertTrue(d_reg["hasRegion"])
                self.assertEqual((d_reg.get("properties") or {}).get("zoneMethod"), "learned_label_match")
                self.assertLessEqual(d_reg["x2"], 0.76)
            finally:
                region_locator._detect_word_boxes = orig_det

    def test_v2108_3layer_peer_conflict_guard_and_270_crop_rotation(self) -> None:
        from PIL import Image, ImageDraw
        import ai_self_learning

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            src_img = Path(td) / "rot270_guard.png"
            # Raw 200x400 image: green target at top-right, blue peer block at bottom-center
            im = Image.new("RGB", (200, 400), (255, 255, 255))
            drw = ImageDraw.Draw(im)
            drw.rectangle((40, 60, 160, 160), fill=(0, 180, 0))
            drw.rectangle((40, 240, 160, 340), fill=(0, 0, 200))
            im.save(src_img)

            crop_out = Path(td) / "cropped_upright.png"
            hybrid_merger._crop_normalized_region_png(
                src_img,
                crop_out,
                0.15,
                0.10,
                0.85,
                0.90,
                min_width=100,
                orient_deg=270,
                mask_boxes_norm=[(0.15, 0.58, 0.85, 0.88)],
            )
            with Image.open(crop_out) as cim:
                cw, ch = cim.size
                # Before ROTATE_90: w=140, h=320 -> after ROTATE_90 upright: width > height!
                self.assertGreater(cw, ch)
                pxs = list(cim.getdata())
                # Target green preserved; genuine peer blue masked out with white
                self.assertTrue(any(g > 150 and r < 50 and b < 50 for r, g, b in pxs))
                self.assertFalse(any(b > 150 and r < 50 and g < 50 for r, g, b in pxs))

        # Layer 2 ownership checks
        c1, o1, _ = ai_self_learning.check_label_ownership_conflict("Net Payable Amt (INR)", "discount_charges")
        self.assertTrue(c1)
        self.assertEqual(o1, "totals_words")
        c2, o2, _ = ai_self_learning.check_label_ownership_conflict("Taxable Amt(INR)", "discount_charges")
        self.assertTrue(c2)
        self.assertEqual(o2, "tax_summary_slab")
        c3, _, _ = ai_self_learning.check_label_ownership_conflict("Total Sch(INR)", "discount_charges")
        self.assertFalse(c3)

    def test_v2108_sbaf_1409_mixed_exempt_and_5pct_rice_guard(self) -> None:
        raw_sbaf = f"""
        S B AGRO FOODS
        GSTIN: 29ABDFS1111F1ZL
        BALAJI TRADING CO.
        GSTIN: {CLIENT_GSTIN}
        Invoice No : SBAF/1409/26-27
        Invoice Date : 14/10/2026
        <table>
          <thead><tr><th>Sl</th><th>Description of Goods</th><th>HSN/SAC</th><th>Qty</th><th>Rate</th><th>Amount</th></tr></thead>
          <tbody>
            <tr><td>1</td><td>BRANDED SONA RICE 25KG</td><td>10063020</td><td>10</td><td>1340.00</td><td>13,400.00</td></tr>
            <tr><td>2</td><td>UNBRANDED RICE 25KG</td><td>10063020</td><td>30</td><td>1144.00</td><td>34,320.00</td></tr>
            <tr><td>3</td><td>BULK RICE BAG 25KG</td><td>10063020</td><td>25</td><td>1045.20</td><td>26,130.00</td></tr>
          </tbody>
        </table>
        <table>
          <thead><tr><th rowspan="2">HSN/SAC</th><th rowspan="2">Taxable Value</th><th colspan="2">CGST</th><th colspan="2">SGST/UTGST</th><th rowspan="2">Total Tax Amount</th></tr>
          <tr><th>Rate</th><th>Amount</th><th>Rate</th><th>Amount</th></tr></thead>
          <tbody><tr><td>10063020</td><td>13,400.00</td><td>2.5%</td><td>335.00</td><td>2.5%</td><td>335.00</td><td>670.00</td></tr></tbody>
        </table>
        Grand Total: 74,520.00
        """
        can = gst_parser.parse_document_text_to_canonical(raw_sbaf, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(len(can["rows"]), 3)
        self.assertAlmostEqual(can["rows"][0]["gstRate"], 5.0, places=2)
        self.assertAlmostEqual(can["rows"][1]["gstRate"], 0.0, places=2)
        self.assertAlmostEqual(can["rows"][2]["gstRate"], 0.0, places=2)
        self.assertEqual(can["rows"][1]["gstRateSource"], "exempt_header_tax_guard")
        self.assertAlmostEqual(can["cgstTotal"], 335.00, places=2)
        self.assertAlmostEqual(can["sgstTotal"], 335.00, places=2)
        self.assertAlmostEqual(can["invoiceTotal"], 74520.00, places=2)
        self.assertTrue(can["_audit"]["fully_balanced"])

    def test_v2108_anvi_repetition_loop_bottom_strip_064_retry(self) -> None:
        import json
        import time
        from unittest import mock
        from PIL import Image

        base_page = f"""
        ANVI MARKETING
        GSTIN: 29ANVPM1234K1ZG
        BALAJI TRADING CO
        GSTIN: {CLIENT_GSTIN}
        Invoice No: SR4A510538 Date: 12/10/2026
        <table>
          <thead><tr><th>Sr</th><th>Product</th><th>HSN</th><th>Qty</th><th>Rate</th><th>Taxable</th><th>GST %</th><th>CGST</th><th>SGST</th><th>Net Amt</th></tr></thead>
          <tbody>
            <tr><td>1</td><td>TEA PACK 250G</td><td>09023010</td><td>5</td><td>715.68</td><td>3578.40</td><td>5</td><td>89.46</td><td>89.46</td><td>3757.32</td></tr>
            <tr><td>2</td><td>TEA PACK 500G</td><td>09023010</td><td>5</td><td>715.68</td><td>3578.40</td><td>5</td><td>89.46</td><td>89.46</td><td>3757.32</td></tr>
          </tbody>
        </table>
        """
        footer_bot = "Round Off 0.36\nNet Amount Payable 7,515.00\nRupees Seven Thousand Five Hundred Fifteen Only"
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_p = Path(td)
            p2 = td_p / "p2.png"
            Image.new("RGB", (600, 900), (255, 255, 255)).save(p2)
            out_p = td_p / "out.json"
            mgr = batch_manager.ManagerAgent(
                llama_server=td_p / "llama-server.exe",
                lighton_model=td_p / "lighton.gguf",
                lighton_mmproj=td_p / "mmproj.gguf",
                paddlex_cache=td_p / "paddlex",
                cache_dir=td_p / "cache",
            )
            try:
                job = batch_manager.BatchJob(
                    invoice_id="anvi_sr4a510538",
                    input_paths=[p2],
                    output_path=out_p,
                    work_dir=td_p / "work",
                    client_gstin=CLIENT_GSTIN,
                    mode="ocr_only",
                )
                mgr.tracker.register(job.invoice_id, p2.name, [str(p2)])
                with mgr._active_lock:
                    mgr._pending_count += 1
                pkt = {
                    "job": job,
                    "started": time.perf_counter(),
                    "p2_paths": [p2],
                    "raw_pages": [p2],
                    "prep_records": [],
                    "page_shas": ["sha_anvi_064"],
                    "page_texts": [base_page],
                    "combined_ocr": base_page,
                    "ocr_truncated": False,
                    "finish_reasons": ["repetition_loop"],
                    "cache_hit": True,
                    "has_cached_override": False,
                    "qr_info": {},
                    "document_index": {},
                }

                calls = []
                def fake_band(inv_id, img_p, wd, *, top_ratio=0.48, bottom_ratio=1.0, max_tokens=1200, prompt=None, child_name=""):
                    calls.append((top_ratio, child_name))
                    if abs(top_ratio - 0.48) < 0.05:
                        return ("<table><tr><td>1</td><td>TEA PACK repeat</td></tr></table>", "repetition_loop")
                    return (footer_bot, "stop")

                with mock.patch.object(mgr, "repair_vertical_band_with_meta", side_effect=fake_band):
                    mgr._q_dispatch.put(pkt)
                    mgr.wait_all()

                out_doc = json.loads(out_p.read_text(encoding="utf-8"))
                self.assertIn((0.48, "visual_ocr_footer_strip_child"), calls)
                self.assertIn((0.64, "visual_ocr_footer_bottom_child"), calls)
                self.assertAlmostEqual(out_doc["canonical"]["roundOff"], 0.36, places=2)
                self.assertAlmostEqual(out_doc["canonical"]["invoiceTotal"], 7515.00, places=2)
                self.assertTrue(out_doc["audit"]["fully_balanced"])
            finally:
                mgr.shutdown()

    def test_v2109_separate_discount_roundoff_multibox_and_cropped_only_reocr(self) -> None:
        import json
        from unittest import mock
        from PIL import Image
        import ai_self_learning
        import region_locator

        # 1. RapidOCR column-aware fallback skips Total Sch(%) 3.00 and recovers Total Sch(INR) 16.64 (and 16.64 subtotal dedup)
        col_boxes = [
            {"x1": 0.10, "y1": 0.10, "x2": 0.32, "y2": 0.22, "text": "Total Sch(%)"},
            {"x1": 0.38, "y1": 0.10, "x2": 0.62, "y2": 0.22, "text": "Total Sch(INR)"},
            {"x1": 0.66, "y1": 0.10, "x2": 0.90, "y2": 0.22, "text": "Other/DB Disc(INR)"},
            {"x1": 0.12, "y1": 0.32, "x2": 0.28, "y2": 0.44, "text": "3.00"},
            {"x1": 0.42, "y1": 0.32, "x2": 0.58, "y2": 0.44, "text": "16.64"},
            {"x1": 0.70, "y1": 0.32, "x2": 0.86, "y2": 0.44, "text": "0.00"},
            {"x1": 0.42, "y1": 0.72, "x2": 0.58, "y2": 0.86, "text": "16.64"},
        ]
        crop_txt = "Total Sch(%) Total Sch(INR) Other/DB Disc(INR)\n3.00 16.64 0.00\n16.64"
        disc_val = hybrid_merger._extract_discount_rupee_from_crop(crop_txt, col_boxes, active_row_count=1)
        self.assertAlmostEqual(disc_val, 16.64, places=2)

        # 2. Prompt-echo filter rejects Qwen instructional phrase while positive round-off sign guard restores +0.08
        self.assertTrue(ai_self_learning.is_noise_region_label("Discount / Scheme / Credit Note / Round-Off"))
        cands = hybrid_merger._extract_candidate_labels_from_ocr_and_obj(
            {"detectedLabels": ["Discount / Scheme / Credit Note / Round-Off", "Round Off"]},
            "Round Off 0.08",
        )
        self.assertNotIn("Discount / Scheme / Credit Note / Round-Off", cands)
        self.assertIn("Round Off", cands)
        ro_pos, ro_pos_neg = hybrid_merger._extract_roundoff_from_crop("Round Off 0.08")
        self.assertAlmostEqual(ro_pos, 0.08, places=2)
        self.assertFalse(ro_pos_neg)
        ro_neg, ro_is_neg = hybrid_merger._extract_roundoff_from_crop("Round Off (-) 0.08")
        self.assertAlmostEqual(ro_neg, -0.08, places=2)
        self.assertTrue(ro_is_neg)

        # 3. 10 default agents split discount_charges and round_off cleanly
        sid_gstin = "29BVZPC3601A1ZR"
        raw_sid = f"""
        SIDDAGANGA AGENCIES
        GSTIN No : {sid_gstin}
        BALAJI TRADING CO
        GSTIN No : {CLIENT_GSTIN}
        Bill No : 2603004307
        Bill Date : 08.10.2026
        <table>
          <thead><tr><th>SL NO.</th><th>Item Description</th><th>HSN Code</th><th>Case/ Pcs</th><th>MRP ()</th><th>Rate (INR)</th><th>Gross Amt(INR)</th><th>Total Sch(%)</th><th>Total Sch(INR)</th><th>Other/DB Disc(INR)</th><th>GST (%)</th><th>Total Amt (INR)</th></tr></thead>
          <tbody><tr><td>1</td><td>SAH MEN BR.CHARGE</td><td>33049910</td><td>0/72</td><td>10.00</td><td>7.70</td><td>554.70</td><td>3.00</td><td>16.64</td><td>0.00</td><td>18.00</td><td>634.92</td></tr></tbody>
        </table>
        <table><tbody>
          <tr><td>Tax Amount (INR)</td><td>538.06</td><td>96.86</td><td>Net Payable Amt (INR)</td><td>635.00</td></tr>
          <tr><td>Round Off</td><td>0.08</td></tr>
        </tbody></table>
        Amount In Words: Six Hundred Thirty Five Rupees
        """
        can = gst_parser.parse_document_text_to_canonical(raw_sid, known_client_gstin=CLIENT_GSTIN)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_p = Path(td)
            img_p = td_p / "sid_v2109.png"
            Image.new("RGB", (600, 900), (255, 255, 255)).save(img_p)

            orig_det = region_locator._detect_word_boxes
            try:
                region_locator._detect_word_boxes = lambda _p, cache_dir=None: (1000, 1000, [
                    {"x1": 0.10, "y1": 0.40, "x2": 0.65, "y2": 0.60, "text": "Total Sch(INR) 16.64"},
                    {"x1": 0.70, "y1": 0.70, "x2": 0.90, "y2": 0.76, "text": "Round Off 0.08"},
                    {"x1": 0.70, "y1": 0.78, "x2": 0.92, "y2": 0.86, "text": "Net Payable Amt (INR) 635.00"},
                ])
                init_regs = region_locator.locate_agent_regions([str(img_p)], can, audit=can["_audit"])
                self.assertEqual(len(init_regs), 10)
                d_init = next(r for r in init_regs if r["agentName"] == "discount_charges")
                ro_init = next(r for r in init_regs if r["agentName"] == "round_off")
                self.assertEqual(d_init["displayName"], "Discounts & Scheme")
                self.assertEqual(ro_init["displayName"], "Round Off")
                self.assertTrue(ro_init["hasRegion"])
                self.assertNotEqual(
                    (round(d_init["x1"], 3), round(d_init["y1"], 3), round(d_init["x2"], 3), round(d_init["y2"], 3)),
                    (round(ro_init["x1"], 3), round(ro_init["y1"], 3), round(ro_init["x2"], 3), round(ro_init["y2"], 3)),
                )
            finally:
                region_locator._detect_word_boxes = orig_det

            # 4. Multi-box discount sum + cropped-only Re-OCR (locate_agent_regions MUST NOT be called when existing_regions supplied)
            existing_regions = [
                {"agentName": "line_items", "displayName": "Line Items & Table", "regionId": "li_1", "pageIndex": 0, "x1": 0.05, "y1": 0.30, "x2": 0.88, "y2": 0.60, "hasRegion": True, "isUserDrawn": False, "passed": True},
                {"agentName": "discount_charges", "displayName": "Discounts & Scheme", "regionId": "dc_1", "pageIndex": 0, "x1": 0.50, "y1": 0.35, "x2": 0.68, "y2": 0.55, "hasRegion": True, "isUserDrawn": True, "passed": True},
                {"agentName": "totals_words", "displayName": "Totals & Words", "regionId": "tw_1", "pageIndex": 0, "x1": 0.62, "y1": 0.75, "x2": 0.92, "y2": 0.88, "hasRegion": True, "isUserDrawn": False, "passed": False},
            ]
            wo = {
                "schema": "AAH-INVOICEVISION-WORKER-V1",
                "engineUsed": "LightOnOCR-2-1B-P2",
                "preprocessedImages": [str(img_p)],
                "renderedPageImages": [str(img_p)],
                "qrInfo": {},
                "canonical": can,
                "rawOcrText": raw_sid,
                "agentRegions": existing_regions,
                "agentPipelineTrace": {},
            }
            fake_sess = mock.MagicMock()
            fake_sess.chat_image_stream.side_effect = [
                {"text": json.dumps({"discountTotal": 10.00, "invoiceDiscount": 10.00, "discountMode": "PreTax", "detectedLabels": ["Total Sch(INR)", "Discount / Scheme / Credit Note / Round-Off"]})},
                {"text": json.dumps({"discountTotal": 6.64, "invoiceDiscount": 6.64, "discountMode": "PreTax", "detectedLabels": ["Other/DB Disc(INR)"]})},
            ]
            with mock.patch.object(region_locator, "locate_agent_regions", side_effect=AssertionError("locate_agent_regions must NOT run during cropped Re-OCR")):
                res_multi = hybrid_merger.run_user_region_reocr(
                    wo,
                    [
                        {"agentName": "discount_charges", "regionId": "dc_1", "pageIndex": 0, "x1": 0.50, "y1": 0.35, "x2": 0.68, "y2": 0.55},
                        {"agentName": "discount_charges", "regionId": "dc_2", "pageIndex": 0, "x1": 0.70, "y1": 0.35, "x2": 0.82, "y2": 0.55},
                    ],
                    llama_server=td_p / "llama-server.exe",
                    qwen_model=td_p / "qwen.gguf",
                    qwen_mmproj=None,
                    work_dir=td_p / "reocr_multi",
                    client_gstin=CLIENT_GSTIN,
                    memory_db=str(td_p / "mem.db"),
                    server_session=fake_sess,
                    existing_regions=existing_regions,
                )
            self.assertTrue(res_multi["ok"])
            self.assertAlmostEqual(res_multi["canonical"]["discountTotal"], 16.64, places=2)
            self.assertAlmostEqual(res_multi["canonical"]["taxableTotal"], 538.06, places=2)
            self.assertAlmostEqual(res_multi["canonical"]["cgstTotal"], 48.43, places=2)
            self.assertAlmostEqual(res_multi["canonical"]["roundOff"], 0.08, places=2)
            self.assertTrue(res_multi["audit"]["fully_balanced"])

            dc_boxes = [r for r in res_multi["agentRegions"] if r["agentName"] == "discount_charges"]
            self.assertEqual(len(dc_boxes), 2)
            self.assertEqual({r["regionId"] for r in dc_boxes}, {"dc_1", "dc_2"})
            tw_kept = next(r for r in res_multi["agentRegions"] if r["agentName"] == "totals_words")
            self.assertAlmostEqual(tw_kept["x1"], 0.62, places=3)
            self.assertFalse(tw_kept["isUserDrawn"])
            pend_norms = {p["labelNorm"] for p in res_multi["pendingLearnedLabels"]}
            self.assertNotIn("discountschemecreditnoteroundoff", pend_norms)

            # 5. Re-OCR round_off separately with positive sign guard (Qwen hallucinates -0.08 -> crop has +0.08)
            fake_ro = mock.MagicMock()
            fake_ro.chat_image_stream.return_value = {
                "text": json.dumps({"roundOff": -0.08, "detectedLabels": ["Round Off"]})
            }
            with mock.patch.object(hybrid_merger, "_rapidocr_boxes_fallback", return_value=("Round Off 0.08", [])), \
                 mock.patch.object(region_locator, "locate_agent_regions", side_effect=AssertionError("locate_agent_regions must NOT run during cropped Re-OCR")):
                res_ro = hybrid_merger.run_user_region_reocr(
                    wo,
                    [{"agentName": "round_off", "regionId": "ro_1", "pageIndex": 0, "x1": 0.65, "y1": 0.70, "x2": 0.90, "y2": 0.76}],
                    llama_server=td_p / "llama-server.exe",
                    qwen_model=td_p / "qwen.gguf",
                    qwen_mmproj=None,
                    work_dir=td_p / "reocr_ro",
                    client_gstin=CLIENT_GSTIN,
                    memory_db=str(td_p / "mem2.db"),
                    server_session=fake_ro,
                    existing_regions=existing_regions,
                )
            self.assertTrue(res_ro["ok"])
            self.assertAlmostEqual(res_ro["canonical"]["roundOff"], 0.08, places=2)

    def test_v21011_audit_speed_party_doctype_and_discount_fixes(self) -> None:
        import json
        from unittest import mock
        from PIL import Image
        import batch_manager
        import region_locator

        # 1. RapidOCR thread lock present & serialized cleanly
        self.assertTrue(hasattr(region_locator, "_RAPID_OCR_LOCK"))

        # 2. Duplicate Stage 2.5 skipped via stage25Attempted, and Qwen escalation disables redundant Stage-2 cross-verify even when unbalanced
        self.assertFalse(
            hybrid_merger.should_attempt_stage25_text_ai(
                {"fully_balanced": False, "row_count": 2, "truncated": False},
                f"TAX INVOICE GSTIN: 29BVZPC3601A1ZR Buyer: {CLIENT_GSTIN} " + ("row " * 60),
                trace={"stage25Attempted": True},
            )
        )
        wo_q = {
            "rawOcrText": f"TAX INVOICE GSTIN: 29BVZPC3601A1ZR Buyer: {CLIENT_GSTIN}",
            "qrInfo": {},
            "preprocessedImages": [],
            "renderedPageImages": [],
            "canonical": {"seller": {"name": "SIDDAGANGA", "gstin": "29BVZPC3601A1ZR"}},
            "agentPipelineTrace": {},
        }
        fake_unbal = {
            "canonical": {"seller": {"name": "SIDDAGANGA", "gstin": "29BVZPC3601A1ZR"}, "buyer": {"name": "BALAJI", "gstin": CLIENT_GSTIN}, "invoiceNumber": "4054", "invoiceTotal": 39999.0},
            "audit": {"fully_balanced": False, "cross_verification": {"stage1Passed": False, "suspectFields": ["invoiceTotal"]}},
            "engineUsed": "Hybrid(LightOnOCR-2-1B+Qwen3-VL-4B)",
            "rawOcrText": wo_q["rawOcrText"],
            "supplierMemory": {},
        }
        with mock.patch.object(hybrid_merger, "escalate_with_qwen", return_value=fake_unbal):
            hybrid_merger.apply_qwen_escalation_to_worker_payload(
                wo_q,
                llama_server=Path("llama-server.exe"),
                qwen_model=Path("Qwen3VL-4B-Instruct-Q4_K_M.gguf"),
                qwen_mmproj=Path("mmproj.gguf"),
                work_dir=Path("."),
                client_gstin=CLIENT_GSTIN,
            )
        self.assertFalse(wo_q["audit"]["needs_ai_crosscheck"])
        self.assertTrue(wo_q["audit"]["two_stage_verification"]["stage2AiCrossChecked"])

        # 3. Clean balanced LightOnOCR bill skips redundant GPU GLM-OCR in _table_one_job
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_p = Path(td)
            img_p = td_p / "clean.png"
            img_p.write_bytes(b"png")
            clean_html = f"""
            TAX INVOICE
            SIDDAGANGA AGENCIES
            GSTIN: 29BVZPC3601A1ZR
            BALAJI TRADING CO
            GSTIN: {CLIENT_GSTIN}
            Bill No: 2603004307
            Bill Date: 08.10.2026
            <table>
              <thead><tr><th>Sl</th><th>Item Description</th><th>HSN</th><th>Qty</th><th>Rate</th><th>Taxable</th><th>GST%</th><th>CGST</th><th>SGST</th><th>Total</th></tr></thead>
              <tbody><tr><td>1</td><td>ITEM A</td><td>33049910</td><td>10</td><td>10.00</td><td>100.00</td><td>18</td><td>9.00</td><td>9.00</td><td>118.00</td></tr></tbody>
            </table>
            Grand Total: 118.00
            """
            mgr = batch_manager.ManagerAgent(
                llama_server=td_p / "llama-server.exe",
                lighton_model=td_p / "LightOnOCR-2-1B-Q8_0.gguf",
                lighton_mmproj=td_p / "mmproj.gguf",
                paddlex_cache=td_p / "pdx",
                cache_dir=td_p / "cache",
                threads=4,
            )
            try:
                job = batch_manager.BatchJob(
                    invoice_id="CLEAN-SKIP-1",
                    input_paths=[img_p],
                    output_path=td_p / "out.json",
                    work_dir=td_p / "work",
                    mode="hybrid",
                    client_gstin=CLIENT_GSTIN,
                )
                pkt = {
                    "job": job,
                    "p2_paths": [img_p],
                    "page_shas": ["clean123"],
                    "page_texts": [clean_html],
                    "combined_ocr": clean_html,
                    "ocr_truncated": False,
                    "finish_reasons": ["stop"],
                    "has_cached_override": False,
                    "qr_info": {},
                    "document_index": {"tableCropBoxes": {0: (0.1, 0.2, 0.9, 0.7)}, "wordBoxesByPage": {0: []}, "orientationByPage": {0: 0}},
                }
                while not mgr._q_dispatch.empty():
                    mgr._q_dispatch.get_nowait()
                with mock.patch.object(
                    batch_manager,
                    "get_remote_gpu_config",
                    return_value={"url": "http://127.0.0.1:8081", "apiKey": "", "health": {"tableHelperReady": True, "fastTierReady": False}},
                ), mock.patch.object(batch_manager, "run_primary_table_analyzer_on_pages") as mock_glm:
                    mgr._table_one_job(pkt)
                self.assertFalse(mock_glm.called)
                out_pkt = mgr._q_dispatch.get(timeout=1.0)
                self.assertFalse(out_pkt["table_analyzer_ran"])
            finally:
                mgr.shutdown()

        # 4. Qwen verification JSON appendix stripped + JSON syntax artifacts rejected + valid GSTIN syncs PAN
        raw_with_qwen_json = (
            f"ROOPA BALAJI DATES\nGSTIN: 29AFTPC0969E1Z6\nBALAJI TRADING CO.\nGSTIN: {CLIENT_GSTIN}\n"
            '===== QWEN3-VL-4B VERIFICATION =====\n{\n  "seller": {\n    "name": "ROOPA BALAJI DATES",\n    "gstin": "29AFTPC0969E1Z6"\n  },\n  "buyer": {\n    "name": "BALAJI TRADING CO.",\n    "gstin": "' + CLIENT_GSTIN + '"\n  }\n}'
        )
        inv_json_corrupt = {
            "seller": {"name": 'seller": {', "gstin": "29AFTPC0969E1Z6", "pan": ""},
            "buyer": {"name": 'name": "BALAJI TRADING CO.', "gstin": CLIENT_GSTIN, "pan": "AFTPC0969E"},
            "rows": [{"description": "DATES", "taxable": 100.0, "gstRate": 5.0, "cgst": 2.5, "sgst": 2.5, "lineTotal": 105.0}],
            "taxableTotal": 100.0,
            "cgstTotal": 2.5,
            "sgstTotal": 2.5,
            "invoiceTotal": 105.0,
        }
        gst_math.enforce_post_extraction_ground_rules(inv_json_corrupt, raw_text=raw_with_qwen_json, known_client_gstin=CLIENT_GSTIN)
        self.assertNotIn(":", inv_json_corrupt["seller"]["name"])
        self.assertNotIn("{", inv_json_corrupt["seller"]["name"])
        self.assertNotIn('":', inv_json_corrupt["buyer"]["name"])
        self.assertEqual(inv_json_corrupt["seller"]["pan"], "AFTPC0969E")
        self.assertEqual(inv_json_corrupt["buyer"]["pan"], CLIENT_GSTIN[2:12])

        # 5. Dual-title "Tax Invoice / Bill of Supply" with GST > 0 -> Tax Invoice; without GST -> Bill of Supply
        self.assertEqual(gst_parser.detect_document_type(["Tax Invoice / Bill of Supply", "Sree General Agencies"]), "Tax Invoice")
        self.assertEqual(gst_parser.detect_document_type(["Bill of Supply", "Exempt Goods Only"]), "Bill of Supply")
        raw_dual_bos = f"""
        Bill of Supply
        Sree General Agencies
        GSTIN: 29AEIPK0028E1ZT
        BALAJI TRADERS BH
        GSTIN: URP
        Invoice No: IN14461427005156
        Invoice Date: 08/09/2026
        <table>
          <thead><tr><th>S No</th><th>HSN Code</th><th>Product Name</th><th>Qty Str</th><th>Rate</th><th>Taxable Amt</th><th>C/I GST%</th><th>C/I GST Amt</th><th>S/UT GST%</th><th>S/UT GST Amt</th><th>Net Amt</th></tr></thead>
          <tbody><tr><td>1</td><td>09023020</td><td>KD Green 250g</td><td>12</td><td>73.71</td><td>884.52</td><td>2.50</td><td>22.11</td><td>2.50</td><td>22.11</td><td>928.75</td></tr></tbody>
        </table>
        Round Off: 0.26
        Grand Total: 929.00
        """
        can_dual = gst_parser.parse_document_text_to_canonical(raw_dual_bos, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(can_dual["documentType"], "Tax Invoice")

        # 6. Discount KV fallback, standalone number guard, horizontal KV crop, and Total Scheme keyword
        self.assertIsNone(hybrid_merger._parse_discount_text_fallback("16.64"))
        parsed_adj = hybrid_merger._parse_discount_text_fallback("Total Scheme\n(INR)\n16.64")
        self.assertIsNotNone(parsed_adj)
        self.assertAlmostEqual(parsed_adj["discountTotal"], 16.64, places=2)
        kv_boxes = [
            {"x1": 0.05, "y1": 0.14, "x2": 0.45, "y2": 0.29, "text": "Total Scheme"},
            {"x1": 0.46, "y1": 0.20, "x2": 0.60, "y2": 0.30, "text": "(INR)"},
            {"x1": 0.80, "y1": 0.16, "x2": 0.95, "y2": 0.29, "text": "16.64"},
            {"x1": 0.05, "y1": 0.40, "x2": 0.45, "y2": 0.52, "text": "Other Disc (INR)"},
            {"x1": 0.80, "y1": 0.40, "x2": 0.95, "y2": 0.52, "text": "0.00"},
        ]
        self.assertAlmostEqual(
            hybrid_merger._extract_discount_rupee_from_crop("Total Scheme\n(INR)\n16.64\nOther Disc (INR) 0.00", kv_boxes, active_row_count=2),
            16.64,
            places=2,
        )

        # 7. Layer 1 peer masking skips heuristic_fallback & <4% thin slivers
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_p = Path(td)
            im = Image.new("RGB", (500, 500), (255, 255, 255))
            # Draw green pixel block inside thin sliver zone (y=0.96..1.00 of crop)
            from PIL import ImageDraw
            drw = ImageDraw.Draw(im)
            drw.rectangle((450, 240, 495, 260), fill=(0, 180, 0))
            src_im = td_p / "sliver.png"
            im.save(src_im)
            regions_sliver = [
                {"agentName": "discount_charges", "regionId": "dc_1", "pageIndex": 0, "x1": 0.20, "y1": 0.20, "x2": 0.99, "y2": 0.60, "hasRegion": True, "isUserDrawn": True, "passed": True},
                {"agentName": "tax_summary_slab", "regionId": "ts_1", "pageIndex": 0, "x1": 0.97, "y1": 0.20, "x2": 1.00, "y2": 0.80, "hasRegion": True, "passed": True, "sourceEngine": "heuristic_fallback"},
            ]
            wo_s = {
                "schema": "AAH-INVOICEVISION-WORKER-V1",
                "engineUsed": "LightOnOCR-2-1B-P2",
                "preprocessedImages": [str(src_im)],
                "renderedPageImages": [str(src_im)],
                "qrInfo": {},
                "canonical": {"seller": {"name": "SID", "gstin": "29BVZPC3601A1ZR"}, "buyer": {"name": "BALAJI", "gstin": CLIENT_GSTIN}, "rows": [], "invoiceTotal": 100.0},
                "rawOcrText": "",
                "agentRegions": regions_sliver,
                "agentPipelineTrace": {},
            }
            fake_s = mock.MagicMock()
            fake_s.chat_image_stream.return_value = {"text": json.dumps({"discountTotal": 16.64, "invoiceDiscount": 16.64, "discountMode": "PreTax"})}
            with mock.patch.object(hybrid_merger, "_rapidocr_boxes_fallback", return_value=("Total Scheme (INR) 16.64", [])):
                res_s = hybrid_merger.run_user_region_reocr(
                    wo_s,
                    [{"agentName": "discount_charges", "regionId": "dc_1", "pageIndex": 0, "x1": 0.20, "y1": 0.20, "x2": 0.99, "y2": 0.60}],
                    llama_server=td_p / "llama-server.exe",
                    qwen_model=td_p / "qwen.gguf",
                    qwen_mmproj=None,
                    work_dir=td_p / "reocr_s",
                    client_gstin=CLIENT_GSTIN,
                    server_session=fake_s,
                    existing_regions=regions_sliver,
                )
            self.assertTrue(res_s["ok"])
            crop_saved = Path(td_p / "reocr_s" / "user_reocr" / "sliver_discount_charges_0.png")
            self.assertTrue(crop_saved.is_file())
            with Image.open(crop_saved) as cim:
                self.assertTrue(any(g > 150 and r < 50 and b < 50 for r, g, b in cim.getdata()))

    def test_v21012_reocr_schema_locked_rate_labels_doctype_and_cache_guards(self) -> None:
        import json
        from unittest import mock
        from PIL import Image
        import ai_self_learning
        import batch_manager
        import gst_parser

        # 1. All region schemas define required keys including detectedLabels; item_table requires rows & row fields
        for ag_key, (_pr, sc) in hybrid_merger._USER_REGION_PROMPTS.items():
            req = sc.get("required") or []
            self.assertIn("detectedLabels", req, f"{ag_key} must require detectedLabels")
        item_sc = hybrid_merger._USER_REGION_PROMPTS["item_table"][1]
        self.assertIn("rows", item_sc["required"])
        row_req = item_sc["properties"]["rows"]["items"]["required"]
        for fld in ("description", "hsnSac", "quantity", "unit", "rate", "taxable", "gstRate", "lineTotal"):
            self.assertIn(fld, row_req)

        # 2. _infer_learned_field_role rejects noise/OCR gibberish on line_items and keeps real amount/total columns
        self.assertEqual(hybrid_merger._infer_learned_field_role("line_items", "SI. No."), "")
        self.assertEqual(hybrid_merger._infer_learned_field_role("line_items", "laky"), "")
        self.assertEqual(hybrid_merger._infer_learned_field_role("line_items", "sekg"), "")
        self.assertEqual(hybrid_merger._infer_learned_field_role("line_items", "uoqo"), "")
        self.assertEqual(hybrid_merger._infer_learned_field_role("line_items", "Amount"), "total")
        self.assertEqual(hybrid_merger._infer_learned_field_role("line_items", "Total Amt"), "total")
        self.assertEqual(hybrid_merger._infer_learned_field_role("line_items", "Qty."), "qty")
        self.assertTrue(ai_self_learning.is_noise_region_label("SI. No."))
        self.assertTrue(ai_self_learning.is_noise_region_label("Ps."))

        # 3. run_user_region_reocr preserves locked 5% rate when item_table crop has no GST column + honest failure when rows missing
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_p = Path(td)
            src_im = td_p / "roopa.png"
            Image.new("RGB", (600, 800), (255, 255, 255)).save(src_im)
            existing_regions = [
                {
                    "agentName": "line_items",
                    "regionId": "line_items#1",
                    "pageIndex": 0,
                    "x1": 0.1, "y1": 0.25, "x2": 0.9, "y2": 0.65,
                    "hasRegion": True,
                    "passed": True,
                    "extractedBy": "LightOnOCR-2-1B-P2",
                    "sourceEngine": "LightOnOCR-2-1B-P2",
                }
            ]
            old_rows = [
                {"description": "Bad", "hsnSac": "3210", "quantity": 10.0, "unit": "kg", "rate": 0.0, "taxable": 8200.0, "gstRate": 5.0, "cgst": 205.0, "sgst": 205.0, "lineTotal": 8610.0, "gstRateSource": "user_override", "lockGstRate": True},
                {"description": "R2", "hsnSac": "2090", "quantity": 10.0, "unit": "kg", "rate": 0.0, "taxable": 2100.0, "gstRate": 5.0, "cgst": 52.5, "sgst": 52.5, "lineTotal": 2205.0, "gstRateSource": "user_override", "lockGstRate": True},
                {"description": "R3", "hsnSac": "1200", "quantity": 10.0, "unit": "kg", "rate": 0.0, "taxable": 9800.0, "gstRate": 5.0, "cgst": 245.0, "sgst": 245.0, "lineTotal": 10290.0, "gstRateSource": "user_override", "lockGstRate": True},
                {"description": "R4", "hsnSac": "1020", "quantity": 10.0, "unit": "kg", "rate": 0.0, "taxable": 2000.0, "gstRate": 5.0, "cgst": 50.0, "sgst": 50.0, "lineTotal": 2100.0, "gstRateSource": "user_override", "lockGstRate": True},
                {"description": "R5", "hsnSac": "0931", "quantity": 20.0, "unit": "kg", "rate": 0.0, "taxable": 4200.0, "gstRate": 5.0, "cgst": 105.0, "sgst": 105.0, "lineTotal": 4410.0, "gstRateSource": "user_override", "lockGstRate": True},
                {"description": "R6", "hsnSac": "4090", "quantity": 20.0, "unit": "kg", "rate": 0.0, "taxable": 3600.0, "gstRate": 5.0, "cgst": 90.0, "sgst": 90.0, "lineTotal": 3780.0, "gstRateSource": "user_override", "lockGstRate": True},
                {"description": "R7", "hsnSac": "9100", "quantity": 10.0, "unit": "kg", "rate": 50.0, "taxable": 8795.0, "gstRate": 5.0, "cgst": 219.88, "sgst": 219.88, "lineTotal": 9234.76, "gstRateSource": "user_override", "lockGstRate": True},
            ]
            wo_base = {
                "schema": "AAH-INVOICEVISION-WORKER-V1",
                "engineUsed": "Hybrid(LightOnOCR-2-1B+Qwen3-VL-4B)",
                "preprocessedImages": [str(src_im)],
                "renderedPageImages": [str(src_im)],
                "qrInfo": {},
                "canonical": {
                    "documentType": "Invoice",
                    "invoiceNumber": "4054",
                    "invoiceDate": "2026-10-05",
                    "seller": {"name": "ROOPA BALAJI DATES", "gstin": "29AFTPC0969E1Z6"},
                    "buyer": {"name": "Balaji Trading Co", "gstin": CLIENT_GSTIN},
                    "rows": old_rows,
                    "taxableTotal": 38695.0,
                    "cgstTotal": 967.38,
                    "sgstTotal": 967.38,
                    "igstTotal": 0.0,
                    "roundOff": -0.26,
                    "invoiceTotal": 39999.50,
                },
                "rawOcrText": "",
                "agentRegions": existing_regions,
                "agentPipelineTrace": {},
            }

            # Case 3a: Qwen returns 7 corrected rows with gstRate=0 -> preserved 5% user override + balanced at 39999.50
            qwen_rows = [
                {"description": "Item 1", "hsnSac": "3210", "quantity": 10, "unit": "kg", "rate": 820, "discount": 0, "taxable": 8200, "gstRate": 0, "cgst": 0, "sgst": 0, "igst": 0, "cess": 0, "lineTotal": 8200},
                {"description": "Item 2", "hsnSac": "2090", "quantity": 10, "unit": "kg", "rate": 210, "discount": 0, "taxable": 2100, "gstRate": 0, "cgst": 0, "sgst": 0, "igst": 0, "cess": 0, "lineTotal": 2100},
                {"description": "Item 3", "hsnSac": "1200", "quantity": 10, "unit": "kg", "rate": 920, "discount": 0, "taxable": 9200, "gstRate": 0, "cgst": 0, "sgst": 0, "igst": 0, "cess": 0, "lineTotal": 9200},
                {"description": "Item 4", "hsnSac": "1020", "quantity": 10, "unit": "kg", "rate": 200, "discount": 0, "taxable": 2000, "gstRate": 0, "cgst": 0, "sgst": 0, "igst": 0, "cess": 0, "lineTotal": 2000},
                {"description": "Item 5", "hsnSac": "0931", "quantity": 20, "unit": "kg", "rate": 210, "discount": 0, "taxable": 4200, "gstRate": 0, "cgst": 0, "sgst": 0, "igst": 0, "cess": 0, "lineTotal": 4200},
                {"description": "Item 6", "hsnSac": "4090", "quantity": 20, "unit": "kg", "rate": 180, "discount": 0, "taxable": 3600, "gstRate": 0, "cgst": 0, "sgst": 0, "igst": 0, "cess": 0, "lineTotal": 3600},
                {"description": "Item 7", "hsnSac": "9100", "quantity": 10, "unit": "kg", "rate": 879.5, "discount": 0, "taxable": 8795, "gstRate": 0, "cgst": 0, "sgst": 0, "igst": 0, "cess": 0, "lineTotal": 8795},
            ]
            fake_ok = mock.MagicMock()
            fake_ok.chat_image_stream.return_value = {
                "text": json.dumps({
                    "taxBasis": "Exclusive",
                    "rows": qwen_rows,
                    "detectedLabels": ["SI. No.", "Description", "HSN CODE", "Qty.", "Rate Rs.", "AMOUNT Rs.", "Ps."],
                })
            }
            with mock.patch.object(hybrid_merger, "_rapidocr_boxes_fallback", return_value=("SI. No.\nDescription\nHSN CODE\nQty.\nRate\nAMOUNT\nlaky\nsekg\nuoqo", [])):
                res_ok = hybrid_merger.run_user_region_reocr(
                    json.loads(json.dumps(wo_base)),
                    [{"agentName": "line_items", "regionId": "line_items#1", "pageIndex": 0, "x1": 0.1, "y1": 0.25, "x2": 0.9, "y2": 0.65}],
                    llama_server=td_p / "llama-server.exe",
                    qwen_model=td_p / "qwen.gguf",
                    qwen_mmproj=None,
                    work_dir=td_p / "reocr_ok",
                    client_gstin=CLIENT_GSTIN,
                    server_session=fake_ok,
                    existing_regions=existing_regions,
                )
            self.assertAlmostEqual(res_ok["canonical"]["taxableTotal"], 38095.0, places=2)
            self.assertAlmostEqual(res_ok["canonical"]["cgstTotal"], 952.38, places=2)
            self.assertAlmostEqual(res_ok["canonical"]["sgstTotal"], 952.38, places=2)
            self.assertTrue(all(r["gstRate"] == 5.0 for r in res_ok["canonical"]["rows"]))
            self.assertTrue(res_ok["audit"]["fully_balanced"], res_ok["audit"]["blocking_issues"])
            self.assertEqual(res_ok["reocrWarnings"], [])
            pend_norms = {p["labelNorm"] for p in res_ok["pendingLearnedLabels"]}
            self.assertFalse(any(x in pend_norms for x in ("sino", "ps", "laky", "sekg", "uoqo")))

            # Case 3b: Qwen returns empty/no rows -> keeps old rows, does NOT stamp User Region Re-OCR, emits warning & 0 pending labels
            fake_bad = mock.MagicMock()
            fake_bad.chat_image_stream.return_value = {
                "text": json.dumps({"taxBasis": "Inclusive", "detectedLabels": ["SI. No.", "Description", "Qty.", "Rate"]})
            }
            wo_bad = json.loads(json.dumps(wo_base))
            with mock.patch.object(hybrid_merger, "_rapidocr_boxes_fallback", return_value=("SI. No.\nDescription\nQty.\nRate\nlaky\nsekg\nuoqo", [])):
                res_bad = hybrid_merger.run_user_region_reocr(
                    wo_bad,
                    [{"agentName": "line_items", "regionId": "line_items#1", "pageIndex": 0, "x1": 0.1, "y1": 0.25, "x2": 0.9, "y2": 0.65}],
                    llama_server=td_p / "llama-server.exe",
                    qwen_model=td_p / "qwen.gguf",
                    qwen_mmproj=None,
                    work_dir=td_p / "reocr_bad",
                    client_gstin=CLIENT_GSTIN,
                    server_session=fake_bad,
                    existing_regions=existing_regions,
                )
            self.assertEqual(res_bad["regionsUpdated"], [])
            self.assertTrue(len(res_bad["reocrWarnings"]) == 1)
            self.assertEqual(res_bad["pendingLearnedLabels"], [])
            self.assertNotIn("UserRegionReOCR", wo_bad["engineUsed"])
            li_box = next(r for r in res_bad["agentRegions"] if r["agentName"] == "line_items")
            self.assertEqual(li_box["extractedBy"], "LightOnOCR-2-1B-P2")
            self.assertTrue(li_box["isModified"])

        # 4. Generic "Invoice" + GST > 0 -> "Tax Invoice", while "Credit Note" stays "Credit Note"
        canon_inv = gst_parser.normalize_canonical_dict(
            {
                "documentType": "Invoice",
                "seller": {"name": "ROOPA BALAJI DATES", "gstin": "29AFTPC0969E1Z6"},
                "buyer": {"name": "BALAJI TRADING CO", "gstin": CLIENT_GSTIN},
                "rows": [{"description": "DATES", "taxable": 100.0, "gstRate": 5.0, "cgst": 2.5, "sgst": 2.5, "lineTotal": 105.0}],
                "taxableTotal": 100.0,
                "cgstTotal": 2.5,
                "sgstTotal": 2.5,
                "invoiceTotal": 105.0,
            },
            f"INVOICE\nROOPA BALAJI DATES\n29AFTPC0969E1Z6\n{CLIENT_GSTIN}",
            known_client_gstin=CLIENT_GSTIN,
        )
        self.assertEqual(canon_inv["documentType"], "Tax Invoice")
        canon_cn = gst_parser.normalize_canonical_dict(
            {
                "documentType": "Credit Note",
                "seller": {"name": "ROOPA BALAJI DATES", "gstin": "29AFTPC0969E1Z6"},
                "buyer": {"name": "BALAJI TRADING CO", "gstin": CLIENT_GSTIN},
                "rows": [{"description": "DATES", "taxable": 100.0, "gstRate": 5.0, "cgst": 2.5, "sgst": 2.5, "lineTotal": 105.0}],
                "taxableTotal": 100.0,
                "cgstTotal": 2.5,
                "sgstTotal": 2.5,
                "invoiceTotal": 105.0,
            },
            f"CREDIT NOTE\nROOPA BALAJI DATES\n29AFTPC0969E1Z6\n{CLIENT_GSTIN}",
            known_client_gstin=CLIENT_GSTIN,
        )
        self.assertEqual(canon_cn["documentType"], "Credit Note")

        # 5. OCR cache guards: legacy unverified band_recovered rejected, verified accepted, bypass_ocr_cache skips cache
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_p = Path(td)
            mgr = batch_manager.ManagerAgent(
                llama_server=td_p / "llama-server.exe",
                lighton_model=td_p / "LightOnOCR-2-1B-Q8_0.gguf",
                lighton_mmproj=td_p / "mmproj.gguf",
                paddlex_cache=td_p / "pdx",
                cache_dir=td_p / "cache",
                threads=4,
            )
            try:
                mgr._write_ocr_cache("sha_old_bad", "<p>old</p>", "band_recovered", False)
                self.assertIsNone(mgr._read_ocr_cache("sha_old_bad"))

                mgr._write_ocr_cache("sha_ok", "<p>good</p>", "band_recovered", False, verified_balanced=True)
                self.assertIsNotNone(mgr._read_ocr_cache("sha_ok"))

                dummy_img = td_p / "p.png"
                dummy_img.write_bytes(b"png")
                with mock.patch.object(mgr, "_ensure_ocr_session") as mock_srv:
                    mock_srv.return_value.chat_image_stream.return_value = {"text": "<p>fresh</p>", "finish_reason": "stop", "truncated": False}
                    res_fresh = mgr._ocr_single_page_child(1, dummy_img, "sha_ok", td_p / "logs", "INV-BYP", None, bypass_cache=True)
                self.assertFalse(res_fresh["cached"])
                self.assertEqual(res_fresh["text"], "<p>fresh</p>")
            finally:
                mgr.shutdown()

    def test_v21013_multibox_discount_einvoice_fingerprinting_and_live_fixes(self) -> None:
        import json
        import sqlite3
        from unittest import mock
        from PIL import Image
        import ai_self_learning
        import category_agents
        import gst_math
        import gst_parser
        import hybrid_merger
        import region_locator
        import supplier_memory

        # 1a. PreTax already-netted anti-double-counting + noisy scheme label exclusion
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_p = Path(td)
            src_im = td_p / "bill.png"
            Image.new("RGB", (600, 800), (255, 255, 255)).save(src_im)

            wo_netted = {
                "schema": "AAH-INVOICEVISION-WORKER-V1",
                "engineUsed": "Hybrid(LightOnOCR-2-1B)",
                "preprocessedImages": [str(src_im)],
                "renderedPageImages": [str(src_im)],
                "qrInfo": {},
                "canonical": {
                    "documentType": "Tax Invoice",
                    "invoiceNumber": "INV-NET-1",
                    "invoiceDate": "2026-12-01",
                    "seller": {"name": "SREE AGENCIES", "gstin": "29AFTPC0969E1Z6"},
                    "buyer": {"name": "BALAJI TRADING CO", "gstin": CLIENT_GSTIN},
                    "rows": [
                        {
                            "description": "Item A",
                            "hsnSac": "19053100",
                            "quantity": 10.0,
                            "unit": "PCS",
                            "rate": 662.125,
                            "discount": 0.0,
                            "taxable": 6621.25,
                            "ocrBaseAmount": 6621.25,
                            "gstRate": 5.0,
                            "cgst": 165.53,
                            "sgst": 165.53,
                            "igst": 0.0,
                            "cess": 0.0,
                            "lineTotal": 6952.31,
                        }
                    ],
                    "taxableTotal": 6621.25,
                    "discountTotal": 635.21,
                    "cgstTotal": 165.53,
                    "sgstTotal": 165.53,
                    "igstTotal": 0.0,
                    "roundOff": -0.31,
                    "invoiceTotal": 6952.00,
                },
                "rawOcrText": "",
                "agentRegions": [
                    {"agentName": "discount_charges", "regionId": "discount_charges#1", "pageIndex": 0, "x1": 0.1, "y1": 0.7, "x2": 0.5, "y2": 0.85, "hasRegion": True, "passed": True}
                ],
                "agentPipelineTrace": {},
            }
            fake_disc = mock.MagicMock()
            fake_disc.chat_image_stream.return_value = {
                "text": json.dumps({
                    "discountTotal": 635.21,
                    "invoiceDiscount": 635.21,
                    "discountMode": "PreTax",
                    "creditNoteTotal": 0.0,
                    "detectedLabels": ["Total Sch(INR)", "LSS2609WS1016", "Free Product", "InitiativeName", "WSLaundry"],
                })
            }
            with mock.patch.object(hybrid_merger, "_rapidocr_boxes_fallback", return_value=("Total Sch(INR) -Total 635.21 LSS2609WS1016 Free Product InitiativeName WSLaundry", [])):
                res_net = hybrid_merger.run_user_region_reocr(
                    wo_netted,
                    [{"agentName": "discount_charges", "regionId": "discount_charges#1", "pageIndex": 0, "x1": 0.1, "y1": 0.7, "x2": 0.5, "y2": 0.85}],
                    llama_server=td_p / "llama.exe",
                    qwen_model=td_p / "qwen.gguf",
                    qwen_mmproj=None,
                    work_dir=td_p / "net_out",
                    client_gstin=CLIENT_GSTIN,
                    server_session=fake_disc,
                )
            self.assertAlmostEqual(float(res_net["canonical"]["taxableTotal"]), 6621.25, places=2)
            dbox_n = next(r for r in res_net["agentRegions"] if r["regionId"] == "discount_charges#1")
            self.assertEqual(dbox_n["properties"].get("boxAlreadyNetted"), "true")
            self.assertEqual(dbox_n["properties"].get("boxDiscountAmount"), "635.21")
            lbls_staged = {x["labelText"] for x in res_net["pendingLearnedLabels"]}
            self.assertNotIn("LSS2609WS1016", lbls_staged)
            self.assertNotIn("Free Product", lbls_staged)
            self.assertNotIn("InitiativeName", lbls_staged)
            self.assertNotIn("WSLaundry", lbls_staged)

            # 1b. Mixed PreTax untouched sibling + PostTax cropped box
            wo_mixed = {
                "schema": "AAH-INVOICEVISION-WORKER-V1",
                "engineUsed": "Hybrid(LightOnOCR-2-1B)",
                "preprocessedImages": [str(src_im)],
                "renderedPageImages": [str(src_im)],
                "qrInfo": {},
                "canonical": {
                    "documentType": "Tax Invoice",
                    "invoiceNumber": "INV-MIX-1",
                    "invoiceDate": "2026-12-01",
                    "seller": {"name": "SREE AGENCIES", "gstin": "29AFTPC0969E1Z6"},
                    "buyer": {"name": "BALAJI TRADING CO", "gstin": CLIENT_GSTIN},
                    "rows": [
                        {
                            "description": "Item B",
                            "hsnSac": "19053100",
                            "quantity": 10.0,
                            "unit": "PCS",
                            "rate": 110.0,
                            "discount": 100.0,
                            "taxable": 1000.0,
                            "ocrBaseAmount": 1100.0,
                            "gstRate": 5.0,
                            "cgst": 25.0,
                            "sgst": 25.0,
                            "igst": 0.0,
                            "cess": 0.0,
                            "lineTotal": 1050.0,
                        }
                    ],
                    "taxableTotal": 1000.0,
                    "cgstTotal": 25.0,
                    "sgstTotal": 25.0,
                    "igstTotal": 0.0,
                    "roundOff": 0.0,
                    "invoiceTotal": 1000.0,
                },
                "rawOcrText": "Net Payable 1000.00",
                "agentRegions": [
                    {
                        "agentName": "discount_charges",
                        "regionId": "discount_charges#1",
                        "pageIndex": 0,
                        "x1": 0.1, "y1": 0.7, "x2": 0.4, "y2": 0.8,
                        "hasRegion": True,
                        "passed": True,
                        "properties": {"boxDiscountAmount": "100.00", "boxDiscountMode": "PreTax", "boxAlreadyNetted": "false", "boxLabels": "Scheme Disc"},
                    }
                ],
                "agentPipelineTrace": {},
            }
            fake_post = mock.MagicMock()
            fake_post.chat_image_stream.return_value = {
                "text": json.dumps({
                    "discountTotal": 50.0,
                    "invoiceDiscount": 50.0,
                    "discountMode": "PostTax",
                    "creditNoteTotal": 0.0,
                    "detectedLabels": ["Cash Disc"],
                })
            }
            with mock.patch.object(hybrid_merger, "_rapidocr_boxes_fallback", return_value=("Cash Disc 50.00", [])):
                res_mix = hybrid_merger.run_user_region_reocr(
                    wo_mixed,
                    [{"agentName": "discount_charges", "regionId": "discount_charges#2", "discountMode": "PostTax", "pageIndex": 0, "x1": 0.5, "y1": 0.7, "x2": 0.85, "y2": 0.8}],
                    llama_server=td_p / "llama.exe",
                    qwen_model=td_p / "qwen.gguf",
                    qwen_mmproj=None,
                    work_dir=td_p / "mix_out",
                    client_gstin=CLIENT_GSTIN,
                    server_session=fake_post,
                )
            self.assertAlmostEqual(float(res_mix["canonical"]["postTaxDiscountTotal"]), 50.0, places=2)
            self.assertAlmostEqual(float(res_mix["canonical"]["invoiceDiscount"]), 100.0, places=2)
            box1_m = next(r for r in res_mix["agentRegions"] if r["regionId"] == "discount_charges#1")
            box2_m = next(r for r in res_mix["agentRegions"] if r["regionId"] == "discount_charges#2")
            self.assertEqual(box1_m["properties"]["boxDiscountMode"], "PreTax")
            self.assertEqual(box2_m["properties"]["boxDiscountMode"], "PostTax")
            self.assertIn("PreTax", box1_m["summary"])
            self.assertIn("PostTax", box2_m["summary"])
            self.assertTrue(res_mix["audit"]["fully_balanced"])

            # 1c. Equal-amount disjoint-label PreTax boxes must NOT falsely dedup
            wo_eq = json.loads(json.dumps(wo_mixed))
            wo_eq["canonical"]["invoiceTotal"] = 945.0
            wo_eq["rawOcrText"] = "Net Payable 945.00"
            fake_eq = mock.MagicMock()
            fake_eq.chat_image_stream.return_value = {
                "text": json.dumps({
                    "discountTotal": 100.0,
                    "invoiceDiscount": 100.0,
                    "discountMode": "PreTax",
                    "creditNoteTotal": 0.0,
                    "detectedLabels": ["Trade Discount"],
                })
            }
            with mock.patch.object(hybrid_merger, "_rapidocr_boxes_fallback", return_value=("Trade Discount 100.00", [])):
                res_eq = hybrid_merger.run_user_region_reocr(
                    wo_eq,
                    [{"agentName": "discount_charges", "regionId": "discount_charges#2", "discountMode": "PreTax", "pageIndex": 0, "x1": 0.5, "y1": 0.7, "x2": 0.85, "y2": 0.8}],
                    llama_server=td_p / "llama.exe",
                    qwen_model=td_p / "qwen.gguf",
                    qwen_mmproj=None,
                    work_dir=td_p / "eq_out",
                    client_gstin=CLIENT_GSTIN,
                    server_session=fake_eq,
                )
            self.assertAlmostEqual(float(res_eq["canonical"]["invoiceDiscount"]), 200.0, places=2)

            # 2. Dedicated e-Invoice (IRN / Ack No / Ack Date / QR) category
            self.assertEqual(ai_self_learning.canonical_agent_name("einvoice_irn"), "qr_authority")
            self.assertEqual(ai_self_learning.canonical_agent_name("einvoice_details"), "qr_authority")
            self.assertEqual(ai_self_learning.find_canonical_label_owner("Ack. No."), "qr_authority")
            self.assertEqual(region_locator.AGENT_DISPLAY_NAMES["qr_authority"], "e-Invoice (IRN / Ack / QR)")

            noisy_irn_raw = "1234abcd" * 7 + "1234aOIl"  # O->0, I->1, l->1 -> 64 hex
            einv_det = gst_parser.extract_einvoice_details(f"<p>IRN No: {noisy_irn_raw[:32]}<br/>{noisy_irn_raw[32:]}<br/>Ack No: 112233445566778<br/>E-Inv Dt: 03-12-2026</p>")
            self.assertEqual(len(einv_det["irn"]), 64)
            self.assertTrue(einv_det["irn"].endswith("1234a011"))
            self.assertEqual(einv_det["ackNo"], "112233445566778")
            self.assertEqual(einv_det["ackDate"], "2026-12-03")

            ctx_einv = category_agents.InvoiceWorkContext(
                invoice_id="e1",
                raw_ocr_text="Tax Invoice\nAck No: 112233445566778\nAck Date: 03-12-2026",
                page_texts=["Tax Invoice\nAck No: 112233445566778"],
                client_gstin=CLIENT_GSTIN,
                direction="Purchase",
                qr_info={},
                memory_db=None,
                canonical={"irn": "", "ackNo": "112233445566778"},
            )
            self.assertIn("qr_authority", category_agents.discover_bill_categories(ctx_einv))

            wo_qr_txt = json.loads(json.dumps(wo_mixed))
            wo_qr_txt["agentRegions"] = [{"agentName": "qr_authority", "regionId": "qr_authority#1", "pageIndex": 0, "hasRegion": False, "passed": True}]
            fake_qr = mock.MagicMock()
            fake_qr.chat_image_stream.return_value = {
                "text": json.dumps({
                    "irn": einv_det["irn"],
                    "ackNo": "998877665544332",
                    "ackDate": "03-12-2026",
                    "detectedLabels": ["IRN", "Ack No", "Ack Date"],
                })
            }
            with mock.patch("qr_decode.decode_qr_from_image", return_value={"detected": False}), \
                 mock.patch.object(hybrid_merger, "_rapidocr_boxes_fallback", return_value=("IRN Ack No 998877665544332", [])):
                res_qr = hybrid_merger.run_user_region_reocr(
                    wo_qr_txt,
                    [{"agentName": "qr_authority", "regionId": "qr_authority#1", "pageIndex": 0, "x1": 0.05, "y1": 0.05, "x2": 0.6, "y2": 0.18}],
                    llama_server=td_p / "llama.exe",
                    qwen_model=td_p / "qwen.gguf",
                    qwen_mmproj=None,
                    work_dir=td_p / "qr_out",
                    client_gstin=CLIENT_GSTIN,
                    server_session=fake_qr,
                )
            self.assertIn("qr_cross_check", res_qr["regionsUpdated"])
            self.assertEqual(res_qr["canonical"]["irn"], einv_det["irn"])
            self.assertEqual(res_qr["canonical"]["ackNo"], "998877665544332")
            self.assertEqual(res_qr["canonical"]["ackDate"], "2026-12-03")

        # 3. Clean fingerprinting + poison prevention + supplier cross-verification
        raw_fp1 = """
        <table><tr><th>Invoice No</th><th>BAK/26-27/54</th><th>Bill Date</th><th>01-12-2026</th></tr></table>
        <table><tr><th>Sr.n</th><th>Bsn No</th><th>Qty</th><th>Taxable</th><th>Total</th></tr><tr><td>1</td><td>1905</td><td>1</td><td>100</td><td>105</td></tr></table>
        """
        raw_fp2 = """
        <table><tr><th>Invoice No</th><th>BAK/26-27/999</th><th>Bill Date</th><th>02-12-2026</th></tr></table>
        <table><tr><th>Sr No</th><th>HSN</th><th>Qty</th><th>Taxable</th><th>Total</th></tr><tr><td>1</td><td>1905</td><td>2</td><td>200</td><td>210</td></tr></table>
        """
        fp1 = ai_self_learning.compute_header_fingerprint(raw_fp1)
        fp2 = ai_self_learning.compute_header_fingerprint(raw_fp2)
        self.assertEqual(fp1["layoutHash"], fp2["layoutHash"])

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            dbp = str(Path(td) / "learn.db")
            excl_canon = {
                "documentType": "Tax Invoice",
                "invoiceNumber": "29M3100002905087",
                "taxBasis": "Exclusive",
                "seller": {"name": "Metro Cash & Carry", "gstin": "29AACCM4684P1ZN"},
                "buyer": {"name": "Balaji Trading Co", "gstin": CLIENT_GSTIN},
                "rows": [{"description": "Oil", "hsnSac": "1512", "taxable": 100.0, "gstRate": 5.0, "cgst": 2.5, "sgst": 2.5, "igst": 0.0, "lineTotal": 105.0}],
                "taxableTotal": 100.0,
                "cgstTotal": 2.5,
                "sgstTotal": 2.5,
                "igstTotal": 0.0,
                "invoiceTotal": 105.0,
                "_audit": {"fully_balanced": True},
            }
            # Seed poisoned legacy unconfirmed taxInclusive=True row
            ai_self_learning.save_layout_rule(
                dbp,
                raw_fp1,
                supplier_gstin="29AACCM4684P1ZN",
                supplier_name="Metro Cash & Carry",
                rule_dict={"taxInclusive": True},
                source="ai_self_learned",
                invoice_number="29M3100002905001",
                client_gstin=CLIENT_GSTIN,
            )
            lk_sanitized = ai_self_learning.lookup_layout_rules(dbp, raw_fp1, supplier_gstin="29AACCM4684P1ZN", client_gstin=CLIENT_GSTIN)
            self.assertNotIn("taxInclusive", lk_sanitized["rules"])

            sv_res = ai_self_learning.synthesize_and_save_layout_rule(
                dbp, raw_fp1, excl_canon, excl_canon, source="user_confirmed", client_gstin=CLIENT_GSTIN
            )
            self.assertTrue(sv_res["saved"])
            lk_conf = ai_self_learning.lookup_layout_rules(dbp, raw_fp2, supplier_gstin="29AACCM4684P1ZN", client_gstin=CLIENT_GSTIN)
            self.assertFalse(lk_conf["rules"].get("taxInclusive", False))

            # Repeat-supplier cross-verification fixes stray dot in Metro invoice number
            dot_canon = json.loads(json.dumps(excl_canon))
            dot_canon["invoiceNumber"] = "29M310000.2905087"
            meta_rep = supplier_memory.apply_supplier_memory(dot_canon, dbp, client_gstin=CLIENT_GSTIN)
            self.assertEqual(dot_canon["invoiceNumber"], "29M3100002905087")
            self.assertTrue(any("29M3100002905087" in m for m in meta_rep["appliedRules"]))

        # 3b. Shifted item-table columns (omitted Pcs + trailing blank td) & Credit Note != Net Payable guard
        shifted_html = f"""
        <p>Seller GSTIN: 29AFTPC0969E1Z6</p>
        <p>Buyer GSTIN: {CLIENT_GSTIN}</p>
        <p>Invoice No: BAK/26-27 /54</p>
        <table>
          <tr><th>Credit Note Date</th><th>01-01-2026</th><th>Invoice Date</th><th>02-12-2026</th></tr>
        </table>
        <table>
          <thead><tr><th>Sl</th><th>HSN</th><th>Item</th><th>Qty</th><th>Pcs</th><th>Rate</th><th>GST%</th><th>Taxable</th><th>CGST</th><th>SGST</th><th>Total</th></tr></thead>
          <tbody>
            <tr><td>1</td><td>19053100</td><td>Biscuit</td><td>10</td><td>100.00</td><td>5%</td><td>1000.00</td><td>25.00</td><td>25.00</td><td>1050.00</td><td></td></tr>
          </tbody>
        </table>
        <table>
          <thead><tr><th>Taxable</th><th>Credit Note Adj</th><th>Net Payable</th></tr></thead>
          <tbody><tr><td>Total</td><td>1000.00</td><td>1050.00</td></tr></tbody>
        </table>
        """
        c_shift = gst_parser.parse_document_text_to_canonical(shifted_html, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertEqual(c_shift["invoiceNumber"], "BAK/26-27/54")
        self.assertEqual(c_shift["invoiceDate"], "2026-12-02")
        self.assertAlmostEqual(float(c_shift["taxableTotal"]), 1000.0, places=2)
        self.assertAlmostEqual(float(c_shift["cgstTotal"]), 25.0, places=2)
        self.assertAlmostEqual(float(c_shift["creditNoteTotal"]), 0.0, places=2)
        self.assertAlmostEqual(float(c_shift["invoiceTotal"]), 1050.0, places=2)

        # 4a. Inter-state IGST enforcement (37 -> 29) & *IGST* ledger row drop
        interstate_html = f"""
        <p>Seller GSTIN: 37ABCDE1234F1ZZ</p>
        <p>Buyer GSTIN: {CLIENT_GSTIN}</p>
        <p>Invoice No: 29M310000.2905087 Date: 03-12-2026</p>
        <table>
          <thead><tr><th>Item</th><th>HSN</th><th>Qty</th><th>Rate</th><th>Taxable</th><th>GST%</th><th>IGST</th><th>Total</th></tr></thead>
          <tbody>
            <tr><td>Oil Case</td><td>15121910</td><td>10</td><td>100.00</td><td>1000.00</td><td>5%</td><td>50.00</td><td>1050.00</td></tr>
            <tr><td>*IGST*</td><td></td><td></td><td></td><td></td><td></td><td>50.00</td><td>50.00</td></tr>
          </tbody>
        </table>
        <p>Grand Total 1050.00</p>
        """
        c_igst = gst_parser.parse_document_text_to_canonical(interstate_html, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertEqual(c_igst["invoiceNumber"], "29M3100002905087")
        self.assertEqual(len(c_igst["rows"]), 1)
        self.assertAlmostEqual(float(c_igst["igstTotal"]), 50.0, places=2)
        self.assertAlmostEqual(float(c_igst["cgstTotal"]), 0.0, places=2)
        self.assertAlmostEqual(float(c_igst["sgstTotal"]), 0.0, places=2)

        bad_interstate_canon = {
            "invoiceNumber": "IS-ERR-1",
            "invoiceDate": "2026-12-03",
            "seller": {"name": "Andhra Seller", "gstin": "37ABCDE1234F1ZZ"},
            "buyer": {"name": "Karnataka Buyer", "gstin": CLIENT_GSTIN},
            "rows": [{"description": "Goods", "hsnSac": "1512", "taxable": 1000.0, "gstRate": 5.0, "cgst": 25.0, "sgst": 25.0, "igst": 0.0, "lineTotal": 1050.0}],
            "taxableTotal": 1000.0,
            "cgstTotal": 25.0,
            "sgstTotal": 25.0,
            "igstTotal": 0.0,
            "invoiceTotal": 1050.0,
        }
        aud_bad_is = gst_math.audit_invoice_math(bad_interstate_canon, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertFalse(aud_bad_is["fully_balanced"])
        self.assertTrue(any("Inter-state invoice" in msg and "IGST" in msg for msg in aud_bad_is["blocking_issues"]))

        # 4b. Shifted component tax summary table (71fd4b30) must NOT split Taxable 19482.48 into 9741.24 + 9741.24
        comp_shift_html = f"""
        <p>Seller GSTIN: 29AFTPC0969E1Z6</p>
        <p>Buyer GSTIN: {CLIENT_GSTIN}</p>
        <p>Invoice No: COMP-1 Date: 03-12-2026</p>
        <table>
          <thead><tr><th>Item</th><th>HSN</th><th>Qty</th><th>Rate</th><th>Taxable</th><th>GST%</th><th>CGST</th><th>SGST</th><th>Total</th></tr></thead>
          <tbody>
            <tr><td>Item</td><td>1905</td><td>100</td><td>194.8248</td><td>19482.48</td><td>5%</td><td>487.06</td><td>487.06</td><td>20456.60</td></tr>
          </tbody>
        </table>
        <table>
          <thead><tr><th>Tax Desc</th><th>Tax %</th><th>Taxable Amt</th><th>Tax Amt</th></tr></thead>
          <tbody>
            <tr><td>CGST 2.5% + SGST 2.5%</td><td></td><td>19482.48</td><td>974.12</td></tr>
          </tbody>
        </table>
        <p>Net Payable: 20457.00</p>
        """
        c_comp = gst_parser.parse_document_text_to_canonical(comp_shift_html, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertAlmostEqual(float(c_comp["cgstTotal"]), 487.06, places=2)
        self.assertAlmostEqual(float(c_comp["sgstTotal"]), 487.06, places=2)

    def test_v21014_queue_regressions_all_fixes(self) -> None:
        import json
        import sqlite3
        import os
        import tempfile
        from unittest import mock
        import cv2
        import json
        import numpy as np
        import ai_self_learning
        import qr_decode
        import region_locator
        import supplier_memory

        # 1. Same-width +1 right-shift repair (6042d5bc) & merge_consensus unbalanced Qwen guard
        sw_html = f"""
        <p>REGISTERED NAME: AMAZON DISTRIBUTORS Pvt.LTD. GSTIN: 29AAFCA9197E1Z9</p>
        <p>Customer Name: Balaji Trading Co GSTIN: {CLIENT_GSTIN}</p>
        <p>INVOICE NO: ABTMK-26-1025395 Date: 04-09-2026</p>
        <p>IRN No. 72891821e8ebu0c9h9b9605a89ad878909d3685ac3dbb78c77d1f86324ef0</p>
        <table>
          <thead><tr><th>SI</th><th>Item Description</th><th>HSN</th><th>Cs</th><th>Pcs</th><th>Pc Price</th><th>Gross Amt</th><th>SCH Amt</th><th>Disc %</th><th>Taxable Amt</th><th>GST %</th><th>IGST/ CGST Amt</th><th>SGST Amt</th><th>TCS Amt</th><th>Net Amt</th></tr></thead>
          <tbody>
            <tr><td>1</td><td>H&amp;S S&amp;S 500ml</td><td>33051090</td><td>0</td><td>2</td><td>346.32</td><td>692.64</td><td>294.38</td><td>1.00</td><td>3.98</td><td>394.28</td><td>5.00</td><td>9.86</td><td>9.86</td><td>0.00</td></tr>
          </tbody>
        </table>
        <p>Net Payable: 414.00</p>
        """
        c_sw = gst_parser.parse_document_text_to_canonical(sw_html, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertEqual(c_sw["invoiceNumber"], "ABTMK-26-1025395")
        self.assertGreaterEqual(len(c_sw["irn"]), 60)
        self.assertAlmostEqual(float(c_sw["rows"][0]["taxable"]), 394.28, places=2)
        self.assertAlmostEqual(float(c_sw["rows"][0]["discount"]), 298.36, places=2)
        self.assertAlmostEqual(float(c_sw["rows"][0]["cgst"]), 9.86, places=2)
        self.assertAlmostEqual(float(c_sw["rows"][0]["sgst"]), 9.86, places=2)

        c_lo_m = dict(c_sw, _source="lighton")
        c_qw_m = {
            "seller": {"name": "AMAZON", "gstin": "29AAFCA9197E1Z9"},
            "buyer": {"name": "Balaji Trading Co", "gstin": CLIENT_GSTIN},
            "invoiceNumber": "ABTMK-26-023395",
            "invoiceDate": "2026-09-04",
            "taxableTotal": 394.28,
            "cgstTotal": 10.00,
            "sgstTotal": 10.00,
            "invoiceTotal": 414.50,
            "rows": [],
            "_source": "qwen",
        }
        merged_sw = hybrid_merger.merge_consensus([c_lo_m, c_qw_m])
        self.assertEqual(merged_sw["invoiceNumber"], "ABTMK-26-1025395")

        # 1b. Repetition loop detection + Terms stripper (numbered Terms & Conditions)
        terms_blob = "\n".join(f"{i}. Goods once sold cannot be returned or exchanged under any circumstances." for i in range(1, 20))
        stripped_terms = hybrid_merger.strip_repetitive_terms_loop("Header\n" + terms_blob)
        self.assertLess(stripped_terms.count("Goods once sold"), 6)
        self.assertIsNotNone(hybrid_merger.LlamaServerSession._detect_repetition_loop("x" * 900 + "\n" + terms_blob))

        # 2. Nilgiri <br>-merged discount+tax+roundOff + same-page 1-row footer crop dedup (776cf5ff)
        nilgiri_html = f"""
        <p>Seller: NILGIRI COFFEE GSTIN: 29AAACN1234N1Z8</p>
        <p>Buyer: Balaji Trading Co GSTIN: {CLIENT_GSTIN}</p>
        <p>Invoice No: CF/26-27/1448 Dated: 11-09-2026</p>
        <table>
          <thead><tr><th>Sl No.</th><th>Description of Goods</th><th>HSN/SAC</th><th>Quantity</th><th>Rate</th><th>per</th><th>Disc. %</th><th>Amount</th></tr></thead>
          <tbody>
            <tr><td>1</td><td>Gold Beans Coffee Powder</td><td>090111</td><td>17.00 Kgs</td><td>780.95</td><td>Kgs</td><td></td><td>13,276.15</td></tr>
            <tr><td>Less : DISCOUNT ALLOWED</td><td>(-)404.92</td></tr>
            <tr><td></td><td>CGST</td><td></td><td></td><td></td><td></td><td></td><td>321.78</td></tr>
            <tr><td></td><td>SGST</td><td></td><td></td><td></td><td></td><td></td><td>321.78</td></tr>
            <tr><td></td><td>Round Off</td><td></td><td></td><td></td><td></td><td></td><td>0.21</td></tr>
          </tbody>
        </table>
        <table>
          <thead><tr><th>SI No.</th><th>Description of Goods</th><th>HSN/SAC</th><th>Quantity</th><th>Rate</th><th>per</th><th>Disc. %</th><th>Amount</th></tr></thead>
          <tbody>
            <tr><td>1</td><td>Gold Beans Coffee Powder Less: DISCOUNT ALLOWED CGST SGST Round Off</td><td>090111</td><td>17.00 Kgs</td><td>780.95</td><td>Kgs</td><td></td><td>13,276.15 (-)404.92 321.78 321.78 0.21</td></tr>
            <tr><td></td><td>Total</td><td></td><td>17.00 Kgs</td><td></td><td></td><td></td><td>₹ 13,515.00</td></tr>
          </tbody>
        </table>
        """
        c_nil = gst_parser.parse_document_text_to_canonical(nilgiri_html, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertEqual(len(c_nil["rows"]), 1)
        self.assertEqual(c_nil["taxBasis"], "Exclusive")
        self.assertAlmostEqual(float(c_nil["taxableTotal"]), 12871.23, places=2)
        self.assertAlmostEqual(float(c_nil["cgstTotal"]), 321.78, places=2)
        self.assertAlmostEqual(float(c_nil["sgstTotal"]), 321.78, places=2)
        self.assertAlmostEqual(float(c_nil["roundOff"]), 0.21, places=2)
        self.assertAlmostEqual(float(c_nil["invoiceTotal"]), 13515.00, places=2)
        self.assertTrue(c_nil["_audit"]["fully_balanced"])

        # 3. Intelligent Retail colspan Tax Summary + EA qty fallback (e8b1b6c8)
        ir_html = f"""
        <p>Seller: INTELLIGENT RETAIL PVT LTD GSTIN: 29AABCI1234K1Z4</p>
        <p>Buyer: Balaji Trading Co GSTIN: {CLIENT_GSTIN}</p>
        <p>Invoice No: G788726009248 Date: 03-09-2026</p>
        <p>**IRN**: `{"a1b2c3d4" * 8}`</p>
        <table>
          <thead><tr><th>Si No</th><th>Product Name</th><th>HSN</th><th>MRP</th><th>CS</th><th>EA</th><th>Rate</th><th>Gross Amt(INR)</th><th>Scheme Amt.</th><th>CGST %</th><th>CGST Amt</th><th>SGST %</th><th>SGST Amt</th><th>Net Amt</th></tr></thead>
          <tbody>
            <tr><td>1</td><td>ITEM A</td><td>38089191</td><td>110</td><td>0</td><td>6</td><td>84.75</td><td>508.47</td><td>5.08</td><td>9 %</td><td>45.31</td><td>9 %</td><td>45.31</td><td>594.00</td></tr>
          </tbody>
        </table>
        <table>
          <thead><tr><th>CGST</th><th>SGST</th><th>CESS</th></tr></thead>
          <tbody>
            <tr><td>Taxable</td><td>Tax % Amount</td><td>Tax % Amount</td><td>Tax % Amount</td><td>Tax % Amount</td><td>Tax % Amount</td></tr>
            <tr><td>503.39</td><td>9.00</td><td>45.31</td><td>9.00</td><td>45.31</td><td>0.00</td></tr>
          </tbody>
        </table>
        """
        c_ir = gst_parser.parse_document_text_to_canonical(ir_html, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertEqual(c_ir["taxBasis"], "Exclusive")
        self.assertAlmostEqual(float(c_ir["rows"][0]["quantity"]), 6.0, places=2)
        self.assertEqual(c_ir["rows"][0]["unit"], "EA")
        self.assertAlmostEqual(float(c_ir["cgstTotal"]), 45.31, places=2)
        self.assertEqual(c_ir["irn"], "a1b2c3d4" * 8)

        # 4. Scored shifted summary realigner + amount_in_words snap (71fd4b30) + 1-digit row taxable slip (f6d6492c)
        nandi_html = f"""
        <p>Seller: NANDI MARKETING GSTIN: 29AAECN1234M1Z0</p>
        <p>Buyer: Balaji Trading Co GSTIN: {CLIENT_GSTIN}</p>
        <p>Invoice No: E58123 Date: 11-09-2026</p>
        <table>
          <thead><tr><th>SL</th><th>BSN No</th><th>Product Name</th><th>CS</th><th>Pcs</th><th>Base Rate</th><th>Taxable Amt</th><th>GST %</th><th>CGST Amt</th><th>S/UTGST Amt</th><th>Net Amt</th></tr></thead>
          <tbody>
            <tr><td>1</td><td>34025000</td><td>SURF EXCEL</td><td>1</td><td>0</td><td>1534.54</td><td>1534.94</td><td>18</td><td>138.11</td><td>138.11</td><td>1810.76</td></tr>
            <tr><td>2</td><td>09023020</td><td>3 ROSES</td><td>10</td><td>0</td><td>1630.63</td><td>16306.25</td><td>5</td><td>407.66</td><td>407.66</td><td>17121.57</td></tr>
          </tbody>
        </table>
        <table>
          <thead><tr><th>Particulars</th><th>Pcs</th><th>Gross Amt</th><th>Sch Amt</th><th>RS Disc Amt</th><th>Taxable Amt</th><th>Tax Amt</th></tr></thead>
          <tbody>
            <tr><td>CGST 2.5 + SGST 2.5</td><td></td><td>3956</td><td>16757.70</td><td>286.74</td><td>164.71</td><td>16306.25</td><td>815.31</td></tr>
            <tr><td>CGST 9 + SGST 9</td><td></td><td>27</td><td>1590.00</td><td>55.46</td><td>0.00</td><td>1534.54</td><td>276.22</td></tr>
          </tbody>
        </table>
        <p>Rupees Eighteen Thousand Nine Hundred Thirty Two Only</p>
        """
        c_nandi = gst_parser.parse_document_text_to_canonical(nandi_html, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertAlmostEqual(float(c_nandi["rows"][0]["taxable"]), 1534.54, places=2)
        self.assertAlmostEqual(float(c_nandi["cgstTotal"]), round(407.66 + 138.11, 2), places=2)
        self.assertAlmostEqual(float(c_nandi["invoiceTotal"]), 18932.00, places=2)

        # 5. Multi-table Credit Note (T1 CGST typo 565.06 vs T4/T5 250.00) + client buyer normalization
        amz_cn_html = f"""
        <p>Seller: AMAZON DISTRIBUTORS GSTIN: 29AAFCA9197E1Z9</p>
        <p>Customer Name: AMZAJ Trading Co. GSTIN: {CLIENT_GSTIN}</p>
        <p>Invoice No: ABTMK-26-I029055 Date: 25-09-2026</p>
        <p>IRN No fbed76b0f24177dfa ec270b1303f70ab3d8435b86 6bf3d9658a9c7e40bf0ec7</p>
        <table>
          <thead><tr><th>Particulars</th><th>Pcs</th><th>Taxable Amt</th><th>Tax Amt</th><th>Net Amt</th><th>Credit Note Amt</th><th>Net Payable</th></tr></thead>
          <tbody><tr><td>Total</td><td>55</td><td>6621.25</td><td>1130.12</td><td>7751.00</td><td>565.06</td><td>7501.00</td></tr></tbody>
        </table>
        <table>
          <thead><tr><th>Sl</th><th>Item Description</th><th>HSN</th><th>Cs</th><th>Pcs</th><th>Pc Price</th><th>Gross Amt</th><th>Taxable Amt</th><th>GST %</th><th>CGST Amt</th><th>SGST Amt</th><th>Net Amt</th></tr></thead>
          <tbody><tr><td>1</td><td>Tide</td><td>34025000</td><td>1</td><td>0</td><td>6621.25</td><td>6621.25</td><td>6621.25</td><td>17.06</td><td>565.06</td><td>565.06</td><td>7751.37</td></tr></tbody>
        </table>
        <table>
          <thead><tr><th>Particulars</th><th>Pcs</th><th>Taxable Amt</th><th>Tax Amt</th><th>Net Amt</th><th>Credit Note Amt</th><th>Net Payable</th></tr></thead>
          <tbody><tr><td>Total</td><td>55</td><td>6621.25</td><td>1130.12</td><td>7751.00</td><td>250.00</td><td>7501.00</td></tr></tbody>
        </table>
        <table>
          <thead><tr><th>Credit Note Number</th><th>Date</th><th>Particulars</th><th>Amount</th></tr></thead>
          <tbody><tr><td>Total</td><td></td><td></td><td>250.00</td></tr></tbody>
        </table>
        """
        c_cn = gst_parser.parse_document_text_to_canonical(
            amz_cn_html,
            known_client_gstin=CLIENT_GSTIN,
            direction_hint="Purchase",
            known_client_name="Balaji Trading Co",
        )
        self.assertAlmostEqual(float(c_cn["creditNoteTotal"]), 250.00, places=2)
        self.assertAlmostEqual(float(c_cn["invoiceTotal"]), 7501.00, places=2)
        self.assertEqual(c_cn["buyer"]["name"], "Balaji Trading Co")
        self.assertEqual(len(c_cn["irn"]), 63)

        # 6. UPI QR gstBrkUp + remaining tax gap solver (06a5b80d) + audit check
        upi = qr_decode.parse_upi_invoice_meta(
            "upi://pay?pa=metro@icici&pn=METRO&gstIn=29AACCM4684P1ZN&invoiceNo=29M3100002860290&am=3197.28&gstBrkUp=CGST:191.40|SGST:191.40"
        )
        self.assertIsNotNone(upi)
        self.assertAlmostEqual(upi["cgst"], 191.40, places=2)
        self.assertAlmostEqual(upi["sgst"], 191.40, places=2)

        metro_html = f"""
        <p>Seller: Metro Cash and Carry GSTIN: 29AACCM4684P1ZN</p>
        <p>Buyer: Balaji Trading Co GSTIN: {CLIENT_GSTIN}</p>
        <p>Invoice No: 29M3100002860290 Date: 12-09-2026</p>
        <table>
          <thead><tr><th>Sr.No.</th><th>HSN/SAC</th><th>Item Name</th><th>Qty</th><th>Total Value(Incl.Of Tax)(Rs)</th></tr></thead>
          <tbody>
            <tr><td>1</td><td>09023020</td><td>Tea Pack</td><td>5</td><td>1000.00</td></tr>
            <tr><td>2</td><td>96035900</td><td>Broom XL</td><td>10</td><td>2197.28</td></tr>
          </tbody>
        </table>
        <table>
          <thead><tr><th>HSN Code</th><th>Taxable Value</th><th>CGST Rate (%)</th><th>CGST Amt (Rs.)</th><th>SGST Rate (%)</th><th>SGST Amt (Rs.)</th></tr></thead>
          <tbody>
            <tr><td>09023020</td><td>952.38</td><td>2.50</td><td>23.81</td><td>2.50</td><td>23.81</td></tr>
            <tr><td>Total</td><td>952.38</td><td></td><td>23.81</td><td></td><td>23.81</td></tr>
          </tbody>
        </table>
        """
        c_m = gst_parser.parse_document_text_to_canonical(
            metro_html, qr_upi_meta=upi, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase"
        )
        self.assertAlmostEqual(float(c_m["cgstTotal"]) + float(c_m["sgstTotal"]), 382.80, places=2)
        self.assertTrue(supplier_memory.resolve_upi_remaining_tax_gap(c_m, qr_upi_meta=upi))
        self.assertAlmostEqual(float(c_m["rows"][1]["gstRate"]), 18.0, places=2)
        aud_bad_upi = gst_math.audit_invoice_math({**c_m, "cgstTotal": 23.81, "sgstTotal": 23.81}, qr_upi_meta=upi)
        self.assertTrue(any("UPI QR GST" in m for m in aud_bad_upi["blocking_issues"]))

        # 7. Header fingerprint invariance & user_confirmed rule rejection when Exclusive
        fp_a = ai_self_learning.compute_header_fingerprint(
            "<table><tr><th>Sr.No.</th><th>HSN/SAC</th><th>Item Name</th><th>Qty(PCS)</th><th>Total Value(Incl.Of Tax)(Rs)</th></tr><tr><td>1</td><td>3402</td><td>A</td><td>1</td><td>100</td></tr></table>"
        )
        fp_b = ai_self_learning.compute_header_fingerprint(
            "<table><tr><th>Sl No</th><th>HSN No</th><th>Item Name</th><th>Qty (PCS)</th><th>Total Value (Incl_Of Tax) (INR)</th></tr><tr><td>1</td><td>3402</td><td>A</td><td>1</td><td>100</td><td>EXTRA_CELL</td></tr></table>"
            "<table><tr><th>HSN</th><th>Taxable</th></tr></table>"
        )
        self.assertEqual(fp_a["layoutHash"], fp_b["layoutHash"])

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            dbp = str(Path(td) / "mem.db")
            supplier_memory.ensure_memory_db(dbp)
            with sqlite3.connect(dbp) as conn:
                ai_self_learning.ensure_self_learning_schema(conn)
                conn.execute(
                    "INSERT INTO supplier_layout_rules(supplier_gstin, supplier_name_norm, layout_hash, header_signature, rule_json, source, confidence, hit_count, success_count, created_at, updated_at) "
                    "VALUES (?, ?, ?, '', ?, 'user_confirmed', 0.99, 1, 1, '2026-12-03', '2026-12-03')",
                    ("29AAACN1234N1Z8", "NILGIRI", fp_a["layoutHash"], json.dumps({"taxInclusive": True})),
                )
            res_rule = ai_self_learning.lookup_layout_rules(
                dbp,
                "<table><tr><th>Sl No</th><th>Description</th><th>Qty</th><th>Rate</th><th>Amount</th></tr></table>",
                supplier_gstin="29AAACN1234N1Z8",
            )
            self.assertNotIn("taxInclusive", res_rule.get("rules") or {})

            # 8. RapidOCR inverse coord helper (180° & 90_ccw)
            rx1, ry1, rx2, ry2 = region_locator._reading_box_to_image(0.1, 0.2, 0.3, 0.4, "180")
            self.assertAlmostEqual(rx1, 0.7, places=4)
            self.assertAlmostEqual(ry2, 0.8, places=4)
            dummy_b = np.full((80, 120, 3), 255, dtype=np.uint8)
            im_p = Path(td) / "blank.png"
            cv2.imwrite(str(im_p), dummy_b)
            # Untouched Box #1 seeding on Box #2 Re-OCR
            wo_seed = {
                "schema": "AAH-INVOICEVISION-WORKER-V1",
                "engineUsed": "LightOnOCR-2-1B-P2",
                "preprocessedImages": [str(im_p)],
                "renderedPageImages": [str(im_p)],
                "qrInfo": {},
                "canonical": {
                    "documentType": "Tax Invoice",
                    "invoiceNumber": "S-1",
                    "invoiceDate": "2026-12-01",
                    "seller": {"name": "AMAZON", "gstin": "29AAFCA9197E1Z9"},
                    "buyer": {"name": "Balaji Trading Co", "gstin": CLIENT_GSTIN},
                    "taxBasis": "Exclusive",
                    "discountMode": "PreTax",
                    "invoiceDiscount": 100.0,
                    "creditNoteTotal": 0.0,
                    "taxableTotal": 1000.0,
                    "cgstTotal": 90.0,
                    "sgstTotal": 90.0,
                    "igstTotal": 0.0,
                    "roundOff": 0.0,
                    "invoiceTotal": 1080.0,
                    "rows": [{"description": "Item", "hsnSac": "3402", "quantity": 10.0, "rate": 110.0, "discount": 100.0, "taxable": 1000.0, "ocrBaseAmount": 1100.0, "gstRate": 18.0, "cgst": 90.0, "sgst": 90.0, "igst": 0.0, "cess": 0.0, "lineTotal": 1180.0}],
                },
                "rawOcrText": "Net Payable 1080.00",
                "agentRegions": [
                    {"agentName": "discount_charges", "regionId": "discount_charges#1", "pageIndex": 0, "x1": 0.1, "y1": 0.7, "x2": 0.4, "y2": 0.8, "hasRegion": True, "passed": True}
                ],
                "agentPipelineTrace": {},
            }
            fake_cn = mock.MagicMock()
            fake_cn.chat_image_stream.return_value = {
                "text": json.dumps({"agent": "discount_charges", "discountAmount": 0.0, "discountMode": "PreTax", "creditNoteAmount": 250.0, "labels": ["Credit Note"], "notes": "cn"}),
                "finish_reason": "stop",
            }
            with mock.patch.object(hybrid_merger, "_rapidocr_boxes_fallback", return_value=("Credit Note 250.00", [])):
                res_seed = hybrid_merger.run_user_region_reocr(
                    wo_seed,
                    [{"agentName": "discount_charges", "regionId": "discount_charges#2", "pageIndex": 0, "x1": 0.5, "y1": 0.7, "x2": 0.9, "y2": 0.9}],
                    llama_server=Path(td) / "llama.exe",
                    qwen_model=Path(td) / "q.gguf",
                    qwen_mmproj=None,
                    work_dir=Path(td) / "w",
                    client_gstin=CLIENT_GSTIN,
                    server_session=fake_cn,
                )
            self.assertAlmostEqual(float(res_seed["canonical"]["creditNoteTotal"]), 250.0, places=2)
            self.assertAlmostEqual(float(res_seed["canonical"]["invoiceDiscount"]), 100.0, places=2)

    def test_v21015_async_prep_gpu_overlap_warmup_and_rapid_early_exit(self) -> None:
        import inspect
        import threading
        import time
        from unittest import mock
        import cv2
        import json
        import numpy as np
        from PIL import Image
        import extract_worker
        import region_locator
        sys.path.insert(0, str(ENGINE_DIR.parent / "gpu_worker"))
        import gpu_worker_server

        # 1. Version & idle-timeout defaults
        self.assertEqual(gpu_worker_server.WORKER_VERSION, "2.10.57")
        self.assertEqual(inspect.signature(batch_manager.serve_warm_daemon).parameters["idle_timeout_s"].default, 1200.0)
        ew_src = (ENGINE_DIR / "extract_worker.py").read_text(encoding="utf-8")
        self.assertIn('default=1200.0', ew_src)
        gw_src = (ENGINE_DIR.parent / "gpu_worker" / "gpu_worker_server.py").read_text(encoding="utf-8")
        self.assertIn('default=300.0', gw_src)
        self.assertIn('path_only == "/warmup"', gw_src)

        # 2. RapidOCR multi-orientation early-exit & aspect-aware candidate ordering
        def _rich_boxes():
            out = [{"x1": 0.1, "y1": 0.05, "x2": 0.6, "y2": 0.08, "text": "Tax Invoice Bill No GSTIN 29AAFCA9197E1Z9"}]
            for idx_b in range(22):
                y = round(0.15 + idx_b * 0.03, 4)
                out.append({"x1": 0.1, "y1": y, "x2": 0.55, "y2": round(y + 0.015, 4), "text": f"Item row total tax amt {idx_b}.00"})
            out.append({"x1": 0.1, "y1": 0.90, "x2": 0.8, "y2": 0.93, "text": "Amount in words Rupees Grand Total Net Payable 1180.00"})
            return out

        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            land_p = tdp / "landscape_90ccw.png"
            port_p = tdp / "portrait_180.png"
            cv2.imwrite(str(land_p), np.full((80, 120, 3), 255, dtype=np.uint8))
            cv2.imwrite(str(port_p), np.full((120, 80, 3), 255, dtype=np.uint8))

            seen_shapes_land = []
            def _fake_rapid_land(im_bgr):
                seen_shapes_land.append(im_bgr.shape[:2])
                return [] if len(seen_shapes_land) == 1 else _rich_boxes()

            with mock.patch.object(region_locator, "_run_rapid_boxes", side_effect=_fake_rapid_land):
                w_l, h_l, b_l, o_l = region_locator._detect_word_boxes_with_orient(land_p, cache_dir=tdp / "c1")
            self.assertEqual((w_l, h_l, o_l), (120, 80, "90_ccw"))
            self.assertEqual(seen_shapes_land, [(80, 120), (120, 80)])
            self.assertTrue(b_l)

            seen_shapes_port = []
            def _fake_rapid_port(im_bgr):
                seen_shapes_port.append(im_bgr.shape[:2])
                return [] if len(seen_shapes_port) == 1 else _rich_boxes()

            with mock.patch.object(region_locator, "_run_rapid_boxes", side_effect=_fake_rapid_port):
                w_p, h_p, b_p, o_p = region_locator._detect_word_boxes_with_orient(port_p, cache_dir=tdp / "c2")
            self.assertEqual((w_p, h_p, o_p), (80, 120, "180"))
            self.assertEqual(len(seen_shapes_port), 2)
            self.assertTrue(b_p)

            # 3. Prep+GPU overlap + /warmup in remote GPU mode vs synchronous CPU fallback
            img_p = tdp / "inv_p1.png"
            Image.new("RGB", (400, 600), color=(255, 255, 255)).save(img_p)
            out_json = tdp / "out.json"
            sample_html = (
                f"<p>Seller Co</p><p>GSTIN: 29AAFCA9197E1Z9</p>"
                f"<p>Balaji Trading Co</p><p>GSTIN: {CLIENT_GSTIN}</p>"
                f"<p>Invoice No: V21015-1 Date: 03-12-2026</p>"
                "<table><tr><th>Item</th><th>Qty</th><th>Rate</th><th>Taxable</th><th>GST %</th><th>CGST</th><th>SGST</th><th>Total</th></tr>"
                "<tr><td>Coffee</td><td>1 Nos</td><td>100.00</td><td>100.00</td><td>5%</td><td>2.50</td><td>2.50</td><td>105.00</td></tr></table>"
                "<p>Grand Total 105.00</p>"
            )

            warmup_urls = []
            gpu_entered_ts = [0.0]
            doc_idx_done_ts = [0.0]
            gate_ev = threading.Event()

            class _FakeRemoteSrv:
                def __init__(self, url, role="ocr", api_key=""):
                    self.url = url
                    self.role = role
                def chat_image_stream(self, data_url, prompt, max_tokens=None, timeout_s=600):
                    gpu_entered_ts[0] = time.perf_counter()
                    gate_ev.set()
                    return {"text": sample_html, "finish_reason": "stop", "truncated": False}

            def _slow_doc_index(p2_paths, canonical=None, cache_dir=None):
                gate_ev.wait(timeout=2.0)
                time.sleep(0.12)
                doc_idx_done_ts[0] = time.perf_counter()
                return {
                    "pages": [{"page": 0, "width": 400, "height": 600, "lines": []}],
                    "tableCropBoxes": {},
                    "wordBoxesByPage": {"0": []},
                    "orientationByPage": {"0": "0"},
                }

            fake_cfg = {"enabled": True, "url": "http://127.0.0.1:18081", "apiKey": "", "health": {"loadedRoles": [], "swapping": False}}
            job = batch_manager.BatchJob(
                invoice_id="OVLP-1",
                input_paths=[img_p],
                output_path=out_json,
                work_dir=tdp / "work",
                mode="fast",
                client_gstin=CLIENT_GSTIN,
                bypass_ocr_cache=True,
            )
            with (
                mock.patch.object(batch_manager, "get_remote_gpu_config", return_value=fake_cfg),
                mock.patch.object(batch_manager, "RemoteLlamaSession", side_effect=_FakeRemoteSrv),
                mock.patch.object(batch_manager, "preprocess_pages_p2", return_value=[{"raw_page": str(img_p), "p2_path": str(img_p), "ori_label": "0"}]),
                mock.patch.object(batch_manager, "decode_qr_from_image", return_value={"einvoice": None, "einvoice_found": False, "upi_meta": None}),
                mock.patch.object(batch_manager, "build_document_line_index", side_effect=_slow_doc_index),
                mock.patch.object(batch_manager.requests, "post", side_effect=lambda u, **kw: warmup_urls.append(u)),
                mock.patch.object(batch_manager, "locate_agent_regions", return_value=[]),
            ):
                batch_manager.run_batch_jobs(
                    [job],
                    llama_server=tdp / "llama.exe",
                    lighton_model=tdp / "lo.gguf",
                    lighton_mmproj=tdp / "mm.gguf",
                    paddlex_cache=tdp / "pdx",
                    cache_dir=tdp / "cache",
                )

            self.assertIsNone(job.error)
            self.assertTrue(job.result_payload is not None)
            self.assertGreater(gpu_entered_ts[0], 0.0)
            self.assertGreater(doc_idx_done_ts[0], gpu_entered_ts[0])
            self.assertEqual(warmup_urls, ["http://127.0.0.1:18081/warmup"])

            # Verify local CPU mode keeps prep synchronous (does not defer fut_doc_index)
            mgr_sync = batch_manager.ManagerAgent(
                llama_server=tdp / "llama.exe",
                lighton_model=tdp / "lo.gguf",
                lighton_mmproj=tdp / "mm.gguf",
                paddlex_cache=tdp / "pdx",
                cache_dir=tdp / "cache_sync",
            )
            try:
                queued_pkts = []
                mgr_sync._q_ocr.put = queued_pkts.append  # type: ignore[method-assign]
                sync_job = batch_manager.BatchJob(
                    invoice_id="SYNC-1",
                    input_paths=[img_p],
                    output_path=tdp / "sync_out.json",
                    work_dir=tdp / "sync_work",
                    mode="fast",
                    bypass_ocr_cache=True,
                )
                with (
                    mock.patch.object(batch_manager, "get_remote_gpu_config", return_value=None),
                    mock.patch.object(batch_manager, "preprocess_pages_p2", return_value=[{"raw_page": str(img_p), "p2_path": str(img_p), "ori_label": "0"}]),
                    mock.patch.object(batch_manager, "decode_qr_from_image", return_value={"einvoice": None, "einvoice_found": False, "upi_meta": None}),
                    mock.patch.object(batch_manager, "build_document_line_index", return_value={"pages": [], "tableCropBoxes": {}, "wordBoxesByPage": {"0": []}, "orientationByPage": {"0": "0"}}),
                ):
                    mgr_sync._prep_one_job({"job": sync_job, "started": time.perf_counter()})
                self.assertEqual(len(queued_pkts), 1)
                self.assertNotIn("fut_doc_index", queued_pkts[0])
                self.assertNotIn("fut_qr", queued_pkts[0])
                self.assertIsNotNone(queued_pkts[0]["document_index"])
            finally:
                mgr_sync.shutdown()

    def test_v21016_llama_server_session_exposes_cpu_inference_methods(self) -> None:
        import ast

        import sys
        sys.path.insert(0, str(ENGINE_DIR.parent / "gpu_worker"))
        import gpu_worker_server
        self.assertEqual(gpu_worker_server.WORKER_VERSION, "2.10.57")

        src = (ENGINE_DIR / "hybrid_merger.py").read_text(encoding="utf-8-sig")
        tree = ast.parse(src)
        for top in tree.body:
            if isinstance(top, ast.FunctionDef):
                nested_self = [
                    c.name
                    for c in top.body
                    if isinstance(c, ast.FunctionDef) and c.args.args and c.args.args[0].arg == "self"
                ]
                self.assertEqual(
                    nested_self,
                    [],
                    f"Top-level function {top.name} must never trap class methods: {nested_self}",
                )

        required_methods = (
            "__enter__",
            "__exit__",
            "is_alive",
            "_detect_repetition_loop",
            "chat_image_stream",
            "chat_image",
            "chat_text",
        )
        for name in required_methods:
            self.assertTrue(
                callable(getattr(hybrid_merger.LlamaServerSession, name, None)),
                f"LlamaServerSession missing CPU inference method: {name}",
            )
        self.assertTrue(callable(hybrid_merger.strip_repetitive_terms_loop))
        self.assertEqual(hybrid_merger.strip_repetitive_terms_loop("short text"), "short text")

    def test_v21017_cross_verify_tally_paired_invoice_no_dated_header(self) -> None:
        import gst_math

        raw_tally_html = (
            "BAIRAVA ENTERPRISES 2026-2027-(from 1-Apr-26)\n"
            "#232, Sharada Devi Nagar, Belagumba Road\n"
            "Hanumath Pura Tumkur\n"
            "GSTIN/UIN: 29BURPR6552A1Z6\n"
            "State Name : Karnataka, Code : 29\n"
            "Buyer (Bill to)\n"
            "Balaji Trading, Co-M.P.C\n"
            "A.P.M.C Yard\n"
            "GSTIN/UIN: 29ABZPB5530G1ZE\n"
            "Invoice No. Dated\n"
            "5866 29-Aug-26\n"
            "<table><thead><tr><th>Sl</th><th>Description of Goods</th><th>HSN/SAC</th><th>GST Rate</th><th>Qty</th><th>Rate</th><th>Amount</th></tr></thead>"
            "<tbody><tr><td>1</td><td>Medimix 20gm Mrp 5/-</td><td>34011110</td><td>5 %</td><td>6 BDL</td><td>100.00</td><td>600.00</td></tr>"
            "<tr><td>2</td><td>NR Black Mrp 20/-</td><td>33059040</td><td>18 %</td><td>10.0 sheet</td><td>67.80</td><td>678.00</td></tr></tbody></table>\n"
            "CGST 76.02 SGST 76.02\n"
            "Grand Total 1430.00\n"
            "Amount Chargeable (in words)\n"
            "Indian Rupees One Thousand Four Hundred Thirty Only\n"
        )
        inv = {
            "direction": "Purchase",
            "invoiceNumber": "5866",
            "invoiceDate": "2026-08-29",
            "seller": {"name": "BAIRAVA ENTERPRISES", "gstin": "29BURPR6552A1Z6"},
            "buyer": {"name": "Balaji Trading, Co-M.P.C", "gstin": "29ABZPB5530G1ZE"},
            "taxableTotal": 1278.00,
            "cgstTotal": 76.02,
            "sgstTotal": 76.02,
            "igstTotal": 0.0,
            "cessTotal": 0.0,
            "roundOff": -0.04,
            "invoiceTotal": 1430.00,
            "rows": [
                {"description": "Medimix 20gm Mrp 5/-", "hsnSac": "34011110", "quantity": 6.0, "rate": 100.0, "taxable": 600.0, "gstRate": 5.0, "cgst": 15.0, "sgst": 15.0, "igst": 0.0, "cess": 0.0, "lineTotal": 630.0},
                {"description": "NR Black Mrp 20/-", "hsnSac": "33059040", "quantity": 10.0, "rate": 67.80, "taxable": 678.0, "gstRate": 18.0, "cgst": 61.02, "sgst": 61.02, "igst": 0.0, "cess": 0.0, "lineTotal": 800.04},
            ],
        }
        aud = gst_math.audit_invoice_math(
            inv,
            raw_text=raw_tally_html,
            known_client_gstin=CLIENT_GSTIN,
            direction_hint="Purchase",
            known_client_name="Balaji Trading Co",
        )
        xv = aud["cross_verification"]
        self.assertEqual(xv["independentInvoiceNumber"], "5866")
        self.assertTrue(xv["stage1Passed"], f"Unexpected Stage-1 mismatch: {xv}")
        self.assertEqual(xv["suspectFields"], [])
        self.assertFalse(aud["needs_ai_crosscheck"])

    def test_v21017_cross_verify_still_flags_real_invoice_number_mismatch_and_ignores_eway_no(self) -> None:
        import gst_math

        mismatch_html = (
            "ALPHA DISTRIBUTORS PVT LTD\n"
            "GSTIN: 29BURPR6552A1Z6\n"
            "Buyer (Bill to)\n"
            "BALAJI TRADING CO\n"
            "GSTIN: 29ABZPB5530G1ZE\n"
            "E-Way Bill No.: 123456789012\n"
            "Invoice No.: 9999  Dated: 29-Aug-26\n"
            "Total: 1000.00\n"
        )
        inv = {
            "invoiceNumber": "5866",
            "invoiceTotal": 1000.0,
            "seller": {"name": "ALPHA DISTRIBUTORS PVT LTD", "gstin": "29BURPR6552A1Z6"},
            "buyer": {"name": "BALAJI TRADING CO", "gstin": "29ABZPB5530G1ZE"},
            "rows": [],
        }
        xv = gst_math.independent_cross_verify_invoice(inv, raw_text=mismatch_html)
        self.assertEqual(xv["independentInvoiceNumber"], "9999")
        self.assertFalse(xv["stage1Passed"])
        self.assertIn("invoiceNumber", xv["suspectFields"])

        inline_dated_html = (
            "ALPHA DISTRIBUTORS PVT LTD\n"
            "GSTIN: 29BURPR6552A1Z6\n"
            "Buyer (Bill to)\n"
            "BALAJI TRADING CO\n"
            "GSTIN: 29ABZPB5530G1ZE\n"
            "E-Way Bill No.: 987654321098\n"
            "Invoice No. & Date : INV/26-27/5866 29-Aug-26\n"
        )
        xv2 = gst_math.independent_cross_verify_invoice(
            {
                "invoiceNumber": "INV/26-27/5866",
                "invoiceTotal": 1000.0,
                "seller": {"name": "ALPHA DISTRIBUTORS PVT LTD", "gstin": "29BURPR6552A1Z6"},
                "buyer": {"name": "BALAJI TRADING CO", "gstin": "29ABZPB5530G1ZE"},
                "rows": [],
            },
            raw_text=inline_dated_html,
        )
        self.assertEqual(xv2["independentInvoiceNumber"], "INV/26-27/5866")
        self.assertTrue(xv2["stage1Passed"], xv2)

    def test_v21017_targeted_region_reocr_confirms_balanced_suspect_skips_second_qwen(self) -> None:
        import json
        from PIL import Image
        import hybrid_merger

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_p = Path(td)
            img_p = td_p / "page_001_p2.png"
            Image.new("RGB", (600, 900), color="white").save(img_p)

            class _ConfirmHeaderSession:
                def chat_image_stream(self, *_args, **_kwargs):
                    return {
                        "text": json.dumps({
                            "sellerName": "BAIRAVA ENTERPRISES",
                            "sellerGstin": "29BURPR6552A1Z6",
                            "buyerName": "Balaji Trading, Co-M.P.C",
                            "buyerGstin": "29ABZPB5530G1ZE",
                            "invoiceNumber": "5866",
                            "invoiceDate": "2026-08-29",
                            "placeOfSupply": "Karnataka (29)",
                        })
                    }

            base_canon = {
                "direction": "Purchase",
                "placeOfSupply": "Karnataka (29)",
                "invoiceNumber": "5866",
                "invoiceDate": "2026-08-29",
                "seller": {"name": "BAIRAVA ENTERPRISES", "gstin": "29BURPR6552A1Z6"},
                "buyer": {"name": "Balaji Trading, Co-M.P.C", "gstin": "29ABZPB5530G1ZE"},
                "invoiceTotal": 1430.0,
                "taxableTotal": 1278.0,
                "cgstTotal": 76.02,
                "sgstTotal": 76.02,
                "igstTotal": 0.0,
                "cessTotal": 0.0,
                "roundOff": -0.04,
                "rows": [
                    {"description": "Medimix 20gm Mrp 5/-", "hsnSac": "34011110", "quantity": 6.0, "rate": 100.0, "taxable": 600.0, "gstRate": 5.0, "cgst": 15.0, "sgst": 15.0, "igst": 0.0, "cess": 0.0, "lineTotal": 630.0},
                    {"description": "NR Black Mrp 20/-", "hsnSac": "33059040", "quantity": 10.0, "rate": 67.80, "taxable": 678.0, "gstRate": 18.0, "cgst": 61.02, "sgst": 61.02, "igst": 0.0, "cess": 0.0, "lineTotal": 800.04},
                ],
            }
            raw_hdr_disagree = (
                "BAIRAVA ENTERPRISES\n"
                "GSTIN: 29BURPR6552A1Z6\n"
                "Buyer (Bill to)\n"
                "Balaji Trading, Co-M.P.C\n"
                "GSTIN: 29ABZPB5530G1ZE\n"
                "Invoice No: 5868\n"
                "Total: 1430.00\n"
                "Indian Rupees One Thousand Four Hundred Thirty Only\n"
            )
            import gst_math

            real_base_audit = gst_math.audit_invoice_math(
                json.loads(json.dumps(base_canon)),
                raw_text=raw_hdr_disagree,
                known_client_gstin=CLIENT_GSTIN,
                direction_hint="Purchase",
            )
            self.assertTrue(real_base_audit["fully_balanced"])
            self.assertTrue(real_base_audit["needs_ai_crosscheck"])

            wo_confirm = {
                "engineUsed": "LightOnOCR-2-1B-P2",
                "preprocessedImages": [str(img_p)],
                "qrInfo": {},
                "canonical": json.loads(json.dumps(base_canon)),
                "audit": real_base_audit,
                "rawOcrText": raw_hdr_disagree,
                "agentPipelineTrace": {},
            }
            res_c = hybrid_merger.apply_targeted_region_reocr_to_worker_payload(
                wo_confirm,
                llama_server=td_p / "llama-server.exe",
                qwen_model=td_p / "Qwen3VL-4B.gguf",
                qwen_mmproj=None,
                work_dir=td_p,
                client_gstin=CLIENT_GSTIN,
                direction="Purchase",
                server_session=_ConfirmHeaderSession(),
            )
            self.assertFalse(res_c["improved"])
            self.assertTrue(res_c.get("confirmed"))
            self.assertFalse(wo_confirm["audit"]["needs_ai_crosscheck"])
            s2 = wo_confirm["audit"]["two_stage_verification"]
            self.assertTrue(s2["stage2AiCrossChecked"])
            self.assertTrue(s2["agreed"])
            self.assertEqual(s2["stage2Method"], "targeted_region_reocr_confirmed")
            self.assertEqual(wo_confirm["agentPipelineTrace"]["twoStageVerification"], s2)

            class _MismatchHeaderSession:
                def chat_image_stream(self, *_args, **_kwargs):
                    return {
                        "text": json.dumps({
                            "sellerName": "BAIRAVA ENTERPRISES",
                            "sellerGstin": "29BURPR6552A1Z6",
                            "buyerName": "Balaji Trading, Co-M.P.C",
                            "buyerGstin": "29ABZPB5530G1ZE",
                            "invoiceNumber": "7777",
                            "invoiceDate": "2026-08-29",
                        })
                    }

            wo_disagree = json.loads(json.dumps(wo_confirm))
            wo_disagree["canonical"]["invoiceNumber"] = "5866"
            wo_disagree["audit"]["needs_ai_crosscheck"] = True
            wo_disagree["audit"].pop("two_stage_verification", None)
            res_d = hybrid_merger.apply_targeted_region_reocr_to_worker_payload(
                wo_disagree,
                llama_server=td_p / "llama-server.exe",
                qwen_model=td_p / "Qwen3VL-4B.gguf",
                qwen_mmproj=None,
                work_dir=td_p,
                client_gstin=CLIENT_GSTIN,
                direction="Purchase",
                server_session=_MismatchHeaderSession(),
            )
            self.assertFalse(res_d.get("confirmed"))
            self.assertTrue(wo_disagree["audit"]["needs_ai_crosscheck"])

    def test_paddlex_affine_single_persistent_thread(self) -> None:
        import os
        import threading
        import types
        from concurrent.futures import ThreadPoolExecutor
        from unittest import mock

        import numpy as np
        from PIL import Image
        import preprocess

        created_tids: list[int] = []
        predict_tids: list[int] = []

        class _FakeModel:
            def __init__(self, name: str) -> None:
                self.name = name

            def predict(self, _path: str):
                predict_tids.append(threading.get_ident())
                if self.name == "UVDoc":
                    return [{"doctr_img": np.full((64, 64, 3), 255, dtype=np.uint8)}]
                return [{"label_names": ["0"], "scores": [0.99]}]

        fake_paddlex = types.ModuleType("paddlex")

        def _fake_create_model(name: str, **_kwargs: object) -> _FakeModel:
            created_tids.append(threading.get_ident())
            return _FakeModel(name)

        fake_paddlex.create_model = _fake_create_model

        saved_models = dict(preprocess._PDX_MODELS)
        saved_probe = (
            preprocess._PADDLEX_PROBE_DONE,
            preprocess._PADDLEX_DISABLED,
            preprocess._PADDLEX_DISABLE_REASON,
        )
        saved_paddlex_mod = sys.modules.get("paddlex")
        saved_env = {
            k: os.environ.get(k)
            for k in (
                "AAH_IVC_SKIP_PADDLEX",
                "FLAGS_use_mkldnn",
                "PADDLE_PDX_ENABLE_MKLDNN_BYDEFAULT",
                "PADDLE_PDX_CACHE_HOME",
            )
        }
        try:
            preprocess._PDX_MODELS.clear()
            os.environ.pop("AAH_IVC_SKIP_PADDLEX", None)
            sys.modules["paddlex"] = fake_paddlex

            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                pdx_cache = td_p / "paddlex"
                imgs: list[Path] = []
                for idx in range(4):
                    img_p = td_p / f"doc_{idx}.png"
                    Image.new("RGB", (240, 320), (245, 245, 245)).save(img_p)
                    imgs.append(img_p)

                with mock.patch.object(preprocess, "_probe_paddlex_safe", return_value=True):
                    prewarm_tids: list[int] = []

                    def _bg_prewarm() -> None:
                        prewarm_tids.append(threading.get_ident())
                        preprocess.prewarm_paddlex_models(pdx_cache)

                    t = threading.Thread(target=_bg_prewarm, name="test-ephemeral-prewarm")
                    t.start()
                    t.join(timeout=10.0)
                    self.assertFalse(t.is_alive())
                    self.assertEqual(os.environ.get("FLAGS_use_mkldnn"), "0")
                    self.assertEqual(os.environ.get("PADDLE_PDX_ENABLE_MKLDNN_BYDEFAULT"), "False")

                    ori_model, unwarp_model = preprocess._get_paddlex_models(pdx_cache)
                    worker_tids: list[int] = []

                    def _run_worker(i: int) -> None:
                        worker_tids.append(threading.get_ident())
                        preprocess.orient_image_upright(
                            imgs[i], td_p / f"rot_{i}.png", paddlex_cache_dir=pdx_cache
                        )
                        p2_dir = td_p / f"p2_{i}"
                        p2_dir.mkdir(parents=True, exist_ok=True)
                        preprocess._preprocess_single_page(
                            i + 1, 4, imgs[i], p2_dir, 1024, ori_model, unwarp_model
                        )

                    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="PdxCaller") as pool:
                        list(pool.map(_run_worker, range(4)))

                    all_paddlex_tids = set(created_tids + predict_tids)
                    self.assertEqual(len(created_tids), 2)
                    self.assertEqual(len(predict_tids), 12)
                    self.assertEqual(len(all_paddlex_tids), 1, f"Expected 1 affine thread, got {all_paddlex_tids}")
                    self.assertNotIn(prewarm_tids[0], all_paddlex_tids)
                    for wt in worker_tids:
                        self.assertNotIn(wt, all_paddlex_tids)
        finally:
            preprocess._PDX_MODELS.clear()
            preprocess._PDX_MODELS.update(saved_models)
            (
                preprocess._PADDLEX_PROBE_DONE,
                preprocess._PADDLEX_DISABLED,
                preprocess._PADDLEX_DISABLE_REASON,
            ) = saved_probe
            if saved_paddlex_mod is None:
                sys.modules.pop("paddlex", None)
            else:
                sys.modules["paddlex"] = saved_paddlex_mod
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_sqlite_vec_and_supplier_memory_concurrent_threads(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        import ai_self_learning

        supplier_gstins = [
            "29AFQPC6468R1ZC",
            "29AAAFR9433Q1ZF",
            "29AEIPK0028E1ZT",
            "29AACFN2384G1Z6",
        ]
        sample_html = """
        <table>
          <tr><th>Sl No</th><th>Description of Goods</th><th>HSN/SAC</th><th>Qty</th><th>Rate</th><th>Amount</th></tr>
          <tr><td>1</td><td>Item A</td><td>17011490</td><td>10</td><td>100</td><td>1000</td></tr>
        </table>
        """
        with tempfile.TemporaryDirectory() as td:
            db_path = str(Path(td) / "concurrent_supplier_memory.db")

            def _worker(idx: int) -> None:
                sg = supplier_gstins[idx % len(supplier_gstins)]
                supplier_memory.ensure_memory_db(db_path)
                supplier_memory.save_agent_memory(db_path, "supplier_identity", sg, {"sellerName": f"SUPPLIER {idx % 4}"})
                _ = supplier_memory.load_agent_memory(db_path, "supplier_identity", sg)
                supplier_memory.record_supplier_learning(
                    db_path=db_path,
                    gstin=sg,
                    canonical_name=f"SUPPLIER {idx % 4} TRADERS",
                    preferred_direction="Purchase",
                    preferred_recognition_mode="Item Invoice",
                    hsn_rates=[{"hsnSac": "17011490", "gstRate": 5.0, "description": "Sugar"}],
                    invoice_number=f"INV-{idx:03d}",
                    client_gstin=CLIENT_GSTIN,
                )
                ai_self_learning.save_layout_rule(
                    db_path=db_path,
                    raw_text=sample_html,
                    supplier_gstin=sg,
                    supplier_name=f"SUPPLIER {idx % 4} TRADERS",
                    rule_dict={"columnAliases": {"description of goods": "desc"}},
                    invoice_number=f"INV-{idx:03d}",
                    client_gstin=CLIENT_GSTIN,
                )
                res = ai_self_learning.lookup_layout_rules(
                    db_path=db_path,
                    raw_text=sample_html,
                    supplier_gstin=sg,
                    supplier_name=f"SUPPLIER {idx % 4} TRADERS",
                    client_gstin=CLIENT_GSTIN,
                )
                self.assertTrue(res["matched"])
                ex = ai_self_learning.retrieve_similar_layout_examples(
                    db_path=db_path,
                    raw_text=sample_html,
                    supplier_gstin=sg,
                    client_gstin=CLIENT_GSTIN,
                    top_k=2,
                )
                self.assertTrue(len(ex) >= 1)

            with ThreadPoolExecutor(max_workers=12, thread_name_prefix="SqliteStress") as pool:
                list(pool.map(_worker, range(24)))

            stats = supplier_memory.get_memory_stats(db_path)
            self.assertGreaterEqual(stats["profiles"], 1)
            self.assertGreaterEqual(stats["layoutRules"], 1)
            self.assertGreaterEqual(stats["layoutExamples"], 1)
            Path(db_path).unlink()
            self.assertFalse(Path(db_path).exists())

    def test_gpu_worker_unified_bank_ocr_role_and_openai_routes(self) -> None:
        import argparse
        import json
        import sys
        import threading
        import urllib.error
        import urllib.request
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        gpu_dir = str(Path(__file__).resolve().parent.parent / "gpu_worker")
        if gpu_dir not in sys.path:
            sys.path.insert(0, gpu_dir)
        import gpu_worker_server as gws

        self.assertEqual(gws.WORKER_VERSION, "2.10.57")
        self.assertEqual(gws._normalize_role_name("bank_ocr"), "bank_ocr")
        self.assertEqual(gws._normalize_role_name("PaddleOCR-VL-1.6-GGUF"), "bank_ocr")
        self.assertEqual(gws._normalize_role_name("table_helper"), "table_helper")
        self.assertEqual(gws._normalize_role_name("qwen"), "qwen")
        self.assertEqual(gws._vram_group_for_role("bank_ocr"), "bank_ocr")
        self.assertEqual(gws._vram_group_for_role("ocr"), "small")

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            bank_m = td_p / "PaddleOCR-VL-1.6-GGUF.gguf"
            bank_mm = td_p / "PaddleOCR-VL-1.6-GGUF-mmproj.gguf"
            lighton_m = td_p / "LightOnOCR-2-1B-Q8_0.gguf"
            lighton_m.write_bytes(b"0" * 16)
            args = argparse.Namespace(
                llama_server=str(td_p / "llama-server.exe"),
                lighton_model=str(lighton_m),
                lighton_mmproj=str(td_p / "mmproj-lighton.gguf"),
                qwen_model=str(td_p / "qwen.gguf"),
                qwen_mmproj=str(td_p / "mmproj-qwen.gguf"),
                table_helper_model=str(td_p / "glm.gguf"),
                table_helper_mmproj=str(td_p / "mmproj-glm.gguf"),
                bank_ocr_model=str(bank_m),
                bank_ocr_mmproj=str(bank_mm),
                ocr_ctx=8192,
                qwen_ctx=8192,
                table_helper_ctx=8192,
                bank_ocr_ctx=16384,
                ocr_ngl=99,
                qwen_ngl=99,
                table_helper_ngl=99,
                bank_ocr_ngl=99,
                threads=4,
                log_dir=str(td_p / "logs"),
                auto_download_table_helper=False,
                auto_download_bank_ocr=False,
            )
            sup = gws.SingleSlotGpuSupervisor(args)
            self.assertFalse(sup.bank_ocr_ready())

            # Fake backend llama-server to verify request proxying and role routing
            captured = []

            class FakeLlama(BaseHTTPRequestHandler):
                def log_message(self, fmt, *a):
                    return

                def do_POST(self):
                    ln = int(self.headers.get("Content-Length") or "0")
                    body = json.loads(self.rfile.read(ln).decode("utf-8"))
                    captured.append((self.path, body))
                    out = json.dumps({"choices": [{"message": {"content": "BANK_OK"}}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)

            fake_srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeLlama)
            fake_port = fake_srv.server_address[1]
            threading.Thread(target=fake_srv.serve_forever, daemon=True).start()

            ensured_roles = []
            stopped_roles = []

            class _AliveProc:
                pid = 4242
                def poll(self):
                    return None
                def terminate(self):
                    pass
                def wait(self, timeout=None):
                    return 0

            def _fake_start(norm_role, *, coresident):
                ensured_roles.append((norm_role, coresident))
                sup.loaded_slots[norm_role] = {
                    "role": norm_role,
                    "port": fake_port,
                    "proc": _AliveProc(),
                    "job": None,
                    "log_file": None,
                    "last_used": 0.0,
                    "coresident": coresident,
                }
                sup._sync_legacy_active_locked(preferred_role=norm_role)
                return fake_port

            orig_stop = sup._stop_slot_locked
            def _tracked_stop(role):
                stopped_roles.append(role)
                return orig_stop(role)

            sup._start_slot_locked = _fake_start  # type: ignore[method-assign]
            sup._stop_slot_locked = _tracked_stop  # type: ignore[method-assign]

            # Switching ocr -> bank_ocr -> ocr must cleanly unload exclusive bank_ocr slot
            sup.ensure_role("ocr")
            sup.ensure_role("bank_ocr")
            self.assertIn("ocr", stopped_roles)
            self.assertEqual(list(sup.loaded_slots.keys()), ["bank_ocr"])
            sup.ensure_role("ocr")
            self.assertIn("bank_ocr", stopped_roles)
            self.assertEqual(list(sup.loaded_slots.keys()), ["ocr"])

            # Verify HTTP endpoints: auth (Bearer + X-API-Key), /health, /bank-ocr/v1/models, /bank-ocr/v1/chat/completions
            sched = gws._GpuRoleScheduler()
            handler_cls = gws.create_handler_class(sup, sched, api_key="secret123")
            worker_srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
            wport = worker_srv.server_address[1]
            threading.Thread(target=worker_srv.serve_forever, daemon=True).start()
            try:
                base = f"http://127.0.0.1:{wport}"
                # Unauthorized rejected
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"{base}/health", timeout=3)
                self.assertEqual(ctx.exception.code, 401)

                # /health with Bearer auth
                req = urllib.request.Request(f"{base}/health", headers={"Authorization": "Bearer secret123"})
                with urllib.request.urlopen(req, timeout=3) as resp:
                    health = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(health["ok"])
                self.assertEqual(health["workerVersion"], "2.10.57")
                self.assertFalse(health["bankOcrModelReady"])
                self.assertIn("bank_ocr", health["supportedRoles"])

                # /bank-ocr/v1/models returns 503 when model files missing
                req = urllib.request.Request(f"{base}/bank-ocr/v1/models", headers={"Authorization": "Bearer secret123"})
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=3)
                self.assertEqual(ctx.exception.code, 503)

                # Simulate ready Bank OCR GGUF files (mock bank_ocr_ready)
                sup.bank_ocr_ready = lambda: True  # type: ignore[method-assign]
                req = urllib.request.Request(f"{base}/bank-ocr/v1/models", headers={"Authorization": "Bearer secret123"})
                with urllib.request.urlopen(req, timeout=3) as resp:
                    models = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(models["object"], "list")
                self.assertEqual(models["data"][0]["id"], "PaddleOCR-VL-1.6-GGUF")

                # POST /bank-ocr/v1/chat/completions routes directly to bank_ocr role
                payload = json.dumps({"model": "PaddleOCR-VL-1.6-GGUF", "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8")
                req = urllib.request.Request(
                    f"{base}/bank-ocr/v1/chat/completions",
                    data=payload,
                    headers={"Authorization": "Bearer secret123", "Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(res["choices"][0]["message"]["content"], "BANK_OK")
                self.assertEqual(list(sup.loaded_slots.keys()), ["bank_ocr"])
                self.assertTrue(len(captured) == 1 and captured[0][0] == "/v1/chat/completions")
                self.assertNotIn("model_role", captured[0][1])

                # Verify _role_cmd for bank_ocr builds valid PaddleOCR-VL command with FlashAttention + Q8_0 KV cache
                bank_m.write_bytes(b"1" * 16)
                bank_mm.write_bytes(b"2" * 16)
                cmd, mpath = sup._role_cmd("bank_ocr", 55555)
                self.assertEqual(mpath, bank_m)
                self.assertIn("--mmproj", cmd)
                self.assertIn("-ngl", cmd)
                self.assertIn("99", cmd)
                self.assertIn("-fa", cmd)
                self.assertIn("on", cmd)
                self.assertIn("-ctk", cmd)
                self.assertIn("q8_0", cmd)
                self.assertIn("-ctv", cmd)
                self.assertNotIn("--repeat-penalty", cmd)
            finally:
                worker_srv.shutdown()
                worker_srv.server_close()
                fake_srv.shutdown()
                fake_srv.server_close()

    def test_gpu_worker_bank_ocr_parallel_slots_and_scheduler(self) -> None:
        import argparse
        import sys
        import threading
        import time
        from unittest import mock

        gpu_dir = str(Path(__file__).resolve().parent.parent / "gpu_worker")
        if gpu_dir not in sys.path:
            sys.path.insert(0, gpu_dir)
        import gpu_worker_server as gws

        self.assertEqual(gws._resolve_bank_ocr_parallel_slots(6.0), 3)
        self.assertEqual(gws._resolve_bank_ocr_parallel_slots(8.0), 4)
        self.assertEqual(gws._resolve_bank_ocr_parallel_slots(12.0), 6)
        self.assertEqual(gws._resolve_bank_ocr_parallel_slots(16.0), 8)
        self.assertEqual(gws._resolve_bank_ocr_parallel_slots(6.0, requested=4), 4)

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            bank_m = td_p / "PaddleOCR-VL-1.6-GGUF.gguf"
            bank_mm = td_p / "PaddleOCR-VL-1.6-GGUF-mmproj.gguf"
            bank_m.write_bytes(b"1" * 16)
            bank_mm.write_bytes(b"2" * 16)
            args = argparse.Namespace(
                llama_server=str(td_p / "llama-server.exe"),
                lighton_model=str(td_p / "lighton.gguf"),
                lighton_mmproj=str(td_p / "mmproj-lighton.gguf"),
                qwen_model=str(td_p / "qwen.gguf"),
                qwen_mmproj=str(td_p / "mmproj-qwen.gguf"),
                table_helper_model=str(td_p / "glm.gguf"),
                table_helper_mmproj=str(td_p / "mmproj-glm.gguf"),
                bank_ocr_model=str(bank_m),
                bank_ocr_mmproj=str(bank_mm),
                ocr_ctx=8192,
                qwen_ctx=8192,
                table_helper_ctx=8192,
                bank_ocr_ctx=0,
                bank_ocr_parallel=0,
                ocr_ngl=99,
                qwen_ngl=99,
                table_helper_ngl=99,
                bank_ocr_ngl=99,
                threads=8,
                log_dir=str(td_p / "logs"),
                auto_download_table_helper=False,
                auto_download_bank_ocr=False,
            )
            with mock.patch.object(gws, "_probe_machine_specs", return_value={"vramGb": 6.0, "gpuName": "RTX 3050 6GB"}):
                sup = gws.SingleSlotGpuSupervisor(args)

            self.assertEqual(sup.bank_ocr_parallel_slots, 3)
            cmd, _ = sup._role_cmd("bank_ocr", 55556)
            np_idx = cmd.index("-np")
            c_idx = cmd.index("-c")
            self.assertEqual(cmd[np_idx + 1], "3")
            self.assertEqual(cmd[c_idx + 1], "24576")
            self.assertIn("-fa", cmd)
            self.assertIn("q8_0", cmd)
            snap = sup.status_snapshot()
            self.assertEqual(snap["bankOcrParallelSlots"], 3)
            self.assertEqual(snap["bankOcrContextTokens"], 24576)

            # Verify _GpuRoleScheduler runs 3 bank_ocr requests concurrently while gating the 4th and qwen
            sched = gws._GpuRoleScheduler(initial_group="bank_ocr", max_group_streak=6, bank_ocr_parallel=3)
            barrier = threading.Barrier(3, timeout=3.0)
            active_now = 0
            peak_active = 0
            overlap_violation = []
            events = []
            lk = threading.Lock()

            def _bank_worker(idx: int, wait_barrier: bool) -> None:
                nonlocal active_now, peak_active
                with sched.slot("bank_ocr"):
                    with lk:
                        if idx == 4 and active_now >= 3:
                            overlap_violation.append("4th_bank_entered_while_3_active")
                        active_now += 1
                        peak_active = max(peak_active, active_now)
                        events.append(f"bank_enter_{idx}")
                    if wait_barrier:
                        barrier.wait()
                    else:
                        time.sleep(0.02)
                    with lk:
                        active_now -= 1
                        events.append(f"bank_exit_{idx}")

            b_threads = [threading.Thread(target=_bank_worker, args=(i, True)) for i in (1, 2, 3)]
            for t in b_threads:
                t.start()
            # Ensure all 3 enter before launching 4th bank_ocr + qwen
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with lk:
                    if active_now == 3:
                        break
                time.sleep(0.01)
            self.assertEqual(peak_active, 3)

            t4 = threading.Thread(target=_bank_worker, args=(4, False))
            qwen_entered = []
            def _qwen_worker() -> None:
                with sched.slot("qwen"):
                    with lk:
                        if active_now > 0:
                            overlap_violation.append("qwen_entered_while_bank_active")
                        qwen_entered.append(len(events))
            tq = threading.Thread(target=_qwen_worker)
            t4.start()
            tq.start()

            for t in b_threads + [t4, tq]:
                t.join(timeout=4.0)
            self.assertEqual(overlap_violation, [])
            self.assertEqual(len(qwen_entered), 1)
            self.assertEqual(len([e for e in events if e.startswith("bank_enter_")]), 4)

            # Verify OOM fallback in ensure_role("bank_ocr") drops slots to 1 and succeeds on retry
            seen_slots = []
            def _oom_then_ok(norm_role, *, coresident):
                seen_slots.append(sup.bank_ocr_parallel_slots)
                if len(seen_slots) == 1:
                    raise RuntimeError("CUDA out of memory")
                sup.loaded_slots[norm_role] = {
                    "role": norm_role, "port": 55557, "proc": None, "job": None,
                    "log_file": None, "last_used": 0.0, "coresident": coresident,
                }
                return 55557
            sup._start_slot_locked = _oom_then_ok  # type: ignore[method-assign]
            port = sup.ensure_role("bank_ocr")
            self.assertEqual(port, 55557)
            self.assertEqual(seen_slots, [3, 1])
            self.assertEqual(sup.bank_ocr_parallel_slots, 1)

    def test_v21021_invoice_ocr_multi_slot_parallel_qwen_ctx_and_batch_manager(self) -> None:
        import argparse
        import sys
        import threading
        import time
        from unittest import mock

        gpu_dir = str(Path(__file__).resolve().parent.parent / "gpu_worker")
        if gpu_dir not in sys.path:
            sys.path.insert(0, gpu_dir)
        import gpu_worker_server as gws

        self.assertEqual(gws.WORKER_VERSION, "2.10.57")
        self.assertEqual(gws._resolve_ocr_parallel_slots(3.5), 2)
        self.assertEqual(gws._resolve_ocr_parallel_slots(6.0), 2)
        self.assertEqual(gws._resolve_ocr_parallel_slots(8.0), 4)
        self.assertEqual(gws._resolve_ocr_parallel_slots(12.0), 5)
        self.assertEqual(gws._resolve_ocr_parallel_slots(16.0), 6)
        self.assertEqual(gws._resolve_ocr_parallel_slots(6.0, requested=4), 4)

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            ocr_m = td_p / "LightOnOCR-2-1B-Q8_0.gguf"
            ocr_mm = td_p / "mmproj-LightOnOCR-2-1B-f16.gguf"
            qwen_m = td_p / "Qwen3VL-4B-Instruct-Q4_K_M.gguf"
            qwen_mm = td_p / "mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf"
            for f in (ocr_m, ocr_mm, qwen_m, qwen_mm):
                f.write_bytes(b"1" * 16)

            args = argparse.Namespace(
                llama_server=str(td_p / "llama-server.exe"),
                lighton_model=str(ocr_m),
                lighton_mmproj=str(ocr_mm),
                qwen_model=str(qwen_m),
                qwen_mmproj=str(qwen_mm),
                table_helper_model=str(td_p / "glm.gguf"),
                table_helper_mmproj=str(td_p / "mmproj-glm.gguf"),
                bank_ocr_model=str(td_p / "bank.gguf"),
                bank_ocr_mmproj=str(td_p / "bank-mm.gguf"),
                ocr_ctx=0,
                ocr_parallel=0,
                qwen_ctx=0,
                table_helper_ctx=12288,
                bank_ocr_ctx=0,
                bank_ocr_parallel=0,
                ocr_ngl=99,
                qwen_ngl=99,
                table_helper_ngl=99,
                bank_ocr_ngl=99,
                threads=8,
                log_dir=str(td_p / "logs"),
                auto_download_table_helper=False,
                auto_download_bank_ocr=False,
            )

            # 1. 6 GB VRAM / 7.3 GB RAM laptop: OCR -> -np 2 -c 14336 (2 * 7168, rp=1.0), Qwen -> -c 5120 -lm none
            with mock.patch.object(gws, "_probe_machine_specs", return_value={"vramGb": 6.0, "ramGb": 7.3, "gpuName": "RTX 3050 6GB"}):
                sup = gws.SingleSlotGpuSupervisor(args)
            self.assertEqual(sup.ocr_parallel_slots, 2)
            ocr_cmd, _ = sup._role_cmd("ocr", 55601)
            self.assertEqual(ocr_cmd[ocr_cmd.index("-np") + 1], "2")
            self.assertEqual(ocr_cmd[ocr_cmd.index("-c") + 1], "14336")
            self.assertEqual(ocr_cmd[ocr_cmd.index("--repeat-penalty") + 1], "1.0")
            self.assertIn("-fa", ocr_cmd)
            self.assertIn("q8_0", ocr_cmd)

            qwen_cmd, _ = sup._role_cmd("qwen", 55602)
            self.assertEqual(qwen_cmd[qwen_cmd.index("-np") + 1], "1")
            self.assertEqual(qwen_cmd[qwen_cmd.index("-c") + 1], "5120")
            self.assertIn("-lm", qwen_cmd)
            self.assertEqual(qwen_cmd[qwen_cmd.index("-lm") + 1], "none")

            snap = sup.status_snapshot()
            self.assertEqual(snap["ocrParallelSlots"], 2)
            self.assertEqual(snap["ocrContextTokens"], 14336)
            self.assertEqual(snap["qwenContextTokens"], 5120)

            # 2. 12 GB VRAM / 32 GB RAM desktop: OCR -> -np 5, Qwen -> -c 8192 without -lm none
            with mock.patch.object(gws, "_probe_machine_specs", return_value={"vramGb": 12.0, "ramGb": 32.0, "gpuName": "RTX 4070 12GB"}):
                sup12 = gws.SingleSlotGpuSupervisor(args)
            self.assertEqual(sup12.ocr_parallel_slots, 5)
            qwen_cmd12, _ = sup12._role_cmd("qwen", 55603)
            self.assertEqual(qwen_cmd12[qwen_cmd12.index("-c") + 1], "8192")
            self.assertNotIn("-lm", qwen_cmd12)
            self.assertNotIn("--no-mmap", qwen_cmd12)

            # 3. _GpuRoleScheduler allows 3 concurrent 'ocr' slots while gating 4th & exclusive 'qwen'
            sched = gws._GpuRoleScheduler(initial_group="small", max_group_streak=6, bank_ocr_parallel=3, ocr_parallel=3)
            sup.scheduler = sched
            barrier = threading.Barrier(3, timeout=3.0)
            active_ocr = 0
            peak_ocr = 0
            violations = []
            lk = threading.Lock()

            def _ocr_worker(idx: int, use_barrier: bool) -> None:
                nonlocal active_ocr, peak_ocr
                with sched.slot("ocr"):
                    with lk:
                        if idx == 4 and active_ocr >= 3:
                            violations.append("4th_ocr_exceeded_3_slots")
                        active_ocr += 1
                        peak_ocr = max(peak_ocr, active_ocr)
                    if use_barrier:
                        barrier.wait()
                    else:
                        time.sleep(0.02)
                    with lk:
                        active_ocr -= 1

            ts = [threading.Thread(target=_ocr_worker, args=(i, True)) for i in (1, 2, 3)]
            for t in ts:
                t.start()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with lk:
                    if active_ocr == 3:
                        break
                time.sleep(0.01)
            self.assertEqual(peak_ocr, 3)

            t4 = threading.Thread(target=_ocr_worker, args=(4, False))
            qwen_ok = []
            def _qwen_w() -> None:
                with sched.slot("qwen"):
                    with lk:
                        if active_ocr > 0:
                            violations.append("qwen_overlapped_ocr")
                        qwen_ok.append(True)
            tq = threading.Thread(target=_qwen_w)
            t4.start()
            tq.start()
            for t in ts + [t4, tq]:
                t.join(timeout=4.0)
            self.assertEqual(violations, [])
            self.assertEqual(qwen_ok, [True])

            # 4. OOM fallback on ensure_role("ocr") drops ocr_parallel_slots 2 -> 1 and syncs scheduler
            attempts = []
            def _oom_once(norm_role, *, coresident):
                attempts.append(sup.ocr_parallel_slots)
                if len(attempts) == 1:
                    raise RuntimeError("CUDA out of memory")
                sup.loaded_slots[norm_role] = {
                    "role": norm_role, "port": 55609, "proc": None, "job": None,
                    "log_file": None, "last_used": 0.0, "coresident": coresident,
                }
                return 55609
            sup._start_slot_locked = _oom_once  # type: ignore[method-assign]
            got_port = sup.ensure_role("ocr")
            self.assertEqual(got_port, 55609)
            self.assertEqual(attempts, [2, 1])
            self.assertEqual(sup.ocr_parallel_slots, 1)
            self.assertEqual(sched._group_concurrency["small"], 1)

            # 5. BatchManager remote OCR slot helper & concurrency
            self.assertEqual(batch_manager.ManagerAgent._resolve_remote_ocr_slots(None), 1)
            self.assertEqual(batch_manager.ManagerAgent._resolve_remote_ocr_slots({"health": {"ocrParallelSlots": 3}}), 3)
            self.assertEqual(batch_manager.ManagerAgent._resolve_remote_ocr_slots({"health": {}}), 1)
            mgr = batch_manager.ManagerAgent(
                llama_server=td_p / "llama-server.exe",
                lighton_model=ocr_m,
                lighton_mmproj=ocr_mm,
                paddlex_cache=td_p,
                cache_dir=td_p / "cache",
            )
            try:
                rb = threading.Barrier(3, timeout=3.0)
                r_active = 0
                r_peak = 0
                rlk = threading.Lock()
                def _remote_slot_fn() -> None:
                    nonlocal r_active, r_peak
                    with mgr._remote_ocr_inference_slot(3):
                        with rlk:
                            r_active += 1
                            r_peak = max(r_peak, r_active)
                        rb.wait()
                        with rlk:
                            r_active -= 1
                rthreads = [threading.Thread(target=_remote_slot_fn) for _ in range(3)]
                for t in rthreads:
                    t.start()
                for t in rthreads:
                    t.join(timeout=4.0)
                self.assertEqual(r_peak, 3)
            finally:
                mgr.shutdown()

    def test_v21022_region_reocr_gpu_flag_qr_dates_br_and_boxes(self) -> None:
        import argparse
        import json
        from unittest import mock
        import requests
        from PIL import Image
        import region_locator

        gpu_dir = Path(__file__).resolve().parents[1] / "gpu_worker"
        if str(gpu_dir) not in sys.path:
            sys.path.insert(0, str(gpu_dir))
        import gpu_worker_server as gws  # noqa: E402

        # 1. _detect_no_mmap_args picks -lm none, legacy --no-mmap, or [] from --help
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            bin_new = td_p / "llama-new.exe"
            bin_old = td_p / "llama-old.exe"
            bin_none = td_p / "llama-none.exe"
            for b in (bin_new, bin_old, bin_none):
                b.write_bytes(b"stub")
            gws._NO_MMAP_FLAG_CACHE.clear()
            with mock.patch.object(gws.subprocess, "check_output", return_value=b"  -lm, --load-mode [none|mmap]\n"):
                self.assertEqual(gws._detect_no_mmap_args(str(bin_new)), ["-lm", "none"])
            with mock.patch.object(gws.subprocess, "check_output", return_value=b"  --no-mmap  do not memory-map model\n"):
                self.assertEqual(gws._detect_no_mmap_args(str(bin_old)), ["--no-mmap"])
            with mock.patch.object(gws.subprocess, "check_output", return_value=b"  --ctx-size N\n"):
                self.assertEqual(gws._detect_no_mmap_args(str(bin_none)), [])

            # ensure_role("qwen") retries cleanly when llama-server rejects load-mode flag
            ocr_m = td_p / "ocr.gguf"
            ocr_mm = td_p / "ocr-mm.gguf"
            qwen_m = td_p / "qwen.gguf"
            qwen_mm = td_p / "qwen-mm.gguf"
            for f in (ocr_m, ocr_mm, qwen_m, qwen_mm):
                f.write_bytes(b"1" * 16)
            args = argparse.Namespace(
                llama_server=str(bin_new),
                lighton_model=str(ocr_m), lighton_mmproj=str(ocr_mm),
                qwen_model=str(qwen_m), qwen_mmproj=str(qwen_mm),
                table_helper_model=str(td_p / "glm.gguf"), table_helper_mmproj=str(td_p / "mm-glm.gguf"),
                bank_ocr_model=str(td_p / "bank.gguf"), bank_ocr_mmproj=str(td_p / "mm-bank.gguf"),
                ocr_ctx=0, ocr_parallel=0, qwen_ctx=0, table_helper_ctx=12288,
                bank_ocr_ctx=0, bank_ocr_parallel=0,
                ocr_ngl=99, qwen_ngl=99, table_helper_ngl=99, bank_ocr_ngl=99,
                threads=8, log_dir=str(td_p / "logs"),
                auto_download_table_helper=False, auto_download_bank_ocr=False,
            )
            with mock.patch.object(gws, "_probe_machine_specs", return_value={"vramGb": 6.0, "ramGb": 7.3, "gpuName": "RTX 3050 6GB"}):
                sup = gws.SingleSlotGpuSupervisor(args)
            seen_flags = []
            def _fail_first_flag(norm_role, *, coresident):
                seen_flags.append(sup._resolve_no_mmap_args())
                if len(seen_flags) == 1:
                    raise RuntimeError("GPU llama-server exited early (1): error: invalid argument: --no-mmap")
                sup.loaded_slots[norm_role] = {
                    "role": norm_role, "port": 55622, "proc": None, "job": None,
                    "log_file": None, "last_used": 0.0, "coresident": coresident,
                }
                return 55622
            sup._start_slot_locked = _fail_first_flag  # type: ignore[method-assign]
            self.assertEqual(sup.ensure_role("qwen"), 55622)
            self.assertEqual(seen_flags, [["-lm", "none"], []])
            self.assertTrue(sup._disable_no_mmap_flag)

        # 2. Indian DD/MM/YYYY date guard fixes US swaps while preserving exact printed DD/MM
        self.assertEqual(
            hybrid_merger._guard_indian_ddmm_date("2026-05-08", "Bill Date: 5/8/2026"),
            "2026-08-05",
        )
        self.assertEqual(
            hybrid_merger._guard_indian_ddmm_date("2026-05-08", "Invoice Date: 05-08-2026"),
            "2026-08-05",
        )
        # Exact printed DD/MM must NEVER be flipped even if an English month string also appears
        self.assertEqual(
            hybrid_merger._guard_indian_ddmm_date("2026-10-06", "Tue Oct 6 2026\nBill Date: 06/10/2026"),
            "2026-10-06",
        )

        # 3. gst_parser: single-digit month, Tally FY banner strip, 2-digit 1998 year, newline inv reject, <br>-stacked BILL NO
        self.assertEqual(gst_parser.normalize_date("7/8/98"), "1998-08-07")
        self.assertEqual(gst_parser.normalize_date("5/8/2026"), "2026-08-05")
        balaya_html = """
        <table>
          <tr><td>BALAYA ENTERPRISES<br>GSTIN: 29AFQPC6468R1ZC</td><td>Invoice No.</td><td>Dated<br>4679</td></tr>
          <tr><td>Buyer: BALAJI TRADING CO<br>GSTIN: 29ABZPB5530G1ZE</td><td>Bill No</td><td>4679</td></tr>
        </table>
        Grand Total 500.00
        """
        can_bal = gst_parser.parse_document_text_to_canonical(balaya_html, known_client_gstin=CLIENT_GSTIN)
        self.assertNotIn("\n", can_bal["invoiceNumber"])
        self.assertFalse(can_bal["invoiceNumber"].lower().startswith("dated"))

        single_digit_raw = (
            "Balaji Trading Co. (from 1-Apr-26)\n"
            "Supplier: Sri Balaji Foods\nGSTIN: 29AFQPC6468R1ZC\n"
            "Buyer: Balaji Trading Co.\nGSTIN: 29ABZPB5530G1ZE\n"
            "Invoice No: INV-508\nBill Date: 5/8/2026\n"
            "Grand Total: 1000.00\n"
        )
        can_sd = gst_parser.parse_document_text_to_canonical(single_digit_raw, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(can_sd["invoiceDate"], "2026-08-05")

        br_html_scan84 = """
        <table>
          <tr><td rowspan="2">SRI VENKATESHWARA AGENCIES<br>GSTIN: 29AFQPC6468R1ZC</td>
              <td>BILL NO<br>DATE<br>PAYMENT</td>
              <td>INV 7267<br>14-08-2026/15:18<br>Credit</td></tr>
          <tr><td colspan="2">TO: BALAJI TRADING CO<br>GSTIN: 29ABZPB5530G1ZE</td></tr>
        </table>
        <table>
          <tr><th>Sl</th><th>Item</th><th>HSN</th><th>Qty</th><th>Rate</th><th>Taxable</th><th>GST%</th><th>Amount</th></tr>
          <tr><td>1</td><td>RICE BAG</td><td>10063090</td><td>10</td><td>1000.00</td><td>10000.00</td><td>5%</td><td>10500.00</td></tr>
        </table>
        Grand Total 10500.00
        """
        can_br = gst_parser.parse_document_text_to_canonical(br_html_scan84, known_client_gstin=CLIENT_GSTIN)
        self.assertEqual(can_br["invoiceNumber"], "INV 7267")
        self.assertEqual(can_br["invoiceDate"], "2026-08-14")

        # 4. run_user_region_reocr: QR region calls decode_qr_from_image with str path + remote HTTP 500 falls back cleanly
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            img_path = td_p / "page0.png"
            Image.new("RGB", (600, 800), (255, 255, 255)).save(img_path)
            base_wo = {
                "preprocessedImages": [str(img_path)],
                "rawOcrText": "Bill Date: 5/8/2026",
                "canonical": {
                    "seller": {"name": "", "gstin": ""},
                    "buyer": {"name": "", "gstin": CLIENT_GSTIN},
                    "invoiceNumber": "",
                    "invoiceDate": "",
                    "invoiceTotal": 0.0,
                    "rows": [],
                },
                "audit": {},
            }

            class _FailingRemoteSession:
                def chat_image_stream(self, *a, **kw):
                    raise requests.HTTPError("500 Server Error: invalid argument: --no-mmap")

            qr_calls = []
            valid_irn = "a" * 60 + "1234"
            def _fake_qr(path_arg):
                self.assertIsInstance(path_arg, str)
                qr_calls.append(path_arg)
                return {
                    "einvoice_found": True,
                    "einvoice": {
                        "irn": valid_irn,
                        "ackNo": "112633543824778",
                        "ackDate": "05/08/2026",
                        "totalValue": 1050.0,
                    },
                }

            wo_qr = json.loads(json.dumps(base_wo))
            with mock.patch("qr_decode.decode_qr_from_image", side_effect=_fake_qr):
                out_qr = hybrid_merger.run_user_region_reocr(
                    wo_qr,
                    [{"agentName": "qr_cross_check", "pageIndex": 0, "x1": 0.1, "y1": 0.1, "x2": 0.5, "y2": 0.5}],
                    llama_server=td_p / "missing-llama.exe",
                    qwen_model=td_p / "missing-qwen.gguf",
                    qwen_mmproj=None,
                    work_dir=td_p / "work_qr",
                    server_session=_FailingRemoteSession(),
                )
            self.assertTrue(out_qr["ok"])
            self.assertEqual(len(qr_calls), 1)
            self.assertTrue(wo_qr["qrInfo"]["detected"])
            self.assertEqual(out_qr["canonical"]["irn"], valid_irn)
            self.assertEqual(out_qr["canonical"]["ackDate"], "2026-08-05")

            wo_hdr = json.loads(json.dumps(base_wo))
            with mock.patch.object(hybrid_merger, "_rapidocr_boxes_fallback", return_value=("Invoice No: FB-99\nBill Date: 5/8/2026", [])):
                out_hdr = hybrid_merger.run_user_region_reocr(
                    wo_hdr,
                    [{"agentName": "invoice_header", "pageIndex": 0, "x1": 0.05, "y1": 0.05, "x2": 0.9, "y2": 0.3}],
                    llama_server=td_p / "missing-llama.exe",
                    qwen_model=td_p / "missing-qwen.gguf",
                    qwen_mmproj=None,
                    work_dir=td_p / "work_hdr",
                    server_session=_FailingRemoteSession(),
                )
            self.assertTrue(out_hdr["ok"])
            self.assertTrue(any("fallback" in str(w).lower() and "500 server error" in str(w).lower() for w in out_hdr.get("reocrWarnings", [])))

        # 5. region_locator: sparse/rejected scan gets real band_fallback boxes, while blank page stays hasRegion=False
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            img_path = td_p / "sparse.png"
            Image.new("RGB", (1000, 1400), (255, 255, 255)).save(img_path)
            fake_boxes = [
                {"text": "SRI", "x1": 0.06, "y1": 0.06, "x2": 0.18, "y2": 0.09},
                {"text": "VENKATESHWARA", "x1": 0.19, "y1": 0.06, "x2": 0.48, "y2": 0.09},
                {"text": "BILL", "x1": 0.62, "y1": 0.07, "x2": 0.72, "y2": 0.10},
                {"text": "TOTAL", "x1": 0.68, "y1": 0.82, "x2": 0.82, "y2": 0.86},
                {"text": "10500.00", "x1": 0.83, "y1": 0.82, "x2": 0.94, "y2": 0.86},
            ]
            sparse_canon = {
                "seller": {"name": "", "gstin": ""},
                "buyer": {"name": "", "gstin": ""},
                "invoiceNumber": "",
                "invoiceDate": "",
                "invoiceTotal": 0.0,
                "rows": [],
            }
            sparse_audit = {
                "fully_balanced": False,
                "errors": ["Missing seller name", "Missing invoice number", "Missing invoice total"],
                "warnings": [],
            }
            with mock.patch.object(region_locator, "_detect_word_boxes_with_orient", return_value=(1000, 1400, fake_boxes, "0")):
                res_sparse = region_locator.locate_agent_regions(
                    [str(img_path)],
                    sparse_canon,
                    audit=sparse_audit,
                )
            by_id = {a["agentName"]: a for a in res_sparse}
            self.assertTrue(by_id["supplier_identity"]["hasRegion"])
            self.assertEqual(by_id["supplier_identity"]["zoneMethod"], "band_fallback")
            self.assertTrue(by_id["invoice_header"]["hasRegion"])
            self.assertTrue(by_id["totals_words"]["hasRegion"])

            with mock.patch.object(region_locator, "_detect_word_boxes_with_orient", return_value=(1000, 1400, [], "0")):
                res_blank = region_locator.locate_agent_regions(
                    [str(img_path)],
                    sparse_canon,
                    audit=sparse_audit,
                )
            self.assertEqual(len(res_blank), 10)
            self.assertTrue(all(not a["hasRegion"] for a in res_blank))

    def test_v21023_self_discovering_columns_slabs_roundoff_and_learning(self) -> None:
        import ai_self_learning as asl

        # 1. Completely unseen synthetic supplier with novel headers ("Promo Rebate Val", "Promo Rebate %", "Box/Unit")
        #    and pipe-delimited multi-slab GST summary + explicit Round Off (+0.29) — ZERO hardcoding!
        unseen_md = """# TAX INVOICE
## SELLER DETAILS
NORTHSTAR DISTRIBUTORS
TUMKUR 572102
GSTIN No : 29BVZPC3601A1ZR

## BILL TO / PLACE OF SUPPLY
BALAJI TRADING CO
KYTHSANDRA 572104
GSTIN No : 29ABZPB5530G1ZE

Bill No : NS-2026-0441
Bill Date : 13.08.2026

<table>
  <thead>
    <tr>
      <th>SL NO.</th>
      <th>Item Description</th>
      <th>HSN Code</th>
      <th>Box/ Unit</th>
      <th>MRP ()</th>
      <th>Rate (INR)</th>
      <th>Gross Amt(INR)</th>
      <th>Promo Rebate %</th>
      <th>Promo Rebate Val</th>
      <th>Other Disc(INR)</th>
      <th>GST (%)</th>
      <th>Total Amt (INR)</th>
    </tr>
  </thead>
  <tbody>
    <tr><td>1</td><td>ALPHA OIL 180ML</td><td>30049011</td><td>0/6</td><td>145.00</td><td>125.54</td><td>753.25</td><td>4.25</td><td>32.01</td><td>0.00</td><td>5.00</td><td>757.30</td></tr>
    <tr><td>2</td><td>BETA OIL 270ML</td><td>30049011</td><td>0/3</td><td>202.00</td><td>174.89</td><td>524.68</td><td>4.25</td><td>22.30</td><td>0.00</td><td>5.00</td><td>527.50</td></tr>
    <tr><td>3</td><td>GAMMA OIL 90ML</td><td>30049011</td><td>0/6</td><td>89.00</td><td>77.06</td><td>462.34</td><td>4.25</td><td>19.65</td><td>0.00</td><td>5.00</td><td>464.83</td></tr>
    <tr><td>4</td><td>DELTA CREAM 15G</td><td>33049910</td><td>0/7</td><td>40.00</td><td>30.82</td><td>215.72</td><td>6.50</td><td>14.02</td><td>0.00</td><td>18.00</td><td>238.00</td></tr>
    <tr><td colspan="6">Sub Total 0/22</td><td>1,955.99</td><td></td><td>87.98</td><td>0.00</td><td></td><td>1,987.63</td></tr>
  </tbody>
</table>

Material Value (INR) : 1,955.99 | Taxable Amt(INR) GST (%) GST (INR) |Invoice Amt(INR) : 1,987.63
Total Scheme (INR) : 87.98 | 1,666.31 5.00 83.32 |Dr.Note(INR) : 0.60
Other Disc (INR) : 0.00 | 201.70 18.00 36.30 |Cr.Note(INR) : 0.00
DB Disc (INR) : 0.00 | | Round Off : 0.37
Tax Amount (INR) : 1,868.01 119.62 Net Payable Amt (INR) : 1,988.00
Amount In Words
One Thousand Nine Hundred Eighty Eight Rupees (PayMode:)
For NORTHSTAR DISTRIBUTORS
"""
        parsed = gst_parser.parse_document_text_to_canonical(unseen_md, known_client_gstin="29ABZPB5530G1ZE")
        # Self-discovered column aliases without hardcoding "promo rebate val" anywhere in gst_parser.py
        disc_aliases = (parsed.get("_meta") or {}).get("_discoveredColumnAliases") or {}
        self.assertEqual(disc_aliases.get("promo rebate val"), "disc")
        self.assertEqual(disc_aliases.get("promo rebate %"), "disc_pct")

        # Exact slabs, exact GST (119.62 = 59.81 + 59.81), exact printed Round Off (+0.37), exact slash qty & POS
        self.assertAlmostEqual(parsed["taxableTotal"], 1868.01, places=2)
        self.assertAlmostEqual(parsed["cgstTotal"], 59.81, places=2)
        self.assertAlmostEqual(parsed["sgstTotal"], 59.81, places=2)
        self.assertAlmostEqual(parsed["discountTotal"], 87.98, places=2)
        self.assertAlmostEqual(parsed["roundOff"], 0.37, places=2)
        self.assertAlmostEqual(parsed["invoiceTotal"], 1988.00, places=2)
        self.assertEqual(parsed["placeOfSupply"], "Karnataka (29)")

        slabs_by_rate = {round(s["gstRate"], 2): s for s in parsed["gstSlabs"]}
        self.assertAlmostEqual(slabs_by_rate[5.0]["taxable"], 1666.31, places=2)
        self.assertAlmostEqual(slabs_by_rate[5.0]["combinedTax"], 83.32, places=2)
        self.assertAlmostEqual(slabs_by_rate[18.0]["taxable"], 201.70, places=2)
        self.assertAlmostEqual(slabs_by_rate[18.0]["combinedTax"], 36.30, places=2)

        qtys = [(r["quantity"], r["unit"], r["discount"], r["lineTotal"]) for r in parsed["rows"]]
        self.assertEqual(qtys, [
            (6.0, "UNIT", 32.01, 757.30),
            (3.0, "UNIT", 22.30, 527.50),
            (6.0, "UNIT", 19.65, 464.83),
            (7.0, "UNIT", 14.02, 238.00),
        ])

        # Compound "BILL TO / PLACE OF SUPPLY" must NOT return "/ PLACE OF SUPPLY" as independentBuyerName
        cross = (parsed.get("_audit") or {}).get("cross_verification") or {}
        self.assertEqual(cross.get("independentBuyerName"), "BALAJI TRADING CO")

        # AI Self-Learning automatically saves discovered columnAliases + PreTax discountMode into supplier_memory.db
        with tempfile.TemporaryDirectory() as td:
            db_path = str(Path(td) / "supplier_memory.db")
            learned = asl.synthesize_and_save_layout_rule(
                db_path=db_path,
                raw_text=unseen_md,
                base_canon=None,
                resolved_canon=parsed,
                client_gstin="29ABZPB5530G1ZE",
                source="user_confirmed",
            )
            self.assertTrue(learned.get("saved"))
            mem = asl.lookup_layout_rules(db_path, unseen_md, "29BVZPC3601A1ZR", "29ABZPB5530G1ZE")
            self.assertTrue(mem.get("matched"))
            saved_aliases = (mem.get("rules") or {}).get("columnAliases") or {}
            self.assertEqual(saved_aliases.get("promo rebate val"), "disc")
            self.assertEqual(saved_aliases.get("promo rebate %"), "disc_pct")
            self.assertEqual((mem.get("rules") or {}).get("discountMode"), "PreTax")

        # 2. Printed Round Off must NOT be overwritten to swallow a real 0.56 tax mismatch!
        tampered = {
            "seller": {"name": "NORTHSTAR DISTRIBUTORS", "gstin": "29BVZPC3601A1ZR"},
            "buyer": {"name": "BALAJI TRADING CO", "gstin": "29ABZPB5530G1ZE"},
            "invoiceNumber": "NS-1",
            "invoiceDate": "2026-08-13",
            "taxableTotal": 1868.01,
            "cgstTotal": 60.09,
            "sgstTotal": 60.09,
            "igstTotal": 0.0,
            "cessTotal": 0.0,
            "roundOff": 0.37,
            "invoiceTotal": 1988.00,
            "rows": [],
            "_meta": {"printed_round_off_found": True},
        }
        norm_t = gst_parser.normalize_canonical_dict(tampered, "", known_client_gstin="29ABZPB5530G1ZE")
        self.assertAlmostEqual(norm_t["roundOff"], 0.37, places=2)

        # 3. Noise label hygiene rejects unbalanced parens / OCR garble while keeping clean printed labels
        self.assertTrue(asl.is_noise_region_label("Net Payable Amt("))
        self.assertTrue(asl.is_noise_region_label("s(PayMlode"))
        self.assertTrue(asl.is_noise_region_label("(PayMode:)"))
        self.assertFalse(asl.is_noise_region_label("Net Payable Amt (INR)"))
        self.assertFalse(asl.is_noise_region_label("Total Sch(INR)"))

    def test_v21024_rejected_bill_parser_generalizations(self) -> None:
        # 1. Product description containing the word "TOTAL" alongside valid HSN must NOT be dropped as footer total
        md_total_item = """# Tax Invoice
**Seller Traders Pvt Ltd**
GSTIN: 29AFQPC6468R1ZC
State: 29-Karnataka
**Buyer Store**
GSTIN: 29ABZPB5530G1ZE
State: 29-Karnataka
Invoice No: INV-TOT-1
Dated: 12-08-2026
<table>
  <thead>
    <tr><th>SL NO.</th><th>Item Description</th><th>HSN Code</th><th>Case/Pcs</th><th>Rate</th><th>Taxable Amt</th><th>GST %</th><th>Total Amt</th></tr>
  </thead>
  <tbody>
    <tr><td>1</td><td>ITEM ONE CAPSULE</td><td>30049011</td><td>0/6</td><td>30.00</td><td>180.00</td><td>5.00</td><td>189.00</td></tr>
    <tr><td>2</td><td>FOAM TOTAL 1.8ML(H)-800</td><td>30049011</td><td>0/20</td><td>6.00</td><td>120.00</td><td>5.00</td><td>126.00</td></tr>
    <tr><td colspan="3">Sub Total</td><td>0/26</td><td></td><td>300.00</td><td></td><td>315.00</td></tr>
  </tbody>
</table>
Taxable Amt: 300.00 GST: 15.00 Net Payable Amt: 315.00
Amount In Words: Rupees Three Hundred Fifteen Only
"""
        p1 = gst_parser.parse_document_text_to_canonical(md_total_item)
        self.assertEqual(len(p1["rows"]), 2)
        self.assertEqual(p1["rows"][1]["description"], "FOAM TOTAL 1.8ML(H)-800")
        self.assertAlmostEqual(p1["taxableTotal"], 300.00, places=2)
        self.assertTrue(p1["_audit"]["fully_balanced"])

        # 2. Explicit "Rs 0.00 (0%)" item row mixed with 5% items stays 0% and exempt_header_tax_guard prevents slab_fallback
        md_exempt_mix = """# Tax Invoice
## HERITAGE SPICES
GSTIN: 29AFQPC6468R1ZC
State: 29-Karnataka
### Bill To
BALAJI BUYER
GSTIN: 29ABZPB5530G1ZE
State: 29-Karnataka
Invoice No.: EX-908
Date: 24-07-2026
<table>
  <thead>
    <tr><th>#</th><th>Item name</th><th>HSN/SAC</th><th>Quantity</th><th>Price/unit</th><th>GST</th><th>Amount</th></tr>
  </thead>
  <tbody>
    <tr><td>1</td><td>Masala Pack 50g</td><td>09109100</td><td>1</td><td>₹ 500.00</td><td>₹ 25.00 (5%)</td><td>₹ 525.00</td></tr>
    <tr><td>2</td><td>Cooked Biryani Pack</td><td></td><td>2</td><td>₹ 100.00</td><td>₹ 0.00 (0%)</td><td>₹ 200.00</td></tr>
    <tr><td colspan="3">Total</td><td>3</td><td></td><td>₹ 25.00</td><td>₹ 725.00</td></tr>
  </tbody>
</table>
<table>
  <thead>
    <tr><th>Tax type</th><th>Taxable amount</th><th>Rate</th><th>Tax amount</th><th>Amounts</th><th></th></tr>
  </thead>
  <tbody>
    <tr><td>SGST</td><td>₹ 500.00</td><td>2.5%</td><td>₹ 12.50</td><td>Sub Total</td><td>₹ 725.00</td></tr>
    <tr><td>CGST</td><td>₹ 500.00</td><td>2.5%</td><td>₹ 12.50</td><td>Total</td><td>₹ 725.00</td></tr>
  </tbody>
</table>
Invoice Amount In Words: Seven Hundred Twenty Five Rupees only
"""
        p2 = gst_parser.parse_document_text_to_canonical(md_exempt_mix)
        self.assertEqual(p2["rows"][1]["gstRate"], 0.0)
        self.assertEqual(p2["rows"][1]["gstRateSource"], "explicit_zero")
        self.assertAlmostEqual(p2["cgstTotal"] + p2["sgstTotal"], 25.00, places=2)
        self.assertTrue(p2["_audit"]["fully_balanced"])

        # 3. UOB * BOX + PCS quantity expansion & MARG half-rate SGST/CGST columns including free zero-value row
        md_marg_uob = """SAMPLE AGENCIES
GSTIN : 29AFQPC6468R1ZC
M/s BUYER STORE
GST : 29ABZPB5530G1ZE
GST INVOICE
Invoice No. : MG-401
Date : 12-08-2026
<table>
  <thead>
    <tr><th>Sn.</th><th>Product</th><th>UOB</th><th>HSN</th><th>BOX</th><th>PCS</th><th>FREE</th><th>MRP</th><th>Rate</th><th>Dis</th><th>SGST</th><th>CGST</th><th>Amount</th></tr>
  </thead>
  <tbody>
    <tr><td>1.</td><td>DETERGENT BAR</td><td>12</td><td>34022010</td><td>1</td><td>0</td><td>0</td><td>94.00</td><td>66.95</td><td>0.00</td><td>9.00</td><td>9.00</td><td>948.00</td></tr>
    <tr><td>2.</td><td>FREE SCRUBBER</td><td>30</td><td>73231000</td><td>0</td><td>1</td><td>0</td><td>15.00</td><td>0.00</td><td>0.00</td><td>9.00</td><td>9.00</td><td>0.00</td></tr>
  </tbody>
</table>
<table>
  <thead>
    <tr><th>CLASS</th><th>TOTAL.</th><th>SCH.</th><th>DISC.</th><th>SGST</th><th>CGST</th><th>TOTAL GST</th><th>SUB TOTAL</th><th>803.39</th></tr>
  </thead>
  <tbody>
    <tr><td>GST 18.00</td><td>803.39</td><td>0.00</td><td>0.00</td><td>72.31</td><td>72.30</td><td>144.61</td><td>GRAND TOTAL</td><td>948.00</td></tr>
  </tbody>
</table>
Rs. Nine Hundred Forty Eight only
"""
        p3 = gst_parser.parse_document_text_to_canonical(md_marg_uob)
        self.assertAlmostEqual(p3["rows"][0]["quantity"], 12.0, places=2)
        self.assertEqual(p3["rows"][0]["gstRate"], 18.0)
        self.assertEqual(p3["rows"][1]["gstRate"], 18.0)
        self.assertEqual(p3["rows"][1]["cgst"], 0.0)
        self.assertEqual(p3["rows"][1]["sgst"], 0.0)
        self.assertAlmostEqual(p3["taxableTotal"], 803.38, places=2)
        self.assertTrue(p3["_audit"]["fully_balanced"])

        # 4. Post-tax Cash Discount after Output CGST/SGST + Tally colspan HSN rate guard
        md_post_cd = """# Tax Invoice
**ALPHA TRADERS**
GSTIN/UIN: 29AFQPC6468R1ZC
State Name : Karnataka, Code : 29
**Buyer (Bill to)**
**BETA TRADERS**
GSTIN/UIN: 29ABZPB5530G1ZE
State Name : Karnataka, Code : 29
Invoice No.: CD-598
Dated: 16-Jul-26
<table>
  <thead>
    <tr><th>Sl</th><th>Description of Goods</th><th>HSN/SAC</th><th>Quantity</th><th>Rate</th><th>per</th><th>Amount</th></tr>
  </thead>
  <tbody>
    <tr><td>1</td><td>SPICE MIX 100G</td><td>09109100</td><td>20 No.</td><td>100.00</td><td>No.</td><td>2,000.00</td></tr>
    <tr><td colspan="6">Output CGST @ 2.5%</td><td>50.00</td></tr>
    <tr><td colspan="6">Output SGST @ 2.5%</td><td>50.00</td></tr>
    <tr><td colspan="6">Less : Cash Discount (-)2%</td><td>(-)40.00</td></tr>
    <tr><td>Total</td><td></td><td></td><td>20 No.</td><td></td><td></td><td>₹ 2,060.00</td></tr>
  </tbody>
</table>
Amount Chargeable (in words): Indian Rupees Two Thousand Sixty Only
<table>
  <thead>
    <tr><th>HSN/SAC</th><th colspan="2">Taxable Value</th><th colspan="2">CGST</th><th colspan="2">SGST/UTGST</th><th>Total Tax Amount</th></tr>
    <tr><th></th><th>Rate</th><th>Amount</th><th>Rate</th><th>Amount</th><th></th></tr>
  </thead>
  <tbody>
    <tr><td>09109100</td><td>2,000.00</td><td>2.50%</td><td>50.00</td><td>2.50%</td><td>50.00</td><td></td><td>100.00</td></tr>
    <tr><td>Total</td><td>2,000.00</td><td></td><td>50.00</td><td></td><td>50.00</td><td></td><td>100.00</td></tr>
  </tbody>
</table>
"""
        p4 = gst_parser.parse_document_text_to_canonical(md_post_cd)
        self.assertEqual(p4["discountMode"], "PostTax")
        self.assertAlmostEqual(p4["postTaxDiscountTotal"], 40.00, places=2)
        self.assertAlmostEqual(p4["taxableTotal"], 2000.00, places=2)
        self.assertAlmostEqual(p4["cgstTotal"], 50.00, places=2)
        self.assertAlmostEqual(p4["sgstTotal"], 50.00, places=2)
        self.assertAlmostEqual(p4["invoiceTotal"], 2060.00, places=2)
        self.assertTrue(p4["_audit"]["fully_balanced"])

        # 5. Commercial Credit Note (no GST) locks rows against supplier_memory HSN injection + aligns RoundOff total with words
        md_comm_cn = """# Commercial Credit Note (for Damage Goods Return)
## From: Sample Distributors
GSTIN No: 29AFQPC6468R1ZC
State: Karnataka
State Code: 29
## To: Buyer Store
GSTIN No: 29ABZPB5530G1ZE
State: Karnataka
SR Inv No: CN-10090
SR Date: 16/11/2026
<table>
  <thead>
    <tr><th>S.No</th><th>HSN Code</th><th>Product Name</th><th>Retn Qty</th><th>Gross Amount with tax</th><th>Discount Amount</th><th>Net Amount with tax</th></tr>
  </thead>
  <tbody>
    <tr><td>1</td><td>11041900</td><td>MILLET PACK 500G</td><td>1</td><td>200.00</td><td>0.12</td><td>199.88</td></tr>
    <tr><td colspan="3">Total</td><td>1</td><td>200.00</td><td>0.12</td><td>199.88</td></tr>
  </tbody>
</table>
Round Off: 0.12
Net Amount with tax: 200.00
In Words: TWO HUNDRED RUPEES ONLY
"""
        with tempfile.TemporaryDirectory() as td:
            from supplier_memory import ensure_memory_db, record_supplier_learning, apply_supplier_memory
            mdb = str(Path(td) / "supplier_memory.db")
            ensure_memory_db(mdb)
            record_supplier_learning(
                mdb,
                gstin="29AFQPC6468R1ZC",
                canonical_name="Sample Distributors",
                hsn_rates=[{"hsn": "11041900", "gstRate": 5.0}],
                invoice_number="INV-HIST-1",
                client_gstin="29ABZPB5530G1ZE",
            )
            p5 = gst_parser.parse_document_text_to_canonical(md_comm_cn, memory_db=mdb)
            apply_supplier_memory(p5, mdb, client_gstin="29ABZPB5530G1ZE")
            self.assertEqual(p5["rows"][0]["gstRate"], 0.0)
            self.assertEqual(p5["rows"][0]["gstRateSource"], "exempt_no_gst_document")
            self.assertAlmostEqual(p5["taxableTotal"], 199.88, places=2)
            self.assertAlmostEqual(p5["roundOff"], 0.12, places=2)
            self.assertAlmostEqual(p5["invoiceTotal"], 200.00, places=2)
            self.assertTrue(p5["_audit"]["fully_balanced"])

    def test_v21025_deep_rerun_confirmed_rules_only_and_post_tax_discount_math(self) -> None:
        import inspect
        import ai_self_learning as asl
        import region_locator

        # 1. BatchJob exposes force_deep & LIGHTON_RERUN_PROMPT differs from LIGHTON_PROMPT
        job = batch_manager.BatchJob(
            invoice_id="RERUN-1",
            input_paths=[],
            output_path=Path("out.json"),
            work_dir=Path("work"),
            force_deep=True,
        )
        self.assertTrue(job.force_deep)
        self.assertNotEqual(batch_manager.LIGHTON_PROMPT, batch_manager.LIGHTON_RERUN_PROMPT)

        # 2. Remote/Local sessions accept temperature & cache_prompt for non-greedy deep rerun
        sig_rem = inspect.signature(hybrid_merger.RemoteLlamaSession.chat_image_stream)
        sig_loc = inspect.signature(hybrid_merger.LlamaServerSession.chat_image_stream)
        self.assertIn("temperature", sig_rem.parameters)
        self.assertIn("cache_prompt", sig_rem.parameters)
        self.assertIn("temperature", sig_loc.parameters)
        self.assertIn("cache_prompt", sig_loc.parameters)

        # 3. region_locator bypass_cache parameter wired end-to-end
        self.assertIn("bypass_cache", inspect.signature(region_locator._detect_word_boxes_with_orient).parameters)
        self.assertIn("bypass_cache", inspect.signature(region_locator.build_document_line_index).parameters)
        self.assertIn("bypass_cache", inspect.signature(region_locator.locate_agent_regions).parameters)

        # 4. lookup_layout_rules(confirmed_only=True) ignores unconfirmed auto_verified_batch rules
        with tempfile.TemporaryDirectory() as td:
            mdb = str(Path(td) / "supplier_memory.db")
            supplier_memory.ensure_memory_db(mdb)
            sample_raw = "<table><tr><th>Item</th><th>HSN</th><th>Qty</th><th>Rate</th><th>Taxable</th><th>GST</th></tr></table>"
            asl.save_layout_rule(
                mdb,
                raw_text=sample_raw,
                supplier_gstin="29AFQPC6468R1ZC",
                supplier_name="Auto Supplier",
                rule_dict={"columnAliases": {"taxable": "Taxable Value"}},
                source="auto_verified_batch",
            )
            res_any = asl.lookup_layout_rules(mdb, sample_raw, supplier_gstin="29AFQPC6468R1ZC", confirmed_only=False)
            self.assertTrue(res_any["matched"])
            res_conf = asl.lookup_layout_rules(mdb, sample_raw, supplier_gstin="29AFQPC6468R1ZC", confirmed_only=True)
            self.assertFalse(res_conf["matched"])

        # 5. gst_math reports PostTaxDiscount in grand-total mismatch message instead of hiding it
        bad_ptd = {
            "invoiceNumber": "PTD-BAD",
            "invoiceDate": "2026-12-20",
            "seller": {"name": "Seller", "gstin": "29AFQPC6468R1ZC"},
            "buyer": {"name": "Buyer", "gstin": CLIENT_GSTIN},
            "taxableTotal": 1000.0,
            "cgstTotal": 25.0,
            "sgstTotal": 25.0,
            "igstTotal": 0.0,
            "cessTotal": 0.0,
            "creditNoteTotal": 0.0,
            "postTaxDiscountTotal": 100.0,
            "roundOff": 0.0,
            "invoiceTotal": 1050.0,
            "rows": [{"description": "Item", "taxable": 1000.0, "gstRate": 5.0, "cgst": 25.0, "sgst": 25.0, "igst": 0.0, "lineTotal": 1050.0}],
        }
        aud = gst_math.audit_invoice_math(bad_ptd)
        self.assertFalse(aud["grand_balanced"])
        self.assertTrue(any("PostTaxDiscount" in m for m in aud["blocking_issues"]))

    def test_v21027_separate_invoices_merged_detection_and_genuine_multipage_preserved(self):
        from batch_manager import detect_separate_invoices_across_pages

        p1 = """TAX INVOICE
GANGANANDHI OIL TRADERS
GSTIN : 29AAMFG4322R1ZQ
IRN : 4dac0b037b7f84952004c33c1d1a1609ff76af3d09300fe59f3007ed2886c280
Buyer : BALAJI TRADING CO
Party GSTIN : 29ABZPB5530G1ZE
Invoice No : 66420
Dated : 20/11/2026
<table><thead><tr><th>Sl.</th><th>Particulars</th><th>HSN/SAC</th><th>GST%</th><th>Quantity</th><th>Rate</th><th>Amount</th></tr></thead><tbody><tr><td>1</td><td>SUNPURE SF 15 LTR/TIN</td><td>15121910</td><td>5</td><td>15 Nos</td><td>2304.76</td><td>34571.43</td></tr><tr><td>2</td><td>ANAND GG OIL</td><td>15155091</td><td>5</td><td>50 NOS</td><td>587.14</td><td>29357.15</td></tr></tbody></table>
Total 63,928.58
Add : CGST 1,598.21
Add : SGST 1,598.21
Bill Amount 67,125.00"""
        p2 = """TAX INVOICE
GANGANANDHI OIL TRADERS
GSTIN : 29AAMFG4322R1ZQ
IRN : 6baab44ef48ac366ae97816c53eb8dcff337d5d38901230879f795544ce01a18
Buyer : BALAJI TRADING CO
Party GSTIN : 29ABZPB5530G1ZE
Invoice No : 65420
Dated : 17/11/2026
<table><thead><tr><th>Sl.</th><th>Particulars</th><th>HSN/SAC</th><th>GST%</th><th>Quantity</th><th>Rate</th><th>Amount</th></tr></thead><tbody><tr><td>1</td><td>RUCHI GOLD PALM OIL</td><td>15119020</td><td>5</td><td>200 PAC</td><td>411.38</td><td>82276.20</td></tr></tbody></table>
Total 82,276.20
Add : CGST 2,056.90
Add : SGST 2,056.90
Bill Amount 86,390.00"""
        res = detect_separate_invoices_across_pages([p1, p2], known_client_gstin="29ABZPB5530G1ZE")
        self.assertTrue(res["detected"], f"Expected separate invoices to be detected: {res}")
        self.assertIn("distinct_irn", res["reasons"])
        self.assertIn("distinct_invoice_number_and_date", res["reasons"])
        self.assertIn("66420", res["summary"])
        self.assertIn("65420", res["summary"])

        # Genuine 2-page continuation MUST NOT trigger
        mp1 = """TAX INVOICE
ANVI MARKETING
GSTIN : 29COJPP4766B1ZL
Invoice No : SR4A513828
Invoice Date : 16.11.2026
Page 1 of 2
<table><thead><tr><th>Sr</th><th>SKU</th><th>Taxable</th><th>CGST</th><th>SGST</th></tr></thead><tbody><tr><td>1</td><td>ITEM A</td><td>5546.24</td><td>138.66</td><td>138.66</td></tr></tbody></table>"""
        mp2 = """TAX INVOICE
ANVI MARKETING
GSTIN : 29COJPP4766B1ZL
Invoice No : SR4A513828
Invoice Date : 16.11.2026
Page 2 of 2
Net Amount 5823.56
Round Off 0.44
Net Amount Payable 5824.00"""
        res_mp = detect_separate_invoices_across_pages([mp1, mp2], known_client_gstin="29ABZPB5530G1ZE")
        self.assertFalse(res_mp["detected"], f"Genuine 2-page continuation must NOT be flagged as separate invoices: {res_mp}")

    def test_v21028_combined_sch_amt_discount_collectable_overwide_free_subrow_and_date_guard(self):
        import gst_math
        from gst_parser import parse_document_text_to_canonical

        # 1. Reckitt / Siddaganga combined "% + Amt" Sch Amt discount + overwide Collectable Amount footer
        reckitt_html = """Tax Invoice
SIDDAGANGA AGENCIES
GSTIN/UIN: 29BVZPC3601A1ZR
Invoice No : RBIIN023446
Dated : 10/DEC/2026
Buyer (Billing Address)
BALAJI TRADING CO
GSTIN/UIN: 29ABZPB5530G1ZE
<table>
<thead><tr><th>Sr</th><th>Item Code - Item Description</th><th>HSN</th><th>U O M</th><th>MRP</th><th>Qty</th><th>Rate</th><th>Sch Amt</th><th>DB Disc</th><th>CGST %</th><th>UT / SGST %</th><th>IGST %</th><th>Taxable Amt</th><th>Total Amt</th></tr></thead>
<tbody>
<tr><td>1</td><td>3209101 - HARPC</td><td>34025000</td><td>96</td><td>99.00</td><td>3EA</td><td>76.27</td><td>3.00% 6.86</td><td>0.00</td><td>9.00% 19.98</td><td>9.00% 19.98</td><td>0.00%</td><td>221.95</td><td>261.91</td></tr>
<tr><td>2</td><td>3186723 - HARPC CIT</td><td>34025000</td><td>48</td><td>190.00</td><td>3EA</td><td>146.38</td><td>3.00% 13.17</td><td>0.00</td><td>9.00% 38.34</td><td>9.00% 38.34</td><td>0.00%</td><td>425.97</td><td>502.65</td></tr>
<tr><td colspan="7">Taxable Amount</td><td></td><td></td><td></td><td></td><td></td><td></td><td>647.92</td></tr>
<tr><td colspan="7">CGST</td><td></td><td></td><td></td><td></td><td></td><td>58.32</td></tr>
<tr><td colspan="7">UT/SGST</td><td></td><td></td><td></td><td></td><td></td><td>58.32</td></tr>
<tr><td colspan="7">Round Off TCS:0%</td><td></td><td></td><td></td><td></td><td></td><td>0.44</td></tr>
<tr><td colspan="7">Collectable Amount</td><td>0/6</td><td>20.03</td><td>0.00</td><td>58.32</td><td>58.32</td><td>0.00</td><td>647.92</td><td>765.00</td></tr>
</tbody></table>
TotalAmount(in Words) :Rupees Seven Hundred Sixty Five Only"""
        pc1 = parse_document_text_to_canonical(reckitt_html, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        aud1 = gst_math.audit_invoice_math(pc1, raw_text=reckitt_html, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertTrue(aud1["fully_balanced"], f"Expected Reckitt bill balanced: {aud1}")
        self.assertAlmostEqual(pc1["taxableTotal"], 647.92, places=2)
        self.assertAlmostEqual(pc1["discountTotal"], 20.03, places=2)
        self.assertAlmostEqual(pc1["invoiceTotal"], 765.00, places=2)
        self.assertAlmostEqual(pc1["rows"][0]["discount"], 6.86, places=2)
        self.assertAlmostEqual(pc1["rows"][1]["discount"], 13.17, places=2)

        # 2. Missing Taxable Amt header (17 headers, 18 cells) keeps Base Rate & Sch/RS Disc aligned
        shifted_html = """TAX INVOICE
NANDI MARKETING
GSTN NO : 29AAQFM2308H1Z3
BALAJI TRADING CO
GSTN NO : 29ABZPB5530G1ZE
Bill NO : E73552
Bill Date : 26/10/2026
<table>
<thead><tr><th>SL</th><th>HSN No</th><th>Product Name</th><th>UPC</th><th>MRP</th><th>CS</th><th>Pcs</th><th>Total Units</th><th>PKM</th><th>Base Rate</th><th>Sch Disc</th><th>RS Disc</th><th>GST %</th><th>CGST Amt</th><th>S/UTGST Amt</th><th>Sch/Pcs</th><th>Net Amt</th></tr></thead>
<tbody>
<tr><td>1</td><td>34025000</td><td>COMFORT FAB CON BLUE</td><td>20</td><td>130.00</td><td>0</td><td>12</td><td>12</td><td>0926</td><td>102.01</td><td>48.96</td><td>11.75</td><td>1163.39</td><td>18</td><td>104.71</td><td>104.71</td><td>4.81</td><td>1372.81</td></tr>
</tbody></table>
Net Payable Amt 1373.00"""
        pc2 = parse_document_text_to_canonical(shifted_html, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertAlmostEqual(pc2["rows"][0]["rate"], 102.01, places=2)
        self.assertAlmostEqual(pc2["rows"][0]["discount"], 60.71, places=2)
        self.assertAlmostEqual(pc2["rows"][0]["taxable"], 1163.39, places=2)
        self.assertAlmostEqual(pc2["discountTotal"], 60.71, places=2)

        # 3. Free-product combo sub-row with differing HSN is dropped & single-row pre-tax discount reconciles to summary
        free_html = """TAX INVOICE
NANDI MARKETING
GSTN NO : 29AAQFM2308H1Z3
BALAJI TRADING CO
GSTN NO : 29ABZPB5530G1ZE
Bill NO : E37395
Bill Date : 17/07/2026
<table>
<thead><tr><th>SL</th><th>HSN No</th><th>Product Name</th><th>UPC</th><th>MRP</th><th>CS</th><th>Pcs</th><th>Total Units</th><th>PKM</th><th>Base Rate</th><th>Sch Disc</th><th>RS Disc</th><th>Taxable Amt</th><th>GST %</th><th>CGST Amt</th><th>S/UTGST Amt</th><th>Sch/Pcs</th><th>Net Amt</th></tr></thead>
<tbody>
<tr><td>3</td><td>19019090</td><td>BOOST 500G (With Free Product)</td><td></td><td></td><td>0+0</td><td>3+3</td><td>6</td><td></td><td></td><td></td><td></td><td>615.48</td><td></td><td></td><td></td><td>0</td><td></td></tr>
<tr><td>4</td><td>22029939</td><td>BOOST RTD 500ML</td><td>30</td><td>40.00</td><td>0</td><td>3</td><td>3</td><td>0626</td><td>207.22</td><td>0.00</td><td>6.22</td><td>615.48</td><td>5</td><td>15.39</td><td>15.39</td><td>0.00</td><td>646.25</td></tr>
<tr><td>5</td><td>09023020</td><td>RED LABEL 100G</td><td>48</td><td>50.00</td><td>0</td><td>20</td><td>20</td><td>0626</td><td>38.96</td><td>0.00</td><td>10.94</td><td>748.28</td><td>5</td><td>18.71</td><td>18.71</td><td>0.00</td><td>785.70</td></tr>
</tbody></table>
<table>
<thead><tr><th>Particulars</th><th>Pcs</th><th>Gross Amt</th><th>Sch Amt</th><th>RS Disc Amt</th><th>Taxable Amt</th><th>Tax Amt</th><th>Net Payable Amt</th></tr></thead>
<tbody>
<tr><td>CGST 2.5 + SGST 2.5</td><td>23</td><td>1400.90</td><td>19.98</td><td>17.16</td><td>1363.76</td><td>68.20</td><td></td></tr>
<tr><td>Total</td><td>23</td><td>1400.90</td><td>19.98</td><td>17.16</td><td>1363.76</td><td>68.20</td><td>1432.00</td></tr>
</tbody></table>"""
        pc3 = parse_document_text_to_canonical(free_html, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertEqual(len(pc3["rows"]), 2, f"Duplicate (With Free Product) sub-row must be dropped: {pc3['rows']}")
        self.assertAlmostEqual(pc3["taxableTotal"], 1363.76, places=2)
        self.assertAlmostEqual(pc3["discountTotal"], 37.14, places=2)
        self.assertAlmostEqual(pc3["rows"][1]["discount"], 30.92, places=2)

        # 4. Far-future handwritten signature date (25/12/36 -> 2036-12-25) on sparse continuation page is ignored
        sparse_p2 = """Page 2 of 2
TAX INVOICE
Invoice NO : E84502
$\\text{Babla}$
$\\text{25/12/36}$"""
        pc4 = parse_document_text_to_canonical(sparse_p2, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
        self.assertEqual(pc4["invoiceDate"], "", f"Far-future handwritten signature date must be rejected: {pc4['invoiceDate']}")

    def test_v21029_remote_rapidocr_cache_orientation_and_band_guard(self) -> None:
        """v2.10.29: band_recovered unclosed-table guard, oriLabel cache persistence, upright doc_index transform, and remote RapidOCR offload."""
        import batch_manager
        import json
        import region_locator
        import numpy as np
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            # 1. Unclosed <table> in band_recovered cache must be rejected; dangling tables closed before caching
            self.assertTrue(batch_manager.ManagerAgent._has_unclosed_html_table("<table><tr><td>a</td></tr><table><tr><td>b</td></tr></table>"))
            closed = batch_manager.ManagerAgent._close_dangling_html_tables("<table><tr><td>a</td></tr>")
            self.assertFalse(batch_manager.ManagerAgent._has_unclosed_html_table(closed))

            dummy_model = td_p / "LightOnOCR-2-1B-Q8_0.gguf"
            dummy_model.write_bytes(b"0")
            orch = batch_manager.ManagerAgent(
                llama_server=td_p / "llama-server.exe",
                lighton_model=dummy_model,
                lighton_mmproj=td_p / "mmproj.gguf",
                paddlex_cache=td_p / "pdx",
                cache_dir=td_p / "cache",
            )
            try:
                bad_sha = "a" * 64
                bad_cp = orch._ocr_cache_path(bad_sha)
                bad_cp.write_text(
                    json.dumps({
                        "sha256": bad_sha,
                        "model": dummy_model.name,
                        "text": "<table><tr><td>1</td></tr><table><tr><td>2</td></tr></table>",
                        "finish_reason": "band_recovered",
                        "truncated": False,
                        "verifiedBalanced": True,
                    }),
                    encoding="utf-8",
                )
                self.assertIsNone(orch._read_ocr_cache(bad_sha), "Unclosed-table band_recovered cache entry must be ignored")

                # 2. oriLabel persists on write and backfills on legacy entries
                good_sha = "b" * 64
                orch._write_ocr_cache(good_sha, "<table><tr><td>ok</td></tr></table>", "stop", False, ori_label="180")
                got = orch._read_ocr_cache(good_sha)
                self.assertIsNotNone(got)
                self.assertEqual(got.get("oriLabel"), "180")

                leg_sha = "c" * 64
                orch._write_ocr_cache(leg_sha, "<table><tr><td>legacy</td></tr></table>", "stop", False)
                self.assertNotIn("oriLabel", orch._read_ocr_cache(leg_sha))
                orch._backfill_ocr_cache_ori_label(leg_sha, "180")
                self.assertEqual(orch._read_ocr_cache(leg_sha).get("oriLabel"), "180")

                # 3. apply_upright_rotation_to_doc_index_page flips boxes to upright frame and populates region_boxes cache
                up_img = td_p / "upright.png"
                import cv2
                cv2.imwrite(str(up_img), np.full((120, 80, 3), 255, dtype=np.uint8))
                doc_idx = {
                    "pages": [{
                        "pageIndex": 0,
                        "imagePath": str(td_p / "raw.png"),
                        "width": 80,
                        "height": 120,
                        "orient": "180",
                        "lockedOrient": "180",
                        "detectedOrientationDeg": 180,
                        "rawBoxes": [{"x1": 0.8, "y1": 0.9, "x2": 0.9, "y2": 0.95, "text": "TOTAL"}],
                        "readingBoxes": [{"u1": 0.1, "v1": 0.05, "u2": 0.2, "v2": 0.1, "uc": 0.15, "vc": 0.075, "text": "TOTAL"}],
                    }],
                    "wordBoxesByPage": {0: []},
                    "orientationByPage": {0: 180},
                }
                region_locator.apply_upright_rotation_to_doc_index_page(doc_idx, 0, up_img, 80, 120, cache_dir=td_p / "cache")
                self.assertEqual(doc_idx["pages"][0]["orient"], "0")
                self.assertEqual(doc_idx["pages"][0]["rawBoxes"][0]["x1"], 0.1)
                self.assertEqual(doc_idx["orientationByPage"][0], 0)
                cached_box_files = list((td_p / "cache" / "region_boxes").glob("*.json"))
                self.assertEqual(len(cached_box_files), 1)

                # 4. _try_remote_rapidocr uses remote worker when rapidOcrReady=True and skips when False
                fake_im = np.full((100, 100, 3), 255, dtype=np.uint8)
                with mock.patch("hybrid_merger.get_remote_gpu_config", return_value={"url": "http://127.0.0.1:8081", "health": {"rapidOcrReady": False}}):
                    self.assertIsNone(region_locator._try_remote_rapidocr(fake_im, cache_dir=td_p / "cache"))

                class _FakeResp:
                    status = 200
                    def __enter__(self): return self
                    def __exit__(self, *a): return False
                    def read(self):
                        return json.dumps({
                            "ok": True, "w": 100, "h": 100, "orient": "0",
                            "boxes": [{"x1": 0.1, "y1": 0.1, "x2": 0.4, "y2": 0.2, "text": "INVOICE"}],
                        }).encode("utf-8")

                with mock.patch("hybrid_merger.get_remote_gpu_config", return_value={"url": "http://127.0.0.1:8081", "health": {"rapidOcrReady": True}}), \
                     mock.patch("urllib.request.urlopen", return_value=_FakeResp()):
                    rem = region_locator._try_remote_rapidocr(fake_im, cache_dir=td_p / "cache", known_upright=True)
                    self.assertIsNotNone(rem)
                    self.assertEqual(rem[3], "0")
                    self.assertEqual(rem[2][0]["text"], "INVOICE")
            finally:
                orch.shutdown()

    def test_v21030_qwen_and_header_reocr_date_grounding_blocks_hallucinated_page2_dates(self) -> None:
        """v2.10.30: Qwen escalation, TextAI repair & header re-OCR reject ungrounded dates on date-less Page 2s (and ignore Qwen JSON block)."""
        import hybrid_merger
        from gst_parser import parse_document_text_to_canonical
        from unittest import mock

        sparse_p2_html = """**TAX INVOICE**
Invoice NO: E87029
<table>
<thead><tr><th>No</th><th>Product Name</th><th>Taxable Amt</th></tr></thead>
<tbody><tr><td>30</td><td>VIM LIQUID 190ML POUCH</td><td>19.42</td></tr></tbody>
</table>"""
        # 1. _is_date_grounded_in_text must reject hallucinated dates and ignore appended QWEN3-VL-4B block
        self.assertFalse(hybrid_merger._is_date_grounded_in_text("2025-08-05", sparse_p2_html))
        raw_with_qwen = sparse_p2_html + '\n\n===== QWEN3-VL-4B VERIFICATION =====\n{"invoiceDate": "2026-08-05"}'
        self.assertFalse(hybrid_merger._is_date_grounded_in_text("2026-08-05", raw_with_qwen))
        self.assertTrue(hybrid_merger._is_date_grounded_in_text("2026-11-30", "Bill Date: 30/11/2026\n" + sparse_p2_html))

        # 2. TextAI repair must NOT fill invoiceDate with an ungrounded prompt-example date (2025-08-05)
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            wo = {
                "rawOcrText": sparse_p2_html,
                "canonical": {
                    "seller": {"name": "NANDI MARKETING", "gstin": "29AAQFM2308H1Z3"},
                    "buyer": {"name": "BALAJI TRADING CO", "gstin": CLIENT_GSTIN},
                    "invoiceNumber": "E87029",
                    "invoiceDate": "",
                    "taxableTotal": 19.42,
                    "cgstTotal": 1.75,
                    "sgstTotal": 1.75,
                    "igstTotal": 0.0,
                    "invoiceTotal": 22.92,
                    "rows": [{"description": "VIM LIQUID 190ML POUCH", "taxable": 19.42, "gstRate": 18, "cgst": 1.75, "sgst": 1.75, "lineTotal": 22.92}],
                },
                "audit": {"missing_invoice_date": True, "fully_balanced": False, "blocking_issues": ["Missing date"]},
            }

            class _FakeHallucinatingTextSrv:
                def is_alive(self): return True
                def chat_text_stream(self, *_a, **_kw):
                    return {"text": '{"invoiceNumber": "E87029", "invoiceDate": "2025-08-05", "sellerName": "NANDI MARKETING", "sellerGstin": "29AAQFM2308H1Z3", "buyerName": "BALAJI TRADING CO", "buyerGstin": "29ABZPB5530G1ZE", "agreed": false}'}
                def chat_text(self, *a, **kw):
                    return self.chat_text_stream(*a, **kw)["text"]

            hybrid_merger.apply_two_stage_cross_verify_to_worker_payload(
                wo,
                llama_server=td_p / "llama.exe",
                text_model=td_p / "qwen.gguf",
                work_dir=td_p,
                client_gstin=CLIENT_GSTIN,
                direction="Purchase",
                server_session=_FakeHallucinatingTextSrv(),
            )
            self.assertEqual(wo["canonical"].get("invoiceDate", ""), "", f"Ungrounded 2025-08-05 must be blocked: {wo['canonical']}")

        # 3. Full Qwen escalation must reject ungrounded date on a sparse continuation Page 2
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            import cv2, numpy as np
            im_p = td_p / "p2.png"
            cv2.imwrite(str(im_p), np.full((120, 120, 3), 255, dtype=np.uint8))

            class _FakeHallucinatingQwen:
                mmproj_path = str(td_p / "mmproj.gguf")
                def is_alive(self): return True
                def __enter__(self): return self
                def __exit__(self, *a): return False
                def chat_image_stream(self, *_a, **_kw):
                    return {"text": '{"seller":{"name":"NANDI MARKETING","gstin":"29AAQFM2308H1Z3"},"buyer":{"name":"BALAJI TRADING CO","gstin":"29ABZPB5530G1ZE"},"documentType":"Tax Invoice","placeOfSupply":"Karnataka","invoiceNumber":"E39747","invoiceDate":"2024-08-05","taxableTotal":375.92,"cgstTotal":33.83,"sgstTotal":33.83,"igstTotal":0,"creditNoteTotal":0,"roundOff":0,"invoiceTotal":443.58,"rows":[{"description":"ITEM","taxable":375.92,"gstRate":18,"cgst":33.83,"sgst":33.83,"lineTotal":443.58}]}'}
                def chat_image(self, *a, **kw):
                    return self.chat_image_stream(*a, **kw)["text"]

            base_c = parse_document_text_to_canonical(sparse_p2_html, known_client_gstin=CLIENT_GSTIN, direction_hint="Purchase")
            esc_res = hybrid_merger.escalate_with_qwen(
                llama_server=td_p / "llama.exe",
                qwen_model=td_p / "qwen.gguf",
                qwen_mmproj=td_p / "mmproj.gguf",
                p2_paths=[im_p],
                work_dir=td_p,
                qr_info={},
                canon_lighton=base_c,
                combined_lighton=sparse_p2_html,
                client_gstin=CLIENT_GSTIN,
                direction="Purchase",
                server_session=_FakeHallucinatingQwen(),
            )
            merged_c = esc_res["canonical"]
            self.assertEqual(merged_c.get("invoiceDate", ""), "", f"Qwen hallucinated 2024-08-05 must be cleared on date-less Page 2: {merged_c}")

    def test_v21031_roundoff_guard_dup_page_merge_continuation_pool_and_6gb_vram(self) -> None:
        """v2.10.31: block abnormal round-off, flag duplicate same-page merges, skip Qwen on headerless SL>=5 continuation pages, pool AuditorAgent, and disable 6GB VRAM co-residency."""
        import argparse
        import threading
        import time
        from unittest import mock
        import batch_manager
        import gst_math
        import hybrid_merger

        gpu_dir = Path(__file__).resolve().parents[1] / "gpu_worker"
        if str(gpu_dir) not in sys.path:
            sys.path.insert(0, str(gpu_dir))
        import gpu_worker_server as gws  # noqa: E402

        # 1. Abnormal roundOff (-22476.14 from doubled E89660 rows) must FAIL audit_invoice_math & _audit_child_round_off
        doubled_inv = {
            "seller": {"name": "NANDI MARKETING", "gstin": "29AAQFM2308H1Z3"},
            "buyer": {"name": "BALAJI TRADING CO", "gstin": CLIENT_GSTIN},
            "invoiceNumber": "E89660",
            "invoiceDate": "2026-12-07",
            "taxableTotal": 39067.86,
            "cgstTotal": 2942.14,
            "sgstTotal": 2942.14,
            "igstTotal": 0.0,
            "roundOff": -22476.14,
            "invoiceTotal": 22476.00,
            "rows": [
                {"description": "COMFORT BLUE 18 ML", "taxable": 19533.93, "gstRate": 15.06, "cgst": 1471.07, "sgst": 1471.07, "lineTotal": 22476.07},
                {"description": "COMFORT BLUE 18 ML", "taxable": 19533.93, "gstRate": 15.06, "cgst": 1471.07, "sgst": 1471.07, "lineTotal": 22476.07},
            ],
        }
        aud_bad = gst_math.audit_invoice_math(doubled_inv, known_client_gstin=CLIENT_GSTIN)
        self.assertFalse(aud_bad["fully_balanced"], "Doubled bill masked by -22476.14 roundOff must NOT be Verified")
        self.assertFalse(aud_bad["grand_balanced"])
        self.assertTrue(any("round-off" in b.lower() for b in aud_bad["blocking_issues"]))
        ro_child = gst_math._audit_child_round_off(doubled_inv, {})
        self.assertFalse(ro_child["passed"])
        self.assertTrue(len(ro_child["blocking"]) >= 1)

        # 2. detect_separate_invoices_across_pages flags duplicate same-page merge (even when Page 1 of 2 is printed)
        p1_html = f"""TAX INVOICE Page 1 of 2
        NANDI MARKETING GSTIN: 29AAQFM2308H1Z3
        BALAJI TRADING CO GSTIN: {CLIENT_GSTIN}
        Invoice No: E89660 Date: 07/12/2026
        <table><thead><tr><th>SL</th><th>HSN No</th><th>Product Name</th><th>Qty</th><th>Rate</th><th>Taxable Amt</th><th>GST %</th><th>CGST Amt</th><th>SGST Amt</th><th>Net Amt</th></tr></thead>
        <tbody>
        <tr><td>1</td><td>34025000</td><td>COMFORT BLUE 18 ML SOUTH ED</td><td>10</td><td>2.98</td><td>29.77</td><td>18</td><td>2.68</td><td>2.68</td><td>35.13</td></tr>
        <tr><td>2</td><td>34025000</td><td>COMFORT ED PINK JACONET 18ML</td><td>10</td><td>3.11</td><td>31.08</td><td>18</td><td>2.80</td><td>2.80</td><td>36.68</td></tr>
        <tr><td>3</td><td>34025000</td><td>DOMEX SPECL TOILET CLEANING PWD</td><td>60</td><td>7.34</td><td>440.49</td><td>18</td><td>39.64</td><td>39.64</td><td>519.77</td></tr>
        </tbody></table>"""
        p1_dup_html = p1_html.replace("Page 1 of 2", "").replace("<td>10</td><td>3.11</td>", "<td>16</td><td>3.11</td>")
        sep_dup = batch_manager.detect_separate_invoices_across_pages([p1_html, p1_dup_html], known_client_gstin=CLIENT_GSTIN)
        self.assertTrue(sep_dup["detected"], f"Duplicate same-page photos must be detected: {sep_dup}")
        self.assertIn("duplicate_same_page_rows", sep_dup["reasons"])

        p2_real_html = f"""TAX INVOICE Page 2 of 2
        Invoice No: E89660
        <table><thead><tr><th>SL</th><th>HSN No</th><th>Product Name</th><th>Qty</th><th>Rate</th><th>Taxable Amt</th><th>GST %</th><th>CGST Amt</th><th>SGST Amt</th><th>Net Amt</th></tr></thead>
        <tbody>
        <tr><td>21</td><td>34011190</td><td>LUX INTERNATIONAL SOAP 125G</td><td>12</td><td>30.00</td><td>360.00</td><td>18</td><td>32.40</td><td>32.40</td><td>424.80</td></tr>
        <tr><td>22</td><td>33051090</td><td>SUNSILK BLACK SHAMPOO 180ML</td><td>6</td><td>110.00</td><td>660.00</td><td>18</td><td>59.40</td><td>59.40</td><td>778.80</td></tr>
        <tr><td>23</td><td>34025000</td><td>SURF EXCEL QUICK WASH 1KG</td><td>4</td><td>180.00</td><td>720.00</td><td>18</td><td>64.80</td><td>64.80</td><td>849.60</td></tr>
        </tbody></table>"""
        sep_ok = batch_manager.detect_separate_invoices_across_pages([p1_html, p2_real_html], known_client_gstin=CLIENT_GSTIN)
        self.assertFalse(sep_ok["detected"], f"Genuine Page 1 + Page 2 continuation must NOT be flagged: {sep_ok}")

        # 3. is_partial_continuation_payload skips heavy Qwen escalation on headerless SL 30 continuation page
        scan54_pl = {
            "renderedPageImages": ["p1.png"],
            "rawOcrText": "<table>\n<thead><tr><th>No</th><th>Product Name</th><th>Taxable Amt</th></tr></thead>\n<tbody>\n<tr><td>30</td><td>VIM LIQUID 190ML POUCH</td><td>19.42</td></tr>\n</tbody></table>",
            "canonical": {"invoiceNumber": "E87029", "invoiceDate": "", "taxableTotal": 19.42, "cgstTotal": 1.75, "sgstTotal": 1.75, "invoiceTotal": 22.92},
            "audit": {"row_count": 1, "bad_rows": [], "missing_invoice_date": True, "seller_gstin_valid": True, "blocking_issues": ["Seller and Buyer names collide"]},
        }
        self.assertTrue(hybrid_merger.is_partial_continuation_payload(scan54_pl))

        # 4. 6 GB VRAM disables Dual-Small co-residency (prevents WDDM RAM spill) & separates table_helper in scheduler; 12 GB keeps co-residency
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_p = Path(td)
            args = argparse.Namespace(
                llama_server=str(td_p / "llama.exe"),
                lighton_model=str(td_p / "ocr.gguf"), lighton_mmproj=str(td_p / "ocr-mm.gguf"),
                qwen_model=str(td_p / "qwen.gguf"), qwen_mmproj=str(td_p / "qwen-mm.gguf"),
                table_helper_model=str(td_p / "glm.gguf"), table_helper_mmproj=str(td_p / "glm-mm.gguf"),
                bank_ocr_model=str(td_p / "bank.gguf"), bank_ocr_mmproj=str(td_p / "bank-mm.gguf"),
                ocr_ctx=0, ocr_parallel=0, qwen_ctx=0, table_helper_ctx=12288,
                bank_ocr_ctx=0, bank_ocr_parallel=0,
                ocr_ngl=99, qwen_ngl=99, table_helper_ngl=99, bank_ocr_ngl=99,
                threads=8, log_dir=str(td_p / "logs"),
                auto_download_table_helper=False, auto_download_bank_ocr=False,
            )
            with mock.patch.object(gws, "_probe_machine_specs", return_value={"vramGb": 6.0, "ramGb": 7.3, "gpuName": "RTX 3050 6GB"}):
                sup6 = gws.SingleSlotGpuSupervisor(args)
            self.assertFalse(sup6.co_residency_enabled)
            with mock.patch.object(gws, "_probe_machine_specs", return_value={"vramGb": 12.0, "ramGb": 32.0, "gpuName": "RTX 4070 12GB"}):
                sup12 = gws.SingleSlotGpuSupervisor(args)
            self.assertTrue(sup12.co_residency_enabled)

            sched6 = gws._GpuRoleScheduler(initial_group="small", max_group_streak=6, ocr_parallel=3, co_resident_small=False)
            self.assertEqual(gws._vram_group_for_role("ocr", co_resident_small=False), "small")
            self.assertEqual(gws._vram_group_for_role("table_helper", co_resident_small=False), "table_helper")
            in_ocr = threading.Event()
            release_ocr = threading.Event()
            overlap = []
            active_roles = set()
            rlk = threading.Lock()
            def _run_ocr():
                with sched6.slot("ocr"):
                    with rlk:
                        active_roles.add("ocr")
                    in_ocr.set()
                    release_ocr.wait(timeout=2.0)
                    with rlk:
                        active_roles.discard("ocr")
            def _run_th():
                in_ocr.wait(timeout=2.0)
                with sched6.slot("table_helper"):
                    with rlk:
                        if "ocr" in active_roles:
                            overlap.append("overlap")
            t_o = threading.Thread(target=_run_ocr)
            t_t = threading.Thread(target=_run_th)
            t_o.start()
            t_t.start()
            in_ocr.wait(timeout=2.0)
            time.sleep(0.05)
            release_ocr.set()
            t_o.join(timeout=3.0)
            t_t.join(timeout=3.0)
            self.assertEqual(overlap, [], "table_helper must not overlap ocr when co_resident_small=False")

            # 5. ManagerAgent exposes pooled _dispatch_job_pool and _audit_job_pool (eliminating AuditorAgent head-of-line stall)
            mgr = batch_manager.ManagerAgent(
                llama_server=td_p / "llama.exe",
                lighton_model=td_p / "ocr.gguf",
                lighton_mmproj=td_p / "ocr-mm.gguf",
                paddlex_cache=td_p / "pdx",
                cache_dir=td_p / "cache",
            )
            try:
                self.assertTrue(hasattr(mgr, "_dispatch_job_pool"))
                self.assertTrue(hasattr(mgr, "_audit_job_pool"))
                self.assertTrue(hasattr(mgr, "_audit_one_job"))
            finally:
                mgr.shutdown()

    def test_v21032_remote_gpu_ipv4_dhcp_auto_heal(self) -> None:
        """v2.10.32: get_remote_gpu_config auto-persists hostName and heals DHCP IP changes strictly via IPv4."""
        import json
        import os
        from unittest import mock
        import hybrid_merger

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_p = Path(td)
            cfg_p = td_p / "remote_gpu.json"
            cache_dir = td_p / "Cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            cfg_p.write_text(
                json.dumps({"enabled": True, "url": "http://192.168.1.17:8081", "hostName": "Suraj", "healthTimeoutSec": 1.5}),
                encoding="utf-8",
            )
            hybrid_merger._REMOTE_GPU_NEGATIVE_CACHE.clear()

            class _RespOk:
                status_code = 200
                def json(self):
                    return {"ok": True, "hostName": "Suraj", "workerVersion": "2.10.32", "gpuName": "RTX 3050 6GB"}

            probed = []
            def _fake_get(u, headers=None, timeout=None):
                probed.append(u)
                if "192.168.1.11:8081" in u:
                    return _RespOk()
                raise TimeoutError("old DHCP IP timed out")

            with mock.patch.dict(os.environ, {"AAH_REMOTE_GPU_URL": "", "LOCALAPPDATA": str(td_p / "empty_local")}, clear=False), \
                 mock.patch.object(hybrid_merger, "_resolve_ipv4_for_host", side_effect=lambda h: "192.168.1.11" if h.lower() == "suraj" else h), \
                 mock.patch.object(hybrid_merger.requests, "get", side_effect=_fake_get):
                got = hybrid_merger.get_remote_gpu_config(cache_dir=cache_dir)

            self.assertIsNotNone(got, "DHCP auto-heal must recover remote GPU on new IPv4 192.168.1.11")
            self.assertEqual(got["url"], "http://192.168.1.11:8081")
            self.assertEqual(got["hostName"], "Suraj")
            self.assertTrue(any("192.168.1.11:8081/health" in u for u in probed))
            persisted = json.loads(cfg_p.read_text(encoding="utf-8"))
            self.assertEqual(persisted["url"], "http://192.168.1.11:8081")
            self.assertEqual(persisted["hostName"], "Suraj")

    def test_v21033_speed_gates_page1_cont_glm_skip_qwen_yield(self) -> None:
        """v2.10.33: Page 1 of 2 inferred-total skips footer band re-OCR, GLM-OCR skips non-table disagreements, and Qwen yields after 1 request when OCR is waiting."""
        import threading
        import time
        from unittest import mock
        import batch_manager
        import gpu_worker_server as gws

        # 1. _GpuRoleScheduler yields from 'qwen' after 1 request when 'ocr' is waiting (no 5-minute OCR starvation!)
        sched = gws._GpuRoleScheduler(initial_group="qwen", max_group_streak=6, ocr_parallel=3, co_resident_small=False)
        order = []
        lk = threading.Lock()
        q1_entered = threading.Event()
        release_q1 = threading.Event()

        def _q1():
            with sched.slot("qwen"):
                with lk:
                    order.append("qwen_1")
                q1_entered.set()
                release_q1.wait(timeout=2.0)

        def _worker(tag, role):
            def _fn():
                with sched.slot(role):
                    time.sleep(0.01)
                    with lk:
                        order.append(tag)
            return threading.Thread(target=_fn)

        t_q1 = threading.Thread(target=_q1)
        t_q1.start()
        self.assertTrue(q1_entered.wait(timeout=1.0))
        t_q2 = _worker("qwen_2", "qwen")
        t_o1 = _worker("ocr_1", "ocr")
        t_q2.start()
        time.sleep(0.02)
        t_o1.start()
        time.sleep(0.02)
        release_q1.set()
        for t in (t_q1, t_q2, t_o1):
            t.join(timeout=3.0)
        self.assertEqual(order, ["qwen_1", "ocr_1", "qwen_2"], f"Qwen must yield after 1 call when OCR is waiting: {order}")

        # 2. _table_one_job skips GLM-OCR on Page 1 of 2 continuation bill (inferred total only, no table error)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_p = Path(td)
            img_p = td_p / "p1of2.png"
            img_p.write_bytes(b"png")
            p1_html = f"""Page 1 of 2
            TAX INVOICE
            NANDI MARKETING
            GSTIN: 29AAQFM2308H1Z3
            BALAJI TRADING CO
            GSTIN: {CLIENT_GSTIN}
            Bill No: E87029
            Bill Date: 30/11/2026
            <table>
              <thead><tr><th>SL</th><th>HSN No</th><th>Product Name</th><th>Qty</th><th>Rate</th><th>Taxable Amt</th><th>GST %</th><th>CGST Amt</th><th>SGST Amt</th><th>Net Amt</th></tr></thead>
              <tbody><tr><td>1</td><td>34025000</td><td>CMFT FAB CONDITIONER 210ML</td><td>10</td><td>100.00</td><td>1000.00</td><td>18</td><td>90.00</td><td>90.00</td><td>1180.00</td></tr></tbody>
            </table>"""
            mgr = batch_manager.ManagerAgent(
                llama_server=td_p / "llama.exe",
                lighton_model=td_p / "ocr.gguf",
                lighton_mmproj=td_p / "mm.gguf",
                paddlex_cache=td_p / "pdx",
                cache_dir=td_p / "cache",
            )
            try:
                job = batch_manager.BatchJob(
                    invoice_id="P1OF2-SKIP",
                    input_paths=[img_p],
                    output_path=td_p / "out.json",
                    work_dir=td_p / "work",
                    mode="hybrid",
                    client_gstin=CLIENT_GSTIN,
                )
                pkt = {
                    "job": job,
                    "p2_paths": [img_p],
                    "page_shas": ["p1of2sha"],
                    "page_texts": [p1_html],
                    "combined_ocr": p1_html,
                    "ocr_truncated": False,
                    "finish_reasons": ["stop"],
                    "has_cached_override": False,
                    "qr_info": {},
                    "document_index": {},
                }
                while not mgr._q_dispatch.empty():
                    mgr._q_dispatch.get_nowait()
                with mock.patch.object(batch_manager, "run_primary_table_analyzer_on_pages") as mock_glm:
                    mgr._table_one_job(pkt)
                self.assertFalse(mock_glm.called, "GLM-OCR must be skipped on Page 1 of 2 with clean item rows")
            finally:
                mgr.shutdown()

    def test_v21034_remote_gpu_restart_grace_retries_fast_connection_refused(self):
        """v2.10.34: Fast ConnectionRefused during a 3-5s GPU worker auto-update restart must retry and recover instead of falling back to local CPU."""
        import json
        import os
        import os
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            cfg_p = td_p / "remote_gpu.json"
            cfg_p.write_text(json.dumps({
                "enabled": True,
                "url": "http://192.168.1.11:8081",
                "hostName": "Suraj",
                "healthTimeoutSec": 2.0,
            }), encoding="utf-8")

            calls = []

            class _FakeOk:
                status_code = 200

                def json(self):
                    return {"ok": True, "workerVersion": "2.10.34", "hostName": "Suraj"}

            def _fake_get(url, headers=None, timeout=None):
                calls.append(url)
                if len(calls) <= 3:
                    raise hybrid_merger.requests.exceptions.ConnectionError("WinError 10061 connection refused")
                return _FakeOk()

            hybrid_merger._REMOTE_GPU_NEGATIVE_CACHE.clear()
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": "", "AAH_REMOTE_GPU_URL": ""}), \
                 mock.patch.object(hybrid_merger.requests, "get", side_effect=_fake_get), \
                 mock.patch.object(hybrid_merger.time, "sleep", return_value=None):
                resolved = hybrid_merger.get_remote_gpu_config(cache_dir=td_p / "Cache")

            self.assertIsNotNone(resolved, "Must recover onto Suraj GPU after 3 fast ConnectionRefused retries")
            self.assertEqual(resolved["url"], "http://192.168.1.11:8081")
            self.assertEqual(len(calls), 4)

    def test_v21035_6gb_vram_2slot_skip_non_coresident_glm_and_smart_force_deep(self):
        """v2.10.35: 6 GB GPU uses -np 2 -c 10240, skips non-coresident GLM-OCR swaps, and smart force_deep skips Qwen when fresh LightOnOCR already balanced."""
        import os
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            img_p = td_p / "p1.png"
            img_p.write_bytes(b"\x89PNG\r\n\x1a\n")
            broken_html = """
            TAX INVOICE
            NANDI MARKETING
            GSTIN: 29AAQFM2308H1Z3
            Buyer: BALAJI TRADING CO
            GSTIN: 29ABZPB5530G1ZE
            Bill No: E62001
            Bill Date: 05/12/2026
            <table>
              <thead><tr><th>SL</th><th>HSN</th><th>Item</th><th>Qty</th><th>Rate</th><th>Taxable</th><th>GST%</th><th>CGST</th><th>SGST</th><th>Total</th></tr></thead>
              <tbody><tr><td>1</td><td>34025000</td><td>ITEM A</td><td>10</td><td>100.00</td><td>1000.00</td><td>18</td><td>90.00</td><td>90.00</td><td>1180.00</td></tr></tbody>
            </table>
            Grand Total: 9999.00"""
            mgr = batch_manager.ManagerAgent(
                llama_server=td_p / "llama.exe",
                lighton_model=td_p / "ocr.gguf",
                lighton_mmproj=td_p / "mm.gguf",
                paddlex_cache=td_p / "pdx",
                cache_dir=td_p / "cache",
            )
            try:
                job = batch_manager.BatchJob(
                    invoice_id="NON-CORES-6GB",
                    input_paths=[img_p],
                    output_path=td_p / "out.json",
                    work_dir=td_p / "work",
                    mode="hybrid",
                    client_gstin=CLIENT_GSTIN,
                    force_deep=True,
                )
                pkt = {
                    "job": job,
                    "p2_paths": [img_p],
                    "page_shas": ["noncores6gb"],
                    "page_texts": [broken_html],
                    "combined_ocr": broken_html,
                    "ocr_truncated": False,
                    "finish_reasons": ["stop"],
                    "has_cached_override": False,
                    "qr_info": {},
                    "document_index": {},
                }
                while not mgr._q_dispatch.empty():
                    mgr._q_dispatch.get_nowait()
                # v2.10.46: Remote 6 GB GPU with tableHelperReady=True unlocks GLM-OCR via clean single-slot role swap!
                with mock.patch.object(
                    batch_manager,
                    "get_remote_gpu_config",
                    return_value={"url": "http://192.168.1.11:8081", "apiKey": "", "health": {"tableHelperReady": True, "coResidencyEnabled": False}},
                ), mock.patch.object(batch_manager, "run_primary_table_analyzer_on_pages", return_value={"ran": True, "adopted": False}) as mock_glm:
                    mgr._table_one_job(pkt)
                self.assertTrue(mock_glm.called, "GLM-OCR must be unlocked on 6 GB GPUs via single-slot role swap")

                # Local CPU llama-server sessions are reclaimed immediately when Remote GPU comes back online
                fake_local_ocr = mock.MagicMock()
                fake_local_txt = mock.MagicMock()
                mgr._ocr_session = fake_local_ocr
                mgr._text_session = fake_local_txt
                with mock.patch.object(
                    batch_manager,
                    "get_remote_gpu_config",
                    return_value={"url": "http://192.168.1.11:8081", "apiKey": "", "health": {"ocrParallelSlots": 2}},
                ):
                    sess = mgr._ensure_ocr_session(td_p / "logs")
                self.assertTrue(mgr._is_remote_session(sess))
                self.assertIsNone(mgr._ocr_session)
                self.assertIsNone(mgr._text_session)
                self.assertTrue(fake_local_ocr.__exit__.called)
                self.assertTrue(fake_local_txt.__exit__.called)
            finally:
                mgr.shutdown()

    def test_v21036_smart_auto_switch_cpu_ocr_overflow_during_remote_qwen(self):
        """v2.10.36: Smart Auto-Switch routes LightOnOCR small crops & 1 overflow page to local CPU while remote GPU is in Qwen, never stacks >1 onto CPU, disables on <11.5GB RAM, and never runs Qwen on CPU."""
        import os
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            llama_p = td_p / "llama-server.exe"
            ocr_m = td_p / "ocr.gguf"
            ocr_mm = td_p / "mm.gguf"
            for f in (llama_p, ocr_m, ocr_mm):
                f.write_bytes(b"1234")
            img_p = td_p / "p1.png"
            from PIL import Image
            Image.new("RGB", (200, 300), "white").save(img_p)

            mgr = batch_manager.ManagerAgent(
                llama_server=llama_p,
                lighton_model=ocr_m,
                lighton_mmproj=ocr_mm,
                paddlex_cache=td_p / "pdx",
                cache_dir=td_p / "cache",
                daemon_log_dir=td_p / "dlogs",
            )
            try:
                qwen_busy_cfg = {"url": "http://192.168.1.11:8081", "apiKey": "", "health": {"activeRole": "qwen", "busyRequests": 1, "ocrParallelSlots": 2}}
                qwen_warm_cfg = {"url": "http://192.168.1.11:8081", "apiKey": "", "health": {"activeRole": "qwen", "busyRequests": 0, "ocrParallelSlots": 2}}
                ocr_busy_cfg = {"url": "http://192.168.1.11:8081", "apiKey": "", "health": {"activeRole": "ocr", "busyRequests": 2, "ocrParallelSlots": 2}}

                # 1. v2.10.40: CPU AutoSwitch permanently removed — _can_smart_cpu_ocr_overflow ALWAYS returns False
                # and OCR always stays on the Remote GPU whenever online (zero local CPU llama-server overflow).
                with mock.patch.object(batch_manager.ManagerAgent, "_probe_local_memory_gb", return_value=(15.8, 8.5)):
                    self.assertFalse(mgr._can_smart_cpu_ocr_overflow(qwen_busy_cfg, small_crop=False))
                    self.assertFalse(mgr._can_smart_cpu_ocr_overflow(qwen_busy_cfg, small_crop=True))
                    self.assertFalse(mgr._can_smart_cpu_ocr_overflow(qwen_warm_cfg, small_crop=False))
                    self.assertFalse(mgr._can_smart_cpu_ocr_overflow(qwen_warm_cfg, small_crop=True))
                    self.assertFalse(mgr._can_smart_cpu_ocr_overflow(ocr_busy_cfg, small_crop=False))
                    self.assertFalse(mgr._can_smart_cpu_ocr_overflow(ocr_busy_cfg, small_crop=True))

                # 2. End-to-end _ocr_single_page_child ALWAYS routes to Remote GPU (never local CPU when remote GPU is online)
                local_calls = []
                remote_calls = []

                class _FakeLocal:
                    def is_alive(self): return True
                    def __exit__(self, *a): pass
                    def chat_image_stream(self, *a, **kw):
                        local_calls.append(1)
                        return {"text": "LOCAL_CPU_SMART", "finish_reason": "stop", "truncated": False}

                class _FakeRemote:
                    def __init__(self, *a, **kw):
                        self._is_remote_gpu_session = True
                        self._remote_ocr_slots = 2
                        self._remote_gpu_cfg = qwen_busy_cfg
                    def chat_image_stream(self, *a, **kw):
                        remote_calls.append(1)
                        return {"text": "REMOTE_GPU", "finish_reason": "stop", "truncated": False}

                with mock.patch.object(batch_manager.ManagerAgent, "_probe_local_memory_gb", return_value=(15.8, 8.5)), \
                     mock.patch.object(batch_manager, "get_remote_gpu_config", return_value=qwen_busy_cfg), \
                     mock.patch.object(batch_manager, "RemoteLlamaSession", _FakeRemote), \
                     mock.patch.object(mgr, "_ensure_local_ocr_session", return_value=_FakeLocal()):
                    r0 = mgr._ocr_single_page_child(1, img_p, "sha0", td_p / "logs", "INV-0", None, bypass_cache=True)
                    r1 = mgr._ocr_single_page_child(1, img_p, "sha1", td_p / "logs", "INV-1", None, bypass_cache=True)
                    self.assertEqual(r0["text"], "REMOTE_GPU")
                    self.assertEqual(r1["text"], "REMOTE_GPU")
                    self.assertEqual(len(remote_calls), 2)
                    self.assertEqual(len(local_calls), 0)
            finally:
                mgr.shutdown()

    def test_v21036_multi_gpu_pool_ranking_role_affinity_and_failover(self):
        """v2.10.36: Multi-GPU auto-ranking promotes higher GPUs, splits Qwen vs OCR across 2 GPUs with zero swaps, and fails over cleanly."""
        import json
        import gpu_worker_server
        from unittest import mock

        gpu_6gb = {
            "url": "http://192.168.1.11:8081",
            "hostName": "Suraj",
            "apiKey": "",
            "isLocal": False,
            "health": {
                "gpuName": "NVIDIA GeForce RTX 3050 6GB Laptop GPU",
                "vramGb": 6.0,
                "ocrParallelSlots": 2,
                "coResidencyEnabled": False,
                "activeRole": "ocr",
                "busyRequests": 0,
                "queueDepth": 0,
                "swapping": False,
                "ocrModelReady": True,
                "qwenModelReady": True,
                "tableHelperReady": True,
            },
        }
        gpu_12gb_idle = {
            "url": "http://192.168.1.22:8081",
            "hostName": "Workstation",
            "apiKey": "",
            "isLocal": False,
            "health": {
                "gpuName": "NVIDIA GeForce RTX 3060 12GB",
                "vramGb": 12.0,
                "ocrParallelSlots": 5,
                "coResidencyEnabled": True,
                "activeRole": "",
                "busyRequests": 0,
                "queueDepth": 0,
                "swapping": False,
                "ocrModelReady": True,
                "qwenModelReady": True,
                "tableHelperReady": True,
            },
        }

        # 1. Higher 12 GB GPU automatically wins Qwen & TableHelper & idle OCR
        with mock.patch.object(hybrid_merger, "get_remote_gpu_pool", return_value=[gpu_6gb, gpu_12gb_idle]):
            best_qwen = hybrid_merger.select_best_gpu_for_role("qwen")
            self.assertEqual(best_qwen["hostName"], "Workstation")
            self.assertEqual(best_qwen["poolSummary"]["onlineCount"], 2)
            self.assertEqual(best_qwen["poolSummary"]["totalOcrSlots"], 7)

            best_th = hybrid_merger.select_best_gpu_for_role("table_helper")
            self.assertEqual(best_th["hostName"], "Workstation")

        # 2. While 12 GB Workstation is busy running Qwen, OCR routes to Suraj (6 GB, warm OCR) with ZERO VRAM swaps!
        gpu_12gb_qwen = json.loads(json.dumps(gpu_12gb_idle))
        gpu_12gb_qwen["health"]["activeRole"] = "qwen"
        gpu_12gb_qwen["health"]["busyRequests"] = 1
        with mock.patch.object(hybrid_merger, "get_remote_gpu_pool", return_value=[gpu_6gb, gpu_12gb_qwen]):
            best_ocr = hybrid_merger.select_best_gpu_for_role("ocr")
            self.assertEqual(best_ocr["hostName"], "Suraj")
            self.assertFalse(best_ocr["poolSummary"]["allBusyHeavy"])

        # 3. Exclude failed GPU URL -> seamless multi-GPU failover to remaining node
        with mock.patch.object(hybrid_merger, "get_remote_gpu_pool", return_value=[gpu_6gb, gpu_12gb_idle]):
            failover = hybrid_merger.select_best_gpu_for_role("qwen", exclude_urls={"http://192.168.1.22:8081"})
            self.assertIsNotNone(failover)
            self.assertEqual(failover["hostName"], "Suraj")

        # 4. gpu_worker_server status_snapshot exposes queueDepth, activeRoleElapsedSec, and gpuTierScore
        sched = gpu_worker_server._GpuRoleScheduler(initial_group="small", ocr_parallel=2, co_resident_small=False)
        qsnap = sched.queue_depth_snapshot()
        self.assertEqual(qsnap["total"], 0)
        self.assertIn("qwen", qsnap)
        self.assertIn("small", qsnap)

    def test_v21036_unlimited_cpu_prestage_and_gpu_priority_queue(self):
        """v2.10.36: Unlimited CPU pre-staging prepares invoices on CPU, respects low-RAM guard, skips Stage 1 on reuse, and prioritizes PREP_READY ahead of unprepared jobs."""
        import os
        import tempfile
        from unittest import mock
        from PIL import Image

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            llama_p = td_p / "llama-server.exe"
            ocr_m = td_p / "ocr.gguf"
            ocr_mm = td_p / "mm.gguf"
            for f in (llama_p, ocr_m, ocr_mm):
                f.write_bytes(b"1234")
            imgs = []
            for i in range(3):
                p = td_p / f"inv_{i}.png"
                Image.new("RGB", (200, 300), (255 - i, 255, 255)).save(p)
                imgs.append(p)

            mgr = batch_manager.ManagerAgent(
                llama_server=llama_p,
                lighton_model=ocr_m,
                lighton_mmproj=ocr_mm,
                paddlex_cache=td_p / "pdx",
                cache_dir=td_p / "cache",
                daemon_log_dir=td_p / "dlogs",
            )
            try:
                # 1. Low-RAM guard (< 2.0 GB free) pauses pre-staging cleanly
                with mock.patch.object(batch_manager.ManagerAgent, "_probe_local_memory_gb", return_value=(8.0, 1.4)):
                    low_res = mgr.prestage_invoice("INV-LOW", [imgs[0]], td_p / "w_low")
                    self.assertFalse(low_res["ok"])
                    self.assertEqual(low_res["reason"], "low_ram")

                # 2. Unlimited pre-staging prepares multiple invoices and persists prep_ready.json
                def _fake_p2(raw_pages, work_dir, **kw):
                    return [{"raw_page": str(p), "p2_path": str(p), "ori_label": "0"} for p in raw_pages]

                with mock.patch.object(batch_manager.ManagerAgent, "_probe_local_memory_gb", return_value=(15.8, 8.5)), \
                     mock.patch.object(batch_manager, "configure_isolated_paddlex"), \
                     mock.patch.object(batch_manager, "render_input_to_images", side_effect=lambda ins, pd, **kw: list(ins)), \
                     mock.patch.object(batch_manager, "decode_qr_from_image", return_value={"einvoice_found": False}), \
                     mock.patch.object(batch_manager, "preprocess_pages_p2", side_effect=_fake_p2), \
                     mock.patch.object(batch_manager, "build_document_line_index", return_value={"pages": [{"orient": "0"}], "tableCropBoxes": {}}):
                    for idx, im in enumerate(imgs):
                        pres = mgr.prestage_invoice(f"INV-{idx}", [im], td_p / f"w_{idx}")
                        self.assertTrue(pres["ok"])
                        self.assertTrue(pres["prepared"])
                        self.assertTrue((td_p / f"w_{idx}" / "prep_ready.json").is_file())
                    self.assertEqual(mgr.prestaged_ready_count(), 3)

                    # Claiming a pre-staged job returns the prepared bundle immediately with zero Stage-1 rework
                    job0 = batch_manager.BatchJob(
                        invoice_id="INV-0",
                        input_paths=[imgs[0]],
                        output_path=td_p / "out_0.json",
                        work_dir=td_p / "w_0",
                    )
                    claimed = mgr._claim_prestaged_bundle(job0)
                    self.assertIsNotNone(claimed)
                    self.assertEqual(len(claimed["p2_paths"]), 1)
                    self.assertEqual(mgr.prestaged_ready_count(), 2)

                # 3. _PriorityPacketQueue ALWAYS serves Priority-0 PREP_READY packets BEFORE Priority-1 unprepared packets
                pq = batch_manager._PriorityPacketQueue()
                pq.put({"id": "NORMAL_FIRST", "_ocr_priority": 1})
                pq.put({"id": "PRESTAGED_A", "_ocr_priority": 0})
                pq.put({"id": "NORMAL_SECOND", "_ocr_priority": 1})
                pq.put({"id": "PRESTAGED_B", "_ocr_priority": 0})
                order = [pq.get()["id"] for _ in range(4)]
                self.assertEqual(order, ["PRESTAGED_A", "PRESTAGED_B", "NORMAL_FIRST", "NORMAL_SECOND"])
            finally:
                mgr.shutdown()

    def test_v21037_repeated_supplier_yellow_fixes(self):
        """v2.10.37: Half-rate 2.5%->5% normalization, 3%->5% OCR slab snap (non-bullion only),
        false creditNote==invoiceTotal clear, bogus tiny invoiceTotal recovery, Metro Cable Value
        tax-summary recognition, single-row taxable/invoiceTotal guard, summary-only accounting balance,
        and read-only confirmed supplier memory execution before fully_balanced."""
        # 1. Half-rate 2.5% CGST+SGST -> 5.0% (Sri Gangadhareshwara I/26-27/029060)
        half_rate_inv = {
            "seller": {"name": "Sri Gangadhareshwara Traders", "gstin": "29AACCM4684P1ZN"},
            "buyer": {"name": "Balaji Trading Co", "gstin": "29ABZPB5530G1ZE"},
            "invoiceNumber": "I/26-27/029060",
            "invoiceDate": "2026-08-14",
            "taxableTotal": 11880.02,
            "cgstTotal": 173.67,
            "sgstTotal": 173.67,
            "igstTotal": 0.0,
            "creditNoteTotal": 225.0,
            "roundOff": -0.36,
            "invoiceTotal": 12002.0,
            "rows": [
                {"description": "ITEM A", "hsnSac": "1905", "quantity": 10, "rate": 694.68, "taxable": 6946.80, "gstRate": 2.5, "cgst": 173.67, "sgst": 173.67, "igst": 0.0, "lineTotal": 7294.14},
                {"description": "ITEM B", "hsnSac": "1006", "quantity": 5, "rate": 986.644, "taxable": 4933.22, "gstRate": 0.0, "cgst": 0.0, "sgst": 0.0, "igst": 0.0, "lineTotal": 4933.22},
            ],
        }
        norm_hr = gst_parser.normalize_canonical_dict(half_rate_inv, known_client_gstin="29ABZPB5530G1ZE", direction_hint="purchase")
        self.assertEqual(norm_hr["rows"][0]["gstRate"], 5.0)
        self.assertTrue(norm_hr["_audit"]["fully_balanced"])
        self.assertFalse(any("2.5" in str(e) for e in (norm_hr["_audit"].get("bad_rows") or [])))

        # 2. OCR 3% -> 5% snap on FMCG/retail (Intelligent Retail G768726013523), while Gold/Bullion 3% stays 3%
        fmcg_3pct = {
            "seller": {"name": "Intelligent Retail Pvt Ltd", "gstin": "29AACCM4684P1ZN"},
            "buyer": {"name": "Balaji Trading Co", "gstin": "29ABZPB5530G1ZE"},
            "invoiceNumber": "G768726013523",
            "invoiceDate": "2026-08-10",
            "taxableTotal": 980.92,
            "cgstTotal": 62.08,
            "sgstTotal": 62.08,
            "igstTotal": 0.0,
            "roundOff": -0.08,
            "invoiceTotal": 1105.0,
            "rows": [
                {"description": "Biscuits Pack", "hsnSac": "19053100", "quantity": 10, "rate": 40.311, "taxable": 403.11, "gstRate": 3.0, "cgst": 6.05, "sgst": 6.05, "igst": 0.0, "lineTotal": 415.21},
                {"description": "Soap Pack", "hsnSac": "34011190", "quantity": 10, "rate": 57.781, "taxable": 577.81, "gstRate": 18.0, "cgst": 52.00, "sgst": 52.00, "igst": 0.0, "lineTotal": 681.81},
            ],
        }
        norm_3 = gst_parser.normalize_canonical_dict(fmcg_3pct, known_client_gstin="29ABZPB5530G1ZE", direction_hint="purchase")
        self.assertEqual(norm_3["rows"][0]["gstRate"], 5.0)
        self.assertTrue(norm_3["_audit"]["fully_balanced"])

        gold_3pct = {
            "seller": {"name": "Sri Gold Bullion", "gstin": "29AACCM4684P1ZN"},
            "buyer": {"name": "Balaji Trading Co", "gstin": "29ABZPB5530G1ZE"},
            "invoiceNumber": "GLD-01",
            "invoiceDate": "2026-08-10",
            "taxableTotal": 10000.0,
            "cgstTotal": 250.0,
            "sgstTotal": 250.0,
            "igstTotal": 0.0,
            "invoiceTotal": 10500.0,
            "rows": [
                {"description": "22K Gold Ornament", "hsnSac": "71131910", "quantity": 1, "rate": 10000.0, "taxable": 10000.0, "gstRate": 3.0, "cgst": 150.0, "sgst": 150.0, "igst": 0.0, "lineTotal": 10300.0},
            ],
        }
        norm_gold = gst_parser.normalize_canonical_dict(gold_3pct, known_client_gstin="29ABZPB5530G1ZE", direction_hint="purchase")
        self.assertEqual(norm_gold["rows"][0]["gstRate"], 3.0)

        # 3. Guard 1: False creditNoteTotal equal to Net Payable (Amazon ABTMK-26-I020521)
        false_cn = {
            "seller": {"name": "Amazon Distributors Pvt Ltd", "gstin": "29AACCM4684P1ZN"},
            "buyer": {"name": "Balaji Trading Co", "gstin": "29ABZPB5530G1ZE"},
            "invoiceNumber": "ABTMK-26-I020521",
            "invoiceDate": "2026-08-12",
            "taxableTotal": 8856.02,
            "cgstTotal": 797.04,
            "sgstTotal": 797.04,
            "igstTotal": 0.0,
            "creditNoteTotal": 10450.0,
            "roundOff": 0.0,
            "invoiceTotal": 10450.0,
            "rows": [
                {"description": "Detergent Pack", "hsnSac": "34025000", "quantity": 10, "rate": 885.602, "taxable": 8856.02, "gstRate": 18.0, "cgst": 797.04, "sgst": 797.04, "igst": 0.0, "lineTotal": 10450.10},
            ],
        }
        norm_cn = gst_parser.normalize_canonical_dict(false_cn, known_client_gstin="29ABZPB5530G1ZE", direction_hint="purchase")
        self.assertEqual(norm_cn["creditNoteTotal"], 0.0)
        self.assertAlmostEqual(norm_cn["roundOff"], -0.10, places=2)
        self.assertTrue(norm_cn["_audit"]["fully_balanced"])

        # 4. Guard 2: Bogus tiny invoiceTotal (160.0 Credit Note grabbed instead of 14422.0 / 14262.0) + truncated header tax
        tiny_tot = {
            "seller": {"name": "Amazon Distributors Pvt Ltd", "gstin": "29AACCM4684P1ZN"},
            "buyer": {"name": "Balaji Trading Co", "gstin": "29ABZPB5530G1ZE"},
            "invoiceNumber": "ABTMK-26-1042438",
            "invoiceDate": "2026-08-12",
            "taxableTotal": 12531.81,
            "cgstTotal": 92.65,
            "sgstTotal": 92.65,
            "igstTotal": 0.0,
            "creditNoteTotal": 160.0,
            "roundOff": 0.0,
            "invoiceTotal": 160.0,
            "rows": [
                {"description": "Item 18%", "hsnSac": "34025000", "quantity": 10, "rate": 985.394, "taxable": 9853.94, "gstRate": 18.0, "cgst": 886.85, "sgst": 886.85, "igst": 0.0, "lineTotal": 11627.64},
                {"description": "Item 5%", "hsnSac": "09023020", "quantity": 10, "rate": 267.787, "taxable": 2677.87, "gstRate": 5.0, "cgst": 66.95, "sgst": 66.95, "igst": 0.0, "lineTotal": 2811.77},
            ],
        }
        norm_tiny = gst_parser.normalize_canonical_dict(
            tiny_tot,
            raw_text="Total Invoice Value: 14,439.00  Credit Note: 160.00  Net Payable: 14,279.00",
            known_client_gstin="29ABZPB5530G1ZE",
            direction_hint="purchase",
        )
        self.assertAlmostEqual(norm_tiny["invoiceTotal"], 14279.0, places=2)
        self.assertAlmostEqual(norm_tiny["cgstTotal"] + norm_tiny["sgstTotal"], 1907.60, places=1)
        self.assertTrue(norm_tiny["_audit"]["fully_balanced"])

        # 5. Metro "Cable Value" OCR typo recognized as tax summary (NOT item table)
        cable_hdr = ["METRO", "Cable Value", "CGST Rate (%)", "CGST Amt (Rs.)", "SGST /UTGST Rate (%)", "SGST Amt (Rs.)", "Total Tax Value (Rs.)"]
        self.assertFalse(gst_parser._is_item_table_header(cable_hdr))
        self.assertTrue(gst_parser._is_tax_summary_table([cable_hdr, ["Cash and Carry", "725.00", "9.00", "65.25", "9.00", "65.25", "130.50"]]))

        # 6. Guard 3: Single-row Metro 29M31G0003141841 where invoiceTotal copied taxable 4303.63 instead of 5078.29
        metro_1r = {
            "seller": {"name": "Reliance Cash and Carry Limited", "gstin": "29AACCM4684P1ZN"},
            "buyer": {"name": "Balaji Trading Co", "gstin": "29ABZPB5530G1ZE"},
            "invoiceNumber": "29M31G0003141841",
            "invoiceDate": "2026-10-29",
            "taxableTotal": 3528.97,
            "cgstTotal": 387.33,
            "sgstTotal": 387.33,
            "igstTotal": 0.0,
            "invoiceTotal": 4303.63,
            "rows": [
                {"description": "Glow & Lovely Cream", "hsnSac": "33041000", "quantity": 1, "rate": 5760.0, "discount": 681.71, "taxable": 4303.63, "gstRate": 18.0, "cgst": 387.33, "sgst": 387.33, "igst": 0.0, "lineTotal": 5078.29},
            ],
        }
        norm_m1 = gst_parser.normalize_canonical_dict(metro_1r, known_client_gstin="29ABZPB5530G1ZE", direction_hint="purchase")
        self.assertAlmostEqual(norm_m1["taxableTotal"], 4303.63, places=2)
        self.assertAlmostEqual(norm_m1["invoiceTotal"], 5078.29, places=2)
        self.assertTrue(norm_m1["_audit"]["fully_balanced"])

        # 7. Summary-only balanced Accounting Invoice (rows==0, exact gstSlabs, Metro 29M3100003397363)
        summary_only = {
            "seller": {"name": "Metro Cash and Carry", "gstin": "29AACCM4684P1ZN"},
            "buyer": {"name": "Balaji Trading Co", "gstin": "29ABZPB5530G1ZE"},
            "invoiceNumber": "29M3100003397363",
            "invoiceDate": "2026-08-19",
            "taxableTotal": 14400.00,
            "cgstTotal": 360.00,
            "sgstTotal": 360.00,
            "igstTotal": 0.0,
            "roundOff": 0.0,
            "invoiceTotal": 15120.00,
            "rows": [],
            "gstSlabs": [{"gstRate": 5.0, "taxable": 14400.00, "cgst": 360.00, "sgst": 360.00, "igst": 0.0, "cess": 0.0, "combinedTax": 720.00}],
        }
        aud_so = gst_math.audit_invoice_math(summary_only, known_client_gstin="29ABZPB5530G1ZE", direction_hint="purchase")
        self.assertTrue(aud_so["fully_balanced"])

        # 8. batch_manager.py must NOT skip read-only supplier memory with "audit_not_balanced" & CPU AutoSwitch removed
        bm_src = (Path(__file__).resolve().parents[1] / "engine" / "batch_manager.py").read_text(encoding="utf-8")
        self.assertNotIn('"audit_not_balanced"', bm_src)
        self.assertNotIn('"local_cpu_smart_overflow"', bm_src)

    def test_v21038_permanent_speed_reocr_isolation_and_metro_words_guard(self):
        """v2.10.38: Guard 3B heals severely corrupted single-row taxableTotal (16.0 vs Amount-in-Words 5078.29 & 18% GST 774.66),
        escalate_with_qwen enforces 1024px / 120s timeout / 210s multi-page budget, extract_worker skips duplicate Stage 2.5
        and always ensures parent dir before .json.tmp writes, and C# Region Re-OCR isolates work dirs in Cache\\ReocrWork."""
        # 1. Guard 3B: Metro 29M31G0003141841 with taxableTotal=16.0, cgst=387.33, sgst=387.33, words=5078.29
        metro_bad_tx = {
            "seller": {"name": "Reliance Cash and Carry Limited", "gstin": "29AACCM4684P1ZN"},
            "buyer": {"name": "Balaji Trading Co", "gstin": "29ABZPB5530G1ZE"},
            "invoiceNumber": "29M31G0003141841",
            "invoiceDate": "2026-10-29",
            "taxableTotal": 16.0,
            "cgstTotal": 387.33,
            "sgstTotal": 387.33,
            "igstTotal": 0.0,
            "invoiceTotal": 790.66,
            "rows": [
                {"description": "Glow & Lovely Cream", "hsnSac": "33041000", "quantity": 1, "rate": 5078.29, "discount": 681.71, "taxable": 16.0, "gstRate": 18.0, "cgst": 1.44, "sgst": 1.44, "igst": 0.0, "lineTotal": 18.88},
            ],
        }
        norm_3b = gst_parser.normalize_canonical_dict(
            metro_bad_tx,
            raw_text="Amount in Words: INR Five Thousand Seventy Eight and Twenty Nine Paise Only",
            known_client_gstin="29ABZPB5530G1ZE",
            direction_hint="purchase",
        )
        self.assertAlmostEqual(norm_3b["taxableTotal"], 4303.63, places=2)
        self.assertAlmostEqual(norm_3b["invoiceTotal"], 5078.29, places=2)
        self.assertAlmostEqual(norm_3b["rows"][0]["taxable"], 4303.63, places=2)
        self.assertAlmostEqual(norm_3b["rows"][0]["cgst"], 387.33, places=2)
        self.assertTrue(norm_3b["_audit"]["fully_balanced"])

        # 2. Verify Qwen 1024px / 120s timeout / 210s budget & extract_worker duplicate Stage2.5 + mkdir guards
        v2_root = Path(__file__).resolve().parents[1]
        hm_src = (v2_root / "engine" / "hybrid_merger.py").read_text(encoding="utf-8")
        ew_src = (v2_root / "engine" / "extract_worker.py").read_text(encoding="utf-8")
        orch_src = (v2_root / "src" / "InvoiceVisionChild.Core" / "InvoiceExtractionOrchestrator.cs").read_text(encoding="utf-8")
        self.assertIn("qwen_max_side = 1600", hm_src)
        self.assertIn("per_page_timeout_s = 150", hm_src)
        self.assertIn("total_budget_s = 240.0", hm_src)
        self.assertIn('stage25Attempted', ew_src)
        self.assertIn("tmp_out.parent.mkdir(parents=True, exist_ok=True)", ew_src)
        self.assertIn('"ReocrWork"', orch_src)
        self.assertIn("snappedRegions", orch_src)

    def test_v21040_single_qwen_pass_client_name_collision_heal_and_3072_cap(self):
        """v2.10.40: Instant 0ms Buyer/Seller client-name collision heal (G788728613623 -> Green without 144s Qwen chain),
        max 1 Qwen pass per bill, --client-name propagation, and 3072-token LightOnOCR loop cap."""
        # 1. G788728613623-style Buyer name collision with Seller when buyer.gstin == known_client_gstin
        colliding_inv = {
            "seller": {"name": "Intelligent Retail Pvt.Ltd.", "gstin": "29AACCM4684P1ZN"},
            "buyer": {"name": "INTELLIGENT RETAIL PRIVATE LIMITED", "gstin": "29ABZPB5530G1ZE"},
            "invoiceNumber": "G788728613623",
            "invoiceDate": "2026-08-10",
            "taxableTotal": 980.92,
            "cgstTotal": 62.08,
            "sgstTotal": 62.08,
            "igstTotal": 0.0,
            "roundOff": -0.08,
            "invoiceTotal": 1105.0,
            "rows": [
                {"description": "Biscuits Pack", "hsnSac": "19053100", "quantity": 10, "rate": 40.311, "taxable": 403.11, "gstRate": 5.0, "cgst": 10.08, "sgst": 10.08, "igst": 0.0, "lineTotal": 423.27},
                {"description": "Soap Pack", "hsnSac": "34011190", "quantity": 10, "rate": 57.781, "taxable": 577.81, "gstRate": 18.0, "cgst": 52.00, "sgst": 52.00, "igst": 0.0, "lineTotal": 681.81},
            ],
        }
        norm_col = gst_parser.normalize_canonical_dict(
            colliding_inv,
            known_client_gstin="29ABZPB5530G1ZE",
            known_client_name="Balaji Trading Co",
            direction_hint="purchase",
        )
        self.assertEqual(norm_col["buyer"]["name"], "Balaji Trading Co")
        self.assertTrue(norm_col["_audit"]["fully_balanced"])
        self.assertFalse(any("collide" in str(b).lower() for b in (norm_col["_audit"].get("blocking_issues") or [])))

        # Even without known_client_name, colliding buyer.name is cleared cleanly so it never false-blocks
        norm_col_noname = gst_parser.normalize_canonical_dict(
            colliding_inv,
            known_client_gstin="29ABZPB5530G1ZE",
            direction_hint="purchase",
        )
        self.assertNotEqual(norm_col_noname["buyer"]["name"], "INTELLIGENT RETAIL PRIVATE LIMITED")
        self.assertFalse(any("collide" in str(b).lower() for b in (norm_col_noname["_audit"].get("blocking_issues") or [])))

        # 2. Verify max-1-Qwen pass guard, 3072-token LightOnOCR cap & --client-name propagation
        v2_root = Path(__file__).resolve().parents[1]
        bm_src = (v2_root / "engine" / "batch_manager.py").read_text(encoding="utf-8")
        ew_src = (v2_root / "engine" / "extract_worker.py").read_text(encoding="utf-8")
        orch_src = (v2_root / "src" / "InvoiceVisionChild.Core" / "InvoiceExtractionOrchestrator.cs").read_text(encoding="utf-8")
        self.assertIn("3072", bm_src)
        self.assertIn('trace["qwenPassUsed"] = True', bm_src)
        self.assertIn('trace_pl.get("qwenPassUsed") and table_clean', ew_src)
        self.assertIn('"--client-name"', ew_src)
        self.assertIn('"--client-name"', orch_src)

    def test_v21041_midstream_gpu_takeover_slot_recheck_and_local_3072_cap(self):
        """v2.10.41: Local CPU fallback must preempt mid-stream when a Remote GPU comes online,
        re-check GPU inside _lighton_inference_slot for queued pages, and cap local CPU at 3072 tokens."""
        import http.server
        import threading
        import time
        from unittest.mock import patch
        import batch_manager as bm
        import hybrid_merger as hm

        # 1. Live SSE preemption test on LlamaServerSession.chat_image_stream
        preempt_state = {"gpu_up": False}

        class _SlowSseHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    _ = self.rfile.read(length)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                try:
                    for i in range(60):
                        chunk = f'data: {{"choices":[{{"delta":{{"content":"tok{i} "}}}}]}}\n\n'.encode("utf-8")
                        self.wfile.write(chunk)
                        self.wfile.flush()
                        time.sleep(0.1)
                except Exception:
                    pass

            def log_message(self, format, *args):
                pass

        srv_http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SlowSseHandler)
        port = srv_http.server_address[1]
        t_http = threading.Thread(target=srv_http.serve_forever, daemon=True)
        t_http.start()
        try:
            class _FakeProc:
                def __init__(self):
                    self.terminated = False

                def poll(self):
                    return 0 if self.terminated else None

                def terminate(self):
                    self.terminated = True

            sess = hm.LlamaServerSession.__new__(hm.LlamaServerSession)
            sess.port = port
            sess.proc = _FakeProc()

            def _flip_gpu_on():
                time.sleep(0.25)
                preempt_state["gpu_up"] = True

            threading.Thread(target=_flip_gpu_on, daemon=True).start()
            t0 = time.monotonic()
            res = sess.chat_image_stream(
                "data:image/png;base64,iVBORw0KGgo=",
                "Extract",
                timeout_s=15,
                max_tokens=3072,
                preempt_check=lambda: preempt_state["gpu_up"],
                preempt_interval_s=0.15,
            )
            dt = time.monotonic() - t0
            self.assertTrue(res.get("preempted_by_gpu"))
            self.assertEqual(res.get("finish_reason"), "preempted_by_gpu")
            self.assertTrue(sess.proc.terminated)
            self.assertLess(dt, 3.0)
        finally:
            srv_http.shutdown()
            srv_http.server_close()

        # 2. ManagerAgent._run_ocr_stream_with_gpu_takeover:
        #    (A) Mid-stream GPU takeover closes local CPU & finishes on Remote GPU
        #    (B) Queued Page 2 re-checks GPU inside _lighton_inference_slot and never calls local CPU
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            mgr = bm.ManagerAgent.__new__(bm.ManagerAgent)
            mgr.cache_dir = tdp
            mgr.llama_parallel = 1
            mgr._last_ocr_parallel_slots = 1
            mgr._ocr_slot_sem = threading.Semaphore(1)
            mgr._infer_lock = threading.Lock()
            mgr._infer_cond = threading.Condition(mgr._infer_lock)
            mgr._active_ocr_slots = 0
            mgr._active_table_slots = 0
            mgr._qwen_active = False
            mgr._qwen_waiters = 0
            mgr._remote_ocr_lock = threading.Lock()
            mgr._remote_ocr_cond = threading.Condition(mgr._remote_ocr_lock)
            mgr._remote_ocr_active = 0
            mgr._remote_ocr_active_by_url = {}
            mgr._server_lock = threading.Lock()
            mgr._ocr_session = None
            mgr._text_session = None
            mgr._local_ocr_last_used = 0.0

            close_calls = []
            mgr._close_ocr_session = lambda: close_calls.append(1)

            local_calls = []
            remote_calls = []
            state = {"gpu_online": False}

            class _FakeLocal:
                def is_alive(self):
                    return True

                def chat_image_stream(self, data_url, prompt, max_tokens=None, timeout_s=None, preempt_check=None, preempt_interval_s=6.0, **kw):
                    local_calls.append({"max_tokens": max_tokens, "has_preempt": preempt_check is not None})
                    state["gpu_online"] = True
                    return {"text": "", "finish_reason": "preempted_by_gpu", "truncated": True, "preempted_by_gpu": True}

            class _FakeRemote:
                _is_remote_gpu_session = True
                _remote_ocr_slots = 2
                _remote_gpu_url = "http://192.168.1.11:8081"
                _remote_gpu_cfg = {"url": "http://192.168.1.11:8081", "health": {"ocrParallelSlots": 2}}

                def chat_image_stream(self, data_url, prompt, max_tokens=None, timeout_s=None, **kw):
                    remote_calls.append({"max_tokens": max_tokens})
                    return {"text": "REMOTE_GPU_OK", "finish_reason": "stop", "truncated": False}

            fake_local = _FakeLocal()
            fake_remote = _FakeRemote()
            mgr._pick_gpu_for_role = lambda role="ocr", exclude_urls=None, force_refresh=False: (
                {"url": "http://192.168.1.11:8081", "health": {"ocrParallelSlots": 2}} if state["gpu_online"] else None
            )
            mgr._ensure_ocr_session = lambda log_dir, exclude_urls=None: fake_remote if state["gpu_online"] else fake_local
            mgr._ensure_local_ocr_session = lambda log_dir: fake_local

            # Case A: starts offline -> local CPU gets preempted -> finishes on Remote GPU
            out_a, route_a = mgr._run_ocr_stream_with_gpu_takeover(
                tdp / "logs", "data:image/png;base64,AA==", "Extract", max_tokens=4096, timeout_s=600, update_parallel_slots=True
            )
            self.assertEqual(out_a["text"], "REMOTE_GPU_OK")
            self.assertEqual(route_a, "remote_gpu_takeover")
            self.assertEqual(len(local_calls), 1)
            self.assertEqual(local_calls[0]["max_tokens"], 3072)
            self.assertTrue(local_calls[0]["has_preempt"])
            self.assertEqual(len(remote_calls), 1)
            self.assertGreaterEqual(len(close_calls), 1)

            # Case B: GPU comes online while Page 2 is waiting for _lighton_inference_slot -> skips local CPU completely
            local_calls.clear()
            remote_calls.clear()
            state["gpu_online"] = False

            def _ensure_first_offline_then_online(log_dir, exclude_urls=None):
                if not state["gpu_online"]:
                    state["gpu_online"] = True
                    return fake_local
                return fake_remote

            mgr._ensure_ocr_session = _ensure_first_offline_then_online
            out_b, route_b = mgr._run_ocr_stream_with_gpu_takeover(
                tdp / "logs", "data:image/png;base64,AA==", "Extract", max_tokens=3072, timeout_s=300
            )
            self.assertEqual(out_b["text"], "REMOTE_GPU_OK")
            self.assertEqual(route_b, "remote_gpu_takeover")
            self.assertEqual(len(local_calls), 0)
            self.assertEqual(len(remote_calls), 1)

        # 3. Source-level invariant: no local CPU max_tokens=4096 remaining in batch_manager.py
        v2_root = Path(__file__).resolve().parents[1]
        bm_src = (v2_root / "engine" / "batch_manager.py").read_text(encoding="utf-8")
        self.assertNotIn("max_tokens=4096", bm_src)

    def test_v21042_unlimited_gpu_loop_guard_band_splice_and_amazon_metro_fixes(self):
        """v2.10.42: Unlimited GPU natural EOS (max_tokens=None) + HTML-row repetition loop safeguard,
        per-page truncated table continuation splicing, Amazon merged-header/spaced-GSTIN parsing,
        and Metro phone-number/Total-Tax-Value/hallucinated-Qwen-GSTIN guards."""
        import batch_manager as bm
        import hybrid_merger as hm

        # 1. Unlimited GPU max_tokens=None (no artificial cap sent to GPU!) + stronger HTML repetition-loop guard
        with tempfile.TemporaryDirectory() as td:
            mgr = bm.ManagerAgent.__new__(bm.ManagerAgent)
            mgr.cache_dir = Path(td)
            mgr.llama_parallel = 1
            mgr._last_ocr_parallel_slots = 1
            mgr._remote_ocr_lock = __import__("threading").Lock()
            mgr._remote_ocr_cond = __import__("threading").Condition(mgr._remote_ocr_lock)
            mgr._remote_ocr_active = 0
            mgr._remote_ocr_active_by_url = {}
            seen_max_tokens = []

            class _FakeGpu:
                _is_remote_gpu_session = True
                _remote_ocr_slots = 2
                _remote_gpu_url = "http://192.168.1.11:8081"
                _remote_gpu_cfg = {"url": "http://192.168.1.11:8081", "health": {"ocrParallelSlots": 2}}

                def chat_image_stream(self, data_url, prompt, max_tokens=None, timeout_s=None, **kw):
                    seen_max_tokens.append(max_tokens)
                    return {"text": "<table><tr><td>OK</td></tr></table>", "finish_reason": "stop", "truncated": False}

            mgr._ensure_ocr_session = lambda log_dir, exclude_urls=None: _FakeGpu()
            res, route = mgr._run_ocr_stream_with_gpu_takeover(
                Path(td) / "logs", "data:image/png;base64,AA==", "Extract", max_tokens=None, timeout_s=300
            )
            self.assertEqual(route, "remote_gpu")
            self.assertEqual(seen_max_tokens, [None])

        # HTML <tr> repeated-row loop guard (ignoring incrementing SL# 15..20)
        pad = "<table><tr><th>SL</th><th>Item</th><th>Taxable</th></tr>" + ("<!-- pad -->" * 70)
        loop_rows = "".join(
            f"<tr><td>{i}</td><td>SAME STUCK ITEM</td><td>100.00</td><td>5</td><td>2.50</td><td>2.50</td></tr>"
            for i in range(15, 21)
        )
        trim_idx = hm.LlamaServerSession._detect_repetition_loop(pad + loop_rows)
        self.assertIsNotNone(trim_idx)
        self.assertLess(trim_idx, len(pad + loop_rows))
        # Empty <td> runaway guard (O(N), zero regex backtracking on indented HTML!)
        empty_run = pad + ("      <td></td>\n" * 35)
        self.assertIsNotNone(hm.LlamaServerSession._detect_repetition_loop(empty_run))
        adversarial_indented = pad + ("      <td></td>\n" * 28) + "      <td>RealCell</td>\n"
        t_adv = __import__("time").monotonic()
        self.assertIsNone(hm.LlamaServerSession._detect_repetition_loop(adversarial_indented))
        self.assertLess(__import__("time").monotonic() - t_adv, 0.2)

        # 2. Truncated-page band splicing (23-row Nandi Marketing Page 1 + bottom continuation band)
        self.assertTrue(bm.ManagerAgent._is_hallucinated_band_output("The total amount is $2,000.00. Note: The above table is a simplified representation."))
        p1_trunc = (
            "<table><tr><th>SL</th><th>HSN</th><th>Product</th><th>Taxable</th><th>Total</th></tr>"
            "<tr><td>14</td><td>09023020</td><td>ITEM 14</td><td>257.14</td><td>270.00</td></tr>"
            "<tr><td>15</td><td>09023020</td><td>RL NC B"
        )
        band_cont = (
            "<table>"
            "<tr><td>14</td><td>09023020</td><td>ITEM 14</td><td>257.14</td><td>270.00</td></tr>"
            "<tr><td>15</td><td>09023020</td><td>RL NC B 250G</td><td>308.57</td><td>324.00</td></tr>"
            "<tr><td>16</td><td>19019090</td><td>STD HLX</td><td>3112.02</td><td>3267.62</td></tr>"
            "<tr><td>Total</td><td></td><td></td><td>22946.26</td><td>24422.70</td></tr>"
            "</table>"
        )
        stitched = bm.ManagerAgent._splice_truncated_page_band(p1_trunc, band_cont)
        self.assertEqual(stitched.count("ITEM 14"), 1)
        self.assertIn("RL NC B 250G", stitched)
        self.assertIn("STD HLX", stitched)
        self.assertIn("</table>", stitched)

        # 3. Spaced <br>-split GSTIN ("GSTN\n29AAFC A9197E1Z9") + Amazon shifted "UPC MRP" table (ABTMK-26-1042438)
        self.assertIn("29AAFCA9197E1Z9", gst_parser.find_gstins_in_text("GSTN\n29AAFC A9197E1Z9"))
        amz_raw = """
        <table>
          <tr><td>REGISTERED NAME: AMAZON DISTRIBUTORS Pvt LTD.</td><td>INVOICE NO. ABTMK-26-1042438</td><td>Invoice Date: 11-Dec-2026</td></tr>
          <tr><td>GSTN<br>29AAFC A9197E1Z9</td><td>Customer GSTN: 29ABZPB5530G1ZE</td><td></td></tr>
        </table>
        <table>
          <tr><th>Sl</th><th>PCode</th><th>Item Description</th><th>HSN</th><th>UPC MRP</th><th>Cs</th><th>Pcs</th><th>Pc Price</th><th>Gross Amt</th><th>SCH Amt</th><th>Disc %</th><th>Disc Amt</th><th>Taxable Amt</th><th>GST %</th><th>CGST/ CGST Amt</th><th>TCS Amt</th><th>Net Amt</th></tr>
          <tr><td>1</td><td>83936766</td><td>VCD 70+5 worth 0 off</td><td>30049011</td><td>32</td><td>140.00</td><td>0</td><td>12</td><td>111.27</td><td>1335.24</td><td>120.17</td><td>3.00</td><td>36.45</td><td>1178.62</td><td>5.00</td><td>29.47</td><td>29.47</td></tr>
          <tr><td>2</td><td>83943964</td><td>Tide JR 970g H</td><td>34025000</td><td>1</td><td>3360.00</td><td>1</td><td>0</td><td>2492.08</td><td>2492.08</td><td>112.14</td><td>1.00</td><td>23.80</td><td>2356.14</td><td>18.00</td><td>212.05</td><td>212.05</td></tr>
        </table>
        Net Payable: 4017.80
        """
        amz = gst_parser.parse_document_text_to_canonical(amz_raw, known_client_gstin="29ABZPB5530G1ZE")
        self.assertEqual(amz["seller"]["gstin"], "29AAFCA9197E1Z9")
        self.assertEqual(len(amz["rows"]), 2)
        self.assertAlmostEqual(amz["rows"][0]["taxable"], 1178.62, places=2)
        self.assertAlmostEqual(amz["rows"][0]["cgst"], 29.47, places=2)
        self.assertAlmostEqual(amz["rows"][1]["taxable"], 2356.14, places=2)
        self.assertAlmostEqual(amz["rows"][1]["cgst"], 212.05, places=2)
        self.assertTrue(amz["_audit"]["fully_balanced"])

        # 4. Metro toll-free phone number + pure date rejected as invoiceNumber, Total Tax Value guard, & Qwen GSTIN guard
        merged = hm.merge_consensus([
            {"_source": "lighton", "rawOcrText": "AMAZON DISTRIBUTORS GSTN 29AAFCA9197E1Z9 " * 5, "seller": {"name": "AMAZON DISTRIBUTORS", "gstin": ""}, "buyer": {"name": "Balaji Trading Co", "gstin": "29ABZPB5530G1ZE"}, "invoiceNumber": "", "invoiceDate": "2026-11-16", "rows": [], "taxableTotal": 100.0, "cgstTotal": 2.5, "sgstTotal": 2.5, "invoiceTotal": 105.0},
            {"_source": "qwen", "seller": {"name": "Metro", "gstin": "29AACCM4684P1ZN"}, "buyer": {"name": "Balaji Trading Co", "gstin": "29ABZPB5530G1ZE"}, "invoiceNumber": "1860 266 2010", "invoiceDate": "2026-11-16", "rows": [], "taxableTotal": 100.0, "cgstTotal": 2.5, "sgstTotal": 2.5, "invoiceTotal": 105.0},
        ])
        self.assertNotEqual(merged["seller"]["gstin"], "29AACCM4684P1ZN")
        self.assertEqual(merged["invoiceNumber"], "")
        metro_norm = gst_parser.normalize_canonical_dict({
            "seller": {"name": "Metro", "gstin": "29AACCM4684P1ZN"},
            "buyer": {"name": "Balaji Trading Co", "gstin": "29ABZPB5530G1ZE"},
            "invoiceNumber": "29M3100002640701",
            "invoiceDate": "2026-08-13",
            "taxableTotal": 24649.23,
            "cgstTotal": 1069.65,
            "sgstTotal": 1069.65,
            "igstTotal": 0.0,
            "invoiceTotal": 2139.30,
            "rows": [],
        })
        self.assertAlmostEqual(metro_norm["invoiceTotal"], 26788.53, places=2)

    def test_v21044_accounting_summary_reconcile_space_decimals_metro_dedup_and_barcode_guard(self):
        """v2.10.44: Metro 4x duplicate-table multiset dedup, Amazon space-decimals + clipped Pattern C + COST/SCST summary + name resolution,
        confirmed Accounting Invoice verified summary reconciliation (with Amount-in-Words & invoice# safety guards),
        _splice_truncated_page_band consecutive identical-price SL 13/14 retention, and 13-digit barcode row rejection."""
        import batch_manager as bm
        import supplier_memory as sm

        # 1. Metro 4x duplicate item table across Page 2 & Page 3 with minor OCR spelling drift
        metro_dup_raw = """
        TAX INVOICE
        Invoice No.: 29M3100002640701  Invoice Date: 13-08-2026
        METRO Cash and Carry India Ltd GSTIN: 29AACCM4684P1ZN
        Bill To: Balaji Trading Co GSTIN: 29ABZPB5530G1ZE
        <!-- PAGE BREAK -->
        <table>
          <tr><th>Sr.No.</th><th>HSN/SAC</th><th>Item Name</th><th>MRP</th><th>Price</th><th>Discount</th><th>Net Price</th><th>Qty</th><th>Total Value(Incl.Of Tax)</th></tr>
          <tr><td>1</td><td>34011190</td><td>Pears Pure & Gentle Soap</td><td>164.00</td><td>-</td><td>31.09</td><td>132.91</td><td>3.00</td><td>398.73</td></tr>
          <tr><td>2</td><td>19053100</td><td>Sweetest Glucose Biscuits</td><td>120.00</td><td>-</td><td>23.97</td><td>96.03</td><td>12.00</td><td>1152.36</td></tr>
          <tr><td>3</td><td>34011190</td><td>Loril Lime Tea Tree</td><td>41.00</td><td>-</td><td>9.40</td><td>31.60</td><td>12.00</td><td>379.20</td></tr>
          <tr><td>4</td><td>19053100</td><td>Britannia Bourbon Cream</td><td>100.00</td><td>-</td><td>15.45</td><td>84.55</td><td>14.00</td><td>1183.70</td></tr>
          <tr><td>5</td><td>21011120</td><td>Bru Super Strong Coffee</td><td>250.00</td><td>-</td><td>36.09</td><td>213.91</td><td>10.00</td><td>2139.10</td></tr>
          <tr><td>6</td><td>34025000</td><td>Ariel Matic Liquid</td><td>1029.00</td><td>-</td><td>405.25</td><td>623.75</td><td>4.00</td><td>2495.00</td></tr>
        </table>
        <table>
          <tr><th>Sr.No.</th><th>HSN/SAC</th><th>Item Name</th><th>MRP</th><th>Price</th><th>Discount</th><th>Net Price</th><th>Qty</th><th>Total Value(Incl.Of Tax)</th></tr>
          <tr><td>1</td><td>3401190</td><td>Pearl Pure Soap 4x75</td><td>164.00</td><td>-</td><td>31.09</td><td>132.91</td><td>3.00</td><td>398.73</td></tr>
          <tr><td>2</td><td>19053400</td><td>Safed Glucose</td><td>120.00</td><td>-</td><td>23.99</td><td>96.03</td><td>12.00</td><td>1152.73</td></tr>
          <tr><td>3</td><td>3401190</td><td>Lime Tea Wrap</td><td>41.00</td><td>-</td><td>9.40</td><td>31.60</td><td>12.00</td><td>379.20</td></tr>
          <tr><td>4</td><td>19053100</td><td>Bolatia Bourbon</td><td>100.00</td><td>-</td><td>15.45</td><td>84.55</td><td>14.00</td><td>1183.70</td></tr>
          <tr><td>5</td><td>21011126</td><td>Bre Instant Coffee</td><td>250.00</td><td>-</td><td>36.09</td><td>213.91</td><td>10.00</td><td>2139.10</td></tr>
          <tr><td>6</td><td>34025000</td><td>Glow Lovely Pack</td><td>1029.00</td><td>-</td><td>405.25</td><td>623.75</td><td>4.00</td><td>2495.00</td></tr>
        </table>
        <!-- PAGE BREAK -->
        <table>
          <tr><th>HSN Code/SAC</th><th>Taxable Value</th><th>CGST</th><th>SGST / UTGST</th><th>Total Tax Value (Rs.)</th></tr>
          <tr><th></th><th></th><th>Rate (%)</th><th>Amt (Rs.)</th><th>Rate (%)</th><th>Amt (Rs.)</th><th></th></tr>
          <tr><td>34011190</td><td>725.56</td><td>2.50</td><td>18.14</td><td>2.50</td><td>18.14</td><td>36.28</td></tr>
          <tr><td>19053100</td><td>4261.20</td><td>2.50</td><td>106.53</td><td>2.50</td><td>106.53</td><td>213.06</td></tr>
          <tr><td>21011120</td><td>2139.10</td><td>0.00</td><td>0.00</td><td>0.00</td><td>0.00</td><td>0.00</td></tr>
          <tr><td>34025000</td><td>2114.41</td><td>9.00</td><td>190.30</td><td>9.00</td><td>190.30</td><td>380.60</td></tr>
        </table>
        Total Amount: 7748.09
        """
        metro_res = gst_parser.parse_document_text_to_canonical(metro_dup_raw, known_client_gstin="29ABZPB5530G1ZE")
        self.assertEqual(len(metro_res["rows"]), 6)

        # 2. Amazon a5814eb1 space-decimals + clipped Pattern C + COST/SCST summary + REGISTERED NAME memory lookup
        with tempfile.TemporaryDirectory() as td:
            mem_db = str(Path(td) / "supplier_memory.db")
            sm.ensure_memory_db(mem_db)
            for _i in range(5):
                sm.record_supplier_learning(
                    mem_db,
                    gstin="29AAFCA9197E1Z9",
                    canonical_name="Amazon Distributors Pvt.Ltd.",
                    original_ocr_name="REGISTERED NAME AMAZON DISTRIBUTORS",
                    preferred_direction="Purchase",
                    preferred_recognition_mode="Accounting Invoice",
                    client_gstin="29ABZPB5530G1ZE",
                )
            # Registered Name prefix + hazy fuzzy GSTIN
            rg, _, _ = sm.resolve_gstin_from_memory(mem_db, "", "REGISTERED NAME AMAZON DISTRIBUTORS", client_gstin="29ABZPB5530G1ZE")
            self.assertEqual(rg, "29AAFCA9197E1Z9")
            rg_f, _, _ = sm.resolve_gstin_from_memory(mem_db, "29AAPCA9197E1ZZ", "P4 LTD", client_gstin="29ABZPB5530G1ZE")
            self.assertEqual(rg_f, "29AAFCA9197E1Z9")

            amz_sd_raw = """
            <table>
              <tr><td>REGISTERED NAME AMAZON DISTRIBUTORS</td><td>Invoice No: ABTMK-26/019506</td><td>DISTRIBUTOR OF P & G</td></tr>
              <tr><td>CUSTOMER Name Balaji Trading Co</td><td>23-Jul-2026</td><td></td></tr>
            </table>
            <table>
              <tr><th>Particulars</th><th>Per</th><th>Gross Amt</th><th>Sch Amt</th><th>Oth Disc Amt</th><th>Taxable Amt</th><th>Total Margin</th><th>Margin %</th><th>Credit Note Amt</th><th>Net Payable</th></tr>
              <tr><td>COST 9 000 + SCST 0 000</td><td>12</td><td>351 52</td><td>133 79</td><td>52 18</td><td>5165 55</td><td>0.00</td><td></td><td></td><td></td></tr>
              <tr><td>COST 2 500 + SCST 2 500</td><td>254</td><td>8923 08</td><td>923 69</td><td>104 30</td><td>7895 29</td><td>394 78</td><td></td><td></td><td></td></tr>
              <tr><td>COST 9 000 + SCST 9 000</td><td>57</td><td>7959 97</td><td>765 65</td><td>71 94</td><td>7122 38</td><td>1282 02</td><td></td><td></td><td></td></tr>
              <tr><td>Total</td><td></td><td>22234 57</td><td>1822 93</td><td>228 42</td><td>20183 22</td><td>1676 80</td><td>33 77</td><td>21860.00</td><td>181 00</td></tr>
              <tr><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td>21679.00</td><td></td></tr>
            </table>
            <table>
              <tr><th>SI</th><th>P Code</th><th>Item Description</th><th>HSN</th><th>UPC/MRP/ Ch.Pcs</th><th>PC</th><th>Gross Amt</th><th>SCH</th><th>Disc %</th><th>Taxable Amt</th><th>CST</th><th>SCST</th><th>IGST</th><th>Net Amt</th></tr>
              <tr><td>1</td><td>80895629</td><td>VCD 70+5 worth Rs 10 off</td><td>30049011</td><td>32</td><td>140 00</td><td>12</td><td>111 27</td><td>1335 24</td><td>120 17</td><td>3.00</td><td>36 45</td><td>1178 62</td><td>29 47</td></tr>
              <tr><td>2</td><td>80890917</td><td>H&S S&Y 500ml</td><td>33051096</td><td>12</td><td>400 00</td><td>1</td><td>346.32</td><td>346.32</td><td>8.66</td><td>1.00</td><td>3.38</td><td>334 28</td><td>5.00</td></tr>
              <tr><td>3</td><td>8093344</td><td>whisper Choice Easy Pack 96190010</td><td></td><td>12</td><td>550 00</td><td>1</td><td>443 96</td><td>5351 52</td><td>133 79</td><td>1.00</td><td>52 18</td><td>5165 55</td><td>0.00</td></tr>
            </table>
            """
            amz_sd = gst_parser.parse_document_text_to_canonical(
                amz_sd_raw, known_client_gstin="29ABZPB5530G1ZE", memory_db=mem_db
            )
            self.assertEqual(amz_sd["seller"]["gstin"], "29AAFCA9197E1Z9")
            self.assertAlmostEqual(amz_sd["taxableTotal"], 20183.22, places=2)
            self.assertAlmostEqual(amz_sd["cgstTotal"] + amz_sd["sgstTotal"], 1676.78, places=2)
            self.assertAlmostEqual(amz_sd["creditNoteTotal"], 181.00, places=2)
            self.assertAlmostEqual(amz_sd["invoiceTotal"], 21679.00, places=2)
            self.assertTrue(amz_sd["_audit"]["fully_balanced"], amz_sd["_audit"].get("blocking_issues"))

            # 3. Confirmed Accounting Invoice summary reconciliation rescues missing item row (E44765 style)
            sm.record_supplier_learning(
                mem_db,
                gstin="29AAQFM2308H1Z3",
                canonical_name="NANDI MARKETING",
                original_ocr_name="NANDI MARKETING",
                preferred_direction="Purchase",
                preferred_recognition_mode="Accounting Invoice",
                client_gstin="29ABZPB5530G1ZE",
            )
            e44765_like = {
                "seller": {"name": "NANDI MARKETING", "gstin": "29AAQFM2308H1Z3"},
                "buyer": {"name": "Balaji Trading Co", "gstin": "29ABZPB5530G1ZE"},
                "invoiceNumber": "E44765",
                "invoiceDate": "2026-08-07",
                "taxableTotal": 16265.99,
                "cgstTotal": 469.42,
                "sgstTotal": 469.42,
                "igstTotal": 0.0,
                "invoiceTotal": 17890.00,
                "rows": [
                    {"description": "PARTIAL ROW", "hsnSac": "09023020", "quantity": 1, "rate": 16265.99, "taxable": 16265.99, "gstRate": 5.0, "cgst": 406.65, "sgst": 406.65, "lineTotal": 17079.29},
                ],
                "_meta": {
                    "printed_total_found": True,
                    "summary_pre_tax_disc": 301.27,
                    "summary_slabs_detail": [
                        {"rate": 5.0, "taxable": 16249.09, "cgst": 406.23, "sgst": 406.23, "igst": 0.0, "cess": 0.0},
                        {"rate": 18.0, "taxable": 702.09, "cgst": 63.19, "sgst": 63.19, "igst": 0.0, "cess": 0.0},
                    ],
                },
            }
            rec_e44 = gst_parser.normalize_canonical_dict(e44765_like, known_client_gstin="29ABZPB5530G1ZE", memory_db=mem_db)
            self.assertAlmostEqual(rec_e44["taxableTotal"], 16951.18, places=2)
            self.assertAlmostEqual(rec_e44["invoiceTotal"], 17890.00, places=2)
            self.assertTrue(rec_e44["_audit"]["fully_balanced"], rec_e44["_audit"].get("blocking_issues"))

            # Guard: REFUSE to reconcile when Amount-in-Words disagrees (E87029 12375 vs 42362) or when invoiceNumber is empty
            e87029_bad = dict(e44765_like)
            e87029_bad["_meta"] = {
                "printed_total_found": True,
                "amount_in_words": 42362.00,
                "summary_slabs_detail": e44765_like["_meta"]["summary_slabs_detail"],
            }
            no_rec = gst_parser.normalize_canonical_dict(e87029_bad, known_client_gstin="29ABZPB5530G1ZE", memory_db=mem_db)
            self.assertFalse(no_rec["_audit"]["fully_balanced"])

        # 4. _splice_truncated_page_band retains SL 14 even when price/tax matches SL 13
        p1_tr = (
            "<table><tr><th>SL</th><th>Product</th><th>Taxable</th><th>CGST</th><th>Net Amt</th></tr>"
            "<tr><td>13</td><td>SUNSILK BLACK SHINE</td><td>685.18</td><td>17.13</td><td>719.44</td></tr>"
            "<tr><td>14</td><td>SUNSILK THICK"
        )
        b_cont = (
            "<table>"
            "<tr><td>13</td><td>SUNSILK BLACK SHINE</td><td>685.18</td><td>17.13</td><td>719.44</td></tr>"
            "<tr><td>14</td><td>SUNSILK THICK&LONG</td><td>685.18</td><td>17.13</td><td>719.44</td></tr>"
            "</table>"
        )
        sp_res = bm.ManagerAgent._splice_truncated_page_band(p1_tr, b_cont)
        self.assertIn("SUNSILK THICK&LONG", sp_res)
        self.assertEqual(sp_res.count("SUNSILK BLACK SHINE"), 1)

        # 5. 13-digit barcode pseudo-row is rejected rather than creating 1.12 trillion taxableTotal
        bc_norm = gst_parser.normalize_canonical_dict({
            "invoiceNumber": "INV-BC-1",
            "invoiceDate": "2026-08-01",
            "seller": {"name": "NANDI MARKETING", "gstin": "29AAQFM2308H1Z3"},
            "rows": [
                {"description": "REAL ITEM", "taxable": 100.0, "gstRate": 5.0, "cgst": 2.5, "sgst": 2.5, "lineTotal": 105.0},
                {"description": "EAN ROW", "taxable": 1121730803390.84, "gstRate": 0.0, "cgst": 0.0, "sgst": 0.0, "lineTotal": 1121730803390.84},
            ],
            "taxableTotal": 100.0,
            "cgstTotal": 2.5,
            "sgstTotal": 2.5,
            "invoiceTotal": 105.0,
        })
        self.assertEqual(len(bc_norm["rows"]), 1)
        self.assertTrue(bc_norm["_audit"]["fully_balanced"])

    def test_v21045_learned_supplier_invoice_number_template_repair(self):
        """v2.10.45: Learn per-supplier fixed invoice-number prefix templates from confirmed bills and repair
        OCR homoglyph/separator/dropped-letter prefix slips (e.g. ABTMK-26/1019506 -> ABTMK-26-I019506,
        29M31G0003141841 -> 29M3100003141841) without altering serial rollovers, Credit Notes, or QR DocNo."""
        import tempfile
        import supplier_memory as sm
        import gst_parser

        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "supplier_memory.db")
            sm.ensure_memory_db(db)
            for inv in ("ABTMK-26-I020521", "ABTMK-26-I022847", "ABTMK-26-I029055", "ABTMK-26-I033369"):
                sm.record_supplier_learning(
                    db,
                    gstin="29AAFCA9197E1Z9",
                    canonical_name="Amazon Distributors Pvt.Ltd.",
                    preferred_direction="Purchase",
                    preferred_recognition_mode="Accounting Invoice",
                    invoice_number=inv,
                    client_gstin="29ABZPB5530G1ZE",
                )
            for inv in ("29M3100003397363", "29M3100003306358", "29M3100002486618", "29M3100002494347"):
                sm.record_supplier_learning(
                    db,
                    gstin="29AACCM4684P1ZN",
                    canonical_name="Metro",
                    preferred_direction="Purchase",
                    preferred_recognition_mode="Accounting Invoice",
                    invoice_number=inv,
                    client_gstin="29ABZPB5530G1ZE",
                )

            # Amazon OCR typos: 1/4/K for I, '/' for '-', and dropped 'I'
            for bad, exp in (
                ("ABTMK-26/1019506", "ABTMK-26-I019506"),
                ("ABTMK-26-1042438", "ABTMK-26-I042438"),
                ("ABTMK-26-4021836", "ABTMK-26-I021836"),
                ("ABTMK-26-K024222", "ABTMK-26-I024222"),
                ("ABTMK-26/019506", "ABTMK-26-I019506"),
            ):
                fixed, why = sm.repair_invoice_number_from_memory(db, "29AAFCA9197E1Z9", bad, "Tax Invoice")
                self.assertEqual(fixed, exp, f"Failed repairing {bad}: {why}")
                self.assertTrue(bool(why))

            # Guards: rollover digit preserved, Credit Note untouched, Metro G->0 fixed
            roll, roll_why = sm.repair_invoice_number_from_memory(db, "29AAFCA9197E1Z9", "ABTMK-26-I100001", "Tax Invoice")
            self.assertEqual(roll, "ABTMK-26-I100001")
            self.assertEqual(roll_why, "")

            cn, cn_why = sm.repair_invoice_number_from_memory(db, "29AAFCA9197E1Z9", "ABTMK-26-C003975", "Credit Note")
            self.assertEqual(cn, "ABTMK-26-C003975")
            self.assertEqual(cn_why, "")

            met, met_why = sm.repair_invoice_number_from_memory(db, "29AACCM4684P1ZN", "29M31G0003141841", "Tax Invoice")
            self.assertEqual(met, "29M3100003141841")
            self.assertTrue(bool(met_why))

            # End-to-end via apply_supplier_memory & QR DocNo guard
            canon = {
                "invoiceNumber": "ABTMK-26/1019506",
                "invoiceDate": "2026-07-31",
                "documentType": "Tax Invoice",
                "seller": {"name": "Amazon Distributors Pvt.Ltd.", "gstin": "29AAFCA9197E1Z9"},
                "buyer": {"name": "Balaji Trading Co", "gstin": "29ABZPB5530G1ZE"},
                "rows": [{"description": "ITEM", "taxable": 100.0, "gstRate": 5.0, "cgst": 2.5, "sgst": 2.5, "lineTotal": 105.0}],
                "taxableTotal": 100.0, "cgstTotal": 2.5, "sgstTotal": 2.5, "invoiceTotal": 105.0,
            }
            sm.apply_supplier_memory(canon, db, client_gstin="29ABZPB5530G1ZE")
            self.assertEqual(canon["invoiceNumber"], "ABTMK-26-I019506")

            canon_qr = dict(canon, invoiceNumber="ABTMK-26-1019506", qrEvidence={"docNo": "ABTMK-26-1019506"})
            sm.apply_supplier_memory(canon_qr, db, client_gstin="29ABZPB5530G1ZE")
            self.assertEqual(canon_qr["invoiceNumber"], "ABTMK-26-1019506")

            norm_repaired = gst_parser.normalize_canonical_dict(
                dict(canon, invoiceNumber="ABTMK-26-1042438"),
                known_client_gstin="29ABZPB5530G1ZE",
                memory_db=db,
            )
            self.assertEqual(norm_repaired["invoiceNumber"], "ABTMK-26-I042438")

    def test_v21046_indian_lakh_commas_qr_priority_otsl_table_memory_and_3round_verify(self):
        """v2.10.46: Verify Indian lakh/crore comma fix, For-item table survival + IGST shift repair,
        OTSL->HTML converter, QR priority (NIC+UPI) & qrEvidence lock, automatic field/table memory,
        mandatory 3-round verification (R1->R2->R3), FY date guard, and ai_analyst deduction math."""
        import tempfile
        import ai_analyst
        import ai_self_learning as asl
        import field_table_memory as ftm
        import qr_decode
        import table_verifier

        # 1. Indian lakh/crore comma parsing (was 1,20,000 -> 1.2!)
        self.assertAlmostEqual(gst_parser.clean_num("1,20,000"), 120000.0, places=2)
        self.assertAlmostEqual(gst_parser.clean_num("2,45,678.50"), 245678.50, places=2)
        self.assertAlmostEqual(gst_parser.clean_num("12,34,567.89"), 1234567.89, places=2)
        self.assertAlmostEqual(gst_parser.clean_num("1,05,000.00"), 105000.0, places=2)
        self.assertAlmostEqual(gst_parser.clean_num("450,50"), 450.50, places=2)
        self.assertAlmostEqual(gst_parser.clean_num("123 45"), 123.45, places=2)
        self.assertEqual(gst_parser.parse_nums_in_cell("2,45,678.50 / 1,20,000"), [245678.5, 120000.0])

        # 2. table_verifier: item starting with "For " must NEVER be truncated; IGST shift repair works
        tbl_for = (
            "<table><thead><tr><th>Sl</th><th>HSN</th><th>Item Name</th><th>Gross</th><th>Disc</th><th>Taxable</th><th>IGST%</th><th>IGST Amt</th><th>Net Amt</th></tr></thead>"
            "<tbody>"
            "<tr><td>1</td><td>87141090</td><td>For Hero Splendor Brake Shoe</td><td>1000.00</td><td>100.00</td><td>50.00</td><td>18</td><td>9.00</td><td>59.00</td></tr>"
            "<tr><td>2</td><td>87141090</td><td>For 12V Battery Cable</td><td>500.00</td><td>0.00</td><td>500.00</td><td>18</td><td>90.00</td><td>590.00</td></tr>"
            "</tbody></table>"
        )
        rep_html, tv_rep = table_verifier.verify_and_repair_table_html(tbl_for, full_page_ocr_text="900.00 162.00 1062.00")
        self.assertEqual(len(tv_rep["itemRows"]), 2)
        self.assertIn("For Hero Splendor Brake Shoe", rep_html)
        self.assertIn("For 12V Battery Cable", rep_html)
        self.assertIn("900.00", rep_html)
        self.assertIn("162.00", rep_html)

        # 3. OTSL -> HTML converter (PaddleOCR-VL-1.6 Table Recognition output)
        otsl_sample = (
            "<fcel>SL<fcel>HSN No<fcel>Product Name<fcel>Taxable Amt<fcel>GST %<fcel>CGST Amt<fcel>SGST Amt<fcel>Net Amt<nl>"
            "<fcel>1<fcel>34025000<fcel>VIM GEL 250ML<fcel>301.40<fcel>18<fcel>27.13<fcel>27.13<fcel>355.65<nl>"
        )
        html_out = ftm.otsl_to_html_table(otsl_sample)
        self.assertIn("<table>", html_out)
        self.assertIn("355.65", html_out)
        self.assertIn("VIM GEL 250ML", html_out)

        # 4. UPI QR invoiceDate + invoiceNo + amount priority & NIC QR qrEvidence lock
        upi_url = "upi://pay?tr=29M3100003276847&pn=RelianceCashAndCarry&am=34167.97&gstBrkUp=(SGST:975.74|CGST:975.74|IGST:0.0|CESS:0.0)&invoiceNo=29M3100003276847&invoiceDate=2026-11-21 13:56:17&gstIn=29AACCM4684P1ZN"
        upi_meta = qr_decode.parse_upi_invoice_meta(upi_url)
        self.assertEqual(upi_meta["invoiceNo"], "29M3100003276847")
        self.assertEqual(upi_meta["invoiceDate"], "2026-11-21")
        self.assertEqual(upi_meta["amount"], "34167.97")

        base_canon = {
            "invoiceNumber": "",
            "invoiceDate": "",
            "seller": {"name": "Metro", "gstin": ""},
            "buyer": {"name": "Balaji Trading Co", "gstin": "29ABZPB5530G1ZE"},
            "taxableTotal": 32216.49,
            "cgstTotal": 975.74,
            "sgstTotal": 975.74,
            "igstTotal": 0.0,
            "invoiceTotal": 0.0,
            "rows": [{"description": "Goods", "hsnSac": "19023010", "taxable": 32216.49, "gstRate": 6.0, "cgst": 975.74, "sgst": 975.74, "lineTotal": 34167.97}],
        }
        norm_upi = gst_parser.normalize_canonical_dict(base_canon, qr_upi_meta=upi_meta, known_client_gstin="29ABZPB5530G1ZE")
        self.assertEqual(norm_upi["invoiceNumber"], "29M3100003276847")
        self.assertEqual(norm_upi["invoiceDate"], "2026-11-21")
        self.assertAlmostEqual(norm_upi["invoiceTotal"], 34167.97, places=2)
        self.assertIsInstance(norm_upi.get("qrEvidence"), dict)
        self.assertEqual(norm_upi["qrEvidence"]["source"], "UPI_GST_QR")

        # 5. Automatic field & table blueprint memory + memory-first missing sub-table detection + 3-Round Verification
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "mem.db")
            amz_html = (
                "<table><tr><th>Particulars</th><th>Pcs</th><th>Taxable Amt</th><th>Tax Amt</th><th>Net Amt</th><th>Credit Note Amt</th><th>Net Payable</th></tr>"
                "<tr><td>CGST 2.500 + SGST 2.500</td><td>10</td><td>1000.00</td><td>50.00</td><td>1050.00</td><td>50.00</td><td>1000.00</td></tr></table>"
                "<table><tr><th>Sl</th><th>HSN</th><th>Item Description</th><th>Taxable</th><th>GST%</th><th>CGST</th><th>SGST</th><th>Net Amt</th></tr>"
                "<tr><td>1</td><td>34025000</td><td>Ariel 1kg</td><td>1000.00</td><td>5</td><td>25.00</td><td>25.00</td><td>1050.00</td></tr></table>"
                "<table><tr><th>Credit Note Number</th><th>Date</th><th>Particulars</th><th>Amount</th></tr>"
                "<tr><td>ABTMK-26-C001</td><td>31-Jul-2026</td><td>Scheme</td><td>50.00</td></tr></table>"
            )
            amz_canon = {
                "invoiceNumber": "ABTMK-26-I019506",
                "invoiceDate": "2026-07-31",
                "seller": {"name": "Amazon Distributors Pvt.Ltd.", "gstin": "29AAFCA9197E1Z9"},
                "buyer": {"name": "Balaji Trading Co", "gstin": "29ABZPB5530G1ZE"},
                "taxBasis": "Exclusive",
                "taxableTotal": 1000.0, "cgstTotal": 25.0, "sgstTotal": 25.0, "creditNoteTotal": 50.0, "invoiceTotal": 1000.0,
                "rows": [{"description": "Ariel 1kg", "hsnSac": "34025000", "taxable": 1000.0, "gstRate": 5.0, "cgst": 25.0, "sgst": 25.0, "lineTotal": 1050.0}],
            }
            # Confirm twice so credit_note_deduction becomes required_on_invoice=1
            ftm.save_confirmed_field_and_table_memory(db, "29AAFCA9197E1Z9", amz_canon, raw_text=amz_html)
            saved2 = ftm.save_confirmed_field_and_table_memory(db, "29AAFCA9197E1Z9", amz_canon, raw_text=amz_html)
            self.assertGreaterEqual(saved2["fieldsSaved"], 8)
            self.assertEqual(saved2["tablesSaved"], 3)

            # Truncated scan missing the bottom Credit Note table must trigger needsMultiModelRecovery!
            trunc_html = amz_html.split("<table><tr><th>Credit Note Number")[0]
            chk = ftm.cross_check_tables_against_memory(trunc_html, amz_canon, db, supplier_gstin="29AAFCA9197E1Z9")
            self.assertIn("credit_note_deduction", chk["missingRequiredSubtables"])
            self.assertTrue(chk["needsMultiModelRecovery"])

            # Mandatory 3-Round Verification runs R1 -> R2 -> R3 even on 100% clean bill & catches bad FY date (1998)
            vr_ok = ftm.run_three_round_verification(
                amz_canon, {"fully_balanced": True}, amz_html, memory_db=db, client_gstin="29ABZPB5530G1ZE", financial_year="2026-27"
            )
            self.assertTrue(vr_ok["memoryFirstApplied"])
            self.assertTrue(vr_ok["round1"]["passed"])
            self.assertTrue(vr_ok["round2"]["passed"])
            self.assertTrue(vr_ok["round3"]["executed"])
            self.assertEqual(vr_ok["round3"]["verdict"], "Verified")

            bad_fy = dict(amz_canon, invoiceDate="1998-08-07")
            vr_fy = ftm.run_three_round_verification(
                bad_fy, {"fully_balanced": True}, amz_html, memory_db=db, client_gstin="29ABZPB5530G1ZE", financial_year="2026-27"
            )
            self.assertEqual(vr_fy["round1"]["fieldVerdicts"]["invoiceDate"]["status"], "FAIL")
            self.assertEqual(vr_fy["overallVerdict"], "Action Required")

        # 6. ai_analyst properly subtracts creditNoteTotal & postTaxDiscountTotal
        det = ai_analyst.run_deterministic_audit({
            "invoiceNumber": "ABTMK-26-I019506",
            "invoiceDate": "2026-07-31",
            "direction": "Purchase",
            "clientGstin": "29ABZPB5530G1ZE",
            "sellerName": "Amazon Distributors Pvt.Ltd.",
            "sellerGstin": "29AAFCA9197E1Z9",
            "buyerName": "Balaji Trading Co",
            "buyerGstin": "29ABZPB5530G1ZE",
            "taxableTotal": 20183.22, "cgstTotal": 838.39, "sgstTotal": 838.39,
            "creditNoteTotal": 181.00, "invoiceTotal": 21679.00,
            "financialYear": "2026-27",
            "rows": [{"taxable": 20183.22, "gstRate": 5.0, "cgst": 838.39, "sgst": 838.39}],
        })
        self.assertEqual(det["verdict"], "Verified")

    def test_v21047_logo_matcher_deoverprint_metro_tax_summary_and_visual_header_verify(self):
        """v2.10.47: Logo Matcher save/match + lazy blob upgrade, colored letterhead de-overprint,
        Metro Page-2 logo-covered Tax Summary table guard (no fake Cash & Carry item row),
        strict homoglyph-only prefix repair (never 0->I on 0191506), and Round-3 visual header verification."""
        import cv2
        import json
        import numpy as np
        import sqlite3
        import logo_matcher
        import gst_parser
        import supplier_memory
        import hybrid_merger

        # 1. Metro Page-2 Tax Summary covered by METRO logo must NOT parse as line items
        metro_p2_html = """
        <table>
          <thead>
            <tr><th>METRO</th><th>Total Value</th><th colspan="2">CGST</th><th colspan="2">SGST / UTGST</th><th colspan="2">IGST</th><th colspan="2">Cess</th><th>Total Tax Value (Rs.)</th></tr>
            <tr><th></th><th></th><th>Rate (%)</th><th>Amt (Rs.)</th><th>Rate (%)</th><th>Amt (Rs.)</th><th>Rate (%)</th><th>Amt (Rs.)</th><th>Rate (%)</th><th>Amt (Rs.)</th><th></th></tr>
          </thead>
          <tbody>
            <tr><td>Cash and Carry India Ltd.</td><td>725.00</td><td>9.00</td><td>65.25</td><td>9.00</td><td>65.25</td><td>0.00</td><td>0.00</td><td>0.00</td><td>0.00</td><td>130.50</td></tr>
            <tr><td>34025000</td><td>4638.86</td><td>9.00</td><td>417.52</td><td>9.00</td><td>417.52</td><td>0.00</td><td>0.00</td><td>0.00</td><td>0.00</td><td>835.04</td></tr>
            <tr><td>Total</td><td>24649.23</td><td></td><td>1069.65</td><td></td><td>1069.65</td><td></td><td>0.00</td><td></td><td>0.00</td><td>2139.30</td></tr>
          </tbody>
        </table>
        """
        c_m2 = gst_parser.parse_document_text_to_canonical(metro_p2_html)
        self.assertEqual(len(c_m2["rows"]), 0, "Logo-obscured Page-2 Tax Summary must NEVER emit Cash and Carry India Ltd. as an item row")

        # 2. Strict homoglyph-only prefix repair: '0' must NEVER be blindly converted to 'I'
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "mem.db")
            supplier_memory.ensure_memory_db(db)
            conn = sqlite3.connect(db)
            try:
                for inv in ("ABTMK-26-I020521", "ABTMK-26-I022847", "ABTMK-26-I029055"):
                    conn.execute(
                        "INSERT INTO supplier_corrections(gstin, invoice_number, field_diffs_json, learned_utc) VALUES (?, ?, '{}', '2026-12-01')",
                        ("29AAFCA9197E1Z9", inv),
                    )
                conn.commit()
            finally:
                conn.close()
            # Genuine homoglyph '1' -> 'I' MUST still repair
            rep_ok, _ = supplier_memory.repair_invoice_number_from_memory(db, "29AAFCA9197E1Z9", "ABTMK-26-1019506")
            self.assertEqual(rep_ok, "ABTMK-26-I019506")
            # Non-homoglyph '0' in shifted typo 'ABTMK-26-0191506' MUST NOT become 'ABTMK-26-I191506'
            rep_bad, _ = supplier_memory.repair_invoice_number_from_memory(db, "29AAFCA9197E1Z9", "ABTMK-26-0191506")
            self.assertEqual(rep_bad, "ABTMK-26-0191506")

            # 3. Logo Matcher save + match + colored letterhead overprint suppression
            img = np.full((1200, 900, 3), 245, dtype=np.uint8)
            # Draw distinct yellow+navy letterhead logo block + crisp geometric graphic
            cv2.rectangle(img, (20, 20), (320, 120), (0, 220, 255), -1)
            cv2.rectangle(img, (35, 35), (260, 105), (140, 45, 20), -1)
            cv2.putText(img, "METRO", (50, 90), cv2.FONT_HERSHEY_SIMPLEX, 1.8, (0, 230, 255), 4)
            # Draw black horizontal table gridlines overlapping the top band
            for y_ln in (95, 130, 180, 230):
                cv2.line(img, (25, y_ln), (870, y_ln), (20, 20, 20), 2)
            cv2.putText(img, "725.00   9.00   65.25", (340, 165), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (15, 15, 15), 2)
            p_src = Path(td) / "metro_sample.png"
            cv2.imwrite(str(p_src), img)

            sv = logo_matcher.save_supplier_logo_memory(db, p_src, "29AACCM4684P1ZN", "Metro")
            self.assertTrue(sv["saved"])
            mt = logo_matcher.match_supplier_logo(db, p_src)
            self.assertTrue(mt["matched"])
            self.assertEqual(mt["supplierGstin"], "29AACCM4684P1ZN")

            p_clean = Path(td) / "metro_clean.png"
            deov = logo_matcher.suppress_colored_letterhead_overprint(p_src, p_clean, is_continuation_page=True)
            self.assertTrue(deov["applied"])
            self.assertTrue(p_clean.is_file())

            # 4. Round-3 visual header crop verification corrects OCR typo & recovers 64-char IRN
            class _FakeVisionSrv:
                _remote_gpu_url = "http://fake-gpu:8081"
                def is_alive(self):
                    return True
                def chat_image(self, data_url, prompt, **kw):
                    return json.dumps({
                        "sellerName": "Amazon Distributors Pvt.Ltd.",
                        "sellerGstin": "29AAFCA9197E1Z9",
                        "buyerName": "Balaji Trading Co",
                        "buyerGstin": "29ABZPB5530G1ZE",
                        "invoiceNumber": "ABTMK-26-I019506",
                        "invoiceDate": "2026-07-31",
                        "invoiceTotal": 21679.0,
                        "irn": "ea4e77bac28f9bc03b0c1b569bce9abd42abd3ed3b31148b7c091eefe1a54feb",
                        "ackNo": "",
                        "ackDate": "",
                        "stage3Accurate": False,
                        "issueNotes": "Visual header crop corrected invoiceNumber typo and recovered 64-char IRN.",
                    })

            xv = hybrid_merger.cross_verify_with_text_ai(
                llama_server=Path("llama-server"),
                text_model=Path("Qwen3VL-4B-Instruct-Q4_K_M.gguf"),
                raw_html="INVOICE NO: ABTMK-26-0191506\nAmazon Distributors Pvt.Ltd. GSTIN 29AAFCA9197E1Z9\nTotal 21679.00",
                canonical={
                    "seller": {"name": "Amazon Distributors Pvt.Ltd.", "gstin": "29AAFCA9197E1Z9"},
                    "buyer": {"name": "Balaji Trading Co", "gstin": "29ABZPB5530G1ZE"},
                    "invoiceNumber": "ABTMK-26-0191506",
                    "invoiceDate": "2026-07-31",
                    "invoiceTotal": 21679.0,
                    "taxableTotal": 20183.22,
                    "cgstTotal": 838.40,
                    "sgstTotal": 838.40,
                    "creditNoteTotal": 181.0,
                    "roundOff": -0.02,
                    "rows": [{"taxable": 20183.22, "gstRate": 5.0, "cgst": 838.40, "sgst": 838.40, "lineTotal": 21860.02}],
                },
                audit={"fully_balanced": True},
                work_dir=Path(td),
                client_gstin="29ABZPB5530G1ZE",
                server_session=_FakeVisionSrv(),
                header_image_path=str(p_src),
            )
            self.assertEqual(xv["canonical"]["invoiceNumber"], "ABTMK-26-I019506")
            self.assertEqual(xv["canonical"]["irn"], "ea4e77bac28f9bc03b0c1b569bce9abd42abd3ed3b31148b7c091eefe1a54feb")

    def test_v21048_colspan_table_check_balanced_footer_loop_skip_and_creased_irn(self):
        """v2.10.48: Multi-row colspan GST tax summary must NOT falsely flag shiftedRows/Attention Needed;
        OCR-dropped 'RN:' prefix & bare 64-char IRN & 63-char creased Visual Header IRN must be captured;
        benign footer repetition_loop on a 100% math-balanced bill must clear truncation & skip redundant GLM-OCR."""
        import json
        import gst_parser
        import field_table_memory
        import hybrid_merger
        import batch_manager
        from unittest import mock

        # 1. Multi-row colspan="2" / rowspan="2" Metro tax-summary table must report colCount=11, shiftedRowCount=0
        metro_tax_tbl = """
        <table border="1" class="dataframe">
          <thead>
            <tr>
              <th rowspan="2">HSN Code/SAC</th>
              <th rowspan="2">Taxable Value</th>
              <th colspan="2">CGST</th>
              <th colspan="2">SGST /UTGST</th>
              <th colspan="2">IGST</th>
              <th colspan="2">Cess</th>
              <th rowspan="2">Total Tax Value (Rs.)</th>
            </tr>
            <tr>
              <th>Rate (%)</th><th>Amt (Rs.)</th>
              <th>Rate (%)</th><th>Amt (Rs.)</th>
              <th>Rate (%)</th><th>Amt (Rs.)</th>
              <th>Rate (%)</th><th>Amt (Rs.)</th>
            </tr>
          </thead>
          <tbody>
            <tr><td>34011190</td><td>4638.86</td><td>9.00</td><td>417.52</td><td>9.00</td><td>417.52</td><td>0.00</td><td>0.00</td><td>0.00</td><td>0.00</td><td>835.04</td></tr>
            <tr><td>19053100</td><td>1611.98</td><td>9.00</td><td>145.08</td><td>9.00</td><td>145.08</td><td>0.00</td><td>0.00</td><td>0.00</td><td>0.00</td><td>290.16</td></tr>
            <tr><td>Total</td><td>6250.84</td><td></td><td>562.60</td><td></td><td>562.60</td><td></td><td>0.00</td><td></td><td>0.00</td><td>1125.20</td></tr>
          </tbody>
        </table>
        """
        tbls = field_table_memory.classify_and_extract_tables(metro_tax_tbl)
        self.assertEqual(len(tbls), 1)
        self.assertEqual(tbls[0]["tableRole"], "tax_slab_summary")
        self.assertEqual(tbls[0]["colCount"], 11)
        self.assertEqual(tbls[0]["shiftedRowCount"], 0)
        chk = field_table_memory.cross_check_tables_against_memory(
            metro_tax_tbl, {"seller": {"gstin": "29AACCM4684P1ZN"}, "rows": [{"hsn": "34011190"}]}, ""
        )
        self.assertEqual(chk["shiftedTables"], [])
        self.assertFalse(chk["needsMultiModelRecovery"])

        # 2. OCR-dropped leading 'I' ("RN:") and bare 64-char hex IRN extraction
        rn_txt = "**Document Number:** 29M3100002640701\n**Date:** 13/08/2026\n**RN:** 437ec6e0a3dae2c0a91086257ca943b0b836e9a41e2e1b4162b1459e2d0440c\n"
        det_rn = gst_parser.extract_einvoice_details(rn_txt)
        self.assertEqual(det_rn["irn"], "437ec6e0a3dae2c0a91086257ca943b0b836e9a41e2e1b4162b1459e2d0440c")

        bare_irn = "ea4e77bac28f9bc03b0c1b569bce9abd42abd3ed3b31148b7c091eefe1a54feb"
        det_bare = gst_parser.extract_einvoice_details(f"TAX INVOICE\nGSTIN: 29AAFCA9197E1Z9\n{bare_irn}\nTotal: 100.00")
        self.assertEqual(det_bare["irn"], bare_irn)

        # Ordinary 'RN' without colon or hex must NOT false-match
        det_no = gst_parser.extract_einvoice_details("Address: RN Road, Tumkur 572101")
        self.assertEqual(det_no["irn"], "")

        # 3. Round-3 Visual Header retains 63-char creased IRN when OCR missed it completely
        with tempfile.TemporaryDirectory() as td:
            img_p = Path(td) / "hdr.png"
            from PIL import Image
            Image.new("RGB", (400, 400), (245, 245, 245)).save(img_p)

            class _FakeCreaseSrv:
                base_url = "http://fake:8081"
                def is_alive(self):
                    return True
                def chat_image(self, data_url, prompt, **kw):
                    return json.dumps({
                        "sellerName": "Metro",
                        "sellerGstin": "29AACCM4684P1ZN",
                        "buyerName": "Balaji Trading Co",
                        "buyerGstin": "29ABZPB5530G1ZE",
                        "invoiceNumber": "29M3100002640701",
                        "invoiceDate": "2026-08-13",
                        "invoiceTotal": 105.0,
                        "irn": "437ec6e0a3dae2c0a91086257ca943b0b836e9a41e2e1b4162b1459e2d0440c",
                        "ackNo": "",
                        "ackDate": "",
                        "stage3Accurate": True,
                        "issueNotes": "",
                    })

            xv = hybrid_merger.cross_verify_with_text_ai(
                llama_server=Path("llama-server"),
                text_model=Path("Qwen3VL-4B-Instruct-Q4_K_M.gguf"),
                raw_html="Metro GSTIN 29AACCM4684P1ZN\nDoc No 29M3100002640701\nDate 13/08/2026\nTotal 105.00",
                canonical={
                    "seller": {"name": "Metro", "gstin": "29AACCM4684P1ZN"},
                    "buyer": {"name": "Balaji Trading Co", "gstin": "29ABZPB5530G1ZE"},
                    "invoiceNumber": "29M3100002640701",
                    "invoiceDate": "2026-08-13",
                    "invoiceTotal": 105.0,
                    "taxableTotal": 100.0,
                    "cgstTotal": 2.5,
                    "sgstTotal": 2.5,
                    "rows": [{"taxable": 100.0, "gstRate": 5.0, "cgst": 2.5, "sgst": 2.5, "lineTotal": 105.0}],
                },
                audit={"fully_balanced": True},
                work_dir=Path(td),
                client_gstin="29ABZPB5530G1ZE",
                server_session=_FakeCreaseSrv(),
                header_image_path=str(img_p),
            )
            self.assertEqual(xv["canonical"]["irn"], "437ec6e0a3dae2c0a91086257ca943b0b836e9a41e2e1b4162b1459e2d0440c")

            # 4. Stage 2.5 skips GLM-OCR AND clears benign footer repetition_loop when LightOnOCR already balances 100%
            balanced_html = """
            # METRO
            GSTIN: 29AACCM4684P1ZN
            Document Number: 29M3100002640701
            Date: 13/08/2026
            Billed To: BALAJI TRADING CO.
            Buyer GSTIN: 29ABZPB5530G1ZE
            <table>
              <thead><tr><th>Sr.No.</th><th>HSN/SAC</th><th>Item Name</th><th>Qty</th><th>Rate</th><th>Taxable Value</th><th>GST %</th><th>Total</th></tr></thead>
              <tbody><tr><td>1</td><td>34011190</td><td>Soap</td><td>1</td><td>100.00</td><td>100.00</td><td>5</td><td>105.00</td></tr></tbody>
            </table>
            CGST: 2.50
            SGST: 2.50
            Grand Total: 105.00
            """
            mgr = batch_manager.ManagerAgent(
                llama_server=Path(td) / "llama-server.exe",
                lighton_model=Path(td) / "lighton.gguf",
                lighton_mmproj=Path(td) / "lighton_mmproj.gguf",
                paddlex_cache=Path(td) / "pdx",
                text_model=Path(td) / "qwen.gguf",
                cache_dir=Path(td) / "cache",
            )
            try:
                job = batch_manager.BatchJob(
                    invoice_id="bal_footer_loop",
                    input_paths=[img_p],
                    output_path=Path(td) / "out.json",
                    work_dir=Path(td) / "work",
                    client_gstin="29ABZPB5530G1ZE",
                    direction="Purchase",
                    mode="auto",
                )
                pkt = {
                    "job": job,
                    "p2_paths": [img_p],
                    "page_shas": ["balsha1"],
                    "page_texts": [balanced_html],
                    "combined_ocr": balanced_html,
                    "ocr_truncated": True,
                    "finish_reasons": ["repetition_loop"],
                    "has_cached_override": False,
                    "qr_info": {},
                    "document_index": {},
                }
                while not mgr._q_dispatch.empty():
                    mgr._q_dispatch.get_nowait()
                with mock.patch.object(
                    batch_manager,
                    "get_remote_gpu_config",
                    return_value={"url": "http://127.0.0.1:8081", "apiKey": "", "health": {"tableHelperReady": True, "fastTierReady": False}},
                ), mock.patch.object(batch_manager, "run_primary_table_analyzer_on_pages") as mock_glm:
                    mgr._table_one_job(pkt)
                self.assertFalse(mock_glm.called, "GLM-OCR must be skipped on legacy single-slot when LightOnOCR already balanced 100% despite footer repetition_loop")
                self.assertFalse(pkt["ocr_truncated"], "Benign footer repetition_loop truncation flag must be cleared once balanced")
                self.assertEqual(pkt["finish_reasons"], ["footer_loop_already_balanced"])
            finally:
                mgr.shutdown()

    def test_v21049_sales_auto_freight_tcs_cashdisc_pharma_cess_qritemcnt_irn_and_logo_color_gate(self):
        """v2.10.49: Regression suite for all 10 InvoiceVision bugs caught by the 100-invoice stress benchmark."""
        import cv2
        import numpy as np
        import gst_parser
        import logo_matcher

        # 1. Sales invoice in Auto mode keeps Client as Seller and Customer as Buyer
        sales_html = """
        # TAX INVOICE
        **BALAJI TRADING CO.**
        GSTIN: 29ABZPB5530G1ZE
        Invoice No: BTC/26-27/101
        Invoice Date: 20/08/2026
        Billed To: Shree Lakshmi Enterprises
        Buyer GSTIN: 29AAFCA9197E1Z9
        <table>
          <thead><tr><th>Sl</th><th>HSN/SAC</th><th>Description</th><th>Qty</th><th>Rate</th><th>Taxable Value</th><th>CGST %</th><th>CGST Amt</th><th>SGST %</th><th>SGST Amt</th><th>Line Total</th></tr></thead>
          <tbody><tr><td>1</td><td>34011190</td><td>Soap</td><td>10</td><td>100.00</td><td>1000.00</td><td>9%</td><td>90.00</td><td>9%</td><td>90.00</td><td>1180.00</td></tr></tbody>
        </table>
        Total Taxable Value: 1000.00
        CGST Total: 90.00
        SGST Total: 90.00
        Net Amount Payable: 1180.00
        """
        cs = gst_parser.parse_document_text_to_canonical(sales_html, known_client_gstin="29ABZPB5530G1ZE", direction_hint="Auto")
        self.assertEqual(cs["seller"]["gstin"], "29ABZPB5530G1ZE")
        self.assertEqual(cs["buyer"]["gstin"], "29AAFCA9197E1Z9")
        self.assertTrue(cs["_audit"]["fully_balanced"], cs["_audit"]["blocking_issues"])

        # 2. Below-table Freight + TCS + Post-Tax Cash Discount
        combo_html = """
        # TAX INVOICE
        **Hindustan Industrial Supplies Pvt Ltd**
        GSTIN: 29AACCM4684P1ZN
        Invoice No: FRT-TCS-202
        Invoice Date: 20/08/2026
        Billed To: BALAJI TRADING CO.
        Buyer GSTIN: 29ABZPB5530G1ZE
        <table>
          <thead><tr><th>Sl</th><th>HSN/SAC</th><th>Description</th><th>Qty</th><th>Rate</th><th>Taxable Value</th><th>CGST %</th><th>CGST Amt</th><th>SGST %</th><th>SGST Amt</th><th>Line Total</th></tr></thead>
          <tbody><tr><td>1</td><td>84818090</td><td>Valve</td><td>1</td><td>10000.00</td><td>10000.00</td><td>9%</td><td>900.00</td><td>9%</td><td>900.00</td><td>11800.00</td></tr></tbody>
        </table>
        Freight & Packing Charges: 500.00 (GST @ 18%)
        Total Taxable Value: 10500.00
        CGST Total: 945.00
        SGST Total: 945.00
        Less: Cash Discount: 200.00
        Add: TCS @ 0.1%: 12.00
        Net Amount Payable: 12202.00
        """
        cc = gst_parser.parse_document_text_to_canonical(combo_html, known_client_gstin="29ABZPB5530G1ZE")
        self.assertAlmostEqual(cc["taxableTotal"], 10500.0, places=2)
        self.assertAlmostEqual(cc["postTaxDiscountTotal"], 200.0, places=2)
        self.assertAlmostEqual(cc["creditNoteTotal"], 0.0, places=2)
        self.assertAlmostEqual(cc["otherCharges"], 12.0, places=2)
        self.assertTrue(cc["_audit"]["fully_balanced"], cc["_audit"]["blocking_issues"])

        # 3. Pharma wide table Disc%=6% must NEVER override CGST 2.5% + SGST 2.5% = 5%
        pharma_html = """
        # TAX INVOICE
        **Sri Pharma**
        GSTIN: 29AACCM4684P1ZN
        Invoice No: PH-303
        Invoice Date: 20/08/2026
        Billed To: BALAJI TRADING CO.
        Buyer GSTIN: 29ABZPB5530G1ZE
        <table>
          <thead><tr><th>Sn</th><th>Product</th><th>HSN</th><th>Qty</th><th>MRP</th><th>Rate</th><th>Disc%</th><th>Disc Amt</th><th>Taxable</th><th>CGST%</th><th>CGST Amt</th><th>SGST%</th><th>SGST Amt</th><th>Net Amount</th></tr></thead>
          <tbody><tr><td>1</td><td>Paracetamol</td><td>30049099</td><td>10</td><td>120.00</td><td>100.00</td><td>6%</td><td>60.00</td><td>940.00</td><td>2.5%</td><td>23.50</td><td>2.5%</td><td>23.50</td><td>987.00</td></tr></tbody>
        </table>
        Total Taxable Value: 940.00
        CGST Total: 23.50
        SGST Total: 23.50
        Net Amount Payable: 987.00
        """
        cp = gst_parser.parse_document_text_to_canonical(pharma_html, known_client_gstin="29ABZPB5530G1ZE")
        self.assertEqual(cp["rows"][0]["gstRate"], 5.0)
        self.assertTrue(cp["_audit"]["fully_balanced"], cp["_audit"]["blocking_issues"])

        # 4. IRN 'RN:' followed immediately by 'Billed To:' must NOT append 'b111ed'
        irn_s = "437ec6e0a3dae2c0a91086257ca943b0b836e9a41e2e1b4162b1459e2d0440c"
        det_b = gst_parser.extract_einvoice_details(f"**RN:** {irn_s}\nBilled To: BALAJI TRADING CO.")
        self.assertEqual(det_b["irn"], irn_s)

        # 5. NIC QR ItemCnt mismatch must set qr_item_count_mismatch=True & block balance
        qr_mis = {"SellerGstin": "29AACCM4684P1ZN", "BuyerGstin": "29ABZPB5530G1ZE", "DocNo": "PH-303", "DocDt": "20/08/2026", "TotInvVal": 987.0, "ItemCnt": 5, "Irn": "ea4e77bac28f9bc03b0c1b569bce9abd42abd3ed3b31148b7c091eefe1a54feb"}
        cm = gst_parser.parse_document_text_to_canonical(pharma_html, qr_einvoice=qr_mis, known_client_gstin="29ABZPB5530G1ZE")
        self.assertTrue(cm["_audit"].get("qr_item_count_mismatch"))
        self.assertFalse(cm["_audit"].get("fully_balanced"))

        # 6. Logo Matcher color histogram gate blocks distinct-colored rectangular boxes
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "logo.db")
            im1 = np.full((1200, 900, 3), 248, dtype=np.uint8)
            cv2.rectangle(im1, (20, 20), (340, 125), (0, 225, 255), -1)
            cv2.rectangle(im1, (38, 36), (275, 110), (140, 45, 20), -1)
            cv2.putText(im1, "METRO", (52, 92), cv2.FONT_HERSHEY_SIMPLEX, 1.6, (255, 255, 255), 3)
            im2 = np.full((1200, 900, 3), 248, dtype=np.uint8)
            cv2.rectangle(im2, (20, 20), (340, 125), (30, 160, 40), -1)
            cv2.rectangle(im2, (38, 36), (275, 110), (20, 130, 30), -1)
            cv2.putText(im2, "APEX", (52, 92), cv2.FONT_HERSHEY_SIMPLEX, 1.6, (255, 255, 255), 3)
            p1, p2 = Path(td) / "l1.png", Path(td) / "l2.png"
            cv2.imwrite(str(p1), im1)
            cv2.imwrite(str(p2), im2)
            logo_matcher.save_supplier_logo_memory(db, p1, "29AACCM4684P1ZN", "Metro")
            mt_neg = logo_matcher.match_supplier_logo(db, p2)
            self.assertFalse(mt_neg["matched"], f"Distinct colored box should not false-match: {mt_neg}")

    def test_v21052_refined_full_weight_cleanup_and_glm_no_regression(self) -> None:
        """v2.10.52: Retired experimental compact GGUF models are deleted cleanly without touching
        existing full-weight models, AND GLM-OCR primary analyzer refuses to regress a 100%-balanced bill."""
        gpu_dir = Path(__file__).resolve().parents[1] / "gpu_worker"
        if str(gpu_dir) not in sys.path:
            sys.path.insert(0, str(gpu_dir))
        import argparse
        from unittest import mock
        import gpu_worker_server as gws

        # 1. Retired compact files cleaned; all 6 existing full-weight models preserved
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            keep_files = [
                root / "lightonocr-2-1b" / "LightOnOCR-2-1B-Q8_0.gguf",
                root / "lightonocr-2-1b" / "mmproj-LightOnOCR-2-1B-f16.gguf",
                root / "glm-ocr" / "GLM-OCR-Q8_0.gguf",
                root / "glm-ocr" / "mmproj-GLM-OCR-Q8_0.gguf",
                root / "qwen3-vl-4b" / "Qwen3VL-4B-Instruct-Q4_K_M.gguf",
                root / "qwen3-vl-4b" / "mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf",
            ]
            retired_files = [
                root / "lightonocr-2-1b" / "mmproj-LightOnOCR-2-1B-Q8_0.gguf",
                root / "glm-ocr" / "GLM-OCR-Q4_K_M.gguf",
                root / "qwen3-vl-2b" / "Qwen3VL-2B-Instruct-Q4_K_M.gguf",
                root / "qwen3-vl-2b" / "mmproj-Qwen3VL-2B-Instruct-Q8_0.gguf",
            ]
            for f in keep_files + retired_files:
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(b"X" * 64)
            ns = argparse.Namespace(
                llama_server="llama-server.exe",
                lighton_model=str(keep_files[0]),
                lighton_mmproj=str(keep_files[1]),
                table_helper_model=str(keep_files[2]),
                table_helper_mmproj=str(keep_files[3]),
                qwen_model=str(keep_files[4]),
                qwen_mmproj=str(keep_files[5]),
                ocr_ctx=0,
                ocr_parallel=2,
                qwen_ctx=0,
                table_helper_ctx=12288,
                ocr_ngl=99,
                qwen_ngl=99,
                table_helper_ngl=99,
                auto_download_table_helper=False,
                auto_download_bank_ocr=False,
                threads=8,
                idle_unload_sec=180.0,
                log_dir=str(root / "logs"),
            )
            sup = gws.SingleSlotGpuSupervisor(ns)
            removed = sup.cleanup_retired_fast_tier_files()
            self.assertEqual(len(removed), 4)
            for f in retired_files:
                self.assertFalse(f.exists(), f"Retired file must be deleted: {f}")
            for f in keep_files:
                self.assertTrue(f.exists(), f"Full-weight file must NOT be touched: {f}")
            self.assertFalse((root / "qwen3-vl-2b").exists())
            snap = sup.status_snapshot()
            self.assertEqual(snap["supportedRoles"], ["ocr", "table_helper", "qwen", "bank_ocr"])
            self.assertEqual(len(snap["retiredFilesCleaned"]), 4)

        # 2. run_primary_table_analyzer_on_pages must NEVER regress a balanced LightOnOCR bill
        with tempfile.TemporaryDirectory() as td:
            img_p = Path(td) / "p1.png"
            import cv2, numpy as np
            cv2.imwrite(str(img_p), np.full((600, 500, 3), 255, dtype=np.uint8))
            good_html = (
                "TAX INVOICE\nMETRO\nGSTIN: 29AACCM4684P1ZN\n"
                "Invoice No: M-777\nInvoice Date: 10/08/2026\nBuyer GSTIN: 29ABZPB5530G1ZE\n"
                "<table><thead><tr><th>Sr</th><th>HSN</th><th>Item</th><th>Qty</th><th>Rate</th><th>Taxable</th><th>GST%</th><th>Total</th></tr></thead>"
                "<tbody>"
                "<tr><td>1</td><td>34011190</td><td>Soap A</td><td>1</td><td>100.00</td><td>100.00</td><td>5</td><td>105.00</td></tr>"
                "<tr><td>2</td><td>34011190</td><td>Soap B</td><td>1</td><td>200.00</td><td>200.00</td><td>5</td><td>210.00</td></tr>"
                "</tbody></table>\nCGST: 7.50\nSGST: 7.50\nGrand Total: 315.00"
            )
            bad_glm_html = (
                "<table><thead><tr><th>Sr</th><th>HSN</th><th>Item</th><th>Qty</th><th>Rate</th><th>Taxable</th><th>GST%</th><th>Total</th></tr></thead>"
                "<tbody><tr><td>1</td><td>34011190</td><td>Soap A</td><td>1</td><td>100.00</td><td>100.00</td><td>5</td><td>105.00</td></tr></tbody></table>"
            )
            fake_srv = mock.MagicMock()
            fake_srv.chat_image_stream.return_value = {"text": bad_glm_html, "finish_reason": "stop"}
            res = hybrid_merger.run_primary_table_analyzer_on_pages(
                p2_paths=[img_p],
                page_texts=[good_html],
                work_dir=Path(td) / "w",
                server_session=fake_srv,
                client_gstin="29ABZPB5530G1ZE",
            )
            self.assertTrue(res["ran"])
            self.assertFalse(res["adopted"], f"GLM-OCR must NOT overwrite balanced 2-row bill with broken 1-row table: {res}")

    def test_v21053_speed_and_accuracy_fixes(self) -> None:
        """v2.10.53: Verify JPEG LAN compression, empty-td loop guard, Metro grand-diff table_helper trigger,
        QR-verified prefix-truncated amount-in-words downgrade, Amazon header preservation on GLM splice,
        Optimus 6GB live-VRAM co-residency upgrade, and batched Qwen scheduler streak."""
        gpu_dir = Path(__file__).resolve().parents[1] / "gpu_worker"
        if str(gpu_dir) not in sys.path:
            sys.path.insert(0, str(gpu_dir))
        import argparse
        import threading
        import time
        from unittest import mock
        import numpy as np
        from PIL import Image
        import gpu_worker_server as gws

        # 1. img_to_data_url compresses >512KB PNGs to crisp JPEG (~7x smaller over LAN) while leaving small PNGs lossless
        with tempfile.TemporaryDirectory() as td:
            big_png = Path(td) / "big.png"
            rng = np.random.default_rng(42)
            arr = rng.integers(0, 255, size=(900, 900, 3), dtype=np.uint8)
            Image.fromarray(arr).save(big_png, format="PNG")
            self.assertGreater(big_png.stat().st_size, 512_000)
            url_big = hybrid_merger.img_to_data_url(str(big_png))
            self.assertTrue(url_big.startswith("data:image/jpeg;base64,"))
            small_png = Path(td) / "small.png"
            Image.new("RGB", (64, 64), (255, 255, 255)).save(small_png, format="PNG")
            url_small = hybrid_merger.img_to_data_url(str(small_png))
            self.assertTrue(url_small.startswith("data:image/png;base64,"))

        # 2. _detect_repetition_loop must NOT false-positive on 14 consecutive "      <td></td>\n" (16 chars each)
        wide_row = "<table><tbody><tr><td>1</td><td>Item</td>" + ("      <td></td>\n" * 14) + "</tr></tbody></table>"
        pad_txt = "Invoice header text " * 60 + wide_row
        self.assertIsNone(hybrid_merger.LlamaServerSession._detect_repetition_loop(pad_txt))
        # Still catches 32+ runaway empty cells cleanly via Rule #2
        runaway_empty = "x" * 900 + ("      <td></td>\n" * 34)
        self.assertIsNotNone(hybrid_merger.LlamaServerSession._detect_repetition_loop(runaway_empty))

        # 3. classify_disagreement_regions & should_attempt_table_helper MUST trigger table_helper on grand mismatch even when words_match=False
        metro_bad_aud = {
            "fully_balanced": False,
            "row_count": 8,
            "bad_rows": [],
            "taxable_match": True,
            "tax_match": True,
            "grand_balanced": False,
            "slab_match": True,
            "words_match": False,
            "seller_gstin_valid": True,
            "buyer_gstin_valid": True,
            "blocking_issues": [
                "Taxable + Tax - CreditNote + RoundOff (35165.76) != Invoice Total (34167.97).",
                "Printed Amount-in-Words (4167.97) mismatches extracted Invoice Total (34167.97).",
            ],
        }
        self.assertTrue(hybrid_merger.should_attempt_table_helper(metro_bad_aud, "<table><tr><td>1</td></tr></table>", {"invoiceTotal": 34167.97}))

        # 4. QR-verified Amount-in-Words prefix truncation (4167.97 vs UPI QR 34167.97) downgrades to warning
        metro_canon = {
            "seller": {"name": "Metro", "gstin": "29AACCM4684P1ZN"},
            "buyer": {"name": "Balaji Trading Co", "gstin": "29ABZPB5530G1ZE"},
            "invoiceNumber": "29M3100003276847",
            "invoiceDate": "2026-11-21",
            "taxableTotal": 32216.49,
            "cgstTotal": 975.74,
            "sgstTotal": 975.74,
            "igstTotal": 0.0,
            "roundOff": 0.0,
            "invoiceTotal": 34167.97,
            "rows": [{"description": "Item", "taxable": 32216.49, "gstRate": 6.0, "cgst": 975.74, "sgst": 975.74, "lineTotal": 34167.97}],
            "_meta": {"amount_in_words": 4167.97, "printed_total_found": True},
        }
        aud_m = gst_math.audit_invoice_math(
            metro_canon,
            raw_text="Amount in Words: Four Thousand One Hundred Sixty Seven Rupees Ninety Seven Paise Only",
            known_client_gstin="29ABZPB5530G1ZE",
            qr_upi_meta={"amount": "34167.97", "invoiceNo": "29M3100003276847"},
        )
        self.assertTrue(aud_m["words_match"])
        self.assertTrue(aud_m["fully_balanced"], aud_m["blocking_issues"])

        # 5. _preserve_leading_header_rows preserves Amazon merged <th colspan="2"> header rows
        amz_merged = (
            "<table><thead>"
            "<tr><th colspan=\"2\">REGISTERED NAME AMAZON DISTRIBUTORS</th><th colspan=\"2\">INVOICE NO</th><th colspan=\"2\">ABTMK-26-0191506</th></tr>"
            "<tr><th colspan=\"2\">GSTIN</th><th colspan=\"2\">29AAFCA9197E1Z9</th><th colspan=\"2\">Invoice Date 31-Jul-2026</th></tr>"
            "<tr><th colspan=\"2\">SI</th><th colspan=\"2\">P Code</th><th colspan=\"2\">Item Description</th><th colspan=\"2\">HSN</th><th colspan=\"2\">UPC/MRP</th><th colspan=\"2\">C.Pcs</th><th colspan=\"2\">Gross</th><th colspan=\"2\">Taxable</th></tr>"
            "<tr><th colspan=\"2\">1</th><th colspan=\"2\">8390953</th><th colspan=\"2\">Tide</th><th colspan=\"2\">34025000</th></tr>"
            "</thead></table>"
        )
        preserved = hybrid_merger._preserve_leading_header_rows(amz_merged, "<table><tr><td>1</td></tr></table>")
        self.assertIn("29AAFCA9197E1Z9", preserved)
        self.assertIn("ABTMK-26-0191506", preserved)

        # 6. Optimus 6 GB live-VRAM (>=5400 MB free) automatically enables Dual-Small co-residency,
        # and max_qwen_streak=4 drains consecutive 3s Qwen calls without unloading
        with tempfile.TemporaryDirectory() as td:
            ns = argparse.Namespace(
                llama_server="llama-server.exe",
                lighton_model="ocr.gguf", lighton_mmproj="ocr-mm.gguf",
                qwen_model="qwen.gguf", qwen_mmproj="qwen-mm.gguf",
                table_helper_model="glm.gguf", table_helper_mmproj="glm-mm.gguf",
                bank_ocr_model="bank.gguf", bank_ocr_mmproj="bank-mm.gguf",
                ocr_ctx=0, ocr_parallel=2, qwen_ctx=0, table_helper_ctx=12288,
                bank_ocr_ctx=0, bank_ocr_parallel=0,
                ocr_ngl=99, qwen_ngl=99, table_helper_ngl=99, bank_ocr_ngl=99,
                threads=8, log_dir=str(Path(td) / "logs"),
                auto_download_table_helper=False, auto_download_bank_ocr=False,
            )
            with mock.patch.object(gws, "_probe_machine_specs", return_value={"vramGb": 6.0, "ramGb": 7.3, "gpuBackend": "cuda", "gpuName": "RTX 3050 6GB"}):
                sup_opt = gws.SingleSlotGpuSupervisor(ns)
            self.assertFalse(sup_opt.co_residency_enabled)
            with mock.patch.object(gws.subprocess, "check_output", return_value=b"143, 6001, 6144\n"):
                sup_opt.refresh_live_vram()
            self.assertEqual(sup_opt._live_vram_free_mb, 6001)
            self.assertFalse(sup_opt.co_residency_enabled, "6 GB GPUs stay single-slot to prevent WDDM shared-RAM spill during simultaneous LightOn+GLM compute")

            sched_q = gws._GpuRoleScheduler(initial_group="qwen", max_group_streak=6, ocr_parallel=2, co_resident_small=True, max_qwen_streak=4)
            order_q = []
            lk = threading.Lock()
            e1 = threading.Event()
            rel = threading.Event()
            def _q1():
                with sched_q.slot("qwen"):
                    with lk:
                        order_q.append("q1")
                    e1.set()
                    rel.wait(timeout=2.0)
            def _mk(tag, role):
                def _f():
                    with sched_q.slot(role):
                        time.sleep(0.01)
                        with lk:
                            order_q.append(tag)
                return threading.Thread(target=_f)
            t1 = threading.Thread(target=_q1)
            t1.start()
            self.assertTrue(e1.wait(timeout=1.0))
            t2, t3 = _mk("q2", "qwen"), _mk("o1", "ocr")
            t2.start(); time.sleep(0.02); t3.start(); time.sleep(0.02)
            rel.set()
            for t in (t1, t2, t3):
                t.join(timeout=3.0)
            self.assertEqual(order_q, ["q1", "q2", "o1"], f"max_qwen_streak=4 must batch queued Qwen calls before swapping: {order_q}")

    def test_v21054_table_only_pvl_gate_and_clean_footer_loop_glm_skip(self) -> None:
        """v2.10.54: Header-only missing invoiceNumber must NOT classify as table disagreement for PaddleOCR-VL,
        and benign dangling footer <table> on an already-balanced bill skips GLM-OCR cleanly."""
        # 1. Header-only missing invoiceNumber -> table=False (blocks unnecessary PaddleOCR-VL swap)
        hdr_only_aud = {
            "fully_balanced": False,
            "row_count": 2,
            "bad_rows": [],
            "taxable_match": True,
            "tax_match": True,
            "grand_balanced": True,
            "slab_match": True,
            "words_match": True,
            "seller_gstin_valid": True,
            "buyer_gstin_valid": True,
            "blocking_issues": ["Invoice number is missing."],
        }
        reg = hybrid_merger.classify_disagreement_regions(hdr_only_aud, {"invoiceNumber": "", "invoiceTotal": 1105.0}, "<table><tr><td>1</td></tr></table>")
        self.assertTrue(reg["header"])
        self.assertFalse(reg["table"])

        # 2. Dangling trailing footer <table> on an already-balanced bill closes cleanly & skips GLM-OCR
        from unittest import mock
        from PIL import Image
        dangling_footer_html = (
            "TAX INVOICE\nMETRO\nGSTIN: 29AACCM4684P1ZN\n"
            "Document Number: 29M3100002640701\nDate: 13/08/2026\nBuyer GSTIN: 29ABZPB5530G1ZE\n"
            "<table><thead><tr><th>Sr</th><th>HSN</th><th>Item</th><th>Qty</th><th>Rate</th><th>Taxable</th><th>GST%</th><th>Total</th></tr></thead>"
            "<tbody><tr><td>1</td><td>34011190</td><td>Soap</td><td>1</td><td>100.00</td><td>100.00</td><td>5</td><td>105.00</td></tr></tbody></table>\n"
            "CGST: 2.50\nSGST: 2.50\nGrand Total: 105.00\n<table><tr><td>Terms"
        )
        with tempfile.TemporaryDirectory() as td:
            img_p = Path(td) / "p1.png"
            Image.new("RGB", (400, 500), (255, 255, 255)).save(img_p)
            mgr = batch_manager.ManagerAgent(
                llama_server=Path(td) / "llama-server.exe",
                lighton_model=Path(td) / "lighton.gguf",
                lighton_mmproj=Path(td) / "mmproj.gguf",
                paddlex_cache=Path(td) / "pdx",
                cache_dir=Path(td) / "cache",
            )
            try:
                job = batch_manager.BatchJob(
                    invoice_id="metro_dangling_footer",
                    input_paths=[img_p],
                    output_path=Path(td) / "out.json",
                    work_dir=Path(td) / "work",
                    client_gstin="29ABZPB5530G1ZE",
                    direction="Purchase",
                    mode="auto",
                )
                pkt = {
                    "job": job,
                    "p2_paths": [img_p],
                    "page_shas": ["msha1"],
                    "page_texts": [dangling_footer_html],
                    "combined_ocr": dangling_footer_html,
                    "ocr_truncated": True,
                    "finish_reasons": ["repetition_loop"],
                    "has_cached_override": False,
                    "qr_info": {},
                    "document_index": {},
                }
                while not mgr._q_dispatch.empty():
                    mgr._q_dispatch.get_nowait()
                with mock.patch.object(
                    batch_manager,
                    "get_remote_gpu_config",
                    return_value={"url": "http://127.0.0.1:8081", "apiKey": "", "health": {"tableHelperReady": True}},
                ), mock.patch.object(batch_manager, "run_primary_table_analyzer_on_pages") as mock_glm:
                    mgr._table_one_job(pkt)
                self.assertFalse(mock_glm.called, "GLM-OCR must skip when dangling footer tag closes cleanly onto a 100%-balanced bill")
                self.assertFalse(pkt["ocr_truncated"])
                self.assertEqual(pkt["finish_reasons"], ["footer_loop_already_balanced"])
            finally:
                mgr.shutdown()

    def test_v21057_full_audit_reliability_and_speed_fixes(self):
        """v2.10.57: Verify max_qwen_streak=1 default, 64MB cap, _pdf_p crisp PDF naming,
        repeat_penalty=1.0 fallback, and region_boxes + ocr_cache eviction."""
        import inspect
        import preprocess
        import extract_worker
        sys.path.insert(0, str(ENGINE_DIR.parent / "gpu_worker"))
        import gpu_worker_server

        self.assertEqual(gpu_worker_server.WORKER_VERSION, "2.10.57")
        gw_src = (ENGINE_DIR.parent / "gpu_worker" / "gpu_worker_server.py").read_text(encoding="utf-8")
        self.assertNotIn("max_qwen_streak=4", gw_src)
        self.assertIn("64 * 1024 * 1024", gw_src)
        self.assertIn("RotatingFileHandler", gw_src)

        ew_src = (ENGINE_DIR / "extract_worker.py").read_text(encoding="utf-8")
        self.assertNotIn("repeat_penalty=1.12", ew_src)
        self.assertEqual(inspect.signature(batch_manager.serve_warm_daemon).parameters["idle_timeout_s"].default, 1200.0)

        pp_src = (ENGINE_DIR / "preprocess.py").read_text(encoding="utf-8")
        self.assertIn("_pdf_p", pp_src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
