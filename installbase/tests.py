import json
import re
import shutil
import subprocess
from datetime import date
from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import Client, TestCase
from django.urls import URLPattern, get_resolver, reverse
from django_otp import DEVICE_ID_SESSION_KEY
from django_otp.oath import totp
from django_otp.plugins.otp_static.models import StaticDevice
from django_otp.plugins.otp_totp.models import TOTPDevice

from .forms import ClusterSwitchForm, InstallBaseForm, RMAForm
from .models import Customer, IDCLocation, InstallBase, InstallBaseShelf, InternalDisk, Part, Product, Rack, RackPlacement, ShelfDisk, ClusterSwitch, SwitchModel, StorageSwitchConnection, FabricPoolSwitchConnection, UserProfile, UserRank, ChangeLog, RMA, RMAShippingAddress
from .switch_topology import controller_cluster_ports, summarize_node_name
from .aiq_shelves import pair_shelves


# 기존 테스트의 login/force_login은 OTP 검증까지 마친 사용자로 본다.
# OTP 미검증 사용자의 동작은 OTPRequiredTests가 _password_only_login으로 따로 확인한다.
_password_only_login = Client._login


def _verified_login(self, user, backend=None):
    _password_only_login(self, user, backend)
    device, _ = StaticDevice.objects.get_or_create(user=user, name='test')
    session = self.session
    session[DEVICE_ID_SESSION_KEY] = device.persistent_id
    session.save()


Client._login = _verified_login


class ShelfWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username='shelf-engineer')
        cls.customer = Customer.objects.create(name='Shelf test customer')
        cls.idc = IDCLocation.objects.create(customer=cls.customer, name='Test IDC', country='KR')
        cls.controller_model = Product.objects.create(
            device_type='controller', lineup='AFF', model_name='Test Controller',
            unit_height=2, max_disk_count=12,
        )
        cls.shelf_model = Product.objects.create(
            device_type='shelf', model_name='Test Shelf', unit_height=2, max_disk_count=24,
        )
        cls.disk = Part.objects.create(category='disk', part_number='SSD-3840', part_type='3.84TB SSD')
        cls.other_disk = Part.objects.create(category='disk', part_number='SSD-7680', part_type='7.68TB SSD')
        cls.asset = InstallBase.objects.create(
            customer=cls.customer, product=cls.controller_model, idc_location=cls.idc,
            location=cls.idc.name, cluster_name='test-cluster', serial_number_1='TEST-SERIAL',
            service_name='Test service', project='Test project', ontap_version='9.16.1',
            install_date=date(2026, 10, 15), maintenance_start=date(2026, 10, 15), service_level='4HR',
        )
        cls.asset.assigned_engineers.add(cls.user)
        cls.rack = Rack.objects.create(customer=cls.customer, idc_location=cls.idc, name='Test Rack', location='Test IDC')

    def setUp(self):
        self.client.force_login(self.user)

    def shelf_row(self, **overrides):
        return {
            'product_id': self.shelf_model.pk, 'shelf_id': '01',
            'disks': [{'part_id': self.disk.pk, 'quantity': 12}, {'part_id': self.other_disk.pk, 'quantity': 12}],
            **overrides,
        }

    def form_data(self, shelves=None, **overrides):
        return {
            'customer': self.customer.pk, 'product': self.controller_model.pk,
            'idc_location': self.idc.pk, 'internal_disk_count': 4,
            'internal_disks_payload': json.dumps([{'part_id': self.disk.pk, 'quantity': 4}]),
            'service_name': 'Test service', 'project': 'Test project', 'country': 'KR',
            'assigned_engineers': [self.user.pk], 'serial_number_1': 'TEST-SERIAL',
            'cluster_name': 'test-cluster', 'ontap_version': '9.16.1',
            'periodic_inspection': 'none', 'license_type': 'base',
            'install_date': '2026-10-15', 'maintenance_start': '2026-10-15', 'service_level': '4HR',
            'shelves_payload': json.dumps([self.shelf_row()] if shelves is None else shelves),
            **overrides,
        }

    def place(self, rows):
        return self.client.post(reverse('rack_save_placements', args=[self.rack.pk]),
                                json.dumps({'placements': rows}), content_type='application/json')

    def rack_rows(self, shelf):
        return [
            {'item_type': 'asset', 'item_id': self.asset.pk, 'start_u': 1, 'height_u': 2},
            {'item_type': 'shelf', 'item_id': shelf.pk, 'start_u': 3, 'height_u': 2},
        ]

    def test_new_shelf_product_and_controller_lineup_rules(self):
        response = self.client.post(reverse('add_product_ajax'), {
            'device_type': 'shelf', 'lineup': 'AFF', 'model_name': 'New shelf', 'unit_height': 4, 'max_disk_count': 60,
        })
        self.assertEqual(response.status_code, 200)
        product = Product.objects.get(pk=response.json()['id'])
        self.assertEqual((product.device_type, product.lineup, product.max_disk_count), ('shelf', '', 60))
        for lineup in ('', 'OTHER'):
            response = self.client.post(reverse('add_product_ajax'), {
                'device_type': 'controller', 'lineup': lineup, 'model_name': 'Invalid controller',
            })
            self.assertEqual(response.status_code, 400)
        response = self.client.post(reverse('add_product_ajax'), {
            'device_type': 'controller', 'lineup': 'FAS', 'model_name': 'New controller', 'max_disk_count': 12,
        })
        self.assertEqual(response.status_code, 200)
        response = self.client.post(reverse('add_product_ajax'), {
            'device_type': 'controller', 'lineup': 'AFX', 'model_name': 'New AFX controller', 'max_disk_count': 0,
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Product.objects.get(model_name='New AFX controller').lineup, 'AFX')

    def test_product_validation_rejects_invalid_capacity_and_name(self):
        for overrides in ({'max_disk_count': 201}, {'unit_height': 0}, {'model_name': 'x' * 101}):
            with self.subTest(overrides=overrides):
                response = self.client.post(reverse('add_product_ajax'), {
                    'device_type': 'shelf', 'model_name': 'Invalid Shelf', **overrides,
                })
                self.assertEqual(response.status_code, 400)

    def test_admin_model_validation_requires_controller_lineup(self):
        self.controller_model.lineup = ''
        with self.assertRaises(ValidationError):
            self.controller_model.full_clean()
        self.shelf_model.full_clean()

    def test_registration_saves_shelves_and_multiple_disk_models(self):
        # 같은 이름은 '기존 클러스터에 HA 쌍 추가'로만 등록하므로 새 클러스터명을 쓴다
        response = self.client.post(reverse('installbase_create'), self.form_data(cluster_name='new-cluster'))
        self.assertEqual(response.status_code, 302)
        asset = InstallBase.objects.exclude(pk=self.asset.pk).get()
        self.assertEqual(asset.internal_disk_count, 4)
        shelf = asset.shelves.get()
        self.assertEqual(shelf.shelf_id, '01')
        self.assertEqual(dict(shelf.disks.values_list('part_id', 'quantity')), {self.disk.pk: 12, self.other_disk.pk: 12})
        detail = self.client.get(reverse('installbase_detail', args=[asset.pk]))
        self.assertContains(detail, self.shelf_model.model_name)
        self.assertContains(detail, self.disk.part_number)
        self.assertContains(detail, 'fa-solid fa-layer-group text-blue-500')
        self.assertNotContains(detail, '>최대 수량<')
        self.assertContains(detail, '최대 24장')
        self.assertContains(detail, '>장착 수량<')
        self.assertContains(detail, '모델별 총 디스크 수량')
        totals = {row['part_number']: row['quantity'] for row in detail.context['disk_model_totals']}
        self.assertEqual(totals, {self.disk.part_number: 16, self.other_disk.part_number: 12})
        self.assertContains(detail, '16 EA')
        self.assertContains(detail, '12 EA')

    def test_registration_allows_blank_maintenance_dates(self):
        data = self.form_data(maintenance_start='', maintenance_end='', cluster_name='new-cluster')
        form = InstallBaseForm(data=data)
        self.assertFalse(form.fields['maintenance_start'].required)
        self.assertFalse(form.fields['maintenance_end'].required)
        response = self.client.post(reverse('installbase_create'), data)
        self.assertEqual(response.status_code, 302)
        asset = InstallBase.objects.exclude(pk=self.asset.pk).get()
        self.assertIsNone(asset.maintenance_start)
        self.assertIsNone(asset.maintenance_end)

    def test_update_replaces_disks_and_adds_and_removes_shelves(self):
        shelf = InstallBaseShelf.objects.create(install_base=self.asset, product=self.shelf_model, shelf_id='01')
        ShelfDisk.objects.create(shelf=shelf, part=self.disk, quantity=1)
        rows = [self.shelf_row(disks=[{'part_id': self.other_disk.pk, 'quantity': 24}]), self.shelf_row(shelf_id='02', disks=[])]
        response = self.client.post(reverse('installbase_update', args=[self.asset.pk]), self.form_data(rows))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.asset.shelves.count(), 2)
        self.assertEqual(list(shelf.disks.values_list('part_id', 'quantity')), [(self.other_disk.pk, 24)])
        response = self.client.post(reverse('installbase_update', args=[self.asset.pk]), self.form_data([]))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(self.asset.shelves.exists())

    def test_shelf_capacity_and_disk_quantities_are_enforced(self):
        for quantity in (25, 0, -1, 1.5, True, 'abc'):
            with self.subTest(quantity=quantity):
                form = InstallBaseForm(self.form_data([self.shelf_row(disks=[{'part_id': self.disk.pk, 'quantity': quantity}])]))
                self.assertFalse(form.is_valid())
                self.assertIn('shelves_payload', form.errors)

    def test_sum_of_disk_models_cannot_exceed_capacity(self):
        row = self.shelf_row(disks=[{'part_id': self.disk.pk, 'quantity': 13}, {'part_id': self.other_disk.pk, 'quantity': 12}])
        form = InstallBaseForm(self.form_data([row]))
        self.assertFalse(form.is_valid())
        self.assertIn('shelves_payload', form.errors)

    def test_internal_disks_cannot_exceed_controller_capacity(self):
        form = InstallBaseForm(self.form_data(internal_disks_payload=json.dumps([{'part_id': self.disk.pk, 'quantity': 13}])))
        self.assertFalse(form.is_valid())
        self.assertIn('internal_disks_payload', form.errors)

    def test_update_node_number_choices_keep_current_device_numbers(self):
        self.asset.node_number_1 = 1
        self.asset.node_number_2 = 2
        self.asset.save(update_fields=['node_number_1', 'node_number_2'])
        InstallBase.objects.create(
            customer=self.customer, product=self.controller_model, idc_location=self.idc,
            location=self.idc.name, cluster_name=self.asset.cluster_name,
            serial_number_1='OTHER-01', serial_number_2='OTHER-02',
            node_number_1=3, node_number_2=4, service_name='Other', project='Other',
            ontap_version='9.16.1', install_date=date(2026, 10, 15),
            maintenance_start=date(2026, 10, 15), service_level='4HR',
        )

        create_numbers = self.client.get(
            reverse('get_available_node_numbers'), {'cluster_name': self.asset.cluster_name}
        ).json()['available_numbers']
        self.assertNotIn(1, create_numbers)
        self.assertNotIn(2, create_numbers)

        update_numbers = self.client.get(reverse('get_available_node_numbers'), {
            'cluster_name': self.asset.cluster_name, 'installbase_id': self.asset.pk,
        }).json()['available_numbers']
        self.assertIn(1, update_numbers)
        self.assertIn(2, update_numbers)
        self.assertNotIn(3, update_numbers)
        self.assertNotIn(4, update_numbers)

        page = self.client.get(reverse('installbase_update', args=[self.asset.pk]))
        self.assertContains(page, f'installbase_id={self.asset.pk}')

    def test_update_keeps_node_names_independent_from_browser_autofill(self):
        self.asset.node_name_1 = 'cluster-n01'
        self.asset.node_name_2 = 'cluster-n02'
        self.asset.save(update_fields=['node_name_1', 'node_name_2'])

        page = self.client.get(reverse('installbase_update', args=[self.asset.pk]))
        self.assertContains(page, 'name="node_name_1" value="cluster-n01"')
        self.assertContains(page, 'name="node_name_2" value="cluster-n02"')
        self.assertContains(page, 'data-initial-node-value="cluster-n02"')
        self.assertContains(page, 'name="node_name_2_edited" value="0"')

        autofilled = InstallBaseForm(self.form_data(
            [], node_name_1='changed-n01', node_name_2='changed-n01', node_name_2_edited='0',
        ), instance=self.asset)
        self.assertTrue(autofilled.is_valid(), autofilled.errors)
        updated = autofilled.save()
        self.assertEqual((updated.node_name_1, updated.node_name_2), ('changed-n01', 'cluster-n02'))

        intentional = InstallBaseForm(self.form_data(
            [], node_name_1='changed-again', node_name_2='manual-n02', node_name_2_edited='1',
        ), instance=updated)
        self.assertTrue(intentional.is_valid(), intentional.errors)
        updated = intentional.save()
        self.assertEqual((updated.node_name_1, updated.node_name_2), ('changed-again', 'manual-n02'))

    def test_shelf_ids_are_unique_two_ascii_digits(self):
        for rows in ([self.shelf_row(shelf_id='1')], [self.shelf_row(shelf_id='100')],
                     [self.shelf_row(shelf_id='ab')], [self.shelf_row(shelf_id='１２')], [self.shelf_row(), self.shelf_row()]):
            with self.subTest(rows=rows):
                form = InstallBaseForm(self.form_data(rows))
                self.assertFalse(form.is_valid())
                self.assertIn('shelves_payload', form.errors)

    def test_payload_rejects_invalid_structure_and_duplicate_disk_model(self):
        for raw in ('{', '{}', '[null]', '[{"shelf_id":"01"}]', json.dumps([self.shelf_row(disks=[None])]),
                    json.dumps([self.shelf_row(disks=[{'part_id': self.disk.pk, 'quantity': 1}] * 2)])):
            with self.subTest(raw=raw):
                form = InstallBaseForm(self.form_data(shelves_payload=raw))
                self.assertFalse(form.is_valid())
                self.assertIn('shelves_payload', form.errors)

    def test_controller_model_cannot_be_used_as_shelf(self):
        form = InstallBaseForm(self.form_data([self.shelf_row(product_id=self.controller_model.pk)]))
        self.assertFalse(form.is_valid())
        self.assertIn('shelves_payload', form.errors)
        form = InstallBaseForm(self.form_data(product=self.shelf_model.pk))
        self.assertFalse(form.is_valid())
        self.assertIn('product', form.errors)

    def test_invalid_post_preserves_shelf_payload_and_shows_errors(self):
        for url in (reverse('installbase_create'), reverse('installbase_update', args=[self.asset.pk])):
            response = self.client.post(url, self.form_data(project=''))
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, '입력 내용을 확인하세요.')
            self.assertEqual(json.loads(response.context['form']['shelves_payload'].value()), [self.shelf_row()])
            self.assertContains(response, 'id="product-ajax-form"', count=1)
            self.assertContains(response, 'id="disk-model-form"', count=1)
        self.assertFalse(InstallBaseShelf.objects.exists())

    def test_placed_shelf_cannot_be_deleted_renamed_or_resized(self):
        shelf = InstallBaseShelf.objects.create(install_base=self.asset, product=self.shelf_model, shelf_id='01')
        self.assertEqual(self.place(self.rack_rows(shelf)).status_code, 200)
        larger = Product.objects.create(device_type='shelf', model_name='Large Shelf', unit_height=4, max_disk_count=24)
        for rows in ([], [self.shelf_row(shelf_id='02')], [self.shelf_row(product_id=larger.pk)]):
            form = InstallBaseForm(self.form_data(rows), instance=InstallBase.objects.get(pk=self.asset.pk))
            self.assertFalse(form.is_valid())
            self.assertIn('shelves_payload', form.errors)

    def test_placed_controller_cannot_change_idc(self):
        RackPlacement.objects.create(rack=self.rack, asset=self.asset, start_u=1, height_u=2)
        other = IDCLocation.objects.create(customer=self.customer, name='Other IDC')
        form = InstallBaseForm(self.form_data([], idc_location=other.pk), instance=self.asset)
        self.assertFalse(form.is_valid())
        self.assertIn('idc_location', form.errors)

    def test_update_preserves_existing_idc_id_when_customers_share_the_name(self):
        other_customer = Customer.objects.create(name='Original IDC owner')
        original = IDCLocation.objects.create(customer=other_customer, name=self.idc.name,
                                              address='Original address', detail='Original room')
        self.asset.idc_location = original
        self.asset.save(update_fields=['idc_location'])
        url = reverse('installbase_update', args=[self.asset.pk])
        page = self.client.get(url)
        self.assertEqual(page.context['form']['idc_location'].value(), original.pk)
        self.assertContains(page, f'value="{original.pk}" selected data-address="Original address" data-detail="Original room"')
        self.assertNotContains(page, 'name="location"')
        response = self.client.post(url, self.form_data([], idc_location=original.pk, project='Updated project', location=self.idc.name))
        self.assertEqual(response.status_code, 302)
        self.asset.refresh_from_db()
        self.assertEqual(self.asset.idc_location_id, original.pk)
        self.assertEqual(self.asset.project, 'Updated project')
        # Selecting another ID with the same name explicitly must still work.
        response = self.client.post(url, self.form_data([], idc_location=self.idc.pk))
        self.assertEqual(response.status_code, 302)
        self.asset.refresh_from_db()
        self.assertEqual(self.asset.idc_location_id, self.idc.pk)

    def test_invalid_update_keeps_submitted_idc_id_selected(self):
        selected = IDCLocation.objects.create(customer=self.customer, name='Selected IDC')
        response = self.client.post(reverse('installbase_update', args=[self.asset.pk]),
                                    self.form_data([], idc_location=selected.pk, project=''))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(str(response.context['form']['idc_location'].value()), str(selected.pk))
        self.asset.refresh_from_db()
        self.assertEqual(self.asset.idc_location_id, self.idc.pk)

    def test_new_idc_selection_is_restricted_to_selected_customer_ids(self):
        other_customer = Customer.objects.create(name='Other IDC customer')
        other_idc = IDCLocation.objects.create(customer=other_customer, name=self.idc.name)
        for url in (reverse('installbase_create'), reverse('installbase_update', args=[self.asset.pk])):
            response = self.client.post(url, self.form_data([], idc_location=other_idc.pk))
            self.assertEqual(response.status_code, 200)
            self.assertIn('idc_location', response.context['form'].errors)
        # Changing the customer does not make an old foreign IDC a valid new selection.
        form = InstallBaseForm(self.form_data([], customer=other_customer.pk), instance=self.asset)
        self.assertFalse(form.is_valid())
        self.assertIn('idc_location', form.errors)
        self.asset.refresh_from_db()
        self.assertEqual(self.asset.idc_location_id, self.idc.pk)

    def test_idc_ajax_returns_ids_scoped_to_customer_with_duplicate_names(self):
        other_customer = Customer.objects.create(name='Other IDC customer')
        other_idc = IDCLocation.objects.create(customer=other_customer, name=self.idc.name)
        for customer, idc in ((self.customer, self.idc), (other_customer, other_idc)):
            response = self.client.get(reverse('idc_locations_ajax'), {'customer_id': customer.pk})
            self.assertEqual(response.status_code, 200)
            self.assertEqual([row['id'] for row in response.json()['locations']], [idc.pk])
            self.assertEqual(response.json()['locations'][0]['label'], str(idc))

    def test_installbase_idc_choices_are_scoped_to_country(self):
        us_idc = IDCLocation.objects.create(customer=self.customer, name='US IDC', country='US')
        kr_response = self.client.get(reverse('idc_locations_ajax'), {
            'customer_id': self.customer.pk, 'country': 'KR',
        })
        self.assertEqual([row['id'] for row in kr_response.json()['locations']], [self.idc.pk])
        us_response = self.client.get(reverse('idc_locations_ajax'), {
            'customer_id': self.customer.pk, 'country': 'US',
        })
        self.assertEqual([row['id'] for row in us_response.json()['locations']], [us_idc.pk])

        form = InstallBaseForm(self.form_data([], country='KR', idc_location=us_idc.pk))
        self.assertFalse(form.is_valid())
        self.assertIn('idc_location', form.errors)

    def test_afx_controller_is_placed_per_node(self):
        afx_model = Product.objects.create(device_type='controller', lineup='AFX', model_name='AFX Test', unit_height=2, max_disk_count=0)
        afx = InstallBase.objects.create(
            customer=self.customer, product=afx_model, idc_location=self.idc, location=self.idc.name, cluster_name='afx-cluster',
            node_name_1='afx-n1', node_name_2='afx-n2', serial_number_1='AFX-S1', serial_number_2='AFX-S2',
            service_name='s', project='p', ontap_version='9.17.1', install_date=date(2026, 10, 15), maintenance_start=date(2026, 10, 15), service_level='4HR',
        )
        page = self.client.get(reverse('rack_edit', args=[self.rack.pk]))
        offered = [(item['node'], item['label'], item['serial']) for item in page.context['available_items'] if item['item_type'] == 'asset' and item['id'] == afx.pk]
        self.assertEqual(offered, [('1', 'afx-n1', 'AFX-S1'), ('2', 'afx-n2', 'AFX-S2')])
        self.assertEqual([item['node'] for item in page.context['available_items'] if item['item_type'] == 'asset' and item['id'] == self.asset.pk], [''])

        node = lambda number, start: {'item_type': 'asset', 'item_id': afx.pk, 'asset_node': number, 'start_u': start, 'height_u': 2}
        self.assertEqual(self.place([node('1', 1), node('2', 5)]).status_code, 200)
        self.assertEqual(sorted(self.rack.placements.values_list('asset_node', 'start_u')), [('1', 1), ('2', 5)])
        afx.refresh_from_db()
        self.assertEqual(afx.rack_space, 'Node 1: Test Rack U1-U2 / Node 2: Test Rack U5-U6')
        page = self.client.get(reverse('rack_edit', args=[self.rack.pk]))
        self.assertEqual(sorted((item['node'], item['label']) for item in page.context['placements']), [('1', 'afx-n1'), ('2', 'afx-n2')])
        self.assertFalse([item for item in page.context['available_items'] if item['item_type'] == 'asset' and item['id'] == afx.pk])

        # 노드 하나만 놓아도 되고, 남은 노드는 다시 고를 수 있다
        self.assertEqual(self.place([node('2', 5)]).status_code, 200)
        page = self.client.get(reverse('rack_edit', args=[self.rack.pk]))
        self.assertEqual([item['node'] for item in page.context['available_items'] if item['item_type'] == 'asset' and item['id'] == afx.pk], ['1'])

        # 같은 노드 두 번, AFX를 HA 한 덩어리로, 일반 컨트롤러를 노드별로 놓는 것은 막는다
        for rows in ([node('1', 1), node('1', 5)], [node('', 1)], [{'item_type': 'asset', 'item_id': self.asset.pk, 'asset_node': '1', 'start_u': 1, 'height_u': 2}]):
            self.assertEqual(self.place(rows).status_code, 400, rows)
        self.assertEqual(sorted(self.rack.placements.values_list('asset_node', 'start_u')), [('2', 5)])

    def test_rack_saves_only_registered_shelves_with_their_controller(self):
        shelf = InstallBaseShelf.objects.create(install_base=self.asset, product=self.shelf_model, shelf_id='01')
        rows = self.rack_rows(shelf)
        self.assertEqual(self.place(rows).status_code, 200)
        self.assertEqual(self.rack.placements.count(), 2)
        response = self.place(rows[1:])
        self.assertEqual(response.status_code, 400)
        self.assertIn('Controller', response.json()['error'])
        self.assertEqual(self.rack.placements.count(), 2)
        response = self.client.get(reverse('rack_edit', args=[self.rack.pk]))
        shelf_data = next(item for item in response.context['placements'] if item['item_type'] == 'shelf')
        self.assertEqual(shelf_data['controller_id'], self.asset.pk)
        self.assertEqual(shelf_data['item_id'], shelf.pk)

    def test_rack_can_remove_shelf_then_controller(self):
        shelf = InstallBaseShelf.objects.create(install_base=self.asset, product=self.shelf_model, shelf_id='01')
        rows = self.rack_rows(shelf)
        self.assertEqual(self.place(rows).status_code, 200)
        self.assertEqual(self.place(rows[:1]).status_code, 200)
        self.assertEqual(self.place([]).status_code, 200)
        self.assertFalse(self.rack.placements.exists())

    def test_equipment_detail_uses_cached_rack_preview_png_link(self):
        row = {'item_type': 'asset', 'item_id': self.asset.pk, 'start_u': 1, 'height_u': 2}
        self.assertEqual(self.place([row]).status_code, 200)
        detail = self.client.get(reverse('installbase_detail', args=[self.asset.pk]))
        preview_url = reverse('rack_preview_image', args=[self.rack.pk]) + f'?asset={self.asset.pk}'
        self.assertEqual(detail.context['rack_placement'].rack_id, self.rack.pk)
        single_node = json.loads(detail.context['nodes_data_json'])[0]
        self.assertEqual(single_node['rack_preview_url'], preview_url)
        self.assertEqual(single_node['rack_detail_url'], reverse('rack_detail', args=[self.rack.pk]))

        image = self.client.get(preview_url)
        self.assertEqual(image.status_code, 200)
        self.assertEqual(image['Content-Type'], 'image/png')
        self.assertTrue(image.content.startswith(b'\x89PNG\r\n\x1a\n'))
        self.assertGreater(len(image.content), 1000)
        cached = self.client.get(preview_url, HTTP_IF_NONE_MATCH=image['ETag'])
        self.assertEqual(cached.status_code, 304)

        InstallBase.objects.create(
            customer=self.customer, product=self.controller_model, idc_location=self.idc,
            location=self.idc.name, cluster_name=self.asset.cluster_name, serial_number_1='RACK-PREVIEW-NODE-2',
            service_name='Test service', project='Test project', ontap_version='9.16.1',
            install_date=date(2026, 10, 15), maintenance_start=date(2026, 10, 15), service_level='4HR',
        )
        multi_detail = self.client.get(reverse('installbase_detail', args=[self.asset.pk]))
        self.assertTrue(multi_detail.context['is_multi_node'])
        node_data = json.loads(multi_detail.context['nodes_data_json'])
        placed_node = next(node for node in node_data if node['pk'] == self.asset.pk)
        self.assertEqual(placed_node['rack_detail_url'], reverse('rack_detail', args=[self.rack.pk]))
        self.assertEqual(placed_node['rack_preview_url'], preview_url)
        if shutil.which('node'):
            for attributes, script in re.findall(r'<script\b([^>]*)>(.*?)</script>', multi_detail.content.decode(), re.S):
                if 'application/json' not in attributes and 'src=' not in attributes:
                    result = subprocess.run(['node', '--check'], input=script, text=True, capture_output=True)
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_sidebar_highlights_rma_and_idc_independently(self):
        rma_url, idc_url = reverse('rma_list'), reverse('idc_location_list')
        for page_name, active_url, inactive_url in (
            ('rma_list', rma_url, idc_url), ('idc_location_list', idc_url, rma_url),
        ):
            response = self.client.get(reverse(page_name))
            self.assertEqual(response.status_code, 200)
            html = response.content.decode()
            # 사이드바는 현재 메뉴에 aria-current="page"를 붙인다
            active = re.search(rf'<a href="{re.escape(active_url)}"\s*([^>]*)>', html)
            inactive = re.search(rf'<a href="{re.escape(inactive_url)}"\s*([^>]*)>', html)
            self.assertIsNotNone(active)
            self.assertIsNotNone(inactive)
            self.assertIn('aria-current="page"', active.group(1))
            self.assertNotIn('aria-current', inactive.group(1))

    def test_rack_rejects_duplicates_overlap_and_unknown_shelves_without_losing_data(self):
        shelf = InstallBaseShelf.objects.create(install_base=self.asset, product=self.shelf_model, shelf_id='01')
        rows = self.rack_rows(shelf)
        self.assertEqual(self.place(rows).status_code, 200)
        for invalid in (rows + [rows[1]], [rows[0], {**rows[1], 'start_u': 2}], [{**rows[0], 'start_u': 42}]):
            self.assertEqual(self.place(invalid).status_code, 400)
            self.assertEqual(self.rack.placements.count(), 2)
        self.assertEqual(self.place([rows[0], {**rows[1], 'item_id': shelf.pk + 999}]).status_code, 404)
        self.assertEqual(self.rack.placements.count(), 2)

    def test_rack_rejects_malformed_payload_without_deleting_placements(self):
        RackPlacement.objects.create(rack=self.rack, asset=self.asset, start_u=1, height_u=2)
        for payload in ([], {}, {'placements': {}}, {'placements': [None]}, {'placements': 'invalid'}):
            response = self.client.post(reverse('rack_save_placements', args=[self.rack.pk]),
                                        json.dumps(payload), content_type='application/json')
            self.assertEqual(response.status_code, 400)
            self.assertEqual(self.rack.placements.count(), 1)

    def test_device_cannot_be_placed_in_two_racks(self):
        other = Rack.objects.create(customer=self.customer, idc_location=self.idc, name='Other rack', location='Test IDC')
        RackPlacement.objects.create(rack=other, asset=self.asset, start_u=1, height_u=2)
        response = self.place([{'item_type': 'asset', 'item_id': self.asset.pk, 'start_u': 1, 'height_u': 2}])
        self.assertEqual(response.status_code, 400)
        detail = self.client.get(reverse('rack_edit', args=[self.rack.pk]))
        self.assertFalse(any(item['item_type'] == 'asset' and item['id'] == self.asset.pk for item in detail.context['all_items']))

    def test_rack_rejects_fractional_or_boolean_identifiers_and_units(self):
        row = {'item_type': 'asset', 'item_id': self.asset.pk, 'start_u': 1, 'height_u': 2}
        for field in ('item_id', 'start_u', 'height_u'):
            for value in (1.5, True):
                with self.subTest(field=field, value=value):
                    self.assertEqual(self.place([{**row, field: value}]).status_code, 400)
        self.assertFalse(self.rack.placements.exists())

    def test_deleted_controller_and_shelf_are_not_rack_candidates(self):
        from django.utils import timezone
        InstallBaseShelf.objects.create(install_base=self.asset, product=self.shelf_model, shelf_id='01')
        self.asset.deleted_at = timezone.now()
        self.asset.save(update_fields=['deleted_at'])
        response = self.client.get(reverse('rack_edit', args=[self.rack.pk]))
        self.assertFalse(response.context['all_items'])

    def test_disk_model_can_be_registered_for_shelf_editor(self):
        response = self.client.post(reverse('add_part_ajax'), {
            'category': 'disk', 'part_number': 'SSD-15360', 'part_type': '15.36TB SSD',
        })
        self.assertEqual(response.status_code, 200)
        part = Part.objects.get(pk=response.json()['id'])
        form = InstallBaseForm(self.form_data([self.shelf_row(disks=[{'part_id': part.pk, 'quantity': 24}])]))
        self.assertTrue(form.is_valid(), form.errors)

    @skipUnless(shutil.which('node'), 'Node.js is needed to validate rendered JavaScript.')
    def test_rendered_form_and_rack_scripts_compile(self):
        for url in (reverse('installbase_create'), reverse('installbase_update', args=[self.asset.pk]),
                    reverse('installbase_detail', args=[self.asset.pk]), reverse('rack_detail', args=[self.rack.pk]),
                    reverse('rack_edit', args=[self.rack.pk]), reverse('dashboard')):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            for index, (attributes, script) in enumerate(re.findall(r'<script\b([^>]*)>(.*?)</script>', response.content.decode(), re.S)):
                if 'application/json' in attributes or 'src=' in attributes:
                    continue
                with self.subTest(url=url, script=index):
                    result = subprocess.run(['node', '--check'], input=script, text=True, capture_output=True)
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_dashboard_uses_domestic_and_world_installation_maps(self):
        self.idc.address = '서울특별시 금천구 가산디지털2로 23'
        self.idc.save(update_fields=['address'])
        overseas_idc = IDCLocation.objects.create(
            customer=self.customer, name='Equinix LA4', country='US', address='445 North Douglas Street, El Segundo, CA',
        )
        InstallBase.objects.create(
            customer=self.customer, product=self.controller_model, idc_location=overseas_idc,
            location='old free text location', country='US',
            cluster_name='overseas-cluster', serial_number_1='OVERSEAS-SERIAL', service_name='Test service',
            project='Test project', ontap_version='9.16.1', install_date=date(2026, 10, 15),
            maintenance_start=date(2026, 10, 15), service_level='4HR',
        )
        InstallBase.objects.create(
            customer=self.customer, product=self.controller_model, location='Equinix LA7', country='US',
            cluster_name='legacy-location-cluster', serial_number_1='LEGACY-LOCATION-SERIAL',
            service_name='Test service', project='Test project', ontap_version='9.16.1',
            install_date=date(2026, 10, 15), maintenance_start=date(2026, 10, 15), service_level='4HR',
        )

        response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.status_code, 200)
        map_data = response.context['dashboard_map_data']
        self.assertEqual(sum(point['count'] for point in map_data['world']), 1)
        self.assertEqual(sum(point['count'] for point in map_data['korea']), 1)
        self.assertEqual(map_data['world'][0]['label'], 'Equinix LA4')
        self.assertEqual(map_data['world'][0]['address'], overseas_idc.address)
        self.assertContains(response, 'id="worldMap"')
        self.assertContains(response, 'id="koreaMap"')
        self.assertContains(response, 'class="map-country"')
        self.assertContains(response, 'class="map-korea-region"', count=17)
        self.assertContains(response, 'data-region="서울특별시"')
        self.assertContains(response, 'data-region="제주특별자치도"')
        self.assertContains(response, 'map-korea-region-label--province')
        self.assertContains(response, '.map-stage.is-zoomed .map-korea-region-label--city')
        self.assertContains(response, 'data-map-connector')
        self.assertContains(response, 'data-expand-map="world"')
        self.assertContains(response, 'data-expand-map="korea"')
        self.assertContains(response, 'id="mapExpandDialog"')
        self.assertContains(response, 'expandDialog.showModal()')
        self.assertContains(response, 'Ctrl + 스크롤하면 지도를 확대/축소할 수 있습니다.')
        self.assertContains(response, 'enableMapZoom')
        self.assertContains(response, 'const maxScale = 10')
        self.assertContains(response, '1, maxScale')
        self.assertContains(response, 'data-map-base-radius')
        self.assertContains(response, "stage.classList.add('is-dragging')")
        self.assertContains(response, "Number(circle.getAttribute('data-map-base-radius')) / state.scale")
        self.assertContains(response, 'id="dashboard-map-data"')
        self.assertNotContains(response, "createElementNS(svgNamespace, 'title')")
        self.assertNotContains(response, 'countryChart')
        self.assertNotContains(response, 'chart.umd.min.js')

    def test_dashboard_counts_assets_without_any_disk_configuration(self):
        response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.context['operations_health']['disk_configuration_missing'], 1)

        internal_disk = InternalDisk.objects.create(
            install_base=self.asset, part=self.disk, quantity=4,
        )
        response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.context['operations_health']['disk_configuration_missing'], 0)

        internal_disk.delete()
        shelf = InstallBaseShelf.objects.create(
            install_base=self.asset, product=self.shelf_model, shelf_id='01',
        )
        response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.context['operations_health']['disk_configuration_missing'], 1)

        ShelfDisk.objects.create(shelf=shelf, part=self.disk, quantity=24)
        response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.context['operations_health']['disk_configuration_missing'], 0)

    def test_storage_list_shows_compact_health_badges(self):
        response = self.client.get(reverse('installbase_list'))
        row = response.context['installbases'].object_list[0]
        self.assertFalse(row.health_missing_idc)
        self.assertTrue(row.health_unplaced_rack)
        self.assertFalse(row.health_incomplete_switch)
        self.assertTrue(row.health_missing_disk_configuration)
        self.assertContains(response, 'Rack 미배치')
        self.assertContains(response, '디스크 구성 미입력')

        RackPlacement.objects.create(
            rack=self.rack, asset=self.asset, start_u=1, height_u=2,
        )
        InternalDisk.objects.create(
            install_base=self.asset, part=self.disk, quantity=4,
        )

        response = self.client.get(reverse('installbase_list'))
        row = response.context['installbases'].object_list[0]
        self.assertFalse(row.health_missing_idc)
        self.assertFalse(row.health_unplaced_rack)
        self.assertFalse(row.health_incomplete_switch)
        self.assertFalse(row.health_missing_disk_configuration)
        self.assertNotContains(response, 'class="miss"')

        self.asset.idc_location = None
        self.asset.is_switch_connected = True
        self.asset.save(update_fields=['idc_location', 'is_switch_connected'])

        response = self.client.get(reverse('installbase_list'))
        row = response.context['installbases'].object_list[0]
        self.assertTrue(row.health_missing_idc)
        self.assertFalse(row.health_unplaced_rack)
        self.assertTrue(row.health_incomplete_switch)
        self.assertFalse(row.health_missing_disk_configuration)
        self.assertContains(response, 'IDC 미지정')
        self.assertContains(response, '스위치 연결 미완료')

    def test_dashboard_map_uses_location_specific_coordinates(self):
        from .views import _dashboard_location

        self.assertEqual(
            _dashboard_location('CN', '북경 현대자동차 38 Xiaoyun Road Beijing')[1:],
            (39.9042, 116.4074),
        )
        self.assertEqual(
            _dashboard_location('US', '현대모비스 북미연구소 46501 Commerce Center Dr Plymouth MI')[1:],
            (42.3714, -83.4702),
        )
        self.assertEqual(
            _dashboard_location('US', 'Equinix LA4 445 North Douglas St El Segundo CA')[1:],
            (33.9192, -118.4165),
        )

    def test_dashboard_groups_idcs_registered_with_the_same_address(self):
        self.idc.address = '서울특별시 금천구 가산디지털2로 23'
        self.idc.save(update_fields=['address'])
        duplicate_idc = IDCLocation.objects.create(
            customer=self.customer,
            name='가산 IDC 중복 등록',
            country='KR',
            address=self.idc.address,
        )
        InstallBase.objects.create(
            customer=self.customer, product=self.controller_model, idc_location=duplicate_idc,
            country='KR', cluster_name='duplicate-idc-cluster', serial_number_1='DUPLICATE-IDC-SERIAL',
            service_name='Test service', project='Test project', ontap_version='9.16.1',
            install_date=date(2026, 10, 15), maintenance_start=date(2026, 10, 15), service_level='4HR',
        )

        response = self.client.get(reverse('dashboard'))
        korea_points = response.context['dashboard_map_data']['korea']
        self.assertEqual(len(korea_points), 1)
        self.assertEqual(korea_points[0]['count'], 2)
        self.assertIn('2개 IDC', korea_points[0]['label'])
        self.assertNotContains(response, 'spreadMarkers')

    def test_create_page_wires_customer_country_and_idc_controls(self):
        response = self.client.get(reverse('installbase_create'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "customerInput.dispatchEvent(new Event('change', {bubbles: true}))")
        self.assertNotContains(response, "{% url 'get_customers_ajax' %}")
        self.assertContains(response, '/ajax/get-customers/')
        self.assertContains(response, "'KR': '/media/ui/img/flags/kr.svg'")
        self.assertContains(response, "image.alt = selectedOption ? `${selectedOption.text} 국기` : '국기'")
        self.assertContains(response, 'function toggleSwitchFields(isSwitchless)')
        self.assertContains(response, "document.addEventListener('DOMContentLoaded', initializeRegistrationLookupControls)")
        self.assertNotContains(response, 'flagcdn.com')
        self.assertNotContains(response, "id: 'id_location'")
        self.assertContains(response, "id: 'id_country'")

    def test_idc_delete_removes_unused_location_and_blocks_used_location(self):
        unused = IDCLocation.objects.create(
            customer=self.customer, name='Unused IDC', address='서울특별시 중구 세종대로 110',
        )
        delete_url = reverse('idc_location_delete', args=[unused.pk])
        self.assertEqual(self.client.get(delete_url).status_code, 405)

        response = self.client.post(delete_url)
        self.assertRedirects(
            response,
            f"{reverse('idc_location_list')}?customer_type=existing&customer={self.customer.pk}",
            fetch_redirect_response=False,
        )
        unused.refresh_from_db()
        self.assertFalse(unused.is_active)

        response = self.client.post(reverse('idc_location_delete', args=[self.idc.pk]), follow=True)
        self.idc.refresh_from_db()
        self.assertFalse(self.idc.is_active)
        self.assertContains(response, '보관했습니다')

        response = self.client.post(reverse('idc_location_restore', args=[self.idc.pk]))
        self.assertRedirects(response, reverse('idc_location_list') + '?status=archived')
        self.idc.refresh_from_db()
        self.assertTrue(self.idc.is_active)

    def test_idc_customer_selector_only_shows_customers_with_active_devices(self):
        from django.utils import timezone

        no_device_customer = Customer.objects.create(name='No device customer')
        deleted_only_customer = Customer.objects.create(name='Deleted device customer')
        InstallBase.objects.create(
            customer=deleted_only_customer, product=self.controller_model, location='Legacy location',
            cluster_name='deleted-cluster', serial_number_1='DELETED-CUSTOMER-SERIAL',
            service_name='Test service', project='Test project', ontap_version='9.16.1',
            install_date=date(2026, 10, 15), maintenance_start=date(2026, 10, 15),
            service_level='4HR', deleted_at=timezone.now(),
        )

        response = self.client.get(reverse('idc_location_list'))
        customer_ids = set(response.context['customers'].values_list('pk', flat=True))
        self.assertEqual(response.context['customer_type'], 'existing')
        self.assertIn(self.customer.pk, customer_ids)
        self.assertNotIn(no_device_customer.pk, customer_ids)
        self.assertNotIn(deleted_only_customer.pk, customer_ids)

        response = self.client.get(reverse('idc_location_list'), {'customer_type': 'new'})
        customer_ids = set(response.context['customers'].values_list('pk', flat=True))
        self.assertEqual(response.context['customer_type'], 'new')
        self.assertNotIn(self.customer.pk, customer_ids)
        self.assertIn(no_device_customer.pk, customer_ids)
        self.assertIn(deleted_only_customer.pk, customer_ids)
        self.assertContains(response, '활성 장비가 없는 고객사만 표시합니다')

        response = self.client.post(reverse('idc_location_list'), {
            'customer_type': 'new',
            'customer': no_device_customer.pk,
            'country': 'KR',
            'name': 'New customer IDC',
            'address': '서울특별시 중구 세종대로 110',
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(IDCLocation.objects.filter(
            customer=no_device_customer,
            name='New customer IDC',
        ).exists())

        response = self.client.post(reverse('idc_location_list'), {
            'customer_type': 'existing',
            'customer': no_device_customer.pk,
            'country': 'KR',
            'name': 'Must not be created',
            'address': '서울특별시 중구 세종대로 110',
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(IDCLocation.objects.filter(
            customer=no_device_customer,
            name='Must not be created',
        ).exists())
        self.assertContains(response, '고객사를 선택하세요')

    def test_internal_disk_models_are_saved_updated_and_removed_with_total(self):
        url = reverse('installbase_update', args=[self.asset.pk])
        disks = [{'part_id': self.disk.pk, 'quantity': 4}, {'part_id': self.other_disk.pk, 'quantity': 8}]
        response = self.client.post(url, self.form_data([], internal_disks_payload=json.dumps(disks), internal_disk_count=199))
        self.assertEqual(response.status_code, 302)
        self.asset.refresh_from_db()
        self.assertEqual(self.asset.internal_disk_count, 12)
        self.assertEqual(dict(self.asset.internal_disks.values_list('part_id', 'quantity')), {self.disk.pk: 4, self.other_disk.pk: 8})
        response = self.client.get(url)
        self.assertEqual(response.context['initial_internal_disks'], disks)
        response = self.client.get(reverse('installbase_detail', args=[self.asset.pk]))
        self.assertContains(response, self.disk.part_number)
        self.assertContains(response, self.other_disk.part_number)
        response = self.client.post(url, self.form_data([], internal_disks_payload=json.dumps([{'part_id': self.other_disk.pk, 'quantity': 6}])))
        self.assertEqual(response.status_code, 302)
        self.asset.refresh_from_db()
        self.assertEqual(self.asset.internal_disk_count, 6)
        self.assertEqual(list(self.asset.internal_disks.values_list('part_id', 'quantity')), [(self.other_disk.pk, 6)])
        response = self.client.post(url, self.form_data([], internal_disks_payload='[]'))
        self.assertEqual(response.status_code, 302)
        self.asset.refresh_from_db()
        self.assertEqual(self.asset.internal_disk_count, 0)
        self.assertFalse(self.asset.internal_disks.exists())

    def test_internal_disk_payload_rejects_invalid_models_quantities_and_totals(self):
        not_disk = Part.objects.create(category='node', part_number='NODE-PART', part_type='Controller')
        payloads = ('{', '{}', '[null]',
                    json.dumps([{'part_id': not_disk.pk, 'quantity': 1}]),
                    json.dumps([{'part_id': self.disk.pk, 'quantity': 1}] * 2),
                    json.dumps([{'part_id': self.disk.pk, 'quantity': 7}, {'part_id': self.other_disk.pk, 'quantity': 6}]))
        for raw in payloads:
            with self.subTest(raw=raw):
                form = InstallBaseForm(self.form_data(internal_disks_payload=raw))
                self.assertFalse(form.is_valid())
                self.assertIn('internal_disks_payload', form.errors)
        for quantity in (0, -1, 1.5, True, 'abc', 201):
            with self.subTest(quantity=quantity):
                form = InstallBaseForm(self.form_data(internal_disks_payload=json.dumps([{'part_id': self.disk.pk, 'quantity': quantity}])))
                self.assertFalse(form.is_valid())
                self.assertIn('internal_disks_payload', form.errors)

    def test_zero_capacity_controller_accepts_no_internal_disks(self):
        product = Product.objects.create(lineup='FAS', model_name='No internal disks', max_disk_count=0)
        form = InstallBaseForm(self.form_data([], product=product.pk))
        self.assertFalse(form.is_valid())
        self.assertIn('internal_disks_payload', form.errors)
        form = InstallBaseForm(self.form_data([], product=product.pk, internal_disks_payload='[]'))
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save(commit=False).internal_disk_count, 0)

    def test_invalid_update_preserves_internal_disk_input_and_existing_data(self):
        InternalDisk.objects.create(install_base=self.asset, part=self.disk, quantity=2)
        disks = [{'part_id': self.other_disk.pk, 'quantity': 9}]
        response = self.client.post(reverse('installbase_update', args=[self.asset.pk]),
                                    self.form_data([], project='', internal_disks_payload=json.dumps(disks)))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.context['form']['internal_disks_payload'].value()), disks)
        self.assertEqual(list(self.asset.internal_disks.values_list('part_id', 'quantity')), [(self.disk.pk, 2)])

    def test_disk_configuration_precedes_switch_panel_and_legacy_specs_are_removed(self):
        for url in (reverse('installbase_create'), reverse('installbase_update', args=[self.asset.pk])):
            html = self.client.get(url).content.decode()
            self.assertLess(html.index('id="disk-shelf-configuration"'), html.index('Switch 연결 정보'))
            self.assertNotIn('id="id_internal_disk_count"', html)
            self.assertEqual(html.count('id="id_internal_disks_payload"'), 1)
            self.assertIn('장착 수량 (EA)', html)
            self.assertIn("disks: [{part_id: '', quantity: 1}]", html)
        for multi_node in (False, True):
            if multi_node:
                self.asset.pk = None
                self.asset.save()
            html = self.client.get(reverse('installbase_detail', args=[self.asset.pk])).content.decode()
            self.assertNotIn('Shelf Models', html)
            self.assertNotIn('Disk Configuration', html)


class MultiRackWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from .models import RackLayout
        cls.user = get_user_model().objects.create_user(username='rack-engineer')
        cls.customer = Customer.objects.create(name='Multi-rack customer')
        cls.idc = IDCLocation.objects.create(customer=cls.customer, name='Multi-rack IDC')
        cls.product = Product.objects.create(lineup='AFF', model_name='Rack Controller', unit_height=2)
        cls.shelf_product = Product.objects.create(device_type='shelf', model_name='Rack Shelf', unit_height=2, max_disk_count=24)
        cls.asset = InstallBase.objects.create(customer=cls.customer, product=cls.product, idc_location=cls.idc,
                                              location=cls.idc.name, cluster_name='multi-rack', serial_number_1='RACK-TEST',
                                              service_name='test', project='test', ontap_version='9.16.1',
                                              install_date=date(2026, 10, 15), maintenance_start=date(2026, 10, 15), service_level='4HR')
        cls.shelf = InstallBaseShelf.objects.create(install_base=cls.asset, product=cls.shelf_product, shelf_id='01')
        cls.layout = RackLayout.objects.create(service_name='test')
        cls.first = Rack.objects.create(layout=cls.layout, customer=cls.customer, idc_location=cls.idc, name='서버 랙 A-01',
                                        space_number='A-01', floor='9F', rack_type='server', location=f'{cls.idc.name} / 9F / A-01', total_u=42)
        cls.second = Rack.objects.create(layout=cls.layout, customer=cls.customer, idc_location=cls.idc, name='NetApp 스토리지 랙 A-02',
                                         space_number='A-02', floor='9F', location=f'{cls.idc.name} / 9F / A-02', total_u=24)

    def setUp(self):
        self.client.force_login(self.user)

    def row(self, kind='asset', **changes):
        return {'item_type': kind, 'item_id': self.asset.pk if kind == 'asset' else self.shelf.pk,
                'start_u': 1, 'height_u': 2, **changes}

    def save_layout(self, first=None, second=None, batches=None):
        if batches is None:
            batches = [{'rack_id': self.first.pk, 'placements': first or []}, {'rack_id': self.second.pk, 'placements': second or []}]
        return self.client.post(reverse('rack_save_placements', args=[self.first.pk]), json.dumps({'racks': batches}), content_type='application/json')

    def specs(self, count, prefix='NEW'):
        return [{'floor': '9F', 'space_number': f'{prefix}-{index}', 'rack_type': 'server' if index % 2 else 'netapp_storage',
                 'total_u': 42 + index} for index in range(count)]

    def create_layout(self, rows):
        return self.client.post(reverse('rack_create'), {'customer': self.customer.pk, 'idc_location': self.idc.pk,
                                                        'service_mode': 'existing', 'service_name': 'test',
                                                        'racks_payload': json.dumps(rows)})

    def test_create_one_two_and_ten_racks_in_one_layout(self):
        from .models import RackLayout
        for count in (1, 2, 10):
            with self.subTest(count=count):
                before = RackLayout.objects.count()
                response = self.create_layout(self.specs(count, prefix=f'NEW-{count}'))
                self.assertEqual(response.status_code, 302)
                self.assertEqual(RackLayout.objects.count(), before + 1)
                group = RackLayout.objects.latest('pk')
                self.assertEqual(group.racks.count(), count)
                self.assertEqual(group.service_name, 'test')
                page = self.client.get(response.url)
                self.assertEqual(page.status_code, 200)
                self.assertEqual(len(page.context['racks']), count)
                self.assertEqual(page.context['is_multi_rack'], count > 1)

    def test_invalid_rack_count_or_data_never_creates_partial_layout(self):
        from .models import RackLayout
        original = (Rack.objects.count(), RackLayout.objects.count())
        for rows in ([], self.specs(11), {}, [None], [self.specs(1)[0], {**self.specs(1)[0], 'space_number': 'OTHER', 'total_u': 101}],
                     [self.specs(1)[0], self.specs(1)[0]], [{**self.specs(1)[0], 'floor': ''}],
                     [{**self.specs(1)[0], 'total_u': 1.5}], [{**self.specs(1)[0], 'rack_type': 'invalid'}]):
            with self.subTest(rows=rows):
                response = self.create_layout(rows)
                self.assertEqual(response.status_code, 200)
                self.assertEqual((Rack.objects.count(), RackLayout.objects.count()), original)

    def test_duplicate_existing_rack_rejects_entire_creation(self):
        from .models import RackLayout
        before = (Rack.objects.count(), RackLayout.objects.count())
        rows = self.specs(1) + [{'floor': '9F', 'space_number': 'A-01', 'rack_type': 'server', 'total_u': 42}]
        response = self.create_layout(rows)
        self.assertEqual(response.status_code, 200)
        self.assertEqual((Rack.objects.count(), RackLayout.objects.count()), before)
        self.assertEqual(len(response.context['initial_racks']), 2)

    def test_multi_rack_create_rejects_another_customers_idc(self):
        other_customer = Customer.objects.create(name='Other rack customer')
        other_idc = IDCLocation.objects.create(customer=other_customer, name='Other rack IDC')
        response = self.client.post(reverse('rack_create'), {'customer': self.customer.pk, 'idc_location': other_idc.pk,
                                                           'racks_payload': json.dumps(self.specs(2))})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Rack.objects.count(), 2)

    def test_same_u_in_different_racks_and_shelf_with_controller_in_layout(self):
        response = self.save_layout([self.row()], [self.row('shelf')])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(RackPlacement.objects.count(), 2)
        page = self.client.get(reverse('rack_edit', args=[self.second.pk]))
        self.assertEqual({item['rack_id'] for item in page.context['placements']}, {self.first.pk, self.second.pk})
        self.assertEqual(len(page.context['racks_json']), 2)

    def test_multi_rack_order_can_be_changed_and_persists(self):
        payload = {
            'edit_racks': True,
            'racks': [
                {'rack_id': self.second.pk, 'placements': []},
                {'rack_id': self.first.pk, 'placements': []},
            ],
        }
        response = self.client.post(
            reverse('rack_save_placements', args=[self.first.pk]),
            json.dumps(payload), content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.first.refresh_from_db(); self.second.refresh_from_db()
        self.assertEqual((self.second.layout_order, self.first.layout_order), (0, 1))
        page = self.client.get(reverse('rack_detail', args=[self.first.pk]))
        self.assertEqual([rack.pk for rack in page.context['racks']], [self.second.pk, self.first.pk])
        self.assertContains(self.client.get(reverse('rack_edit', args=[self.first.pk])), 'move-rack-left')

    def test_existing_rack_number_can_be_edited_inline_and_persists(self):
        payload = {
            'edit_racks': True,
            'racks': [
                {'rack_id': self.first.pk, 'space_number': 'A-09', 'placements': []},
                {'rack_id': self.second.pk, 'space_number': self.second.space_number, 'placements': []},
            ],
        }
        response = self.client.post(
            reverse('rack_save_placements', args=[self.first.pk]),
            json.dumps(payload), content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.first.refresh_from_db()
        self.assertEqual(self.first.space_number, 'A-09')
        self.assertEqual(self.first.name, '서버 랙 A-09')
        self.assertIn('/ 9F / A-09', self.first.location)
        page = self.client.get(reverse('rack_edit', args=[self.first.pk]))
        self.assertContains(page, 'edit-rack-number')
        self.assertContains(page, f'data-rack-id="{self.first.pk}" aria-label="A-09 랙 번호 수정"')
        self.assertContains(page, '<span class="rack-space-label">A-09</span>')
        self.assertContains(page, reverse('rack_update_number', args=[999999]))
        self.assertContains(page, 'A-09')

        self.second.rack_type = Rack.RACK_TYPE_SERVER
        self.second.save(update_fields=['rack_type'])
        duplicate = {**payload, 'racks': [
            {'rack_id': self.first.pk, 'space_number': self.second.space_number, 'placements': []},
            {'rack_id': self.second.pk, 'space_number': self.second.space_number, 'placements': []},
        ]}
        self.assertEqual(self.client.post(
            reverse('rack_save_placements', args=[self.first.pk]),
            json.dumps(duplicate), content_type='application/json',
        ).status_code, 400)

    def test_rack_number_blur_update_refreshes_equipment_locations(self):
        RackPlacement.objects.create(rack=self.first, asset=self.asset, start_u=5, height_u=2)
        self.asset.rack_space = f'{self.first.name} U5-U6'
        self.asset.save(update_fields=['rack_space'])
        response = self.client.post(
            reverse('rack_update_number', args=[self.first.pk]),
            json.dumps({'space_number': 'LIVE-02'}), content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.first.refresh_from_db(); self.asset.refresh_from_db()
        self.assertEqual(self.first.space_number, 'LIVE-02')
        self.assertEqual(self.first.name, '서버 랙 LIVE-02')
        self.assertEqual(self.asset.rack_space, '서버 랙 LIVE-02 U5-U6')

        self.second.rack_type = Rack.RACK_TYPE_SERVER
        self.second.floor = self.first.floor
        self.second.save(update_fields=['rack_type', 'floor'])
        duplicate = self.client.post(
            reverse('rack_update_number', args=[self.first.pk]),
            json.dumps({'space_number': self.second.space_number}), content_type='application/json',
        )
        self.assertEqual(duplicate.status_code, 400)

    def test_rack_height_can_be_edited_and_cannot_cut_off_equipment(self):
        RackPlacement.objects.create(rack=self.first, asset=self.asset, start_u=41, height_u=2)
        too_short = self.client.post(
            reverse('rack_update_height', args=[self.first.pk]),
            json.dumps({'total_u': 40}), content_type='application/json',
        )
        self.assertEqual(too_short.status_code, 400)
        self.first.refresh_from_db()
        self.assertEqual(self.first.total_u, 42)

        taller = self.client.post(
            reverse('rack_update_height', args=[self.first.pk]),
            json.dumps({'total_u': 48}), content_type='application/json',
        )
        self.assertEqual(taller.status_code, 200)
        self.first.refresh_from_db()
        self.assertEqual(self.first.total_u, 48)

        page = self.client.get(reverse('rack_edit', args=[self.first.pk]))
        self.assertContains(page, f'data-rack-id="{self.first.pk}" aria-label="A-01 랙 높이 수정"')
        self.assertContains(page, 'aria-label="A-01 랙 높이 수정">수정</button><span class="rack-height-label')
        self.assertContains(page, reverse('rack_update_height', args=[999999]))

    def test_height_reduction_and_equipment_move_save_atomically(self):
        RackPlacement.objects.create(rack=self.first, asset=self.asset, start_u=41, height_u=2)
        payload = {
            'edit_racks': True,
            'racks': [
                {'rack_id': self.first.pk, 'space_number': self.first.space_number,
                 'total_u': 10, 'placements': [self.row(start_u=1)]},
                {'rack_id': self.second.pk, 'space_number': self.second.space_number,
                 'total_u': self.second.total_u, 'placements': []},
            ],
        }
        response = self.client.post(
            reverse('rack_save_placements', args=[self.first.pk]),
            json.dumps(payload), content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.first.refresh_from_db()
        placement = RackPlacement.objects.get(asset=self.asset)
        self.assertEqual(self.first.total_u, 10)
        self.assertEqual((placement.start_u, placement.height_u), (1, 2))

    def test_invalid_second_rack_preserves_entire_previous_layout(self):
        self.assertEqual(self.save_layout([self.row()], [self.row('shelf')]).status_code, 200)
        old = list(RackPlacement.objects.order_by('pk').values_list('pk', 'rack_id', 'start_u', 'height_u'))
        for bad in ([self.row('shelf', start_u=24)], [self.row('shelf'), self.row('shelf')]):
            self.assertEqual(self.save_layout([self.row(start_u=5)], bad).status_code, 400)
            self.assertEqual(list(RackPlacement.objects.order_by('pk').values_list('pk', 'rack_id', 'start_u', 'height_u')), old)

    def test_same_device_cannot_be_placed_in_two_racks_of_layout(self):
        self.assertEqual(self.save_layout([self.row()], [self.row()]).status_code, 400)
        self.assertFalse(RackPlacement.objects.exists())

    def test_all_members_are_required_and_foreign_or_duplicate_racks_are_rejected(self):
        self.assertEqual(self.save_layout([self.row()]).status_code, 200)
        for batches in ([{'rack_id': self.first.pk, 'placements': []}],
                        [{'rack_id': self.first.pk, 'placements': []}] * 2,
                        [{'rack_id': self.first.pk, 'placements': []}, {'rack_id': self.second.pk + 999, 'placements': []}]):
            self.assertEqual(self.save_layout(batches=batches).status_code, 400)
            self.assertEqual(RackPlacement.objects.count(), 1)
        response = self.client.post(reverse('rack_save_placements', args=[self.first.pk]), json.dumps({'placements': []}), content_type='application/json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(RackPlacement.objects.count(), 1)

    def test_shelf_cannot_remain_without_its_controller_in_layout(self):
        self.assertEqual(self.save_layout([self.row()], [self.row('shelf')]).status_code, 200)
        self.assertEqual(self.save_layout([], [self.row('shelf')]).status_code, 400)
        self.assertEqual(RackPlacement.objects.count(), 2)

    def test_equipment_can_move_between_layout_members(self):
        self.assertEqual(self.save_layout([self.row()], [self.row('shelf')]).status_code, 200)
        self.assertEqual(self.save_layout([self.row('shelf')], [self.row()]).status_code, 200)
        self.assertEqual(RackPlacement.objects.get(asset=self.asset).rack_id, self.second.pk)
        self.assertEqual(RackPlacement.objects.get(shelf=self.shelf).rack_id, self.first.pk)
        self.asset.refresh_from_db()
        self.assertIn(self.second.name, self.asset.rack_space)

    def test_equipment_in_other_layout_is_not_available(self):
        outside = Rack.objects.create(customer=self.customer, idc_location=self.idc, name='OUTSIDE', location='Outside')
        RackPlacement.objects.create(rack=outside, asset=self.asset, start_u=1, height_u=2)
        self.assertEqual(self.save_layout([self.row()]).status_code, 400)
        page = self.client.get(reverse('rack_edit', args=[self.first.pk]))
        self.assertFalse(any(item['item_type'] == 'asset' for item in page.context['all_items']))

    def test_delete_controller_rack_with_shelf_on_sibling_is_blocked(self):
        self.assertEqual(self.save_layout([self.row()], [self.row('shelf')]).status_code, 200)
        response = self.client.post(reverse('rack_delete', args=[self.first.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(Rack.objects.filter(pk=self.first.pk).exists())
        self.assertEqual(self.save_layout([self.row()], []).status_code, 200)
        self.client.post(reverse('rack_delete', args=[self.first.pk]))
        # 보관하지 않고 실제로 지운다. 같은 구성도의 다른 Rack과 구성도는 남는다
        self.assertFalse(Rack.objects.filter(pk=self.first.pk).exists())
        self.assertTrue(Rack.objects.filter(pk=self.second.pk, layout=self.layout).exists())

    def test_move_rack_to_other_service_keeps_placements_and_removes_empty_layout(self):
        from .models import RackLayout
        other_layout = RackLayout.objects.create(service_name='other')
        Rack.objects.create(layout=other_layout, customer=self.customer, idc_location=self.idc, name='서버 랙 B-01',
                            space_number='B-01', floor='9F', rack_type='server', location='x', layout_order=3, total_u=42)
        self.assertEqual(self.save_layout([], [self.row()]).status_code, 200)
        editor = self.client.get(reverse('rack_edit', args=[self.first.pk]))
        self.assertEqual([t['id'] for t in editor.context['move_targets']], [other_layout.pk])
        self.assertContains(editor, reverse('rack_move_service', args=[self.second.pk]))
        response = self.client.post(reverse('rack_move_service', args=[self.second.pk]), {'target': str(other_layout.pk)})
        self.assertRedirects(response, reverse('rack_edit', args=[self.second.pk]))
        self.second.refresh_from_db()
        self.assertEqual((self.second.layout_id, self.second.layout_order), (other_layout.pk, 4))
        self.assertEqual(RackPlacement.objects.get(asset=self.asset).rack_id, self.second.pk)
        self.client.post(reverse('rack_move_service', args=[self.first.pk]), {'target': 'new', 'service_name': '새 서비스'})
        self.first.refresh_from_db()
        self.assertEqual(self.first.layout.service_name, '새 서비스')
        self.assertFalse(RackLayout.objects.filter(pk=self.layout.pk).exists())

    def test_move_rack_to_other_service_is_blocked_for_split_controller_or_foreign_layout(self):
        from .models import RackLayout
        self.assertEqual(self.save_layout([self.row()], [self.row('shelf')]).status_code, 200)
        self.client.post(reverse('rack_move_service', args=[self.second.pk]), {'target': 'new', 'service_name': 'split'})
        self.assertEqual(Rack.objects.get(pk=self.second.pk).layout_id, self.layout.pk)
        stranger = Customer.objects.create(name='Other customer')
        foreign = RackLayout.objects.create(service_name='foreign')
        Rack.objects.create(layout=foreign, customer=stranger, name='x', space_number='Z-01', floor='1F', location='x', total_u=42)
        self.client.post(reverse('rack_move_service', args=[self.first.pk]), {'target': str(foreign.pk)})
        self.client.post(reverse('rack_move_service', args=[self.first.pk]), {'target': 'new', 'service_name': ''})
        self.assertEqual(Rack.objects.get(pk=self.first.pk).layout_id, self.layout.pk)
        self.assertEqual(self.client.get(reverse('rack_move_service', args=[self.first.pk])).status_code, 405)

    def test_blank_metadata_is_saved_per_rack(self):
        first = self.row('blank', item_id=-1, height_u=1, note='Patch panel')
        second = self.row('blank', item_id=-1, height_u=3, note='Reserved')
        self.assertEqual(self.save_layout([first], [second]).status_code, 200)
        self.assertEqual(self.first.placements.get().blank_note, 'Patch panel')
        self.assertEqual(self.second.placements.get().height_u, 3)
        self.assertEqual(self.save_layout([first], [{**second, 'note': ''}]).status_code, 200)
        self.assertEqual(self.second.placements.get().blank_note, 'Blank')

    def test_list_titles_use_service_name_with_smaller_rack_numbers(self):
        page = self.client.get(reverse('rack_list'))
        self.assertContains(page, '>A-01 / A-02 <span class="ib-pill">멀티랙 2대</span>')
        self.assertContains(page, '<td class="svc">test</td>')
        self.assertNotContains(page, 'class="svc none"')
        page = self.client.get(reverse('rack_edit', args=[self.first.pk]))
        self.assertContains(page, 'id="storageRack"')
        self.assertContains(page, f'id="rack-grid-{self.first.pk}"')
        self.assertContains(page, f'id="rack-grid-{self.second.pk}"')
        self.assertNotContains(page, 'selectedDeviceName')
        self.assertNotContains(page, 'class="start"')
        self.assertNotContains(page, 'class="height"')

    def test_create_supports_existing_and_new_services_and_existing_is_default(self):
        from .models import RackLayout
        page = self.client.get(reverse('rack_create'))
        self.assertContains(page, 'name="service_mode" value="existing" class="peer sr-only" checked')
        self.assertContains(page, reverse('rack_service_names_ajax'))

        response = self.client.get(reverse('rack_service_names_ajax'), {
            'customer_id': self.customer.pk, 'idc_location_id': self.idc.pk,
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['services'], ['test'])

        response = self.client.post(reverse('rack_create'), {
            'customer': self.customer.pk, 'idc_location': self.idc.pk,
            'service_mode': 'new', 'service_name': '신규 백업 서비스',
            'racks_payload': json.dumps(self.specs(1, prefix='SERVICE')),
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(RackLayout.objects.latest('pk').service_name, '신규 백업 서비스')

    def test_service_name_can_be_edited_for_the_whole_layout(self):
        response = self.client.post(
            reverse('rack_update_service', args=[self.second.pk]),
            json.dumps({'service_name': '변경된 서비스'}), content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.layout.refresh_from_db()
        self.assertEqual(self.layout.service_name, '변경된 서비스')
        page = self.client.get(reverse('rack_edit', args=[self.first.pk]))
        self.assertContains(page, '변경된 서비스')
        self.assertContains(page, 'edit-rack-service')
        self.assertContains(page, reverse('rack_update_service', args=[999999]))

    def test_list_groups_layouts_and_keeps_legacy_racks_separate(self):
        from .models import RackLayout
        other_layout = RackLayout.objects.create()
        for index in range(2):
            Rack.objects.create(layout=other_layout, customer=self.customer, idc_location=self.idc,
                                name=f'Other {index}', location=f'Other {index}', space_number=f'B-0{index + 1}')
            Rack.objects.create(customer=self.customer, idc_location=self.idc,
                                name=f'Legacy {index}', location=f'Legacy {index}', space_number=f'C-0{index + 1}')
        self.save_layout([self.row()], [self.row('shelf')])
        page = self.client.get(reverse('rack_list'))
        self.assertContains(page, 'data-rack-card=', count=4)
        groups = page.context['rack_groups']
        self.assertEqual(sorted(len(group['members']) for group in groups), [1, 1, 2, 2])
        group = next(group for group in groups if group['rack'].layout_id == self.layout.pk)
        self.assertEqual(group['placement_count'], 2)
        self.assertEqual(group['title'], 'A-01 / A-02')
        self.assertEqual(group['height_label'], f'{self.first.total_u}U × 2' if self.first.total_u == self.second.total_u else f'{self.first.total_u}U / {self.second.total_u}U')
        self.assertContains(page, reverse('rack_detail', args=[group['rack'].pk]))
        self.assertNotContains(page, f'action="{reverse("rack_delete", args=[self.first.pk])}"')
        self.assertContains(page, '>구성도 조회</a>', count=4)

    def test_list_shows_all_racks_on_one_page_with_filters(self):
        self.customer.logo.name = 'customer_logos/example.png'
        self.customer.save(update_fields=['logo'])
        page = self.client.get(reverse('rack_list'))
        self.assertContains(page, 'src="/media/customer_logos/example.png"', count=2)
        self.assertContains(page, 'id="rackSearch"')
        self.assertContains(page, f'data-customer-filter="{self.customer.pk}"')
        section = f'rk-{self.customer.pk}-idc-{self.idc.pk}'
        self.assertContains(page, f'data-jump="{section}"')
        self.assertContains(page, f'id="{section}"')
        self.assertContains(page, f'data-href="{reverse("rack_detail", args=[self.first.pk])}"')

    def test_cards_open_read_only_view_and_edit_button_opens_editor(self):
        self.save_layout([self.row()], [self.row('shelf')])
        listing = self.client.get(reverse('rack_list'))
        self.assertContains(listing, f'href="{reverse("rack_detail", args=[self.first.pk])}"')
        self.assertEqual(listing.content.decode().count('method="post"'), 1)  # 사이드바 로그아웃(POST) 말고는 목록에 POST 폼이 없어야 한다
        page = self.client.get(reverse('rack_detail', args=[self.second.pk]))
        self.assertTemplateUsed(page, 'installbase/rack_view.html')
        self.assertContains(page, f'href="{reverse("rack_edit", args=[self.second.pk])}"')
        self.assertContains(page, f'action="{reverse("rack_layout_delete", args=[self.second.pk])}"')
        self.assertContains(page, f'id="rack-grid-{self.first.pk}"')
        self.assertContains(page, f'id="rack-grid-{self.second.pk}"')
        self.assertContains(page, self.product.model_name)
        self.assertContains(page, self.shelf_product.model_name)
        for editor_control in ('id="addRack"', 'id="storagePicker"', 'id="saveBtn"', 'class="remove-rack', 'function attachDrag', 'blank-note" type='):
            self.assertNotContains(page, editor_control)
        editor = self.client.get(reverse('rack_edit', args=[self.second.pk]))
        self.assertTemplateUsed(editor, 'installbase/rack_detail.html')
        self.assertContains(editor, 'id="saveBtn"')
        self.assertContains(editor, 'pointerdown')
        self.assertContains(editor, 'const controllerContext')
        self.assertContains(editor, '클러스터 ${item.cluster}')
        # 처음부터 있던 랙에도 좌우 이동 버튼이 있어야 한다(맨 앞 왼쪽·맨 뒤 오른쪽은 꺼짐)
        self.assertContains(editor, f'class="move-rack move-rack-left" data-rack-id="{self.first.pk}" data-direction="-1"')
        self.assertContains(editor, f'class="move-rack move-rack-right" data-rack-id="{self.second.pk}" data-direction="1"')
        self.assertNotContains(page, 'class="move-rack')

    def test_rack_information_and_image_exports_are_available_in_view_and_editor(self):
        disk = Part.objects.create(category='disk', part_number='RACK-SSD-15360', part_type='15.36TB SSD')
        InternalDisk.objects.create(install_base=self.asset, part=disk, quantity=8)
        self.asset.node_name_1 = 'rack-node01'
        self.asset.node_name_2 = 'rack-node02'
        self.asset.save(update_fields=['node_name_1', 'node_name_2'])
        self.save_layout([self.row()], [self.row('shelf')])
        for name in ('rack_detail', 'rack_edit'):
            page = self.client.get(reverse(name, args=[self.first.pk]))
            self.assertContains(page, 'id="saveAllRackImage"')
            self.assertContains(page, 'class="rack-image-save"', count=2)
            self.assertContains(page, 'class="rack-info-toggle"', count=2)
            self.assertContains(page, 'rack-interactions.js')
            self.assertContains(page, 'rack-info-card-shelf')
            self.assertContains(page, 'rack-shelf-info-table')
            controller = next(item for item in page.context['placements'] if item['item_type'] == 'asset')
            self.assertEqual(controller['details'], [
                ['모델', ' · '.join(filter(None, [self.asset.product.model_name, self.asset.ontap_version]))],
                ['노드 이름', 'rack-node01 / rack-node02'],
                ['시리얼 번호', self.asset.serial_number_1],
                ['장착 디스크', 'RACK-SSD-15360 x 8EA'],
            ])
            shelf = next(item for item in page.context['placements'] if item['item_type'] == 'shelf')
            # 수량은 장착 디스크(모델 x 장수)로 보이므로 따로 두지 않는다
            self.assertEqual([label for label, value in shelf['details']], ['Shelf ID', '시리얼 번호', '장착 디스크'])
            self.assertNotContains(page, "['메모', placement.note")  # Blank는 제목이 곧 메모
            self.assertEqual(dict(shelf['details'])['시리얼 번호'], self.shelf.serial_number)
            self.assertEqual(dict(shelf['details'])['Shelf ID'], self.shelf.shelf_id)
            self.assertEqual(shelf['connected_nodes'], 'rack-node01 / rack-node02')
            if name == 'rack_edit':
                self.assertContains(page, '연결 노드 ${item.connected_nodes}')
            self.assertEqual(page.context['rack_export_meta']['customer'], self.customer.name)

    def test_delete_layout_removes_all_members_and_keeps_equipment_and_other_layouts(self):
        from .models import RackLayout
        self.save_layout([self.row()], [self.row('shelf')])
        outside = Rack.objects.create(customer=self.customer, idc_location=self.idc, name='Outside', location='Elsewhere')
        response = self.client.post(reverse('rack_layout_delete', args=[self.second.pk]))
        self.assertRedirects(response, reverse('rack_list'))
        self.assertFalse(Rack.objects.filter(pk__in=[self.first.pk, self.second.pk]).exists())
        self.assertFalse(RackLayout.objects.filter(pk=self.layout.pk).exists())
        self.assertFalse(RackPlacement.objects.exists())
        self.assertNotContains(self.client.get(f"{reverse('rack_list')}?status=archived"), '완전 삭제')
        self.assertTrue(Rack.objects.filter(pk=outside.pk).exists())
        self.assertTrue(InstallBaseShelf.objects.filter(pk=self.shelf.pk).exists())
        self.asset.refresh_from_db()
        self.assertEqual(self.asset.rack_space, '')

    def archive(self, *racks):
        # 삭제는 이제 바로 지우므로, 예전에 보관된 Rack의 복구·완전 삭제는 보관 상태를 직접 만들어 확인한다
        from .rack_views import _archive_racks
        _archive_racks(list(racks))

    def test_archived_layout_restores_racks_and_placements(self):
        self.assertEqual(self.save_layout([self.row()], [self.row('shelf')]).status_code, 200)
        self.archive(self.first, self.second)
        self.assertEqual(RackPlacement.objects.count(), 0)
        self.assertEqual(Rack.objects.filter(layout=self.layout, deleted_at__isnull=False).count(), 2)
        self.assertRedirects(self.client.post(
            reverse('rack_restore', args=[self.first.pk])
        ), reverse('rack_list'))
        self.assertEqual(Rack.objects.filter(layout=self.layout, deleted_at__isnull=True).count(), 2)
        self.assertEqual(RackPlacement.objects.count(), 2)

    def test_archived_layout_can_be_permanently_deleted_without_deleting_equipment(self):
        from .models import RackLayout
        self.assertEqual(self.save_layout([self.row()], [self.row('shelf')]).status_code, 200)
        self.archive(self.first, self.second)
        archived = self.client.get(f"{reverse('rack_list')}?status=archived")
        self.assertContains(archived, reverse('rack_permanent_delete', args=[self.first.pk]))
        self.assertContains(archived, '완전 삭제')
        response = self.client.post(
            reverse('rack_permanent_delete', args=[self.first.pk]),
            {'confirmation': 'permanent'},
        )
        self.assertRedirects(response, f"{reverse('rack_list')}?status=archived")
        self.assertFalse(Rack.objects.filter(layout_id=self.layout.pk).exists())
        self.assertFalse(RackLayout.objects.filter(pk=self.layout.pk).exists())
        self.assertTrue(InstallBase.objects.filter(pk=self.asset.pk).exists())
        self.assertTrue(InstallBaseShelf.objects.filter(pk=self.shelf.pk).exists())

    def test_permanent_delete_removes_only_archived_members_when_layout_is_partly_active(self):
        from .models import RackLayout
        self.archive(self.first)
        response = self.client.post(
            reverse('rack_permanent_delete', args=[self.first.pk]),
            {'confirmation': 'permanent'},
        )
        self.assertRedirects(response, f"{reverse('rack_list')}?status=archived")
        self.assertFalse(Rack.objects.filter(pk=self.first.pk).exists())
        self.assertTrue(Rack.objects.filter(pk=self.second.pk, deleted_at__isnull=True).exists())
        self.assertTrue(RackLayout.objects.filter(pk=self.layout.pk).exists())

    def test_permanent_delete_requires_archived_rack_post_and_confirmation(self):
        url = reverse('rack_permanent_delete', args=[self.first.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url, {'confirmation': 'permanent'}).status_code, 404)
        self.archive(self.first)
        self.assertRedirects(
            self.client.post(url),
            f"{reverse('rack_list')}?status=archived",
        )
        self.assertTrue(Rack.objects.filter(pk=self.first.pk).exists())

    def test_delete_layout_requires_post_and_csrf_and_handles_legacy_single_rack(self):
        from django.test import Client
        url = reverse('rack_layout_delete', args=[self.first.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        self.assertEqual(csrf_client.post(url).status_code, 403)
        self.assertTrue(Rack.objects.filter(pk=self.first.pk).exists())
        self.first.layout = None
        self.first.save(update_fields=['layout'])
        RackPlacement.objects.create(rack=self.first, asset=self.asset, start_u=1, height_u=2)
        self.assertRedirects(self.client.post(url), reverse('rack_list'))
        self.assertFalse(Rack.objects.filter(pk=self.first.pk).exists())
        self.assertTrue(Rack.objects.filter(pk=self.second.pk).exists())
        self.assertTrue(InstallBase.objects.filter(pk=self.asset.pk).exists())

    def test_delete_layout_blocks_a_shelf_left_in_another_layout(self):
        self.save_layout([self.row()])
        outside = Rack.objects.create(customer=self.customer, idc_location=self.idc, name='Outside', location='Elsewhere')
        RackPlacement.objects.create(rack=outside, shelf=self.shelf, start_u=1, height_u=2)
        response = self.client.post(reverse('rack_layout_delete', args=[self.first.pk]))
        self.assertRedirects(response, reverse('rack_detail', args=[self.first.pk]))
        self.assertEqual(self.layout.racks.count(), 2)
        self.assertEqual(RackPlacement.objects.count(), 2)

    @skipUnless(shutil.which('node'), 'Node.js is needed to validate rendered JavaScript.')
    def test_multi_rack_create_and_detail_scripts_compile(self):
        for url in (reverse('rack_list'), reverse('rack_create'), reverse('rack_detail', args=[self.first.pk]), reverse('rack_edit', args=[self.first.pk])):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            for index, (attributes, script) in enumerate(re.findall(r'<script\b([^>]*)>(.*?)</script>', response.content.decode(), re.S)):
                if 'application/json' in attributes or 'src=' in attributes:
                    continue
                with self.subTest(url=url, script=index):
                    result = subprocess.run(['node', '--check'], input=script, text=True, capture_output=True)
                    self.assertEqual(result.returncode, 0, result.stderr)



    def edit_racks(self, batches):
        return self.client.post(reverse('rack_save_placements', args=[self.first.pk]),
                                json.dumps({'edit_racks': True, 'racks': batches}), content_type='application/json')

    def new_rack(self, temporary_id=-1, **changes):
        return {**self.specs(1)[0], 'rack_id': temporary_id, 'placements': [], **changes}

    def test_existing_single_rack_upgrades_to_multi_rack_with_equipment(self):
        self.first.layout = None
        self.first.save(update_fields=['layout'])
        RackPlacement.objects.create(rack=self.first, asset=self.asset, start_u=7, height_u=2)
        response = self.edit_racks([{'rack_id': self.first.pk, 'placements': [self.row(start_u=7)]}, self.new_rack()])
        self.assertEqual(response.status_code, 200, response.content)
        self.first.refresh_from_db()
        self.assertIsNotNone(self.first.layout_id)
        self.assertEqual(self.first.layout.racks.count(), 2)
        self.assertEqual(self.first.placements.get().start_u, 7)
        self.assertEqual(response.json()['redirect_url'], reverse('rack_detail', args=[self.first.pk]))

    def test_existing_layout_can_grow_to_ten_but_not_eleven(self):
        batches = [{'rack_id': rack.pk, 'placements': []} for rack in (self.first, self.second)]
        batches += [self.new_rack(-index, space_number=f'ADDED-{index}') for index in range(1, 9)]
        self.assertEqual(self.edit_racks(batches).status_code, 200)
        self.assertEqual(self.layout.racks.count(), 10)
        batches = [{'rack_id': rack.pk, 'placements': []} for rack in self.layout.racks.all()]
        self.assertEqual(self.edit_racks(batches + [self.new_rack()]).status_code, 400)
        self.assertEqual(self.layout.racks.count(), 10)

    def test_invalid_placement_rolls_back_new_rack_and_legacy_layout_conversion(self):
        from .models import RackLayout
        self.first.layout = None
        self.first.save(update_fields=['layout'])
        RackPlacement.objects.create(rack=self.first, asset=self.asset, start_u=7, height_u=2)
        before = (Rack.objects.count(), RackLayout.objects.count())
        response = self.edit_racks([{'rack_id': self.first.pk, 'placements': [self.row(start_u=99)]}, self.new_rack()])
        self.assertEqual(response.status_code, 400)
        self.first.refresh_from_db()
        self.assertIsNone(self.first.layout_id)
        self.assertEqual((Rack.objects.count(), RackLayout.objects.count()), before)
        self.assertEqual(self.first.placements.get().start_u, 7)

    def test_remove_rack_and_move_its_equipment_to_new_rack_atomically(self):
        self.assertEqual(self.save_layout([self.row()], [self.row('shelf')]).status_code, 200)
        response = self.edit_racks([{'rack_id': self.second.pk, 'placements': [self.row('shelf')]},
                                    self.new_rack(placements=[self.row(start_u=5)])])
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(Rack.objects.filter(pk=self.first.pk, deleted_at__isnull=True).exists())
        self.assertEqual(response.json()['redirect_url'], reverse('rack_detail', args=[self.second.pk]))
        self.assertEqual(RackPlacement.objects.get(asset=self.asset).start_u, 5)
        self.assertEqual(self.layout.racks.filter(deleted_at__isnull=True).count(), 2)

    def test_remove_populated_rack_preserves_registered_equipment(self):
        self.save_layout([self.row(), self.row('shelf', start_u=3)])
        response = self.edit_racks([{'rack_id': self.second.pk, 'placements': []}])
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Rack.objects.filter(pk=self.first.pk, deleted_at__isnull=True).exists())
        self.assertTrue(InstallBase.objects.filter(pk=self.asset.pk).exists())
        self.assertTrue(InstallBaseShelf.objects.filter(pk=self.shelf.pk).exists())
        self.assertFalse(RackPlacement.objects.exists())
        self.asset.refresh_from_db()
        self.assertEqual(self.asset.rack_space, '')

    def test_remove_controller_rack_cannot_leave_shelf_on_other_rack(self):
        self.save_layout([self.row()], [self.row('shelf')])
        response = self.edit_racks([{'rack_id': self.second.pk, 'placements': [self.row('shelf')]}])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.layout.racks.count(), 2)
        self.assertEqual(RackPlacement.objects.count(), 2)

    def test_remove_all_racks_cleans_layout_and_returns_to_list(self):
        from .models import RackLayout
        self.save_layout([self.row()], [self.row('shelf')])
        response = self.edit_racks([])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['redirect_url'], reverse('rack_list'))
        self.assertFalse(Rack.objects.filter(deleted_at__isnull=True).exists())
        self.assertTrue(RackLayout.objects.filter(pk=self.layout.pk).exists())
        self.assertTrue(InstallBase.objects.filter(pk=self.asset.pk).exists())
        self.assertTrue(InstallBaseShelf.objects.filter(pk=self.shelf.pk).exists())

    def test_rack_edit_rejects_foreign_duplicate_and_invalid_new_racks(self):
        from .models import RackLayout
        foreign = Rack.objects.create(customer=self.customer, name='Foreign', location='Other')
        before = (Rack.objects.count(), RackLayout.objects.count())
        retained = {'rack_id': self.first.pk, 'placements': []}
        for batches in ([retained, {'rack_id': foreign.pk, 'placements': []}], [retained, retained],
                        [retained, self.new_rack(total_u=101)], [retained, self.new_rack(floor='')],
                        [retained, self.new_rack(), self.new_rack()],
                        [retained, self.new_rack(-1), self.new_rack(-2)]):
            with self.subTest(batches=batches):
                self.assertEqual(self.edit_racks(batches).status_code, 400)
                self.assertEqual((Rack.objects.count(), RackLayout.objects.count()), before)


class SwitchPlacementTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from .models import ClusterSwitch, SwitchModel
        MultiRackWorkflowTests.setUpTestData.__func__(cls)
        cls.normal_model = SwitchModel.objects.create(model_name='Normal Switch', unit_height=2)
        cls.sn_model = SwitchModel.objects.create(model_name='SN2100', unit_height=4)
        cls.switch = ClusterSwitch.objects.create(customer=cls.customer, idc_location=cls.idc,
                                                  switch_name_1='switch-A', switch_name_2='switch-B',
                                                  serial_number_1='SERIAL-A', serial_number_2='SERIAL-B',
                                                  switch_model_1=cls.normal_model, switch_model_2=cls.normal_model)
        cls.twin = ClusterSwitch.objects.create(customer=cls.customer, idc_location=cls.idc,
                                                switch_name_1='twin-A', switch_name_2='twin-B',
                                                serial_number_1='TWIN-A', serial_number_2='TWIN-B',
                                                switch_model_1=cls.sn_model, switch_model_2=cls.sn_model)

    def setUp(self):
        self.client.force_login(self.user)

    def switch_row(self, member, twin=False, **changes):
        return {'item_type': 'switch', 'item_id': self.twin.pk if twin else self.switch.pk,
                'switch_member': member, 'start_u': 1, 'height_u': 1 if twin else 2, **changes}

    def save_switches(self, first=None, second=None):
        batches = [{'rack_id': self.first.pk, 'placements': first or []}, {'rack_id': self.second.pk, 'placements': second or []}]
        return self.client.post(reverse('rack_save_placements', args=[self.first.pk]), json.dumps({'racks': batches}), content_type='application/json')

    def test_sn2100_model_automatically_uses_twin_rail_and_one_unit(self):
        self.sn_model.refresh_from_db()
        self.assertEqual((self.sn_model.rack_mount_mode, self.sn_model.unit_height), ('twin_1u', 1))
        response = self.client.post(reverse('add_switch_model_ajax'), {'model_name': 'NVIDIA SN2100', 'unit_height': 3})
        self.assertEqual(response.status_code, 200)
        self.assertEqual((response.json()['rack_mount_mode'], response.json()['unit_height']), ('twin_1u', 1))
        response = self.client.post(reverse('add_switch_model_ajax'), {'model_name': 'Ordinary Switch', 'unit_height': 2})
        self.assertEqual(response.status_code, 200)
        self.assertEqual((response.json()['rack_mount_mode'], response.json()['unit_height']), ('individual', 2))
        response = self.client.post(reverse('add_switch_model_ajax'), {'model_name': 'Bad mode', 'rack_mount_mode': 'bad', 'unit_height': 1})
        self.assertEqual(response.status_code, 400)

    def test_switch_update_keeps_existing_idc_id_with_duplicate_name(self):
        owner = Customer.objects.create(name='Original switch IDC owner')
        original = IDCLocation.objects.create(customer=owner, name=self.idc.name)
        self.switch.idc_location = original
        self.switch.save(update_fields=['idc_location'])
        url = reverse('clusterswitch_update', args=[self.switch.pk])
        page = self.client.get(url)
        self.assertEqual(page.context['form']['idc_location'].value(), original.pk)
        response = self.client.post(url, {'customer': self.customer.pk, 'idc_location': original.pk,
                                         'switch_type': 'cluster', 'switch_name_1': 'Updated switch'})
        self.assertEqual(response.status_code, 302)
        self.switch.refresh_from_db()
        self.assertEqual(self.switch.idc_location_id, original.pk)
        self.assertEqual(self.switch.switch_name_1, 'Updated switch')

    def test_candidates_expose_individual_serials_and_one_twin_pair(self):
        page = self.client.get(reverse('rack_edit', args=[self.first.pk]))
        normal = [item for item in page.context['all_items'] if item['item_type'] == 'switch' and item['id'] == self.switch.pk]
        self.assertEqual({item['switch_member'] for item in normal}, {'1', '2'})
        self.assertEqual({item['serial'] for item in normal}, {'SERIAL-A', 'SERIAL-B'})
        self.assertTrue(all(item['unit_height'] == 2 for item in normal))
        twin = [item for item in page.context['all_items'] if item['item_type'] == 'switch' and item['id'] == self.twin.pk]
        self.assertEqual(len(twin), 1)
        self.assertEqual((twin[0]['switch_member'], twin[0]['unit_height']), ('pair', 1))
        self.assertEqual(len(twin[0]['twin_units']), 2)
        self.assertEqual([unit['serial'] for unit in twin[0]['twin_units']], ['TWIN-A', 'TWIN-B'])

    def test_individual_switches_can_use_different_racks_or_same_rack(self):
        self.assertEqual(self.save_switches([self.switch_row('1')], [self.switch_row('2')]).status_code, 200)
        self.assertEqual(RackPlacement.objects.get(switch=self.switch, switch_member='1').rack_id, self.first.pk)
        self.assertEqual(RackPlacement.objects.get(switch=self.switch, switch_member='2').rack_id, self.second.pk)
        self.assertEqual(self.save_switches([self.switch_row('1'), self.switch_row('2', start_u=3)]).status_code, 200)
        self.assertEqual(self.first.placements.filter(switch=self.switch).count(), 2)
        self.assertFalse(self.second.placements.exists())
        page = self.client.get(reverse('rack_edit', args=[self.first.pk]))
        self.assertNotContains(page, 'Switch #1과 #2가 같은 랙에 배치되어 있습니다.')

    def test_individual_switches_can_use_separate_layouts_without_hiding_other_member(self):
        self.assertEqual(self.save_switches([self.switch_row('1')]).status_code, 200)
        outside = Rack.objects.create(customer=self.customer, idc_location=self.idc, name='Outside rack', space_number='B-03', location='Outside')
        page = self.client.get(reverse('rack_edit', args=[outside.pk]))
        normal = [item for item in page.context['all_items'] if item['item_type'] == 'switch' and item['id'] == self.switch.pk]
        self.assertEqual([item['switch_member'] for item in normal], ['2'])
        response = self.client.post(reverse('rack_save_placements', args=[outside.pk]), json.dumps({'placements': [self.switch_row('2')]}), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.switch.refresh_from_db()
        self.assertIn('A-01', self.switch.rack_space)
        self.assertIn('B-03', self.switch.rack_space)
        response = self.client.get(reverse('switch_installation_info_ajax', args=[self.switch.pk]))
        self.assertEqual([entry['rack_id'] for entry in response.json()['positions']], [self.first.pk, outside.pk])
        self.assertEqual(self.save_switches().status_code, 200)
        self.switch.refresh_from_db()
        self.assertIn('B-03', self.switch.rack_space)
        self.assertNotIn('A-01', self.switch.rack_space)
        self.assertEqual(RackPlacement.objects.filter(switch=self.switch).count(), 1)

    def test_twin_set_is_one_unit_and_cannot_be_split_or_duplicated(self):
        self.assertEqual(self.save_switches([self.switch_row('pair', twin=True)]).status_code, 200)
        placement = RackPlacement.objects.get(switch=self.twin)
        self.assertEqual(placement.height_u, 1)
        for first, second in (([self.switch_row('1', twin=True)], []),
                              ([self.switch_row('pair', twin=True, height_u=2)], []),
                              ([self.switch_row('pair', twin=True)], [self.switch_row('pair', twin=True)])):
            self.assertEqual(self.save_switches(first, second).status_code, 400)
            self.assertTrue(RackPlacement.objects.filter(pk=placement.pk).exists())

    def test_normal_member_and_height_are_validated_before_any_changes(self):
        self.assertEqual(self.save_switches([self.switch_row('1')]).status_code, 200)
        original = RackPlacement.objects.get(switch=self.switch)
        for member, height in (('', 2), ('pair', 2), ('3', 2), ('legacy', 2), ('1', 1)):
            self.assertEqual(self.save_switches([self.switch_row(member, height_u=height)]).status_code, 400)
            self.assertTrue(RackPlacement.objects.filter(pk=original.pk).exists())
        self.assertEqual(self.save_switches([self.switch_row('1')], [self.switch_row('1')]).status_code, 400)

    def test_existing_legacy_set_keeps_its_original_location_until_reassigned(self):
        placement = RackPlacement.objects.create(rack=self.first, switch=self.switch, switch_member='legacy', start_u=7, height_u=2)
        page = self.client.get(reverse('rack_edit', args=[self.first.pk]))
        old = next(item for item in page.context['placements'] if item['item_type'] == 'switch')
        self.assertTrue(old['legacy'])
        self.assertEqual((old['start_u'], old['height_u'], old['switch_member']), (7, 2, 'legacy'))
        self.assertContains(page, '#1 / #2 개별 배치로 전환')
        self.assertEqual(self.save_switches([self.switch_row('legacy', start_u=7)]).status_code, 200)
        self.assertEqual(self.save_switches([self.switch_row('1', start_u=7)], [self.switch_row('2', start_u=12)]).status_code, 200)
        self.assertFalse(RackPlacement.objects.filter(switch=self.switch, switch_member='legacy').exists())

    def test_legacy_and_new_member_cannot_coexist(self):
        RackPlacement.objects.create(rack=self.first, switch=self.switch, switch_member='legacy', start_u=7, height_u=2)
        response = self.save_switches([self.switch_row('legacy', start_u=7)], [self.switch_row('1')])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(RackPlacement.objects.filter(switch=self.switch).count(), 1)

    def test_rack_deletion_preserves_other_switch_members_location(self):
        self.assertEqual(self.save_switches([self.switch_row('1')], [self.switch_row('2')]).status_code, 200)
        self.client.post(reverse('rack_delete', args=[self.first.pk]))
        self.switch.refresh_from_db()
        self.assertIn('A-02', self.switch.rack_space)
        self.assertNotIn('A-01', self.switch.rack_space)
        self.assertEqual(self.switch.rack_positions[1]['rack_id'], self.second.pk)

    def test_whole_layout_deletion_preserves_switch_member_in_another_layout(self):
        self.save_switches([self.switch_row('1'), self.switch_row('pair', twin=True, start_u=5)])
        outside = Rack.objects.create(customer=self.customer, idc_location=self.idc, name='Outside', location='Elsewhere', space_number='B-01')
        RackPlacement.objects.create(rack=outside, switch=self.switch, switch_member='2', start_u=9, height_u=2)
        response = self.client.post(reverse('rack_layout_delete', args=[self.second.pk]))
        self.assertRedirects(response, reverse('rack_list'))
        self.switch.refresh_from_db()
        self.twin.refresh_from_db()
        self.assertEqual(self.switch.rack_placements.count(), 1)
        self.assertEqual(self.switch.rack_placements.get().rack_id, outside.pk)
        self.assertIn('B-01 U9', self.switch.rack_space)
        self.assertNotIn('A-01', self.switch.rack_space)
        self.assertEqual(self.twin.rack_space, '')

    def test_list_update_and_location_api_show_each_member(self):
        self.assertEqual(self.save_switches([self.switch_row('1')], [self.switch_row('2')]).status_code, 200)
        for url in (reverse('clusterswitch_list'), reverse('clusterswitch_update', args=[self.switch.pk])):
            page = self.client.get(url)
            self.assertEqual(page.status_code, 200)
            self.assertContains(page, 'A-01 U1')
            self.assertContains(page, 'A-02 U1')

    def test_placed_models_and_switch_sets_cannot_change_physical_configuration(self):
        from .forms import ClusterSwitchForm
        self.assertEqual(self.save_switches([self.switch_row('1')]).status_code, 200)
        self.normal_model.unit_height = 3
        with self.assertRaises(ValidationError):
            self.normal_model.full_clean()
        form = ClusterSwitchForm({'switch_type': 'cluster', 'customer': self.customer.pk, 'idc_location': self.idc.pk,
                                  'switch_model_1': self.sn_model.pk, 'switch_model_2': self.sn_model.pk}, instance=self.switch)
        self.assertFalse(form.is_valid())
        self.assertIn('__all__', form.errors)

    def test_twin_models_must_be_selected_for_both_switches(self):
        from .forms import ClusterSwitchForm
        form = ClusterSwitchForm({'switch_type': 'cluster', 'customer': self.customer.pk, 'idc_location': self.idc.pk,
                                  'switch_model_1': self.sn_model.pk, 'switch_model_2': self.normal_model.pk})
        self.assertFalse(form.is_valid())
        self.assertIn('switch_model_2', form.errors)

    def test_data_migration_preserves_legacy_and_normalizes_sn2100(self):
        import importlib
        from django.apps import apps
        from .models import SwitchModel
        normal = RackPlacement.objects.create(rack=self.first, switch=self.switch, switch_member='legacy', start_u=7, height_u=2)
        twin = RackPlacement.objects.create(rack=self.second, switch=self.twin, switch_member='legacy', start_u=9, height_u=2)
        SwitchModel.objects.filter(pk=self.sn_model.pk).update(rack_mount_mode='individual', unit_height=2)
        importlib.import_module('installbase.migrations.0061_switch_member_placement').preserve_existing_switch_placements(apps, None)
        normal.refresh_from_db(); twin.refresh_from_db(); self.sn_model.refresh_from_db()
        self.assertEqual((normal.rack_id, normal.start_u, normal.height_u, normal.switch_member), (self.first.pk, 7, 2, 'legacy'))
        self.assertEqual((twin.rack_id, twin.start_u, twin.height_u, twin.switch_member), (self.second.pk, 9, 1, 'pair'))
        self.assertEqual((self.sn_model.rack_mount_mode, self.sn_model.unit_height), ('twin_1u', 1))

    @skipUnless(shutil.which('node'), 'Node.js is needed to validate rendered JavaScript.')
    def test_switch_create_update_and_rack_scripts_compile(self):
        for url in (reverse('clusterswitch_create'), reverse('clusterswitch_update', args=[self.switch.pk]), reverse('rack_detail', args=[self.first.pk]), reverse('rack_edit', args=[self.first.pk])):
            page = self.client.get(url)
            self.assertEqual(page.status_code, 200)
            for index, (attributes, script) in enumerate(re.findall(r'<script\b([^>]*)>(.*?)</script>', page.content.decode(), re.S)):
                if 'application/json' in attributes or 'src=' in attributes:
                    continue
                with self.subTest(url=url, script=index):
                    result = subprocess.run(['node', '--check'], input=script, text=True, capture_output=True)
                    self.assertEqual(result.returncode, 0, result.stderr)


class SwitchTopologyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username='topology-engineer')
        cls.customer = Customer.objects.create(name='Topology customer')
        cls.idc = IDCLocation.objects.create(customer=cls.customer, name='Topology IDC', country='KR')
        cls.controller = Product.objects.create(
            device_type='controller', lineup='AFF', model_name='A50', unit_height=2,
        )
        cls.afx_controller = Product.objects.create(
            device_type='controller', lineup='AFX', model_name='AFX-TEST', unit_height=2,
            controller_node_count=1,
        )
        cls.switch_model = SwitchModel.objects.create(model_name='Nexus 9336C-FX2')
        cls.switch = ClusterSwitch.objects.create(
            switch_type='cluster', configuration_type='aff_cluster_9336_2z',
            rcf_file_name='NX9336_RCF_v1.0.txt', customer=cls.customer, idc_location=cls.idc,
            switch_name_1='cluster-sw01', switch_name_2='cluster-sw02',
            switch_model_1=cls.switch_model, switch_model_2=cls.switch_model,
        )
        cls.fabric_switch = ClusterSwitch.objects.create(
            switch_type='fabric_pool', customer=cls.customer, idc_location=cls.idc,
            switch_name_1='fabric-sw01', switch_name_2='fabric-sw02',
            switch_model_1=cls.switch_model, switch_model_2=cls.switch_model,
        )

    def setUp(self):
        self.client.force_login(self.user)

    def test_node_name_summary_keeps_distinguishing_suffix(self):
        self.assertEqual(summarize_node_name('krgsn_9A0410_Cl01_Cinder02_N01'), 'Cinder02_N01')
        self.assertEqual(summarize_node_name('kr407b-fasprd01-c01-0903'), 'c01-0903')

    def test_c800_uses_a800_cluster_ports(self):
        self.assertEqual(controller_cluster_ports('C800'), ('e0a', 'e1a'))

    def test_sn2100_configuration_uses_16_ports_and_its_port_image(self):
        self.switch.configuration_type = 'aff_cluster_sn2100'
        self.switch.save(update_fields=['configuration_type'])
        page = self.client.get(reverse('clusterswitch_connections', args=[self.switch.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['port_count'], 16)
        self.assertEqual(page.context['isl_ports'], [15, 16])
        self.assertContains(page, 'AFF-FAS%20-%20Cluster%20-%20SN2100.png')
        self.assertContains(page, 'port-image-overlay-sn2100')
        self.assertContains(page, 'port-image-stage port-image-stage-sn2100')
        self.assertContains(page, 'diagram-switch-image-stage-sn2100')

    def test_nexus_3232_configuration_uses_32_ports_and_its_port_image(self):
        self.switch.configuration_type = 'aff_cluster_3232'
        self.switch.save(update_fields=['configuration_type'])
        page = self.client.get(reverse('clusterswitch_connections', args=[self.switch.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['port_count'], 32)
        self.assertEqual(page.context['isl_ports'], [31, 32])
        self.assertContains(page, 'AFF-FAS%20-%20cluster%20-%20Nexus%203232.png')
        self.assertContains(page, 'port-image-overlay-3232')
        self.assertContains(page, 'grid-template-columns:repeat(16,1fr)')

    def test_connection_health_reports_missing_controller_ports(self):
        InstallBase.objects.create(
            customer=self.customer, product=self.controller, idc_location=self.idc,
            location=self.idc.name, service_name='Health', project='Health',
            serial_number_1='HEALTH-01', serial_number_2='HEALTH-02',
            node_name_1='health-n01', node_name_2='health-n02',
            cluster_name='health-cluster', ontap_version='9.16.1',
            install_date=date(2026, 10, 21), maintenance_start=date(2026, 10, 21),
            service_level='4HR', is_switch_connected=True, cluster_switch=self.switch,
        )
        page = self.client.get(reverse('clusterswitch_connections', args=[self.switch.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertGreater(page.context['health_warning_count'], 0)
        self.assertContains(page, '연결 구성 점검 필요')

    def storage_data(self, payload):
        return {
            'customer': self.customer.pk, 'product': self.controller.pk, 'idc_location': self.idc.pk,
            'service_name': 'Storage', 'project': 'Topology', 'country': 'KR',
            'assigned_engineers': [self.user.pk], 'serial_number_1': 'SER-01', 'serial_number_2': 'SER-02',
            'node_name_1': 'cluster-01', 'node_name_2': 'cluster-02', 'node_number_1': 1, 'node_number_2': 2,
            'cluster_name': 'topology-cluster', 'ontap_version': '9.16.1',
            'periodic_inspection': 'none', 'license_type': 'base',
            'install_date': '2026-10-20', 'maintenance_start': '2026-10-20', 'service_level': '4HR',
            'switch_type': 'switched', 'cluster_switch': self.switch.pk,
            'shelves_payload': '[]', 'internal_disks_payload': '[]',
            'cluster_connections_payload': json.dumps(payload),
        }

    def valid_payload(self):
        return [
            {'node_index': 1, 'controller_port': 'e3a', 'switch_member': '1', 'switch_port': 1},
            {'node_index': 1, 'controller_port': 'e3b', 'switch_member': '2', 'switch_port': 1},
            {'node_index': 2, 'controller_port': 'e3a', 'switch_member': '1', 'switch_port': 2},
            {'node_index': 2, 'controller_port': 'e3b', 'switch_member': '2', 'switch_port': 2},
        ]

    def valid_fabric_payload(self):
        return [
            {'node_index': 1, 'controller_port': 'e0f', 'switch_member': '1', 'switch_port': 1},
            {'node_index': 1, 'controller_port': 'e0g', 'switch_member': '2', 'switch_port': 1},
            {'node_index': 2, 'controller_port': 'e0f', 'switch_member': '1', 'switch_port': 2},
            {'node_index': 2, 'controller_port': 'e0g', 'switch_member': '2', 'switch_port': 2},
        ]

    def fabric_storage_data(self, payload):
        data = self.storage_data([])
        data.update({
            'switch_type': 'switchless', 'cluster_switch': '',
            'fabric_pool_type': 'connected', 'is_fabric_pool_connected': 'True',
            'fabric_pool_switch': self.fabric_switch.pk,
            'fabric_pool_connections_payload': json.dumps(payload),
        })
        return data

    def storage_switch_data(self, rows, shelves='[]'):
        data = self.storage_data([])
        data.update({
            'idc_location': '', 'switch_type': 'switchless', 'cluster_switch': '',
            'storage_switch_mode': 'connected', 'storage_switch': self.storage_switch.pk,
            'shelves_payload': shelves, 'storage_network_connections_payload': json.dumps(rows),
        })
        return data

    def make_storage_switch(self):
        self.storage_switch = ClusterSwitch.objects.create(
            switch_type='storage', configuration_type='aff_storage_9336', rcf_file_name='storage.txt',
            customer=self.customer, switch_name_1='stor-sw01', switch_name_2='stor-sw02',
            switch_model_1=self.switch_model, switch_model_2=self.switch_model,
        )

    def test_storage_switch_platform_follows_controller(self):
        from .switch_topology import storage_switch_platform
        self.make_storage_switch()
        fas = Product.objects.create(device_type='controller', model_name='FAS8300', lineup='FAS', unit_height=4)
        self.assertEqual([storage_switch_platform(p) for p in (self.controller, self.afx_controller, fas)], ['9336', '9364', ''])
        for product, message in ((fas, '스토리지 스위치를 연결할 수 없습니다'), (self.afx_controller, 'Nexus 9364 스토리지 스위치만')):
            data = self.storage_switch_data([])
            data.update({'product': product.pk, 'node_name_2': '', 'serial_number_2': '', 'node_number_2': ''})
            self.assertContains(self.client.post(reverse('installbase_create'), data), message)

    def test_afx_storage_switch_a_to_one_b_to_two_with_breakout(self):
        self.make_storage_switch()
        self.storage_switch.configuration_type = 'afx_storage_9364_400g'
        self.storage_switch.save()
        afx = Product.objects.create(device_type='controller', model_name='AFX 2K', lineup='AFX', unit_height=2, controller_node_count=1)
        nx = Product.objects.create(device_type='shelf', model_name='NX224', unit_height=2, max_disk_count=24)
        disk = Part.objects.create(part_number='X4012', part_type='SSD', category='disk')
        shelves = json.dumps([{'product_id': nx.pk, 'shelf_id': '10', 'disks': [{'part_id': disk.pk, 'quantity': 12}]}])

        def post(rows):
            data = self.storage_switch_data(rows, shelves)
            data.update({'product': afx.pk, 'node_name_2': '', 'serial_number_2': '', 'node_number_2': ''})
            return self.client.post(reverse('installbase_create'), data)

        wrong = post([{'node_index': 1, 'port': 'e10a', 'switch_member': '2', 'switch_port': 1}])
        self.assertEqual(wrong.status_code, 200)
        self.assertContains(wrong, 'a 포트를 Switch #1')
        # e8a·e10b는 AFX 2K에서 쓰지 않는 포트라 스위치를 맞게 골라도 막는다
        unused = post([{'node_index': 1, 'port': 'e8a', 'switch_member': '1', 'switch_port': 1}])
        self.assertContains(unused, 'NVMe Storage 포트는 e10a / e8b')
        self.assertIn(['e10a', '1'], next(p for p in self.client.get(reverse('installbase_create')).context['controller_products']
                                          if p['id'] == afx.pk)['storage_ports'])
        rows = [
            {'node_index': 1, 'port': 'e10a', 'switch_member': '1', 'switch_port': 1},
            {'node_index': 1, 'port': 'e8b', 'switch_member': '2', 'switch_port': 1},
            {'shelf_id': '10', 'port': 'A-e1a/e2a/e3a/e4a', 'switch_member': '1', 'switch_port': 11},
            {'shelf_id': '10', 'port': 'A-e1b/e2b/e3b/e4b', 'switch_member': '2', 'switch_port': 11},
        ]
        ok = post(rows)
        self.assertEqual(ok.status_code, 302, getattr(ok, 'context', None) and ok.context['form'].errors)
        storage = InstallBase.objects.get(cluster_name='topology-cluster')
        self.assertEqual(storage.storage_network_connections.filter(shelf_id='10').count(), 2)
        page = self.client.get(reverse('installbase_detail', args=[storage.pk]))
        self.assertContains(page, 'A-e1a/e2a/e3a/e4a')

    def test_single_node_cluster_summary_counts_one_node_each(self):
        from .views import cluster_summary
        afx = InstallBase(product=self.afx_controller, cluster_name='afx')
        facts = cluster_summary([afx, InstallBase(product=self.afx_controller, cluster_name='afx')])[0]
        self.assertEqual(facts[:2], [('클러스터', 2, '노드'), ('컨트롤러', 2, '대')])
        self.assertEqual(cluster_summary([InstallBase(product=self.controller)])[0][:2], [('HA 클러스터', 2, '노드'), ('HA 페어', 1, 'Set')])

    def test_afx_cluster_ports_are_ha_and_cluster_pairs(self):
        from .switch_topology import controller_cluster_ports
        self.assertEqual(controller_cluster_ports('AFX 2K'), ('e1a', 'e1b', 'e2a', 'e2b'))

    def test_storage_switch_ignores_model_isl_ports(self):
        from .switch_topology import switch_isl_ports
        model = SwitchModel.objects.create(model_name='Nexus 9364D-GX2A', unit_height=2, port_count=64,
                                           isl_ports=[63, 64], supports_storage=True)
        storage = ClusterSwitch(switch_type='storage', switch_model_1=model, switch_model_2=model)
        cluster = ClusterSwitch(switch_type='cluster', switch_model_1=model, switch_model_2=model)
        self.assertEqual(tuple(switch_isl_ports(storage)), ())
        self.assertEqual(tuple(switch_isl_ports(cluster)), (63, 64))

    def test_storage_switch_links_nodes_and_shelves(self):
        self.make_storage_switch()
        shelf = Product.objects.create(device_type='shelf', model_name='NS224', unit_height=2, max_disk_count=24)
        disk = Part.objects.create(part_number='X4011', part_type='SSD', category='disk')
        shelves = json.dumps([{'product_id': shelf.pk, 'shelf_id': '10', 'disks': [{'part_id': disk.pk, 'quantity': 12}]}])
        rows = [
            {'node_index': 1, 'port': 'e2a', 'switch_member': '1', 'switch_port': 1},
            {'node_index': 2, 'port': 'e2a', 'switch_member': '2', 'switch_port': 1},
            {'shelf_id': '10', 'port': 'A-e0a', 'switch_member': '1', 'switch_port': 5},
            {'shelf_id': '10', 'port': 'B-e0a', 'switch_member': '2', 'switch_port': 5},
        ]
        response = self.client.post(reverse('installbase_create'), self.storage_switch_data(rows, shelves))
        self.assertEqual(response.status_code, 302, getattr(response, 'context', None) and response.context['form'].errors)
        storage = InstallBase.objects.get(cluster_name='topology-cluster')
        self.assertTrue(storage.is_storage_switch_connected)
        self.assertEqual(storage.storage_switch, self.storage_switch)
        self.assertEqual(sorted(storage.storage_network_connections.values_list('shelf_id', 'port', 'switch_port')),
                         [('', 'e2a', 1), ('', 'e2a', 1), ('10', 'A-e0a', 5), ('10', 'B-e0a', 5)])

        page = self.client.get(reverse('clusterswitch_connections', args=[self.storage_switch.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertTrue(page.context['is_storage'])
        self.assertContains(page, 'Shelf 10 · NS224')
        self.assertEqual([p['used'] for p in page.context['storage_panels']], [2, 2])
        detail = self.client.get(reverse('installbase_detail', args=[storage.pk]))
        self.assertContains(detail, 'Storage #1')
        self.assertContains(detail, 'A-e0a')
        edit = self.client.get(reverse('installbase_update', args=[storage.pk]))
        self.assertEqual(edit.context['storage_switch_catalog'][str(self.storage_switch.pk)]['occupied_ports'], {'1': [], '2': []})

        # 다른 장비가 같은 스위치 포트를 쓰면 거부
        other = self.storage_switch_data([{'node_index': 1, 'port': 'e2a', 'switch_member': '1', 'switch_port': 5}])
        other.update({'cluster_name': 'other-cluster', 'serial_number_1': 'O-1', 'serial_number_2': 'O-2'})
        form = InstallBaseForm(other)
        self.assertFalse(form.is_valid())
        self.assertIn('storage_network_connections_payload', form.errors)

    def test_storage_switch_rejects_unregistered_shelf_and_clears_when_off(self):
        self.make_storage_switch()
        form = InstallBaseForm(self.storage_switch_data([{'shelf_id': '11', 'port': 'A-e0a', 'switch_member': '1', 'switch_port': 3}]))
        self.assertFalse(form.is_valid())
        self.assertIn('Shelf 11', str(form.errors['storage_network_connections_payload']))
        data = self.storage_switch_data([{'node_index': 1, 'port': 'e2a', 'switch_member': '1', 'switch_port': 3}])
        data['storage_switch_mode'] = 'direct'
        form = InstallBaseForm(data)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertFalse(form.cleaned_data['is_storage_switch_connected'])
        self.assertIsNone(form.cleaned_data['storage_switch'])
        self.assertEqual(form.cleaned_data['storage_network_connections_payload'], [])

    def test_fabric_pool_registration_uses_two_ports_per_node(self):
        response = self.client.post(reverse('installbase_create'), self.fabric_storage_data(self.valid_fabric_payload()))
        self.assertEqual(response.status_code, 302)
        storage = InstallBase.objects.get(cluster_name='topology-cluster')
        self.assertFalse(storage.is_switch_connected)
        self.assertTrue(storage.is_fabric_pool_connected)
        self.assertEqual(storage.fabric_pool_port_connections.count(), 4)
        self.assertEqual(
            list(storage.fabric_pool_port_connections.values_list('controller_port', 'switch_member', 'switch_port')),
            [('e0f', '1', 1), ('e0g', '2', 1), ('e0f', '1', 2), ('e0g', '2', 2)],
        )

        page = self.client.get(reverse('clusterswitch_connections', args=[self.fabric_switch.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertTrue(page.context['is_fabric_pool'])
        self.assertEqual(page.context['connection_usage'], 'FabricPool')
        self.assertEqual([len(panel['connections']) for panel in page.context['port_panels']], [2, 2])
        self.assertContains(page, 'FabricPool</span>')
        self.assertContains(page, 'e0f')
        self.assertContains(page, '1')

        create_page = self.client.get(reverse('installbase_create'))
        catalog = create_page.context['fabric_pool_switch_catalog'][str(self.fabric_switch.pk)]
        self.assertEqual(catalog['port_count'], 36)
        self.assertEqual(catalog['isl_ports'], [35, 36])
        self.assertEqual(catalog['occupied_ports'], {'1': [1, 2], '2': [1, 2]})
        update_page = self.client.get(reverse('installbase_update', args=[storage.pk]))
        self.assertContains(update_page, 'id_fabric_pool_connections_payload')
        self.assertEqual(
            update_page.context['fabric_pool_switch_catalog'][str(self.fabric_switch.pk)]['occupied_ports'],
            {'1': [], '2': []},
        )

    def test_fabric_pool_requires_one_connection_to_each_switch_per_node(self):
        invalid = self.valid_fabric_payload()
        invalid[1] = {**invalid[1], 'switch_member': '1', 'switch_port': 103}
        form = InstallBaseForm(self.fabric_storage_data(invalid))
        self.assertFalse(form.is_valid())
        self.assertIn('fabric_pool_connections_payload', form.errors)

    def test_fabric_pool_rejects_out_of_range_and_isl_ports(self):
        for port in (35, 99):
            payload = self.valid_fabric_payload()
            payload[0] = {**payload[0], 'switch_port': port}
            with self.subTest(port=port):
                form = InstallBaseForm(self.fabric_storage_data(payload))
                self.assertFalse(form.is_valid())
                self.assertIn('fabric_pool_connections_payload', form.errors)

    def test_afx_is_saved_as_a_single_node(self):
        data = self.storage_data([])
        data.update({
            'product': self.afx_controller.pk,
            'switch_type': 'switchless',
            'cluster_switch': '',
            'serial_number_2': 'SHOULD-CLEAR',
            'node_name_2': 'should-clear-node',
            'node_number_2': 2,
            'node2_mgmt_ip': '10.0.0.22',
            'node2_bmc_ip': '10.0.0.23',
        })
        form = InstallBaseForm(data)
        self.assertTrue(form.is_valid(), form.errors)
        storage = form.save(commit=False)
        self.assertIsNone(storage.serial_number_2)
        self.assertIsNone(storage.node_name_2)
        self.assertIsNone(storage.node_number_2)
        self.assertIsNone(storage.node2_mgmt_ip)
        self.assertIsNone(storage.node2_bmc_ip)

        page = self.client.get(reverse('installbase_create'))
        afx_meta = next(item for item in page.context['controller_products'] if item['id'] == self.afx_controller.pk)
        self.assertEqual(afx_meta['lineup'], 'AFX')
        self.assertContains(page, 'id="node-2-fields"')
        self.assertContains(page, 'product?.controller_node_count')

    def test_afx_fabric_pool_accepts_only_node_one_connections(self):
        invalid_data = self.fabric_storage_data(self.valid_fabric_payload())
        invalid_data['product'] = self.afx_controller.pk
        invalid_form = InstallBaseForm(invalid_data)
        self.assertFalse(invalid_form.is_valid())
        self.assertIn('fabric_pool_connections_payload', invalid_form.errors)

        valid_data = self.fabric_storage_data(self.valid_fabric_payload()[:2])
        valid_data['product'] = self.afx_controller.pk
        valid_form = InstallBaseForm(valid_data)
        self.assertTrue(valid_form.is_valid(), valid_form.errors)

    def test_storage_registration_saves_port_map_and_renders_topology(self):
        response = self.client.post(reverse('installbase_create'), self.storage_data(self.valid_payload()))
        self.assertEqual(response.status_code, 302)
        storage = InstallBase.objects.get(cluster_name='topology-cluster')
        self.assertTrue(storage.is_switch_connected)
        self.assertEqual(storage.cluster_port_connections.count(), 4)
        page = self.client.get(reverse('clusterswitch_connections', args=[self.switch.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, '/ 연결 구성</p>')
        self.assertContains(page, 'NX9336_RCF_v1.0.txt')
        self.assertContains(page, 'cluster-01')
        self.assertContains(page, 'e3a')
        self.assertContains(page, 'AFF-FAS%20-%20Cluster%20-%20Nexus%209336%20-%202%20Zone.png')
        self.assertContains(page, 'port-image-overlay-9336')
        topology_html = page.content.decode()
        self.assertEqual(topology_html.count('data-topology><svg'), 1)
        self.assertIn('grid-template-columns:repeat(18,1fr)', topology_html)
        self.assertIn('grid-template-rows:repeat(2,1fr)', topology_html)
        self.assertIn('grid-column:1;grid-row:1', topology_html)
        self.assertIn('grid-column:1;grid-row:2', topology_html)
        self.assertIn(f'data-storage-card="{storage.pk}"', topology_html)
        self.assertIn('data-cluster="cluster-1"', topology_html)
        self.assertNotIn('style="min-width:', topology_html)
        self.assertIn('data-member="1"', topology_html)
        self.assertIn('data-member="2"', topology_html)
        self.assertIn("stroke-dasharray", topology_html)
        self.assertIn('clusterRow.dataset.color', topology_html)
        self.assertIn('selectTopologyCluster', topology_html)
        self.assertEqual(topology_html.count('data-port-map-member='), 2)
        self.assertIn('data-port-map-member="1"', topology_html)
        self.assertIn('data-port-map-member="2"', topology_html)
        self.assertEqual([len(panel['connections']) for panel in page.context['port_panels']], [2, 2])
        self.assertIn('연결 스위치 이름</th><th class="px-4 py-3">스위치 포트', topology_html)
        self.assertEqual(page.context['port_panels'][0]['peer_name'], 'cluster-sw02')
        self.assertEqual(page.context['port_panels'][1]['peer_name'], 'cluster-sw01')
        self.assertNotIn('<td class="px-4 py-4 text-gray-400">-</td><td class="px-4 py-4 font-bold text-green-800">cluster-sw02</td>', topology_html)
        self.assertLess(topology_html.index('diagram-switch-anchor switch-anchor'), topology_html.index('node-anchor controller-port-anchor'))
        self.assertLess(topology_html.index('node-anchor controller-port-anchor'), topology_html.index('fa-solid fa-server text-xl'))

        create_page = self.client.get(reverse('installbase_create'))
        create_catalog = create_page.context['cluster_switch_catalog'][str(self.switch.pk)]
        self.assertEqual(create_catalog['occupied_ports'], {'1': [1, 2], '2': [1, 2]})
        update_page = self.client.get(reverse('installbase_update', args=[storage.pk]))
        update_catalog = update_page.context['cluster_switch_catalog'][str(self.switch.pk)]
        self.assertEqual(update_catalog['occupied_ports'], {'1': [], '2': []})

    def test_isl_and_duplicate_physical_ports_are_rejected(self):
        for payload in (
            [*self.valid_payload()[:-1], {'node_index': 2, 'controller_port': 'e3b', 'switch_member': '2', 'switch_port': 35}],
            [*self.valid_payload()[:-1], {'node_index': 2, 'controller_port': 'e3b', 'switch_member': '1', 'switch_port': 1}],
        ):
            with self.subTest(payload=payload):
                form = InstallBaseForm(self.storage_data(payload))
                self.assertFalse(form.is_valid())
                self.assertIn('cluster_connections_payload', form.errors)

        empty_form = InstallBaseForm(self.storage_data([]))
        self.assertFalse(empty_form.is_valid())
        self.assertIn('cluster_connections_payload', empty_form.errors)

    def test_switch_configuration_requires_rcf_name(self):
        form = ClusterSwitchForm({
            'switch_type': 'cluster', 'configuration_type': 'aff_cluster_9336_1z',
            'customer': self.customer.pk, 'idc_location': self.idc.pk,
            'switch_model_1': self.switch_model.pk, 'switch_model_2': self.switch_model.pk,
        })
        self.assertFalse(form.is_valid())
        self.assertIn('rcf_file_name', form.errors)

    def test_topology_groups_rows_by_actual_cluster_name(self):
        storages = []
        for index, cluster_name in enumerate(('Cinder', 'Manila'), start=1):
            storage = InstallBase.objects.create(
                customer=self.customer, product=self.controller, idc_location=self.idc, location=self.idc.name,
                cluster_name=cluster_name, serial_number_1=f'{cluster_name}-01', serial_number_2=f'{cluster_name}-02',
                node_name_1=f'{cluster_name}-node01', node_name_2=f'{cluster_name}-node02',
                service_name='Storage', project='Topology', ontap_version='9.16.1',
                install_date=date(2026, 10, 20), maintenance_start=date(2026, 10, 20),
                service_level='4HR', is_switch_connected=True, cluster_switch=self.switch,
            )
            storages.append(storage)
            first_port = index * 2 - 1
            StorageSwitchConnection.objects.bulk_create([
                StorageSwitchConnection(install_base=storage, switch=self.switch, node_index=1, controller_port='e3a', switch_member='1', switch_port=first_port),
                StorageSwitchConnection(install_base=storage, switch=self.switch, node_index=1, controller_port='e3b', switch_member='2', switch_port=first_port),
                StorageSwitchConnection(install_base=storage, switch=self.switch, node_index=2, controller_port='e3a', switch_member='1', switch_port=first_port + 1),
                StorageSwitchConnection(install_base=storage, switch=self.switch, node_index=2, controller_port='e3b', switch_member='2', switch_port=first_port + 1),
            ])

        page = self.client.get(reverse('clusterswitch_connections', args=[self.switch.pk]))
        self.assertEqual(page.status_code, 200)
        clusters = page.context['topology_clusters']
        self.assertEqual([cluster['name'] for cluster in clusters], ['Cinder', 'Manila'])
        self.assertEqual([len(cluster['storages']) for cluster in clusters], [1, 1])
        self.assertNotEqual(clusters[0]['color'], clusters[1]['color'])
        topology_html = page.content.decode()
        self.assertEqual(topology_html.count('data-topology><svg'), 1)
        self.assertEqual(topology_html.count('class="cluster-topology-row'), 2)

    @skipUnless(shutil.which('node'), 'Node.js is needed to validate rendered JavaScript.')
    def test_editor_and_topology_scripts_compile(self):
        storage = InstallBase.objects.create(
            customer=self.customer, product=self.controller, idc_location=self.idc, location=self.idc.name,
            cluster_name='render-cluster', serial_number_1='R-01', serial_number_2='R-02',
            node_name_1='render-01', node_name_2='render-02', service_name='Storage', project='Topology',
            ontap_version='9.16.1', install_date=date(2026, 10, 20), maintenance_start=date(2026, 10, 20),
            service_level='4HR', is_switch_connected=True, cluster_switch=self.switch,
        )
        for url in (reverse('installbase_create'), reverse('installbase_update', args=[storage.pk]), reverse('clusterswitch_connections', args=[self.switch.pk])):
            page = self.client.get(url)
            self.assertEqual(page.status_code, 200)
            for index, (attributes, script) in enumerate(re.findall(r'<script\b([^>]*)>(.*?)</script>', page.content.decode(), re.S)):
                if 'application/json' in attributes or 'src=' in attributes:
                    continue
                with self.subTest(url=url, script=index):
                    result = subprocess.run(['node', '--check'], input=script, text=True, capture_output=True)
                    self.assertEqual(result.returncode, 0, result.stderr)


class SystemManagementTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        for code, name, sort_order in (
            ('researcher', '연구원', 10),
            ('senior_researcher', '선임연구원', 20),
            ('chief_researcher', '책임연구원', 30),
            ('lead_researcher', '수석연구원', 40),
            ('team_leader', '팀장', 50),
            ('division_head', '사업부장', 60),
        ):
            # 0067 마이그레이션이 기본 직급을 이미 넣으므로 없을 때만 만든다
            UserRank.objects.get_or_create(code=code, defaults={'name': name, 'sort_order': sort_order})
        User = get_user_model()
        cls.superuser = User.objects.create_superuser(username='root-manager', password='OldPass!234')
        cls.staff = User.objects.create_user(username='staff-manager', password='OldPass!234', is_staff=True)
        cls.regular = User.objects.create_user(username='profile-user', password='OldPass!234')
        for user in (cls.superuser, cls.staff, cls.regular):
            UserProfile.objects.get_or_create(user=user)
        cls.product = Product.objects.create(
            device_type='controller', lineup='FAS', model_name='Rule Controller',
            controller_node_count=2, cluster_ports=['e0a', 'e0b'],
        )
        cls.switch_model = SwitchModel.objects.create(
            model_name='Rule Switch 48', port_count=48, isl_ports=[47, 48],
        )

    def test_user_can_edit_own_profile_and_change_password(self):
        self.client.force_login(self.regular)
        page = self.client.get(reverse('profile_settings'))
        self.assertEqual(page.status_code, 200)
        response = self.client.post(reverse('profile_settings'), {
            'action': 'profile', 'last_name': '홍', 'first_name': '길동',
            'email': 'profile@example.com', 'avatar_seed': 'new-avatar',
        })
        self.assertRedirects(response, reverse('profile_settings'))
        self.regular.refresh_from_db(); self.regular.profile.refresh_from_db()
        self.assertEqual((self.regular.last_name, self.regular.first_name), ('홍', '길동'))
        self.assertEqual(self.regular.profile.avatar_seed, 'new-avatar')

        response = self.client.post(reverse('profile_settings'), {
            'action': 'password', 'old_password': 'OldPass!234',
            'new_password1': 'NewStrongPass!456', 'new_password2': 'NewStrongPass!456',
        })
        self.assertRedirects(response, reverse('profile_settings'))
        self.regular.refresh_from_db()
        self.assertTrue(self.regular.check_password('NewStrongPass!456'))
        self.assertEqual(self.client.get(reverse('profile_settings')).status_code, 200)

    def test_custom_user_management_permissions_and_account_creation(self):
        self.client.force_login(self.regular)
        self.assertEqual(self.client.get(reverse('user_management')).status_code, 302)

        self.client.force_login(self.staff)
        page = self.client.get(reverse('user_management'))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, '사용자 관리')
        response = self.client.post(reverse('managed_user_create'), {
            'username': 'created-user', 'last_name': '김', 'first_name': '엔지니어',
            'email': 'created@example.com', 'user_rank': 'senior_researcher',
            'is_active': 'on', 'is_staff': 'on',
            'password1': 'CreatedPass!234', 'password2': 'CreatedPass!234',
        })
        created = get_user_model().objects.get(username='created-user')
        self.assertRedirects(response, reverse('managed_user_edit', args=[created.pk]))
        self.assertTrue(created.is_active)
        self.assertFalse(created.is_staff)
        self.assertEqual(created.profile.user_rank, 'senior_researcher')

    def test_sidebar_groups_admin_navigation_for_staff_only(self):
        self.client.force_login(self.staff)
        page = self.client.get(reverse('user_management'))
        self.assertContains(page, '<div class="ib-nav-group">관리</div>')
        self.assertContains(page, '<div class="ib-nav-group">주소</div>')
        self.assertContains(page, f'<a href="{reverse("user_management")}" aria-current="page">')
        self.assertContains(page, f'href="{reverse("profile_settings")}"')
        self.assertContains(page, f'href="{reverse("rma_shipping_address_list")}"')
        self.assertContains(page, f'href="{reverse("idc_location_list")}"')

        self.client.force_login(self.regular)
        regular_page = self.client.get(reverse('dashboard'))
        self.assertNotContains(regular_page, '<div class="ib-nav-group">관리</div>')
        self.assertNotContains(regular_page, f'href="{reverse("user_management")}"')

    def test_staff_can_add_and_delete_unused_rank(self):
        self.client.force_login(self.staff)
        response = self.client.post(reverse('user_rank_create'), {
            'name': '파트장', 'sort_order': 45,
        })
        self.assertRedirects(response, reverse('user_management'))
        rank = UserRank.objects.get(name='파트장')
        self.assertContains(self.client.get(reverse('user_management')), '파트장')

        response = self.client.post(reverse('user_rank_delete', args=[rank.pk]))
        self.assertRedirects(response, reverse('user_management'))
        self.assertFalse(UserRank.objects.filter(pk=rank.pk).exists())

    def test_rank_in_use_and_default_rank_cannot_be_deleted(self):
        self.client.force_login(self.staff)
        rank = UserRank.objects.create(name='프로젝트 리더', sort_order=50)
        self.regular.profile.user_rank = rank.code
        self.regular.profile.save(update_fields=['user_rank'])

        self.client.post(reverse('user_rank_delete', args=[rank.pk]))
        self.assertTrue(UserRank.objects.filter(pk=rank.pk).exists())
        self.assertEqual(self.regular.profile.get_user_rank_display(), '프로젝트 리더')

        default_rank = UserRank.objects.get(code='researcher')
        UserProfile.objects.filter(user_rank='researcher').update(user_rank='senior_researcher')
        self.client.post(reverse('user_rank_delete', args=[default_rank.pk]))
        self.assertTrue(UserRank.objects.filter(pk=default_rank.pk).exists())

    def test_new_rank_is_available_when_creating_user(self):
        rank = UserRank.objects.create(name='기술위원', sort_order=55)
        self.client.force_login(self.staff)
        response = self.client.post(reverse('managed_user_create'), {
            'username': 'ranked-user', 'last_name': '박', 'first_name': '위원',
            'email': 'ranked@example.com', 'user_rank': rank.code,
            'is_active': 'on', 'password1': 'CreatedPass!234',
            'password2': 'CreatedPass!234',
        })
        created = get_user_model().objects.get(username='ranked-user')
        self.assertRedirects(response, reverse('managed_user_edit', args=[created.pk]))
        self.assertEqual(created.profile.user_rank, rank.code)

    def test_superuser_can_update_account_and_reset_password(self):
        self.client.force_login(self.superuser)
        response = self.client.post(reverse('managed_user_edit', args=[self.regular.pk]), {
            'action': 'account', 'username': self.regular.username,
            'last_name': '이', 'first_name': '수정', 'email': 'edited@example.com',
            'user_rank': 'chief_researcher', 'is_active': 'on', 'is_staff': 'on',
        })
        self.assertRedirects(response, reverse('managed_user_edit', args=[self.regular.pk]))
        self.regular.refresh_from_db(); self.regular.profile.refresh_from_db()
        self.assertTrue(self.regular.is_staff)
        self.assertEqual(self.regular.profile.user_rank, 'chief_researcher')

        response = self.client.post(reverse('managed_user_edit', args=[self.regular.pk]), {
            'action': 'password', 'new_password1': 'ResetPass!789', 'new_password2': 'ResetPass!789',
        })
        self.assertRedirects(response, reverse('managed_user_edit', args=[self.regular.pk]))
        self.regular.refresh_from_db()
        self.assertTrue(self.regular.check_password('ResetPass!789'))

    def test_hardware_rules_are_managed_from_custom_page(self):
        self.client.force_login(self.staff)
        page = self.client.get(reverse('hardware_model_rules'))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, self.product.model_name)
        self.assertContains(page, self.switch_model.model_name)
        self.assertContains(page, '내장 디스크')

        response = self.client.post(reverse('product_hardware_rule_update', args=[self.product.pk]), {
            'max_disk_count': 48, 'controller_node_count': 1, 'cluster_ports': 'e1a, e1b',
            'fabric_pool_ports_per_node': 2, 'storage_ports_per_node': 4,
        })
        self.assertRedirects(response, reverse('hardware_model_rules'))
        self.product.refresh_from_db()
        self.assertEqual(self.product.controller_node_count, 1)
        self.assertEqual(self.product.cluster_ports, ['e1a', 'e1b'])
        self.assertEqual(self.product.max_disk_count, 48)

        response = self.client.post(reverse('switch_hardware_rule_update', args=[self.switch_model.pk]), {
            'port_count': 64, 'isl_ports': '63, 64',
            'supports_cluster': 'on', 'supports_fabric_pool': 'on', 'supports_storage': 'on',
        })
        self.assertRedirects(response, reverse('hardware_model_rules'))
        self.switch_model.refresh_from_db()
        self.assertEqual((self.switch_model.port_count, self.switch_model.isl_ports), (64, [63, 64]))
        self.assertTrue(self.switch_model.supports_storage)

    def test_hardware_rules_can_be_created_and_unused_rules_deleted(self):
        self.client.force_login(self.staff)
        controller_data = {
            'lineup': 'AFF', 'model_name': 'New Rule A70', 'unit_height': 4,
            'max_disk_count': 24, 'controller_node_count': 2,
            'cluster_ports': 'e3a, e3b', 'fabric_pool_ports_per_node': 2,
            'storage_ports_per_node': 0,
        }
        response = self.client.post(reverse('product_hardware_rule_create'), controller_data)
        self.assertRedirects(response, reverse('hardware_model_rules'))
        product = Product.objects.get(model_name='New Rule A70')
        self.assertEqual((product.device_type, product.cluster_ports), ('controller', ['e3a', 'e3b']))

        duplicate = self.client.post(reverse('product_hardware_rule_create'), {
            **controller_data, 'model_name': 'new rule a70',
        })
        self.assertEqual(duplicate.status_code, 200)
        self.assertContains(duplicate, '동일한 컨트롤러 모델이 이미 등록되어 있습니다.')

        response = self.client.post(reverse('product_hardware_rule_delete', args=[product.pk]))
        self.assertRedirects(response, reverse('hardware_model_rules'))
        product.refresh_from_db()
        self.assertFalse(product.is_active)
        self.client.post(reverse('product_hardware_rule_restore', args=[product.pk]))
        product.refresh_from_db()
        self.assertTrue(product.is_active)

        switch_data = {
            'model_name': 'Nexus Test 64', 'rack_mount_mode': 'individual',
            'unit_height': 1, 'port_count': 64, 'isl_ports': '63, 64',
            'supports_cluster': 'on', 'supports_fabric_pool': 'on',
        }
        response = self.client.post(reverse('switch_hardware_rule_create'), switch_data)
        self.assertRedirects(response, reverse('hardware_model_rules'))
        switch_model = SwitchModel.objects.get(model_name='Nexus Test 64')
        self.assertEqual(switch_model.isl_ports, [63, 64])
        self.client.post(reverse('switch_hardware_rule_delete', args=[switch_model.pk]))
        switch_model.refresh_from_db()
        self.assertFalse(switch_model.is_active)

    def test_hardware_rule_in_use_can_be_archived_without_losing_reference(self):
        customer = Customer.objects.create(name='Rule protection customer')
        InstallBase.objects.create(
            customer=customer, product=self.product, location='Seoul',
            service_name='Rule protection', project='Rule protection',
            serial_number_1='RULE-PROTECTED-01', cluster_name='rule-protected',
            ontap_version='9.16.1', install_date=date(2026, 10, 21),
            maintenance_start=date(2026, 10, 21), service_level='4HR',
        )
        self.client.force_login(self.staff)
        response = self.client.post(reverse('product_hardware_rule_delete', args=[self.product.pk]))
        self.assertRedirects(response, reverse('hardware_model_rules'))
        self.product.refresh_from_db()
        self.assertFalse(self.product.is_active)
        self.assertTrue(InstallBase.objects.filter(product=self.product).exists())
        page = self.client.get(reverse('hardware_model_rules') + '?status=archived')
        self.assertContains(page, self.product.model_name)

    def test_duplicate_model_merge_moves_references_and_audit_log_is_recorded(self):
        customer = Customer.objects.create(name='Merge customer')
        duplicate = Product.objects.create(
            device_type='controller', lineup='FAS', model_name='Duplicate Rule',
            controller_node_count=2,
        )
        storage = InstallBase.objects.create(
            customer=customer, product=duplicate, location='Seoul', service_name='Merge',
            project='Merge', serial_number_1='MERGE-01', cluster_name='merge-cluster',
            ontap_version='9.16.1', install_date=date(2026, 10, 21),
            maintenance_start=date(2026, 10, 21), service_level='4HR',
        )
        self.client.force_login(self.staff)
        response = self.client.post(reverse('product_hardware_rule_merge', args=[duplicate.pk]), {
            'target_id': self.product.pk,
        })
        self.assertRedirects(response, reverse('hardware_model_rules'))
        storage.refresh_from_db(); duplicate.refresh_from_db()
        self.assertEqual(storage.product_id, self.product.pk)
        self.assertFalse(duplicate.is_active)
        self.assertTrue(ChangeLog.objects.filter(actor=self.staff, object_id=str(duplicate.pk)).exists())

    def test_global_search_finds_storage_and_change_log_is_staff_only(self):
        customer = Customer.objects.create(name='Search customer')
        storage = InstallBase.objects.create(
            customer=customer, product=self.product, location='Seoul', service_name='Search',
            project='Search', serial_number_1='SEARCH-SERIAL', cluster_name='unique-search-cluster',
            ontap_version='9.16.1', install_date=date(2026, 10, 21),
            maintenance_start=date(2026, 10, 21), service_level='4HR',
        )
        self.client.force_login(self.regular)
        page = self.client.get(reverse('global_search'), {'q': 'unique-search'})
        self.assertContains(page, storage.cluster_name)
        self.assertEqual(self.client.get(reverse('change_log_list')).status_code, 302)
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(reverse('change_log_list')).status_code, 200)

    def test_change_log_shows_actor_full_name_and_finds_it(self):
        self.staff.last_name, self.staff.first_name = '홍', '길동'
        self.staff.save()
        Customer.objects.create(name='이름 확인 고객사')
        ChangeLog.objects.create(actor=self.staff, action='create', model_name='installbase.customer', object_id='1', object_label='이름 확인 고객사')
        self.client.force_login(self.staff)
        page = self.client.get(reverse('change_log_list'), {'q': '홍길동'})
        self.assertContains(page, '홍길동')
        self.assertContains(page, '이름 확인 고객사')


class RMAShippingAddressTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username='rma-address-user')
        cls.customer = Customer.objects.create(name='RMA address customer')
        cls.idc = IDCLocation.objects.create(
            customer=cls.customer, name='가산 IDC', address='서울시 금천구 테스트로 1', detail='3층'
        )
        cls.part = Part.objects.create(category='Controller', part_number='RMA-PART-01', part_type='controller')
        cls.address = RMAShippingAddress.objects.create(name='본사 접수처', address='서울시 서초구 테스트로 2')

    def setUp(self):
        self.client.force_login(self.user)

    def test_rma_create_from_issue_prefills_case_even_when_issue_is_closed(self):
        from .models import Issue
        closed = Issue.objects.create(title='닫힌 장애', status='종료', case_number='2010000001', issue_date=date(2026, 11, 1), issue_type='issue')
        found = self.client.get(reverse('get_cases_ajax'), {'case_number': closed.pk}).json()['cases']
        self.assertEqual([(c['id'], c['case_number']) for c in found], [(closed.pk, '2010000001')])  # 이슈 상세 버튼이 넘긴 번호는 상태와 관계없이 찾는다
        self.assertEqual(self.client.get(reverse('get_cases_ajax'), {'q': '닫힌'}).json()['cases'], [])  # 검색창은 진행 중인 케이스만

    def test_address_management_crud_and_sidebar(self):
        page = self.client.get(reverse('rma_shipping_address_list'))
        self.assertContains(page, '본사 접수처')
        self.assertContains(page, f'<a href="{reverse("rma_list")}" ')  # 사이드바 RMA 메뉴
        response = self.client.post(reverse('rma_shipping_address_create'), {
            'name': '부산 접수처', 'address': '부산시 테스트로 3',
        })
        self.assertRedirects(response, reverse('rma_shipping_address_list'))
        created = RMAShippingAddress.objects.get(name='부산 접수처')
        self.client.post(reverse('rma_shipping_address_update', args=[created.pk]), {
            'name': '부산 물류센터', 'address': '부산시 테스트로 4',
        })
        created.refresh_from_db()
        self.assertEqual(created.name, '부산 물류센터')
        self.client.post(reverse('rma_shipping_address_delete', args=[created.pk]))
        self.assertFalse(RMAShippingAddress.objects.filter(pk=created.pk).exists())

    def test_rma_create_can_select_rma_and_idc_addresses(self):
        response = self.client.get(reverse('rma_create'))
        labels = [item['label'] for item in response.context['delivery_destinations']]
        self.assertTrue(any('본사 접수처' in label for label in labels))
        self.assertTrue(any('가산 IDC' in label for label in labels))

        response = self.client.post(reverse('rma_create'), {
            'rma_quantity': '1', 'rma_number_0': 'RMA-ADDR-01',
            'part_id_0': self.part.pk, 'part_quantity_0': '1',
            'delivery_destination_0': f'idc:{self.idc.pk}',
            'return_destination_0': f'rma:{self.address.pk}',
            'is_delayed_0': 'not_delivered', 'return_status_0': 'not_returned',
        })
        self.assertRedirects(response, reverse('rma_list'))
        rma = RMA.objects.get(rma_number='RMA-ADDR-01')
        self.assertEqual(rma.delivery_idc_location, self.idc)
        self.assertEqual(rma.delivery_region, 'RMA address customer / 가산 IDC')
        self.assertIn('3층', rma.delivery_address)
        self.assertEqual(rma.return_shipping_address, self.address)
        self.assertEqual(rma.return_region, self.address.name)
        self.assertEqual(rma.return_address, self.address.address)

        form = RMAForm(data={
            'rma_number': 'RMA-ADDR-02', 'part': self.part.pk, 'part_quantity': 1,
            'delivery_destination': f'rma:{self.address.pk}', 'return_required': 'required',
            'return_destination': f'idc:{self.idc.pk}',
            'is_delayed': 'not_delivered', 'return_status': 'not_returned',
        })
        self.assertTrue(form.is_valid(), form.errors)
        managed_rma = form.save()
        self.assertEqual(managed_rma.shipping_address, self.address)
        self.assertEqual(managed_rma.delivery_address, self.address.address)
        self.assertEqual(managed_rma.return_idc_location, self.idc)
        self.assertIn('3층', managed_rma.return_address)
        update_page = self.client.get(reverse('rma_update', args=[managed_rma.pk]))
        self.assertContains(update_page, 'id_return_destination')
        self.assertContains(update_page, f'idc:{self.idc.pk}')

    def test_rma_create_without_return_destination(self):
        response = self.client.post(reverse('rma_create'), {
            'rma_quantity': '1', 'rma_number_0': 'RMA-NORET-01', 'return_required': 'required',
            'part_id_0': self.part.pk, 'part_quantity_0': '1',
            'delivery_destination_0': f'rma:{self.address.pk}', 'return_destination_0': '',
            'is_delayed_0': 'not_delivered', 'return_status_0': 'not_returned',
        })
        self.assertRedirects(response, reverse('rma_list'))
        rma = RMA.objects.get(rma_number='RMA-NORET-01')
        self.assertEqual(rma.return_required, 'required')
        self.assertIsNone(rma.return_shipping_address)
        page = self.client.get(reverse('rma_create'))
        self.assertNotContains(page, "missingFields.push('반납 지역')")
        self.assertNotContains(page, 'select.required')

    def test_return_destination_required_only_with_return_date(self):
        data = {
            'rma_number': 'RMA-NODATE', 'part': self.part.pk, 'part_quantity': 1,
            'delivery_destination': f'rma:{self.address.pk}', 'return_required': 'required',
            'return_destination': '', 'is_delayed': 'not_delivered', 'return_status': 'not_returned',
        }
        self.assertTrue(RMAForm(data=data).is_valid(), RMAForm(data=data).errors)
        dated = RMAForm(data={**data, 'return_date': '2026-11-09'})
        self.assertFalse(dated.is_valid())
        self.assertIn('return_destination', dated.errors)

    def test_return_action_selects_destination_and_keeps_snapshot(self):
        rma = RMA.objects.create(
            rma_number='RMA-RETURN-01', part=self.part,
            delivery_region=self.address.name, delivery_address=self.address.address,
            return_required='required', return_status='not_returned',
        )
        response = self.client.post(reverse('rma_return', args=[rma.pk]), {
            'return_destination': f'idc:{self.idc.pk}', 'return_date': '2026-10-22',
        })
        self.assertRedirects(response, reverse('rma_list'))
        rma.refresh_from_db()
        self.assertEqual(rma.return_status, 'returned')
        self.assertEqual(rma.return_idc_location, self.idc)
        self.assertEqual(rma.return_region, 'RMA address customer / 가산 IDC')
        self.assertIn('3층', rma.return_address)

    def test_inline_address_create_and_snapshot_survive_delete(self):
        response = self.client.post(reverse('add_rma_shipping_address_ajax'), {
            'name': '현장 접수처', 'address': '경기도 테스트로 5',
        })
        self.assertEqual(response.status_code, 200)
        address = RMAShippingAddress.objects.get(name='현장 접수처')
        rma = RMA.objects.create(
            rma_number='RMA-SNAPSHOT', part=self.part, delivery_region=address.name,
            delivery_address=address.address, shipping_address=address,
        )
        self.client.post(reverse('rma_shipping_address_delete', args=[address.pk]))
        rma.refresh_from_db()
        self.assertIsNone(rma.shipping_address)
        self.assertEqual(rma.delivery_region, '현장 접수처')
        self.assertEqual(rma.delivery_address, '경기도 테스트로 5')


class BuildReportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username='report-engineer', last_name='허', first_name='정수')
        cls.customer = Customer.objects.create(name='Report customer')
        cls.other = Customer.objects.create(name='Other customer')
        cls.model = Product.objects.create(device_type='controller', lineup='AFF', model_name='A50', unit_height=2)
        common = dict(product=cls.model, location='Test IDC', service_name='svc', project='prj', ontap_version='9.17.1',
                      install_date=date(2026, 10, 1), service_level='4HR')
        cls.ha1 = InstallBase.objects.create(customer=cls.customer, cluster_name='rep-cl', node_name_1='n1', node_name_2='n2',
                                             serial_number_1='SER-1', serial_number_2='SER-2', **common)
        cls.ha2 = InstallBase.objects.create(customer=cls.customer, cluster_name='rep-cl', node_name_1='n3', node_name_2='n4',
                                             serial_number_1='SER-3', serial_number_2='SER-4', **common)
        # 다른 고객사의 같은 이름 클러스터는 보고서에 섞이면 안 된다.
        InstallBase.objects.create(customer=cls.other, cluster_name='rep-cl', serial_number_1='OTHER-SER', **common)

    def setUp(self):
        self.client.force_login(self.user)

    def test_form_preselects_cluster_from_detail_link(self):
        response = self.client.get(reverse('build_report'), {'installbase': self.ha2.pk})
        self.assertContains(response, f'value="{self.customer.pk}:rep-cl" checked')
        self.assertContains(response, f'value="{self.other.pk}:rep-cl">')
        self.assertContains(response, 'value="허정수"')

    def test_post_builds_pptx_with_selected_cluster_only(self):
        from io import BytesIO
        from pptx import Presentation
        response = self.client.post(reverse('build_report'), {
            'clusters': [f'{self.customer.pk}:rep-cl'], 'project': 'Test 사업', 'summary': '첫 줄\r\n둘째 줄',
            'checks': 'HA 테스트 | 정상 |\nASUP 확인 | 확인 필요 | 방화벽',
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn('presentationml', response['Content-Type'])
        self.assertIn('.pptx', response['Content-Disposition'])
        deck = Presentation(BytesIO(response.content))
        texts = ' '.join(shape.text_frame.text for slide in deck.slides for shape in slide.shapes if shape.has_text_frame)
        cells = ' '.join(cell.text for slide in deck.slides for shape in slide.shapes if shape.has_table
                         for row in shape.table.rows for cell in row.cells)
        self.assertIn('Report customer NetApp 스토리지 구축 완료 보고서', texts)
        self.assertIn('Test 사업', texts)
        for serial in ('SER-1', 'SER-2', 'SER-3', 'SER-4'):
            self.assertIn(serial, cells)
        self.assertNotIn('OTHER-SER', cells)
        self.assertIn('확인 필요', cells)
        self.assertIn('둘째 줄', texts)
        self.assertNotIn('\r', texts)
        # 표지·개요·요약·클러스터(구분·하드웨어·노드·이력)·점검·확인. 랙·스위치·Active IQ·특이사항이 없으면 그 장은 빠진다
        self.assertEqual(len(deck.slides), 9)
        self.assertIn('하드웨어 사양 및 운영 정보', texts)
        self.assertIn('랙 높이', cells)

    def test_post_without_cluster_redirects_back(self):
        response = self.client.post(reverse('build_report'), {'clusters': ['abc', f'{self.customer.pk}:']})
        self.assertRedirects(response, reverse('build_report'))


class ActiveIQNetworkPortTests(TestCase):
    def test_persist_updates_installbase_ontap_and_bmc_versions(self):
        from .views import _active_iq_persist
        customer = Customer.objects.create(name='AIQ ver')
        model = Product.objects.create(device_type='controller', model_name='A50', unit_height=2)
        ib = InstallBase.objects.create(customer=customer, product=model, cluster_name='aiq-ver', serial_number_1='s1', serial_number_2='S2',
                                        location='x', service_name='s', project='p', ontap_version='9.14.1', bmc_version_1='18.1',
                                        install_date=date(2026, 1, 1), service_level='4HR', active_iq_enabled=True)

        def node(host, serial, fw='19.4'):
            row = {'hostName': host, 'serialNumber': serial, 'osVersion': '9.17.1P5', 'latestAsup': {}, 'risks': {'risks': []}}
            if fw:
                row['systemFirmware'] = {'type': 'BMC', 'currentVersion': fw}
            return row
        ok, err = _active_iq_persist('aiq-ver', [{'id': 'c', 'name': 'aiq-ver', 'systems': [node('n01', 'S1'), node('n02', 'S2', '19.5P1')]}], '', ib)
        self.assertTrue(ok, err)
        ib.refresh_from_db()
        # 시리얼 대소문자는 가리지 않고, BMC는 노드마다 따로 받는다
        self.assertEqual((ib.ontap_version, ib.bmc_version_1, ib.bmc_version_2), ('9.17.1P5', '19.4', '19.5P1'))
        # BMC 정보 없이 다시 받으면 BMC는 그대로 둔다
        InstallBase.objects.filter(pk=ib.pk).update(bmc_version_1='19.3')
        _active_iq_persist('aiq-ver', [{'id': 'c', 'name': 'aiq-ver', 'systems': [node('n01', 'S1', ''), node('n02', 'S2', '')]}], '', ib)
        ib.refresh_from_db()
        self.assertEqual((ib.bmc_version_1, ib.bmc_version_2), ('19.3', '19.5P1'))

    def test_fallback_sync_without_health_fields_keeps_last_autosupport_and_risks(self):
        from .views import _active_iq_persist
        from .models import ActiveIQSystem
        health = {'hostName': 'n01', 'serialNumber': 'H1', 'autoSupportConfig': {'autoSupportStatus': 'ON'},
                  'latestAsup': {'generatedDate': '2026-11-14T23:19:51Z', 'subject': 'WEEKLY_LOG'},
                  'systemFirmware': {'currentVersion': '19.4'}, 'risks': {'risks': [{'riskId': 'R1', 'severity': 'HIGH', 'shortName': 'risk'}]}}
        _active_iq_persist('aiq-keep', [{'id': 'c', 'name': 'aiq-keep', 'systems': [health]}])
        # AutoSupport 필드가 실패해 기본 쿼리로 다시 받은 날: 응답에 latestAsup·risks가 없다
        _active_iq_persist('aiq-keep', [{'id': 'c', 'name': 'aiq-keep', 'systems': [{'hostName': 'n01', 'serialNumber': 'H1'}]}])
        node = ActiveIQSystem.objects.get(cluster__cluster_name='aiq-keep')
        self.assertEqual((node.asup_status, node.asup_subject, node.bmc_version), ('ON', 'WEEKLY_LOG', '19.4'))
        self.assertIsNotNone(node.asup_generated_at)
        self.assertIsNotNone(node.health_synced_at)
        self.assertEqual(list(node.risks.values_list('risk_id', flat=True)), ['R1'])
        # 정상 응답에서 latestAsup이 비어 오면 그대로 반영한다(실제로 수신 기록이 없는 장비)
        _active_iq_persist('aiq-keep', [{'id': 'c', 'name': 'aiq-keep', 'systems': [{**health, 'latestAsup': None, 'risks': {'risks': []}}]}])
        node = ActiveIQSystem.objects.get(cluster__cluster_name='aiq-keep')
        self.assertIsNone(node.asup_generated_at)
        self.assertFalse(node.risks.exists())

    def test_persist_and_detail_group_ifgrp_members_vlans_and_broadcast_domains(self):
        from .views import _active_iq_persist, detail_active_iq
        customer = Customer.objects.create(name='AIQ customer')
        model = Product.objects.create(device_type='controller', model_name='A50', unit_height=2)
        ib = InstallBase.objects.create(customer=customer, product=model, cluster_name='aiq-cl', serial_number_1='S1', serial_number_2='S2',
                                        location='x', service_name='s', project='p', ontap_version='9', install_date=date(2026, 1, 1),
                                        service_level='4HR', active_iq_enabled=True)

        def system(host, serial, partner):
            return {'hostName': host, 'serialNumber': serial, 'partner': {'serialNumber': partner},
                    'drivesSummary': [{'driveModel': 'X4028', 'driveType': 'SSD', 'count': 14, 'firmware': {'currentVersion': 'NA52'}}],
                    'networkPorts': {'networkPorts': [
                        {'port': 'a0a', 'type': 'IF_GROUP', 'role': 'DATA', 'link': 'UP', 'interfaceGroupOwner': None, 'maxTransmissionUnitBytes': 9000},
                        {'port': 'a0a-720', 'type': 'VLAN', 'role': 'DATA', 'link': 'UP', 'broadcastDomain': 'vlan_720', 'ipspaceName': 'Default', 'maxTransmissionUnitBytes': 1500},
                        {'port': 'e2a', 'type': 'PHYSICAL', 'role': 'DATA', 'link': 'UP', 'interfaceGroupOwner': 'a0a*', 'speedOperationalMbps': '25000'},
                        {'port': 'e2c', 'type': 'PHYSICAL', 'role': 'DATA', 'link': 'DOWN', 'interfaceGroupOwner': 'a0a*', 'speedOperationalMbps': '25000'},
                        {'port': 'e4a', 'type': 'PHYSICAL', 'role': 'CLUSTER', 'link': 'UP', 'broadcastDomain': 'Cluster', 'ipspaceName': 'Cluster', 'maxTransmissionUnitBytes': 9000},
                    ]},
                    'portInterface': {
                        'onboardPorts': [{'portAddress': '0a', 'portStatus': 'UP', 'operationalSpeedGbps': 12, 'configuredProtocol': 'SAS'},
                                         {'portAddress': 'e0S', 'portStatus': 'up', 'configuredProtocol': 'ETHERNET'}],
                        'adapterCards': [{'slotNumber': '3', 'ports': [{'portAddress': '3a', 'portStatus': 'UP', 'operationalSpeedGbps': '12', 'configuredProtocol': 'SAS'},
                                                                      {'portAddress': '3d', 'portStatus': 'DOWN', 'operationalSpeedGbps': 0, 'configuredProtocol': 'SAS'}]},
                                         {'slotNumber': '5', 'ports': [{'portAddress': 'e5a', 'portStatus': 'UP', 'operationalSpeedGbps': 100, 'configuredProtocol': 'ETHERNET'}]}]},
                    'adapterInterface': {'slots': [
                        {'slotNumber': '0', 'adapters': [{'name': 'Baseboard Management Control', 'marketingPartNumber': None}]},
                        {'slotNumber': '5', 'adapters': [{'name': 'Dual 100G Ethernet Controller', 'marketingPartNumber': 'X1151A'},
                                                         {'name': 'FC Target (CNA)', 'interfaces': [{'name': '5a', 'state': 'LINK_NOT_CONNECTED'}]}]},
                        {'slotNumber': '1', 'adapters': [{'name': 'FC Target Host Adapter', 'marketingPartNumber': 'X1135A',
                                                          'interfaces': [{'name': '1a', 'state': 'ONLINE'}, {'name': '1b', 'state': 'LINK_NOT_CONNECTED'}]}]},
                        {'slotNumber': '3', 'adapters': [{'name': 'SAS Host Adapter', 'marketingPartNumber': 'X92071A'}, {'name': 'SAS Host Adapter', 'marketingPartNumber': None}]}]}}
        InstallBase.objects.filter(pk=ib.pk).update(controller_slots='slot 1 OK: X1111A 옛 카드\n케이블 교체 예정')
        ok, err = _active_iq_persist('aiq-cl', [{'id': 'c', 'name': 'aiq-cl', 'systems': [system('n01', 'S1', 'S2'), system('n02', 'S2', 'S1')]}], '', ib)
        self.assertTrue(ok, err)
        data = detail_active_iq(ib, [ib])
        ha = data['sets'][ib.pk]
        self.assertEqual(ha['disks'], 28)  # 노드마다 절반씩 오므로 두 노드를 합친다
        group = ha['ifgrps']['S1'][0]
        self.assertEqual((group['name'], group['mtu']), ('a0a', '9000'))
        self.assertEqual([(m['port'], m['up']) for m in group['members']], [('e2a', True), ('e2c', False)])
        self.assertEqual([v['domain'] for v in group['vlans']], ['vlan_720'])
        self.assertNotIn('domains', ha)  # broadcast domain은 HA가 아니라 클러스터 단위다
        # 포트 상자는 확장 카드 목록이 비어도 네트워크 포트의 물리 포트로 그린다(메인보드 포트 포함)
        # 메인보드 SAS(0a)는 붙고 메인보드 내부 이더넷(e0S)은 빠진다. 속도 0은 빈칸
        self.assertEqual([(p['name'], p['kind'], p['speed'], p['up']) for p in ha['ports']['S1']],
                         [('e2a', 'Data Network', '25', True), ('e2c', 'Data Network', '25', False), ('e4a', 'Cluster Network', '', True),
                          ('0a', 'SAS', '12', True), ('3a', 'SAS', '12', True), ('3d', 'SAS', '', False), ('e5a', 'NVMe Storage', '100', True),
                          ('1a', 'FC', '', True), ('1b', 'FC', '', False)])  # CNA의 FC 5a는 e5a와 같은 포트라 뺀다
        # 컨트롤러 슬롯 칸은 Active IQ 슬롯(메인보드 0번 제외, 번호순)으로 바뀌고 메모 줄은 남는다
        ib.refresh_from_db()
        self.assertEqual(ib.controller_slots, 'slot 1: X1135A FC Target Host Adapter\nslot 3: X92071A SAS Host Adapter\n'
                                              'slot 5: X1151A Dual 100G Ethernet Controller / FC Target (CNA)\n케이블 교체 예정')
        domains = {d['name']: d for d in data['domains']}
        self.assertEqual(list(domains), ['vlan_720', 'Cluster'])  # Default IPspace가 먼저
        self.assertEqual([(p['node'], p['port']) for p in domains['Cluster']['ports']], [('n01', 'e4a'), ('n02', 'e4a')])


class ClusterOntapVersionSyncTests(TestCase):
    def test_changing_one_ha_ontap_version_updates_every_ha_in_the_same_cluster_with_changelog(self):
        from .views import sync_cluster_ontap_version
        customer = Customer.objects.create(name='ONTAP customer')
        other_customer = Customer.objects.create(name='Other ONTAP customer')
        model = Product.objects.create(device_type='controller', model_name='A50', unit_height=2)
        common = dict(product=model, location='x', service_name='s', project='p', install_date=date(2026, 1, 1), service_level='4HR')
        ha1 = InstallBase.objects.create(customer=customer, cluster_name='cl', ontap_version='9.16.1', serial_number_1='A', **common)
        ha2 = InstallBase.objects.create(customer=customer, cluster_name='cl', ontap_version='9.16.1', serial_number_1='B', **common)
        gone = InstallBase.objects.create(customer=customer, cluster_name='cl', ontap_version='9.16.1', serial_number_1='C', **common)
        gone.deleted_at = gone.created_at
        gone.save(update_fields=['deleted_at'])
        stranger = InstallBase.objects.create(customer=other_customer, cluster_name='cl', ontap_version='9.16.1', serial_number_1='D', **common)
        ha1.ontap_version = '9.17.1P8'
        ha1.save()
        before = ChangeLog.objects.count()
        self.assertEqual(sync_cluster_ontap_version(ha1), 1)
        for row, version in ((ha2, '9.17.1P8'), (gone, '9.16.1'), (stranger, '9.16.1')):
            row.refresh_from_db()
            self.assertEqual(row.ontap_version, version)
        self.assertGreater(ChangeLog.objects.count(), before)  # save()로 바꿔 변경 이력이 남는다
        self.assertEqual(sync_cluster_ontap_version(ha1), 0)


class IssueFormTargetParamTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_user(username='issue-engineer'))

    def test_target_params_are_escaped_and_use_real_route(self):
        response = self.client.get(reverse('issue_create'), {'target_node': "1';alert(1)//", 'target_cluster': '2;alert(2)'})
        html = response.content.decode()
        self.assertNotIn("1';alert(1)", html)  # 따옴표가 \u0027로 바뀌어 문자열을 못 벗어난다
        self.assertIn("'1\\u0027\\u003Balert(1)//'", html)
        self.assertIn("'2\\u003Balert(2)'", html)
        self.assertIn(reverse('get_node_info_ajax'), html)
        self.assertNotIn('/api/get-node-info/', html)

    def test_info_views_ignore_non_numeric_ids(self):
        for name, key in (('get_node_info_ajax', 'node_id'), ('get_cluster_info_ajax', 'cluster_id')):
            response = self.client.get(reverse(name), {key: 'abc'})
            self.assertEqual(response.status_code, 200)


class IssueStatusPillTests(TestCase):
    def test_open_issue_shows_its_status_not_rma_progress(self):
        from datetime import date
        from types import SimpleNamespace
        from .views import issue_case

        def issue(status, rmas):
            return SimpleNamespace(target_cluster=None, target_node=None, status=status, issue_date=date(2026, 11, 1),
                                   rmas=SimpleNamespace(all=lambda: rmas))
        rma = lambda **kw: SimpleNamespace(deleted_at=None, is_delayed='', return_status='not_returned', delivery_date=None, **{k: v for k, v in kw.items()})
        today = date(2026, 11, 5)
        self.assertEqual(issue_case(issue('진행중', [rma()]), today)['pill'], '진행중')
        self.assertEqual(issue_case(issue('진행중', []), today)['pill'], '진행중')
        late = SimpleNamespace(deleted_at=None, is_delayed='delayed', return_status='not_returned', delivery_date=None)
        self.assertEqual(issue_case(issue('진행중', [late]), today)['pill'], '진행중 · 지연배송')
        self.assertEqual(issue_case(issue('종료', []), today)['pill'], '종료')
        # 막대 순서는 등록 · 배송 · 종료 · 반납
        flow = lambda *args: issue_case(issue(*args), today)['flow']
        returned = SimpleNamespace(deleted_at=None, is_delayed='', return_status='returned', delivery_date=date(2026, 11, 2))
        self.assertEqual(flow('진행중', [rma()]), ['on', 'now', '', ''])
        self.assertEqual(flow('진행중', [returned]), ['on', 'on', 'now', ''])
        self.assertEqual(flow('종료', [rma()]), ['on', 'on', 'on', 'now'])
        self.assertEqual(flow('종료', [returned]), ['on', 'on', 'on', 'on'])

    def test_issue_list_orders_open_then_closed_unreturned_then_closed(self):
        from .models import Issue
        user = get_user_model().objects.create_user('issue-sort')
        self.client.force_login(user)
        part = Part.objects.create(category='disk', part_number='SORT-PART', part_type='disk')
        made = {}
        for title, status, day, return_status in (('done-new', '종료', 9, None), ('open-old', '진행중', 1, None), ('unret', '종료', 5, 'not_returned'),
                                                  ('open-new', '진행중', 8, None), ('returned', '종료', 7, 'returned')):
            made[title] = Issue.objects.create(title=title, status=status, issue_date=date(2026, 11, day), issue_type='issue')
            if return_status:
                RMA.objects.create(case_number=made[title], part=part, rma_number=f'RMA-{title}', return_status=return_status)
        titles = [i.title for i in self.client.get(reverse('issue_list')).context['page_obj']]
        self.assertEqual(titles, ['open-new', 'open-old', 'unret', 'done-new', 'returned'])


class RMAListOrderTests(TestCase):
    def test_not_delivered_then_unreturned_then_rest_by_delivery_date(self):
        self.client.force_login(get_user_model().objects.create_user('rma-sort'))
        part = Part.objects.create(category='disk', part_number='RMA-SORT', part_type='disk')
        for name, delayed, status, day in (('ret-old', 'normal', 'returned', 1), ('nodeliv-a', 'not_delivered', 'not_returned', None),
                                           ('unret-old', 'normal', 'not_returned', 3), ('ret-new', 'delayed', 'returned', 9),
                                           ('unret-new', 'normal', 'not_returned', 8), ('noreq', 'normal', 'not_required', 5),
                                           ('nodeliv-b', 'not_delivered', 'not_returned', None)):
            RMA.objects.create(part=part, rma_number=name, is_delayed=delayed, return_status=status,
                               delivery_date=date(2026, 11, day) if day else None)
        page = self.client.get(reverse('rma_list')).context['page_obj']
        self.assertEqual([r.rma_number for r in page], ['nodeliv-b', 'nodeliv-a', 'unret-new', 'unret-old', 'ret-new', 'noreq', 'ret-old'])
        self.assertEqual([r.rma_number for r in page if getattr(r, 'show_divider', False)], ['unret-old'])

    def test_only_buttons_show_delayed_or_unreturned(self):
        self.client.force_login(get_user_model().objects.create_user('rma-only'))
        part = Part.objects.create(category='disk', part_number='RMA-ONLY', part_type='disk')
        for name, delayed, status in (('late-ret', 'delayed', 'returned'), ('late-open', 'delayed', 'not_returned'),
                                      ('ok-open', 'normal', 'not_returned'), ('ok-ret', 'normal', 'returned')):
            RMA.objects.create(part=part, rma_number=name, is_delayed=delayed, return_status=status)
        names = lambda only: sorted(r.rma_number for r in self.client.get(reverse('rma_list'), {'only': only}).context['page_obj'])
        self.assertEqual(names('delayed'), ['late-open', 'late-ret'])
        self.assertEqual(names('open'), ['late-open', 'ok-open'])
        self.assertEqual(len(names('bogus')), 4)
        page = self.client.get(reverse('rma_list'), {'only': 'open'})
        self.assertContains(page, 'aria-pressed="true">미반납 <b>2</b>')
        self.assertContains(page, '지연배송 <b>2</b>')


class AIQShelfSyncTests(TestCase):
    """Active IQ Shelf·디스크 실제값을 합치고 연동 장비의 Shelf 구성에 덮어쓰는 규칙."""

    def setUp(self):
        from .models import ActiveIQCluster, ActiveIQSystem
        self.customer = Customer.objects.create(name='AIQ Shelf')
        self.ds224 = Product.objects.create(model_name='DS224C', device_type='shelf', max_disk_count=24, unit_height=2)
        self.ns224 = Product.objects.create(model_name='NS224', device_type='shelf', max_disk_count=24, unit_height=2)
        self.x357 = Part.objects.create(part_number='X357A', category='disk', part_type='SSD')
        self.ib = InstallBase.objects.create(customer=self.customer, product=Product.objects.create(model_name='A400', lineup='AFF'),
                                             cluster_name='aiq-cl', serial_number_1='N1', serial_number_2='N2', location='x', service_name='x',
                                             project='x', ontap_version='9', install_date=date(2024, 1, 1), service_level='4HR', active_iq_enabled=True)
        old = InstallBaseShelf.objects.create(install_base=self.ib, product=self.ns224, shelf_id='00')
        ShelfDisk.objects.create(shelf=old, part=self.x357, quantity=10)
        self.srow = ActiveIQSystem.objects.create(cluster=ActiveIQCluster.objects.create(cluster_name='aiq-cl'), serial_number='N1')

    @staticmethod
    def node(serial, drives, shelf_id='0', model='DS224-12', bays=(24, 4), shelf_serial='SHF1'):
        """drives: (시리얼, 모델) 또는 (시리얼, 모델, 슬롯). 슬롯을 안 주면 시리얼 'D7'의 숫자를 슬롯으로 쓴다."""
        return {'serialNumber': serial, 'shelves': [{
            'shelfId': shelf_id, 'serialNumber': shelf_serial, 'isInternal': False, 'hardwareModel': {'name': model},
            'bays': {'totalCount': bays[0], 'emptyCount': bays[1]},
            'drives': {'totalCount': len(drives), 'drives': [
                {'serialNumber': d[0], 'slot': d[2] if len(d) > 2 else int(d[0][1:]), 'hardwareModel': {'name': d[1], 'type': 'SSD'},
                 'capacity': {'physical': {'rawMarketingKiB': 3750000000}}}
                for d in drives]},
        }]}

    def twenty(self):
        """디스크 20장을 두 노드가 10장씩 나눠 보고, 한 장은 양쪽에 겹쳐 나온다."""
        a = [(f'D{i}', 'X357_S164A3T8ATE') for i in range(10)]
        b = [(f'D{i}', 'X356_TPM4V3T8') for i in range(10, 20)] + [('D0', 'X357_S164A3T8ATE')]
        return pair_shelves(self.node('N1', a), self.node('N2', b))

    def sync(self, units):
        from .aiq_shelves import sync_installbase_shelves
        sync_installbase_shelves([(['N1', 'N2'], units)])

    def test_pair_merges_nodes_and_groups_by_model_number(self):
        units = self.twenty()
        self.assertEqual(len(units), 1)
        unit = units[0]
        self.assertEqual((unit['shelf_id'], unit['serial_number'], unit['complete']), ('00', 'SHF1', True))
        self.assertEqual({d['model']: d['count'] for d in unit['drives']}, {'X357': 10, 'X356': 10})

    def test_overwrites_manual_shelf_and_creates_missing_part(self):
        self.sync(self.twenty())
        shelf = self.ib.shelves.get()
        self.assertEqual((shelf.shelf_id, shelf.product, shelf.serial_number), ('00', self.ds224, 'SHF1'))
        disks = {d.part.part_number: d.quantity for d in shelf.disks.all()}
        self.assertEqual(disks, {'X357A': 10, 'X356': 10})
        self.assertEqual(Part.objects.get(part_number='X356').category, 'disk')

    def test_keeps_manual_config_when_aiq_has_nothing_or_unknown_model(self):
        self.sync([])
        self.sync(pair_shelves(self.node('N1', [(f'D{i}', 'X357_A') for i in range(20)], model='FS4483PSM3E'), None))
        conflict = pair_shelves(self.node('N1', [('D1', 'X357_A')]), self.node('N2', [('D2', 'X357_A')], shelf_serial='OTHER'))
        self.sync(conflict)  # 같은 ID에 다른 Shelf가 보이면 그 Shelf는 건너뛴다
        shelf = self.ib.shelves.get()
        self.assertEqual((shelf.product, shelf.serial_number, shelf.disks.get().quantity), (self.ns224, '', 10))

    def test_empty_shelf_sharing_id_is_ignored(self):
        node = self.node('N1', [(f'D{i}', 'X357_A') for i in range(20)])
        node['shelves'].append({**self.node('N1', [], shelf_serial='OLD')['shelves'][0]})  # 같은 ID 00, 디스크 0장
        units = pair_shelves(node, node)
        self.assertEqual([(u['serial_number'], u['complete']) for u in units], [('SHF1', True)])

    def test_shelf_seen_by_only_one_node_is_not_ours(self):
        a = self.node('N1', [(f'D{i}', 'X357_A') for i in range(20)])
        a['shelves'] += self.node('N1', [('D0', 'X371_A', 0)], shelf_id='20', shelf_serial='ONLY1')['shelves']
        b = self.node('N2', [(f'D{i}', 'X357_A') for i in range(20)])
        self.assertEqual([u['shelf_id'] for u in pair_shelves(a, b)], ['00'])
        self.assertEqual([u['shelf_id'] for u in pair_shelves(a, {'serialNumber': 'N2', 'shelves': []})], ['00', '20'])  # 한쪽 목록이 비면 판단 안 함

    def test_shelf_without_owned_drives_is_not_ours(self):
        self.assertEqual(pair_shelves(self.node('N1', [], bays=(None, None)), None), [])  # 디스크 없는 Shelf는 값이 없다
        a = self.node('N1', [(f'D{i}', 'X318_A') for i in range(12)], shelf_id='40', model='DS212-12', shelf_serial='OTHER')
        for drive in a['shelves'][0]['drives']['drives']:
            drive['mode'] = 'PARTNER'  # node01에만 짝 노드 소유로 보이고 node02에는 없는 Shelf
        twenty = self.node('N1', [(f'D{i}', 'X357_A') for i in range(20)])
        a['shelves'] += twenty['shelves']
        units = pair_shelves(a, {'serialNumber': 'N2', 'shelves': []})
        self.assertEqual([u['shelf_id'] for u in units], ['00'])
        self.sync(units)
        self.assertEqual(list(self.ib.shelves.values_list('shelf_id', flat=True)), ['00'])

    def test_replaced_disk_left_in_same_slot_is_counted_once(self):
        drives = [(f'D{i}', 'X357_A') for i in range(20)] + [('OLD3', 'X357_A', 3), ('OLD7', 'X357_A', 7)]
        units = pair_shelves(self.node('N1', drives), None)
        self.assertEqual(sum(d['count'] for d in units[0]['drives']), 20)
        self.sync(units)
        self.assertEqual(self.ib.shelves.get().disks.get().quantity, 20)

    def test_shelf_missing_in_aiq_is_kept(self):
        InstallBaseShelf.objects.create(install_base=self.ib, product=self.ds224, shelf_id='05')
        self.sync(self.twenty())
        self.assertEqual(sorted(self.ib.shelves.values_list('shelf_id', flat=True)), ['00', '05'])

    def test_shelf_00_is_internal_disk_on_controller_with_bays(self):
        from .models import InternalDisk
        self.ib.product.max_disk_count = 24
        self.ib.product.save()
        self.ib.shelves.all().delete()
        InternalDisk.objects.create(install_base=self.ib, part=self.x357, quantity=5)
        flagged = self.node('N1', [(f'D{i}', 'X357_A') for i in range(20)], shelf_id='9')
        flagged['shelves'][0]['isInternal'] = True  # 내장 표시가 있으면 Shelf ID와 상관없이 00
        units = pair_shelves(flagged, None)
        self.assertEqual(units[0]['shelf_id'], '00')
        self.sync(units)
        self.assertFalse(self.ib.shelves.exists())
        self.assertEqual([(d.part, d.quantity) for d in self.ib.internal_disks.all()], [(self.x357, 20)])

    def test_detail_shelf_summary_counts_from_shelf_details(self):
        from types import SimpleNamespace as NS
        from .views import aiq_shelf_summary
        summary = [NS(shelf_type='DS224_12', shelf_module_name='IOM12', firmware_version='0300', shelf_count=4)]
        details = [NS(shelf_id=i, model=m) for i, m in (('00', 'DS2246'), ('01', 'DS2246'), ('10', 'DS224-12'), ('11', 'DS224-12'))]
        self.assertEqual(aiq_shelf_summary(summary, details), [['DS224-12', 2, 'IOM12 · 0300'], ['DS2246', 2, '']])
        self.assertEqual(aiq_shelf_summary(summary, details, internal_bays=True), [['DS224-12', 2, 'IOM12 · 0300'], ['DS2246', 1, '']])
        self.assertEqual(aiq_shelf_summary(summary), [['DS224_12', 4, 'IOM12 · 0300']])  # 상세가 없으면 요약 수량

    def test_dashboard_contract_card_counts_back_contract_like_report(self):
        from datetime import timedelta
        from django.utils import timezone
        today = timezone.localdate()
        InstallBase.objects.filter(pk=self.ib.pk).update(maintenance_end=today + timedelta(days=300), contract_end_date=today + timedelta(days=20))
        self.client.force_login(get_user_model().objects.create_user('aiq-dash'))
        page = self.client.get(reverse('dashboard'))
        self.assertEqual(page.context['operations_health']['maintenance_due'], 1)
        self.assertEqual(page.context['maintenance_due_last'], today + timedelta(days=20))

    def test_internal_only_pair_uses_drive_summary(self):
        from .aiq_shelves import summary_internal_units
        a = {'serialNumber': 'N1', 'shelves': [], 'drivesSummary': [{'driveModel': 'X4028WCOFB15TNTE', 'driveType': 'NVMe SSD', 'count': 12}]}
        b = {'serialNumber': 'N2', 'shelves': [], 'drivesSummary': [{'driveModel': 'X4028WCOFB15TNTE', 'driveType': 'NVMe SSD', 'count': 12}]}
        self.assertEqual(summary_internal_units(a, b, ['N1', 'N2']), [])  # 내장 슬롯 없는 컨트롤러는 어느 Shelf인지 몰라 만들지 않는다
        self.ib.product.max_disk_count = 24
        self.ib.product.save()
        units = summary_internal_units(a, b, ['N1', 'N2'])
        self.assertEqual([(u['shelf_id'], u['drives'][0]['model'], u['drives'][0]['count']) for u in units], [('00', 'X4028', 24)])
        self.sync(units)
        self.assertEqual([(d.part.part_number, d.quantity) for d in self.ib.internal_disks.all()], [('X4028', 24)])

    @staticmethod
    def raid_node(serial, paths, model='X342_TA15E1T2A10'):
        return {'serialNumber': serial, 'storageAggregates': {'aggregates': [{'raidGroups': [{'devices': {
            'totalCount': len(paths), 'devices': [{'primaryPath': p, 'hardwareModel': {'name': model, 'type': 'SAS'}} for p in paths]}}]}]}}

    def test_no_shelf_info_uses_raid_slots_and_fills_spares_into_empty_slots(self):
        from .aiq_shelves import raid_units
        summary = {'drivesSummary': [{'driveModel': 'X342_TA15E1T2A10', 'driveType': 'SAS', 'count': 12}]}
        a = {'serialNumber': 'N1', **summary}
        b = {'serialNumber': 'N2', **summary}  # 두 노드 합 24장 = RAID 22장 + 스페어 2장
        raid = [self.raid_node('N1', [f'0a.00.{i}' for i in range(11)]),
                self.raid_node('N2', [f'0b.00.{i}' for i in range(11, 22)] + ['0b.00.3P2'])]  # 파티션은 같은 디스크
        units = raid_units(a, b, raid, self.ib)  # 우리 Shelf 00은 NS224(24슬롯)
        self.assertEqual([(u['shelf_id'], u['complete'], u['drives'][0]['model'], u['drives'][0]['count']) for u in units], [('00', True, 'X342', 24)])
        self.sync(units)
        shelf = self.ib.shelves.get()
        self.assertEqual((shelf.product, shelf.disks.get().part.part_number, shelf.disks.get().quantity), (self.ns224, 'X342', 24))  # 모델은 우리 값

    def test_spares_with_unknown_place_keep_disks(self):
        from .aiq_shelves import raid_units
        InstallBaseShelf.objects.create(install_base=self.ib, product=self.ds224, shelf_id='01')
        a = {'serialNumber': 'N1', 'drivesSummary': [{'driveModel': 'X342_A', 'count': 40}]}
        raid = [self.raid_node('N1', [f'0a.00.{i}' for i in range(20)] + [f'0a.01.{i}' for i in range(18)])]  # 스페어 2장, 빈 슬롯 4+6
        units = raid_units(a, None, raid, self.ib)
        self.assertEqual([u['complete'] for u in units], [False, False])
        self.sync(units)
        self.assertEqual(self.ib.shelves.get(shelf_id='00').disks.get().quantity, 10)

    def test_other_ha_pair_is_not_applied(self):
        from .aiq_shelves import sync_installbase_shelves
        sync_installbase_shelves([(['N1', 'N9'], self.twenty())])  # 노드 하나만 겹치는 다른 쌍
        self.assertEqual(self.ib.shelves.get().product, self.ns224)

    def test_disabled_device_is_not_overwritten(self):
        InstallBase.objects.filter(pk=self.ib.pk).update(active_iq_enabled=False)
        self.sync(self.twenty())
        self.assertEqual(self.ib.shelves.get().product, self.ns224)

    def test_detail_page_shows_aiq_values_and_difference(self):
        from .aiq_shelves import detail_rows
        for row in detail_rows(self.srow, self.twenty()):
            row.save()
        self.client.force_login(get_user_model().objects.create_user('aiq-shelf-viewer'))
        page = self.client.get(reverse('installbase_detail', args=[self.ib.pk]))
        self.assertContains(page, 'Active IQ 실제값')
        self.assertContains(page, 'X357 · SSD · 3.84TB × 10')
        self.assertContains(page, '모델 · 디스크 다름')

    def test_incomplete_raid_values_compare_ha_totals_including_spares(self):
        from .aiq_shelves import compare_with_installbase, disk_mismatch_reasons
        from .models import ActiveIQDrive, ActiveIQShelfDetail
        # Shelf 정보 없이 RAID 위치로만 계산한 값: 스페어 1장이 빠져 9장. 디스크 요약(스페어 포함)은 10장.
        ActiveIQShelfDetail.objects.create(system=self.srow, shelf_id='00', complete=False, drives=[{'model': 'X357', 'type': 'SSD', 'capacity_kib': None, 'count': 9}])
        summary = ActiveIQDrive.objects.create(system=self.srow, drive_model='X357_S164A3T8ATE', drive_type='SSD', count='10')
        self.assertEqual(disk_mismatch_reasons(), {})
        ib = InstallBase.objects.prefetch_related('shelves__disks__part').get(pk=self.ib.pk)
        compare_with_installbase(ib)
        self.assertEqual(ib.shelves.all()[0].aiq_diff, '')
        summary.count = '12'; summary.save()  # HA 합계가 다르면 불완전한 값이어도 다름
        self.assertEqual(disk_mismatch_reasons(), {self.ib.pk: ['Shelf 00']})
        summary.count = '10'; summary.save()
        ActiveIQShelfDetail.objects.filter(shelf_id='00').update(drives=[{'model': 'X357', 'type': 'SSD', 'capacity_kib': None, 'count': 11}])
        self.assertEqual(disk_mismatch_reasons(), {self.ib.pk: ['Shelf 00']})  # RAID에서 본 장수보다 우리가 적으면 다름

    def test_storage_list_search_finds_disk_part_by_full_model_and_keeps_whole_cluster(self):
        InstallBase.objects.create(customer=self.customer, product=self.ib.product, cluster_name='aiq-cl', serial_number_1='N3', serial_number_2='N4',
                                   location='x', service_name='x', project='x', ontap_version='9', install_date=date(2024, 1, 1), service_level='4HR')
        self.client.force_login(get_user_model().objects.create_user('aiq-search-viewer'))
        for q in ('X357_S164A3T8ATE', 'x357a'):
            rows = list(self.client.get(reverse('installbase_list'), {'q': q}).context['installbases'])
            self.assertEqual([(row.cluster_name, row.cluster_node_count) for row in rows], [('aiq-cl', 4)])
        self.assertEqual(list(self.client.get(reverse('installbase_list'), {'q': 'X999'}).context['installbases']), [])

    def test_storage_list_flags_disk_mismatch_like_detail_page(self):
        from .aiq_shelves import detail_rows, disk_mismatch_reasons
        self.assertEqual(disk_mismatch_reasons(), {})  # Active IQ 값이 없으면 비교하지 않는다
        for row in detail_rows(self.srow, self.twenty()):
            row.save()
        self.assertEqual(disk_mismatch_reasons(), {self.ib.pk: ['Shelf 00']})
        self.client.force_login(get_user_model().objects.create_user('aiq-list-viewer'))
        page = self.client.get(reverse('installbase_list'), {'gap': 'diskdiff'})
        self.assertContains(page, '디스크 구성 다름 <b>1</b>')
        self.assertContains(page, '디스크 구성이 Active IQ와 다름')
        self.assertEqual([item.pk for item in page.context['installbases']], [self.ib.pk])


class AFXSharedShelfTests(TestCase):
    """AFX는 Shelf·디스크를 클러스터 전체가 함께 쓰고, Active IQ는 Shelf를 입력하지 않은 HA 쌍의 노드로 보고할 수 있다."""

    def setUp(self):
        from .models import ActiveIQCluster, ActiveIQDrive, ActiveIQShelfDetail, ActiveIQSystem
        customer = Customer.objects.create(name='AFX 공유')
        afx = Product.objects.create(model_name='AFX 2K', lineup='AFX', max_disk_count=0)
        nx224 = Product.objects.create(model_name='NX224', device_type='shelf', max_disk_count=24, unit_height=2)
        disk = Part.objects.create(part_number='X4038A', category='disk', part_type='NVMe')

        def pair(s1, s2):
            return InstallBase.objects.create(customer=customer, product=afx, cluster_name='afx-cl', serial_number_1=s1, serial_number_2=s2,
                                              location='x', service_name='x', project='x', ontap_version='9', install_date=date(2024, 1, 1),
                                              service_level='4HR', active_iq_enabled=True)
        self.owner, self.other = pair('A1', 'A2'), pair('B1', 'B2')
        for shelf_id in ('00', '01'):
            ShelfDisk.objects.create(shelf=InstallBaseShelf.objects.create(install_base=self.owner, product=nx224, shelf_id=shelf_id), part=disk, quantity=24)
        cluster = ActiveIQCluster.objects.create(cluster_name='afx-cl')
        systems = {s: ActiveIQSystem.objects.create(cluster=cluster, serial_number=s, host_name=f'n-{s}', partner_serial=p)
                   for s, p in (('A1', 'A2'), ('A2', 'A1'), ('B1', 'B2'), ('B2', 'B1'))}
        for shelf_id in ('00', '01'):  # Shelf는 Shelf를 입력하지 않은 B 쌍의 노드로만 보고된다
            ActiveIQShelfDetail.objects.create(system=systems['B1'], shelf_id=shelf_id, model='NX224NSM140', drives=[
                {'name': 'X4038S174330TNVF', 'model': 'X4038', 'type': 'NVMe SSD', 'fw': 'NA71', 'capacity_kib': 29980468750, 'count': 24}])
        # 노드마다 클러스터 디스크를 일부 또는 전부 보고해 더하면 겹친다
        ActiveIQDrive.objects.create(system=systems['B1'], drive_model='X4038S174330TNVF', drive_type='SSD-CAP', count='48', firmware_version='NA71')
        ActiveIQDrive.objects.create(system=systems['A1'], drive_model='X4038S174330TNVF', drive_type='SSD-CAP', count='24', firmware_version='NA71')

    def test_shelves_compare_cluster_wide_on_owner_only(self):
        from .aiq_shelves import compare_with_installbase, disk_mismatch_reasons
        owner = InstallBase.objects.prefetch_related('shelves__disks__part').get(pk=self.owner.pk)
        self.assertEqual(compare_with_installbase(owner), [])  # 우리 구성에 없는 Shelf 없음
        self.assertEqual([(s.shelf_id, s.aiq is not None, s.aiq_diff) for s in owner.shelves.all()], [('00', True, ''), ('01', True, '')])
        self.assertIsNone(compare_with_installbase(InstallBase.objects.get(pk=self.other.pk)))  # 다른 HA 쌍에는 비교를 다시 띄우지 않는다
        self.assertEqual(disk_mismatch_reasons(), {})

    def test_detail_page_shows_cluster_disk_total_on_every_ha(self):
        self.client.force_login(get_user_model().objects.create_user('afx-viewer'))
        page = self.client.get(reverse('installbase_detail', args=[self.other.pk]))
        self.assertNotContains(page, '우리 구성에 없는 Shelf')
        aiq = page.context['aiq_data']
        self.assertEqual(aiq['disks'], 48)
        for pk in (self.owner.pk, self.other.pk):
            self.assertEqual(aiq['sets'][pk]['disks'], 48)
            self.assertEqual([(d['model'], d['count']) for d in aiq['sets'][pk]['drives']], [('X4038S174330TNVF', 48)])
            self.assertEqual(aiq['sets'][pk]['shelves'], [['NX224NSM140', 2, '']])

    def test_afx_2k_port_groups_follow_port_roles(self):
        import json as _json
        from .models import ActiveIQNetworkPort, ActiveIQSystem
        node = ActiveIQSystem.objects.get(serial_number='B1')
        for port, role, link in (('e1a', '', 'UP'), ('e1b', '', 'UP'), ('e2a', 'cluster', 'UP'), ('e10a', '', 'UP'),
                                 ('e10b', '', 'DOWN'), ('e8a', '', 'DOWN'), ('e8b', '', 'UP')):
            ActiveIQNetworkPort.objects.create(system=node, port=port, port_type='PHYSICAL', role=role, link=link)
        self.client.force_login(get_user_model().objects.create_user('afx-port-viewer'))
        html = self.client.get(reverse('installbase_detail', args=[self.other.pk])).content.decode()
        aiq = _json.loads(re.search(r'<script id="ibAiq" type="application/json">(.*?)</script>', html, re.S).group(1))
        kinds = {p['name']: p['kind'] for p in aiq['sets'][str(self.other.pk)]['ports']['B1']}
        self.assertEqual(kinds, {'e1a': 'HA Network', 'e1b': 'HA Network', 'e2a': 'Cluster Network', 'e10a': 'NVMe Storage',
                                 'e10b': '미사용', 'e8a': '미사용', 'e8b': 'NVMe Storage'})
        self.assertIn("'HA Network'", html)  # 화면의 묶음 순서·색에도 들어가야 보인다
        self.assertIn('let spread = true;', html)  # 멀티노드 클러스터도 지금 HA 카드를 펼친 채 연다


class HADriveRowsTests(TestCase):
    """drivesSummary가 빼먹는 미할당 디스크(PRESENT)를 Shelf 드라이브 목록으로 채운다."""

    def setUp(self):
        from .models import ActiveIQCluster, ActiveIQDrive, ActiveIQShelfDetail, ActiveIQSystem
        cluster = ActiveIQCluster.objects.create(cluster_name='drv-cl')
        self.node = ActiveIQSystem.objects.create(cluster=cluster, serial_number='D1')
        ActiveIQDrive.objects.create(system=self.node, drive_model='X4025S17533T8NTE', drive_type='SSD-NVM', count='18', firmware_version='NA50')
        self.detail = ActiveIQShelfDetail.objects.create(system=self.node, shelf_id='00', model='NS224NSM16E', bays_total=24, bays_empty=0, drives=[
            {'model': 'X4011', 'type': 'NVMe SSD', 'capacity_kib': 3750000000, 'count': 6},
            {'model': 'X4025', 'type': 'NVMe SSD', 'capacity_kib': 3750000000, 'count': 18}])

    def rows(self):
        from .aiq_shelves import ha_drive_rows
        return sorted((r['drive_model'], r['drive_type'], r['firmware_version'], r['count']) for r in ha_drive_rows([self.node]))

    def test_unassigned_disks_from_shelf_listing_are_counted(self):
        self.assertEqual(self.rows(), [('X4011', 'NVMe SSD', '', 6), ('X4025S17533T8NTE', 'SSD-NVM', 'NA50', 18)])

    def test_incomplete_shelf_listing_falls_back_to_summary(self):
        self.detail.complete = False
        self.detail.save()
        self.assertEqual(self.rows(), [('X4025S17533T8NTE', 'SSD-NVM', 'NA50', 18)])

    def test_shelf_listing_with_fewer_disks_does_not_replace_summary(self):
        self.detail.drives = [{'model': 'X4025', 'type': 'NVMe SSD', 'count': 12}]
        self.detail.save()
        self.assertEqual(self.rows(), [('X4025S17533T8NTE', 'SSD-NVM', 'NA50', 18)])

    def test_shelf_listing_shows_full_model_and_firmware(self):
        self.detail.drives = [
            {'model': 'X4011', 'type': 'NVMe SSD', 'name': 'X4011S17333T8NTE', 'fw': 'NA56', 'count': 6},
            {'model': 'X4025', 'type': 'NVMe SSD', 'name': 'X4025S17533T8NTE', 'fw': 'NA50', 'count': 18}]
        self.detail.save()
        self.assertEqual(self.rows(), [('X4011S17333T8NTE', 'NVMe SSD', 'NA56', 6), ('X4025S17533T8NTE', 'NVMe SSD', 'NA50', 18)])


class ManagedUserOTPResetTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_user('otp-admin', is_staff=True)
        self.target = User.objects.create_user('otp-target')
        TOTPDevice.objects.create(user=self.target, name='phone', confirmed=True)
        StaticDevice.objects.create(user=self.target, name='backup')

    def reset(self):
        return self.client.post(reverse('managed_user_edit', args=[self.target.pk]), {'action': 'otp_reset'})

    def test_admin_resets_only_target_devices(self):
        self.client.force_login(self.admin)
        page = self.client.get(reverse('managed_user_edit', args=[self.target.pk]))
        self.assertContains(page, 'value="otp_reset"')
        self.assertEqual(self.reset().status_code, 302)
        self.assertFalse(TOTPDevice.objects.filter(user=self.target).exists())
        self.assertFalse(StaticDevice.objects.filter(user=self.target).exists())
        self.assertTrue(StaticDevice.objects.filter(user=self.admin).exists())
        page = self.client.get(reverse('managed_user_edit', args=[self.target.pk]))
        self.assertNotContains(page, 'value="otp_reset"')

    def test_non_admin_cannot_reset(self):
        self.client.force_login(get_user_model().objects.create_user('otp-plain'))
        self.reset()
        self.assertTrue(TOTPDevice.objects.filter(user=self.target).exists())


class DeletedPurgeTests(TestCase):
    def setUp(self):
        from django.utils import timezone
        from .models import Customer, Issue, Product
        self.now = timezone.now()
        self.admin = get_user_model().objects.create_user('purge-admin', is_staff=True)
        part = Part.objects.create(category='disk', part_number='PURGE', part_type='disk')
        self.rma = RMA.objects.create(part=part, rma_number='purge-1', deleted_at=self.now)
        self.live_rma = RMA.objects.create(part=part, rma_number='purge-live')
        ib = InstallBase.objects.create(customer=Customer.objects.create(name='Purge'), product=Product.objects.create(model_name='PG-1', lineup='AFF'),
                                        cluster_name='pg-cl', serial_number_1='PG-1', location='x', service_name='x', project='x',
                                        ontap_version='9', install_date=self.now.date(), service_level='4HR', deleted_at=self.now)
        self.ib = ib
        Issue.objects.create(target_cluster=ib, title='linked', issue_date=self.now.date())

    def purge(self, kind, pk):
        return self.client.post(reverse('deleted_purge', args=[kind, pk]))

    def test_admin_purges_deleted_rma_only(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.purge('rma', self.rma.pk).status_code, 302)
        self.assertFalse(RMA.objects.filter(pk=self.rma.pk).exists())
        self.assertEqual(self.purge('rma', self.live_rma.pk).status_code, 404)
        self.assertEqual(self.purge('nope', self.live_rma.pk).status_code, 404)

    def test_non_admin_cannot_purge(self):
        self.client.force_login(get_user_model().objects.create_user('purge-user'))
        self.assertEqual(self.purge('rma', self.rma.pk).status_code, 403)
        self.assertTrue(RMA.objects.filter(pk=self.rma.pk).exists())

    def test_device_with_issue_is_kept(self):
        self.client.force_login(self.admin)
        self.purge('installbase', self.ib.pk)
        self.assertTrue(InstallBase.objects.filter(pk=self.ib.pk).exists())


class ContractBulkMaintenanceTests(TestCase):
    def setUp(self):
        from django.utils import timezone
        from .models import Customer, Product
        now = timezone.now()
        kw = dict(customer=Customer.objects.create(name='Bulk'), product=Product.objects.create(model_name='BK-1', lineup='AFF'),
                  location='x', service_name='x', project='x', ontap_version='9', install_date=now.date(), service_level='4HR',
                  maintenance_end=date(2020, 1, 1))
        self.a = InstallBase.objects.create(cluster_name='bk-a', serial_number_1='BK-A', **kw)
        self.b = InstallBase.objects.create(cluster_name='bk-b', serial_number_1='BK-B', **kw)
        self.gone = InstallBase.objects.create(cluster_name='bk-gone', serial_number_1='BK-G', deleted_at=now, **kw)
        self.client.force_login(get_user_model().objects.create_user('bulk-user'))

    def post(self, **data):
        return self.client.post(reverse('contract_bulk_maintenance'), data)

    def test_updates_only_picked_active_devices(self):
        r = self.post(ids=[self.a.pk, self.gone.pk], maintenance_start='2026-01-01', maintenance_end='2026-12-31', d='expired', q='bk')
        self.assertEqual(r['Location'], reverse('contract_expiry') + '?d=expired&q=bk')
        for ib, end in ((self.a, date(2026, 12, 31)), (self.b, date(2020, 1, 1)), (self.gone, date(2020, 1, 1))):
            ib.refresh_from_db()
            self.assertEqual(ib.maintenance_end, end)
        self.assertEqual(self.a.maintenance_start, date(2026, 1, 1))

    def test_rejects_bad_period(self):
        self.post(ids=[self.a.pk], maintenance_start='2026-12-31', maintenance_end='2026-01-01')
        self.post(ids=[self.a.pk], maintenance_start='nope', maintenance_end='2026-01-01')
        self.a.refresh_from_db()
        self.assertEqual(self.a.maintenance_end, date(2020, 1, 1))

    def test_page_lists_checkboxes(self):
        html = self.client.get(reverse('contract_expiry') + '?d=expired').content.decode()
        self.assertIn(f'name="ids" value="{self.a.pk}"', html)
        self.assertNotIn(f'value="{self.gone.pk}"', html)


class ActiveIQHealthTests(TestCase):
    def setUp(self):
        from datetime import timedelta
        from django.contrib.auth import get_user_model
        from django.utils import timezone
        from .models import ActiveIQCluster, ActiveIQSystem, Customer, Product
        self.now = timezone.now()
        customer = Customer.objects.create(name='Health customer')
        product = Product.objects.create(model_name='HL-1', lineup='AFF')
        self.ib = InstallBase.objects.create(customer=customer, product=product, cluster_name='hl-cl', serial_number_1='HL-1', serial_number_2='HL-2',
                                             location='x', service_name='x', project='x', ontap_version='9', install_date=self.now.date(),
                                             service_level='4HR', active_iq_enabled=True)
        cluster = ActiveIQCluster.objects.create(cluster_name='hl-cl')
        self.sys_ok = ActiveIQSystem.objects.create(cluster=cluster, host_name='n1', serial_number='HL-1')
        self.sys_old = ActiveIQSystem.objects.create(cluster=cluster, host_name='n2', serial_number='HL-2')
        self.user = get_user_model().objects.create_user('hl-user', password='pw')
        self.timedelta = timedelta

    def payload(self, days, status='ON', risks=()):
        return {'latestAsup': {'generatedDate': (self.now - self.timedelta(days=days)).isoformat(), 'receivedDate': None},
                'autoSupportConfig': {'autoSupportStatus': status},
                'risks': {'risks': [{'riskId': rid, 'severity': sev, 'shortName': f'risk {rid}', 'impactArea': 'SECURITY',
                                     'correctiveAction': {'url': 'https://example.com', 'displayName': 'fix'}} for rid, sev in risks]}}

    def test_apply_health_and_grades(self):
        from .health_views import asup_state, cluster_health
        from .views import _active_iq_apply_health
        _active_iq_apply_health(self.sys_ok, self.payload(2, risks=[('1', 'CRITICAL'), ('2', 'LOW')]))
        _active_iq_apply_health(self.sys_old, self.payload(20, risks=[('1', 'CRITICAL')]))
        self.sys_ok.refresh_from_db(); self.sys_old.refresh_from_db()
        self.assertEqual(asup_state(self.sys_ok, self.now)[0], 'ok')
        self.assertEqual(asup_state(self.sys_old, self.now)[:2], ('bad', 20))
        # Active IQ 상태가 늦게 바뀌어 OFF·RSS로 남아도 최근에 받았으면 정상, 전송 안 함(DECLINE)은 끊김
        self.sys_ok.asup_status = 'OFF'
        self.assertEqual(asup_state(self.sys_ok, self.now)[0], 'ok')
        self.sys_ok.asup_status = 'DECLINE'
        self.assertEqual(asup_state(self.sys_ok, self.now)[0], 'bad')
        self.sys_old.asup_status = 'OFF'
        self.assertEqual(asup_state(self.sys_old, self.now)[0], 'bad')
        health = cluster_health(None, [self.sys_ok, self.sys_old], self.now)
        self.assertEqual(health['counts']['CRITICAL'], 1)  # 두 노드의 같은 위험은 한 건
        self.assertEqual(len(health['risks'][0]['nodes']), 2)
        self.assertEqual(health['grade'], 'bad')
        # 위험 필드가 없는 응답(기존 쿼리로 되돌아간 경우)은 기존 값을 지우지 않는다
        _active_iq_apply_health(self.sys_old, {'hostName': 'n2'})
        self.assertEqual(self.sys_old.risks.count(), 1)

    def test_page_and_badge(self):
        from .views import _active_iq_apply_health
        _active_iq_apply_health(self.sys_ok, self.payload(1, status='RSS'))  # 방금 받았지만 Active IQ 상태가 아직 안 바뀜
        _active_iq_apply_health(self.sys_old, self.payload(30, risks=[('9', 'HIGH')]))
        self.client.force_login(self.user)
        response = self.client.get(reverse('aiq_health'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'hl-cl')
        self.assertContains(response, '30일째 미수신')
        self.assertEqual(response.context['summary']['bad'], 1)
        self.assertEqual(response.context['nav_aiq_alert'], 1)
        self.assertEqual(len(self.client.get(reverse('aiq_health'), {'tab': 'risk'}).context['rows']), 1)
        self.assertContains(self.client.get(reverse('installbase_detail', args=[self.ib.pk])), 'AutoSupport · 위험 1')
        dashboard = self.client.get(reverse('dashboard'))
        self.assertEqual([(r['cluster__cluster_name'], r['days']) for r in dashboard.context['asup_broken']], [('hl-cl', 30)])
        self.assertContains(dashboard, 'AutoSupport 끊김')


class ActiveIQSwitchSyncTests(TestCase):
    """Active IQ 스위치 보고값으로 등록 스위치의 빈 칸만 채우고, 다른 값은 불일치로 알린다."""

    def setUp(self):
        from django.utils import timezone
        from .models import Customer, Product
        customer = Customer.objects.create(name='AIQ switch customer')
        product = Product.objects.create(model_name='SW-1', lineup='AFF')
        model = SwitchModel.objects.create(model_name='Nexus 9336C-FX2 test')
        self.switch = ClusterSwitch.objects.create(
            switch_type='cluster', customer=customer, switch_name_1='sw_01', switch_name_2='sw_02',
            serial_number_2='FDO-OLD', ip_address_2='10.0.0.99', switch_model_1=model, switch_model_2=model)
        self.ib = InstallBase.objects.create(
            customer=customer, product=product, cluster_name='aiq-sw', serial_number_1='N1', serial_number_2='N2',
            location='x', service_name='x', project='x', ontap_version='9', install_date=timezone.now().date(),
            service_level='4HR', is_switch_connected=True, cluster_switch=self.switch)

    def payload(self):
        version = {'fwVersion': 'NX-OS 10.4(5)', 'rcfVersion': 'RCF NX9336C-FX2 v1.13 2-CLUSTER'}
        return [{'id': 'c1', 'name': 'aiq-sw', 'switches': [
            {'deviceName': 'sw_01(FDO-AAA)', 'switchSerialNumber': 'FDO-AAA', 'model': 'N9K', 'role': 'cluster', 'ipAddress': '10.0.0.1', 'versionInfo': version},
            {'deviceName': 'sw_02(FDO-BBB)', 'switchSerialNumber': 'FDO-BBB', 'model': 'N9K', 'role': 'cluster', 'ipAddress': '10.0.0.2', 'versionInfo': version},
        ], 'systems': [{'hostName': 'n1', 'serialNumber': 'N1', 'osVersion': '9.16.1P7', 'recommendedOSVersion': '9.19.1P4',
                        'lastRebootTime': '2026-03-05T15:49:01Z', 'latestAsup': {}, 'risks': {'risks': []}}]}]

    def test_fills_blanks_only_and_reports_mismatch(self):
        from .views import _active_iq_persist, _aiq_split_switch_name, aiq_switch_mismatches, aiq_node_status
        from .models import ActiveIQSystem
        self.assertEqual(_aiq_split_switch_name('krgsn_SW_01(FDO292114GA)'), ('krgsn_SW_01', 'FDO292114GA'))
        ok, _ = _active_iq_persist('aiq-sw', self.payload(), install_base=self.ib)
        self.assertTrue(ok)
        self.switch.refresh_from_db()
        # 비어 있던 #1과 RCF는 채우고, #2에 적혀 있던 시리얼·IP는 그대로 둔다
        self.assertEqual((self.switch.serial_number_1, self.switch.ip_address_1), ('FDO-AAA', '10.0.0.1'))
        self.assertEqual(self.switch.rcf_file_name, 'RCF NX9336C-FX2 v1.13 2-CLUSTER')
        self.assertEqual((self.switch.serial_number_2, self.switch.ip_address_2), ('FDO-OLD', '10.0.0.99'))
        messages = [i['message'] for i in aiq_switch_mismatches(self.switch)]
        self.assertIn('Switch #2 시리얼: 등록 FDO-OLD / Active IQ FDO-BBB', messages)
        self.assertIn('Switch #2 관리 IP: 등록 10.0.0.99 / Active IQ 10.0.0.2', messages)
        self.assertEqual(len(messages), 2)
        # 가려진 IP와 'No RCF version found.'는 저장·비교하지 않는다
        masked = self.payload()
        masked[0]['switches'][1].update({'ipAddress': 'cii_encrypt/abc=/cii_encrypt', 'versionInfo': {'rcfVersion': 'No RCF version found.'}})
        _active_iq_persist('aiq-sw', masked, install_base=self.ib)
        self.assertEqual([i['message'] for i in aiq_switch_mismatches(self.switch)], ['Switch #2 시리얼: 등록 FDO-OLD / Active IQ FDO-BBB'])
        status = aiq_node_status(ActiveIQSystem.objects.get(serial_number='N1'))
        self.assertEqual((status['recommended'], status['behind']), ('9.19.1P4', True))
        self.assertTrue(status['reboot'].startswith('2026.03.0'))  # 서버 시간대에 따라 5일 또는 6일


class ClusterJoinTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username='join-engineer')
        cls.customer = Customer.objects.create(name='Join customer')
        cls.other_customer = Customer.objects.create(name='Other customer')
        cls.idc = IDCLocation.objects.create(customer=cls.customer, name='Join IDC', country='KR')
        cls.afx = Product.objects.create(device_type='controller', lineup='AFX', model_name='AFX-JOIN', unit_height=2, controller_node_count=2)
        cls.shelf_model = Product.objects.create(device_type='shelf', model_name='NX-JOIN', unit_height=2, max_disk_count=24)
        cls.disk = Part.objects.create(category='disk', part_number='NVME-JOIN', part_type='7.68TB NVMe')
        cls.first = InstallBase.objects.create(
            customer=cls.customer, product=cls.afx, idc_location=cls.idc, location=cls.idc.name,
            cluster_name='afx-cluster', serial_number_1='AFX-01', serial_number_2='AFX-02', node_name_1='afx-01',
            service_name='AFX', project='AFX project', ontap_version='9.17.1',
            install_date=date(2026, 1, 5), maintenance_start=date(2026, 1, 5), maintenance_end=date(2029, 1, 4), service_level='4HR',
        )
        shelf = InstallBaseShelf.objects.create(install_base=cls.first, product=cls.shelf_model, shelf_id='10')
        ShelfDisk.objects.create(shelf=shelf, part=cls.disk, quantity=24)

    def setUp(self):
        self.client.force_login(self.user)

    def join_data(self, **overrides):
        return {
            'join_cluster': self.first.pk, 'product': self.afx.pk, 'service_name': 'AFX', 'project': 'AFX project',
            'assigned_engineers': [self.user.pk], 'serial_number_1': 'AFX-03', 'serial_number_2': 'AFX-04',
            'node_name_1': 'afx-03', 'node_name_2': 'afx-04', 'node_number_1': 3, 'node_number_2': 4,
            'periodic_inspection': 'none', 'license_type': 'base',
            'install_date': '2026-11-01', 'maintenance_start': '2026-11-01', 'maintenance_end': '2027-10-31', 'service_level': 'Next Business Day',
            'internal_disks_payload': '[]',
            'shelves_payload': json.dumps([{'product_id': self.shelf_model.pk, 'shelf_id': '11', 'disks': [{'part_id': self.disk.pk, 'quantity': 24}]}]),
            # 브라우저에서 바꿔 보내도 클러스터 값으로 저장돼야 한다
            'customer': self.other_customer.pk, 'cluster_name': 'tampered', 'ontap_version': '9.9.1', 'country': 'US',
            **overrides,
        }

    def test_create_page_prefills_cluster_and_hides_afx_shelves(self):
        page = self.client.get(reverse('installbase_create') + f'?join={self.first.pk}')
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['form'].initial['cluster_name'], 'afx-cluster')
        self.assertEqual(page.context['shelf_owner'], self.first)
        self.assertContains(page, 'name="join_cluster"')
        self.assertContains(page, 'Join customer · afx-cluster (AFX-JOIN, HA 1쌍)')

    def test_add_node_button_opens_join_without_mode_choice(self):
        detail = self.client.get(reverse('installbase_detail', args=[self.first.pk]))
        link = reverse('installbase_create') + f'?join={self.first.pk}&amp;lock=1'
        self.assertContains(detail, link)
        page = self.client.get(reverse('installbase_create') + f'?join={self.first.pk}&lock=1')
        self.assertEqual(page.context['form'].initial['cluster_name'], 'afx-cluster')
        self.assertNotContains(page, 'id="joinClusterSelect"')
        self.assertContains(page, 'name="join_lock"')

    def test_join_keeps_cluster_fields_but_own_contract(self):
        response = self.client.post(reverse('installbase_create'), self.join_data())
        self.assertEqual(response.status_code, 302, getattr(response, 'context', None) and response.context['form'].errors)
        added = InstallBase.objects.get(serial_number_1='AFX-03')
        self.assertEqual((added.customer, added.cluster_name, added.ontap_version, added.country, added.idc_location),
                         (self.customer, 'afx-cluster', '9.17.1', 'KR', self.idc))
        self.assertEqual((added.service_level, added.maintenance_end), ('Next Business Day', date(2027, 10, 31)))
        self.assertEqual(added.node_name_2, 'afx-04')
        self.assertFalse(added.shelves.exists())  # AFX Shelf는 첫 HA 쌍에만 남는다
        self.assertEqual(self.first.shelves.count(), 1)

        update_page = self.client.get(reverse('installbase_update', args=[added.pk]))
        self.assertEqual(update_page.context['shelf_owner'], self.first)

    def test_new_cluster_with_existing_name_is_refused(self):
        data = self.join_data(customer=self.customer.pk, cluster_name='afx-cluster', ontap_version='9.17.1', country='KR', idc_location=self.idc.pk, switch_type='switchless')
        del data['join_cluster']
        response = self.client.post(reverse('installbase_create'), data)
        self.assertEqual(response.status_code, 200)
        self.assertIn('cluster_name', response.context['form'].errors)
        self.assertFalse(InstallBase.objects.filter(serial_number_1='AFX-03').exists())

    def test_join_accepts_archived_idc(self):
        IDCLocation.objects.filter(pk=self.idc.pk).update(is_active=False)
        response = self.client.post(reverse('installbase_create'), self.join_data())
        self.assertEqual(response.status_code, 302, getattr(response, 'context', None) and response.context['form'].errors)
        self.assertEqual(InstallBase.objects.get(serial_number_1='AFX-03').idc_location_id, self.idc.pk)

    def test_non_owner_afx_update_keeps_cluster_shelves(self):
        self.client.post(reverse('installbase_create'), self.join_data())
        added = InstallBase.objects.get(serial_number_1='AFX-03')
        data = {**self.join_data(), 'customer': self.customer.pk, 'cluster_name': 'afx-cluster', 'ontap_version': '9.17.1', 'country': 'KR',
                'idc_location': self.idc.pk, 'switch_type': 'switchless'}
        del data['join_cluster']
        response = self.client.post(reverse('installbase_update', args=[added.pk]), data)
        self.assertEqual(response.status_code, 302, getattr(response, 'context', None) and response.context['form'].errors)
        self.assertFalse(added.shelves.exists())
        self.assertEqual(list(self.first.shelves.values_list('shelf_id', flat=True)), ['10'])

    def test_afx_disk_check_counts_the_cluster_once(self):
        from .views import cluster_summary
        self.client.post(reverse('installbase_create'), self.join_data())
        nodes = list(InstallBase.objects.filter(cluster_name='afx-cluster').select_related('product'))
        self.assertEqual(len(nodes), 2)
        checks = {label: (state, detail) for state, label, detail in cluster_summary(nodes)[1]}
        self.assertEqual(checks['디스크 입력'], ('ok', '1 / 1 클러스터'))

    def test_afx_list_and_dashboard_count_disk_once_per_cluster(self):
        from .views import disk_configuration_missing
        self.client.post(reverse('installbase_create'), self.join_data())
        self.assertEqual(InstallBase.objects.filter(cluster_name='afx-cluster').count(), 2)
        self.assertEqual(disk_configuration_missing(InstallBase.objects.filter(cluster_name='afx-cluster')), 0)
        row = next(x for x in self.client.get(reverse('installbase_list')).context['page_obj'] if x.cluster_name == 'afx-cluster')
        self.assertFalse(row.health_missing_disk_configuration)

    def test_deleting_afx_shelf_owner_hands_shelves_to_next_pair(self):
        self.client.post(reverse('installbase_create'), self.join_data())
        added = InstallBase.objects.get(serial_number_1='AFX-03')
        self.client.post(reverse('installbase_delete', args=[self.first.pk]))
        self.assertEqual(list(added.shelves.values_list('shelf_id', flat=True)), ['10'])


class ClusterRenameMoveTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username='move-engineer')
        cls.customer = Customer.objects.create(name='Move customer')
        cls.idc = IDCLocation.objects.create(customer=cls.customer, name='Move IDC', country='KR')
        cls.aff = Product.objects.create(device_type='controller', lineup='AFF', model_name='A-MOVE', unit_height=2)

    def setUp(self):
        self.client.force_login(self.user)

    def pair(self, cluster, n, **extra):
        ib = InstallBase.objects.create(
            customer=self.customer, product=self.aff, idc_location=self.idc, location=self.idc.name,
            cluster_name=cluster, serial_number_1=f'{cluster}-{n}a', serial_number_2=f'{cluster}-{n}b',
            node_name_1=f'{cluster}-{n}a', node_name_2=f'{cluster}-{n}b', node_number_1=n * 2 - 1, node_number_2=n * 2,
            service_name='Move', project='Move', ontap_version=extra.pop('ontap_version', '9.16.1'),
            install_date=date(2026, 1, 1), maintenance_start=date(2026, 1, 1), service_level='4HR', **extra,
        )
        ib.assigned_engineers.add(self.user)
        return ib

    def update_data(self, ib, **overrides):
        return {
            'customer': ib.customer_id, 'product': ib.product_id, 'idc_location': ib.idc_location_id, 'country': 'KR',
            'service_name': ib.service_name, 'project': ib.project, 'assigned_engineers': [self.user.pk],
            'serial_number_1': ib.serial_number_1, 'serial_number_2': ib.serial_number_2,
            'node_name_1': ib.node_name_1, 'node_name_2': ib.node_name_2,
            'node_number_1': ib.node_number_1, 'node_number_2': ib.node_number_2,
            'cluster_name': ib.cluster_name, 'ontap_version': ib.ontap_version,
            'periodic_inspection': 'none', 'license_type': 'base', 'switch_type': 'switchless',
            'install_date': '2026-01-01', 'maintenance_start': '2026-01-01', 'service_level': '4HR',
            'shelves_payload': '[]', 'internal_disks_payload': '[]', **overrides,
        }

    def test_rename_applies_to_whole_cluster(self):
        first, second = self.pair('old-cl', 1), self.pair('old-cl', 2)
        other = self.pair('keep-cl', 1)
        response = self.client.post(reverse('installbase_update', args=[first.pk]), self.update_data(first, cluster_name='new-cl'))
        self.assertEqual(response.status_code, 302, getattr(response, 'context', None) and response.context['form'].errors)
        second.refresh_from_db(); other.refresh_from_db()
        self.assertEqual((second.cluster_name, other.cluster_name), ('new-cl', 'keep-cl'))

    def test_rename_to_existing_cluster_is_refused(self):
        first = self.pair('old-cl', 1)
        self.pair('taken-cl', 1)
        response = self.client.post(reverse('installbase_update', args=[first.pk]), self.update_data(first, cluster_name='taken-cl'))
        self.assertEqual(response.status_code, 200)
        self.assertIn('cluster_name', response.context['form'].errors)
        first.refresh_from_db()
        self.assertEqual(first.cluster_name, 'old-cl')

    def test_move_takes_target_cluster_fields_and_keeps_contract(self):
        target = self.pair('target-cl', 1, ontap_version='9.17.1')
        mover = self.pair('source-cl', 2, maintenance_end=date(2030, 1, 1))
        page = self.client.get(reverse('installbase_update', args=[mover.pk]))
        self.assertContains(page, 'Move customer · target-cl')
        response = self.client.post(reverse('installbase_move_cluster', args=[mover.pk]), {'target': target.pk})
        self.assertRedirects(response, reverse('installbase_detail', args=[mover.pk]), fetch_redirect_response=False)
        mover.refresh_from_db()
        self.assertEqual((mover.cluster_name, mover.ontap_version, mover.maintenance_end), ('target-cl', '9.17.1', date(2030, 1, 1)))

    def test_update_page_requires_login(self):
        first = self.pair('old-cl', 1)
        self.client.logout()
        response = self.client.post(reverse('installbase_update', args=[first.pk]), self.update_data(first, cluster_name='hacked'))
        self.assertEqual(response.status_code, 302)
        first.refresh_from_db()
        self.assertEqual(first.cluster_name, 'old-cl')

    def test_rename_with_customer_change_is_refused(self):
        first, second = self.pair('old-cl', 1), self.pair('old-cl', 2)
        other = Customer.objects.create(name='Other move customer')
        response = self.client.post(reverse('installbase_update', args=[first.pk]),
                                    self.update_data(first, cluster_name='new-cl', customer=other.pk, idc_location=''))
        self.assertEqual(response.status_code, 200)
        self.assertIn('cluster_name', response.context['form'].errors)
        second.refresh_from_db()
        self.assertEqual(second.cluster_name, 'old-cl')

    def test_move_follows_target_storage_switch(self):
        storage_switch = ClusterSwitch.objects.create(switch_type='storage', customer=self.customer, idc_location=self.idc, switch_name_1='st-1')
        target = self.pair('target-cl', 1, is_storage_switch_connected=True, storage_switch=storage_switch)
        mover = self.pair('source-cl', 2)
        self.client.post(reverse('installbase_move_cluster', args=[mover.pk]), {'target': target.pk})
        mover.refresh_from_db()
        self.assertEqual((mover.storage_switch, mover.is_storage_switch_connected), (storage_switch, True))

    def test_move_refuses_node_number_clash(self):
        target = self.pair('target-cl', 1)
        mover = self.pair('source-cl', 1)
        self.client.post(reverse('installbase_move_cluster', args=[mover.pk]), {'target': target.pk})
        mover.refresh_from_db()
        self.assertEqual(mover.cluster_name, 'source-cl')


class AccessControlTests(TestCase):
    def test_signup_waits_for_admin_approval(self):
        response = self.client.post(reverse('signup'), {'username': 'newbie', 'password1': 'Xk8!pass-word', 'password2': 'Xk8!pass-word'})
        self.assertRedirects(response, reverse('login'), fetch_redirect_response=False)
        self.assertFalse(get_user_model().objects.get(username='newbie').is_active)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_ajax_endpoints_require_login(self):
        customer = Customer.objects.create(name='Ajax customer')
        product = Product.objects.create(device_type='controller', lineup='AFF', model_name='A-AJAX', unit_height=2)
        ib = InstallBase.objects.create(customer=customer, product=product, location='x', cluster_name='ajax-cl', serial_number_1='AJ-1',
                                        service_name='s', project='p', ontap_version='9', install_date=date(2026, 1, 1), service_level='4HR')
        exp = ib.expansions.create(expansion_date=date(2026, 2, 1), description='증설')
        for url in (reverse('get_issues_api'), reverse('get_available_node_numbers'), reverse('get_image_url')):
            self.assertEqual(self.client.get(url).status_code, 302, url)
        self.assertEqual(self.client.post(reverse('delete_expansion_ajax', args=[exp.pk])).status_code, 302)
        self.assertEqual(self.client.post(reverse('add_customer_ajax'), {'name': 'x'}).status_code, 302)
        self.assertTrue(ib.expansions.filter(pk=exp.pk).exists())
        self.assertFalse(Customer.objects.filter(name='x').exists())


class AfxFabricTests(TestCase):
    def test_afx_fabric_data_stays_one_set_per_ha_pair(self):
        from .templatetags.ui_tags import cluster_fabric
        customer = Customer.objects.create(name='Fabric customer')
        afx = Product.objects.create(device_type='controller', lineup='AFX', model_name='AFX-FAB', unit_height=2, controller_node_count=2)
        switch = ClusterSwitch.objects.create(switch_type='cluster', customer=customer, switch_name_1='cl-a', switch_name_2='cl-b')
        ib = InstallBase.objects.create(customer=customer, product=afx, location='x', cluster_name='afx-fab', serial_number_1='F-1', serial_number_2='F-2',
                                        node_name_1='afx-n1', node_name_2='afx-n2', service_name='s', project='p', ontap_version='9',
                                        install_date=date(2026, 1, 1), service_level='4HR', is_switch_connected=True, cluster_switch=switch)
        ib.cluster_port_connections.create(node_index=1, controller_port='e1a', switch_member='1', switch_port=1, switch=switch)
        ib.cluster_port_connections.create(node_index=2, controller_port='e1a', switch_member='1', switch_port=2, switch=switch)
        # 서버 데이터는 HA 쌍 단위로 둔다(상세 화면의 HA 수·전체 노드 표가 이것을 쓴다). 노드별 상자는 fabric.js에서 나눈다.
        sets = cluster_fabric(ib)['sets']
        self.assertEqual([(s['names'], s['single'], s['conn']) for s in sets],
                         [(['afx-n1', 'afx-n2'], False, [[1, 'e1a', 1, 1], [2, 'e1a', 1, 2]])])
        self.assertTrue(cluster_fabric(ib)['afx'])


class PerformanceGuardTests(TestCase):
    """화면 속도 개선 뒤 같은 결과를 내는지, N+1이 다시 생기지 않는지 지킨다."""

    def setUp(self):
        from django.contrib.auth import get_user_model
        self.user = get_user_model().objects.create_user('perf-user', password='pw')
        self.client.force_login(self.user)
        self.customer = Customer.objects.create(name='Perf customer')
        self.product = Product.objects.create(device_type='controller', model_name='PF-1', lineup='AFF')

    def make_deleted(self, n, start=0):
        from django.utils import timezone
        for i in range(start, start + n):
            customer = Customer.objects.create(name=f'Perf deleted {i}')
            InstallBase.objects.create(customer=customer, product=self.product, cluster_name=f'del-{i}', serial_number_1=f'D{i}',
                                       location='x', service_name='x', project='x', ontap_version='9', install_date=date(2026, 1, 1),
                                       service_level='4HR', deleted_at=timezone.now())

    def test_deleted_list_query_count_does_not_grow_with_rows(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        self.make_deleted(2)
        self.client.get(reverse('installbase_deleted_list'))  # 첫 요청의 준비 쿼리(프로필 등)는 빼고 잰다
        with CaptureQueriesContext(connection) as few:
            self.client.get(reverse('installbase_deleted_list'))
        self.make_deleted(6, start=2)
        with CaptureQueriesContext(connection) as many:
            response = self.client.get(reverse('installbase_deleted_list'))
        self.assertContains(response, 'Perf deleted 7')
        self.assertEqual(len(few), len(many))

    def test_health_list_counts_match_detail_counts_and_keep_high_risk_detail(self):
        from django.utils import timezone
        from .health_views import cluster_health, risks_by_system
        from .models import ActiveIQCluster, ActiveIQRisk, ActiveIQSystem
        ib = InstallBase.objects.create(customer=self.customer, product=self.product, cluster_name='pf-cl', serial_number_1='P1',
                                        location='x', service_name='x', project='x', ontap_version='9', install_date=date(2026, 1, 1),
                                        service_level='4HR', active_iq_enabled=True)
        cluster = ActiveIQCluster.objects.create(cluster_name='pf-cl')
        nodes = [ActiveIQSystem.objects.create(cluster=cluster, host_name=f'n{i}', serial_number=f'P{i}', health_synced_at=timezone.now())
                 for i in (1, 2)]
        for node in nodes:  # 같은 위험이 두 노드에 반복된다
            ActiveIQRisk.objects.create(system=node, risk_id='R1', severity='HIGH', severity_rank=1, short_name='high one', detail='상세 설명')
            ActiveIQRisk.objects.create(system=node, risk_id='R2', severity='LOW', severity_rank=3, short_name='low one', detail='낮음 설명')
        old = cluster_health(cluster, nodes, timezone.now())  # 노드마다 DB에서 읽는 기존 경로
        new = cluster_health(cluster, nodes, timezone.now(), risks_by_system([n.pk for n in nodes]))
        self.assertEqual(old['counts'], new['counts'])
        self.assertEqual([(r['id'], r['nodes'], r['detail']) for r in new['risks'] if r['rank'] <= 1], [('R1', ['n1', 'n2'], '상세 설명')])
        row = self.client.get(reverse('aiq_health')).context['rows'][0]
        self.assertEqual((row['counts']['HIGH'], row['counts']['LOW'], row['url']), (1, 1, reverse('installbase_detail', args=[ib.pk])))

    def test_avatar_update_requires_csrf_token_and_hides_errors(self):
        from django.test import Client
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.user)
        self.assertEqual(strict.post('/ajax/update-avatar/', '{"seed": "x"}', content_type='application/json').status_code, 403)
        bad = self.client.post('/ajax/update-avatar/', 'not json', content_type='application/json')
        self.assertEqual(bad.status_code, 400)
        self.assertNotIn('Expecting value', bad.content.decode())

    def test_hardware_rules_render_merge_targets_once(self):
        Product.objects.create(device_type='controller', model_name='PF-2', lineup='AFF')
        self.user.is_staff = self.user.is_superuser = True
        self.user.save()
        page = self.client.get(reverse('hardware_model_rules')).content.decode()
        self.assertEqual(page.count('AFF · PF-2</option>'), 1)  # 행 수만큼 반복하지 않는다
        self.assertIn('data-merge-options="productTargets"', page)


class ActiveIQRunAndChangeTests(TestCase):
    """동기화 실행 기록, 포트·슬롯 변화 감지, 대시보드·상세 표시."""

    def setUp(self):
        from django.contrib.auth import get_user_model
        self.user = get_user_model().objects.create_user('chg-user', password='pw')
        self.client.force_login(self.user)
        customer = Customer.objects.create(name='Change customer')
        product = Product.objects.create(device_type='controller', model_name='CH-1', lineup='AFF')
        self.ib = InstallBase.objects.create(customer=customer, product=product, cluster_name='chg-cl', serial_number_1='C1', serial_number_2='C2',
                                             location='x', service_name='x', project='x', ontap_version='9', install_date=date(2026, 1, 1),
                                             service_level='4HR', active_iq_enabled=True)

    def system(self, host, serial, links, slot3='X92071A', extra_port=False):
        ports = [{'port': name, 'type': 'PHYSICAL', 'role': 'DATA', 'link': link} for name, link in links.items()]
        if extra_port:
            ports.append({'port': 'e9a', 'type': 'PHYSICAL', 'role': 'DATA', 'link': 'DOWN'})
        return {'hostName': host, 'serialNumber': serial, 'networkPorts': {'networkPorts': ports},
                'adapterInterface': {'slots': [{'slotNumber': '3', 'adapters': [{'name': 'SAS Host Adapter', 'marketingPartNumber': slot3}]}]}}

    def persist(self, **kw):
        from .views import _active_iq_persist
        ok, err = _active_iq_persist('chg-cl', [{'id': 'c', 'name': 'chg-cl', 'systems': [
            self.system('n01', 'C1', kw.get('links', {'e0a': 'UP', 'e0b': 'UP'}), kw.get('slot3', 'X92071A'), kw.get('extra', False)),
            self.system('n02', 'C2', {'e0a': 'UP', 'e0b': 'UP'})]}], '', self.ib)
        self.assertTrue(ok, err)

    def test_changes_are_recorded_only_against_previous_values(self):
        from .models import ActiveIQChange
        self.persist()
        self.assertEqual(ActiveIQChange.objects.count(), 0)  # 첫 동기화는 비교 대상이 없다
        self.persist(links={'e0a': 'DOWN', 'e0b': 'UP'}, slot3='X91143A', extra=True)
        got = sorted(ActiveIQChange.objects.values_list('host_name', 'kind', 'target', 'before', 'after'))
        # 새로 나타난 e9a는 비교하지 않는다
        self.assertEqual(got, [('n01', 'port_down', 'e0a', 'UP', 'DOWN'), ('n01', 'slot_changed', 'Slot 3', 'X92071A', 'X91143A')])
        self.persist(links={'e0a': 'UP', 'e0b': 'UP'}, slot3='X91143A')
        self.assertEqual(ActiveIQChange.objects.filter(kind='port_up').count(), 1)
        page = self.client.get(reverse('installbase_detail', args=[self.ib.pk]))
        self.assertContains(page, '포트 · 슬롯 변화 3')
        dashboard = self.client.get(reverse('dashboard'))
        self.assertEqual(dashboard.context['recent_port_down'], 1)
        self.assertContains(dashboard, '포트 끊김')

    def test_sync_command_records_run_and_failures(self):
        from io import StringIO
        from unittest import mock
        from django.core.management import call_command
        from .models import ActiveIQSyncRun
        other = InstallBase.objects.create(customer=self.ib.customer, product=self.ib.product, cluster_name='chg-bad', serial_number_1='B1',
                                           location='x', service_name='x', project='x', ontap_version='9', install_date=date(2026, 1, 1),
                                           service_level='4HR', active_iq_enabled=True)

        def fetch(name):
            if name == 'chg-bad':
                return None, None, '토큰 만료'
            return [{'id': 'c', 'name': name, 'systems': [self.system('n01', 'C1', {'e0a': 'UP'})]}], '', None
        with mock.patch('installbase.management.commands.sync_active_iq_clusters._active_iq_fetch_clusters', side_effect=fetch):
            call_command('sync_active_iq_clusters', stdout=StringIO(), stderr=StringIO())
        run = ActiveIQSyncRun.objects.get()
        self.assertEqual((run.total, run.ok_count, run.fail_count), (2, 1, 1))
        self.assertEqual(run.failures, [{'cluster': other.cluster_name, 'error': '토큰 만료'}])
        self.assertIsNotNone(run.finished_at)
        self.assertContains(self.client.get(reverse('dashboard')), 'chg-bad')

    def test_afx_cluster_storage_pods_are_requested_and_logged(self):
        from io import StringIO
        from unittest import mock
        from django.core.management import call_command
        from .views import ACTIVE_IQ_CLUSTER_GRAPHQL_QUERY, ACTIVE_IQ_CLUSTER_GRAPHQL_QUERY_BASE
        for query in (ACTIVE_IQ_CLUSTER_GRAPHQL_QUERY, ACTIVE_IQ_CLUSTER_GRAPHQL_QUERY_BASE):
            self.assertIn('... on AFXCluster', query)
            self.assertIn('storagePods', query)
        pods = [{'uuid': 'p1', 'name': 'pod1', 'devices': {'totalCount': 288}}]

        def fetch(name):
            return [{'id': 'c', 'name': name, '__typename': 'AFXCluster', 'storagePods': pods,
                     'systems': [self.system('n01', 'C1', {'e0a': 'UP'})]}], '', None
        out = StringIO()
        with mock.patch('installbase.management.commands.sync_active_iq_clusters._active_iq_fetch_clusters', side_effect=fetch):
            call_command('sync_active_iq_clusters', stdout=out, stderr=StringIO())
        self.assertIn('[AFX storagePods 수신]', out.getvalue())
        self.assertIn('"totalCount": 288', out.getvalue())


class ContractExpiryTests(TestCase):
    def setUp(self):
        from datetime import timedelta
        from django.contrib.auth import get_user_model
        from django.utils import timezone
        self.client.force_login(get_user_model().objects.create_user('ce-user', password='pw'))
        today = timezone.localdate()
        product = Product.objects.create(device_type='controller', model_name='CE-1', lineup='AFF')
        common = dict(product=product, location='x', service_name='x', project='x', ontap_version='9', install_date=date(2020, 1, 1), service_level='4HR')

        def make(name, customer, **dates):
            return InstallBase.objects.create(customer=Customer.objects.get_or_create(name=customer)[0], cluster_name=name, serial_number_1=name, **common, **dates)
        make('soon', '가 고객', maintenance_end=today + timedelta(days=20)).assigned_engineers.add(
            get_user_model().objects.create_user('ce-eng', first_name='길동', last_name='홍'))
        make('back', '가 고객', maintenance_end=today + timedelta(days=300), contract_end_date=today + timedelta(days=60))
        make('late', '나 고객', maintenance_end=today - timedelta(days=5))
        make('far', '나 고객', maintenance_end=today + timedelta(days=400))
        gone = make('gone', '나 고객', maintenance_end=today + timedelta(days=10))
        gone.deleted_at = timezone.now()
        gone.save()

    def names(self, **params):
        response = self.client.get(reverse('contract_expiry'), params)
        self.assertEqual(response.status_code, 200)
        return [(r['ib'].cluster_name, r['basis']) for r in response.context['rows']]

    def test_windows_basis_and_grouping(self):
        self.assertEqual(self.names(d='30'), [('soon', '유지보수')])
        self.assertEqual(self.client.get(reverse('contract_expiry'), {'d': '30'}).context['rows'][0]['engineers'], '홍길동')  # 성+이름
        self.assertEqual(self.names(d='90'), [('soon', '유지보수'), ('back', '백계약')])  # 백계약이 먼저 오면 백계약이 기준
        self.assertEqual(self.names(d='expired'), [('late', '유지보수')])
        self.assertEqual(self.names(d='365', q='나 고객'), [])  # far는 1년 밖, gone은 삭제됨
        self.assertEqual(self.names(d='bogus'), self.names(d='90'))
        page = self.client.get(reverse('contract_expiry'), {'d': '90'})
        self.assertEqual([k[2] for k in page.context['kpis']], [1, 2, 2, 2, 1])
        self.assertEqual([c.name for c in page.context['groups']], ['가 고객'])

    def test_custom_until_date(self):
        from datetime import timedelta
        from django.utils import timezone
        today = timezone.localdate()
        self.assertEqual(self.names(d=str(today + timedelta(days=60))), [('soon', '유지보수'), ('back', '백계약')])
        self.assertEqual(self.names(d=str(today + timedelta(days=59))), [('soon', '유지보수')])
        self.assertEqual(self.names(d='2026-02-30'), self.names(d='90'))  # 없는 날짜는 기본 90일
        page = self.client.get(reverse('contract_expiry'), {'d': str(today + timedelta(days=60))})
        self.assertContains(page, 'class="ce-until on"')

    def test_excel_download(self):
        from io import BytesIO
        from openpyxl import load_workbook
        response = self.client.get(reverse('contract_expiry'), {'d': '90', 'format': 'xlsx'})
        self.assertEqual(response['Content-Type'], 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        rows = list(load_workbook(BytesIO(response.content)).active.values)
        self.assertEqual(rows[0][:3], ('고객사', '클러스터', '모델'))
        self.assertEqual([r[1] for r in rows[1:]], ['soon', 'back'])
        self.assertEqual((rows[0][-1], rows[1][-1]), ('Active IQ', '비활성'))


class SecuritySettingsTests(TestCase):
    def test_admin_url_follows_setting(self):
        from django.conf import settings
        self.assertEqual(reverse('admin:index'), '/' + settings.ADMIN_URL)

    def test_https_flag_turns_on_secure_cookies(self):
        import importlib
        from unittest import mock
        from config import local_settings
        with mock.patch.multiple(local_settings, HTTPS=True, ADMIN_URL='ib-admin/', ALLOWED_HOSTS=['192.0.2.10'], create=True):
            mod = importlib.reload(importlib.import_module('config.settings'))
        self.assertTrue(mod.SESSION_COOKIE_SECURE)
        self.assertTrue(mod.CSRF_COOKIE_SECURE)
        self.assertEqual(mod.CSRF_TRUSTED_ORIGINS, ['https://192.0.2.10'])
        self.assertEqual(mod.SECURE_PROXY_SSL_HEADER, ('HTTP_X_FORWARDED_PROTO', 'https'))
        self.assertEqual(mod.ADMIN_URL, 'ib-admin/')
        importlib.reload(importlib.import_module('config.settings'))


class ActiveIQSlotTextTests(TestCase):
    def test_keeps_hand_entered_part_when_active_iq_has_none(self):
        from .views import _aiq_controller_slots_text
        slots = [{'slot': '1', 'part': '', 'names': ['X710 BaseT']}, {'slot': '2', 'part': '', 'names': ['CX7']}, {'slot': '3', 'part': 'X1148A', 'names': ['new']}]
        current = 'slot 2 OK: X60132A: 4p, CX7\r\nslot 3 OK: XOLD: old\r\n메모'
        self.assertEqual(_aiq_controller_slots_text(slots, current),
                         'slot 1: - X710 BaseT\nslot 2 OK: X60132A: 4p, CX7\nslot 3: X1148A new\n메모')
        self.assertEqual(_aiq_controller_slots_text(slots[:1], 'slot 1: - X710 BaseT'), 'slot 1: - X710 BaseT')


class OpenFirstPageTests(TestCase):
    def test_open_rows_come_first_and_only_the_page_is_loaded(self):
        from .views import _open_first_page
        for i in range(12):
            Customer.objects.create(name=f"{'open' if i % 2 else 'done'}-{i:02d}")
        queryset = Customer.objects.order_by('name')
        with self.assertNumQueries(2):  # 순서용 값 1번 + 그 페이지 객체 1번
            page = _open_first_page(queryset, 1, lambda name: name.startswith('open'), 'name', mark_divider=True)
        names = [c.name for c in page]
        self.assertEqual(names, ['open-01', 'open-03', 'open-05', 'open-07', 'open-09', 'open-11', 'done-00', 'done-02', 'done-04', 'done-06'])
        self.assertEqual([c.name for c in page if getattr(c, 'show_divider', False)], ['open-11'])
        self.assertEqual(page.paginator.count, 12)
        self.assertEqual([c.name for c in _open_first_page(queryset, 2, lambda name: name.startswith('open'), 'name')], ['done-08', 'done-10'])


class AvatarImageTests(TestCase):
    def test_fetches_once_then_serves_saved_copy_and_falls_back_on_failure(self):
        import tempfile
        from unittest import mock
        from django.test import override_settings
        import requests as requests_lib
        self.client.force_login(get_user_model().objects.create_user('avatar-user', password='x'))
        ok = mock.Mock(content=b'<svg xmlns="http://www.w3.org/2000/svg"></svg>', raise_for_status=lambda: None)
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            with mock.patch('installbase.views.requests.get', return_value=ok) as get:
                first = self.client.get('/avatar/', {'seed': '홍길동 a/b'})
                second = self.client.get('/avatar/', {'seed': '홍길동 a/b'})
            self.assertEqual(get.call_count, 1)
            self.assertEqual(get.call_args.kwargs['params'], {'seed': '홍길동 a/b'})
            self.assertEqual(b''.join(second.streaming_content), ok.content)
            self.assertEqual(first['Content-Type'], 'image/svg+xml')
            self.assertIn("default-src 'none'", first['Content-Security-Policy'])
            with mock.patch('installbase.views.requests.get', side_effect=requests_lib.ConnectionError):
                failed = self.client.get('/avatar/', {'seed': 'other'})
            self.assertEqual(failed.status_code, 302)
            self.assertTrue(failed['Location'].startswith('https://api.dicebear.com/7.x/avataaars/svg?seed=other'))
            with mock.patch('installbase.views.requests.get', return_value=mock.Mock(content=b'<html>blocked</html>', raise_for_status=lambda: None)):
                self.assertEqual(self.client.get('/avatar/', {'seed': 'html'}).status_code, 302)
        self.client.logout()
        self.assertEqual(self.client.get('/avatar/', {'seed': 'x'}).status_code, 302)  # 로그인 화면으로


class FcPortFillTests(TestCase):
    def test_four_port_card_fills_unreported_ports(self):
        from .views import aiq_node_ports
        from .models import ActiveIQCluster, ActiveIQSystem
        cluster = ActiveIQCluster.objects.create(cluster_name='fc-cl')
        node = ActiveIQSystem.objects.create(cluster=cluster, host_name='n01', adapter_slots=[
            {'slot': '1', 'part': 'X60143A', 'names': ['FC Target Host Adapter']},
            {'slot': '4', 'part': 'X60130A', 'names': ['Dual 100G Ethernet']}])
        node.port_interfaces.create(slot_number='1', port_address='1a', port_status='ONLINE', protocol='FC')
        node.port_interfaces.create(slot_number='4', port_address='e4a', port_status='up', protocol='ETHERNET', port_role='cluster')
        ports = aiq_node_ports(node)
        self.assertEqual([(p['name'], p['kind'], p['up'], p.get('unreported', False)) for p in ports],
                         [('e4a', 'Cluster Network', True, False), ('1a', 'FC', True, False),
                          ('1b', 'FC', False, True), ('1c', 'FC', False, True), ('1d', 'FC', False, True)])

    def test_stale_ethernet_ports_on_fc_card_slot_are_dropped(self):
        from .views import aiq_node_ports
        from .models import ActiveIQCluster, ActiveIQSystem
        cluster = ActiveIQCluster.objects.create(cluster_name='fc-stale')
        node = ActiveIQSystem.objects.create(cluster=cluster, host_name='n01', adapter_slots=[
            {'slot': '1', 'part': 'X60132A', 'names': ['Quad 25G Ethernet']},
            {'slot': '3', 'part': 'X60143A', 'names': ['FC Target Host Adapter']}])
        node.port_interfaces.create(slot_number='1', port_address='e1a', port_status='up', protocol='ETHERNET', port_role='data')
        node.port_interfaces.create(slot_number='3', port_address='3a', port_status='ONLINE', protocol='FC')
        # 카드를 FC로 바꾼 뒤에도 네트워크 목록에 남은 옛 이더넷 포트(e3a·e3b)와, 카드 목록에 없어도 남겨야 하는 다른 슬롯 포트(e5a)
        for name in ('e1a', 'e3a', 'e3b', 'e5a'):
            node.network_ports.create(port=name, port_type='PHYSICAL', role='DATA', link='UP' if name == 'e1a' else 'DOWN')
        self.assertEqual([p['name'] for p in aiq_node_ports(node)], ['e1a', 'e5a', '3a', '3b', '3c', '3d'])

    def test_only_configured_down_ports_are_marked_used(self):
        from .views import aiq_node_ports
        from .models import ActiveIQCluster, ActiveIQSystem
        node = ActiveIQSystem.objects.create(cluster=ActiveIQCluster.objects.create(cluster_name='port-used'), host_name='n01')
        node.network_ports.create(port='e0a', port_type='PHYSICAL', role='CLUSTER', link='DOWN')
        node.network_ports.create(port='e0b', port_type='PHYSICAL', role='DATA', link='DOWN', broadcast_domain='Default')
        node.network_ports.create(port='e0c', port_type='PHYSICAL', role='DATA', link='DOWN', interface_group='a0a')
        node.network_ports.create(port='e0d', port_type='PHYSICAL', role='DATA', link='DOWN')  # 어디에도 안 묶인 포트(안 쓰거나 관리자 down)
        self.assertEqual({p['name']: p['used'] for p in aiq_node_ports(node)}, {'e0a': True, 'e0b': True, 'e0c': True, 'e0d': False})


class OTPRequiredTests(TestCase):
    PASSWORD = 'Xk8!pass-word'

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_superuser(username='otp-admin', password=cls.PASSWORD)

    def test_every_screen_sends_password_only_user_to_otp_setup(self):
        _password_only_login(self.client, self.user)
        paths = ['/' + re.sub(r'<[^>]+>', '1', str(p.pattern)) for p in get_resolver().url_patterns if isinstance(p, URLPattern)]
        paths += [reverse('admin:index'), reverse('password_change')]
        self.assertGreater(len(paths), 100)
        for path in paths:
            with self.subTest(path=path):
                if path.startswith('/lab/auth/'):  # nginx auth_request 전용: 리다이렉트 대신 401
                    self.assertEqual(self.client.get(path).status_code, 401)
                    continue
                if path == '/ib/device-check/':  # nginx auth_request 전용(외부 기기 확인): 사내 출발지는 204
                    self.assertEqual(self.client.get(path).status_code, 204)
                    continue
                self.assertRedirects(self.client.get(path), reverse('two_factor:setup'), fetch_redirect_response=False)
                self.assertRedirects(self.client.post(path), reverse('two_factor:setup'), fetch_redirect_response=False)

    def test_registered_user_without_otp_check_goes_back_to_login(self):
        TOTPDevice.objects.create(user=self.user, name='default')
        _password_only_login(self.client, self.user)
        self.assertRedirects(self.client.get(reverse('dashboard')), reverse('two_factor:login'), fetch_redirect_response=False)

    def test_user_with_only_backup_codes_goes_to_setup_not_login_loop(self):
        StaticDevice.objects.create(user=self.user, name='backup')
        _password_only_login(self.client, self.user)
        self.assertRedirects(self.client.get(reverse('dashboard')), reverse('two_factor:setup'), fetch_redirect_response=False)

    def test_otp_setup_and_logout_stay_reachable_without_otp(self):
        _password_only_login(self.client, self.user)
        self.assertEqual(self.client.get(reverse('two_factor:setup')).status_code, 200)
        self.assertRedirects(self.client.post(reverse('logout')), reverse('two_factor:login'), fetch_redirect_response=False)

    def test_session_from_previous_day_must_log_in_again(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse('dashboard')).status_code, 200)
        session = self.client.session
        session['login_day'] = '2000-01-01'
        session.save()
        self.assertRedirects(self.client.get(reverse('dashboard')), reverse('two_factor:login') + '?next=' + reverse('dashboard'), fetch_redirect_response=False)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_old_login_address_moves_to_otp_login(self):
        response = self.client.get('/accounts/login/?next=/racks/')
        self.assertRedirects(response, reverse('two_factor:login') + '?next=/racks/', fetch_redirect_response=False)

    def test_login_needs_password_then_otp_code(self):
        device = TOTPDevice.objects.create(user=self.user, name='default')
        url = reverse('two_factor:login')
        response = self.client.post(url, {'login_view-current_step': 'auth', 'auth-username': 'otp-admin', 'auth-password': self.PASSWORD})
        self.assertContains(response, '인증 코드')
        self.assertNotIn('_auth_user_id', self.client.session)

        response = self.client.post(url, {'login_view-current_step': 'token', 'token-otp_token': '000000'})
        self.assertContains(response, '코드가 맞지 않습니다')
        self.assertNotIn('_auth_user_id', self.client.session)

        # 틀린 뒤에는 잠시 입력이 막히므로(throttle) 막힘을 풀고 올바른 코드를 넣는다
        device.refresh_from_db()
        device.throttle_reset()
        code = '%06d' % totp(device.bin_key, step=device.step, t0=device.t0, digits=device.digits)
        response = self.client.post(url, {'login_view-current_step': 'token', 'token-otp_token': code})
        self.assertRedirects(response, '/?login_success=1', fetch_redirect_response=False)
        self.assertEqual(self.client.get(reverse('dashboard')).status_code, 200)


class AdminPartsShelfRulesAndAuditTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_user('parts-admin', is_staff=True)
        cls.engineer = get_user_model().objects.create_user('parts-engineer')

    def setUp(self):
        self.client.force_login(self.admin)

    def test_part_create_update_delete_and_used_part_is_kept(self):
        self.assertEqual(self.client.get(reverse('part_list')).status_code, 200)
        response = self.client.post(reverse('part_create'), {'part_number': ' X99-TEST ', 'category': 'Controller', 'part_type': 'PSU', 'description': 'test'})
        self.assertRedirects(response, reverse('part_list'))
        part = Part.objects.get(part_number='X99-TEST')
        self.assertEqual(self.client.post(reverse('part_create'), {'part_number': 'x99-test', 'category': 'disk', 'part_type': 'SAS'}).status_code, 200)  # 대소문자만 다른 중복
        self.client.post(reverse('part_update', args=[part.pk]), {'part_number': 'X99-TEST', 'category': 'shelf', 'part_type': 'Shelf Module', 'description': ''})
        part.refresh_from_db()
        self.assertEqual((part.category, part.part_type), ('shelf', 'Shelf Module'))
        page = self.client.get(reverse('part_list'), {'category': 'shelf', 'q': 'x99'})
        self.assertEqual([p.part_number for p in page.context['page']], ['X99-TEST'])

        RMA.objects.create(part=part, rma_number='RMA-PART-USED')
        self.client.post(reverse('part_delete', args=[part.pk]))
        self.assertTrue(Part.objects.filter(pk=part.pk).exists())
        RMA.objects.filter(part=part).delete()
        self.assertRedirects(self.client.post(reverse('part_delete', args=[part.pk])), reverse('part_list'))
        self.assertFalse(Part.objects.filter(pk=part.pk).exists())

        self.client.force_login(self.engineer)
        self.assertEqual(self.client.get(reverse('part_list')).status_code, 302)  # 관리자만

    def test_shelf_model_rules_create_update_archive(self):
        response = self.client.post(reverse('shelf_hardware_rule_create'), {'model_name': 'DS999', 'unit_height': 2, 'max_disk_count': 24})
        self.assertRedirects(response, reverse('hardware_model_rules'))
        shelf = Product.objects.get(model_name='DS999')
        self.assertEqual((shelf.device_type, shelf.lineup), ('shelf', ''))
        self.assertIn(shelf, self.client.get(reverse('hardware_model_rules')).context['shelves'])
        self.client.post(reverse('shelf_hardware_rule_update', args=[shelf.pk]), {'model_name': 'DS999', 'unit_height': 4, 'max_disk_count': 60})
        shelf.refresh_from_db()
        self.assertEqual((shelf.unit_height, shelf.max_disk_count), (4, 60))
        self.client.post(reverse('shelf_hardware_rule_delete', args=[shelf.pk]))
        self.assertFalse(Product.objects.get(pk=shelf.pk).is_active)
        self.assertEqual(self.client.get(reverse('shelf_hardware_rule_update', args=[Product.objects.create(device_type='controller', lineup='AFF', model_name='C-X').pk])).status_code, 404)

    def test_issue_rma_part_and_engineer_changes_are_logged(self):
        from .audit import reset_audit_actor, set_audit_actor
        from .models import Issue
        token = set_audit_actor(self.admin)
        try:
            part = Part.objects.create(part_number='LOG-PART', category='disk', part_type='SAS')
            issue = Issue.objects.create(title='log issue', status='진행중', issue_date=date(2026, 11, 1), issue_type='issue')
            rma = RMA.objects.create(case_number=issue, part=part, rma_number='RMA-LOG')
            issue.status = '종료'
            issue.save()
            rma.delete()
            customer = Customer.objects.create(name='log customer')
            product = Product.objects.create(device_type='controller', lineup='AFF', model_name='LOG-C')
            ib = InstallBase.objects.create(customer=customer, product=product, cluster_name='log-cluster', install_date=date(2026, 1, 1),
                                            maintenance_start=date(2026, 1, 1), service_level='4HR', service_name='s', project='p')
            ib.assigned_engineers.add(self.engineer)
            ib.assigned_engineers.remove(self.engineer)
        finally:
            reset_audit_actor(token)
        logs = list(ChangeLog.objects.order_by('pk').values_list('model_name', 'action'))
        for expected in [('RMA 파트', 'create'), ('이슈', 'create'), ('RMA', 'create'), ('이슈', 'update'), ('RMA', 'delete')]:
            self.assertIn(expected, logs)
        engineer_logs = [log.changes['assigned_engineers'] for log in ChangeLog.objects.filter(object_id=str(ib.pk), changes__has_key='assigned_engineers').order_by('pk')]
        self.assertEqual(engineer_logs, [{'added': ['parts-engineer']}, {'removed': ['parts-engineer']}])
        self.assertTrue(all(log.actor_id == self.admin.pk for log in ChangeLog.objects.all()))


class NetAppCredentialExpiryTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_user('api-admin', password='pw', is_staff=True, is_superuser=True)
        self.client.force_login(self.admin)

    def save(self, value):
        from .models import NetAppAPIConfig
        self.client.post(reverse('netapp_api_management'), {'update_config': '1', 'ntap_uid': 'u', 'client_id': 'c', 'client_secret': 's', 'credential_expires': value})
        return NetAppAPIConfig.get_config().credential_expires

    def test_saves_date_and_menu_badge_within_30_days(self):
        from datetime import timedelta
        from django.utils import timezone
        today = timezone.localdate()
        self.assertEqual(self.save(str(today + timedelta(days=45))), today + timedelta(days=45))
        self.assertNotContains(self.client.get(reverse('dashboard')), 'Credential 만료까지')
        self.save(str(today + timedelta(days=12)))
        self.assertContains(self.client.get(reverse('dashboard')), '>D-12</b>')
        self.save(str(today - timedelta(days=3)))
        self.assertContains(self.client.get(reverse('netapp_api_management')), '3일 전에 만료됨')
        self.assertContains(self.client.get(reverse('dashboard')), '>만료</b>')
        self.assertEqual(self.save('2026-02-30'), today - timedelta(days=3))  # 잘못된 날짜는 저장하지 않는다
        self.assertIsNone(self.save(''))


class ChangeLogDisplayTests(TestCase):
    """변경 이력의 '변경값 보기'는 JSON 대신 한국어 항목명·이름·전후 값으로 보여준다."""

    def test_update_create_delete_and_engineers_are_readable(self):
        from .change_display import Describer, model_label
        a = Customer.objects.create(name='현대오토에버')
        b = Customer.objects.create(name='한빛데이터')
        idc = IDCLocation.objects.create(customer=a, name='북미 IDC', country='KR')
        idc.customer = b
        idc.name = '가산 IDC'
        idc.save()
        d = Describer()
        log = ChangeLog.objects.filter(action='update', object_id=str(idc.pk)).first()
        v = d.describe(log)
        rows = {r['label']: (r['before'], r['after']) for r in v['rows']}
        self.assertEqual(rows[str(IDCLocation._meta.get_field('customer').verbose_name)], ('현대오토에버', '한빛데이터'))  # id가 아니라 이름
        self.assertIn(('현대오토에버', '한빛데이터'), rows.values())
        created = d.describe(ChangeLog.objects.filter(action='create', object_id=str(idc.pk)).first())
        self.assertEqual(created['kind'], 'snapshot')
        self.assertNotIn('id', [r['label'] for r in created['rows']])
        b_pk = b.pk
        IDCLocation.objects.filter(pk=idc.pk).delete()
        b.delete()
        gone = Describer().describe(log)
        self.assertIn(f'#{b_pk} (삭제됨)', [r['after'] for r in gone['rows']])  # 지워진 대상도 깨지지 않는다
        eng = ChangeLog(action='update', model_name='install base', changes={'assigned_engineers': {'added': ['kim', 'lee']}})
        self.assertEqual(d.describe(eng)['rows'], [{'label': '담당 엔지니어 추가', 'value': 'kim, lee'}])
        self.assertEqual(model_label('install base'), '스토리지 장비')
