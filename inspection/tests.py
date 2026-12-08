"""정기점검 — 모델·점검 대상 계산·점검 현황·리포트 작성(장비 검색)."""
import datetime
import json
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse

from installbase.models import Customer, IDCLocation, InstallBase, Product

from . import targets as T
from .models import CheckItem, Inspection
from .storage import inspection_storage

TODAY = datetime.date(2026, 12, 4)


def _png(size=(300, 120), stroke=True):
    import io
    from PIL import Image, ImageDraw
    im = Image.new('RGB', size, 'white')
    if stroke:
        ImageDraw.Draw(im).line([(20, 90), (90, 20), (160, 95), (280, 30)], fill=(60, 60, 60), width=3)
    buf = io.BytesIO()
    im.save(buf, 'PNG')
    return buf.getvalue()


# 하루 한 번 재로그인은 installbase 테스트에서 본다. 여기서는 날짜를 고정(mock)해도 로그아웃되지 않게 뺀다.
@override_settings(MIDDLEWARE=[m for m in settings.MIDDLEWARE if not m.endswith('DailyReloginMiddleware')])
class InspectionTestBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username='engineer', first_name='엔지', last_name='김')
        cls.cust = Customer.objects.create(name='현대오토에버')
        cls.other = Customer.objects.create(name='한빛데이터')
        idc = IDCLocation.objects.create(customer=cls.cust, name='북미 IDC', country='KR')
        cls.model = Product.objects.create(device_type='controller', lineup='AFF', model_name='AFF A400', unit_height=2, max_disk_count=24)

        def ib(customer, cluster, s1, cycle='monthly', service='북미 HCloud', **kw):
            row = InstallBase.objects.create(
                customer=customer, product=cls.model, idc_location=idc if customer == cls.cust else None, location='x',
                cluster_name=cluster, serial_number_1=s1, serial_number_2=s1 + 'B', service_name=service, project='p',
                ontap_version='9.14.1', install_date=datetime.date(2025, 1, 1), periodic_inspection=cycle,
                cluster_mgmt_ip='cluster_mgmt : 192.0.2.151', **kw)
            row.assigned_engineers.add(cls.user)
            return row
        cls.a1 = ib(cls.cust, 'us101-prd-01', '952207003430')
        cls.a2 = ib(cls.cust, 'us101-prd-01', '952207003389')  # 같은 클러스터의 두 번째 HA 페어
        cls.b1 = ib(cls.cust, 'us102-prd-01', '952350000314')
        cls.q1 = ib(cls.other, 'hb-ontap-c01', '721942000118', cycle='quarter', service='가산 IDC')
        cls.n1 = ib(cls.other, 'hb-ontap-dr01', '721955000301', cycle='none', service='대전 DR')
        cls.gone = ib(cls.cust, 'deleted-01', '999', deleted_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc))

    def setUp(self):
        from django_otp import DEVICE_ID_SESSION_KEY
        from django_otp.plugins.otp_static.models import StaticDevice
        self.client.force_login(self.user)
        session = self.client.session  # 이 앱만 돌릴 때도 OTP 검증을 마친 세션으로 만든다
        session[DEVICE_ID_SESSION_KEY] = StaticDevice.objects.get_or_create(user=self.user, name='test')[0].persistent_id
        session.save()
        # 서명본·서명 파일은 테스트마다 임시 폴더에(LazyObject를 다시 만들게 비운다)
        import tempfile
        from django.utils.functional import empty
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        inspection_storage._wrapped = empty
        ctx = override_settings(INSPECTION_PRIVATE_ROOT=self.tmp.name)
        ctx.enable()
        self.addCleanup(ctx.disable)
        self.addCleanup(setattr, inspection_storage, '_wrapped', empty)

    def give_signature(self, user=None):
        from django.core.files.base import ContentFile
        from .models import EngineerSignature
        sig = EngineerSignature(user=user or self.user)
        sig.image.save('s.png', ContentFile(_png()), save=False)
        sig.save()
        return sig


class ModelTests(InspectionTestBase):
    def test_seventeen_check_items_without_capacity(self):
        self.assertEqual(CheckItem.objects.count(), 17)
        self.assertEqual(set(CheckItem.objects.values_list('category', flat=True)), {'hw', 'cluster', 'net', 'dp', 'sys'})  # 용량은 '용량 사용량 주의'로
        self.assertEqual(list(CheckItem.objects.values_list('order', flat=True)), list(range(1, 18)))
        names = list(CheckItem.objects.values_list('name', flat=True))
        self.assertNotIn('클러스터 링', names)
        self.assertEqual(names[names.index('ifgrp') + 1], '네트워크 포트 CRC 에러')
        self.assertEqual(CheckItem.objects.get(name='ONTAP 버전').criteria, 'EOVS(버전 지원 종료) 전 버전')

    def test_doc_no_unique_only_when_set(self):
        make = lambda doc_no: Inspection.objects.create(title='t', doc_no=doc_no)
        make(''), make('')
        make('ETS-PM-202612-001')
        with self.assertRaises(IntegrityError), transaction.atomic():
            make('ETS-PM-202612-001')

    def test_files_are_stored_outside_public_media(self):
        self.assertEqual(inspection_storage.location, str(settings.INSPECTION_PRIVATE_ROOT))
        self.assertFalse(str(inspection_storage.location).startswith(str(settings.MEDIA_ROOT)))


class TargetTests(InspectionTestBase):
    def test_periods(self):
        self.assertEqual(T.period_start('quarter', datetime.date(2026, 12, 4)), datetime.date(2026, 10, 1))
        self.assertEqual(T.period_end('quarter', datetime.date(2026, 10, 1)), datetime.date(2026, 12, 31))
        self.assertEqual(T.period_start('half', datetime.date(2026, 5, 9)), datetime.date(2026, 1, 1))
        self.assertEqual(T.period_end('monthly', datetime.date(2027, 2, 1)), datetime.date(2027, 2, 28))
        self.assertEqual(T.period_label('half', datetime.date(2026, 7, 1)), '2026년 하반기')

    def test_regular_clusters_follow_device_cycle(self):
        got = [(c['customer'].name, c['name'], c['cycle'], c['rep_id']) for c in T.regular_clusters()]
        self.assertEqual(got, [('한빛데이터', 'hb-ontap-c01', 'quarter', self.q1.pk),
                               ('현대오토에버', 'us101-prd-01', 'monthly', self.a1.pk), ('현대오토에버', 'us102-prd-01', 'monthly', self.b1.pk)])

    def test_search_groups_ha_pairs_into_one_cluster(self):
        found, total = T.search_clusters(q='952207003389')  # 두 번째 HA 페어 시리얼로 찾아도 클러스터 전체
        self.assertEqual(total, 1)
        self.assertEqual(found[0]['id'], self.a1.pk)
        self.assertEqual(found[0]['nodes'], 4)
        self.assertEqual(found[0]['mgmt_ip'], '192.0.2.151')
        self.assertEqual(T.mgmt_ip([mock.Mock(cluster_mgmt_ip='198.51.100.101/24')]), '198.51.100.101')
        self.assertEqual(T.mgmt_ip([mock.Mock(cluster_mgmt_ip='100.100.150.35 (cluster_mgmt : )')]), '100.100.150.35')
        self.assertEqual(T.search_clusters(q='deleted')[1], 0)  # 삭제 장비 제외
        self.assertEqual(T.search_clusters(customer_id=self.other.pk)[1], 2)  # 정기점검 비대상도 직접 추가할 수 있다


