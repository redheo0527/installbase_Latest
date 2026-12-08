import json
import re
import shutil
import tempfile
from datetime import timedelta
from io import BytesIO

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from . import tests as _otp_login  # noqa: F401  tests.py가 force_login을 OTP 검증 로그인으로 바꿔 둔다
from .models import KBAttachment, KBNotebook, KBPage, KBSection

TMP_ROOT = tempfile.mkdtemp(prefix='kbtest-')


def png_bytes():
    buf = BytesIO()
    Image.new('RGB', (4, 4), 'red').save(buf, 'PNG')
    return buf.getvalue()


def doc(*blocks):
    return {'type': 'doc', 'content': list(blocks)}


def para(text):
    return {'type': 'paragraph', 'content': [{'type': 'text', 'text': text}]}


@override_settings(KB_PRIVATE_ROOT=TMP_ROOT)
class KBTestBase(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_ROOT, ignore_errors=True)

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user('kb-user', password='x', last_name='허', first_name='정수')
        self.other = User.objects.create_user('kb-other', password='x')
        self.admin = User.objects.create_user('kb-admin', password='x', is_staff=True)
        self.nb = KBNotebook.objects.create(name='장애 사례', color='red')
        self.sec = KBSection.objects.create(notebook=self.nb, name='ONTAP')
        self.page = KBPage.objects.create(section=self.sec, title='OKM 복구', author=self.user, body=doc(para('처음')))
        self.client.force_login(self.user)

    def save(self, page=None, **data):
        page = page or self.page
        data.setdefault('rev', KBPage.objects.get(pk=page.pk).rev)
        return self.client.post(reverse('kb_page_save', args=[page.pk]), json.dumps(data), content_type='application/json')


class KBAccessTests(KBTestBase):
    def test_login_required_everywhere(self):
        self.client.logout()
        for url in (reverse('kb_home'), reverse('kb_page', args=[self.page.pk])):
            self.assertEqual(self.client.get(url).status_code, 302)
        self.assertEqual(self.save(title='x').status_code, 302)

    def test_home_opens_first_page_and_page_renders_layout(self):
        self.assertRedirects(self.client.get(reverse('kb_home')), reverse('kb_page', args=[self.page.pk]))
        html = self.client.get(reverse('kb_page', args=[self.page.pk])).content.decode()
        for text in ('Knowledge Base', '장애 사례', 'ONTAP', 'OKM 복구', '새 페이지', '공유', '첨부파일', '수정 이력'):
            self.assertIn(text, html)

    def test_sidebar_menu_follows_contract_expiry_and_is_current(self):
        html = self.client.get(reverse('kb_page', args=[self.page.pk])).content.decode()
        kb = html.index('href="/kb/"')
        self.assertLess(html.index('href="/reports/contracts/"'), kb)
        self.assertTrue(html[kb:kb + 40].startswith('href="/kb/" aria-current="page"'))

    def test_tree_is_folded_except_current_page_and_shows_counts(self):
        nb2 = KBNotebook.objects.create(name='설치 가이드', color='blue')
        sec2 = KBSection.objects.create(notebook=nb2, name='AFF')
        KBSection.objects.create(notebook=nb2, name='빈 섹션')
        KBPage.objects.create(section=sec2, title='랙 설치', author=self.user, body=doc(para('x')))
        html = self.client.get(reverse('kb_page', args=[self.page.pk])).content.decode()

        def fold(target):
            button = re.search(r'<button type="button" class="kb-fold" aria-controls="%s" aria-expanded="(\w+)">.*?<span class="kb-count">\((\d+)\)</span>' % target, html, re.S)
            ul = re.search(r'<ul id="%s"[^>]*>' % target, html)
            return button.group(1), button.group(2), 'hidden' in ul.group(0)

        self.assertEqual(fold(f'kbNb{self.nb.pk}'), ('true', '1', False))  # 지금 페이지가 있는 곳만 펼친다
        self.assertEqual(fold(f'kbSec{self.sec.pk}'), ('true', '1', False))
        self.assertEqual(fold(f'kbNb{nb2.pk}'), ('false', '2', True))  # 노트북은 섹션 수
        self.assertEqual(fold(f'kbSec{sec2.pk}'), ('false', '1', True))  # 섹션은 페이지 수

    def test_deleted_page_is_hidden(self):
        self.client.post(reverse('kb_page_delete', args=[self.page.pk]))
        self.assertEqual(self.client.get(reverse('kb_page', args=[self.page.pk])).status_code, 404)


