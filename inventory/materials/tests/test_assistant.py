"""The owners' AI assistant."""

import sqlite3
import tempfile
from io import BytesIO

import anthropic
import httpx2
from pathlib import Path
from types import SimpleNamespace as Block
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.test import TransactionTestCase, override_settings
from openpyxl import Workbook, load_workbook
from PIL import Image

from .. import assistant, assistant_db
from ..assistant_db import run_query
from ..assistant_excel import make_spreadsheet
from ..templatetags.answer_format import answer_html
from ..models import AssistantExchange, Customer, Material, Order, OrderCoilPick


class ReadOnlyDoorTests(TransactionTestCase):
    """TransactionTestCase: the assistant reads through its own connection, so the data must really be saved."""

    def setUp(self):
        self.customer = Customer.objects.create(name='Door Co', email='door@example.com')
        self.coil = Material.objects.create(grade='EN8D', size=8, quantity=1000, legacy_used_weight=100)
        self.order = Order.objects.create(customer=self.customer, quantity=300, grade='EN8D', rate_per_kg=90)
        OrderCoilPick.objects.create(order=self.order, coil=self.coil, weight_allocated=250)

    def test_reads_and_the_views_agree_with_the_app(self):
        _, rows, _ = run_query('SELECT coil_no, used_kg, remaining_kg FROM coil_stock', 10)
        self.assertEqual(rows, [(self.coil.pk, 350, 650)])
        self.assertEqual(float(self.coil.weight_remaining()), 650)
        self.assertEqual(run_query('SELECT rate_per_kg FROM order_prices', 10)[1], [(90,)])

    def test_counting_a_working_table_is_allowed(self):
        sql = 'WITH open AS (SELECT quantity FROM materials_order) SELECT COUNT(*) FROM open'
        self.assertEqual(run_query(sql, 10)[1], [(1,)])

    def test_every_kind_of_change_is_refused(self):
        for sql in ("UPDATE materials_order SET status='cancelled'", 'DELETE FROM materials_order',
                    "INSERT INTO materials_gradeoption (name) VALUES ('X')", 'DROP TABLE materials_order',
                    'CREATE TABLE t (a)', "ATTACH DATABASE ':memory:' AS other", 'PRAGMA query_only = 0',
                    'SELECT 1; DELETE FROM materials_order'):
            with self.subTest(sql=sql), self.assertRaises((sqlite3.Error, sqlite3.Warning)):
                run_query(sql, 10)
        self.assertEqual(Order.objects.get().status, 'pending')

    def test_logins_and_codes_cannot_be_read(self):
        for sql in ('SELECT * FROM auth_user', 'SELECT * FROM django_session',
                    'SELECT code_hash FROM materials_accesscode', 'SELECT sql FROM sqlite_master',
                    'SELECT COUNT(*) FROM auth_user', 'SELECT COUNT(*) FROM sqlite_master',
                    'WITH c AS (SELECT password FROM auth_user) SELECT COUNT(*) FROM c'):
            with self.subTest(sql=sql), self.assertRaises(sqlite3.Error):
                run_query(sql, 10)

    def test_secret_link_tokens_read_as_empty(self):
        columns, rows, _ = run_query('SELECT * FROM materials_customer', 10)
        row = dict(zip(columns, rows[0]))
        self.assertEqual(row['name'], 'Door Co')
        self.assertIsNone(row['quote_token'])
        self.assertIsNone(row['portal_token'])

    def test_long_results_are_cut_and_endless_queries_stopped(self):
        endless = 'WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n) '
        _, rows, truncated = run_query(endless + 'SELECT x FROM n', 3)
        self.assertEqual((len(rows), truncated), (3, True))
        with patch.object(assistant_db, 'TIME_LIMIT_SECONDS', 0.2), self.assertRaises(sqlite3.OperationalError):
            run_query(endless + 'SELECT COUNT(*) FROM n', 3)


def reply(stop_reason, *content):
    usage = Block(input_tokens=10, output_tokens=5, cache_creation_input_tokens=0, cache_read_input_tokens=None)
    return Block(stop_reason=stop_reason, content=list(content), usage=usage)


