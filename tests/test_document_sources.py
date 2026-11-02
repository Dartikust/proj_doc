import unittest

from document_sources import build_document_sources


class DocumentSourcesTests(unittest.TestCase):
    def field(self, result, key):
        return next(field for field in result['fields'] if field['key'] == key)

    def test_five_fields_map_to_original_offsets(self):
        text = ('Договор № 17/26\n«05» октября 2026 года\n'
                'Заказчик ООО «Вектор»\nИсполнитель ООО «Маяк»\n'
                'Стоимость: 150\u00a0000,50 рублей.')
        result = build_document_sources(dict(raw_text=text, number='17/26',
            contract_date_iso='2026-10-05', customer='ООО "Вектор"',
            contractor='ООО «Маяк»', amount='150000.5'))
        self.assertEqual(''.join(segment['text'] for segment in result['segments']), text)
        expected = {'number': '17/26', 'date': '«05» октября 2026',
                    'customer': 'ООО «Вектор»', 'contractor': 'ООО «Маяк»', 'amount': '150\u00a0000,50'}
        for key, original in expected.items():
            match = self.field(result, key)['matches'][0]
            self.assertEqual(text[match['start']:match['end']], original)
            self.assertIn(match['start'], [part['start'] for part in result['segments'] if part['fields']])
        self.assertEqual(self.field(result, 'amount')['matches'][0]['line'], 5)

    def test_dates_and_amount_formats(self):
        for raw in ['05.10.2026', '5/10/2026', '2026-10-05', '5 октября 2026',
                    'пятого октября две тысячи двадцать шестого']:
            result = build_document_sources({'raw_text': raw, 'contract_date': '05.10.2026'})
            self.assertEqual(len(self.field(result, 'date')['matches']), 1, raw)
        for raw in ['1 234,56 руб.', '1\u202f234.56', '1,234.56 USD', '1.234,56 EUR', '1234,56']:
            result = build_document_sources({'raw_text': raw, 'amount': '1234.56'})
            self.assertEqual(len(self.field(result, 'amount')['matches']), 1, raw)

    def test_fully_written_date_with_line_break_and_yo(self):
        text = 'вступает в силу пятнадцатого октября две\nтысячи двадцать четвертого года.'
        result = build_document_sources({'raw_text': text, 'contract_date_iso': '2024-10-15'})
        match = self.field(result, 'date')['matches'][0]
        self.assertEqual(text[match['start']:match['end']], 'пятнадцатого октября две\nтысячи двадцать четвертого')

    def test_no_match_is_not_invented(self):
        result = build_document_sources({'raw_text': 'Договор № 117\nСумма 1500000\nДата 01.10.2026',
                                         'number': '17', 'amount': '150000', 'customer': 'ООО Вымысел'})
        for key in ['number', 'amount', 'customer']:
            self.assertEqual(self.field(result, key)['matches'], [])
        date_result = build_document_sources({'raw_text': '01.10.2026', 'amount': '2026'})
        self.assertEqual(self.field(date_result, 'amount')['matches'], [])

    def test_overlaps_repeats_and_shared_parties(self):
        text = 'ООО «Альфа»\nООО «Альфа»\n№ 12/26'
        result = build_document_sources({'raw_text': text, 'number': '12',
            'customer': 'ООО «Альфа»', 'contractor': 'ООО «Альфа»'})
        self.assertEqual(len(self.field(result, 'customer')['matches']), 2)
        both = [p for p in result['segments'] if p['fields'] == ['customer', 'contractor']]
        self.assertEqual(len(both), 2)
        self.assertEqual(''.join(p['text'] for p in result['segments']), text)

    def test_whitespace_soft_hyphen_and_html_remain_intact(self):
        text = 'Заказчик: ООО\n  «Век\u00adтор»\n<script>alert(1)</script>'
        result = build_document_sources({'raw_text': text, 'customer': 'ООО «Вектор»'})
        match = self.field(result, 'customer')['matches'][0]
        self.assertEqual(text[match['start']:match['end']], 'ООО\n  «Век\u00adтор»')
        self.assertEqual(''.join(p['text'] for p in result['segments']), text)

    def test_empty_missing_zero_and_invalid(self):
        result = build_document_sources({'raw_text': 'Сумма 0 рублей', 'amount': 0})
        self.assertEqual(self.field(result, 'amount')['value'], 0)
        self.assertEqual(len(self.field(result, 'amount')['matches']), 1)
        for contract in [{}, {'raw_text': None}, {'raw_text': 'text', 'amount': 'not numeric', 'contract_date': 'bad'}]:
            result = build_document_sources(contract)
            self.assertTrue(all(not field['matches'] for field in result['fields']))


if __name__ == '__main__':
    unittest.main()
