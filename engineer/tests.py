"""담당 엔지니어 — 모델 제약, 기존 담당자 이관, 클러스터명 변경 따라가기, 일괄 작업 계산·적용·되돌리기."""
import datetime
import json

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.conf import settings
from django.test import TestCase, override_settings
from django.urls import reverse

from installbase.models import ChangeLog, Customer, InstallBase, Product, UserProfile, UserRank

from .legacy import import_legacy
from . import ops
from .models import Assignment, ChangeBatch, EngineerRule


class EngineerTestBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        U = get_user_model()
        cls.kim, cls.lee, cls.park = (U.objects.create_user(username=n) for n in ('kim', 'lee', 'park'))
        cls.cust = Customer.objects.create(name='현대오토에버')
        cls.model = Product.objects.create(device_type='controller', lineup='AFF', model_name='AFF A400', unit_height=2, max_disk_count=24)

    def row(self, cluster, serial, engineers=(), customer=None, **kw):
        r = InstallBase.objects.create(customer=customer or self.cust, product=self.model, location='x', cluster_name=cluster,
                                       serial_number_1=serial, serial_number_2=serial + 'B', service_name='s', project='p',
                                       ontap_version='9.14.1', install_date=datetime.date(2025, 1, 1), **kw)
        if engineers:
            r.assigned_engineers.set(engineers)
        return r

    def state(self, cluster, customer=None):
        return sorted(Assignment.objects.filter(customer=customer or self.cust, cluster_name=cluster).values_list('user__username', 'role'))


class ModelTests(EngineerTestBase):
    def test_one_primary_and_no_duplicate_person_per_cluster(self):
        Assignment.objects.create(customer=self.cust, cluster_name='c1', user=self.kim, role='P')
        Assignment.objects.create(customer=self.cust, cluster_name='c1', user=self.lee, role='S')
        Assignment.objects.create(customer=self.cust, cluster_name='c2', user=self.lee, role='P')  # 다른 클러스터면 된다
        with self.assertRaises(IntegrityError), transaction.atomic():
            Assignment.objects.create(customer=self.cust, cluster_name='c1', user=self.park, role='P')  # 주담당 둘
        with self.assertRaises(IntegrityError), transaction.atomic():
            Assignment.objects.create(customer=self.cust, cluster_name='c1', user=self.kim, role='S')  # 같은 사람이 주·부 동시

    def test_rule_defaults(self):
        rule = EngineerRule.get()
        self.assertEqual(rule.excluded_ranks, ['부장', '사업부장', '본부장'])
        self.assertEqual(EngineerRule.get().pk, rule.pk)  # 한 행만


class LegacyImportTests(EngineerTestBase):
    def test_single_becomes_primary_many_become_secondary_union_rows_skip_deleted(self):
        self.row('solo', 'A1', [self.kim])
        self.row('solo', 'A2', [self.kim])                 # HA 페어 2개, 같은 사람
        self.row('team', 'B1', [self.kim, self.lee])
        self.row('mixed', 'C1', [self.lee])
        self.row('mixed', 'C2', [self.park])               # 행마다 담당이 다르면 합친다
        self.row('none', 'D1', [])
        self.row('gone', 'E1', [self.kim], deleted_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc))
        Assignment.objects.all().delete()  # 클러스터 생성 시 신호와 무관하게 이관만 본다
        result = import_legacy(InstallBase, Assignment)
        self.assertEqual(self.state('solo'), [('kim', 'P')])
        self.assertEqual(self.state('team'), [('kim', 'S'), ('lee', 'S')])
        self.assertEqual(self.state('mixed'), [('lee', 'S'), ('park', 'S')])
        self.assertEqual(self.state('none'), [])
        self.assertEqual(self.state('gone'), [])
        self.assertEqual(result, {'clusters': 4, 'primary': 1, 'secondary': 4})
        self.assertEqual(sorted(InstallBase.objects.get(serial_number_1='B1').assigned_engineers.values_list('username', flat=True)), ['kim', 'lee'])  # 기존 필드는 그대로