@mock.patch('django.utils.timezone.localdate', return_value=TODAY)
class ScreenTests(InspectionTestBase):
    def test_home_lists_clusters_folded_by_customer(self, _):
        html = self.client.get(reverse('inspection_home')).content.decode()
        self.assertIn('2026년 12월 월 점검', html)
        self.assertIn('2026년 4분기 분기 점검', html)
        self.assertNotIn('반기 점검<em>', html)
        self.assertIn('<b>us101-prd-01</b>', html)  # 서비스가 아니라 클러스터 행
        self.assertIn('대상 2', html)
        self.assertIn('미완료 2', html)
        self.assertIn('aria-expanded="false"', html)  # 기본은 접힘
        self.assertNotIn('D-', html)
        self.assertIn('href="/inspection/"', html)

    def test_only_clusters_within_contract_period_are_due(self, _):
        D = datetime.date
        names = lambda month='2026-12': sorted(row['name'] for card in self.client.get(reverse('inspection_home'), {'m': month}).context['cards']
                                               for g in card['customers'] for row in g['rows'])
        # 유지보수 시작일이 아직 안 왔어도 지금 대상(us101), 유지보수 종료일이 지나면 빠진다(us102는 2026-11까지)
        InstallBase.objects.filter(cluster_name='us101-prd-01').update(maintenance_start=D(2027, 1, 1), maintenance_end=D(2027, 12, 31), contract_end_date=D(2030, 1, 1))
        InstallBase.objects.filter(pk=self.b1.pk).update(maintenance_start=D(2025, 1, 1), maintenance_end=D(2026, 11, 30))
        # 유지보수 종료일이 없으면 백계약 종료일까지: hb-ontap-c01(분기)은 2026-10-15까지 → 4분기와 겹쳐 대상
        InstallBase.objects.filter(pk=self.q1.pk).update(contract_end_date=D(2026, 10, 15))
        self.assertEqual(names(), ['hb-ontap-c01', 'us101-prd-01'])
        self.assertEqual(names('2027-01'), ['us101-prd-01'])
        self.assertEqual(names('2026-11'), ['hb-ontap-c01', 'us101-prd-01', 'us102-prd-01'])
        InstallBase.objects.filter(pk=self.b1.pk).update(maintenance_end=None, contract_end_date=D(2026, 12, 15))
        self.assertEqual(names(), ['hb-ontap-c01', 'us101-prd-01', 'us102-prd-01'])

    def test_only_my_clusters(self, _):
        other = get_user_model().objects.create_user(username='other')
        self.q1.assigned_engineers.set([other])  # 분기 점검 hb-ontap-c01은 다른 사람 담당
        r = self.client.get(reverse('inspection_home') + '?me=1')
        names = [row['name'] for card in r.context['cards'] for g in card['customers'] for row in g['rows']]
        self.assertEqual(sorted(names), ['us101-prd-01', 'us102-prd-01'])
        self.assertEqual(r.context['kpi']['total'], 2)
        self.assertContains(r, '✓ 내 담당만')
        self.assertContains(r, 'f=todo&amp;me=1')
        self.assertEqual(self.client.get(reverse('inspection_home')).context['kpi']['total'], 3)
        for row in InstallBase.objects.all():
            row.assigned_engineers.remove(self.user)
        self.assertContains(self.client.get(reverse('inspection_home') + '?me=1'), '내가 담당 엔지니어로 지정된 정기점검 장비가 없습니다')

    def test_overdue_month_counts_late_from_2027_only(self, _):
        r = self.client.get(reverse('inspection_home') + '?m=2026-11')
        self.assertEqual(r.context['kpi']['late'], 0)  # 2026년분은 지연으로 세지 않는다
        with mock.patch('django.utils.timezone.localdate', return_value=datetime.date(2027, 3, 4)):
            r = self.client.get(reverse('inspection_home') + '?m=2027-02')
        self.assertEqual(r.context['kpi']['late'], 2)  # 2월 월 점검 2개 클러스터가 지남(분기는 아직 1분기)

    def test_create_from_cluster_row_then_done_and_signed_show_lit(self, _):
        data = {'cluster': self.a1.pk, 'cycle': 'monthly', 'period': '2026-12-01'}
        r = self.client.post(reverse('inspection_create'), data)
        insp = Inspection.objects.get()
        self.assertRedirects(r, reverse('inspection_edit', args=[insp.pk]), fetch_redirect_response=False)
        self.assertEqual((insp.title, insp.author, insp.customer, insp.service_name), ('북미 HCloud', self.user, self.cust, '북미 HCloud'))
        self.assertEqual([c.name for c in insp.clusters.all()], ['us101-prd-01'])
        self.assertEqual(len(insp.clusters.first().ha_pairs), 2)
        self.client.post(reverse('inspection_create'), data)
        self.assertEqual(Inspection.objects.count(), 1)  # 같은 기간에 이 클러스터가 든 리포트가 있으면 이어서 작성
        self.assertIn('계속 작성', self.client.get(reverse('inspection_home')).content.decode())
        insp.status = Inspection.SIGNED
        insp.save()
        html = self.client.get(reverse('inspection_home') + '?f=all&c=%d' % self.cust.pk).content.decode()
        self.assertIn('pm-lamp ins on', html)
        self.assertIn('pm-lamp sig on', html)
        self.assertIn('완료 1', html)

    def test_free_report_counts_when_inspected_in_period(self, _):
        insp = Inspection.objects.create(title='직접', inspected_at=datetime.date(2026, 12, 2), status=Inspection.DONE)
        insp.clusters.create(name='us102-prd-01', customer='현대오토에버')
        r = self.client.get(reverse('inspection_home'))
        self.assertEqual((r.context['kpi']['done'], r.context['kpi']['nosign']), (1, 1))

    def test_free_report_add_any_device_and_save(self, _):
        self.client.post(reverse('inspection_create'))
        insp = Inspection.objects.get()
        self.assertEqual(insp.cycle, '')
        self.assertEqual(self.client.get(reverse('inspection_edit', args=[insp.pk])).status_code, 200)
        found = self.client.get(reverse('inspection_api_devices'), {'q': 'hb-ontap'}).json()
        self.assertEqual(found['total'], 2)
        ids = [c['id'] for c in found['results']]
        r = self.client.post(reverse('inspection_save', args=[insp.pk]), json.dumps({'title': '임시 리포트', 'date': '2026-12-03', 'clusters': ids}), content_type='application/json')
        self.assertEqual([c['name'] for c in r.json()['clusters']], ['hb-ontap-c01', 'hb-ontap-dr01'])
        r = self.client.post(reverse('inspection_save', args=[insp.pk]), json.dumps({'title': '임시 리포트', 'date': '', 'clusters': ids[1:]}), content_type='application/json')
        self.assertEqual([c['name'] for c in r.json()['clusters'] if not c['excluded']], ['hb-ontap-dr01'])
        insp.refresh_from_db()
        self.assertEqual((insp.title, insp.inspected_at), ('임시 리포트', None))

    def test_save_rejects_bad_input_and_locked(self, _):
        insp = Inspection.objects.create(title='t')
        url = reverse('inspection_save', args=[insp.pk])
        self.assertEqual(self.client.post(url, json.dumps({'title': '', 'clusters': []}), content_type='application/json').status_code, 200)  # 제목은 점검 완료 때 막는다
        self.assertEqual(self.client.post(url, 'not json', content_type='application/json').status_code, 400)
        insp.locked = True
        insp.save()
        self.assertEqual(self.client.post(url, json.dumps({'title': 'x', 'clusters': []}), content_type='application/json').status_code, 409)

    def test_bottom_list_shows_drafts_and_deletes(self, _):
        free = Inspection.objects.create(title='직접 완료', status=Inspection.DONE, doc_no='ETS-PM-202612-001')
        draft = Inspection.objects.create(title='행에서 작성중', customer=self.cust, cycle='monthly', period=datetime.date(2026, 10, 1))
        sent = Inspection.objects.create(title='발송함', status=Inspection.SENT)
        row_done = Inspection.objects.create(title='행에서 완료', customer=self.cust, status=Inspection.DONE)
        r = self.client.get(reverse('inspection_home'))
        self.assertEqual([o.title for o in r.context['others']], ['행에서 작성중'])  # 맨 아래는 작성중 리포트만
        html = r.content.decode()
        self.assertIn('2026년 10월', html)
        self.assertEqual(html.count('class="ib-btn danger">삭제'), 1)
        home = reverse('inspection_home') + '?m=2026-12'
        r = self.client.post(reverse('inspection_delete', args=[free.pk]), {'next': home})
        self.assertRedirects(r, home, fetch_redirect_response=False)
        r = self.client.post(reverse('inspection_delete', args=[draft.pk]), {'next': 'https://evil.example/'})
        self.assertRedirects(r, reverse('inspection_home'), fetch_redirect_response=False)
        self.assertEqual(self.client.post(reverse('inspection_delete', args=[sent.pk])).status_code, 409)
        self.assertEqual(self.client.get(reverse('inspection_delete', args=[row_done.pk])).status_code, 405)
        self.assertEqual(set(Inspection.objects.values_list('title', flat=True)), {'발송함', '행에서 완료'})

    def test_login_required(self, _):
        self.client.logout()
        self.assertEqual(self.client.get(reverse('inspection_api_devices')).status_code, 302)