class KBSaveTests(KBTestBase):
    def test_autosave_updates_fields_and_search_text(self):
        res = self.save(title=' 새 제목 ', body=doc(para('증상 설명'), {'type': 'codeBlock', 'content': [{'type': 'text', 'text': 'security key-manager onboard sync'}]}),
                        tags=['OKM', ' ONTAP 9.13.1 ', 'OKM', ''], status='monitoring')
        self.assertEqual(res.status_code, 200, res.content)
        page = KBPage.objects.get(pk=self.page.pk)
        self.assertEqual((page.title, page.tags, page.status, page.rev), ('새 제목', ['OKM', 'ONTAP 9.13.1'], 'monitoring', 1))
        self.assertIn('onboard sync', page.body_text)
        self.assertEqual(res.json()['rev'], 1)

    def test_stale_rev_is_rejected_without_overwriting(self):
        self.save(title='A')
        res = self.save(title='B', rev=0)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(KBPage.objects.get(pk=self.page.pk).title, 'A')

    def test_rejects_unknown_nodes_bad_image_src_and_script_links(self):
        bad = [
            doc({'type': 'iframe'}),
            doc({'type': 'image', 'attrs': {'src': 'https://evil.example/x.png'}}),
            doc({'type': 'paragraph', 'content': [{'type': 'text', 'text': 'x', 'marks': [{'type': 'link', 'attrs': {'href': 'javascript:alert(1)'}}]}]}),
            doc({'type': 'callout', 'attrs': {'kind': 'evil'}, 'content': [para('x')]}),
        ]
        for body in bad:
            self.assertEqual(self.save(body=body).status_code, 400, body)
        self.assertEqual(self.save(status='nope').status_code, 400)
        self.assertEqual(self.save(title='').status_code, 400)

    def test_allows_callouts_images_from_kb_and_strips_unknown_attrs(self):
        body = doc({'type': 'calloutRow', 'content': [
            {'type': 'callout', 'attrs': {'kind': k, 'onclick': 'x'}, 'content': [para(k)]} for k in ('symptom', 'cause', 'action')]},
            {'type': 'image', 'attrs': {'src': '/kb/files/3/', 'alt': 'a', 'style': 'x'}})
        self.assertEqual(self.save(body=body).status_code, 200)
        saved = KBPage.objects.get(pk=self.page.pk).body
        self.assertEqual(saved['content'][0]['content'][0]['attrs'], {'kind': 'symptom'})
        self.assertEqual(saved['content'][1]['attrs'], {'src': '/kb/files/3/', 'alt': 'a'})

    def test_tables_keep_spans_and_column_widths_and_are_searchable(self):
        cell = lambda kind, text, **attrs: {'type': kind, 'attrs': {'colspan': 1, 'rowspan': 1, 'colwidth': None, **attrs}, 'content': [para(text)]}
        table = {'type': 'table', 'content': [
            {'type': 'tableRow', 'content': [cell('tableHeader', '포트', colwidth=[120]), cell('tableHeader', '속도')]},
            {'type': 'tableRow', 'content': [cell('tableCell', 'e0a'), cell('tableCell', '25G', onclick='x')]}]}
        self.assertEqual(self.save(body=doc(table)).status_code, 200)
        page = KBPage.objects.get(pk=self.page.pk)
        rows = page.body['content'][0]['content']
        self.assertEqual(rows[0]['content'][0]['attrs'], {'colspan': 1, 'rowspan': 1, 'colwidth': [120]})
        self.assertEqual(rows[1]['content'][1]['attrs'], {'colspan': 1, 'rowspan': 1})
        self.assertIn('25G', page.body_text)

    def test_rejects_bad_table_cell_attrs(self):
        bad = {'type': 'table', 'content': [{'type': 'tableRow', 'content': [
            {'type': 'tableCell', 'attrs': {'colwidth': ['javascript:x']}, 'content': [para('x')]}]}]}
        self.assertEqual(self.save(body=doc(bad)).status_code, 400)
        huge = {'type': 'table', 'content': [{'type': 'tableRow', 'content': [
            {'type': 'tableCell', 'attrs': {'colspan': 999}, 'content': [para('x')]}]}]}
        self.assertEqual(self.save(body=doc(huge)).status_code, 400)

    def test_history_merges_same_user_within_ten_minutes(self):
        self.assertEqual(self.page.history.count(), 1)  # 생성
        self.save(title='1')
        self.save(title='2')
        self.assertEqual(self.page.history.count(), 2)
        last = self.page.history.first()
        last.history_date -= timedelta(minutes=11)
        last.save()
        self.save(title='3')
        self.assertEqual(self.page.history.count(), 3)
        self.client.force_login(self.other)
        self.save(title='4')
        self.assertEqual(self.page.history.count(), 4)
        self.assertEqual(self.page.history.first().history_user, self.other)

    def test_unchanged_save_adds_no_history(self):
        self.save(title='OKM 복구')
        self.assertEqual(self.page.history.count(), 1)


