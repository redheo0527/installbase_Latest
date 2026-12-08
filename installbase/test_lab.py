import time
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from pyVmomi import vim

from . import tests as _otp_login  # noqa: F401  tests.py가 force_login을 OTP 검증 로그인으로 바꿔 둔다

# 사내 주소 대신 문서용 예시 대역(RFC 5737)으로 시험한다. 실제 값은 서버 local_settings·생성기 유닛에만 있다
TEST_NETWORKS, TEST_DENY = ('192.0.2.0/24',), ('192.0.2.10', '192.0.2.11')
_TEST_NET = override_settings(LAB_PROTECTED_VM_NAMES=('Protected_Web_VM',), LAB_RELAY_NETWORKS=TEST_NETWORKS, LAB_RELAY_DENY=TEST_DENY)


def setUpModule():
    _TEST_NET.enable()


def tearDownModule():
    _TEST_NET.disable()
from .lab_models import LabAuditLog, LabDevice, LabDeviceIP, LabHost, LabSyncState, LabTask, LabVM
from .lab_vcenter import VCenterError, _devices, save_inventory, tools_state


def inventory(vms=None, hosts=None):
    hosts = hosts if hosts is not None else [
        {'moid': 'host-1', 'name': 'esxi01', 'datacenter': 'Datacenter', 'cluster': 'Cluster', 'cpu_pct': 30, 'mem_pct': 50}]
    base = {'host_moid': 'host-1', 'is_template': False, 'power': 'on', 'guest_os': 'Red Hat Enterprise Linux 9 (64-bit)',
            'guest_family': 'linuxGuest', 'tools': 'running', 'ip': '192.0.2.50', 'cpu': 2, 'memory_mb': 4096,
            'disk_gb': 60, 'datastores': 'datastore1', 'cpu_pct': 6, 'mem_pct': 33, 'annotation': '',
            'hardware': [['vCPU', '2']]}
    vms = vms if vms is not None else [
        {**base, 'moid': 'vm-1', 'name': 'lab-rhel9-01'},
        {**base, 'moid': 'vm-2', 'name': 'Protected_Web_VM'},
        {**base, 'moid': 'vm-3', 'name': 'tpl-rhel9', 'is_template': True, 'power': 'off', 'tools': 'stopped'},
    ]
    return {'hosts': hosts, 'vms': vms}


class LabInventorySaveTests(TestCase):
    def test_saves_hosts_vms_and_marks_protected_by_name(self):
        save_inventory(inventory())
        self.assertEqual(LabHost.objects.get().cluster, 'Cluster')
        self.assertEqual(LabVM.objects.count(), 3)
        self.assertTrue(LabVM.objects.get(moid='vm-2').is_protected)
        self.assertFalse(LabVM.objects.get(moid='vm-1').is_protected)
        self.assertEqual(LabVM.objects.get(moid='vm-1').host.name, 'esxi01')

    def test_protection_survives_rename_in_vsphere(self):
        save_inventory(inventory())
        data = inventory()
        data['vms'][1]['name'] = 'renamed-web'
        save_inventory(data)
        self.assertTrue(LabVM.objects.get(moid='vm-2').is_protected)

    def test_vms_and_hosts_gone_from_vcenter_are_removed(self):
        save_inventory(inventory())
        data = inventory()
        save_inventory({'hosts': data['hosts'], 'vms': data['vms'][:1]})
        self.assertEqual(list(LabVM.objects.values_list('moid', flat=True)), ['vm-1'])
        save_inventory({'hosts': [], 'vms': []})
        self.assertFalse(LabHost.objects.exists())

    def test_tools_state(self):
        self.assertEqual(tools_state('guestToolsRunning', 'toolsOk'), 'running')
        self.assertEqual(tools_state('guestToolsNotRunning', 'toolsNotInstalled'), 'missing')
        self.assertEqual(tools_state('guestToolsNotRunning', 'toolsNotRunning'), 'stopped')

    def test_device_rows_disk_total_and_datastores(self):
        disk = vim.vm.device.VirtualDisk(
            capacityInKB=60 * 1024 * 1024, deviceInfo=vim.Description(label='Hard disk 1', summary=''),
            backing=vim.vm.device.VirtualDisk.FlatVer2BackingInfo(fileName='[FAS2820_DataStore_01] lab/lab.vmdk', thinProvisioned=True))
        nic = vim.vm.device.VirtualVmxnet3(
            deviceInfo=vim.Description(label='Network adapter 1', summary=''),
            backing=vim.vm.device.VirtualEthernetCard.NetworkBackingInfo(deviceName='VM Network'))
        cd = vim.vm.device.VirtualCdrom(
            deviceInfo=vim.Description(label='CD/DVD drive 1', summary=''),
            backing=vim.vm.device.VirtualCdrom.IsoBackingInfo(fileName='[FAS2820_DataStore_01] ISO/rhel9.iso'),
            connectable=vim.vm.device.VirtualDevice.ConnectInfo(connected=False))
        rows, disk_gb, stores = _devices([disk, nic, cd], vim)
        self.assertEqual(disk_gb, 60)
        self.assertEqual(stores, ['FAS2820_DataStore_01'])
        self.assertEqual(rows, [['Hard disk 1', '60 GB · Thin · FAS2820_DataStore_01'],
                                ['Network adapter 1', 'VM Network · Vmxnet3'], ['CD/DVD drive 1', '연결 안 함']])


class LabVMViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username='lab-user')
        save_inventory(inventory())

    def setUp(self):
        self.client.force_login(self.user)

    def test_login_required(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse('lab_vm')).status_code, 302)

    def test_tree_lists_hosts_vms_and_templates(self):
        response = self.client.get(reverse('lab_vm'))
        self.assertContains(response, 'esxi01')
        self.assertContains(response, 'lab-rhel9-01')
        self.assertContains(response, 'tpl-rhel9')
        self.assertContains(response, 'aria-label="보호 VM"')

    def test_tree_follows_vcenter_hosts_and_clusters_view(self):
        from .lab_views import _tree
        LabVM.objects.filter(moid='vm-1').update(pool='YHS/sub')
        LabHost.objects.create(moid='host-9', name='esxi-solo', datacenter='Datacenter')
        LabVM.objects.filter(moid='vm-2').update(host=LabHost.objects.get(moid='host-9'))
        tree = {g['cluster']: [(r['kind'], r.get('name') or r['obj'].name, r['depth']) for r in g['rows']] for g in _tree()}
        # 클러스터: ESXi(잎) → 풀(중첩) → VM. 클러스터 밖 ESXi는 그 아래에 VM
        self.assertEqual(tree['Cluster'], [('host', 'esxi01', 0), ('pool', 'YHS', 0), ('pool', 'sub', 1), ('vm', 'lab-rhel9-01', 2)])
        self.assertEqual(tree[''], [('host', 'esxi-solo', 0), ('vm', 'Protected_Web_VM', 1)])

    def test_host_page_shows_usage(self):
        LabHost.objects.filter(moid='host-1').update(cpu_used_mhz=4500, cpu_total_mhz=30000, mem_used_mb=200 * 1024, mem_total_mb=256 * 1024,
                                                     state='connected', storage=[{'name': 'ds1', 'cap_gb': 1000, 'free_gb': 100, 'pct': 90}])
        response = self.client.get(reverse('lab_host', args=['host-1']))
        for text in ('4.5 / 30.0 GHz', '200 / 256 GB', 'ds1', 'lab-rhel9-01', '할당 vCPU'):
            self.assertContains(response, text)
        partial = self.client.get(reverse('lab_host', args=['host-1']), HTTP_X_LAB_PARTIAL='1')
        self.assertNotContains(partial, 'lbNodes')

    def test_protected_vm_detail_shows_lock_and_hint(self):
        response = self.client.get(reverse('lab_vm_detail', args=['vm-2']))
        self.assertContains(response, '보호 VM · 전원 · 설정 변경 불가')
        self.assertContains(response, '보호 VM: 접속만 가능')

    def test_template_detail(self):
        response = self.client.get(reverse('lab_vm_detail', args=['vm-3']))
        self.assertContains(response, '템플릿은 전원을 켤 수 없습니다')
        self.assertContains(response, 'Template')

    def test_log_without_user_shows_system(self):
        LabAuditLog.objects.create(action='인벤토리 동기화', target='vCenter', target_moid='vm-1')
        self.assertContains(self.client.get(reverse('lab_vm_detail', args=['vm-1'])), '시스템')

    def test_partial_request_returns_detail_only(self):
        response = self.client.get(reverse('lab_vm_detail', args=['vm-2']), headers={'X-Lab-Partial': '1'})
        html = response.content.decode()
        self.assertIn('id="lbDetail" data-moid="vm-2"', html)
        self.assertIn('Protected_Web_VM', html)
        self.assertNotIn('lbNodes', html)      # 트리는 다시 보내지 않는다
        self.assertNotIn('<html', html)

    def test_unknown_vm_is_404(self):
        self.assertEqual(self.client.get(reverse('lab_vm_detail', args=['vm-999'])).status_code, 404)

    def test_empty_inventory_page(self):
        LabVM.objects.all().delete()
        self.assertContains(self.client.get(reverse('lab_vm')), '표시할 VM이 없습니다')

    def test_sync_success_is_audited(self):
        with mock.patch('installbase.lab_views.run_sync', return_value=inventory()):
            response = self.client.post(reverse('lab_vm_sync'), {'moid': 'vm-1'})
        self.assertRedirects(response, reverse('lab_vm_detail', args=['vm-1']), fetch_redirect_response=False)
        log = LabAuditLog.objects.get()
        self.assertEqual((log.action, log.result, log.actor), ('인벤토리 동기화', 'ok', self.user))

    def test_sync_failure_shows_error_and_is_audited(self):
        with mock.patch('installbase.lab_views.run_sync', side_effect=VCenterError('vCenter 로그인 실패')):
            response = self.client.post(reverse('lab_vm_sync'), follow=True)
        self.assertContains(response, 'vCenter 로그인 실패')
        self.assertEqual(LabAuditLog.objects.get().result, 'fail')

    def test_sync_needs_post(self):
        self.assertEqual(self.client.get(reverse('lab_vm_sync')).status_code, 405)


class LabRunSyncTests(TestCase):
    def test_missing_account_is_recorded_as_error(self):
        from .lab_vcenter import run_sync
        with self.settings(LAB_VCENTER_USER=''):
            with self.assertRaises(VCenterError):
                run_sync()
        state = LabSyncState.current()
        self.assertFalse(state.ok)
        self.assertIn('계정', state.error)


class LabPowerTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username='lab-power')
        save_inventory(inventory())

    def setUp(self):
        self.client.force_login(self.user)

    def power(self, moid, action):
        return self.client.post(reverse('lab_vm_power', args=[moid]), {'action': action})

    def test_protected_vm_is_blocked_on_server_and_audited(self):
        with mock.patch('installbase.lab_views.start_power') as start:
            response = self.power('vm-2', 'off')
        self.assertEqual(response.status_code, 403)
        start.assert_not_called()
        log = LabAuditLog.objects.get()
        self.assertEqual((log.action, log.result, log.target), ('전원 끄기 차단', 'blocked', 'Protected_Web_VM'))

    def test_refusals_by_state(self):
        LabVM.objects.filter(moid='vm-1').update(tools='stopped')
        with mock.patch('installbase.lab_views.start_power') as start:
            self.assertEqual(self.power('vm-3', 'on').status_code, 409)            # 템플릿
            self.assertEqual(self.power('vm-1', 'on').status_code, 409)            # 이미 켜짐
            self.assertEqual(self.power('vm-1', 'guest_shutdown').status_code, 409)  # Tools 없음
            LabVM.objects.filter(moid='vm-1').update(power='off')
            self.assertEqual(self.power('vm-1', 'off').status_code, 409)           # 이미 꺼짐
            self.assertEqual(self.power('vm-1', 'nuke').status_code, 400)
        start.assert_not_called()

    def test_power_off_starts_task_and_polls_until_success(self):
        with mock.patch('installbase.lab_views.start_power', return_value='task-77') as start:
            response = self.power('vm-1', 'off')
        start.assert_called_once_with('vm-1', 'off')
        task = LabTask.objects.get()
        self.assertEqual((response.json()['id'], task.task_moid, task.state), (task.pk, 'task-77', 'running'))
        self.assertEqual(LabAuditLog.objects.get().action, '전원 끄기')

        url = reverse('lab_task', args=[task.pk])
        with mock.patch('installbase.lab_views.task_state', return_value={'state': 'running', 'progress': 40, 'error': ''}):
            self.assertEqual(self.client.get(url).json()['progress'], 40)
        with mock.patch('installbase.lab_views.task_state', return_value={'state': 'success', 'progress': 0, 'error': ''}), \
                mock.patch('installbase.lab_views.refresh_vm') as refresh:
            body = self.client.get(url).json()
        self.assertEqual((body['state'], body['done'], body['progress']), ('success', True, 100))
        refresh.assert_called_once_with('vm-1')
        with mock.patch('installbase.lab_views.task_state') as again:
            self.client.get(url)
        again.assert_not_called()  # 끝난 작업은 vCenter에 다시 묻지 않는다

    def test_task_error_is_audited(self):
        task = LabTask.objects.create(task_moid='task-9', action='on', label='전원 켜기', vm_moid='vm-1', vm_name='lab-rhel9-01')
        with mock.patch('installbase.lab_views.task_state', return_value={'state': 'error', 'progress': 10, 'error': '디스크 잠김'}):
            body = self.client.get(reverse('lab_task', args=[task.pk])).json()
        self.assertEqual((body['state'], body['error']), ('error', '디스크 잠김'))
        self.assertEqual(LabAuditLog.objects.get().result, 'fail')

    def test_poll_communication_error_keeps_task_running(self):
        task = LabTask.objects.create(task_moid='task-9', action='on', label='전원 켜기', vm_moid='vm-1', vm_name='lab-rhel9-01')
        with mock.patch('installbase.lab_views.task_state', side_effect=VCenterError('연결 실패')):
            body = self.client.get(reverse('lab_task', args=[task.pk])).json()
        self.assertEqual((body['state'], body['warning']), ('running', '연결 실패'))

    def test_guest_shutdown_has_no_vcenter_task(self):
        with mock.patch('installbase.lab_views.start_power', return_value=None):
            body = self.power('vm-1', 'guest_shutdown').json()
        self.assertTrue(body['done'])
        self.assertEqual(LabTask.objects.get().state, 'success')

    def test_vcenter_error_returns_502_and_is_audited(self):
        with mock.patch('installbase.lab_views.start_power', side_effect=VCenterError('현재 전원 상태에서는 할 수 없습니다.')):
            response = self.power('vm-1', 'reset')
        self.assertEqual(response.status_code, 502)
        self.assertEqual(LabAuditLog.objects.get().result, 'fail')
        self.assertFalse(LabTask.objects.exists())

    def test_power_needs_post(self):
        self.assertEqual(self.client.get(reverse('lab_vm_power', args=['vm-1'])).status_code, 405)

    def test_buttons_follow_state(self):
        html = self.client.get(reverse('lab_vm_detail', args=['vm-1'])).content.decode()
        self.assertRegex(html, r'data-power="on"\s+disabled')
        self.assertNotRegex(html, r'data-power="off"[^>]*disabled')
        html = self.client.get(reverse('lab_vm_detail', args=['vm-2'])).content.decode()
        self.assertRegex(html, r'data-power="off"[^>]*disabled')  # 보호 VM