class FollowClusterKeyTests(EngineerTestBase):
    def assign(self, cluster, **people):
        for name, role in people.items():
            Assignment.objects.create(customer=self.cust, cluster_name=cluster, user=getattr(self, name), role=role)

    def test_rename_whole_cluster_moves_assignments(self):
        a, b = self.row('old', 'A1'), self.row('old', 'A2')
        self.assign('old', kim='P', lee='S')
        for r in (a, b):
            r.cluster_name = 'new'
            r.save()
        self.assertEqual(self.state('new'), [('kim', 'P'), ('lee', 'S')])
        self.assertEqual(self.state('old'), [])  # 첫 행에서 복사, 마지막 행에서 옛 키에 장비가 없으니 옛 배정은 지운다

    def test_split_copies_and_merge_keeps_target(self):
        a, _ = self.row('c1', 'A1'), self.row('c1', 'A2')
        self.row('c2', 'B1')
        self.assign('c1', kim='P')
        self.assign('c2', park='P')
        a.cluster_name = 'c3'
        a.save()  # 나누기: 둘 다 kim
        self.assertEqual(self.state('c3'), [('kim', 'P')])
        self.assertEqual(self.state('c1'), [('kim', 'P')])
        a.cluster_name = 'c2'
        a.save()  # 이미 배정이 있는 클러스터로 합치면 그쪽을 그대로 둔다
        self.assertEqual(self.state('c2'), [('park', 'P')])
        self.assertEqual(self.state('c3'), [])  # c3엔 장비가 안 남아 지운다
        self.assertEqual(self.state('c1'), [('kim', 'P')])  # c1엔 아직 A2가 있다

    def test_customer_change_moves_and_plain_edit_does_nothing(self):
        other = Customer.objects.create(name='한빛데이터')
        a = self.row('c1', 'A1')
        self.assign('c1', kim='P')
        a.location = 'y'
        a.save()
        self.assertEqual(self.state('c1'), [('kim', 'P')])
        a.customer = other
        a.save()
        self.assertEqual(self.state('c1', other), [('kim', 'P')])
        self.assertEqual(self.state('c1'), [])


class ComputeTests(TestCase):
    """SPEC 2장 표. 1=A, 2=B, 3=C."""
    def c(self, p, s, op, a, b=None, old='sub'):
        return ops.compute({'p': p, 's': sorted(s)}, op, a, b, old)

    def test_add(self):
        self.assertEqual(self.c(None, [], 'add', 1), ({'p': None, 's': [1]}, ''))
        self.assertEqual(self.c(3, [1], 'add', 1)[1], '이미 부담당')  # 이미 부담당인 사람을 부담당 추가 → 건너뜀
        self.assertEqual(self.c(1, [], 'add', 1)[1], '이미 주담당')

    def test_primary_moves_old_primary_by_option_and_leaves_secondary(self):
        self.assertEqual(self.c(3, [1, 2], 'primary', 1, old='sub'), ({'p': 1, 's': [2, 3]}, ''))     # 기존 주담당 → 부, A는 부에서 빠짐
        self.assertEqual(self.c(3, [1, 2], 'primary', 1, old='remove'), ({'p': 1, 's': [2]}, ''))     # 기존 주담당 빼기
        self.assertEqual(self.c(None, [], 'primary', 1), ({'p': 1, 's': []}, ''))
        self.assertEqual(self.c(1, [], 'primary', 1)[1], '이미 주담당')

    def test_remove(self):
        self.assertEqual(self.c(1, [2], 'remove', 1), ({'p': None, 's': [2]}, ''))
        self.assertEqual(self.c(1, [2], 'remove', 2), ({'p': 1, 's': []}, ''))
        self.assertEqual(self.c(1, [2], 'remove', 3)[1], '담당 아님')

    def test_replace(self):
        self.assertEqual(self.c(1, [3], 'replace', 1, 2), ({'p': 2, 's': [3]}, ''))       # 주 역할을 B가 이어받음
        self.assertEqual(self.c(3, [1], 'replace', 1, 2), ({'p': 3, 's': [2]}, ''))       # 부 역할을 B가 이어받음
        self.assertEqual(self.c(1, [2], 'replace', 1, 2), ({'p': 2, 's': []}, ''))        # B가 이미 부담당이고 A가 주였으면 B가 주로
        self.assertEqual(self.c(2, [1], 'replace', 1, 2), ({'p': 2, 's': []}, ''))        # B가 이미 담당이면 A만 빠짐
        self.assertEqual(self.c(3, [1, 2], 'replace', 1, 2), ({'p': 3, 's': [2]}, ''))
        self.assertEqual(self.c(3, [], 'replace', 1, 2)[1], '담당 아님')