class KBUploadTests(KBTestBase):
    def upload(self, name, content, inline='0'):
        return self.client.post(reverse('kb_upload', args=[self.page.pk]), {'file': SimpleUploadedFile(name, content), 'inline': inline})

    def test_pasted_image_is_private_and_served_to_logged_in_users(self):
        res = self.upload('screenshot.png', png_bytes(), inline='1')
        self.assertEqual(res.status_code, 200, res.content)
        att = KBAttachment.objects.get()
        self.assertTrue(att.inline)
        self.assertEqual(res.json()['url'], f'/kb/files/{att.pk}/')
        self.assertNotIn('/media/', att.file.path)
        got = self.client.get(res.json()['url'])
        self.assertEqual((got.status_code, got['Content-Type'], got['X-Content-Type-Options']), (200, 'image/png', 'nosniff'))
        self.client.logout()
        self.assertEqual(self.client.get(res.json()['url']).status_code, 302)

    def test_rejects_bad_type_fake_image_and_oversize(self):
        self.assertEqual(self.upload('x.svg', b'<svg onload=alert(1)>').status_code, 400)
        self.assertEqual(self.upload('x.html', b'<b>').status_code, 400)
        self.assertEqual(self.upload('x.png', b'not an image').status_code, 400)
        with override_settings(KB_MAX_UPLOAD_BYTES=10):
            self.assertEqual(self.upload('a.txt', b'x' * 11).status_code, 400)
        self.assertEqual(KBAttachment.objects.count(), 0)

    def test_log_file_downloads_as_attachment_and_can_be_deleted_by_uploader(self):
        res = self.upload('ems.log', b'log line')
        att = KBAttachment.objects.get()
        got = self.client.get(res.json()['url'])
        self.assertIn('attachment', got['Content-Disposition'])
        self.assertEqual(got['Content-Type'], 'text/plain; charset=utf-8')
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(reverse('kb_attachment_delete', args=[att.pk])).status_code, 403)
        self.client.force_login(self.user)
        self.assertEqual(self.client.post(reverse('kb_attachment_delete', args=[att.pk])).status_code, 200)
        self.assertFalse(KBAttachment.objects.exists())