class LabWebProxyTests(TestCase):
    IP = '192.0.2.25'

    @classmethod
    def setUpTestData(cls):
        from django_otp.plugins.otp_totp.models import TOTPDevice
        cls.user = get_user_model().objects.create_user(username='lab-web')
        cls.device = TOTPDevice.objects.create(user=cls.user, name='phone', confirmed=True)
        dev = LabDevice.objects.create(name='FAS2750')
        LabDeviceIP.objects.create(device=dev, label='클러스터 관리', ip=cls.IP, web_port=9443)

    def setUp(self):
        self.client.force_login(self.user)

    def token(self):
        from django_otp.oath import totp
        return '%06d' % totp(self.device.bin_key, self.device.step, self.device.t0, self.device.digits, self.device.drift)

    def otp(self, token, target=None):
        return self.client.post(reverse('lab_otp_web'), {'target': target or self.IP, 'token': token})

    def auth(self):
        return self.client.get(reverse('lab_web_auth', args=[self.IP]))

    def test_auth_without_grant_is_401(self):
        self.assertEqual(self.auth().status_code, 401)

    def test_wrong_otp_is_refused_and_audited(self):
        response = self.otp('000000' if self.token() != '000000' else '111111')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(LabAuditLog.objects.get().result, 'fail')
        self.assertEqual(self.auth().status_code, 401)

    def test_right_otp_grants_two_hours(self):
        body = self.otp(self.token()).json()
        self.assertEqual((body['url'], body['minutes']), ('https://testserver:9443/', 120))
        self.assertEqual(self.auth().status_code, 204)
        self.assertEqual(LabAuditLog.objects.get().action, '웹 접속 허용 (OTP 인증)')

    def test_grant_expires(self):
        self.otp(self.token())
        with mock.patch('installbase.lab_device_views.time.time', return_value=time.time() + 2 * 60 * 60 + 1):
            self.assertEqual(self.auth().status_code, 401)

    def test_backup_code_is_not_accepted(self):
        from django_otp.plugins.otp_static.models import StaticDevice
        StaticDevice.objects.get_or_create(user=self.user, name='test')[0].token_set.create(token='123456')
        self.assertEqual(self.otp('123456').status_code, 403)

    def test_unknown_target_is_404(self):
        self.assertEqual(self.otp(self.token(), '10.0.0.1').status_code, 404)

    def test_auth_answers_401_not_redirect_for_logged_out_and_password_only(self):
        self.client.logout()
        self.assertEqual(self.auth().status_code, 401)
        from .tests import _password_only_login
        _password_only_login(self.client, self.user)
        self.assertEqual(self.auth().status_code, 401)

    def test_device_page_has_both_buttons_and_grant_state(self):
        html = self.client.get(reverse('lab_device')).content.decode()
        self.assertIn('data-mode="same"', html)
        self.assertIn('data-mode="new"', html)
        self.assertNotIn('data-granted', html)
        self.otp(self.token())
        html = self.client.get(reverse('lab_device')).content.decode()
        self.assertIn('웹 접속 허용 중', html)
        self.assertNotIn('data-granted', html)  # 허용이 남아 있어도 버튼을 누를 때마다 OTP를 받는다
        self.assertIn('id="lbEmbed"', html)      # System Manager 접속은 화면 안(iframe)에 연다

    def test_cookie_names_do_not_clash_with_ontap(self):
        from config import settings as base  # 운영 설정을 본다(작업본 settings_rework는 rework_csrftoken으로 덮어쓴다)
        self.assertEqual(base.CSRF_COOKIE_NAME, 'ib_csrftoken')


OPTS = {
    'datastores': [{'moid': 'ds-1', 'name': 'FAS2820_DataStore_01', 'free_gb': 500, 'cap_gb': 8000, 'used_pct': 94}],
    'networks': [{'moid': 'network-12', 'name': 'VM Network'}],
    'pools': [{'moid': 'resgroup-51', 'name': 'Cluster (기본)', 'root': True}],
    'folders': [{'moid': 'group-v3', 'name': '/'}],
    'isos': ['[FAS2820_DataStore_01] ISO/Rocky-9.8-x86_64-dvd.iso'],
}


def create_form(**over):
    data = {'mode': 'tpl', 'template': 'vm-3', 'name': 'lab-test-clone-01', 'host': 'host-1', 'datastore': 'ds-1',
            'folder': 'group-v3', 'pool': 'resgroup-51', 'network': 'network-12', 'cpu': '2', 'mem': '4', 'disk': '60',
            'power_on': '1', 'guest_id': 'rhel8_64Guest', 'iso': OPTS['isos'][0], 'scsi': 'pvscsi', 'nic': 'vmxnet3',
            'provisioning': 'thin'}
    data.update(over)
    return {k: v for k, v in data.items() if v is not None}


class LabCreateValidateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        save_inventory(inventory())

    def errors(self, **over):
        from .lab_provision import validate
        return validate(create_form(**over), OPTS)[1]

    def test_valid_clone_and_iso(self):
        from .lab_provision import validate
        clean, errors = validate(create_form(), OPTS)
        self.assertEqual(errors, {})
        self.assertEqual((clean['source'], clean['datastore'], clean['mem'], clean['power_on']), ('vm-3', 'FAS2820_DataStore_01', 4, True))
        clean, errors = validate(create_form(mode='iso', template=None, power_on=None), OPTS)
        self.assertEqual(errors, {})
        self.assertEqual((clean['guest_id'], clean['provisioning'], clean['power_on']), ('rhel8_64Guest', 'thin', False))

    def test_name_rules_and_duplicates(self):
        self.assertIn('name', self.errors(name='bad name'))
        self.assertIn('name', self.errors(name='-lead'))
        self.assertIn('name', self.errors(name='x' * 81))
        self.assertIn('name', self.errors(name='LAB-RHEL9-01'))  # 대소문자만 다른 중복

    def test_limits_space_and_unknown_choices(self):
        self.assertIn('cpu', self.errors(cpu='17'))
        self.assertIn('mem', self.errors(mem='65'))
        self.assertIn('mem', self.errors(mem='abc'))
        self.assertIn('disk', self.errors(disk='50'))  # 템플릿 디스크 60 GB보다 작게 줄일 수 없다
        self.assertIn('datastore', self.errors(disk='600'))  # 여유 500 GB
        for field in ('host', 'datastore', 'folder', 'pool', 'network'):
            self.assertIn(field, self.errors(**{field: 'nope'}))
        self.assertEqual(self.errors(mode='x'), {'mode': '생성 방식을 고르세요.'})

    def test_template_source_must_be_unprotected_template(self):
        self.assertIn('template', self.errors(template='vm-1'))  # 일반 VM
        LabVM.objects.filter(moid='vm-3').update(is_protected=True)
        self.assertIn('template', self.errors())

    def test_iso_choices_checked(self):
        self.assertIn('iso', self.errors(mode='iso', iso='[FAS2820_DataStore_01] ISO/../etc.iso'))
        self.assertIn('guest_id', self.errors(mode='iso', guest_id='darwin'))
        self.assertIn('scsi', self.errors(mode='iso', scsi='ide'))


@mock.patch('installbase.lab_provision.get_options', return_value=OPTS)
class LabCreateViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username='lab-create')
        save_inventory(inventory())

    def setUp(self):
        self.client.force_login(self.user)

    def test_page_lists_templates_and_options(self, _opts):
        body = self.client.get(reverse('lab_create') + '?tpl=vm-3').content.decode()
        self.assertIn('tpl-rhel9', body)
        self.assertIn('Rocky-9.8-x86_64-dvd.iso', body)
        self.assertIn('VM Network', body)

    def test_page_shows_vcenter_error(self, opts):
        opts.side_effect = VCenterError('vCenter에 연결할 수 없습니다')
        self.assertContains(self.client.get(reverse('lab_create')), 'vCenter에 연결할 수 없습니다')

    def test_invalid_submit_returns_errors_and_is_audited(self, _opts):
        with mock.patch('installbase.lab_provision.start_clone') as start:
            response = self.client.post(reverse('lab_create'), create_form(cpu='32'))
        self.assertEqual(response.status_code, 400)
        self.assertIn('cpu', response.json()['errors'])
        start.assert_not_called()
        self.assertEqual(LabAuditLog.objects.get().result, 'fail')

    def test_clone_starts_task_and_poll_moves_to_new_vm(self, _opts):
        with mock.patch('installbase.lab_provision.start_clone', return_value='task-5') as start:
            response = self.client.post(reverse('lab_create'), create_form())
        self.assertEqual(start.call_args[0][0]['name'], 'lab-test-clone-01')
        task = LabTask.objects.get(pk=response.json()['id'])
        self.assertEqual((task.action, task.vm_moid, task.vm_name), ('clone', 'vm-3', 'lab-test-clone-01'))
        with mock.patch('installbase.lab_views.task_state', return_value={'state': 'success', 'progress': 0, 'error': '', 'result': 'vm-99'}), \
                mock.patch('installbase.lab_views.refresh_vm') as refresh:
            body = self.client.get(reverse('lab_task', args=[task.pk])).json()
        self.assertEqual((body['state'], body['vm_moid']), ('success', 'vm-99'))
        refresh.assert_called_once_with('vm-99')
        self.assertEqual(list(LabAuditLog.objects.values_list('action', flat=True)),
                         ['VM 생성 (템플릿 복제) 완료', 'VM 생성 (템플릿 복제) 시작'])

    def test_iso_with_power_on_chains_power_task(self, _opts):
        with mock.patch('installbase.lab_provision.start_create_iso', return_value='task-6'):
            task_id = self.client.post(reverse('lab_create'), create_form(mode='iso', name='lab-test-iso-01')).json()['id']
        url = reverse('lab_task', args=[task_id])
        with mock.patch('installbase.lab_views.task_state', return_value={'state': 'success', 'progress': 0, 'error': '', 'result': 'vm-77'}), \
                mock.patch('installbase.lab_views.start_power', return_value='task-7') as power, \
                mock.patch('installbase.lab_views.refresh_vm') as refresh:
            body = self.client.get(url).json()
        power.assert_called_once_with('vm-77', 'on')
        refresh.assert_not_called()
        self.assertEqual((body['done'], body['vm_moid']), (False, 'vm-77'))
        with mock.patch('installbase.lab_views.task_state', return_value={'state': 'success', 'progress': 0, 'error': '', 'result': ''}), \
                mock.patch('installbase.lab_views.refresh_vm') as refresh:
            body = self.client.get(url).json()
        self.assertEqual((body['done'], body['vm_moid']), (True, 'vm-77'))
        refresh.assert_called_once_with('vm-77')

    def test_vcenter_refusal_is_502(self, _opts):
        with mock.patch('installbase.lab_provision.start_clone', side_effect=VCenterError('같은 이름의 VM·템플릿이 이미 있습니다.')):
            response = self.client.post(reverse('lab_create'), create_form())
        self.assertEqual(response.status_code, 502)
        self.assertFalse(LabTask.objects.exists())


class LabTemplateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username='lab-tpl')
        save_inventory(inventory())

    def setUp(self):
        self.client.force_login(self.user)

    def act(self, moid, action, **extra):
        return self.client.post(reverse('lab_vm_template', args=[moid]), {'action': action, **extra})

    def test_refusals(self):
        self.assertEqual(self.act('vm-2', 'clone_tpl', name='x-tpl').status_code, 403)  # 보호 VM
        self.assertEqual(self.act('vm-1', 'to_template').status_code, 409)  # 전원 켜짐
        self.assertEqual(self.act('vm-1', 'to_vm').status_code, 409)  # 템플릿 아님
        self.assertEqual(self.act('vm-3', 'to_template').status_code, 409)  # 이미 템플릿
        self.assertEqual(self.act('vm-1', 'clone_tpl', name='tpl-rhel9').status_code, 409)  # 이름 중복
        self.assertEqual(self.act('vm-1', 'nope').status_code, 400)
        self.assertEqual(LabAuditLog.objects.filter(result='blocked').count(), 1)

    def test_to_template_and_back(self):
        LabVM.objects.filter(moid='vm-1').update(power='off')
        with mock.patch('installbase.lab_provision.mark_template') as mark, mock.patch('installbase.lab_views.refresh_vm'):
            body = self.act('vm-1', 'to_template').json()
        mark.assert_called_once_with('vm-1')
        self.assertEqual((body['done'], body['vm_moid']), (True, 'vm-1'))
        with mock.patch('installbase.lab_provision.mark_vm') as back, mock.patch('installbase.lab_views.refresh_vm'):
            self.act('vm-3', 'to_vm')
        back.assert_called_once_with('vm-3', 'host-1')

    def test_clone_to_template_runs_as_task(self):
        with mock.patch('installbase.lab_provision.start_clone_template', return_value='task-8') as start:
            body = self.act('vm-1', 'clone_tpl', name='lab-test-tpl-rocky').json()
        start.assert_called_once_with('vm-1', 'lab-test-tpl-rocky')
        task = LabTask.objects.get(pk=body['id'])
        self.assertEqual((task.state, task.vm_name), ('running', 'lab-test-tpl-rocky'))

    def test_detail_buttons(self):
        body = self.client.get(reverse('lab_vm_detail', args=['vm-3'])).content.decode()
        self.assertIn('?tpl=vm-3', body)
        self.assertIn('data-power="to_vm"', body)
        body = self.client.get(reverse('lab_vm_detail', args=['vm-1'])).content.decode()
        self.assertIn('data-power="clone_tpl"', body)


def current_config(**over):
    cur = {'name': 'lab-rhel9-01', 'annotation': '', 'template': False, 'power': 'off', 'cpu': 2, 'mem_mb': 4096,
           'cpu_hot': False, 'mem_hot': False,
           'disks': [{'key': 2000, 'label': 'Hard disk 1', 'gb': 60, 'thin': True, 'datastore': 'FAS2820_DataStore_01', 'controller': 1000}],
           'nics': [{'key': 4000, 'label': 'Network adapter 1', 'network': 'network-12', 'adapter': 'Vmxnet3'}],
           'cdrom': {'key': 3000, 'label': 'CD/DVD drive 1', 'iso': ''}}
    cur.update(over)
    return cur


def edit_form(**over):
    data = {'name': 'lab-rhel9-01', 'annotation': '', 'cpu': '2', 'mem': '4', 'disk_2000': '60', 'net_4000': 'network-12', 'cdrom': ''}
    data.update(over)
    return data


class LabEditChangesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        save_inventory(inventory())

    def changes(self, cur=None, **over):
        from .lab_provision import edit_changes
        return edit_changes(cur or current_config(), edit_form(**over), OPTS, 'vm-1')

    def test_nothing_changed(self):
        self.assertEqual(self.changes(), ({}, {}))

    def test_only_changed_values_are_sent(self):
        ch, errors = self.changes(cpu='4', mem='8.5', disk_2000='80', new_disk='20', cdrom=OPTS['isos'][0], annotation='메모\r\n둘째 줄')
        self.assertEqual(errors, {})
        self.assertEqual(ch, {'cpu': 4, 'mem_mb': 8704, 'disks': {2000: 80}, 'new_disk': 20, 'cdrom': OPTS['isos'][0], 'annotation': '메모\n둘째 줄'})

    def test_rename_allows_case_change_of_own_name_but_not_duplicates(self):
        self.assertEqual(self.changes(name='LAB-RHEL9-01')[0], {'name': 'LAB-RHEL9-01'})
        self.assertIn('name', self.changes(name='tpl-rhel9')[1])
        self.assertIn('name', self.changes(name='bad name')[1])

    def test_disk_cannot_shrink_and_space_is_checked(self):
        self.assertIn('disk_2000', self.changes(disk_2000='50')[1])
        self.assertIn('new_disk', self.changes(new_disk='600')[1])  # 여유 500 GB

    def test_powered_on_needs_hot_add_and_increase_only(self):
        on = current_config(power='on')
        self.assertIn('cpu', self.changes(on, cpu='4')[1])
        hot = current_config(power='on', cpu_hot=True, mem_hot=True)
        self.assertEqual(self.changes(hot, cpu='4', mem='6')[0], {'cpu': 4, 'mem_mb': 6144})
        self.assertIn('mem', self.changes(hot, mem='2')[1])

    def test_unknown_network_or_iso_and_limits(self):
        self.assertIn('net_4000', self.changes(net_4000='network-999')[1])
        self.assertIn('cdrom', self.changes(cdrom='[ds] ISO/../x.iso')[1])
        self.assertIn('cpu', self.changes(cpu='17')[1])
        self.assertIn('mem', self.changes(mem='0.5')[1])

    def test_template_is_refused(self):
        self.assertIn('form', self.changes(current_config(template=True))[1])


@mock.patch('installbase.lab_provision.get_options', return_value=OPTS)
class LabEditViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username='lab-edit')
        save_inventory(inventory())

    def setUp(self):
        self.client.force_login(self.user)

    def url(self, moid='vm-1'):
        return reverse('lab_vm_edit', args=[moid])

    def test_panel_reads_live_config(self, _opts):
        with mock.patch('installbase.lab_provision.load_config', return_value=current_config()):
            body = self.client.get(self.url()).content.decode()
        self.assertIn('name="disk_2000"', body)
        self.assertIn('Rocky-9.8-x86_64-dvd.iso', body)

    def test_protected_and_template_are_refused(self, _opts):
        self.assertContains(self.client.get(self.url('vm-2')), '보호 VM은 설정을 바꿀 수 없습니다')
        self.assertEqual(self.client.post(self.url('vm-2'), edit_form(cpu='4')).status_code, 403)
        self.assertEqual(self.client.post(self.url('vm-3'), edit_form(cpu='4')).status_code, 409)
        self.assertEqual(LabAuditLog.objects.filter(result='blocked').count(), 1)

    def test_apply_starts_reconfig_task_and_audits_changes(self, _opts):
        with mock.patch('installbase.lab_provision.start_edit', return_value=('task-9', {'cpu': 4, 'mem_mb': 8192})) as start:
            body = self.client.post(self.url(), edit_form(cpu='4', mem='8')).json()
        self.assertEqual(start.call_args[0][0], 'vm-1')
        task = LabTask.objects.get(pk=body['id'])
        self.assertEqual((task.action, task.task_moid), ('reconfig', 'task-9'))
        log = LabAuditLog.objects.get()
        self.assertEqual((log.action, log.detail['cpu'], log.detail['mem_gb']), ('설정 수정', 4, 8))

    def test_invalid_returns_field_errors(self, _opts):
        from .lab_provision import EditInvalid
        with mock.patch('installbase.lab_provision.start_edit', side_effect=EditInvalid({'disk_2000': '줄일 수 없습니다'})):
            response = self.client.post(self.url(), edit_form(disk_2000='10'))
        self.assertEqual((response.status_code, response.json()['errors']), (400, {'disk_2000': '줄일 수 없습니다'}))

    def test_tools_mount_needs_power_on(self, _opts):
        LabVM.objects.filter(moid='vm-1').update(power='off')
        self.assertEqual(self.client.post(self.url(), {'action': 'tools'}).status_code, 409)
        LabVM.objects.filter(moid='vm-1').update(power='on')
        with mock.patch('installbase.lab_provision.mount_tools') as mount:
            self.assertEqual(self.client.post(self.url(), {'action': 'tools'}).status_code, 200)
        mount.assert_called_once_with('vm-1')


class LabConsoleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from django_otp.plugins.otp_totp.models import TOTPDevice
        cls.user = get_user_model().objects.create_user(username='lab-console')
        cls.device = TOTPDevice.objects.create(user=cls.user, name='phone', confirmed=True)
        save_inventory(inventory())

    def setUp(self):
        self.client.force_login(self.user)

    def token(self):
        from django_otp.oath import totp
        return '%06d' % totp(self.device.bin_key, self.device.step, self.device.t0, self.device.digits, self.device.drift)

    def ticket(self, moid='vm-2', token=None):
        return self.client.post(reverse('lab_console_ticket', args=[moid]), {'token': token or self.token()})

    def auth(self, ticket):
        return self.client.get(reverse('lab_mks_auth'), HTTP_X_ORIGINAL_URI=f'/lab/mks/{ticket}')

    def test_page_and_template_refusal(self):
        page = self.client.get(reverse('lab_console', args=['vm-1']))
        self.assertContains(page, 'OTP 인증이 필요합니다')
        self.assertEqual(page['X-Frame-Options'], 'SAMEORIGIN')  # LAB 화면의 콘솔 탭(iframe)
        self.assertContains(self.client.get(reverse('lab_console', args=['vm-3'])), '템플릿은 콘솔에 접속할 수 없습니다')

    def test_wrong_otp_is_refused_and_audited(self):
        with mock.patch('installbase.lab_views.acquire_console') as acquire:
            self.assertEqual(self.ticket(token='000000').status_code, 403)
        acquire.assert_not_called()
        self.assertEqual(LabAuditLog.objects.get().action, 'OTP 실패 · 콘솔')

    def test_protected_vm_console_is_allowed_and_ticket_works_once(self):
        with mock.patch('installbase.lab_views.acquire_console', return_value={'host': '192.0.2.32', 'ticket': 'abcdef0123456789'}):
            body = self.ticket('vm-2').json()
        self.assertTrue(body['url'].endswith('/lab/mks/abcdef0123456789'))
        response = self.auth('abcdef0123456789')
        self.assertEqual((response.status_code, response['X-Lab-Mks-Host']), (204, '192.0.2.32'))
        self.assertEqual(self.auth('abcdef0123456789').status_code, 401)  # 한 번만
        self.assertEqual(self.auth('other-ticket-123').status_code, 401)

    def test_ticket_expires(self):
        with mock.patch('installbase.lab_views.acquire_console', return_value={'host': '192.0.2.32', 'ticket': 'abcdef0123456789'}):
            self.ticket('vm-1')
        with mock.patch('installbase.lab_views.time.time', return_value=time.time() + 120):
            self.assertEqual(self.auth('abcdef0123456789').status_code, 401)

    def test_auth_401_for_other_session_and_logged_out(self):
        with mock.patch('installbase.lab_views.acquire_console', return_value={'host': '192.0.2.32', 'ticket': 'abcdef0123456789'}):
            self.ticket('vm-1')
        self.client.logout()
        self.assertEqual(self.auth('abcdef0123456789').status_code, 401)

    def test_vcenter_error_is_502_and_audited(self):
        with mock.patch('installbase.lab_views.acquire_console', side_effect=VCenterError('전원이 켜진 VM만 콘솔에 접속할 수 있습니다.')):
            response = self.ticket('vm-1')
        self.assertEqual(response.status_code, 502)
        self.assertEqual(LabAuditLog.objects.get().result, 'fail')

    def test_detail_has_console_link(self):
        self.assertContains(self.client.get(reverse('lab_vm_detail', args=['vm-1'])), reverse('lab_console', args=['vm-1']))


class LabRemoteTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from django_otp.plugins.otp_totp.models import TOTPDevice
        cls.user = get_user_model().objects.create_user(username='lab-remote')
        cls.device = TOTPDevice.objects.create(user=cls.user, name='phone', confirmed=True)
        save_inventory(inventory())

    def setUp(self):
        self.client.force_login(self.user)
        patcher = mock.patch('installbase.lab_views.refresh_vm', side_effect=lambda moid: LabVM.objects.get(moid=moid))
        patcher.start()
        self.addCleanup(patcher.stop)

    def remote(self, moid='vm-1', token=None):
        from django_otp.oath import totp
        type(self.device).objects.filter(pk=self.device.pk).update(last_t=-1)  # 같은 30초 안 재사용 막힘을 테스트에서만 푼다
        token = token or '%06d' % totp(self.device.bin_key, self.device.step, self.device.t0, self.device.digits, self.device.drift)
        return self.client.post(reverse('lab_vm_remote', args=[moid]), {'token': token}, HTTP_X_REAL_IP='10.9.8.7')

    def test_wrong_otp_opens_nothing(self):
        with mock.patch('installbase.lab_relay.open_relay') as relay:
            self.assertEqual(self.remote(token='000000').status_code, 403)
        relay.assert_not_called()
        self.assertEqual(LabAuditLog.objects.get().action, 'OTP 실패 · 원격 접속')

    def test_ssh_relay_is_bound_to_client_ip(self):
        with mock.patch('installbase.lab_relay.open_relay', return_value=41237) as relay:
            body = self.remote().json()
        self.assertEqual(relay.call_args.args[:3], ('10.9.8.7', '192.0.2.50', 22))
        self.assertEqual(body['url'], 'installbase-ssh://root@testserver:41237/?alias=192.0.2.50')
        self.assertIn('-p 41237 -o HostKeyAlias=192.0.2.50', body['command'])
        self.assertEqual(LabAuditLog.objects.get().detail, {'port': 41237, 'relay_to': '192.0.2.50:22'})

    def test_windows_uses_rdp(self):
        LabVM.objects.filter(moid='vm-1').update(guest_family='windowsGuest', guest_os='Microsoft Windows Server 2022')
        with mock.patch('installbase.lab_relay.open_relay', return_value=41001) as relay:
            body = self.remote().json()
        self.assertEqual((relay.call_args.args[2], body['proto'], body['command']), (3389, 'RDP', 'mstsc /v:testserver:41001'))
        self.assertEqual(body['url'], 'installbase-rdp://testserver:41001/')

    def test_refusals(self):
        cases = [({'power': 'off'}, '전원이 켜진'), ({'tools': 'stopped'}, 'VMware Tools'), ({'ip': '192.0.2.10'}, '중계할 수 없는'),
                 ({'ip': '127.0.0.1'}, '중계할 수 없는'), ({'ip': '8.8.8.8'}, '중계할 수 없는')]
        for fields, msg in cases:
            LabVM.objects.filter(moid='vm-1').update(**{'power': 'on', 'tools': 'running', 'ip': '192.0.2.50', **fields})
            with mock.patch('installbase.lab_relay.open_relay') as relay:
                response = self.remote()
            self.assertEqual(response.status_code, 409, fields)
            self.assertIn(msg, response.json()['error'])
            relay.assert_not_called()
        self.assertEqual(self.remote('vm-3').status_code, 409)  # 템플릿