class ResultInputTests(InspectionTestBase):
    def setUp(self):
        super().setUp()
        self.insp = Inspection.objects.create(title='t')
        self.url = reverse('inspection_save', args=[self.insp.pk])
        self.items = list(CheckItem.objects.values_list('pk', flat=True))

    def post(self, **state):
        body = {'title': '리포트', 'date': '2026-12-03', 'clusters': [self.a1.pk, self.q1.pk], 'cap_warn': 80, 'cap_bad': 95, **state}
        return self.client.post(self.url, json.dumps(body), content_type='application/json')

    def test_customer_label_round_trip(self):
        self.assertEqual(self.post(customer_label=' 현대오토에버 ', customer_contact='홍길동').status_code, 200)
        self.insp.refresh_from_db()
        self.assertEqual((self.insp.customer_label, self.insp.customer_contact), ('현대오토에버', '홍길동'))

    def test_results_capacity_custom_opinion_round_trip(self):
        r = self.post(results={str(self.a1.pk): {str(self.items[0]): {'v': 'ok'}, str(self.items[1]): {'v': 'bad', 'm': 'PSU2 fault'}, '999999': {'v': 'ok'}},
                               '424242': {str(self.items[0]): {'v': 'ok'}}},
                      capacity=[{'c': self.a1.pk, 't': 'vol', 'n': 'harbor_nfs', 'p': 97}, {'c': self.a1.pk, 't': 'vol', 'n': 'harbor_nfs', 'p': 90},
                                {'c': self.q1.pk, 't': 'aggr', 'n': 'aggr1', 'p': 86}],
                      custom=[{'name': 'snapdir-access 옵션', 'scope': 'Cinder', 'expected': 'false', 'value': 'false', 'verdict': 'ok'}],
                      opinion='증설 권고')
        self.assertTrue(r.json()['ok'])
        from .state import state_json
        st = state_json(Inspection.objects.get(pk=self.insp.pk))
        self.assertEqual(st['results'], {str(self.a1.pk): {str(self.items[0]): {'v': 'ok', 'm': ''}, str(self.items[1]): {'v': 'bad', 'm': 'PSU2 fault'}}})
        self.assertEqual([(c['n'], c['p']) for c in st['capacity']], [('harbor_nfs', 97), ('aggr1', 86)])  # 중복 이름은 한 번만
        self.assertEqual(st['custom'][0]['value'], 'false')
        self.assertEqual(st['opinion'], '증설 권고')

    def test_removed_cluster_keeps_input_and_comes_back(self):
        self.post(results={str(self.q1.pk): {str(self.items[0]): {'v': 'bad', 'm': '디스크 장애'}}})
        r = self.post(clusters=[self.a1.pk], results={str(self.q1.pk): {str(self.items[0]): {'v': 'bad', 'm': '디스크 장애'}}})
        self.assertEqual([(c['name'], c['excluded']) for c in r.json()['clusters']], [('us101-prd-01', False), ('hb-ontap-c01', True)])
        r = self.post(clusters=[self.a1.pk, self.q1.pk], results={str(self.q1.pk): {str(self.items[0]): {'v': 'bad', 'm': '디스크 장애'}}})  # 화면은 뺀 클러스터 입력값도 늘 함께 보낸다
        self.assertFalse(any(c['excluded'] for c in r.json()['clusters']))
        from .models import ItemResult
        self.assertEqual(ItemResult.objects.get(inspected_cluster__cluster=self.q1).memo, '디스크 장애')

    def test_excluded_cluster_does_not_count_as_inspected(self):
        self.insp.status, self.insp.inspected_at = Inspection.DONE, datetime.date(2026, 12, 2)
        self.insp.save()
        self.post(clusters=[self.q1.pk])
        self.post(clusters=[])  # us101도 hb도 뺌
        self.insp.refresh_from_db()
        with mock.patch('django.utils.timezone.localdate', return_value=TODAY):
            self.assertEqual(self.client.get(reverse('inspection_home')).context['kpi']['done'], 0)

    def test_bad_capacity_and_thresholds_rejected(self):
        self.assertEqual(self.post(capacity=[{'c': self.a1.pk, 't': 'vol', 'n': 'x', 'p': 150}]).status_code, 400)
        self.assertEqual(self.post(cap_warn=95, cap_bad=80).status_code, 400)

    def test_custom_checks_carry_over_to_next_report_of_same_service(self):
        prev = Inspection.objects.create(title='11월', customer=self.cust, service_name='북미 HCloud')
        prev.custom_checks.create(name='snapdir-access 옵션', scope='Cinder', expected='false', value='false', verdict='ok')
        with mock.patch('django.utils.timezone.localdate', return_value=TODAY):
            self.client.post(reverse('inspection_create'), {'cluster': self.b1.pk, 'cycle': 'monthly', 'period': '2026-12-01'})
        new = Inspection.objects.latest('created_at')
        self.assertEqual([(c.name, c.value, c.verdict) for c in new.custom_checks.all()], [('snapdir-access 옵션', '', '')])

    def test_edit_page_renders_items(self):
        r = self.client.get(reverse('inspection_edit', args=[self.insp.pk]))
        self.assertEqual(r.context['items'][0]['name'], '노드 상태')
        self.assertIn('id="pwItems"', r.content.decode())