class KBPermissionTests(KBTestBase):
    def test_page_delete_only_author_or_admin(self):
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(reverse('kb_page_delete', args=[self.page.pk])).status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(reverse('kb_page_delete', args=[self.page.pk])).status_code, 302)
        self.assertIsNotNone(KBPage.objects.get(pk=self.page.pk).deleted_at)

    def test_any_user_creates_page_in_section(self):
        self.client.force_login(self.other)
        res = self.client.post(reverse('kb_page_create'), {'section': self.sec.pk})
        page = KBPage.objects.latest('id')
        self.assertRedirects(res, reverse('kb_page', args=[page.pk]))
        self.assertEqual((page.author, page.section, page.title), (self.other, self.sec, '제목 없음'))

    def test_notebook_and_section_management_is_admin_only(self):
        url = reverse('kb_notebook_save')
        self.assertEqual(self.client.post(url, {'name': 'X'}).status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(url, {'name': '설치 가이드', 'color': 'blue'}).status_code, 302)
        nb = KBNotebook.objects.get(name='설치 가이드')
        self.client.post(reverse('kb_section_save'), {'notebook': nb.pk, 'name': 'AFX'})
        self.assertTrue(KBSection.objects.filter(notebook=nb, name='AFX').exists())

    def test_non_empty_notebook_or_section_cannot_be_deleted(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(reverse('kb_section_delete', args=[self.sec.pk])).status_code, 400)
        self.assertEqual(self.client.post(reverse('kb_notebook_delete', args=[self.nb.pk])).status_code, 400)
        empty = KBSection.objects.create(notebook=self.nb, name='빈 섹션')
        self.assertEqual(self.client.post(reverse('kb_section_delete', args=[empty.pk])).status_code, 302)

    def test_reorder_pages_by_anyone_sections_by_admin(self):
        p2 = KBPage.objects.create(section=self.sec, title='둘째', author=self.other)
        other_sec = KBSection.objects.create(notebook=self.nb, name='하드웨어')
        url = reverse('kb_reorder')
        res = self.client.post(url, json.dumps({'kind': 'page', 'parent': other_sec.pk, 'ids': [p2.pk, self.page.pk]}), content_type='application/json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(list(other_sec.pages.values_list('id', flat=True)), [p2.pk, self.page.pk])
        res = self.client.post(url, json.dumps({'kind': 'section', 'parent': self.nb.pk, 'ids': [other_sec.pk, self.sec.pk]}), content_type='application/json')
        self.assertEqual(res.status_code, 403)
        self.client.force_login(self.admin)
        self.client.post(url, json.dumps({'kind': 'section', 'parent': self.nb.pk, 'ids': [other_sec.pk, self.sec.pk]}), content_type='application/json')
        self.assertEqual(list(self.nb.sections.values_list('id', flat=True)), [other_sec.pk, self.sec.pk])


class KBSearchTests(KBTestBase):
    def search(self, q, scope=''):
        return self.client.get(reverse('kb_search'), {'q': q, 'scope': scope}).content.decode()

    def test_global_search_no_longer_includes_kb(self):
        self.save(body=doc(para('Giveback 거부됨')))
        self.assertNotIn('OKM 복구', self.client.get(reverse('global_search'), {'q': 'Giveback'}).content.decode())

    def test_kb_search_finds_title_body_tags_with_all_words_and_skips_deleted(self):
        self.save(body=doc(para('Giveback 거부됨, 노드 재부팅 후 해결')), tags=['okm'])
        html = self.search('giveback 재부팅')
        self.assertIn('OKM 복구', html)
        self.assertIn('<mark>Giveback</mark>', html)
        self.assertIn('OKM 복구', self.search('okm'))  # 태그·제목
        self.assertNotIn(reverse('kb_page', args=[self.page.pk]), self.search('giveback 없는단어'))
        KBPage.objects.filter(pk=self.page.pk).update(deleted_at='2026-01-01T00:00:00Z')
        self.assertNotIn(reverse('kb_page', args=[self.page.pk]), self.search('giveback'))

    def test_kb_search_scope_by_notebook_and_section(self):
        other_nb = KBNotebook.objects.create(name='작업 절차', color='blue')
        other_sec = KBSection.objects.create(notebook=other_nb, name='업그레이드')
        other = KBPage.objects.create(section=other_sec, title='OKM 키 백업', author=self.user)
        link, other_link = reverse('kb_page', args=[self.page.pk]), reverse('kb_page', args=[other.pk])
        html = self.search('OKM')
        self.assertIn(link, html); self.assertIn(other_link, html)
        html = self.search('OKM', f'nb-{other_nb.pk}')
        self.assertNotIn(link, html); self.assertIn(other_link, html)
        html = self.search('OKM', f'sec-{self.sec.pk}')
        self.assertIn(link, html); self.assertNotIn(other_link, html)
        self.assertIn(f'value="sec-{self.sec.pk}" selected', html)

    def test_kb_page_has_search_box(self):
        self.assertIn('action="/kb/search/"', self.client.get(reverse('kb_page', args=[self.page.pk])).content.decode())