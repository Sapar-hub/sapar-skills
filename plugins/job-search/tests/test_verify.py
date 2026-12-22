"""python3 -m unittest discover -s plugins/job-search/tests"""
import sys, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/job-apply/scripts"))
import verify


def run(fields, snap, text=""):
    return verify.check({"fields": fields}, verify.parse(snap), text)


CITY = [{"label": "Город", "value": "Москва"}]
PHONE = [{"label": "Телефон", "value": "+7 900 000-00-01"}]
JOB = [{"label": "Форма занятости", "select": "Полная занятость"}]
PDF = [{"label": "Резюме", "upload": "/x/Иванов_DS.pdf"}]


class City(unittest.TestCase):
    def test_suggest_forms(self):
        for v in ("Москва", "Россия, г Москва", "Москва (Москва)", "г. Москва"):
            self.assertEqual(run(CITY, f'e1 combobox "Город" value="{v}"'), [], v)

    def test_other_place(self):
        for v in ("Московский", "Россия, Тверская обл, д Москва", "Россия", "Тверь"):
            self.assertEqual(len(run(CITY, f'e1 combobox "Город" value="{v}"')), 2, v)

    def test_only_city_fields(self):
        self.assertTrue(run(CITY, 'e1 text "Комментарий" value="Россия, г Москва"'))
        self.assertTrue(run([{"label": "Имя", "value": "Иван"}], 'e1 text "Имя" value="Иван г"'))


class PhoneCode(unittest.TestCase):
    def test_code_in_own_list(self):
        self.assertEqual(run(PHONE, 'e1 combobox "" value="+7"\ne2 text "Номер" value="(900)000-00-01"'), [])

    def test_wrong_code_or_number(self):
        self.assertTrue(run(PHONE, 'e1 combobox "" value="+993"\ne2 text "Номер" value="(900)000-00-01"'))
        self.assertTrue(run(PHONE, 'e1 combobox "" value="+7"\ne2 text "Номер" value="(900)000-00-02"'))
        self.assertTrue(run(CITY, 'e1 combobox "" value="+7"\ne2 text "Город" value="Москва"'))


class Select(unittest.TestCase):
    def test_choice_in_label(self):
        self.assertEqual(run(JOB, 'e1 combobox "Форма занятости Форма занятости Полная занятость"'), [])

    def test_wrong_choice(self):
        for v in ("Частичная занятость", "Не полная занятость"):
            self.assertTrue(run(JOB, f'e1 combobox "Форма занятости Форма занятости {v}"'), v)


class File(unittest.TestCase):
    def test_split_name(self):
        self.assertEqual(run(PDF, "", "Резюме\nИванов_DS\n.pdf\n88 КБ"), [])

    def test_missing(self):
        self.assertTrue(run(PDF, "", "Выберите файл"))


if __name__ == "__main__":
    unittest.main()
