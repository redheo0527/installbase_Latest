"""외부 접속 기기(전용 프로그램) — 등록·승인·차단·삭제, nginx auth_request 확인."""
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from .device_models import COOKIE, TrustedDevice, token_hash
from .models import ChangeLog

EXT = {'HTTP_X_REAL_IP': '198.51.100.2'}  # cloudflared 컨테이너(외부)
LAN = {'HTTP_X_REAL_IP': '203.0.113.119'}  # 사내 PC


@override_settings(EXTERNAL_TUNNEL_IPS=('198.51.100.2',), LAB_RELAY_NETWORKS=('192.0.2.0/24',), LAB_RELAY_DENY=('192.0.2.10',))  # 예시 대역(RFC 5737)
class DeviceTestBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        from django_otp.plugins.otp_totp.models import TOTPDevice
        User = get_user_model()
        cls.user = User.objects.create_user(username='kim')
        cls.other = User.objects.create_user(username='lee')
        cls.admin = User.objects.create_user(username='boss', is_staff=True)
        cls.otp = TOTPDevice.objects.create(user=cls.user, name='phone', confirmed=True)
        TOTPDevice.objects.create(user=cls.admin, name='phone', confirmed=True)

    def setUp(self):
        from django.core.cache import cache
        cache.clear()  # 기록 중복 막기(10분)가 테스트끼리 섞이지 않게

    def login(self, user):
        from django_otp import DEVICE_ID_SESSION_KEY
        from django_otp.plugins.otp_totp.models import TOTPDevice
        self.client.force_login(user)
        session = self.client.session
        session[DEVICE_ID_SESSION_KEY] = TOTPDevice.objects.get(user=user).persistent_id
        from django.utils import timezone
        from .middleware import LOGIN_DAY_KEY
        session[LOGIN_DAY_KEY] = timezone.localdate().isoformat()
        session.save()

    def token(self):
        from django_otp.oath import totp
        d = self.otp
        type(d).objects.filter(pk=d.pk).update(last_t=-1, throttling_failure_count=0, throttling_failure_timestamp=None)  # 재사용·연속 실패 지연을 테스트에서만 푼다
        return '%06d' % totp(d.bin_key, d.step, d.t0, d.digits, d.drift)

    def check(self, uri='/', **extra):
        return self.client.get(reverse('device_check'), HTTP_X_ORIGINAL_URI=uri, **extra).status_code


@override_settings(EXTERNAL_DEVICE_ENFORCE=True)
class DeviceCheckTests(DeviceTestBase):
    def test_lan_always_passes_and_external_needs_active_device(self):
        self.assertEqual(self.check(**LAN), 204)
        self.assertEqual(self.check(**EXT), 401)  # 토큰 없음
        self.assertEqual(self.check('/account/login/', **EXT), 204)  # 로그인·OTP·등록·정적 파일은 예외
        self.assertEqual(self.check('/device/enroll/?host=PC1', **EXT), 204)
        self.assertEqual(self.check('/media/ui/ib.css', **EXT), 204)
        self.assertEqual(self.check('/media/uploads/a.pdf', **EXT), 401)  # 올린 파일은 예외 아님
        device, raw = TrustedDevice.issue(self.user, 'PC1')
        self.client.cookies[COOKIE] = raw
        self.assertEqual(self.check(**EXT), 401)  # 승인 대기
        TrustedDevice.objects.filter(pk=device.pk).update(status=TrustedDevice.ACTIVE)
        self.assertEqual(self.check(**EXT), 204)
        self.assertIsNotNone(TrustedDevice.objects.get(pk=device.pk).last_used_at)
        TrustedDevice.objects.filter(pk=device.pk).update(status=TrustedDevice.REVOKED)
        self.assertEqual(self.check(**EXT), 401)
        device.delete()
        self.assertEqual(self.check(**EXT), 401)

    def test_forwarded_for_header_is_ignored(self):
        self.assertEqual(self.check(HTTP_X_FORWARDED_FOR='203.0.113.119', **EXT), 401)

    @override_settings(EXTERNAL_DEVICE_ENFORCE=False)
    def test_log_mode_passes_and_logs(self):
        with self.assertLogs('installbase.device', 'WARNING') as logs:
            self.assertEqual(self.check('/issue/', **EXT), 204)
        self.assertIn('기록 모드', logs.output[0])

    def test_console_and_device_web_auth_also_check_device(self):
        self.login(self.user)
        self.assertEqual(self.client.get(reverse('lab_web_auth', args=['192.0.2.25']), **EXT).status_code, 403)
        self.assertEqual(self.client.get(reverse('lab_web_auth', args=['192.0.2.25']), **LAN).status_code, 401)  # OTP 허용 없음 → 기존 동작
        self.assertEqual(self.client.get(reverse('lab_mks_auth'), HTTP_X_ORIGINAL_URI='/lab/mks/abcdefgh12', **EXT).status_code, 403)