class CustomCheckTemplateTests(InspectionTestBase):
    def test_register_from_edit_screen_and_reuse_same_name(self):
        url = reverse('inspection_check_register')
        r = self.client.post(url, json.dumps({'name': ' snapdir-access 옵션 ', 'scope': 'Cinder', 'expected': 'false'}), content_type='application/json').json()
        self.assertTrue(r['created'])
        self.assertEqual(r['item']['name'], 'snapdir-access 옵션')
        r = self.client.post(url, json.dumps({'name': 'snapdir-access 옵션', 'scope': '다른 값'}), content_type='application/json').json()
        self.assertFalse(r['created'])
        self.assertEqual(r['item']['scope'], 'Cinder')  # 같은 이름이면 기존 항목을 그대로 쓴다
        self.assertEqual(self.client.post(url, json.dumps({'name': ''}), content_type='application/json').status_code, 400)

    def test_card_update_and_delete(self):
        from .models import CustomCheckTemplate
        tpl = CustomCheckTemplate.objects.create(name='마커 파일', scope='Cinder', expected='없음')
        CustomCheckTemplate.objects.create(name='중복')
        upd = lambda pk, body: self.client.post(reverse('inspection_check_update', args=[pk]), json.dumps(body), content_type='application/json')
        r = upd(tpl.pk, {'name': '마커 파일 .cinderSecureEnvIndicator', 'scope': 'Cinder', 'expected': '없음'}).json()
        self.assertEqual([t['name'] for t in r['templates']], ['마커 파일 .cinderSecureEnvIndicator', '중복'])
        self.assertIn('이미 있습니다', upd(tpl.pk, {'name': '중복'}).json()['error'])
        self.assertEqual(upd(tpl.pk, {'name': ''}).status_code, 400)
        r = self.client.post(reverse('inspection_check_delete', args=[tpl.pk])).json()
        self.assertEqual([t['name'] for t in r['templates']], ['중복'])
        self.assertEqual(self.client.get(reverse('inspection_check_delete', args=[tpl.pk])).status_code, 405)

    def test_edit_screen_gets_registered_list(self):
        from .models import CustomCheckTemplate
        CustomCheckTemplate.objects.create(name='snapdir-access 옵션', expected='false')
        insp = Inspection.objects.create(title='t')
        self.assertEqual(self.client.get(reverse('inspection_edit', args=[insp.pk])).context['templates'][0]['name'], 'snapdir-access 옵션')