@override_settings(MIDDLEWARE=[m for m in settings.MIDDLEWARE if not m.endswith('DailyReloginMiddleware')])
class ApiTests(EngineerTestBase):
    def setUp(self):
        from django_otp import DEVICE_ID_SESSION_KEY
        from django_otp.plugins.otp_static.models import StaticDevice
        self.client.force_login(self.kim)
        session = self.client.session
        session[DEVICE_ID_SESSION_KEY] = StaticDevice.objects.get_or_create(user=self.kim, name='t')[0].persistent_id
        session.save()
        self.retired = get_user_model().objects.create_user(username='retired', is_active=False)
        UserProfile.objects.create(user=self.retired, is_resigned=True)

    def clusters(self, n, prefix='c', **people):
        ids = []
        for i in range(n):
            r = self.row(f'{prefix}{i}', f'{prefix.upper()}{i}')
            for name, role in people.items():
                Assignment.objects.create(customer=self.cust, cluster_name=r.cluster_name, user=getattr(self, name), role=role)
            ids.append(r.pk)
        return ids

    def post(self, name, body, *args):
        return self.client.post(reverse(name, args=args), json.dumps(body), content_type='application/json')

    def test_plan_does_not_write_and_apply_writes_batch_and_mirror(self):
        ids = self.clusters(2, kim='P')
        logs = ChangeLog.objects.count()
        r = self.post('engineer_api_plan', {'cluster_ids': ids, 'op': 'add', 'a': self.lee.pk}).json()
        self.assertEqual((r['changed'], r['skipped'], r['description']), (2, 0, '부담당 추가: lee'))
        self.assertEqual(r['people'][str(self.lee.pk)]['name'], 'lee')
        self.assertFalse(Assignment.objects.filter(user=self.lee).exists())
        r = self.post('engineer_api_apply', {'cluster_ids': ids, 'op': 'add', 'a': self.lee.pk}).json()
        self.assertEqual(self.state('c0'), [('kim', 'P'), ('lee', 'S')])
        batch = ChangeBatch.objects.get(pk=r['batch'])
        self.assertEqual((batch.created_by, batch.items.count()), (self.kim, 2))
        self.assertEqual(sorted(InstallBase.objects.get(pk=ids[0]).assigned_engineers.values_list('username', flat=True)), ['kim', 'lee'])
        self.assertEqual(ChangeLog.objects.count(), logs)  # 기존 변경 이력에는 남기지 않는다

    def test_retired_engineer_split_4_to_a_then_6_to_b(self):
        ids = self.clusters(10, retired='P')
        r = self.post('engineer_api_apply', {'cluster_ids': ids[:4], 'op': 'replace', 'a': self.retired.pk, 'b': self.lee.pk}).json()
        self.assertEqual(r['changed'], 4)
        left = [i for i in ids if Assignment.objects.filter(cluster_name=InstallBase.objects.get(pk=i).cluster_name, user=self.retired).exists()]
        self.assertEqual(len(left), 6)  # 퇴사자 필터로 다시 보면 남은 6개
        self.post('engineer_api_apply', {'cluster_ids': left, 'op': 'replace', 'a': self.retired.pk, 'b': self.park.pk})
        self.assertFalse(Assignment.objects.filter(user=self.retired).exists())
        self.assertEqual((Assignment.objects.filter(user=self.lee, role='P').count(), Assignment.objects.filter(user=self.park, role='P').count()), (4, 6))

    def test_undo_skips_clusters_changed_later_and_cannot_repeat(self):
        ids = self.clusters(3, kim='P')
        b1 = self.post('engineer_api_apply', {'cluster_ids': ids, 'op': 'add', 'a': self.lee.pk}).json()['batch']
        self.post('engineer_api_apply', {'cluster_ids': ids[:1], 'op': 'add', 'a': self.park.pk})  # 첫 클러스터는 다시 바뀜
        r = self.post('engineer_api_undo', {}, b1).json()
        self.assertEqual((r['changed'], r['skipped']), (2, 1))
        self.assertEqual(self.state('c0'), [('kim', 'P'), ('lee', 'S'), ('park', 'S')])
        self.assertEqual(self.state('c1'), [('kim', 'P')])
        self.assertEqual(sorted(InstallBase.objects.get(pk=ids[1]).assigned_engineers.values_list('username', flat=True)), ['kim'])
        self.assertEqual(self.post('engineer_api_undo', {}, b1).status_code, 400)          # 이미 되돌린 작업
        self.assertEqual(self.post('engineer_api_undo', {}, r['batch']).status_code, 400)  # 되돌리기는 되돌릴 수 없음
        self.assertEqual(ChangeBatch.objects.get(pk=b1).undone_by_id, r['batch'])

    def test_deleted_equipment_and_validation(self):
        ids = self.clusters(1)
        gone = self.row('gone', 'G1', deleted_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc))
        self.assertEqual(self.post('engineer_api_plan', {'cluster_ids': [gone.pk], 'op': 'add', 'a': self.lee.pk}).status_code, 400)
        r2 = self.row('c0', 'C0B')  # 같은 클러스터의 두 번째 HA 페어 id는 대표가 아니다
        self.assertEqual(self.post('engineer_api_plan', {'cluster_ids': [r2.pk], 'op': 'add', 'a': self.lee.pk}).status_code, 400)
        bad = [{'op': 'add', 'a': self.retired.pk}, {'op': 'replace', 'a': self.kim.pk, 'b': self.kim.pk},
               {'op': 'replace', 'a': self.kim.pk}, {'op': 'nope', 'a': self.kim.pk}, {'op': 'add'}]
        for body in bad:
            self.assertEqual(self.post('engineer_api_plan', {'cluster_ids': ids, **body}).status_code, 400, body)
        rank = UserRank.objects.create(name='부장')
        UserProfile.objects.create(user=self.park, user_rank=rank.code)
        self.assertEqual(self.post('engineer_api_plan', {'cluster_ids': ids, 'op': 'add', 'a': self.park.pk}).status_code, 400)  # 제외 직급
        EngineerRule.get().included_users.add(self.park)
        self.assertEqual(self.post('engineer_api_plan', {'cluster_ids': ids, 'op': 'add', 'a': self.park.pk}).status_code, 200)  # 예외 포함
        self.assertEqual(self.post('engineer_api_plan', {'cluster_ids': ids, 'op': 'remove', 'a': self.retired.pk}).status_code, 200)  # 빼기는 퇴사자도

    def test_primary_warn_and_apply_recomputes(self):
        ids = self.clusters(1, kim='P', lee='S')
        r = self.post('engineer_api_plan', {'cluster_ids': ids, 'op': 'remove', 'a': self.kim.pk}).json()
        self.assertEqual((r['lost_primary'], r['rows'][0]['warn']), (1, '주담당 없어짐'))
        Assignment.objects.filter(user=self.kim).delete()  # 미리보기 뒤에 누가 먼저 뺐다
        r = self.post('engineer_api_apply', {'cluster_ids': ids, 'op': 'remove', 'a': self.kim.pk}).json()
        self.assertEqual((r['changed'], r['skipped']), (0, 1))

    def test_login_required(self):
        self.client.logout()
        self.assertEqual(self.post('engineer_api_plan', {}).status_code, 302)


