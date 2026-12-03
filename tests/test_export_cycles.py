import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'src')]

import openpyxl
from PySide6.QtCore import QDate
from PySide6.QtWidgets import QApplication
from core.active_cycles import cycle_from_label, document_cycles
from core.bulk_daily_entry import save_bulk_daily_entries
from core.contact_counts import student_category
from core.models import DailyContact, SchoolSettings, Student
from data import database
from data.monthly_repo import get_daily_meals_by_lot_for_month, get_monthly_summaries
from ui.bulk_daily_excel import create_bulk_workbook, load_bulk_workbook, SHEET_TITLE
from ui.bulk_daily_entry import BulkDailyEntryDialog
from ui import daily_contact_screen as contact_ui
from ui.expense_roster_export import write_expense_roster_excel, _cycle_of
from ui.monthly_report_screen import _write_monthly_summary_excel


class ExportCycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.previous = database.DB_PATH
        database.DB_PATH = Path(self.temp.name) / 'test.db'
        database.init_database()
        self.settings = SchoolSettings(school_name='ثانوية الاختبار التأهيلية',
                                       school_year='2026/2027', director='TEST')
        database.save_school_settings(self.settings)
        database.save_level_preferences(['الثانوي'], [])

    def tearDown(self):
        database.DB_PATH = self.previous
        self.temp.cleanup()

    def test_secondary_alias_is_shared_by_settings_and_student_rosters(self):
        student = Student(full_name='Student', cycle='الثانوي')
        self.assertEqual(cycle_from_label('الثانوي'), 'qualifying')
        self.assertEqual(cycle_from_label('الثانوي الإعدادي'), 'collegial')
        self.assertEqual(student_category(student), 'qualifying')
        self.assertEqual(_cycle_of(student), 'تأهيلي')
        student.student_class = 'الأولى إعدادي'
        self.assertEqual(student_category(student), 'qualifying')
        self.assertEqual(_cycle_of(student), 'تأهيلي')

    def test_workbook_and_import_follow_each_selected_cycle(self):
        for cycle, label in [('primary', 'الابتدائي'), ('qualifying', 'الثانوي'),
                              ('collegial', 'الإعدادي')]:
            with self.subTest(cycle=cycle):
                database.save_level_preferences([label], [])
                day = date(2026, 12, 1)
                path = Path(self.temp.name) / f'{cycle}.xlsx'
                create_bulk_workbook(path, day, day)
                book = openpyxl.load_workbook(path)
                self.assertIn(label, book[SHEET_TITLE]['A2'].value)
                book[SHEET_TITLE]['D6'] = 20
                book[SHEET_TITLE]['E6'] = 3
                book.save(path)
                book.close()
                imported = load_bulk_workbook(path)
                self.assertEqual(imported.cycle, cycle)
                save_bulk_daily_entries(imported.entries)
                row = database.get_day_contacts(day.isoformat())[0]
                self.assertEqual(getattr(row, cycle + '_granted'), 20)
                absent = database.get_day_absences(day.isoformat())[0]
                self.assertEqual(getattr(absent, cycle + '_granted'), 3)

    def test_secondary_bulk_dialog_selects_saved_cycle(self):
        dialog = BulkDailyEntryDialog(QDate(2026, 12, 1))
        self.assertEqual(dialog._cycle_combo.currentData(), 'qualifying')
        dialog.close()

    def test_settings_reload_recognises_secondary_alias(self):
        from ui.settings_screen import SettingsScreen
        screen = SettingsScreen()
        selected = [cycle_from_label(label) for label, check in screen._cycle_checks.items()
                    if check.isChecked()]
        self.assertEqual(set(selected), {'qualifying'})
        screen.close()

    def test_legacy_workbook_retains_its_original_category(self):
        path = Path(self.temp.name) / 'legacy.xlsx'
        create_bulk_workbook(path, date(2026, 12, 1), date(2026, 12, 1), cycle='collegial')
        book = openpyxl.load_workbook(path)
        book[SHEET_TITLE]['D6'] = 20
        book.save(path)
        book.close()
        imported = load_bulk_workbook(path)
        self.assertEqual(imported.cycle, 'collegial')

    def test_secondary_contact_pdf_and_word_use_selected_rows(self):
        contacts = [DailyContact(date='2026-12-01', meal_type='ftour', qualifying_granted=20)]
        pdf = Path(self.temp.name) / 'contact.pdf'
        original = contact_ui._draw_contact_pdf_cell
        with patch.object(contact_ui, '_draw_contact_pdf_cell', wraps=original) as cell:
            contact_ui._write_daily_contact_pdf(pdf, '2026-12-01', contacts)
            labels = [call.kwargs.get('text') for call in cell.call_args_list]
        self.assertIn('تأهيلي', labels)
        self.assertNotIn('إعدادي', labels)
        docx = Path(self.temp.name) / 'contact.docx'
        contact_ui._write_daily_contact_docx(docx, '2026-12-01', contacts,
                                             school_name=self.settings.school_name)
        with ZipFile(docx) as archive:
            root = ET.fromstring(archive.read('word/document.xml'))
            rows = root.findall('.//w:tbl/w:tr', contact_ui._WORD_NS)
            row_text = [''.join(node.text or '' for node in row.findall('.//w:t', contact_ui._WORD_NS)) for row in rows]
            self.assertFalse(any('إعدادي' in text or 'اعدادي' in text for text in row_text))
            self.assertIn(self.settings.school_name, ''.join(archive.read(name).decode('utf-8')
                          for name in archive.namelist() if name.startswith('word/header') and name.endswith('.xml')))

    def test_secondary_figures_reach_correct_attestation_lot(self):
        from core.models import BulkDailyEntry
        save_bulk_daily_entries([BulkDailyEntry('2026-12-01', 'ftour', 20, 3, 'qualifying')])
        day = get_daily_meals_by_lot_for_month('2026-12')[0]
        self.assertEqual(day['lot902_ftour'], 17)
        self.assertEqual(day['lot901_ftour'], 0)

    def test_document_keeps_nonzero_figures_from_another_cycle(self):
        rows = [DailyContact(date='2026-12-01', meal_type='ftour', collegial_granted=4)]
        self.assertEqual(document_cycles(rows), ['collegial', 'qualifying'])

    def test_secondary_roster_and_monthly_excel_omit_unused_middle_school(self):
        students = [Student(full_name='Student', cycle='الثانوي', id=1)]
        path = Path(self.temp.name) / 'roster.xlsx'
        write_expense_roster_excel(path, self.settings, students, [(2026, 12)],
                                   selected_cycles={'qualifying'})
        book = openpyxl.load_workbook(path)
        self.assertEqual(book.sheetnames, ['تأهيلي'])
        book.close()
        summaries = get_monthly_summaries('2026-12', {})
        path = Path(self.temp.name) / 'monthly.xlsx'
        _write_monthly_summary_excel(path, self.settings, 'December 2026', summaries, '')
        book = openpyxl.load_workbook(path)
        values = [cell.value for row in book.active for cell in row]
        self.assertIn('تأهيلي', values)
        self.assertNotIn('إعدادي', values)
        book.close()
