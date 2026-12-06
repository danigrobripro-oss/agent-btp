import io
import unittest

from docx import Document
from openpyxl import Workbook
from pypdf import PdfWriter

from pro_documents import ProDocumentError, extract_document


class ProDocumentExtractionTests(unittest.TestCase):
    @staticmethod
    def make_docx():
        document = Document()
        document.add_paragraph("Devis plomberie")
        table = document.add_table(rows=1, cols=2)
        table.cell(0, 0).text = "Main-d’œuvre"
        table.cell(0, 1).text = "450 EUR"
        output = io.BytesIO()
        document.save(output)
        return output.getvalue()

    @staticmethod
    def make_xlsx():
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Factures"
        sheet.append(["Fournisseur", "Total TTC"])
        sheet.append(["Matériaux BTP", 1250])
        output = io.BytesIO()
        workbook.save(output)
        return output.getvalue()

    @staticmethod
    def make_pdf():
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        output = io.BytesIO()
        writer.write(output)
        return output.getvalue()

    def test_extracts_word_tables_and_excel_cells(self):
        _, word_text = extract_document("devis.docx", self.make_docx())
        _, excel_text = extract_document("factures.xlsx", self.make_xlsx())

        self.assertIn("Devis plomberie", word_text)
        self.assertIn("Main-d’œuvre | 450 EUR", word_text)
        self.assertIn("Matériaux BTP | 1250", excel_text)

    def test_pdf_without_text_is_returned_for_explicit_vision_ocr(self):
        mime_type, text = extract_document("scan.pdf", self.make_pdf())

        self.assertEqual(mime_type, "application/pdf")
        self.assertEqual(text, "")

    def test_rejects_mismatched_office_file_and_unsupported_legacy_formats(self):
        with self.assertRaises(ProDocumentError):
            extract_document("devis.docx", self.make_xlsx())
        with self.assertRaises(ProDocumentError):
            extract_document("ancien.xls", b"legacy spreadsheet")
        with self.assertRaises(ProDocumentError):
            extract_document("devis.pdf", b"not a PDF document")


if __name__ == "__main__":
    unittest.main()