@mock.patch('django.utils.timezone.localdate', return_value=TODAY)
class PreviewTests(InspectionTestBase):
    def make(self, ids):
        insp = Inspection.objects.create(title='북미 HCloud', service_name='북미 HCloud', author=self.user, cycle='monthly', period=datetime.date(2026, 12, 1))
        from .state import apply_state
        items = list(CheckItem.objects.values_list('pk', flat=True))
        results = {str(i): {str(it): {'v': 'ok'} for it in items} for i in ids}
        results[str(ids[0])][str(items[1])] = {'v': 'bad', 'm': 'PSU2 fault'}
        apply_state(insp, {'clusters': ids, 'results': results, 'cap_warn': 80, 'cap_bad': 95,
                           'capacity': [{'c': ids[0], 't': 'vol', 'n': 'harbor_nfs', 'p': 97}, {'c': ids[0], 't': 'vol', 'n': 'sjh_test2', 'p': 84}],
                           'custom': [{'name': 'snapdir-access 옵션', 'value': 'false', 'verdict': 'ok'}], 'opinion': '증설 권고'})
        return insp

    def test_multi_report_summary_matrix_and_notes(self, _):
        self.give_signature()
        insp = self.make([self.a1.pk, self.q1.pk])
        r = self.client.get(reverse('inspection_preview', args=[insp.pk]))
        ctx, html = r.context, r.content.decode()
        self.assertFalse(ctx['single'])
        self.assertEqual(ctx['node_total'], 6)  # us101(HA 페어 2개) 4노드 + hb 2노드
        self.assertEqual(ctx['kpi'], {'hw_bad': 1, 'cap': 2, 'cap_bad': 1})
        self.assertIn('하드웨어·클러스터·네트워크에서 비정상 1건', ctx['lead'])
        self.assertIn('1개 클러스터에서 2건 확인되었고, 이 중 1건은 95% 이상', ctx['lead'])
        self.assertEqual([m['v'] for m in ctx['rows'][0]['matrix']], ['bad', 'ok', 'ok', 'bad', 'ok', 'ok'])
        self.assertEqual(ctx['problems'], ['점검일이 비어 있습니다.'])
        self.assertIn('alt="엔지니어 서명"', html)  # 작성자 서명이 표지에 들어간다
        for text in ('점검 결과 요약', '점검 대상 장비', '점검 간 특이사항', '부록. 점검 항목 및 기준', 'PSU2 fault', 'harbor_nfs', '이테크시스템', '5 / 5'):
            self.assertIn(text, html)

    def test_single_report_and_missing_inputs(self, _):
        insp = self.make([self.b1.pk])
        from .models import ItemResult
        ItemResult.objects.filter(inspected_cluster__inspection=insp).first().delete()
        ctx = self.client.get(reverse('inspection_preview', args=[insp.pk])).context
        self.assertTrue(ctx['single'])
        self.assertIn('us102-prd-01: 점검 항목 1개가 입력되지 않았습니다.', ctx['problems'])
        self.assertIn('2 / 2', self.client.get(reverse('inspection_preview', args=[insp.pk])).content.decode())

    def test_empty_report_lists_problems(self, _):
        insp = Inspection.objects.create(title='빈 리포트')
        self.assertIn('점검 대상 장비가 없습니다.', self.client.get(reverse('inspection_preview', args=[insp.pk])).context['problems'])

    def test_report_customer_label_and_contact(self, _):
        insp = self.make([self.a1.pk])
        html = self.client.get(reverse('inspection_preview', args=[insp.pk])).content.decode()
        self.assertNotIn('고객 담당자', html)  # 비우면 장비의 고객사 이름, 담당자 칸 없음
        insp.customer_label, insp.customer_contact = '현대오토에버', '홍길동 책임'
        insp.save()
        r = self.client.get(reverse('inspection_preview', args=[insp.pk]))
        self.assertEqual(r.context['customer'], '현대오토에버')
        self.assertContains(r, '홍길동 책임')

    def test_new_report_copies_customer_label_from_previous(self, _):
        from .state import copy_from_previous
        Inspection.objects.create(title='a', customer=self.cust, service_name='svc', customer_label='현대오토에버', customer_contact='홍길동')
        insp = Inspection.objects.create(title='b', customer=self.cust, service_name='svc')
        copy_from_previous(insp)
        insp.refresh_from_db()
        self.assertEqual((insp.customer_label, insp.customer_contact), ('현대오토에버', '홍길동'))

    def test_preview_embeds_in_edit_tab(self, _):
        insp = self.make([self.a1.pk])
        r = self.client.get(reverse('inspection_preview', args=[insp.pk]) + '?embed=1')
        self.assertEqual(r.headers['X-Frame-Options'], 'SAMEORIGIN')
        self.assertNotContains(r, 'class="pvbar"')
        self.assertContains(self.client.get(reverse('inspection_edit', args=[insp.pk])), 'id="pwPvFrame"')


class ReportTemplateTests(InspectionTestBase):
    def save_preset(self, **kw):
        body = {'name': '북미 월 점검', 'title': '정기점검', 'customer_label': '현대오토에버', 'customer_contact': '홍길동',
                'clusters': [self.a1.pk, self.q1.pk], 'custom': [{'name': 'snapdir', 'scope': 'Cinder', 'expected': 'false', 'value': 'x'}], **kw}
        return self.client.post(reverse('inspection_preset_save'), json.dumps(body), content_type='application/json')

    def test_save_load_overwrite_delete(self):
        from .models import ReportTemplate
        self.assertEqual(self.save_preset().status_code, 200)
        tpl = ReportTemplate.objects.get()
        self.assertEqual((tpl.clusters, tpl.custom), ([self.a1.pk, self.q1.pk], [{'name': 'snapdir', 'scope': 'Cinder', 'expected': 'false'}]))
        r = self.save_preset(clusters=[self.a1.pk])
        self.assertEqual(r.status_code, 409)  # 같은 이름은 덮어쓰기 확인을 받는다
        self.assertTrue(r.json()['exists'])
        self.assertEqual(self.save_preset(clusters=[self.a1.pk], overwrite=True).status_code, 200)
        d = self.client.get(reverse('inspection_preset_load', args=[tpl.pk])).json()
        self.assertEqual(([c['id'] for c in d['clusters']], d['customer_label'], d['missing']), ([self.a1.pk], '현대오토에버', 0))
        self.client.post(reverse('inspection_preset_delete', args=[tpl.pk]))
        self.assertFalse(ReportTemplate.objects.exists())

    def test_load_skips_deleted_devices_and_requires_name(self):
        from .models import ReportTemplate
        self.assertEqual(self.save_preset(name=' ').status_code, 400)
        self.save_preset()
        InstallBase.objects.filter(pk=self.q1.pk).update(deleted_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc))
        d = self.client.get(reverse('inspection_preset_load', args=[ReportTemplate.objects.get().pk])).json()
        self.assertEqual(([c['id'] for c in d['clusters']], d['missing']), ([self.a1.pk], 1))


class CompleteTests(InspectionTestBase):
    def test_blocked_until_filled_then_done_with_doc_no(self):
        from .state import apply_state
        self.give_signature()
        insp = Inspection.objects.create(title='t', author=self.user, cycle='monthly', period=datetime.date(2026, 12, 1))
        url = reverse('inspection_complete', args=[insp.pk])
        apply_state(insp, {'clusters': [self.a1.pk]})
        r = self.client.post(url)
        self.assertEqual(r.status_code, 400)
        self.assertIn('점검일이 비어 있습니다.', r.json()['problems'])
        insp.inspected_at = datetime.date(2026, 12, 3)
        insp.save()
        apply_state(insp, {'clusters': [self.a1.pk], 'results': {str(self.a1.pk): {str(i): {'v': 'ok'} for i in CheckItem.objects.values_list('pk', flat=True)}}})
        Inspection.objects.create(title='x', doc_no='ETS-PM-202612-004')
        r = self.client.post(url)
        insp.refresh_from_db()
        self.assertEqual((r.status_code, insp.status, insp.doc_no), (200, Inspection.DONE, 'ETS-PM-202612-005'))
        self.assertTrue(r.json()['next'].startswith(reverse('inspection_home') + '?m='))
        self.client.post(url)  # 다시 눌러도 번호는 그대로
        insp.refresh_from_db()
        self.assertEqual(insp.doc_no, 'ETS-PM-202612-005')
        html = self.client.get(reverse('inspection_preview', args=[insp.pk])).content.decode()
        self.assertIn('특이사항 없음', html)  # 엔지니어 의견을 비워 두면
        self.assertIn('ETS-PM-202612-005', html)