@override_settings(MIDDLEWARE=[m for m in settings.MIDDLEWARE if not m.endswith('DailyReloginMiddleware')])
class ScreenTests(EngineerTestBase):
    """3단계: 배정 화면 데이터, 장비 화면 읽기 전용, 장비 추가·이동·복구 때 옛 필드 맞추기."""

    def setUp(self):
        from django_otp import DEVICE_ID_SESSION_KEY
        from django_otp.plugins.otp_static.models import StaticDevice
        self.client.force_login(self.kim)
        session = self.client.session
        session[DEVICE_ID_SESSION_KEY] = StaticDevice.objects.get_or_create(user=self.kim, name='t')[0].persistent_id
        session.save()
        U = get_user_model()
        self.retired = U.objects.create_user(username='retired', is_active=False)
        UserProfile.objects.create(user=self.retired, is_resigned=True)
        self.idle = U.objects.create_user(username='idle', is_active=False)     # 승인 전·비활성 계정
        self.boss = U.objects.create_user(username='boss')
        UserProfile.objects.create(user=self.boss, user_rank=UserRank.objects.create(name='부장').code)

    def assign(self, cluster, user, role):
        Assignment.objects.create(customer=self.cust, cluster_name=cluster, user=user, role=role)

    def test_board_lists_clusters_with_nodes_deleted_flag_and_people(self):
        self.row('c1', 'S1')
        self.row('c1', 'S2')
        self.assign('c1', self.kim, 'P')
        self.row('gone', 'G1', deleted_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc))
        self.assign('gone', self.retired, 'S')
        d = self.client.get(reverse('engineer_api_board')).json()
        c = {x['name']: x for x in d['clusters']}
        self.assertEqual((c['c1']['nodes'], c['c1']['del'], c['c1']['p'], c['c1']['serials'][:2]), (4, False, self.kim.pk, ['S1', 'S1B']))
        self.assertEqual((c['gone']['del'], c['gone']['s']), (True, [self.retired.pk]))
        people = {p['name']: p for p in d['people']}
        self.assertEqual(sorted(people), ['kim', 'lee', 'park', 'retired'])  # 제외 직급·비활성은 담당이 없으면 빠진다
        self.assertEqual((people['retired']['resigned'], people['retired']['can'], people['kim']['can']), (True, False, True))

    def test_summary_counts_nodes_per_engineer_and_customer_without_deleted(self):
        other = Customer.objects.create(name='B고객')
        self.row('c1', 'S1'); self.row('c1', 'S2')            # 4노드
        self.row('c2', 'S3', customer=other)                   # 2노드
        self.row('gone', 'G1', deleted_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc))
        self.assign('c1', self.kim, 'P'); self.assign('c1', self.lee, 'S')
        Assignment.objects.create(customer=other, cluster_name='c2', user=self.kim, role='S')
        self.assign('gone', self.kim, 'P')                     # 삭제한 장비는 빠진다
        with self.assertNumQueries(1):
            from engineer import ops
            e = {x['id']: x for x in ops.summary()['engineers']}
        k = e[self.kim.pk]
        self.assertEqual((k['pn'], k['sn'], k['pc'], k['sc']), (4, 2, 1, 1))
        self.assertEqual([(c['name'], c['pn'], c['sn']) for c in k['cu']], [('현대오토에버', 4, 0), ('B고객', 0, 2)])
        self.assertEqual((e[self.lee.pk]['sn'], e[self.lee.pk]['pn']), (4, 0))
        self.assertEqual(self.client.get(reverse('engineer_api_summary')).status_code, 200)

    def test_history_lists_batches_with_items_and_undo_state(self):
        r = self.row('c1', 'S1')
        post = lambda url, body: self.client.post(url, json.dumps(body), content_type='application/json')
        d = post(reverse('engineer_api_apply'), {'cluster_ids': [r.pk], 'op': 'add', 'a': self.lee.pk}).json()
        self.assertEqual(post(reverse('engineer_api_undo', args=[d['batch']]), {}).json()['changed'], 1)
        h = self.client.get(reverse('engineer_api_history')).json()
        undo, first = h['batches']
        self.assertEqual((undo['op'], undo['undoable'], first['undone'], first['undoable']), ('undo', False, True, False))
        self.assertEqual(first['items'], [{'name': 'c1', 'customer': '현대오토에버', 'before': {'p': None, 's': []}, 'after': {'p': None, 's': [self.lee.pk]}}])
        self.assertEqual(h['people'][str(self.lee.pk)]['name'], 'lee')
        self.assertEqual(first['by'], 'kim')

    def test_home_has_all_five_tabs(self):
        html = self.client.get(reverse('engineer_home')).content.decode()
        for t in ('현황', '장비 배정', '미지정 장비', '내 담당', '변경 이력'):
            self.assertIn(f'>{t}', html)
        self.assertIn(f'const ME = {self.kim.pk};', html)

    def test_rule_api_saves_ranks_and_included_users(self):
        post = lambda body: self.client.post(reverse('engineer_api_rule'), json.dumps(body), content_type='application/json')
        d = self.client.get(reverse('engineer_api_rule')).json()
        self.assertEqual(d['excluded_ranks'], ['부장', '사업부장', '본부장'])
        self.assertIn('boss', [u['name'] for u in d['users']])
        self.assertNotIn('retired', [u['name'] for u in d['users']])
        d = post({'excluded_ranks': [' 부장 ', '부장', '이사'], 'included': [self.boss.pk]}).json()
        self.assertEqual((d['excluded_ranks'], d['included']), (['부장', '이사'], [self.boss.pk]))
        people = {p['name']: p for p in self.client.get(reverse('engineer_api_board')).json()['people']}
        self.assertTrue(people['boss']['can'])
        self.assertEqual(post({'excluded_ranks': [''], 'included': []}).status_code, 400)
        self.assertEqual(post({'excluded_ranks': [], 'included': [99999]}).status_code, 400)
        self.assertEqual(EngineerRule.get().excluded_ranks, ['부장', '이사'])

    def test_export_has_three_sheets_or_filtered_device_sheet(self):
        import io
        from openpyxl import load_workbook
        a = self.row('c1', 'S1'); self.row('c2', 'S2')
        self.row('gone', 'G1', deleted_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc))
        self.assign('c1', self.kim, 'P'); self.assign('c1', self.retired, 'S')
        res = self.client.get(reverse('engineer_export'))
        self.assertIn('filename*=utf-8', res['Content-Disposition'].lower())
        wb = load_workbook(io.BytesIO(res.content))
        self.assertEqual(wb.sheetnames, ['엔지니어별', '엔지니어×고객사', '장비별'])
        dev = [r for r in wb['장비별'].iter_rows(min_row=2, values_only=True)]
        self.assertEqual([r[2] for r in dev], ['c1', 'c2'])                 # 삭제한 장비 제외
        self.assertEqual(dev[0][5:], ('kim', 'retired (퇴사)'))
        eng = {r[0]: r for r in wb['엔지니어별'].iter_rows(min_row=2, values_only=True)}
        self.assertEqual(eng['kim'][2:], ('재직', 2, 0, 1, 1))
        self.assertEqual(eng['retired'][2], '퇴사')
        wb = load_workbook(io.BytesIO(self.client.get(reverse('engineer_export') + f'?ids={a.pk}').content))
        self.assertEqual((wb.sheetnames, wb['장비별'].max_row), (['장비별'], 2))
        self.assertEqual(self.client.get(reverse('engineer_export') + '?ids=x').status_code, 400)

    def test_detail_page_carries_cluster_engineers(self):
        a = self.row('c1', 'S1')
        self.assign('c1', self.kim, 'P'); self.assign('c1', self.retired, 'S')
        html = self.client.get(reverse('installbase_detail', args=[a.pk])).content.decode()
        self.assertIn('id="engData"', html)
        self.assertIn(f'"rep": {a.pk}', html)
        self.assertIn('"gone": true', html)

    def test_inactive_account_cannot_be_newly_assigned(self):
        r = self.row('c1', 'S1')
        res = self.client.post(reverse('engineer_api_plan'), json.dumps({'cluster_ids': [r.pk], 'op': 'add', 'a': self.idle.pk}), content_type='application/json')
        self.assertEqual(res.status_code, 400)

    def test_home_and_update_form_show_read_only_engineers(self):
        a = self.row('c1', 'S1')
        b = self.row('c1', 'S2')
        self.assign('c1', self.kim, 'P')
        self.assign('c1', self.retired, 'S')
        self.assertContains(self.client.get(reverse('engineer_home')), '장비 배정')
        html = self.client.get(reverse('installbase_update', args=[b.pk])).content.decode()
        self.assertIn(f'?cluster={a.pk}', html)
        self.assertIn('담당 엔지니어에서 변경', html)
        self.assertIn('retired (퇴사)', html)
        self.assertNotIn('<select name="assigned_engineers"', html)
        self.assertNotIn('assigned_engineers', __import__('installbase.forms', fromlist=['x']).InstallBaseForm().fields)

    def test_new_moved_and_restored_devices_follow_cluster_assignment(self):
        self.row('c1', 'S1')
        self.assign('c1', self.kim, 'P')
        self.assign('c1', self.lee, 'S')
        names = lambda r: sorted(InstallBase.objects.get(pk=r.pk).assigned_engineers.values_list('username', flat=True))
        logs = ChangeLog.objects.filter(changes__has_key='assigned_engineers').count()
        self.assertEqual(names(self.row('c1', 'S2')), ['kim', 'lee'])                  # HA 쌍 추가
        moved = self.row('other', 'S3', [self.park])
        moved.cluster_name = 'c1'
        moved.save()
        self.assertEqual(names(moved), ['kim', 'lee'])                                  # 다른 클러스터에서 옮겨 옴
        back = self.row('c1', 'S4', [self.park], deleted_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc))
        back.assigned_engineers.set([self.park])
        back.deleted_at = None
        back.save()
        self.assertEqual(names(back), ['kim', 'lee'])                                   # 복구
        self.assertEqual(ChangeLog.objects.filter(changes__has_key='assigned_engineers').count(), logs + 2)  # row() 의 set([park]) 두 번만