def wants(sql):
    return reply('tool_use', Block(type='tool_use', id='t1', name='run_query', input={'sql': sql}))


class FakeClaude:
    """Stands in for the API: hands back the scripted replies and keeps what it was sent."""

    def __init__(self, *replies):
        self.replies, self.sent = list(replies), []
        self.beta = Block(messages=self)

    def create(self, **request):
        self.sent.append({**request, 'messages': list(request['messages'])})
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]


class AgentLoopTests(TransactionTestCase):
    def ask(self, *replies, **kwargs):
        self.claude = FakeClaude(*replies)
        with patch.object(assistant, '_client', return_value=self.claude):
            return assistant.ask('How many customers?', **kwargs)

    def test_it_runs_the_lookup_and_sends_the_rows_back(self):
        Customer.objects.create(name='Loop Co')
        result = self.ask(wants('SELECT name FROM materials_customer'),
                          reply('end_turn', Block(type='text', text='One: Loop Co.')),
                          history=[('hello', 'hi')])
        self.assertEqual(result['answer'], 'One: Loop Co.')
        self.assertEqual(result['queries'], [{'sql': 'SELECT name FROM materials_customer', 'rows': 1}])
        self.assertEqual((result['input_tokens'], result['output_tokens']), (20, 10))
        first, second = self.claude.sent
        self.assertEqual(len(first['messages']), 3)                      # the earlier turn, then this question
        sent_back = second['messages'][-1]['content'][0]
        self.assertEqual(sent_back['tool_use_id'], 't1')
        self.assertIn('Loop Co', sent_back['content'])
        self.assertFalse(sent_back['is_error'])

    def test_a_refused_query_is_reported_to_claude_not_run(self):
        result = self.ask(wants('DELETE FROM materials_customer'), reply('end_turn', Block(type='text', text='No.')))
        self.assertTrue(self.claude.sent[1]['messages'][-1]['content'][0]['is_error'])
        self.assertIn('not authorized', result['queries'][0]['error'])

    def test_it_stops_after_the_limit(self):
        result = self.ask(wants('SELECT 1'))
        self.assertEqual(len(self.claude.sent), assistant.MAX_ROUNDS)
        self.assertIn('too many lookups', result['answer'])

    def test_the_briefing_describes_the_tables_without_secrets(self):
        briefing = assistant.schema_text()
        self.assertIn('materials_order:', briefing)
        self.assertIn('view coil_stock:', briefing)
        for secret in ('quote_token', 'portal_token', 'materials_accesscode', 'code_hash'):
            self.assertNotIn(secret, briefing)


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class SpreadsheetTests(TransactionTestCase):
    def test_the_file_holds_the_rows_and_typed_formulas_stay_text(self):
        Customer.objects.create(name='=1+1')
        path, summary = make_spreadsheet('../Customers: all', [
            {'name': 'Who / what', 'sql': 'SELECT name AS "Customer", 7 AS n FROM materials_customer'}])
        self.assertRegex(path, r'^assistant/[0-9a-f]{32}/[A-Za-z0-9 _.-]+\.xlsx$')
        sheet = load_workbook(Path(settings.MEDIA_ROOT) / path).active
        self.assertEqual([[c.value for c in row] for row in sheet.iter_rows()], [['Customer', 'n'], ['=1+1', 7]])
        self.assertEqual(sheet['A2'].data_type, 's')
        self.assertEqual(summary[0]['rows'], 1)

    def test_a_bad_query_leaves_no_file(self):
        before = list(Path(settings.MEDIA_ROOT).rglob('*.xlsx'))
        with self.assertRaises(sqlite3.Error):
            make_spreadsheet('x', [{'name': 'ok', 'sql': 'SELECT 1'}, {'name': 'bad', 'sql': 'SELECT * FROM auth_user'}])
        self.assertEqual(list(Path(settings.MEDIA_ROOT).rglob('*.xlsx')), before)

    def test_claude_is_told_the_counts_not_the_rows(self):
        Customer.objects.create(name='Secret Buyer')
        wanted = Block(type='tool_use', id='t1', name='make_spreadsheet',
                       input={'title': 'c', 'sheets': [{'name': 'c', 'sql': 'SELECT name FROM materials_customer'}]})
        claude = FakeClaude(reply('tool_use', wanted), reply('end_turn', Block(type='text', text='Done.')))
        with patch.object(assistant, '_client', return_value=claude):
            result = assistant.ask('A list of customers')
        sent_back = claude.sent[1]['messages'][-1]['content'][0]['content']
        self.assertIn('"rows": 1', sent_back)
        self.assertNotIn('Secret Buyer', sent_back)
        self.assertEqual(len(result['files']), 1)