@mock.patch('django.utils.timezone.localdate', return_value=TODAY)
class PeriodTests(InspectionTestBase):
    def test_options_follow_device_cycle_and_skip_future_and_done(self, _):
        insp = Inspection.objects.create(title='t')
        d = self.client.get(reverse('inspection_periods', args=[insp.pk]) + f'?ids={self.a1.pk}').json()
        self.assertEqual((d['cycles'], d['cycle']), ([['monthly', '월 점검']], 'monthly'))
        self.assertEqual(d['options'][0], {'v': '2026-12-01', 'l': '2026년 12월', 'done': False})  # 이번 달부터, 다음 달은 없다
        self.assertEqual(len(d['options']), 12)
        q = self.client.get(reverse('inspection_periods', args=[insp.pk]) + f'?ids={self.q1.pk}').json()
        self.assertEqual((q['cycle'], q['options'][0]['l']), ('quarter', '2026년 4분기'))
        done = Inspection.objects.create(title='x', cycle='monthly', period=datetime.date(2026, 11, 1), status=Inspection.DONE)
        from .state import sync_clusters
        sync_clusters(done, [self.a1.pk])
        d = self.client.get(reverse('inspection_periods', args=[insp.pk]) + f'?ids={self.a1.pk}').json()
        self.assertTrue(d['options'][1]['done'])

    def test_save_validates_period_and_cover_shows_it(self, _):
        insp = Inspection.objects.create(title='')
        url = reverse('inspection_save', args=[insp.pk])
        post = lambda **kw: self.client.post(url, json.dumps({'title': '현대모비스', 'clusters': [self.a1.pk], **kw}), content_type='application/json')
        self.assertEqual(post(cycle='monthly', period='2027-01-01').status_code, 400)  # 아직 오지 않은 달
        self.assertEqual(post(cycle='quarter', period='2026-10-01').status_code, 400)  # 장비 주기와 다름
        self.assertEqual(post(cycle='monthly', period='2026-12-01').status_code, 200)
        r = self.client.get(reverse('inspection_preview', args=[insp.pk]))
        self.assertEqual(r.context['period_title'], '2026년 12월 정기점검 리포트')
        self.assertContains(r, '<h1>현대모비스</h1>', html=True)
        self.assertNotIn('점검 기간(년월·분기)을 선택하세요.', r.context['problems'])
        blank = Inspection.objects.create(title='')
        self.assertIn('점검 기간(년월·분기)을 선택하세요.', self.client.get(reverse('inspection_preview', args=[blank.pk])).context['problems'])


class SignedCopyTests(InspectionTestBase):
    def setUp(self):
        super().setUp()
        self.insp = Inspection.objects.create(title='현대모비스', status=Inspection.DONE, doc_no='ETS-PM-202612-001',
                                              cycle='monthly', period=datetime.date(2026, 12, 1), inspected_at=datetime.date(2026, 12, 3))
        self.insp.clusters.create(name='us101-prd-01', customer='현대오토에버')
        Inspection.objects.create(title='작성중', inspected_at=datetime.date(2026, 12, 3))

    def upload(self, content, name='scan.pdf'):
        from django.core.files.uploadedfile import SimpleUploadedFile
        return self.client.post(reverse('inspection_signed_upload', args=[self.insp.pk]), {'file': SimpleUploadedFile(name, content)})

    def test_search_lists_completed_reports_only(self):
        r = self.client.get(reverse('inspection_signed_search'), {'q': 'us101'}).json()['results']
        self.assertEqual([x['title'] for x in r], ['현대모비스'])
        self.assertTrue(r[0]['cover'].endswith('?embed=1&cover=1'))
        self.assertEqual(self.client.get(reverse('inspection_signed_search'), {'q': '없는것'}).json()['results'], [])

    def test_pdf_upload_is_shrunk_keeping_pages_and_resolution(self):
        import io
        from PIL import Image
        from pypdf import PdfReader
        img = Image.effect_noise((900, 1200), 25).convert('RGB')  # 스캔처럼 잡음 있는 쪽 2장, 무손실로 넣어 큰 PDF
        buf = io.BytesIO()
        img.save(buf, 'PDF', save_all=True, append_images=[img], resolution=150)
        self.assertTrue(self.upload(buf.getvalue()).json()['ok'])
        self.insp.refresh_from_db()
        stored = self.insp.signed_file.read()
        self.assertLess(len(stored), len(buf.getvalue()) * 0.8)
        pdf = PdfReader(io.BytesIO(stored))
        self.assertEqual(len(pdf.pages), 2)
        self.assertEqual(pdf.pages[0].images[0].image.size, (900, 1200))

    def test_upload_marks_signed_locks_and_serves_file(self):
        self.assertEqual(self.upload(b'not a pdf').status_code, 400)
        r = self.upload(b'%PDF-1.4 signed cover')
        self.assertTrue(r.json()['ok'])
        self.insp.refresh_from_db()
        self.assertEqual((self.insp.status, self.insp.locked, self.insp.signed_uploaded_by), (Inspection.SIGNED, True, self.user))
        self.assertEqual(self.insp.signed_file.name, 'signed/ETS-PM-202612-001-signed.pdf')
        f = self.client.get(reverse('inspection_signed_file', args=[self.insp.pk]))
        self.assertEqual(b''.join(f.streaming_content), b'%PDF-1.4 signed cover')
        self.assertTrue(self.upload(b'\x89PNG\r\n rescanned', 'x.png').json()['ok'])  # 다시 올리면 바뀐다
        self.insp.refresh_from_db()
        self.assertTrue(self.insp.signed_file.name.endswith('.png'))
        self.assertFalse(inspection_storage.exists('signed/ETS-PM-202612-001-signed.pdf'))
        self.assertEqual(self.insp.logs.first().action, '서명본 다시 등록')

    def test_draft_rejected_and_cover_only_preview(self):
        draft = Inspection.objects.get(title='작성중')
        from django.core.files.uploadedfile import SimpleUploadedFile
        r = self.client.post(reverse('inspection_signed_upload', args=[draft.pk]), {'file': SimpleUploadedFile('a.pdf', b'%PDF')})
        self.assertEqual(r.status_code, 409)
        self.assertContains(self.client.get(reverse('inspection_preview', args=[self.insp.pk]) + '?embed=1&cover=1'), 'class="embed cover-only"')


    def test_view_page_edit_button_until_signed_then_signed_cover(self):
        url = reverse('inspection_view', args=[self.insp.pk])
        r = self.client.get(url)
        self.assertContains(r, '리포트 수정')
        self.assertContains(r, '내려받기 (PDF)')
        self.assertEqual(self.client.get(reverse('inspection_edit', args=[self.insp.pk])).status_code, 200)
        draft = Inspection.objects.get(title='작성중')
        self.assertRedirects(self.client.get(reverse('inspection_view', args=[draft.pk])), reverse('inspection_edit', args=[draft.pk]), fetch_redirect_response=False)
        self.upload(b'\x89PNG\r\n scan')
        r = self.client.get(url)
        self.assertNotContains(r, '리포트 수정')
        self.assertContains(r, '서명본 원본')
        self.assertRedirects(self.client.get(reverse('inspection_edit', args=[self.insp.pk])), url, fetch_redirect_response=False)
        pv = self.client.get(reverse('inspection_preview', args=[self.insp.pk]) + '?embed=1').content.decode()
        self.assertIn('class="page cover signed"', pv)
        self.assertNotIn('<div class="band">', pv)
        cover = self.client.get(reverse('inspection_preview', args=[self.insp.pk]) + '?embed=1&cover=1').content.decode()
        self.assertIn('<div class="band">', cover)  # 등록 카드의 비교용 표지는 서명 전 그대로
        self.assertEqual(self.client.get(reverse('inspection_download', args=[draft.pk])).status_code, 409)

    def test_download_pdf_replaces_cover_with_scan(self):
        from . import pdf
        if not pdf.available():
            self.assertEqual(self.client.get(reverse('inspection_download', args=[self.insp.pk])).status_code, 503)
            self.skipTest('WeasyPrint·pypdf 미설치')
        from pypdf import PdfReader
        import io
        r = self.client.get(reverse('inspection_download', args=[self.insp.pk]))
        self.assertEqual(r['Content-Type'], 'application/pdf')
        before = len(PdfReader(io.BytesIO(r.content)).pages)
        from PIL import Image
        buf = io.BytesIO(); Image.new('RGB', (620, 877), 'white').save(buf, 'PNG')
        self.upload(buf.getvalue(), 'scan.png')
        r = self.client.get(reverse('inspection_download', args=[self.insp.pk]))
        self.assertIn("-%EC%84%9C%EB%AA%85%EB%B3%B8.pdf", r['Content-Disposition'])
        self.assertEqual(len(PdfReader(io.BytesIO(r.content)).pages), before)  # 표지 1장이 서명본으로 바뀌고 쪽수는 같다

    def test_signed_delete_reverts_to_done_and_removes_file(self):
        self.upload(b'%PDF-1.4 scan')
        self.insp.refresh_from_db()
        name = self.insp.signed_file.name
        self.assertTrue(inspection_storage.exists(name))
        self.assertEqual(self.client.get(reverse('inspection_signed_delete', args=[self.insp.pk])).status_code, 405)
        r = self.client.post(reverse('inspection_signed_delete', args=[self.insp.pk]))
        self.assertRedirects(r, reverse('inspection_view', args=[self.insp.pk]), fetch_redirect_response=False)
        self.insp.refresh_from_db()
        self.assertEqual((self.insp.status, self.insp.locked, self.insp.signed_file.name, self.insp.signed_received_at), (Inspection.DONE, False, '', None))
        self.assertFalse(inspection_storage.exists(name))
        self.assertEqual(self.insp.logs.first().action, '서명본 삭제')
        self.assertContains(self.client.get(reverse('inspection_view', args=[self.insp.pk])), '리포트 수정')
        self.assertEqual(self.client.post(reverse('inspection_signed_delete', args=[self.insp.pk])).status_code, 409)

    def test_device_detail_shows_inspection_tab(self):
        r = self.client.get(reverse('installbase_detail', args=[self.a1.pk]))
        self.assertEqual(r.status_code, 200)
        self.assertEqual([h['insp'].title for h in r.context['inspection_history']], ['현대모비스'])  # a1 = 현대오토에버 / us101-prd-01
        self.assertContains(r, '정기점검 1')
        self.assertContains(r, reverse('inspection_view', args=[self.insp.pk]))
        self.assertEqual(self.client.get(reverse('installbase_detail', args=[self.b1.pk])).context['inspection_history'], [])