class LabRelayProcessTests(TestCase):
    """실제 중계 프로세스를 띄워 본다(로컬 에코 서버 · 47100번대 포트)."""
    PORTS = (47100, 47110)

    def setUp(self):
        import socket
        import threading
        self.echo = socket.socket()
        self.echo.bind(('127.0.0.1', 0))
        self.echo.listen(1)
        self.addCleanup(self.echo.close)

        def serve():
            try:
                c, _ = self.echo.accept()
            except OSError:
                return
            with c:
                while data := c.recv(1024):
                    c.sendall(data)
        threading.Thread(target=serve, daemon=True).start()

    def connect(self, port, source='127.0.0.1'):
        import socket
        s = socket.socket()
        s.settimeout(3)
        s.bind((source, 0))
        s.connect(('127.0.0.1', port))
        return s

    def test_relays_one_connection_from_allowed_ip_only(self):
        from .lab_relay import open_relay
        port = open_relay('127.0.0.1', '127.0.0.1', self.echo.getsockname()[1], self.PORTS, 5)
        self.assertTrue(self.PORTS[0] <= port <= self.PORTS[1])
        stranger = self.connect(port, source='127.0.0.2')
        self.assertEqual(stranger.recv(10), b'')  # 다른 IP는 바로 끊긴다
        with self.connect(port) as s:
            s.sendall(b'ping')
            self.assertEqual(s.recv(10), b'ping')
            with self.assertRaises(OSError):  # 첫 연결을 받으면 포트를 닫는다(두 번째 연결 불가)
                self.connect(port)

    def test_closes_when_nobody_connects(self):
        from .lab_relay import open_relay
        port = open_relay('127.0.0.1', '127.0.0.1', self.echo.getsockname()[1], self.PORTS, 1)
        time.sleep(1.5)
        with self.assertRaises(OSError):
            self.connect(port)

    def test_rejects_non_ipv4(self):
        from .lab_relay import RelayError, open_relay
        with self.assertRaises(RelayError):
            open_relay('::1', '127.0.0.1', 22, self.PORTS, 1)