@override_settings(ANTHROPIC_API_KEY='test-key')
class AssistantPageTests(TransactionTestCase):
    def setUp(self):
        self.owner = User.objects.create_user('owner', is_staff=True)
        self.client.force_login(self.owner)
        self.url = reverse('assistant')

    def answering(self, **result):
        full = {'answer': '', 'queries': [], 'files': [], 'input_tokens': 1, 'output_tokens': 2, **result}
        return patch.object(assistant, 'ask', return_value=full)

    def test_a_question_is_answered_logged_and_remembered(self):
        with self.answering(answer='<b>12</b>', files=['assistant/abc/Stock.xlsx']):
            page = self.client.post(self.url, {'question': 'How many?'}, follow=True)
        self.assertContains(page, '&lt;b&gt;12&lt;/b&gt;')            # an answer is never run as HTML
        self.assertContains(page, '/media/assistant/abc/Stock.xlsx')
        logged = AssistantExchange.objects.get()
        self.assertEqual((logged.user, logged.question, logged.output_tokens), (self.owner, 'How many?', 2))
        with self.answering(answer='3') as ask:
            self.client.post(self.url, {'question': 'And last month?', 'conversation': logged.conversation})
        ask.assert_called_once_with('And last month?', [('How many?', '<b>12</b>')], ())

    def test_another_owner_does_not_see_or_continue_it(self):
        with self.answering(answer='private answer'):
            self.client.post(self.url, {'question': 'mine'})
        conversation = AssistantExchange.objects.get().conversation
        self.client.force_login(User.objects.create_user('other', is_staff=True))
        self.assertNotContains(self.client.get(self.url, {'c': conversation}), 'private answer')
        with self.answering(answer='x') as ask:
            self.client.post(self.url, {'question': 'again', 'conversation': conversation})
        ask.assert_called_once_with('again', [], ())

    def test_the_side_panels_list_only_your_own_chats_and_files(self):
        with self.answering(answer='ok', files=['assistant/abc/Stock.xlsx']):
            self.client.post(self.url, {'question': 'first of mine'})
        conversation = AssistantExchange.objects.get().conversation
        with self.answering(answer='ok'):
            self.client.post(self.url, {'question': 'a follow up', 'conversation': conversation})
        page = self.client.get(self.url, {'c': 'new'})
        self.assertEqual(page.context['chats'], [(conversation, 'first of mine')])
        self.assertEqual(page.context['recent_files'], [('assistant/abc/Stock.xlsx', 'Stock.xlsx', conversation)])
        self.client.force_login(User.objects.create_user('other', is_staff=True))
        page = self.client.get(self.url)
        self.assertEqual((page.context['chats'], page.context['recent_files']), ([], []))

    def test_a_reply_quotes_your_own_answer_only(self):
        with self.answering(answer='EN8D: 1,500 kg'):
            page = self.client.post(self.url, {'question': 'stock?'}, follow=True)
        self.assertContains(page, 'class="copy"')
        first = AssistantExchange.objects.get()
        with self.answering(answer='ok') as ask:
            self.client.post(self.url, {'question': 'in tonnes', 'conversation': first.conversation, 'reply_to': first.pk})
        self.assertEqual(ask.call_args.args[0], 'Replying to "EN8D: 1,500 kg":\nin tonnes')
        self.client.force_login(User.objects.create_user('other', is_staff=True))
        with self.answering(answer='ok') as ask:
            self.client.post(self.url, {'question': 'show me', 'conversation': first.conversation, 'reply_to': first.pk})
        self.assertEqual(ask.call_args.args[0], 'show me')

    def test_an_api_failure_is_logged_and_shown(self):
        error = anthropic.APIConnectionError(request=httpx2.Request('POST', 'https://example.invalid'))
        with patch.object(assistant, 'ask', side_effect=error), self.assertLogs('materials.views.assistant'):
            page = self.client.post(self.url, {'question': 'Hi'}, follow=True)
        self.assertContains(page, 'could not be reached')
        self.assertIn('APIConnectionError', AssistantExchange.objects.get().error)

    def test_empty_question_or_no_key_calls_nothing(self):
        with patch.object(assistant, 'ask') as ask:
            self.client.post(self.url, {'question': '  '})
            with override_settings(ANTHROPIC_API_KEY=''):
                self.client.post(self.url, {'question': 'Hi'})
                self.assertContains(self.client.get(self.url), 'not set up yet')
        ask.assert_not_called()

    def test_the_log_is_hidden_from_the_assistant_itself(self):
        self.assertNotIn('materials_assistantexchange', assistant.schema_text())