class EnrollTests(DeviceTestBase):
    def test_enroll_stores_only_hash_and_sends_token_to_app(self):
        self.login(self.user)
        page = self.client.get(reverse('device_enroll') + '?host=DESKTOP-1')
        self.assertContains(page, 'value="DESKTOP-1"')
        response = self.client.post(reverse('device_enroll'), {'name': '집 노트북', 'hostname': 'DESKTOP-1'})
        device = TrustedDevice.objects.get()
        raw = response.context['token']
        self.assertEqual((device.status, device.hostname, device.token_hash), ('pending', 'DESKTOP-1', token_hash(raw)))
        self.assertNotIn(raw, device.token_hash)
        self.assertContains(response, 'chrome.webview.postMessage')
        self.assertEqual(response['Cache-Control'].count('no-store'), 1)
        log = ChangeLog.objects.get(model_name='외부 접속 기기', action='create')
        self.assertNotIn('token_hash', log.changes['created'])
        self.assertEqual(log.actor, self.user)

    def test_limit_two_then_choose_one_to_delete_with_otp(self):
        self.login(self.user)
        first, _ = TrustedDevice.issue(self.user, 'A')
        TrustedDevice.issue(self.user, 'B')
        page = self.client.get(reverse('device_enroll'))
        self.assertTrue(page.context['full'])
        self.assertNotContains(page, 'id="dvForm"')
        self.client.post(reverse('device_enroll'), {'name': 'C'})  # 꽉 찼으면 등록되지 않는다
        self.assertEqual(TrustedDevice.objects.filter(user=self.user).count(), 2)
        self.client.post(reverse('device_enroll'), {'action': 'remove', 'device': first.pk, 'token': '000000'})
        self.assertTrue(TrustedDevice.objects.filter(pk=first.pk).exists())  # OTP 틀림
        self.client.post(reverse('device_enroll'), {'action': 'remove', 'device': first.pk, 'token': self.token()})
        self.assertFalse(TrustedDevice.objects.filter(pk=first.pk).exists())
        self.assertFalse(self.client.get(reverse('device_enroll')).context['full'])
        self.client.post(reverse('device_enroll'), {'name': 'C'})
        self.assertEqual(sorted(TrustedDevice.objects.values_list('name', flat=True)), ['B', 'C'])


class MyDevicesTests(DeviceTestBase):
    def test_list_and_delete_only_own_devices_with_otp(self):
        mine, raw = TrustedDevice.issue(self.user, 'A')
        theirs, _ = TrustedDevice.issue(self.other, 'X')
        self.login(self.user)
        self.client.cookies[COOKIE] = raw
        page = self.client.get(reverse('my_devices'))
        self.assertContains(page, '이 기기')  # 지금 쓰는 기기 표시 + 삭제 경고
        self.assertContains(page, '다시 등록하고 관리자 승인')
        self.assertNotContains(page, '>X<')
        self.assertEqual(self.client.post(reverse('my_devices'), {'device': theirs.pk, 'token': self.token()}).status_code, 404)
        self.client.post(reverse('my_devices'), {'device': mine.pk, 'token': ''})
        self.assertTrue(TrustedDevice.objects.filter(pk=mine.pk).exists())
        self.client.post(reverse('my_devices'), {'device': mine.pk, 'token': self.token()})
        self.assertFalse(TrustedDevice.objects.filter(pk=mine.pk).exists())
        self.assertTrue(ChangeLog.objects.filter(model_name='외부 접속 기기', action='delete', actor=self.user).exists())


class ManageTests(DeviceTestBase):
    def test_admin_approves_revokes_deletes_and_others_cannot(self):
        device, _ = TrustedDevice.issue(self.user, 'A')
        self.login(self.user)
        self.assertEqual(self.client.post(reverse('device_action', args=[device.pk, 'approve'])).status_code, 302)
        self.assertEqual(TrustedDevice.objects.get().status, 'pending')  # 일반 사용자는 승인 못 함
        self.login(self.admin)
        self.assertContains(self.client.get(reverse('device_manage')), '승인 대기 1개')
        self.client.post(reverse('device_action', args=[device.pk, 'approve']))
        self.assertEqual(TrustedDevice.objects.get().status, 'active')
        self.client.post(reverse('device_action', args=[device.pk, 'revoke']))
        self.assertEqual(TrustedDevice.objects.get().status, 'revoked')
        log = ChangeLog.objects.filter(model_name='외부 접속 기기', action='update').order_by('pk').last()
        self.assertEqual((log.actor, log.changes['status']['after']), (self.admin, 'revoked'))
        self.client.post(reverse('device_action', args=[device.pk, 'delete']))
        self.assertFalse(TrustedDevice.objects.exists())
