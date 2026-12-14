"""Orders: numbering, stock check, workflow, dashboard, autocomplete."""

import datetime
import os
import re
import tempfile

from decimal import Decimal
from unittest.mock import patch
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.db.models import Max
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .helpers import create_query
from ..models import (
    QueryItem,
    AllowedCoilSpec, Customer, Material, Order, OrderCoilPick, ProductType, ProductCode, Query, Quotation,
    QuotationLineItem,
)


COMPANY_DETAILS = {'company-gst_number': '27ABCDE1234F1Z5', 'company-gst_address': '12 Mill Road'}


class OrderNumberRaceTests(TestCase):
    def test_a_stale_maximum_is_retried_instead_of_failing(self):
        customer = Customer.objects.create(name='Race Co')
        Order.objects.create(customer=customer, quantity=1)
        real = Order.objects.aggregate
        stale = {'order_no__max': 0}   # what a second request sees when both read before either saves
        with patch.object(Order.objects, 'aggregate', side_effect=[stale, real(Max('order_no'))]):
            second = Order.objects.create(customer=customer, quantity=1)
        self.assertEqual(second.order_no, 2)


class OrderNumberingTests(TestCase):
    """order_no is assigned sequentially and kept gap-free — deleting an
    order renumbers every order after it down by one, unlike coil_no/job_no
    which are never reused (see the post_delete receiver in models.py)."""

    def setUp(self):
        self.customer = Customer.objects.create(name='Numbering Test Co')

    def test_dashboard_lists_every_open_order_but_only_the_latest_50_finished(self):
        from django.contrib.auth.models import User
        self.client.force_login(User.objects.create_user('boss', is_staff=True, password='x'))
        for _ in range(52):
            Order.objects.create(customer=self.customer, quantity=10, status='completed')
        Order.objects.create(customer=self.customer, quantity=10, status='pending')
        shown = self.client.get(reverse('order_dashboard')).context['orders']
        self.assertEqual(len(shown), 51)

    def test_order_no_assigned_sequentially(self):
        first = Order.objects.create(customer=self.customer, quantity=10)
        second = Order.objects.create(customer=self.customer, quantity=10)
        third = Order.objects.create(customer=self.customer, quantity=10)
        self.assertEqual([first.order_no, second.order_no, third.order_no], [1, 2, 3])

    def test_deleting_middle_order_renumbers_later_ones_down(self):
        first = Order.objects.create(customer=self.customer, quantity=10)
        second = Order.objects.create(customer=self.customer, quantity=10)
        third = Order.objects.create(customer=self.customer, quantity=10)

        second.delete()

        first.refresh_from_db()
        third.refresh_from_db()
        self.assertEqual(first.order_no, 1)
        self.assertEqual(third.order_no, 2)  # was 3, shifted down to close the gap

    def test_deleting_last_order_leaves_earlier_ones_unchanged(self):
        first = Order.objects.create(customer=self.customer, quantity=10)
        second = Order.objects.create(customer=self.customer, quantity=10)

        second.delete()

        first.refresh_from_db()
        self.assertEqual(first.order_no, 1)

    def test_next_order_after_a_delete_continues_from_the_compacted_sequence(self):
        Order.objects.create(customer=self.customer, quantity=10)
        second = Order.objects.create(customer=self.customer, quantity=10)
        second.delete()

        third = Order.objects.create(customer=self.customer, quantity=10)
        self.assertEqual(third.order_no, 2)  # fills the slot vacated by the delete

    def test_bulk_delete_still_compacts_correctly(self):
        orders = [Order.objects.create(customer=self.customer, quantity=10) for _ in range(5)]
        Order.objects.filter(pk__in=[orders[1].pk, orders[3].pk]).delete()  # delete #2 and #4

        remaining_order_nos = sorted(
            Order.objects.filter(pk__in=[o.pk for o in orders if o.pk not in (orders[1].pk, orders[3].pk)])
            .values_list('order_no', flat=True)
        )
        self.assertEqual(remaining_order_nos, [1, 2, 3])

    def test_str_shows_order_no_not_pk(self):
        """A gap from an earlier delete means order_no and pk can diverge —
        the display string must use order_no."""
        first = Order.objects.create(customer=self.customer, quantity=10)
        first.delete()
        second = Order.objects.create(customer=self.customer, quantity=10)
        self.assertNotEqual(second.pk, second.order_no)
        self.assertIn(f'ORD-{second.order_no:04d}', str(second))


class RawMaterialAvailabilityTests(TestCase):
    """Order.available_raw_material_output()/has_sufficient_raw_material()
    tell an admin, at confirm time, whether there's enough matching raw
    material in stock — before committing an order to production."""

    def setUp(self):
        self.customer = Customer.objects.create(name='Stock Check Co')
        self.product_code = ProductCode.objects.create(item_code='Stock Bar', grade='EN8D')

    def test_none_without_a_product_type(self):
        order = Order.objects.create(customer=self.customer, quantity=100)
        self.assertIsNone(order.available_raw_material_output())
        self.assertIsNone(order.has_sufficient_raw_material())

    def test_sums_matching_coils_only(self):
        AllowedCoilSpec.objects.create(product_code=self.product_code, size='1.200')
        Material.objects.create(quantity=300, grade='EN8D', size='1.200')
        Material.objects.create(quantity=200, grade='EN8D', size='1.200')
        Material.objects.create(quantity=500, grade='SAE1008', size='6.000')  # doesn't match, excluded
        order = Order.objects.create(customer=self.customer, product_code=self.product_code, quantity=400, grade='EN8D')

        self.assertEqual(order.available_raw_material_output(), Decimal('500'))
        self.assertTrue(order.has_sufficient_raw_material())

    def test_insufficient_when_stock_falls_short(self):
        AllowedCoilSpec.objects.create(product_code=self.product_code, size='1.200')
        Material.objects.create(quantity=100, grade='EN8D', size='1.200')
        order = Order.objects.create(customer=self.customer, product_code=self.product_code, quantity=400, grade='EN8D')

        self.assertEqual(order.available_raw_material_output(), Decimal('100'))
        self.assertFalse(order.has_sufficient_raw_material())

    def test_ratio_reduces_available_output(self):
        """1.1 ratio means 110kg of raw material only yields 100kg of output."""
        AllowedCoilSpec.objects.create(
            product_code=self.product_code, size='1.200',
            raw_material_ratio=Decimal('1.100'),
        )
        Material.objects.create(quantity=110, grade='EN8D', size='1.200')
        order = Order.objects.create(customer=self.customer, product_code=self.product_code, quantity=100, grade='EN8D')

        self.assertEqual(order.available_raw_material_output(), Decimal('100'))
        self.assertTrue(order.has_sufficient_raw_material())

    def test_no_specs_configured_counts_any_coil(self):
        """Matches the wildcard fallback the picking flow already uses when
        a product type has no AllowedCoilSpecs configured."""
        Material.objects.create(quantity=250, grade='EN8D', size='3.000')
        order = Order.objects.create(customer=self.customer, product_code=self.product_code, quantity=100, grade='EN8D')

        self.assertEqual(order.available_raw_material_output(), Decimal('250'))

    def test_archived_coils_excluded(self):
        AllowedCoilSpec.objects.create(product_code=self.product_code, size='1.200')
        Material.objects.create(quantity=300, grade='EN8D', size='1.200', archived_at=timezone.now())
        order = Order.objects.create(customer=self.customer, product_code=self.product_code, quantity=100, grade='EN8D')

        self.assertEqual(order.available_raw_material_output(), Decimal('0'))
        self.assertFalse(order.has_sufficient_raw_material())

    def test_already_picked_weight_reduces_available_stock(self):
        AllowedCoilSpec.objects.create(product_code=self.product_code, size='1.200')
        coil = Material.objects.create(quantity=300, grade='EN8D', size='1.200')
        order = Order.objects.create(customer=self.customer, product_code=self.product_code, quantity=100, grade='EN8D')
        OrderCoilPick.objects.create(order=order, coil=coil, weight_allocated=250)

        self.assertEqual(order.available_raw_material_output(), Decimal('50'))


class StockShortfallTests(TestCase):
    """Order.stock_shortfall(): the Low stock badge on confirmed and in-production orders says how short it is,
    measured against what the order still needs (the quantity minus what is already picked)."""

    def setUp(self):
        self.customer = Customer.objects.create(name='Shortfall Co')
        self.code = ProductCode.objects.create(item_code='SHF1', grade='EN8D')
        AllowedCoilSpec.objects.create(product_code=self.code, size='1.200')
        self.coil = Material.objects.create(quantity=2000, grade='EN8D', size='1.200')
        self.staff = User.objects.create_user('shortfall_staff', password='pw', is_staff=True)

    def _order(self, quantity, status='confirmed', **fields):
        fields.setdefault('grade', 'EN8D')
        return Order.objects.create(customer=self.customer, product_code=self.code,
                                    quantity=quantity, status=status, **fields)

    def test_a_confirmed_order_needs_its_whole_quantity(self):
        shortfall = self._order(2500).stock_shortfall()
        self.assertEqual(shortfall['needed'], Decimal('2500'))
        self.assertEqual(shortfall['available'], Decimal('2000'))
        self.assertEqual(shortfall['picked'], Decimal('0'))

    def test_an_in_production_order_needs_only_what_is_left_to_pick(self):
        order = self._order(2500, 'in_production')
        OrderCoilPick.objects.create(order=order, coil=self.coil, weight_allocated=1800)   # leaves 200 in stock
        shortfall = order.stock_shortfall()
        self.assertEqual((shortfall['needed'], shortfall['available'], shortfall['picked']),
                         (Decimal('700'), Decimal('200'), Decimal('1800')))

    def test_no_shortfall_when_stock_covers_what_is_left_even_if_it_is_less_than_the_whole_order(self):
        """The old badge compared stock with the whole quantity and would have warned here."""
        order = self._order(2500, 'in_production')
        OrderCoilPick.objects.create(order=order, coil=self.coil, weight_allocated=1200)   # 800 left in stock, 1300 to pick
        self.assertEqual(order.stock_shortfall()['needed'], Decimal('1300'))
        Material.objects.create(quantity=600, grade='EN8D', size='1.200')                  # now 1400 available
        self.assertIsNone(order.stock_shortfall())

    def test_no_shortfall_for_a_fully_picked_order(self):
        order = self._order(500, 'in_production')
        OrderCoilPick.objects.create(order=order, coil=self.coil, weight_allocated=500)
        self.assertIsNone(order.stock_shortfall())

    def test_only_accepted_orders_have_one(self):
        for status in ('pending', 'completed', 'cancelled'):
            with self.subTest(status=status):
                self.assertIsNone(self._order(99999, status).stock_shortfall())

    def test_no_shortfall_when_it_cannot_be_checked(self):
        self.assertIsNone(self._order(99999, grade='').stock_shortfall())

    def test_the_dashboard_says_how_short(self):
        self._order(2500)
        self.client.force_login(self.staff)
        response = self.client.get(reverse('order_dashboard'))
        self.assertContains(response, 'Low stock:')
        self.assertContains(response, '<div>Needs 2,500 kg</div><div>Available 2,000 kg</div>')

    def test_the_dashboard_says_more_once_some_has_been_picked(self):
        order = self._order(2500, 'in_production')
        OrderCoilPick.objects.create(order=order, coil=self.coil, weight_allocated=1800)
        self.client.force_login(self.staff)
        response = self.client.get(reverse('order_dashboard'))
        self.assertContains(response, '<div>Needs 700 kg more</div><div>Available 200 kg</div>')

    def test_the_order_page_says_it_too(self):
        order = self._order(2500)
        self.client.force_login(self.staff)
        response = self.client.get(reverse('order_detail', args=[order.pk]))
        self.assertContains(response, 'Low stock:')
        self.assertContains(response, '<div>Needs 2,500 kg</div><div>Available 2,000 kg</div>')

    def test_no_badge_when_stock_is_enough(self):
        self._order(500)
        self.client.force_login(self.staff)
        self.assertNotContains(self.client.get(reverse('order_dashboard')), 'Low stock')