class AnswerTableTests(TransactionTestCase):
    def test_a_table_is_drawn_and_everything_in_it_is_escaped(self):
        html = answer_html('Stock:\n\n| Grade | <i>kg</i> |\n|---|--:|\n| <script>x</script> | 5 |\nDone <b>')
        self.assertIn('<th>&lt;i&gt;kg&lt;/i&gt;</th>', html)
        self.assertIn('<td>&lt;script&gt;x&lt;/script&gt;</td><td>5</td>', html)
        self.assertIn('<div class="text">Done &lt;b&gt;</div>', html)
        self.assertNotIn('---', html)

    def test_a_lone_pipe_line_stays_text(self):
        self.assertNotIn('<table', answer_html('| not a table |\nsecond line'))


@override_settings(ANTHROPIC_API_KEY='test-key', MEDIA_ROOT=tempfile.mkdtemp())
class UploadTests(TransactionTestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_user('owner', is_staff=True))
        self.url = reverse('assistant')

    def post(self, **data):
        full = {'answer': 'ok', 'queries': [], 'files': [], 'input_tokens': 1, 'output_tokens': 1}
        with patch.object(assistant, 'ask', return_value=full) as ask:
            self.client.post(self.url, {'question': 'read it', **data})
        return ask

    def test_a_csv_is_read_and_goes_along_with_the_follow_up(self):
        ask = self.post(file=SimpleUploadedFile('../my list.csv', b'name,kg\nAcme,5'))
        self.assertIn('Acme | 5', ask.call_args.args[2][0]['text'])
        exchange = AssistantExchange.objects.get()
        self.assertRegex(exchange.upload, r'^assistant/[0-9a-f]{32}/my list\.csv$')
        ask = self.post(conversation=exchange.conversation)
        self.assertIn('Acme | 5', ask.call_args.args[2][0]['text'])

    def test_an_excel_file_and_a_photo(self):
        book, sheet = Workbook(), BytesIO()
        book.active.append(['Grade', 'kg'])
        book.active.append(['EN8D', 7])
        book.save(sheet)
        ask = self.post(file=SimpleUploadedFile('s.xlsx', sheet.getvalue()))
        self.assertIn('EN8D | 7', ask.call_args.args[2][0]['text'])
        photo = BytesIO()
        Image.new('RGBA', (3000, 1000)).save(photo, 'PNG')
        ask = self.post(file=SimpleUploadedFile('p.png', photo.getvalue()))
        self.assertEqual(ask.call_args.args[2][1]['source']['media_type'], 'image/jpeg')

    def test_a_wrong_or_damaged_file_asks_nothing(self):
        for name, data in [('a.exe', b'MZ'), ('a.pdf', b'hello'), ('a.xlsx', b'nope'), ('a.png', b'nope'),
                           ('a.csv', b'x' * (10 * 1024 * 1024 + 1))]:
            self.post(file=SimpleUploadedFile(name, data)).assert_not_called()
        self.assertFalse(AssistantExchange.objects.exists())