class ReportListTests(InspectionTestBase):
    def test_finished_reports_by_year_month_cycle_with_download_and_delete(self):
        D = datetime.date
        Inspection.objects.create(title='작성중 리포트', author=self.user, cycle='monthly', period=D(2026, 12, 1))
        dec = Inspection.objects.create(title='현대모비스 12월', status=Inspection.DONE, doc_no='ETS-PM-202612-001', cycle='monthly',
                                        period=D(2026, 12, 1), inspected_at=D(2026, 12, 3))
        dec.clusters.create(name='us101-prd-01', customer='현대오토에버')
        nov = Inspection.objects.create(title='11월', status=Inspection.SENT, doc_no='ETS-PM-202611-001', cycle='monthly',
                                        period=D(2026, 11, 1), inspected_at=D(2026, 11, 20))
        q4 = Inspection.objects.create(title='4분기', status=Inspection.SIGNED, doc_no='ETS-PM-202612-002', cycle='quarter',
                                       period=D(2026, 10, 1), inspected_at=D(2026, 12, 5))
        free = Inspection.objects.create(title='직접 생성', status=Inspection.DONE, doc_no='ETS-PM-202612-003', inspected_at=D(2026, 12, 4))
        old = Inspection.objects.create(title='작년', status=Inspection.DONE, doc_no='ETS-PM-202512-001', cycle='monthly', period=D(2025, 12, 1))
        url = reverse('inspection_reports')
        got = lambda **p: sorted(x.title for x in self.client.get(url, p).context['page'])
        with mock.patch('django.utils.timezone.localdate', return_value=D(2026, 11, 15)):
            r = self.client.get(url)  # 처음 열면 이번 연도·이번 달
            self.assertEqual((r.context['year'], r.context['month']), (2026, 11))
            self.assertEqual(sorted(x.title for x in r.context['page']), ['11월', '4분기'])
            self.assertContains(self.client.get(url, {'m': ''}), 'href="?y=2026&amp;m=&amp;s=done"')  # '월 전체'는 칩을 눌러도 유지
        self.assertEqual(got(y=2026, m=''), sorted(['현대모비스 12월', '11월', '4분기', '직접 생성']))  # 작성중·다른 해 제외
        self.assertEqual(got(y=2026, m=12), sorted(['현대모비스 12월', '4분기', '직접 생성']))  # 12월이 든 분기 포함
        self.assertEqual(got(y=2026, m=11, c='quarter'), ['4분기'])
        self.assertEqual(got(y=2026, m='', c='monthly'), sorted(['현대모비스 12월', '11월']))
        self.assertEqual(got(y=2025, m=''), ['작년'])
        self.assertEqual(got(y=2026, m='', q='us101'), ['현대모비스 12월'])
        self.assertEqual(got(y=2026, m='', s='signed'), ['4분기'])
        r = self.client.get(url, {'y': 2026, 'm': 12})
        self.assertContains(r, '전체 <b>3</b>')
        self.assertContains(r, 'href="?y=2026&amp;m=12&amp;s=done"')
        html = r.content.decode()
        self.assertIn(reverse('inspection_download', args=[dec.pk]), html)
        self.assertIn(reverse('inspection_delete', args=[dec.pk]), html)
        self.assertNotIn(reverse('inspection_delete', args=[q4.pk]), html)  # 서명본 받은 리포트는 지울 수 없음
        back = self.client.post(reverse('inspection_delete', args=[free.pk]), {'next': url + '?y=2026&m=12'})
        self.assertRedirects(back, url + '?y=2026&m=12', fetch_redirect_response=False)
        self.assertFalse(Inspection.objects.filter(pk=free.pk).exists())
        self.assertIn(nov.pk, [x.pk for x in self.client.get(url, {'y': 2026, 'm': 11}).context['page']])
        self.assertContains(self.client.get(reverse('inspection_home')), '작성 완료 리포트')