class InStockNoteTests(TestCase):
    """A confirmed order whose steel is in stock says so, with the amount: "In stock: 2,000 kg available"."""

    def setUp(self):
        self.customer = Customer.objects.create(name='In Stock Co')
        self.code = ProductCode.objects.create(item_code='INS1', grade='EN8D')
        AllowedCoilSpec.objects.create(product_code=self.code, size='1.200')
        Material.objects.create(quantity=2000, grade='EN8D', size='1.200')
        self.staff = User.objects.create_user('instock_staff', password='pw', is_staff=True)
        self.client.force_login(self.staff)

    def _order(self, quantity, status='confirmed', **fields):
        fields.setdefault('grade', 'EN8D')
        return Order.objects.create(customer=self.customer, product_code=self.code,
                                    quantity=quantity, status=status, **fields)

    def test_a_confirmed_order_with_enough_stock_says_how_much_is_in_stock(self):
        self._order(500)
        page = self.client.get(reverse('order_dashboard'))
        self.assertContains(page, 'In stock: 2,000 kg available')
        self.assertNotContains(page, 'Low stock')

    def test_the_order_page_says_it_too(self):
        order = self._order(500)
        self.assertContains(self.client.get(reverse('order_detail', args=[order.pk])), 'In stock: 2,000 kg available')

    def test_a_short_order_shows_the_low_stock_warning_and_no_in_stock_line(self):
        self._order(2500)
        page = self.client.get(reverse('order_dashboard'))
        self.assertContains(page, 'Low stock')
        self.assertNotContains(page, 'In stock:')

    def test_only_confirmed_and_in_production_orders_get_the_line(self):
        for status, expected in (('confirmed', True), ('in_production', True), ('pending', False),
                                 ('completed', False), ('cancelled', False)):
            with self.subTest(status=status):
                Order.objects.all().delete()
                self._order(500, status)
                page = self.client.get(reverse('order_dashboard'))
                if expected:
                    self.assertContains(page, 'In stock: 2,000 kg available')
                else:
                    self.assertNotContains(page, 'In stock:')

    def test_an_in_production_order_says_it_while_something_is_still_to_pick(self):
        order = self._order(500, 'in_production')
        OrderCoilPick.objects.create(order=order, coil=Material.objects.get(), weight_allocated=300)   # 1,700 left, 200 to pick
        self.assertContains(self.client.get(reverse('order_dashboard')), 'In stock: 1,700 kg available')
        self.assertContains(self.client.get(reverse('order_detail', args=[order.pk])), 'In stock: 1,700 kg available')

    def test_a_fully_picked_in_production_order_has_nothing_left_to_find_stock_for(self):
        order = self._order(500, 'in_production')
        OrderCoilPick.objects.create(order=order, coil=Material.objects.get(), weight_allocated=500)
        self.assertNotContains(self.client.get(reverse('order_dashboard')), 'In stock:')

    def test_a_short_in_production_order_shows_the_warning_not_the_line(self):
        order = self._order(2500, 'in_production')
        OrderCoilPick.objects.create(order=order, coil=Material.objects.get(), weight_allocated=1900)   # 100 in stock, 600 to pick
        page = self.client.get(reverse('order_dashboard'))
        self.assertContains(page, 'Low stock')
        self.assertNotContains(page, 'In stock:')

    def test_no_line_when_the_order_cannot_be_checked(self):
        self._order(500, grade='')
        self.assertNotContains(self.client.get(reverse('order_dashboard')), 'In stock:')


class StockOutlookTests(TestCase):
    """Order.stock_outlook(): what is free for an order once the accepted orders competing for the
    same coils have taken their share. Pending orders claim nothing."""

    def setUp(self):
        self.customer = Customer.objects.create(name='Outlook Co')
        self.code = ProductCode.objects.create(item_code='OUT1', grade='EN8D')
        AllowedCoilSpec.objects.create(product_code=self.code, size='1.200')
        self.coil = Material.objects.create(quantity=1000, grade='EN8D', size='1.200')

    def _order(self, quantity, status, **fields):
        fields.setdefault('product_code', self.code)
        fields.setdefault('grade', 'EN8D')
        return Order.objects.create(customer=self.customer, quantity=quantity, status=status, **fields)

    def test_confirmed_order_claims_its_whole_quantity(self):
        rival = self._order(300, 'confirmed')
        pending = self._order(900, 'pending')
        outlook = pending.stock_outlook()
        self.assertEqual(outlook['held'], Decimal('300'))
        self.assertEqual(outlook['free'], Decimal('700'))
        self.assertTrue(outlook['short'])
        self.assertEqual(outlook['rivals'], [(rival, Decimal('300'))])

    def test_pending_orders_claim_nothing(self):
        self._order(500, 'pending')
        outlook = self._order(900, 'pending').stock_outlook()
        self.assertEqual(outlook['held'], Decimal('0'))
        self.assertEqual(outlook['rivals'], [])
        self.assertFalse(outlook['short'])

    def test_in_production_order_claims_only_what_is_left_to_pick(self):
        """Its picked coils have already left the stock figure, so counting them again would double count."""
        rival = self._order(500, 'in_production')
        OrderCoilPick.objects.create(order=rival, coil=self.coil, weight_allocated=200)
        pending = self._order(100, 'pending')
        outlook = pending.stock_outlook()
        self.assertEqual(outlook['available'], Decimal('800'))
        self.assertEqual(outlook['held'], Decimal('300'))
        self.assertEqual(outlook['free'], Decimal('500'))

    def test_fully_picked_in_production_order_claims_nothing(self):
        rival = self._order(200, 'in_production')
        OrderCoilPick.objects.create(order=rival, coil=self.coil, weight_allocated=200)
        outlook = self._order(100, 'pending').stock_outlook()
        self.assertEqual(outlook['rivals'], [])

    def test_different_grade_does_not_compete(self):
        self._order(300, 'confirmed', grade='SAE1008')
        outlook = self._order(100, 'pending').stock_outlook()
        self.assertEqual(outlook['held'], Decimal('0'))

    def test_orders_using_different_coil_sizes_do_not_compete(self):
        other_code = ProductCode.objects.create(item_code='OUT2', grade='EN8D', product_type=ProductType.objects.create(name='Outlook Type 2', code='OT2'))
        AllowedCoilSpec.objects.create(product_code=other_code, size='3.000')
        self._order(300, 'confirmed', product_code=other_code)
        outlook = self._order(100, 'pending').stock_outlook()
        self.assertEqual(outlook['rivals'], [])

    def test_order_with_no_size_restriction_competes_with_any_size(self):
        no_specs = ProductCode.objects.create(item_code='OUT3', grade='EN8D', product_type=ProductType.objects.create(name='Outlook Type 3', code='OT3'))
        self._order(300, 'confirmed', product_code=no_specs)
        outlook = self._order(100, 'pending').stock_outlook()
        self.assertEqual(outlook['held'], Decimal('300'))

    def test_cannot_check_without_a_grade(self):
        self.assertIsNone(self._order(100, 'pending', grade='').stock_outlook())

    def test_dashboard_shows_what_is_free_and_who_holds_the_rest(self):
        rival = self._order(300, 'confirmed')
        self._order(900, 'pending')
        User.objects.create_user('outlook_staff', password='pw', is_staff=True)
        self.client.login(username='outlook_staff', password='pw')
        response = self.client.get(reverse('order_dashboard'))
        self.assertContains(response, 'Stock free for this order: 700 of 900 kg')
        self.assertContains(response, f'ORD-{rival.order_no:04d} (300 kg)')

    def test_dashboard_says_when_a_pending_order_cannot_be_checked(self):
        self._order(100, 'pending', grade='')
        User.objects.create_user('outlook_staff2', password='pw', is_staff=True)
        self.client.login(username='outlook_staff2', password='pw')
        self.assertContains(self.client.get(reverse('order_dashboard')), "can't check yet")

    def test_detail_page_links_the_holding_orders(self):
        rival = self._order(300, 'confirmed')
        pending = self._order(900, 'pending')
        User.objects.create_user('outlook_staff3', password='pw', is_staff=True)
        self.client.login(username='outlook_staff3', password='pw')
        response = self.client.get(reverse('order_detail', args=[pending.pk]))
        self.assertContains(response, 'Stock free for this order: 700 of 900 kg')
        self.assertContains(response, reverse('order_detail', args=[rival.pk]))

    def test_no_tag_when_stock_is_enough_and_nobody_competes(self):
        self._order(100, 'pending')
        User.objects.create_user('outlook_staff4', password='pw', is_staff=True)
        self.client.login(username='outlook_staff4', password='pw')
        self.assertNotContains(self.client.get(reverse('order_dashboard')), 'Stock free for this order')


class OrderConfirmStockWarningTests(TestCase):
    """Confirming an order checks raw material availability and warns —
    on-screen only, no email — if stock looks short."""

    def setUp(self):
        self.staff = User.objects.create_user('stock_staff', password='pw', is_staff=True)
        self.customer = Customer.objects.create(name='Confirm Stock Co')
        self.product_code = ProductCode.objects.create(item_code='Confirm Bar', grade='EN8D')
        AllowedCoilSpec.objects.create(product_code=self.product_code, size='1.200')

    def test_confirming_with_insufficient_stock_shows_warning(self):
        Material.objects.create(quantity=50, grade='EN8D', size='1.200')
        order = Order.objects.create(
            customer=self.customer, product_code=self.product_code, quantity=400, status='pending', grade='EN8D', rate_per_kg=Decimal('80'))
        self.client.force_login(self.staff)
        response = self.client.post(reverse('order_confirm', kwargs={'pk': order.pk}), follow=True)
        messages = [str(m) for m in response.context['messages']]
        self.assertTrue(any('looks short' in m for m in messages))

    def test_confirming_with_sufficient_stock_shows_no_warning(self):
        Material.objects.create(quantity=500, grade='EN8D', size='1.200')
        order = Order.objects.create(
            customer=self.customer, product_code=self.product_code, quantity=400, status='pending', grade='EN8D', rate_per_kg=Decimal('80'))
        self.client.force_login(self.staff)
        response = self.client.post(reverse('order_confirm', kwargs={'pk': order.pk}), follow=True)
        messages = [str(m) for m in response.context['messages']]
        self.assertFalse(any('looks short' in m for m in messages))

    def test_dashboard_shows_persistent_low_stock_badge(self):
        Material.objects.create(quantity=50, grade='EN8D', size='1.200')
        Order.objects.create(
            customer=self.customer, product_code=self.product_code, quantity=400, status='confirmed', grade='EN8D')
        self.client.force_login(self.staff)
        response = self.client.get(reverse('order_dashboard'))
        self.assertContains(response, 'Low stock')

    def test_dashboard_hides_badge_for_pending_orders(self):
        """The check is only actionable once an order is actually
        committed to production — a pending order hasn't been accepted yet."""
        Material.objects.create(quantity=50, grade='EN8D', size='1.200')
        Order.objects.create(
            customer=self.customer, product_code=self.product_code, quantity=400, status='pending', grade='EN8D', rate_per_kg=Decimal('80'))
        self.client.force_login(self.staff)
        response = self.client.get(reverse('order_dashboard'))
        self.assertNotContains(response, 'Low stock')

    def test_dashboard_hides_badge_when_stock_is_sufficient(self):
        Material.objects.create(quantity=500, grade='EN8D', size='1.200')
        Order.objects.create(
            customer=self.customer, product_code=self.product_code, quantity=400, status='confirmed', grade='EN8D')
        self.client.force_login(self.staff)
        response = self.client.get(reverse('order_dashboard'))
        self.assertNotContains(response, 'Low stock')


class OrderWorkflowTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user('staff', password='pw', is_staff=True)
        self.customer = Customer.objects.create(name='Acme Corp')

    def test_order_confirm_requires_product_type(self):
        order = Order.objects.create(customer=self.customer, quantity=100, status='pending')
        self.client.force_login(self.staff)
        self.client.post(reverse('order_confirm', kwargs={'pk': order.pk}))
        order.refresh_from_db()
        self.assertEqual(order.status, 'pending')

    def test_confirm_dispatch_reject_ignore_get_requests(self):
        """A bare GET must never confirm/dispatch/reject an order (CSRF via link/image)."""
        product_code = ProductCode.objects.create(item_code='Bar', grade='EN8D')
        order = Order.objects.create(
            customer=self.customer, quantity=100, status='pending', product_code=product_code, grade='EN8D')
        self.client.force_login(self.staff)

        self.client.get(reverse('order_confirm', kwargs={'pk': order.pk}))
        order.refresh_from_db()
        self.assertEqual(order.status, 'pending')

        order.status = 'in_production'
        order.save(update_fields=['status'])
        self.client.get(reverse('order_dispatch', kwargs={'pk': order.pk}))
        order.refresh_from_db()
        self.assertEqual(order.status, 'in_production')

        self.client.get(reverse('order_reject', kwargs={'pk': order.pk}))
        order.refresh_from_db()
        self.assertEqual(order.status, 'in_production')

        # the real POST path still works
        self.client.post(reverse('order_confirm', kwargs={'pk': order.pk}))
        order.refresh_from_db()
        self.assertEqual(order.status, 'in_production')  # already past 'confirmed', unaffected by re-confirm
        self.client.post(reverse('order_dispatch', kwargs={'pk': order.pk}))
        order.refresh_from_db()
        self.assertEqual(order.status, 'completed')

    def test_quote_token_regenerates_after_submission(self):
        old_token = self.customer.quote_token
        self.client.post(
            reverse('quote_form', kwargs={'token': old_token}),
            {'quantity': '250', **COMPANY_DETAILS},
        )
        self.customer.refresh_from_db()
        self.assertNotEqual(self.customer.quote_token, old_token)
        self.assertTrue(Order.objects.filter(customer=self.customer, status='pending').exists())

        response = self.client.get(reverse('quote_form', kwargs={'token': old_token}))
        self.assertEqual(response.status_code, 404)

    def test_quote_form_rejects_non_numeric_quantity(self):
        response = self.client.post(
            reverse('quote_form', kwargs={'token': self.customer.quote_token}),
            {'quantity': 'not-a-number'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Order.objects.filter(customer=self.customer).exists())

    def test_quote_form_saves_uploaded_purchase_order(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        with tempfile.TemporaryDirectory() as tmp_media_root:
            with override_settings(MEDIA_ROOT=tmp_media_root):
                po_file = SimpleUploadedFile('my_po.pdf', b'%PDF-1.4 fake po content', content_type='application/pdf')
                self.client.post(
                    reverse('quote_form', kwargs={'token': self.customer.quote_token}),
                    {'quantity': '250', 'purchase_order': po_file, **COMPANY_DETAILS},
                )
                order = Order.objects.get(customer=self.customer)
                self.assertTrue(order.purchase_order)
                self.assertIn('my_po', order.purchase_order.name)

    def test_quote_form_purchase_order_is_optional(self):
        self.client.post(
            reverse('quote_form', kwargs={'token': self.customer.quote_token}),
            {'quantity': '250', **COMPANY_DETAILS},
        )
        order = Order.objects.get(customer=self.customer)
        self.assertFalse(order.purchase_order)


class OrderDashboardTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user('dash_staff', password='pw', is_staff=True)

    def test_anonymous_request_redirects_to_admin_login(self):
        response = self.client.get(reverse('order_dashboard'))
        self.assertRedirects(response, f"{reverse('admin_login')}?next={reverse('order_dashboard')}")

    def test_non_staff_request_redirects_to_admin_login(self):
        User.objects.create_user('not_staff', password='pw')
        self.client.login(username='not_staff', password='pw')
        response = self.client.get(reverse('order_dashboard'))
        self.assertRedirects(response, f"{reverse('admin_login')}?next={reverse('order_dashboard')}")

    def test_staff_can_create_order_directly_as_confirmed(self):
        """Orders entered by staff (not via the customer quote form) skip
        straight to 'confirmed' — no review step needed for their own entry."""
        self.client.force_login(self.staff)
        response = self.client.post(reverse('order_dashboard'), {
            'name': 'New Dashboard Co', 'email': 'contact@newdash.co', 'quantity': '150', 'rate_per_kg': '80',
        })
        self.assertRedirects(response, reverse('order_dashboard'))
        order = Order.objects.get(customer__name='NEW DASHBOARD CO')
        self.assertEqual(order.status, 'confirmed')
        self.assertEqual(order.customer.email, 'contact@newdash.co')

    def test_company_name_is_stored_in_capitals(self):
        self.client.force_login(self.staff)
        self.client.post(reverse('order_dashboard'), {'name': 'sharma steel traders', 'quantity': '150', 'rate_per_kg': '80'})
        self.assertEqual(Order.objects.get().customer.name, 'SHARMA STEEL TRADERS')

    def test_manual_order_takes_its_code_from_product_type_and_grade(self):
        from materials.models import ProductType, ProductCode
        t = ProductType.objects.get_or_create(name='Flat Bright Bar', defaults={'code': 'FBX'})[0]
        code = ProductCode.objects.create(product_type=t, grade='EN8D')
        self.client.force_login(self.staff)
        self.client.post(reverse('order_dashboard'), {
            'name': 'Type Co', 'product_type': str(t.pk), 'grade': 'EN8D', 'quantity': '100', 'rate_per_kg': '80',
        })
        self.assertEqual(Order.objects.get().product_code, code)

    def test_manual_order_can_attach_a_drawing(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            self.client.force_login(self.staff)
            self.client.post(reverse('order_dashboard'), {
                'name': 'Drawing Co', 'quantity': '100', 'rate_per_kg': '80',
                'drawing_file': SimpleUploadedFile('part.pdf', b'%PDF-1.4 x', content_type='application/pdf'),
            })
            order = Order.objects.get()
            self.assertTrue(order.drawing_file.name.endswith('.pdf'))

    def test_manual_order_has_the_customer_forms_fields(self):
        self.client.force_login(self.staff)
        html = self.client.get(reverse('order_dashboard')).content.decode()
        for name in ('drawing_file', 'width_tol_from', 'thickness_tol_to', 'other_tolerances',
                     'bar_length', 'length_tol_from', 'coil_weight', 'purchase_order', 'delivery_date'):
            self.assertIn(f'name="{name}"', html)

    def test_manual_order_with_bar_needs_a_length_and_saves_tolerances(self):
        self.client.force_login(self.staff)
        bad = self.client.post(reverse('order_dashboard'), {'name': 'Bar Co', 'quantity': '100', 'delivery_form': 'bar', 'rate_per_kg': '80'})
        self.assertEqual(bad.status_code, 200)
        self.assertFalse(Order.objects.exists())
        self.client.post(reverse('order_dashboard'), {
            'name': 'Bar Co', 'quantity': '100', 'delivery_form': 'bar', 'bar_length': '3000', 'rate_per_kg': '80',
            'width_tol_from': '49.95', 'width_tol_to': '50.05',
        })
        order = Order.objects.get()
        self.assertEqual(order.bar_length, Decimal('3000'))
        self.assertEqual(order.width_tol_to, Decimal('50.05'))

    @override_settings(EMAIL_HOST_USER='x@y.z', PUBLIC_QUOTE_BASE_URL='https://example.test')
    def test_send_form_emails_the_link_with_no_quotation(self):
        from django.core import mail
        from materials.models import Customer, Quotation
        self.client.force_login(self.staff)
        response = self.client.post(reverse('send_order_form'), {'name': 'open co', 'email': 'a@b.co'})
        self.assertRedirects(response, reverse('order_dashboard'))
        customer = Customer.objects.get(name='OPEN CO')
        self.assertTrue(customer.open_order_link)
        self.assertFalse(Quotation.objects.exists())
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].attachments, [])
        self.assertIn(str(customer.quote_token), mail.outbox[0].body)

    def test_open_link_ignores_an_earlier_quotation_and_is_cleared_after_ordering(self):
        from materials.models import Customer, Quotation, QuotationLineItem
        customer = Customer.objects.create(name='OLD QUOTE CO', open_order_link=True)
        q = Quotation.objects.create(customer=customer, status='sent')
        QuotationLineItem.objects.create(quotation=q, description='Locked item', quantity=5, rate_per_kg=1)
        page = self.client.get(reverse('quote_form', kwargs={'token': customer.quote_token}))
        self.assertNotContains(page, 'Locked item')
        self.assertContains(page, 'name="grade"')
        self.client.post(reverse('quote_form', kwargs={'token': customer.quote_token}), {'quantity': '10', **COMPANY_DETAILS})
        customer.refresh_from_db()
        self.assertFalse(customer.open_order_link)

    def test_phone_box_starts_with_91_and_a_bare_prefix_saves_nothing(self):
        from materials.models import Customer
        self.client.force_login(self.staff)
        self.assertContains(self.client.get(reverse('order_dashboard')), 'value="+91 "')
        self.client.post(reverse('send_order_form'), {'name': 'No Phone Co', 'phone': '+91 '})
        self.assertEqual(Customer.objects.get(name='NO PHONE CO').phone, '')

    def test_free_form_customer_order_keeps_the_chosen_type_even_with_no_code(self):
        from materials.models import Customer, GradeOption, ProductType
        t = ProductType.objects.get_or_create(name='Flat Bright Bar', defaults={'code': 'FBX'})[0]
        GradeOption.objects.create(name='SAE1018')
        customer = Customer.objects.create(name='TYPE CO', open_order_link=True)
        url = reverse('quote_form', kwargs={'token': customer.quote_token})
        self.assertContains(self.client.get(url), '<option value="SAE1018">')
        self.client.post(url, {'product_type': str(t.pk), 'grade': 'ZZ9', 'quantity': '10', **COMPANY_DETAILS})
        order = Order.objects.get()
        self.assertIsNone(order.product_code)
        self.assertEqual(order.product_type_name(), 'Flat Bright Bar')

    def test_staff_can_edit_an_order_and_the_type_is_kept(self):
        from materials.models import Customer, ProductType
        t = ProductType.objects.get_or_create(name='Flat Bright Bar', defaults={'code': 'FBX'})[0]
        order = Order.objects.create(customer=Customer.objects.create(name='EDIT CO'), quantity=Decimal('10'), status='pending')
        self.client.force_login(self.staff)
        self.assertContains(self.client.get(reverse('order_detail', args=[order.pk])), 'Save changes')   # the form is on the details page
        response = self.client.post(reverse('order_detail', args=[order.pk]), {
            'product_type': str(t.pk), 'grade': 'en8d', 'quantity': '25', 'width': '50'})
        self.assertRedirects(response, reverse('order_detail', args=[order.pk]))
        order.refresh_from_db()
        self.assertEqual((order.quantity, order.grade, order.product_type), (Decimal('25'), 'EN8D', t))

    def test_editing_type_and_grade_moves_the_code_with_them(self):
        from materials.models import Customer, ProductCode, ProductType
        t = ProductType.objects.get_or_create(name='Flat Bright Bar', defaults={'code': 'FBX'})[0]
        old = ProductCode.objects.create(product_type=t, grade='EN8D')
        new = ProductCode.objects.create(product_type=t, grade='EN9')
        order = Order.objects.create(customer=Customer.objects.create(name='MOVE CO'), quantity=Decimal('10'),
                                     status='pending', product_type=t, product_code=old, grade='EN8D')
        self.client.force_login(self.staff)
        self.client.post(reverse('order_detail', args=[order.pk]), {
            'product_code': str(old.pk), 'product_type': str(t.pk), 'grade': 'EN9', 'quantity': '10'})
        order.refresh_from_db()
        self.assertEqual(order.product_code, new)

    def test_admin_order_gets_its_code_from_type_and_grade(self):
        from django.contrib.auth.models import User as U
        from materials.models import Customer, ProductCode, ProductType
        t = ProductType.objects.get_or_create(name='Flat Bright Bar', defaults={'code': 'FBX'})[0]
        code = ProductCode.objects.create(product_type=t, grade='EN8D')
        order = Order.objects.create(customer=Customer.objects.create(name='ADM CO'), quantity=Decimal('10'),
                                     status='pending', product_type=t, grade='EN8D')
        admin_user = U.objects.create_superuser('root', password='pw')
        self.client.force_login(admin_user)
        response = self.client.get(reverse('admin:materials_order_change', args=[order.pk]))
        self.assertContains(response, 'admin_follow_code.js')
        from materials.admin import OrderAdmin
        from django.contrib import admin as dj_admin
        OrderAdmin(Order, dj_admin.site).save_model(None, order, None, True)
        order.refresh_from_db()
        self.assertEqual(order.product_code, code)

    def test_lookup_returns_the_existing_codes_id(self):
        from materials.models import ProductCode, ProductType
        t = ProductType.objects.get_or_create(name='Flat Bright Bar', defaults={'code': 'FBX'})[0]
        code = ProductCode.objects.create(product_type=t, grade='EN8D')
        self.client.force_login(self.staff)
        data = self.client.get(reverse('product_code_lookup'), {'product_type': t.pk, 'grade': 'EN8D'}).json()
        self.assertEqual(data['id'], code.pk)

    def test_a_completed_order_cannot_be_edited(self):
        from materials.models import Customer
        order = Order.objects.create(customer=Customer.objects.create(name='DONE CO'), quantity=Decimal('10'), status='completed')
        self.client.force_login(self.staff)
        page = self.client.get(reverse('order_detail', args=[order.pk]))
        self.assertNotContains(page, 'Save changes')
        self.assertNotContains(page, 'id="edit-btn"')
        self.client.post(reverse('order_detail', args=[order.pk]), {'quantity': '99'})
        order.refresh_from_db()
        self.assertEqual(order.quantity, Decimal('10'))

    def test_edit_toggle_script_waits_for_the_page_to_load(self):
        # The cards the toggle hides come after the script in the page, so it must run on DOMContentLoaded;
        # run straight away it found nothing to hide and the Edit button did nothing.
        from materials.models import Customer
        order = Order.objects.create(customer=Customer.objects.create(name='JS CO'), quantity=Decimal('10'), status='pending')
        self.client.force_login(self.staff)
        html = self.client.get(reverse('order_detail', args=[order.pk])).content.decode()
        self.assertLess(html.index("addEventListener('DOMContentLoaded'"), html.index("getElementById('edit-form')"))
        self.assertIn('id="edit-btn"', html)
        self.assertIn('id="view-cards"', html)

    def test_the_old_edit_address_opens_the_details_page_in_edit_mode(self):
        from materials.models import Customer
        order = Order.objects.create(customer=Customer.objects.create(name='OLD URL CO'), quantity=Decimal('10'), status='pending')
        self.client.force_login(self.staff)
        response = self.client.get(reverse('order_edit', args=[order.pk]))
        self.assertRedirects(response, reverse('order_detail', args=[order.pk]) + '?edit=1')

    def test_a_bad_edit_reopens_the_form_and_leaves_the_order_alone(self):
        from materials.models import Customer
        order = Order.objects.create(customer=Customer.objects.create(name='BAD CO'), quantity=Decimal('10'), status='pending', grade='EN8D')
        self.client.force_login(self.staff)
        page = self.client.post(reverse('order_detail', args=[order.pk]), {'quantity': '', 'grade': 'ZZ9'})
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'id="edit-form"')
        self.assertNotContains(page, 'id="edit-form" hidden')
        order.refresh_from_db()
        self.assertEqual((order.quantity, order.grade), (Decimal('10'), 'EN8D'))

    def test_copied_link_gives_the_plain_order_form_even_after_a_quotation(self):
        from materials.models import Customer, Quotation, QuotationLineItem
        customer = Customer.objects.create(name='COPY CO')
        q = Quotation.objects.create(customer=customer, status='sent')
        QuotationLineItem.objects.create(quotation=q, description='Locked item', quantity=5, rate_per_kg=1)
        url = reverse('quote_form', kwargs={'token': customer.quote_token})
        self.assertContains(self.client.get(url), 'Locked item')            # the plain link follows the quotation
        self.assertNotContains(self.client.get(url + '?open=1'), 'Locked item')
        self.client.force_login(self.staff)
        self.assertContains(self.client.get(reverse('company_dashboard')), f'{url}?open=1')

    def test_manual_order_page_offers_product_types(self):
        from materials.models import ProductType
        ProductType.objects.get_or_create(name='Flat Bright Bar', defaults={'code': 'FBX'})[0]
        self.client.force_login(self.staff)
        response = self.client.get(reverse('order_dashboard'))
        self.assertContains(response, 'name="product_type"')
        self.assertContains(response, 'Flat Bright Bar')

    def test_grade_box_suggests_the_grade_list(self):
        from materials.models import GradeOption
        GradeOption.objects.create(name='SAE1008')
        self.client.force_login(self.staff)
        response = self.client.get(reverse('order_dashboard'))
        self.assertContains(response, 'list="grade-options"')
        self.assertContains(response, '<option value="SAE1008">')

    def test_missing_company_name_shows_error_instead_of_crashing(self):
        self.client.force_login(self.staff)
        response = self.client.post(reverse('order_dashboard'), {'quantity': '150', 'rate_per_kg': '80'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Company name is required.")
        self.assertFalse(Order.objects.exists())

    def test_missing_quantity_shows_form_error(self):
        self.client.force_login(self.staff)
        response = self.client.post(reverse('order_dashboard'), {'name': 'No Qty Co', 'rate_per_kg': '80'})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Order.objects.exists())


class CustomerAutocompleteTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user('autocomplete_staff', password='pw', is_staff=True)
        Customer.objects.create(name='Acme Traders', email='a@acme.com')
        Customer.objects.create(name='Beta Industries', email='b@beta.com')

    def test_anonymous_request_gets_empty_list(self):
        response = self.client.get(reverse('customer_autocomplete'), {'q': 'Acme'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    def test_empty_query_returns_nothing(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse('customer_autocomplete'))
        self.assertEqual(response.json(), [])

    def test_matches_by_partial_name(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse('customer_autocomplete'), {'q': 'acme'})
        names = [r['name'] for r in response.json()]
        self.assertEqual(names, ['Acme Traders'])


class CustomerOrderFormTests(TestCase):
    """The customer's order form: product code, grade, width and thickness come from the
    quote and are locked; each quoted item becomes its own order."""

    def setUp(self):
        self.customer = Customer.objects.create(name='Order Form Co', email='of@example.com')
        self.code_a = ProductCode.objects.create(item_code='CODE-A', grade='EN8D')
        self.code_b = ProductCode.objects.create(item_code='CODE-B', grade='SS304')
        self.quotation = Quotation.objects.create(customer=self.customer, status='sent')
        self.item_a = QuotationLineItem.objects.create(
            quotation=self.quotation, order=1, description='Bar A', product_code=self.code_a,
            grade='EN8D', width=Decimal('50'), thickness=Decimal('6'), quantity=Decimal('500'), rate_per_kg=90)
        self.item_b = QuotationLineItem.objects.create(
            quotation=self.quotation, order=2, description='Bar B', product_code=self.code_b,
            grade='SS304', width=Decimal('60.5'), thickness=Decimal('8'), quantity=Decimal('300'), rate_per_kg=120)
        self.url = reverse('quote_form', kwargs={'token': self.customer.quote_token})

    def _post_data(self, items=None, **overrides):
        items = items if items is not None else [self.item_a, self.item_b]
        data = {**COMPANY_DETAILS, 'item-TOTAL_FORMS': str(len(items)), 'item-INITIAL_FORMS': str(len(items)),
                'item-MIN_NUM_FORMS': '0', 'item-MAX_NUM_FORMS': '1000'}
        for index, item in enumerate(items):
            data[f'item-{index}-line_item'] = str(item.pk)
            data[f'item-{index}-quantity'] = str(item.quantity)
        data.update(overrides)
        return data

    def test_each_quoted_item_is_shown_with_its_code_grade_width_and_thickness_locked(self):
        html = self.client.get(self.url).content.decode()
        for text in ('CODE-A', 'EN8D', '50 mm', '6 mm', 'CODE-B', 'SS304', '60.5 mm', '8 mm', 'Bar A', 'Bar B'):
            with self.subTest(text=text):
                self.assertIn(text, html)
        for name in ('product_code', 'grade', 'width', 'thickness'):
            with self.subTest(field=name):
                self.assertNotIn(f'name="{name}"', html)
                self.assertNotIn(f'-{name}"', html)  # no item-N-product_code / -grade / -width / -thickness inputs either

    def test_each_item_shows_its_product_type(self):
        flat = ProductType.objects.get(name='Flat Bright Bar')
        square = ProductType.objects.get(name='Square Bright Bar')
        self.item_a.product_type = flat
        self.item_a.save()
        self.code_b.product_type = square   # item B has no type of its own: it is shown from its product code
        self.code_b.save()
        html = self.client.get(self.url).content.decode()
        self.assertIn('<b>Product type</b> Flat Bright Bar', html)
        self.assertIn('<b>Product type</b> Square Bright Bar', html)

    def test_the_product_code_is_shown_even_when_the_quote_line_has_none_stored(self):
        flat = ProductType.objects.get(name='Flat Bright Bar')
        code = ProductCode.objects.create(item_code='FBB009', product_type=flat, grade='EN8D')
        self.item_a.product_code = None
        self.item_a.product_type = flat
        self.item_a.save()
        html = self.client.get(self.url).content.decode()
        self.assertIn('<b>Product code</b> FBB009', html)
        self.client.post(self.url, self._post_data())
        self.assertEqual(Order.objects.filter(customer=self.customer).order_by('pk').first().product_code, code)

    def test_an_item_with_no_code_says_it_is_to_be_assigned(self):
        self.item_b.product_code = None
        self.item_b.grade = 'UNKNOWNGRADE'
        self.item_b.save()
        self.assertIn('<b>Product code</b> To be assigned', self.client.get(self.url).content.decode())

    def test_the_quantity_label_asks_for_kgs_only(self):
        self.assertIn('Required Quantity (kgs only)', self.client.get(self.url).content.decode())

    def test_quantity_is_prefilled_from_the_quote(self):
        html = self.client.get(self.url).content.decode()
        self.assertIn('value="500.000"', html)
        self.assertIn('value="300.000"', html)

    def test_submitting_creates_one_order_per_quoted_item_with_the_quoted_code_grade_and_dimensions(self):
        self.client.post(self.url, self._post_data())
        orders = Order.objects.filter(customer=self.customer).order_by('pk')
        self.assertEqual(orders.count(), 2)
        first, second = orders
        self.assertEqual((first.product_code, first.grade, first.width, first.thickness, first.quantity),
                         (self.code_a, 'EN8D', Decimal('50'), Decimal('6'), Decimal('500')))
        self.assertEqual((second.product_code, second.grade, second.width, second.thickness, second.quantity),
                         (self.code_b, 'SS304', Decimal('60.5'), Decimal('8'), Decimal('300')))
        self.assertTrue(all(o.status == 'pending' for o in orders))
        self.assertEqual((first.quotation_line, second.quotation_line), (self.item_a, self.item_b))   # each is priced by its quoted line

    def test_posted_code_grade_width_and_thickness_are_ignored(self):
        data = self._post_data(**{
            'item-0-product_code': str(self.code_b.pk), 'item-0-grade': 'HACKED', 'item-0-width': '9.999', 'item-0-thickness': '9.999',
            'product_code': str(self.code_b.pk), 'grade': 'HACKED', 'width': '9.999', 'thickness': '9.999',
        })
        self.client.post(self.url, data)
        first = Order.objects.filter(customer=self.customer).order_by('pk').first()
        self.assertEqual((first.product_code, first.grade, first.width, first.thickness),
                         (self.code_a, 'EN8D', Decimal('50'), Decimal('6')))

    def test_customer_can_change_quantity_and_add_details_per_item(self):
        data = self._post_data(**{'item-0-quantity': '650', 'item-0-end_usage': 'shafts',
                                  'item-1-frequency': 'monthly', 'item-1-delivery_form': 'coil', 'item-1-coil_weight': '1500'})
        self.client.post(self.url, data)
        first, second = Order.objects.filter(customer=self.customer).order_by('pk')
        self.assertEqual((first.quantity, first.end_usage), (Decimal('650'), 'shafts'))
        self.assertEqual((second.frequency, second.delivery_form), ('monthly', 'coil'))

    def test_an_item_with_no_catalogue_code_gets_none_and_one_matching_its_spec_is_matched(self):
        self.item_a.product_code = None
        self.item_a.save()
        self.item_b.grade = 'UNKNOWN'
        self.item_b.product_code = None
        self.item_b.save()
        self.client.post(self.url, self._post_data())
        first, second = Order.objects.filter(customer=self.customer).order_by('pk')
        self.assertEqual(first.product_code, self.code_a)   # matched from its grade at order time
        self.assertIsNone(second.product_code)              # no catalogue code: assigned at confirmation

    def test_quantity_is_required_for_every_item_and_nothing_is_created_on_error(self):
        token_before = self.customer.quote_token
        response = self.client.post(self.url, self._post_data(**{'item-1-quantity': ''}))
        self.assertContains(response, 'error-msg')
        self.assertEqual(Order.objects.filter(customer=self.customer).count(), 0)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.quote_token, token_before)  # a failed submission doesn't burn the link

    def test_an_out_of_date_or_tampered_form_is_rejected(self):
        other = Customer.objects.create(name='Someone Else')
        foreign_quote = Quotation.objects.create(customer=other, status='sent')
        foreign_item = QuotationLineItem.objects.create(
            quotation=foreign_quote, order=1, description='Not yours', quantity=1, rate_per_kg=1)
        cases = {
            'wrong item id': self._post_data(**{'item-1-line_item': str(foreign_item.pk)}),
            'items swapped': self._post_data(items=[self.item_b, self.item_a]),
            'item dropped': self._post_data(items=[self.item_a]),
            'blank forms': {'item-TOTAL_FORMS': '2', 'item-INITIAL_FORMS': '0',
                            'item-MIN_NUM_FORMS': '0', 'item-MAX_NUM_FORMS': '1000'},
        }
        for label, data in cases.items():
            with self.subTest(case=label):
                response = self.client.post(self.url, data)
                self.assertContains(response, 'error-msg')
                self.assertEqual(Order.objects.filter(customer=self.customer).count(), 0)

    def test_the_purchase_order_is_attached_to_every_order(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        with tempfile.TemporaryDirectory() as tmp, override_settings(MEDIA_ROOT=tmp):
            po = SimpleUploadedFile('one_po.pdf', b'%PDF-1.4 shared po', content_type='application/pdf')
            self.client.post(self.url, {**self._post_data(), 'purchase_order': po})
            orders = list(Order.objects.filter(customer=self.customer))
            self.assertEqual(len(orders), 2)
            for order in orders:
                with self.subTest(order=order.pk):
                    self.assertIn('one_po', order.purchase_order.name)
                    self.assertEqual(order.purchase_order.read(), b'%PDF-1.4 shared po')

    def test_submitting_converts_the_query_links_the_orders_and_burns_the_link(self):
        query = Query.objects.create(source='indiamart', company_name='Order Form Co',
                                     customer=self.customer, status='quote_sent')
        old_token = self.customer.quote_token
        self.client.post(self.url, self._post_data())
        query.refresh_from_db()
        self.customer.refresh_from_db()
        self.assertEqual(query.status, 'converted')
        self.assertTrue(all(o.source_query == query for o in Order.objects.filter(customer=self.customer)))
        self.assertNotEqual(self.customer.quote_token, old_token)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_the_latest_sent_quotation_is_used_and_drafts_are_ignored(self):
        newer = Quotation.objects.create(customer=self.customer, status='sent')
        QuotationLineItem.objects.create(quotation=newer, order=1, description='Newer bar', product_code=self.code_b,
                                         grade='SS304', width=Decimal('2.500'), quantity=Decimal('42'), rate_per_kg=1)
        draft = Quotation.objects.create(customer=self.customer, status='draft')
        QuotationLineItem.objects.create(quotation=draft, order=1, description='Draft bar', quantity=1, rate_per_kg=1)
        html = self.client.get(self.url).content.decode()
        self.assertIn('Newer bar', html)
        self.assertNotIn('Bar A', html)
        self.assertNotIn('Draft bar', html)

    def test_a_single_item_quote_shows_one_block_and_makes_one_order(self):
        single = Customer.objects.create(name='Single Co')
        quote = Quotation.objects.create(customer=single, status='sent')
        item = QuotationLineItem.objects.create(quotation=quote, order=1, description='Only bar',
                                                product_code=self.code_a, grade='EN8D', width=Decimal('50'), thickness=Decimal('6'),
                                                quantity=Decimal('100'), rate_per_kg=1)
        url = reverse('quote_form', kwargs={'token': single.quote_token})
        self.assertContains(self.client.get(url), 'Item 1', count=1)
        self.client.post(url, self._post_data(items=[item]))
        self.assertEqual(Order.objects.filter(customer=single).count(), 1)


class CustomerOrderFormWithoutAQuoteTests(TestCase):
    """An old link sent before quotes existed has nothing to read a code from:
    a single free-form order, still with no product-code dropdown."""

    def setUp(self):
        self.customer = Customer.objects.create(name='Old Link Co')
        self.url = reverse('quote_form', kwargs={'token': self.customer.quote_token})
        self.code = ProductCode.objects.create(item_code='CODE-X', grade='EN8D')

    def test_there_is_no_product_code_dropdown(self):
        html = self.client.get(self.url).content.decode()
        self.assertNotIn('name="product_code"', html)
        self.assertIn('name="grade"', html)
        self.assertIn('name="width"', html)
        self.assertIn('name="thickness"', html)

    def test_the_code_is_matched_from_the_grade_typed(self):
        self.client.post(self.url, {**COMPANY_DETAILS, 'quantity': '250', 'grade': 'en8d', 'width': '50', 'thickness': '6'})
        self.assertEqual(Order.objects.get(customer=self.customer).product_code, self.code)

    def test_the_form_has_a_product_type_choice_that_helps_match_the_code(self):
        flat = ProductType.objects.get(name='Flat Bright Bar')
        square = ProductType.objects.get(name='Square Bright Bar')
        flat_code = ProductCode.objects.create(item_code='FBB-X', product_type=flat, grade='SS304')
        ProductCode.objects.create(item_code='SQB-X', product_type=square, grade='SS304')   # same grade, other type
        html = self.client.get(self.url).content.decode()
        self.assertIn('name="product_type"', html)
        self.assertIn('Flat Bright Bar', html)
        self.client.post(self.url, {**COMPANY_DETAILS, 'quantity': '10', 'grade': 'ss304', 'product_type': str(flat.pk)})
        self.assertEqual(Order.objects.get(customer=self.customer).product_code, flat_code)

    def test_no_match_leaves_the_code_to_be_assigned_at_confirmation(self):
        self.client.post(self.url, {**COMPANY_DETAILS, 'quantity': '250', 'grade': 'EN9', 'width': '30', 'thickness': '3'})
        self.assertIsNone(Order.objects.get(customer=self.customer).product_code)

    def test_a_posted_product_type_is_ignored(self):
        other = ProductCode.objects.create(item_code='CODE-Y', grade='SS304')
        self.client.post(self.url, {**COMPANY_DETAILS, 'quantity': '250', 'product_code': str(other.pk)})
        self.assertIsNone(Order.objects.get(customer=self.customer).product_code)


class OrderFormPrefillFromQueryTests(TestCase):
    """What the customer already told the bot (end use, delivery form) is
    pre-filled on the order form instead of being asked again."""

    def setUp(self):
        self.customer = Customer.objects.create(name='Prefill Order Co')
        self.code = ProductCode.objects.create(item_code='CODE-P', grade='EN8D')
        quotation = Quotation.objects.create(customer=self.customer, status='sent')
        self.item = QuotationLineItem.objects.create(
            quotation=quotation, order=1, description='Bar', product_code=self.code,
            grade='EN8D', width=Decimal('50'), thickness=Decimal('6'), quantity=Decimal('500'), rate_per_kg=90)
        self.query = create_query(
            source='whatsapp', contact_phone='9123456780', company_name='Prefill Order Co',
            customer=self.customer, status='quote_sent', end_use='automotive shafts', delivery_form='Coil')
        self.url = reverse('quote_form', kwargs={'token': self.customer.quote_token})

    def _post(self, **overrides):
        data = {**COMPANY_DETAILS, 'item-TOTAL_FORMS': '1', 'item-INITIAL_FORMS': '1', 'item-MIN_NUM_FORMS': '0',
                'item-MAX_NUM_FORMS': '1000', 'item-0-line_item': str(self.item.pk), 'item-0-quantity': '500',
                'item-0-end_usage': 'automotive shafts', 'item-0-delivery_form': 'coil', 'item-0-coil_weight': '2000'}
        data.update(overrides)
        return self.client.post(self.url, data)

    def test_end_use_and_delivery_form_are_prefilled_on_each_quoted_item(self):
        html = self.client.get(self.url).content.decode()
        self.assertIn('value="automotive shafts"', html)
        self.assertIn('<option value="coil" selected>Coil</option>', html)
        self.assertNotIn('<option value="bar" selected>', html)

    def test_bar_is_prefilled_when_that_was_the_answer(self):
        self.query.items.update(delivery_form='Bar')
        self.assertIn('<option value="bar" selected>Bar</option>', self.client.get(self.url).content.decode())

    def test_submitting_unchanged_saves_the_prefilled_values_on_the_order(self):
        self._post()
        order = Order.objects.get(customer=self.customer)
        self.assertEqual((order.end_usage, order.delivery_form), ('automotive shafts', 'coil'))

    def test_the_customer_can_still_change_them(self):
        self._post(**{'item-0-end_usage': 'gear shafts', 'item-0-delivery_form': 'bar', 'item-0-bar_length': '3000'})
        order = Order.objects.get(customer=self.customer)
        self.assertEqual((order.end_usage, order.delivery_form), ('gear shafts', 'bar'))

    def test_nothing_is_prefilled_without_a_query(self):
        Query.objects.all().delete()
        html = self.client.get(self.url).content.decode()
        self.assertNotIn('value="automotive shafts"', html)
        self.assertNotIn('<option value="coil" selected>', html)

    def test_the_no_quote_fallback_form_is_prefilled_too(self):
        other = Customer.objects.create(name='No Quote Co')
        create_query(source='whatsapp', contact_phone='9000000001', customer=other,
                             status='quote_sent', end_use='structural', delivery_form='Bar')
        html = self.client.get(reverse('quote_form', kwargs={'token': other.quote_token})).content.decode()
        self.assertIn('value="structural"', html)
        self.assertRegex(html, r'<option value="bar"\s+selected>')  # hand-written markup pads the attribute


class OrderFormShowsTheProductTypeTests(TestCase):
    def test_the_quoted_items_product_type_is_shown_with_its_code_locked(self):
        customer = Customer.objects.create(name='Type Show Co')
        product_type = ProductType.objects.get(name='Cold Rolled Strip')
        code = ProductCode.objects.create(item_code='FW-1', product_type=product_type, grade='SS304')
        quotation = Quotation.objects.create(customer=customer, status='sent')
        QuotationLineItem.objects.create(quotation=quotation, order=1, description='Wire', product_type=product_type,
                                         product_code=code, grade='SS304', width=Decimal('2.000'),
                                         quantity=Decimal('100'), rate_per_kg=1)
        html = self.client.get(reverse('quote_form', kwargs={'token': customer.quote_token})).content.decode()
        self.assertIn('Product type', html)
        self.assertIn('Cold Rolled Strip', html)
        self.assertIn('FW-1', html)
        self.assertNotIn('name="item-0-product_type"', html)   # shown, not editable


class PublicQuoteFormCsrfTests(TestCase):
    """Tailscale Funnel forwards plain HTTP without X-Forwarded-Proto, while the
    browser's Origin is https:// — so unless the public origin is trusted, every
    customer submit on the order form is a 403 ("Origin checking failed")."""

    PUBLIC = 'https://mdw.tail2734e7.ts.net'

    def _post_like_funnel(self):
        from django.test import Client
        customer = Customer.objects.create(name='Funnel Co')
        client = Client(enforce_csrf_checks=True)
        url = reverse('quote_form', kwargs={'token': customer.quote_token})
        client.get(url, HTTP_HOST='mdw.tail2734e7.ts.net')   # sets the CSRF cookie
        token = client.cookies['csrftoken'].value
        return client.post(url, {'csrfmiddlewaretoken': token}, HTTP_HOST='mdw.tail2734e7.ts.net',
                           HTTP_ORIGIN=self.PUBLIC)

    def test_the_public_origin_is_trusted_automatically(self):
        from inventory.settings import trusted_csrf_origins
        self.assertEqual(trusted_csrf_origins('', self.PUBLIC + '/'), [self.PUBLIC])
        self.assertEqual(trusted_csrf_origins(f' https://a.example , {self.PUBLIC}', self.PUBLIC),
                         ['https://a.example', self.PUBLIC])   # no duplicate, blanks and spaces dropped
        self.assertEqual(trusted_csrf_origins('', ''), [])

    @override_settings(ALLOWED_HOSTS=['mdw.tail2734e7.ts.net'], CSRF_TRUSTED_ORIGINS=[])
    def test_without_the_trusted_origin_the_submit_is_a_403(self):
        self.assertEqual(self._post_like_funnel().status_code, 403)

    @override_settings(ALLOWED_HOSTS=['mdw.tail2734e7.ts.net'], CSRF_TRUSTED_ORIGINS=[PUBLIC])
    def test_with_the_trusted_origin_the_submit_gets_past_csrf(self):
        self.assertNotEqual(self._post_like_funnel().status_code, 403)


class OrderReceivedPageTests(TestCase):
    def test_the_confirmation_says_the_order_was_received_and_production_will_start(self):
        from django.template.loader import render_to_string
        html = render_to_string('materials/quote_submitted.html', {'customer': Customer(name='Rao Steel')})
        self.assertIn('Order Received!', html)
        self.assertIn('Your order has been received. Production will start shortly.', html)
        self.assertIn('Rao Steel', html)
        self.assertNotIn('under review', html)

    def test_the_order_form_is_called_an_order_form_with_a_place_order_button(self):
        customer = Customer.objects.create(name='Wording Co')
        html = self.client.get(reverse('quote_form', kwargs={'token': customer.quote_token})).content.decode()
        self.assertIn('<h1>Order Form</h1>', html)
        self.assertIn('Place Order →', html)
        self.assertNotIn('Quotation Request', html)
        self.assertNotIn('Submit Request', html)


class OrderDashboardShowsProductTypeTests(TestCase):
    def test_the_order_row_shows_the_product_type_under_the_code(self):
        staff = User.objects.create_user('dash_type_staff', password='pw', is_staff=True)
        self.client.force_login(staff)
        flat = ProductType.objects.get(name='Flat Bright Bar')
        code = ProductCode.objects.create(item_code='FBB009', product_type=flat, grade='EN8D')
        Order.objects.create(customer=Customer.objects.create(name='Row Co'), product_code=code, quantity=10, grade='EN8D')
        html = self.client.get(reverse('order_dashboard')).content.decode()
        self.assertIn('FBB009', html)
        self.assertIn('Flat Bright Bar', html)


@override_settings(EMAIL_HOST_USER='sender@example.com', DEFAULT_FROM_EMAIL='sender@example.com',
                   COMPANY_NAME='Matta Drawing Works', COMPANY_PHONE='111-222', COMPANY_EMAIL='co@example.com')
class OrderConfirmationEmailTests(TestCase):
    """Staff confirming an order emails the customer what was ordered."""

    def setUp(self):
        from django.core import mail
        self.mail = mail
        self.staff = User.objects.create_user('confirm_staff', password='pw', is_staff=True)
        self.client.force_login(self.staff)
        flat = ProductType.objects.get(name='Flat Bright Bar')
        self.code = ProductCode.objects.create(item_code='FBB009', product_type=flat, grade='EN8D')
        self.customer = Customer.objects.create(name='Confirm Co', email='buyer@example.com')

    def _order(self, **fields):
        defaults = dict(customer=self.customer, product_code=self.code, grade='EN8D', width=Decimal('50'),
                        thickness=Decimal('6.5'), quantity=Decimal('500'), status='pending', rate_per_kg=Decimal('80'))
        defaults.update(fields)
        return Order.objects.create(**defaults)

    def test_confirming_emails_the_customer_with_the_product_type_and_details(self):
        order = self._order(delivery_form='coil', delivery_date=datetime.date(2026, 11, 20))
        self.client.post(reverse('order_confirm', kwargs={'pk': order.pk}))
        order.refresh_from_db()
        self.assertEqual(order.status, 'confirmed')
        self.assertEqual(len(self.mail.outbox), 1)
        message = self.mail.outbox[0]
        self.assertEqual(message.to, ['buyer@example.com'])
        self.assertEqual(message.subject, 'Order confirmed — Matta Drawing Works')
        for text in ('Dear Confirm Co', 'Production will start shortly', 'Flat Bright Bar / EN8D / 50 x 6.5 mm — 500 kg',
                     'Product code: FBB009', 'Delivery form: Coil', 'Expected delivery: 20 Nov 2026', '111-222 or co@example.com'):
            with self.subTest(text=text):
                self.assertIn(text, message.body)

    def _pdf_text(self, message):
        attachment = message.attachments[0]
        self.assertEqual((attachment[0], attachment[2]), ('Order summary.pdf', 'application/pdf'))
        self.assertTrue(attachment[1].startswith(b'%PDF'))
        return attachment[1]

    def test_the_confirmation_email_carries_a_summary_pdf_of_what_was_ordered(self):
        import re
        from unittest.mock import patch as _patch
        from ..order_pdf import generate_order_summary_pdf
        order = self._order(delivery_form='bar', bar_length=Decimal('3000'), length_tol_from=Decimal('-5'), length_tol_to=Decimal('5'),
                            width_tol_from=Decimal('49.9'), width_tol_to=Decimal('50.1'), mechanical_properties='Tensile 700 MPa',
                            end_usage='gear shafts', delivery_date=datetime.date(2026, 11, 20))
        self.client.post(reverse('order_confirm', kwargs={'pk': order.pk}))
        message = self.mail.outbox[0]
        self.assertIn('A summary of your order is attached.', message.body)
        self._pdf_text(message)
        with _patch('reportlab.rl_config.pageCompression', 0):   # readable content streams
            pdf = generate_order_summary_pdf([order], self.customer, placed_at=order.created_at)
        text = b' '.join(re.findall(rb'\((.*?)\)\s*Tj', pdf)).decode('latin-1')
        for expected in ('ORDER SUMMARY', 'Confirm Co', 'Flat Bright Bar', 'FBB009', 'EN8D', '50 mm', '6.5 mm', '500 kg',
                         'Bar, 3000 mm long', '20 Nov 2026', 'Width 49.9 to 50.1 mm', 'Length -5 to 5 mm', 'Tensile 700 MPa',
                         'gear shafts', 'Not attached'):
            with self.subTest(expected=expected):
                self.assertIn(expected, text)

    def _text_of(self, order, **options):
        import re
        from unittest.mock import patch as _patch
        from ..order_pdf import generate_order_summary_pdf
        with _patch('reportlab.rl_config.pageCompression', 0):
            pdf = generate_order_summary_pdf([order], self.customer, **options)
        return b' '.join(re.findall(rb'\((.*?)\)\s*Tj', pdf)).decode('latin-1')

    def test_the_summary_pdf_is_the_complete_order_with_a_dash_where_nothing_was_entered(self):
        order = self._order()
        text = self._text_of(order, placed_at=order.created_at, confirmed_at=timezone.now())
        self.assertIn(f'ORD-{order.order_no:04d}', text)
        self.assertIn('Confirmed on', text)
        for label in ('Order no.', 'Status', 'Product type', 'Product code', 'Grade', 'Width', 'Thickness', 'Quantity', 'Delivery form',
                      'Expected delivery', 'Frequency', 'Tolerances', 'Mechanical properties', 'Processes', 'End usage', 'Mill make',
                      'Notes', 'Drawing', 'Purchase order'):
            with self.subTest(label=label):
                self.assertIn(label, text)
        self.assertNotIn('Dimensions (typed)', text)   # only older / staff-entered orders have it

    def test_the_summary_pdf_shows_the_quotation_and_the_gst_details_when_known(self):
        query = Query.objects.create(source='whatsapp', contact_phone='919876500070', company_name='Confirm Co',
                                     gst_number='22AAAAA0000A1Z5', gst_address='12 Industrial Area, Faridabad')
        quotation = Quotation.objects.create(customer=self.customer, source_query=query, status='sent')
        order = self._order(source_query=query)
        text = self._text_of(order, quotation=quotation)
        for expected in (quotation.formatted_no(), 'GST number', '22AAAAA0000A1Z5', '12 Industrial Area, Faridabad'):
            with self.subTest(expected=expected):
                self.assertIn(expected, text)

    def test_the_confirmation_email_pdf_is_stamped_and_quotes_the_source_quotation(self):
        import re
        from unittest.mock import patch as _patch
        query = Query.objects.create(source='whatsapp', contact_phone='919876500071', company_name='Confirm Co')
        quotation = Quotation.objects.create(customer=self.customer, source_query=query, status='sent')
        order = self._order(source_query=query)
        with _patch('reportlab.rl_config.pageCompression', 0):
            self.client.post(reverse('order_confirm', kwargs={'pk': order.pk}))
        pdf = self.mail.outbox[0].attachments[0][1]
        text = b' '.join(re.findall(rb'\((.*?)\)\s*Tj', pdf)).decode('latin-1')
        self.assertIn('Confirmed on', text)
        self.assertIn(quotation.formatted_no(), text)
        self.assertIn('Confirmed', text)   # the status row

    def test_nothing_is_emailed_to_us_when_an_order_is_placed(self):
        customer = Customer.objects.create(name='Place Mail Co', email='place@example.com')
        self.client.logout()
        self.client.post(reverse('quote_form', kwargs={'token': customer.quote_token}), {'quantity': '10', 'grade': 'EN8D', **COMPANY_DETAILS})
        self.assertEqual(len(self.mail.outbox), 0)   # the summary goes out when staff confirm, to the customer

    def test_the_staff_see_that_it_was_sent(self):
        order = self._order()
        response = self.client.post(reverse('order_confirm', kwargs={'pk': order.pk}), follow=True)
        self.assertContains(response, 'Confirmation email sent to buyer@example.com')

    def test_no_email_on_file_still_confirms_and_tells_staff(self):
        self.customer.email = ''
        self.customer.save()
        order = self._order()
        response = self.client.post(reverse('order_confirm', kwargs={'pk': order.pk}), follow=True)
        order.refresh_from_db()
        self.assertEqual(order.status, 'confirmed')
        self.assertEqual(len(self.mail.outbox), 0)
        self.assertContains(response, 'no confirmation email was sent')

    @patch('django.core.mail.EmailMessage.send', side_effect=OSError('smtp down'))
    def test_a_mail_failure_never_blocks_the_confirmation(self, _send):
        order = self._order()
        response = self.client.post(reverse('order_confirm', kwargs={'pk': order.pk}), follow=True)
        order.refresh_from_db()
        self.assertEqual(order.status, 'confirmed')
        self.assertContains(response, 'could not be sent')

    def test_an_order_that_cannot_be_confirmed_sends_nothing(self):
        order = self._order(product_code=None)
        self.client.post(reverse('order_confirm', kwargs={'pk': order.pk}))
        order.refresh_from_db()
        self.assertEqual(order.status, 'pending')
        self.assertEqual(len(self.mail.outbox), 0)

    def test_placing_an_order_on_the_quote_form_sends_no_email(self):
        customer = Customer.objects.create(name='Place Co', email='place@example.com')
        self.client.logout()
        self.client.post(reverse('quote_form', kwargs={'token': customer.quote_token}), {'quantity': '250', 'grade': 'EN8D', **COMPANY_DETAILS})
        self.assertEqual(Order.objects.filter(customer=customer).count(), 1)
        self.assertEqual(len(self.mail.outbox), 0)   # the email goes out when staff confirm


class OrderDrawingAndToleranceTests(TestCase):
    """The order form takes a drawing as an attachment (not typed text) and tolerances: a From and a To
    beside the width and the thickness, plus a box for any other tolerance."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        override = override_settings(MEDIA_ROOT=self._tmp.name)
        override.enable()
        self.addCleanup(override.disable)
        self.addCleanup(self._tmp.cleanup)
        self.customer = Customer.objects.create(name='Tol Co', email='tol@example.com')
        self.code = ProductCode.objects.create(item_code='FBB009', product_type=ProductType.objects.get(name='Flat Bright Bar'), grade='EN8D')
        quotation = Quotation.objects.create(customer=self.customer, status='sent')
        self.item = QuotationLineItem.objects.create(
            quotation=quotation, order=1, description='Flat bar', product_code=self.code, grade='EN8D',
            width=Decimal('50'), thickness=Decimal('6.5'), quantity=Decimal('500'), rate_per_kg=90)
        self.url = reverse('quote_form', kwargs={'token': self.customer.quote_token})

    def _data(self, **extra):
        data = {**COMPANY_DETAILS, 'item-TOTAL_FORMS': '1', 'item-INITIAL_FORMS': '1', 'item-MIN_NUM_FORMS': '0', 'item-MAX_NUM_FORMS': '1000',
                'item-0-line_item': str(self.item.pk), 'item-0-quantity': '500'}
        data.update(extra)
        return data

    def _pdf(self, name='drawing.pdf'):
        from django.core.files.uploadedfile import SimpleUploadedFile
        return SimpleUploadedFile(name, b'%PDF-1.4 a drawing', content_type='application/pdf')

    def test_the_form_has_an_attachment_box_and_tolerance_rows_instead_of_a_typed_drawing_box(self):
        html = self.client.get(self.url).content.decode()
        self.assertIn('name="item-0-drawing_file"', html)
        self.assertIn('type="file"', html)
        self.assertNotIn('drawing_dimensions', html)
        self.assertNotIn('Drawing / Dimensions', html)
        self.assertIn('Width <b>50 mm</b>', html)          # the value is already written ...
        self.assertIn('Thickness <b>6.5 mm</b>', html)
        for name in ('width_tol_from', 'width_tol_to', 'thickness_tol_from', 'thickness_tol_to', 'other_tolerances'):
            self.assertIn(f'name="item-0-{name}"', html)    # ... with a From and a To in front of it
        self.assertIn('Tolerance for anything else', html)

    def test_the_drawing_and_tolerances_are_saved_on_the_order(self):
        self.client.post(self.url, self._data(**{
            'item-0-drawing_file': self._pdf(), 'item-0-width_tol_from': '49.95', 'item-0-width_tol_to': '50.05',
            'item-0-thickness_tol_from': '-0.02', 'item-0-thickness_tol_to': '0.02', 'item-0-other_tolerances': 'Straightness 1 mm per metre'}))
        order = Order.objects.get(customer=self.customer)
        self.assertTrue(order.drawing_file.name.startswith('order_drawings/'))
        self.assertEqual(order.drawing_file.read()[:4], b'%PDF')
        self.assertEqual((order.width_tol_from, order.width_tol_to), (Decimal('49.95'), Decimal('50.05')))
        self.assertEqual((order.thickness_tol_from, order.thickness_tol_to), (Decimal('-0.02'), Decimal('0.02')))
        self.assertEqual(order.tolerance_lines(), ['Width 49.95 to 50.05 mm', 'Thickness -0.02 to 0.02 mm', 'Other: Straightness 1 mm per metre'])

    def test_everything_here_is_optional(self):
        self.client.post(self.url, self._data())
        order = Order.objects.get(customer=self.customer)
        self.assertFalse(order.drawing_file)
        self.assertEqual(order.tolerance_lines(), [])

    def test_a_half_filled_tolerance_still_reads_sensibly(self):
        self.client.post(self.url, self._data(**{'item-0-width_tol_to': '0.1'}))
        self.assertEqual(Order.objects.get(customer=self.customer).tolerance_lines(), ['Width … to 0.1 mm'])

    def test_a_file_type_that_could_run_in_a_browser_is_refused_and_the_link_is_not_burned(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        token = self.customer.quote_token
        response = self.client.post(self.url, self._data(**{'item-0-drawing_file': SimpleUploadedFile('x.html', b'<script>1</script>')}))
        self.assertContains(response, 'error-msg')
        self.assertEqual(Order.objects.count(), 0)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.quote_token, token)

    def test_a_drawing_over_the_size_limit_is_refused(self):
        with patch('materials.models.DRAWING_MAX_BYTES', 5):
            response = self.client.post(self.url, self._data(**{'item-0-drawing_file': self._pdf()}))
        self.assertContains(response, 'too large')
        self.assertEqual(Order.objects.count(), 0)

    def test_a_drawing_already_sent_on_whatsapp_is_used_when_none_is_attached(self):
        from django.core.files.base import ContentFile
        query = Query.objects.create(source='whatsapp', contact_phone='919876500020', customer=self.customer, status='quote_sent')
        QueryItem.objects.create(query=query).drawing.save('wa.pdf', ContentFile(b'%PDF whatsapp drawing'), save=True)
        html = self.client.get(self.url).content.decode()
        self.assertIn('Please attach the final dimension drawing.', html)
        self.assertNotIn('WhatsApp', html)   # the customer is just asked for the final drawing
        self.client.post(self.url, self._data())
        self.assertEqual(Order.objects.get(customer=self.customer).drawing_file.read(), b'%PDF whatsapp drawing')

    def test_a_newly_attached_drawing_replaces_the_whatsapp_one(self):
        from django.core.files.base import ContentFile
        query = Query.objects.create(source='whatsapp', contact_phone='919876500021', customer=self.customer, status='quote_sent')
        QueryItem.objects.create(query=query).drawing.save('wa.pdf', ContentFile(b'%PDF whatsapp drawing'), save=True)
        self.client.post(self.url, self._data(**{'item-0-drawing_file': self._pdf('new.pdf')}))
        self.assertEqual(Order.objects.get(customer=self.customer).drawing_file.read(), b'%PDF-1.4 a drawing')

    def test_the_form_without_a_quote_has_them_too(self):
        plain = Customer.objects.create(name='Plain Co')
        url = reverse('quote_form', kwargs={'token': plain.quote_token})
        html = self.client.get(url).content.decode()
        self.assertIn('name="drawing_file"', html)
        self.assertNotIn('drawing_dimensions', html)
        self.assertIn('name="width_tol_from"', html)
        self.assertIn('name="other_tolerances"', html)
        self.client.post(url, {**COMPANY_DETAILS, 'quantity': '10', 'grade': 'EN8D', 'width': '40', 'thickness': '4', 'drawing_file': self._pdf(),
                               'thickness_tol_from': '3.9', 'thickness_tol_to': '4.1'})
        order = Order.objects.get(customer=plain)
        self.assertTrue(order.drawing_file)
        self.assertEqual(order.tolerance_lines(), ['Thickness 3.9 to 4.1 mm'])

    def test_staff_see_the_drawing_and_tolerances_on_the_order(self):
        staff = User.objects.create_user('tol_staff', password='pw', is_staff=True)
        self.client.post(self.url, self._data(**{'item-0-drawing_file': self._pdf(), 'item-0-width_tol_from': '49.9', 'item-0-width_tol_to': '50.1'}))
        self.client.force_login(staff)
        order = Order.objects.get(customer=self.customer)
        html = self.client.get(reverse('order_detail', kwargs={'pk': order.pk})).content.decode()
        self.assertIn('Open the attached drawing', html)
        self.assertIn('Width 49.9 to 50.1 mm', html)

    @override_settings(EMAIL_HOST_USER='sender@example.com', DEFAULT_FROM_EMAIL='sender@example.com')
    def test_the_confirmation_email_mentions_them(self):
        from django.core import mail
        staff = User.objects.create_user('tol_staff2', password='pw', is_staff=True)
        self.client.post(self.url, self._data(**{'item-0-drawing_file': self._pdf(), 'item-0-width_tol_from': '49.9', 'item-0-width_tol_to': '50.1'}))
        order = Order.objects.get(customer=self.customer)
        self.client.force_login(staff)
        self.client.post(reverse('order_confirm', kwargs={'pk': order.pk}))
        body = mail.outbox[0].body
        self.assertIn('Tolerance: Width 49.9 to 50.1 mm', body)
        self.assertIn('Drawing: received', body)


class BarLengthAndCoilWeightTests(TestCase):
    """Bar delivery asks for the length (with a tolerance); coil delivery asks for an approximate weight."""

    def setUp(self):
        self.customer = Customer.objects.create(name='Delivery Co', email='d@example.com')
        self.code = ProductCode.objects.create(item_code='FBB009', product_type=ProductType.objects.get(name='Flat Bright Bar'), grade='EN8D')
        quotation = Quotation.objects.create(customer=self.customer, status='sent')
        self.items = [QuotationLineItem.objects.create(
            quotation=quotation, order=n, description=f'Bar {n}', product_code=self.code, grade='EN8D',
            width=Decimal('50'), thickness=Decimal('6'), quantity=Decimal('500'), rate_per_kg=90) for n in (1, 2)]
        self.url = reverse('quote_form', kwargs={'token': self.customer.quote_token})

    def _data(self, **extra):
        data = {**COMPANY_DETAILS, 'item-TOTAL_FORMS': '2', 'item-INITIAL_FORMS': '2', 'item-MIN_NUM_FORMS': '0', 'item-MAX_NUM_FORMS': '1000'}
        for n, item in enumerate(self.items):
            data[f'item-{n}-line_item'] = str(item.pk)
            data[f'item-{n}-quantity'] = '500'
        data.update(extra)
        return data

    def _orders(self):
        return list(Order.objects.filter(customer=self.customer).order_by('pk'))

    def test_the_form_has_both_blocks_per_item_and_shows_the_one_for_the_chosen_form(self):
        html = self.client.get(self.url).content.decode()
        for n in (0, 1):
            for name in ('bar_length', 'length_tol_from', 'length_tol_to', 'coil_weight'):
                self.assertIn(f'name="item-{n}-{name}"', html)
        self.assertIn('Length (mm) *', html)
        self.assertIn('Approx. Coil Weight (kg) *', html)
        self.assertIn('data-for="bar" hidden', html)    # nothing chosen yet: both hidden until a choice
        self.assertIn('data-for="coil" hidden', html)
        self.assertIn('<noscript>', html)               # and visible if the browser has no JavaScript

    def test_a_form_opened_with_bar_chosen_shows_the_length_block(self):
        create_query(source='whatsapp', contact_phone='919876500050', customer=self.customer, status='quote_sent', delivery_form='Bar')
        html = self.client.get(self.url).content.decode()
        # the query's one product prefills the first quoted line (Bar): its length block is open, the second line's is not
        self.assertEqual(html.count('data-for="bar" hidden'), 1)
        self.assertEqual(html.count('data-for="coil" hidden'), 2)

    def test_a_bar_needs_its_length_and_keeps_the_length_tolerance(self):
        self.client.post(self.url, self._data(**{'item-0-delivery_form': 'bar', 'item-0-bar_length': '3000',
                                                  'item-0-length_tol_from': '-0', 'item-0-length_tol_to': '25'}))
        first = self._orders()[0]
        self.assertEqual((first.delivery_form, first.bar_length, first.length_tol_to), ('bar', Decimal('3000'), Decimal('25')))
        self.assertIsNone(first.coil_weight)
        self.assertEqual(first.delivery_detail_text(), 'Bar, 3000 mm long')
        self.assertIn('Length 0 to 25 mm', first.tolerance_lines())

    def test_a_coil_needs_its_approximate_weight(self):
        self.client.post(self.url, self._data(**{'item-1-delivery_form': 'coil', 'item-1-coil_weight': '1800.5'}))
        second = self._orders()[1]
        self.assertEqual((second.delivery_form, second.coil_weight), ('coil', Decimal('1800.5')))
        self.assertIsNone(second.bar_length)
        self.assertEqual(second.delivery_detail_text(), 'Coil, approx. 1800.5 kg')

    def test_choosing_a_form_without_what_goes_with_it_is_refused_and_says_which_item(self):
        token = self.customer.quote_token
        response = self.client.post(self.url, self._data(**{'item-1-delivery_form': 'bar'}))
        self.assertContains(response, 'Item 2: Please enter the bar length in mm.')
        response = self.client.post(self.url, self._data(**{'item-0-delivery_form': 'coil'}))
        self.assertContains(response, 'Item 1: Please enter the approximate coil weight in kg.')
        self.assertEqual(Order.objects.count(), 0)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.quote_token, token)   # the link is not used up

    def test_zero_is_refused(self):
        response = self.client.post(self.url, self._data(**{'item-0-delivery_form': 'bar', 'item-0-bar_length': '0'}))
        self.assertContains(response, 'must be more than zero')

    def test_no_delivery_form_asks_for_nothing_and_stray_values_are_dropped(self):
        self.client.post(self.url, self._data(**{'item-0-bar_length': '3000', 'item-0-coil_weight': '900'}))
        first = self._orders()[0]
        self.assertEqual((first.delivery_form, first.bar_length, first.coil_weight), ('', None, None))

    def test_switching_the_choice_drops_the_other_values(self):
        self.client.post(self.url, self._data(**{'item-0-delivery_form': 'coil', 'item-0-coil_weight': '900',
                                                  'item-0-bar_length': '3000', 'item-0-length_tol_to': '10'}))
        first = self._orders()[0]
        self.assertEqual((first.coil_weight, first.bar_length, first.length_tol_to), (Decimal('900'), None, None))

    def test_the_form_without_a_quote_asks_the_same_things(self):
        plain = Customer.objects.create(name='Plain Delivery Co')
        url = reverse('quote_form', kwargs={'token': plain.quote_token})
        html = self.client.get(url).content.decode()
        for name in ('bar_length', 'length_tol_from', 'length_tol_to', 'coil_weight'):
            self.assertIn(f'name="{name}"', html)
        response = self.client.post(url, {**COMPANY_DETAILS, 'quantity': '10', 'grade': 'EN8D', 'delivery_form': 'bar'})
        self.assertContains(response, 'Please enter the bar length in mm.')
        self.client.post(url, {**COMPANY_DETAILS, 'quantity': '10', 'grade': 'EN8D', 'delivery_form': 'coil', 'coil_weight': '700'})
        self.assertEqual(Order.objects.get(customer=plain).coil_weight, Decimal('700'))

    def test_staff_see_it_in_the_order_details_and_the_confirmation_email(self):
        from django.core import mail
        staff = User.objects.create_user('delivery_staff', password='pw', is_staff=True)
        self.client.post(self.url, self._data(**{'item-0-delivery_form': 'bar', 'item-0-bar_length': '3000', 'item-0-length_tol_from': '-5', 'item-0-length_tol_to': '5',
                                                  'item-1-delivery_form': 'coil', 'item-1-coil_weight': '1200'}))
        self.client.force_login(staff)
        orders = self._orders()
        html = self.client.get(reverse('order_detail', kwargs={'pk': orders[0].pk})).content.decode()
        self.assertIn('Bar, 3000 mm long', html)
        self.assertIn('Coil, approx. 1200 kg', self.client.get(reverse('order_detail', kwargs={'pk': orders[1].pk})).content.decode())
        with override_settings(EMAIL_HOST_USER='s@example.com', DEFAULT_FROM_EMAIL='s@example.com'):
            self.client.post(reverse('order_confirm', kwargs={'pk': self._orders()[0].pk}))
        body = mail.outbox[0].body
        self.assertIn('Delivery form: Bar, 3000 mm long', body)
        self.assertIn('Length -5 to 5 mm', body)

    def test_a_script_shows_and_hides_the_blocks(self):
        import shutil
        import subprocess
        import tempfile
        if not shutil.which('node'):
            self.skipTest('node is not installed')
        html = self.client.get(self.url).content.decode()
        script = re.findall(r'<script>(.*?)</script>', html, re.S)[-1]
        harness = """
          const blocks = ['bar', 'coil'].map(f => ({dataset: {for: f}, hidden: true,
            querySelectorAll: () => [{disabled: false}], querySelector: () => ({required: false})}));
          const select = {value: 'bar', closest: () => ({querySelectorAll: () => blocks}), addEventListener: (e, fn) => { select.onchange = fn; }};
          global.document = {querySelectorAll: (q) => q.startsWith('select') ? [select] : []};
          %s
          const out = [blocks.map(b => b.hidden)];
          select.value = 'coil'; select.onchange();
          out.push(blocks.map(b => b.hidden));
          select.value = ''; select.onchange();
          out.push(blocks.map(b => b.hidden));
          console.log(JSON.stringify(out));
        """ % script
        with tempfile.NamedTemporaryFile('w', suffix='.js', delete=False) as handle:
            handle.write(harness)
        result = subprocess.run(['node', handle.name], capture_output=True, text=True, timeout=20)
        os.unlink(handle.name)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), '[[false,true],[true,false],[true,true]]')   # bar, coil, nothing


class OrderDetailPageTests(TestCase):
    """Clicking an order opens the whole order, like a query does."""

    def setUp(self):
        self.staff = User.objects.create_user('detail_staff', password='pw', is_staff=True)
        self.client.force_login(self.staff)
        self.customer = Customer.objects.create(name='Detail Co', email='detail@example.com', phone='9990001111')
        flat = ProductType.objects.get(name='Flat Bright Bar')
        self.code = ProductCode.objects.create(item_code='FBB009', product_type=flat, grade='EN8D')
        self.query = Query.objects.create(source='whatsapp', contact_phone='919876500060', company_name='Detail Co', customer=self.customer)
        quotation = Quotation.objects.create(customer=self.customer, source_query=self.query, status='sent')
        self.quotation = quotation
        self.order = Order.objects.create(
            customer=self.customer, source_query=self.query, product_code=self.code, grade='EN8D', width=Decimal('50'),
            thickness=Decimal('6.5'), quantity=Decimal('500'), status='pending', rate_per_kg=Decimal('80'), delivery_form='bar', bar_length=Decimal('3000'),
            length_tol_from=Decimal('-5'), length_tol_to=Decimal('5'), width_tol_from=Decimal('49.9'), width_tol_to=Decimal('50.1'),
            other_tolerances='Straightness 1 mm/m', delivery_date=datetime.date(2026, 11, 20), frequency='monthly',
            mechanical_properties='Tensile 700 MPa', processes='Drilling', end_usage='gear shafts', mill_make='Tata', notes='Call first')
        self.url = reverse('order_detail', kwargs={'pk': self.order.pk})

    def test_the_page_shows_the_whole_order(self):
        html = self.client.get(self.url).content.decode()
        for text in ('Detail Co', 'detail@example.com', '9990001111', f'ORD-{self.order.order_no:04d}', 'Pending', 'Flat Bright Bar', 'FBB009',
                     'EN8D', '50 mm', '6.5 mm', 'Width 49.9 to 50.1 mm', 'Length -5 to 5 mm', 'Other: Straightness 1 mm/m', '500 kg',
                     'Bar, 3000 mm long', '20 Nov 2026', 'Monthly', 'Tensile 700 MPa', 'Drilling', 'gear shafts', 'Tata', 'Call first',
                     'No coils picked yet'):
            with self.subTest(text=text):
                self.assertIn(text, html)

    def test_it_links_to_the_query_and_the_quotation(self):
        html = self.client.get(self.url).content.decode()
        self.assertIn(reverse('query_detail', kwargs={'pk': self.query.pk}), html)
        self.assertIn(reverse('quotation_pdf', kwargs={'pk': self.quotation.pk}), html)

    def test_attachments_are_links_only_when_they_exist(self):
        from django.core.files.base import ContentFile
        html = self.client.get(self.url).content.decode()
        self.assertEqual(html.count('Not attached'), 2)
        with tempfile.TemporaryDirectory() as tmp, override_settings(MEDIA_ROOT=tmp):
            self.order.drawing_file.save('d.pdf', ContentFile(b'%PDF'), save=False)
            self.order.purchase_order.save('po.pdf', ContentFile(b'%PDF'), save=True)
            html = self.client.get(self.url).content.decode()
        self.assertIn('Open the attached drawing', html)
        self.assertIn('Open the purchase order', html)

    def test_actions_follow_the_status(self):
        confirm = reverse('order_confirm', kwargs={'pk': self.order.pk})
        self.assertIn(confirm, self.client.get(self.url).content.decode())   # pending: confirm / reject
        self.client.post(confirm)
        html = self.client.get(self.url).content.decode()
        self.assertNotIn(confirm, html)
        self.assertIn('Confirmed', html)
        Order.objects.filter(pk=self.order.pk).update(status='in_production')
        self.assertIn(reverse('order_dispatch', kwargs={'pk': self.order.pk}), self.client.get(self.url).content.decode())

    def test_an_order_without_a_product_code_says_why_it_cannot_be_confirmed(self):
        Order.objects.filter(pk=self.order.pk).update(product_code=None)
        self.assertIn("can't be confirmed yet", self.client.get(self.url).content.decode())

    def test_picked_coils_are_listed(self):
        coil = Material.objects.create(grade='EN8D', quantity=Decimal('900'))
        OrderCoilPick.objects.create(order=self.order, coil=coil, weight_allocated=Decimal('500'))
        html = self.client.get(self.url).content.decode()
        self.assertIn(coil.formatted_coil(), html)
        self.assertIn('500 / 500 kg picked', html)
        self.assertIn('Fulfilled', html)

    def test_the_list_links_to_it_and_no_longer_expands_in_place(self):
        html = self.client.get(reverse('order_dashboard')).content.decode()
        self.assertEqual(html.count(f'href="{self.url}"'), 3)   # order number, customer name, Details button
        self.assertNotIn('toggleDetail', html)
        self.assertNotIn('detail-row', html.split('<tbody>', 2)[1] if '<tbody>' in html else html)

    def test_a_missing_order_is_a_404_and_anonymous_users_are_sent_to_log_in(self):
        self.assertEqual(self.client.get(reverse('order_detail', kwargs={'pk': 99999})).status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302)


class OrderConfirmationWhatsAppTests(TestCase):
    """Confirming an order also texts the company's number the approved template with the portal link."""

    def setUp(self):
        self.client.force_login(User.objects.create_user('wa_confirm_staff', password='pw', is_staff=True))
        flat = ProductType.objects.get(name='Flat Bright Bar')
        code = ProductCode.objects.create(item_code='FBB009', product_type=flat, grade='EN8D')
        self.customer = Customer.objects.create(name='Text Co', phone='+91 98765 43210')
        self.order = Order.objects.create(customer=self.customer, product_code=code, grade='EN8D', width=Decimal('50'),
                                          thickness=Decimal('6.5'), quantity=Decimal('500'), status='pending', rate_per_kg=Decimal('80'))

    def _confirm(self):
        return self.client.post(reverse('order_confirm', kwargs={'pk': self.order.pk}))

    @patch('materials.views.whatsapp._send_whatsapp_template_message')
    def test_sends_the_template_with_name_product_and_portal_link(self, send):
        self._confirm()
        (phone, template), kwargs = send.call_args.args, send.call_args.kwargs
        self.assertEqual((phone, template), ('919876543210', 'matta_order_confirmed'))
        name, product, link = kwargs['body_params']
        self.assertEqual((name, product), ('Text Co', 'Flat Bright Bar / EN8D / 50 x 6.5 mm'))
        self.assertTrue(link.endswith(f'/portal/{self.customer.portal_token}/'))

    @patch('materials.views.whatsapp._send_whatsapp_template_message')
    def test_a_bare_ten_digit_number_gets_the_country_code(self, send):
        self.customer.phone = '98765-43210'
        self.customer.save()
        self._confirm()
        self.assertEqual(send.call_args.args[0], '919876543210')

    @patch('materials.views.whatsapp._send_whatsapp_template_message')
    def test_no_phone_sends_nothing_but_the_order_is_still_confirmed(self, send):
        self.customer.phone = ''
        self.customer.save()
        self._confirm()
        send.assert_not_called()
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, 'confirmed')

    def test_a_failed_send_warns_staff_and_the_order_is_still_confirmed(self):
        from ..views.whatsapp import WhatsAppSendError
        with patch('materials.views.whatsapp._send_whatsapp_template_message', side_effect=WhatsAppSendError('nope')):
            response = self._confirm()
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, 'confirmed')
        self.assertIn('WhatsApp confirmation could not be sent', ' '.join(str(m) for m in get_messages(response.wsgi_request)))


class OrderPriceTests(TestCase):
    """An order needs a price before it can be confirmed; the quoted line's rate wins over a typed one."""

    def setUp(self):
        self.staff = User.objects.create_user('price_staff', password='pw', is_staff=True)
        self.client.force_login(self.staff)
        self.customer = Customer.objects.create(name='Price Co', email='price@example.com')
        flat = ProductType.objects.get(name='Flat Bright Bar')
        self.code = ProductCode.objects.create(item_code='FBB009', product_type=flat, grade='EN8D')

    def _order(self, **fields):
        data = dict(customer=self.customer, product_code=self.code, grade='EN8D', width=Decimal('50'),
                    thickness=Decimal('6.5'), quantity=Decimal('500'), status='pending')
        data.update(fields)
        return Order.objects.create(**data)

    def test_confirming_an_order_with_no_price_is_refused(self):
        order = self._order()
        response = self.client.post(reverse('order_confirm', kwargs={'pk': order.pk}), follow=True)
        order.refresh_from_db()
        self.assertEqual(order.status, 'pending')
        self.assertTrue(any('no price' in str(m) for m in response.context['messages']))

    def test_an_order_with_a_rate_confirms(self):
        order = self._order(rate_per_kg=Decimal('80'))
        self.client.post(reverse('order_confirm', kwargs={'pk': order.pk}))
        order.refresh_from_db()
        self.assertEqual(order.status, 'confirmed')

    def test_the_quoted_line_rate_wins_over_a_typed_rate(self):
        quote = Quotation.objects.create(customer=self.customer, status='sent')
        line = QuotationLineItem.objects.create(quotation=quote, description='Flat bar', grade='EN8D', quantity=Decimal('500'),
                                                rate_per_kg=Decimal('90'), discount_pct=Decimal('5'))
        order = self._order(rate_per_kg=Decimal('70'), quotation_line=line)
        self.assertEqual(order.price(), (Decimal('90'), Decimal('5')))

    def test_a_manual_order_without_a_rate_creates_nothing(self):
        response = self.client.post(reverse('order_dashboard'), {'name': 'No Rate Co', 'quantity': '150'})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Order.objects.exists())
        self.assertEqual(response.context['error'], 'This field is required.')