@mock.patch('installbase.lab_device_views.write_web_targets')
class LabDeviceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from django_otp.plugins.otp_totp.models import TOTPDevice
        cls.user = get_user_model().objects.create_user(username='lab-dev')
        cls.otp_device = TOTPDevice.objects.create(user=cls.user, name='phone', confirmed=True)
        cls.dev = LabDevice.objects.create(name='FAS2820')

    def setUp(self):
        self.client.force_login(self.user)

    def add_ip(self, ip, web=True, ssh=True, label='관리'):
        data = {'label': label, 'ip': ip, 'order': 0}
        data.update({k: 'on' for k, v in (('web', web), ('ssh', ssh)) if v})
        return self.client.post(reverse('lab_device_ip_new', args=[self.dev.pk]), data)

    def test_web_ports_are_assigned_and_released(self, write):
        self.add_ip('192.0.2.25')
        self.add_ip('192.0.2.26', label='노드 1')
        self.add_ip('192.0.2.27', web=False, label='SP')
        ports = dict(LabDeviceIP.objects.values_list('ip', 'web_port'))
        self.assertEqual(ports, {'192.0.2.25': 9443, '192.0.2.26': 9444, '192.0.2.27': None})
        first = LabDeviceIP.objects.get(ip='192.0.2.25')
        self.client.post(reverse('lab_device_ip_delete', args=[first.pk]))
        self.add_ip('192.0.2.28', label='노드 2')
        self.assertEqual(LabDeviceIP.objects.get(ip='192.0.2.28').web_port, 9443)  # 반납된 포트를 다시 쓴다
        web_off = LabDeviceIP.objects.get(ip='192.0.2.26')
        self.client.post(reverse('lab_device_ip_edit', args=[self.dev.pk, web_off.pk]), {'label': '노드 1', 'ip': '192.0.2.26', 'ssh': 'on', 'order': 1})
        self.assertIsNone(LabDeviceIP.objects.get(pk=web_off.pk).web_port)
        self.assertEqual(write.call_count, 6)  # 추가 4 · 삭제 1 · 수정 1

    def test_device_page_inside_lab_tab_has_no_sidebar(self, write):
        top = self.client.get(reverse('lab_device'))
        self.assertContains(top, 'ibSide')
        inner = self.client.get(reverse('lab_device'), HTTP_SEC_FETCH_DEST='iframe')
        self.assertNotContains(inner, 'ibSide')
        self.assertNotContains(inner, 'lb-tabs')  # 바깥 LAB 화면이 탭을 갖는다
        self.assertEqual(inner['X-Frame-Options'], 'SAMEORIGIN')
        form = self.client.get(reverse('lab_device_ip_new', args=[self.dev.pk]), HTTP_SEC_FETCH_DEST='iframe')
        self.assertNotContains(form, 'ibSide')

    def test_ip_outside_lab_network_or_installbase_itself_is_refused(self, write):
        for ip in ('10.0.0.5', '192.0.2.10'):
            response = self.add_ip(ip)
            self.assertEqual(response.status_code, 200, ip)
            self.assertContains(response, '중계할 수 없는')
        self.assertContains(self.add_ip('192.0.2.30', web=False, ssh=False), 'SSH나 웹 중 하나는')
        self.assertFalse(LabDeviceIP.objects.exists())

    def test_device_page_has_delete_buttons(self, write):
        self.add_ip('192.0.2.25')
        ip = LabDeviceIP.objects.get()
        html = self.client.get(reverse('lab_device_detail', args=[self.dev.pk])).content.decode()
        self.assertIn(reverse('lab_device_delete', args=[self.dev.pk]), html)
        self.assertIn(reverse('lab_device_ip_delete', args=[ip.pk]), html)
        self.client.post(reverse('lab_device_ip_delete', args=[ip.pk]))
        self.assertFalse(LabDeviceIP.objects.exists())
        self.client.post(reverse('lab_device_delete', args=[self.dev.pk]))
        self.assertFalse(LabDevice.objects.filter(pk=self.dev.pk).exists())

    def test_new_device_with_ip_rows(self, write):
        mgmt = {'name': 'lab-c250', 'ip-TOTAL_FORMS': 4, 'ip-INITIAL_FORMS': 0}
        rows = {'ip-0-label': '클러스터 관리', 'ip-0-ip': '192.0.2.40', 'ip-0-ssh': 'on', 'ip-0-web': 'on',
                'ip-2-label': '노드 1 SP/BMC', 'ip-2-ip': '192.0.2.41', 'ip-2-ssh': 'on',  # 1번 줄은 화면에서 지움, 3번은 빈 줄
                'ip-3-ssh': 'on', 'ip-3-web': 'on'}
        dup = self.client.post(reverse('lab_device_new'), {**mgmt, **rows, 'ip-3-ip': '192.0.2.40', 'ip-3-label': 'x'})
        self.assertEqual(dup.status_code, 200)  # 같은 IP 두 줄 → 저장 안 함
        self.assertFalse(LabDevice.objects.filter(name='lab-c250').exists())
        response = self.client.post(reverse('lab_device_new'), {**mgmt, **rows})
        dev = LabDevice.objects.get(name='lab-c250')
        self.assertRedirects(response, reverse('lab_device_detail', args=[dev.pk]), fetch_redirect_response=False)
        self.assertEqual(list(dev.ips.values_list('label', 'ip', 'web_port', 'order')),
                         [('클러스터 관리', '192.0.2.40', 9443, 0), ('노드 1 SP/BMC', '192.0.2.41', None, 1)])
        self.assertContains(self.client.get(reverse('lab_device_new')), 'id="ldIpAdd"')

    def test_new_device_goes_to_ip_form_without_installbase_link(self, write):
        form = self.client.get(reverse('lab_device_new'))
        self.assertNotContains(form, 'name="installbase"')
        response = self.client.post(reverse('lab_device_new'), {'name': 'lab-a400', 'model': 'AFF A400', 'ip-TOTAL_FORMS': 1,
                                                                'ip-INITIAL_FORMS': 0, 'ip-0-label': '', 'ip-0-ip': ''})
        dev = LabDevice.objects.get(name='lab-a400')
        self.assertRedirects(response, reverse('lab_device_ip_new', args=[dev.pk]), fetch_redirect_response=False)
        ip_form = self.client.get(reverse('lab_device_ip_new', args=[dev.pk]))
        self.assertContains(ip_form, '역할')
        self.assertContains(ip_form, 'list="ldRoles"')

    def test_device_page_and_ssh_relay(self, write):
        self.add_ip('192.0.2.25')
        ip = LabDeviceIP.objects.get()
        html = self.client.get(reverse('lab_device')).content.decode()
        self.assertIn('FAS2820', html)
        self.assertIn(':9443', html)
        from django_otp.oath import totp
        d = self.otp_device
        token = '%06d' % totp(d.bin_key, d.step, d.t0, d.digits, d.drift)
        with mock.patch('installbase.lab_relay.open_relay', return_value=41010) as relay:
            body = self.client.post(reverse('lab_device_ssh', args=[ip.pk]), {'token': token}, HTTP_X_REAL_IP='10.9.8.7').json()
        self.assertEqual(relay.call_args.args[:3], ('10.9.8.7', '192.0.2.25', 22))
        self.assertIn('ssh -p 41010 -o HostKeyAlias=192.0.2.25 admin@testserver', body['command'])
        self.assertEqual(body['url'], 'installbase-ssh://admin@testserver:41010/?alias=192.0.2.25')



class LabWebTargetsFileTests(TestCase):
    def test_write_web_targets_file(self):
        import json
        import tempfile
        from .lab_device_views import write_web_targets
        dev = LabDevice.objects.create(name='FAS2820')
        LabDeviceIP.objects.create(device=dev, label='a', ip='192.0.2.25', web_port=9444)
        LabDeviceIP.objects.create(device=dev, label='b', ip='192.0.2.26', web=False)
        with tempfile.TemporaryDirectory() as tmp, self.settings(LAB_WEB_TARGETS_FILE=f'{tmp}/x/t.json'):
            write_web_targets()
            with open(f'{tmp}/x/t.json') as f:
                self.assertEqual(json.load(f), [{'ip': '192.0.2.25', 'port': 9444}])

    def test_apply_command_runs_only_when_list_changes(self):
        import tempfile
        from .lab_device_views import write_web_targets
        LabDeviceIP.objects.create(device=LabDevice.objects.create(name='d'), label='a', ip='192.0.2.25', web_port=9443)
        with tempfile.TemporaryDirectory() as tmp, self.settings(LAB_WEB_TARGETS_FILE=f'{tmp}/t.json', LAB_WEB_APPLY_CMD=('apply',)), \
                mock.patch('subprocess.run') as run:
            write_web_targets()
            write_web_targets()  # 같은 내용이면 다시 시작하지 않는다
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0], ['apply'])


class LabNginxGenTests(TestCase):
    @mock.patch('installbase.lab_nginx_gen.DENY', TEST_DENY)
    @mock.patch('installbase.lab_nginx_gen.NETWORKS', TEST_NETWORKS)
    def test_clean_and_render(self):
        from .lab_nginx_gen import clean_targets, render
        good, errors = clean_targets([{'ip': '192.0.2.25', 'port': 9443}, {'ip': '8.8.8.8', 'port': 9444},
                                      {'ip': '192.0.2.26', 'port': 80}, {'ip': '192.0.2.25', 'port': 9445},
                                      {'ip': '192.0.2.10', 'port': 9446}, {'ip': '192.0.2.27; evil', 'port': 9447}, 'x'])
        self.assertEqual(good, [{'ip': '192.0.2.25', 'port': 9443}])
        self.assertEqual(len(errors), 6)
        conf = render(good)
        self.assertIn('listen 9443 ssl http2;', conf)
        self.assertIn('proxy_pass https://192.0.2.25;', conf)
        self.assertIn('/lab/auth/web/192.0.2.25/', conf)
        self.assertEqual(conf.count('server {'), 1)