class StatsTests(InspectionTestBase):
    def test_counts_by_author_and_late_by_inspected_date(self):
        mk = lambda **kw: Inspection.objects.create(**{'title': 't', 'author': self.user, 'status': Inspection.DONE, 'cycle': 'monthly', **kw})
        a = mk(period=datetime.date(2027, 3, 1), inspected_at=datetime.date(2027, 3, 20))
        a.clusters.create(name='c1', customer='x')
        mk(period=datetime.date(2027, 2, 1), inspected_at=datetime.date(2027, 3, 5), status=Inspection.SIGNED)  # 2월분을 3월 5일 점검 → 5일 지연
        mk(period=datetime.date(2026, 12, 1), inspected_at=datetime.date(2027, 1, 10))  # 2026년분이라 늦어도 지연 아님
        mk(period=datetime.date(2026, 12, 1), inspected_at=datetime.date(2026, 12, 1))  # 다른 해
        Inspection.objects.create(title='작성중', author=self.user, inspected_at=datetime.date(2027, 3, 1))
        r = self.client.get(reverse('inspection_stats'), {'y': '2027'})
        (p,) = r.context['rows']
        self.assertEqual((p['name'], p['reports'], p['clusters'], p['late'], p['avg_late'], p['signed']), ('김엔지', 3, 1, 1, 5.0, 1))
        self.assertEqual((p['months'][0], p['months'][2]), (1, 2))
        self.assertEqual([x['days'] for x in r.context['late']], [5])
        self.assertEqual(self.client.get(reverse('inspection_stats'), {'y': 'x'}).status_code, 200)


class SignatureTests(InspectionTestBase):
    def post(self, name, content, weight='auto'):
        from django.core.files.uploadedfile import SimpleUploadedFile
        return self.client.post(reverse(name), {'file': SimpleUploadedFile('sig.png', content), 'weight': weight})

    def test_process_photo_makes_transparent_dark_cropped_png(self):
        import io
        from PIL import Image
        from . import signature as G
        png, used = G.process(_png((900, 600)), 'auto')
        im = Image.open(io.BytesIO(png))
        self.assertEqual((im.mode, im.height), ('RGBA', G.OUT_H))
        self.assertEqual(im.getpixel((0, 0))[3], 0)  # 배경은 투명
        self.assertEqual(max(a for *_, a in im.getdata()), 255)  # 글씨는 불투명한 진한 색
        self.assertIn(used, ('thin', 'normal', 'bold', 'heavy'))
        thin, _ = G.process(_png((900, 600)), 'thin')
        heavy, _ = G.process(_png((900, 600)), 'heavy')
        ink = lambda b: sum(1 for *_, a in Image.open(io.BytesIO(b)).getdata() if a > 128)
        self.assertGreater(ink(heavy), ink(thin))  # 굵게 할수록 획이 두꺼워진다
        for bad in (b'not image', _png(stroke=False)):
            with self.assertRaises(G.SignatureError):
                G.process(bad)

    def test_save_preview_delete_and_report_uses_author_signature(self):
        self.assertEqual(self.client.get(reverse('inspection_signature')).json()['image'], '')
        r = self.post('inspection_signature_preview', _png()).json()
        self.assertTrue(r['image'].startswith('data:image/png;base64,'))
        from .models import EngineerSignature
        self.assertFalse(EngineerSignature.objects.exists())  # 미리보기는 저장하지 않는다
        self.assertEqual(self.post('inspection_signature_preview', b'xx').status_code, 400)
        self.assertTrue(self.post('inspection_signature_save', _png()).json()['ok'])
        self.assertTrue(self.post('inspection_signature_save', _png(), 'bold').json()['ok'])  # 다시 저장하면 바뀐다
        self.assertEqual(EngineerSignature.objects.count(), 1)
        self.assertTrue(self.client.get(reverse('inspection_signature')).json()['image'].startswith('data:image/png'))
        self.assertContains(self.client.get(reverse('inspection_home')), '내 서명 수정')
        insp = Inspection.objects.create(title='t', author=self.user)
        r = self.client.get(reverse('inspection_preview', args=[insp.pk]))
        self.assertTrue(r.context['signature_url'].startswith('data:image/png'))
        self.assertContains(r, 'alt="엔지니어 서명"')
        name = EngineerSignature.objects.get().image.name
        self.assertTrue(self.client.post(reverse('inspection_signature_delete')).json()['ok'])
        self.assertFalse(inspection_storage.exists(name))
        r = self.client.get(reverse('inspection_preview', args=[insp.pk]))
        self.assertIn("김엔지의 서명이 등록되지 않았습니다. 정기점검 화면의 '내 서명'에서 등록하세요.", r.context['problems'])
        self.assertContains(self.client.get(reverse('inspection_home')), '내 서명 등록')


class EngineerRoleDisplayTests(InspectionTestBase):
    """담당 칸은 담당 엔지니어 메뉴의 주·부담당 기준(배정이 없는 클러스터는 예전 담당자 필드)."""

    def test_regular_clusters_show_primary_first_and_filter_by_assignment(self):
        from engineer.models import Assignment
        lee = get_user_model().objects.create_user(username='lee', first_name='수', last_name='이')
        Assignment.objects.create(customer=self.cust, cluster_name='us101-prd-01', user=lee, role='P')
        Assignment.objects.create(customer=self.cust, cluster_name='us101-prd-01', user=self.user, role='S')
        Assignment.objects.create(customer=self.cust, cluster_name='us102-prd-01', user=lee, role='S')
        c = {x['name']: x for x in T.regular_clusters()}
        self.assertEqual(c['us101-prd-01']['engineers'], '주 이수 · 부 김엔지')
        self.assertEqual(c['us102-prd-01']['engineers'], '주담당 없음 · 부 이수')
        self.assertEqual(c['us102-prd-01']['engineer_ids'], {lee.pk})       # 내 담당만 필터도 배정 기준
        self.assertEqual(c['hb-ontap-c01']['engineers'], '김엔지')            # 배정이 없으면 예전 필드