class CompanyDetailsOnOrderFormTests(TestCase):
    """A company that has never ordered gives its GST number and address (and email, phone) on the order form;
    one that has ordered before is not asked again."""

    def setUp(self):
        self.customer = Customer.objects.create(name='Details Co')
        self.url = reverse('quote_form', kwargs={'token': self.customer.quote_token})

    def _order_data(self, **extra):
        return {'quantity': '250', 'grade': 'EN8D', **extra}

    def test_new_company_is_asked_for_its_details_and_a_company_with_an_order_is_not(self):
        self.assertContains(self.client.get(self.url), 'Your company details')
        Order.objects.create(customer=self.customer, quantity=Decimal('10'), status='completed')
        self.assertNotContains(self.client.get(self.url), 'Your company details')

    def test_new_company_without_a_valid_gst_number_creates_no_order(self):
        for gst in ('', 'NOTAGST'):
            with self.subTest(gst=gst):
                response = self.client.post(self.url, self._order_data(**{'company-gst_number': gst,
                                                                          'company-gst_address': '12 Mill Road'}))
                self.assertContains(response, 'error-msg')
                self.assertFalse(Order.objects.filter(customer=self.customer).exists())

    def test_new_company_with_details_orders_and_saves_them_on_the_customer(self):
        self.client.post(self.url, self._order_data(**{
            'company-gst_number': '27abcde1234f1z5', 'company-gst_address': ' 12 Mill Road ',
            'company-email': 'buyer@details.example', 'company-phone': '9876543210'}))
        self.assertEqual(Order.objects.filter(customer=self.customer).count(), 1)
        self.customer.refresh_from_db()
        self.assertEqual((self.customer.gst_number, self.customer.gst_address, self.customer.email, self.customer.phone),
                         ('27ABCDE1234F1Z5', '12 Mill Road', 'buyer@details.example', '9876543210'))

    def test_existing_company_is_not_asked_and_its_details_are_unchanged(self):
        self.customer.gst_number = '29AAAAA0000A1Z5'
        self.customer.gst_address = 'Old Address 1'
        self.customer.save()
        Order.objects.create(customer=self.customer, quantity=Decimal('10'), status='completed')
        self.client.post(self.url, self._order_data())
        self.assertEqual(Order.objects.filter(customer=self.customer).count(), 2)
        self.customer.refresh_from_db()
        self.assertEqual((self.customer.gst_number, self.customer.gst_address), ('29AAAAA0000A1Z5', 'Old Address 1'))

    def test_new_company_form_is_prefilled_from_the_query_gst_details(self):
        Query.objects.create(source='whatsapp', customer=self.customer, status='quote_sent',
                             gst_number='27PREFL1234F1Z5', gst_address='Prefill Street 9')
        response = self.client.get(self.url)
        self.assertContains(response, '27PREFL1234F1Z5')
        self.assertContains(response, 'Prefill Street 9')
