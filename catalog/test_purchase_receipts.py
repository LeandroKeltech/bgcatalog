import uuid
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .finance import group_purchases, ledger_summary, record_cash, record_purchase_receipt, record_sale
from .models import BoardGame, CashEntry, CustomerQuote, Sale, StockReservation


@override_settings(STORAGES={'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'}})
class PurchaseReceiptTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='receipts-admin', is_staff=True)
        self.user.groups.add(Group.objects.get_or_create(name='admin')[0])
        self.client.force_login(self.user)
        self.game = BoardGame.objects.create(name='First game', stock_quantity=10, sale_price=30)
        self.quote = CustomerQuote.objects.create(expires_at=timezone.now() + timedelta(days=1))
        self.url = reverse('receive_payment')

    def sale(self, price='30.00', *, quote=True, **kwargs):
        reservation = None
        if quote:
            reservation = StockReservation.objects.create(
                game=self.game, customer_quote=self.quote, quantity=1, status='confirmed',
                customer_name='Buyer', customer_email='buyer@example.com', session_key='checkout',
            )
        values = dict(game=self.game, quantity=1, unit_price=Decimal(price),
                      customer_name='Buyer', reference='', sale_date=timezone.localdate(),
                      deduct_stock=False, request_id=uuid.uuid4(), reservation=reservation, actor=self.user)
        values.update(kwargs)
        return record_sale(**values)

    def receive(self, sales, amount=None, **kwargs):
        total = sum((Sale.objects.get(pk=sale.pk).outstanding for sale in sales), Decimal('0'))
        values = dict(sale_ids=[sale.pk for sale in sales], amount=total if amount is None else Decimal(amount),
                      expected_total=total, holder='business', date=timezone.localdate(), method='bank',
                      reference='Received transfer', notes='Purchase payment', request_id=uuid.uuid4(), actor=self.user)
        values.update(kwargs)
        return record_purchase_receipt(**values)

    def confirmation(self, sales):
        response = self.client.get(self.url, {'sale': [sale.pk for sale in sales]})
        self.assertEqual(response.status_code, 200)
        return response, {
            'selection': response.context['form']['selection'].value(),
            'request_id': response.context['form']['request_id'].value(),
            'amount': str(response.context['total']), 'holder': 'partner', 'method': 'bank',
            'date': str(timezone.localdate()), 'reference': 'Bank reference', 'notes': '',
        }

    def test_purchase_payment_prefills_all_confirmed_checkout_items(self):
        first, second, free = self.sale(), self.sale('20'), self.sale('0')
        StockReservation.objects.filter(pk=first.reservation_id).update(quote_group=uuid.uuid4())
        StockReservation.objects.filter(pk=second.reservation_id).update(quote_group=uuid.uuid4())
        response, payload = self.confirmation([first])
        self.assertEqual(response.context['form']['amount'].value(), Decimal('50'))
        self.assertFalse(response.context['bulk'])
        self.assertEqual(len(response.context['purchases'][0]['sales']), 3)
        self.assertNotIn('kind', response.context['form'].fields)
        self.assertEqual(self.client.post(self.url, payload).status_code, 302)
        self.assertEqual(CashEntry.objects.count(), 2)
        self.assertEqual(Sale.objects.get(pk=first.pk).outstanding, 0)
        self.assertEqual(Sale.objects.get(pk=second.pk).outstanding, 0)
        self.assertFalse(free.entries.exists())
        self.assertEqual(ledger_summary()['owed_by_partner'], Decimal('25'))
        for entry in CashEntry.objects.all():
            self.assertEqual((entry.holder, entry.method, entry.recorded_by), ('partner', 'bank', self.user))
        self.game.refresh_from_db()
        self.assertEqual(self.game.stock_quantity, 10)

    def test_partial_payment_allocates_oldest_sale_first_to_the_cent(self):
        newer = self.sale('20.01')
        older = self.sale('30.02', sale_date=timezone.localdate() - timedelta(days=1))
        self.receive([newer, older], '35.03')
        self.assertEqual(Sale.objects.get(pk=older.pk).outstanding, 0)
        self.assertEqual(Sale.objects.get(pk=newer.pk).outstanding, Decimal('15'))
        self.assertEqual(ledger_summary()['receipts'], Decimal('35.03'))
        self.assertEqual(ledger_summary()['partner_share'], Decimal('17.52'))

    def test_prefilled_balance_skips_existing_payments(self):
        first, second = self.sale(), self.sale('20')
        self.receive([first], '10')
        response, payload = self.confirmation([second])
        self.assertEqual(response.context['form']['amount'].value(), Decimal('40'))
        payload['amount'] = '15'
        self.assertEqual(self.client.post(self.url, payload).status_code, 302)
        self.assertEqual(Sale.objects.get(pk=first.pk).outstanding, Decimal('5'))
        self.assertEqual(Sale.objects.get(pk=second.pk).outstanding, Decimal('20'))

    def test_paid_and_free_lines_are_skipped_even_with_later_sale_dates(self):
        paid = self.sale('10')
        self.receive([paid])
        free = self.sale('0')
        old_date = timezone.localdate() - timedelta(days=1)
        unpaid = self.sale('20', sale_date=old_date)
        self.receive([paid, free, unpaid], date=old_date)
        self.assertEqual(CashEntry.objects.count(), 2)
        self.assertEqual(Sale.objects.get(pk=unpaid.pk).outstanding, 0)

    def test_bulk_settles_separate_purchases_with_one_confirmation(self):
        first, second = self.sale(), self.sale('20', quote=False)
        response, payload = self.confirmation([first, second])
        self.assertTrue(response.context['bulk'])
        self.assertEqual(response.context['form']['amount'].field.widget.input_type, 'hidden')
        self.assertEqual(self.client.post(self.url, payload).status_code, 302)
        self.assertEqual(CashEntry.objects.count(), 2)
        self.assertEqual(ledger_summary()['receipts'], Decimal('50'))

    def test_bulk_rejects_modified_total(self):
        first, second = self.sale(), self.sale('20', quote=False)
        _, payload = self.confirmation([first, second])
        payload['amount'] = '1'
        response = self.client.post(self.url, payload)
        self.assertContains(response, 'Bulk payments must settle the full selected balance.')
        self.assertFalse(CashEntry.objects.exists())

    def test_selecting_two_lines_of_same_purchase_does_not_duplicate_total(self):
        first, second = self.sale(), self.sale('20')
        response, _ = self.confirmation([first, second, first])
        self.assertEqual(response.context['total'], Decimal('50'))
        self.assertFalse(response.context['bulk'])

    def test_repeated_confirmation_never_collects_twice(self):
        first, second = self.sale(), self.sale('20')
        _, payload = self.confirmation([first])
        payload['amount'] = '35'
        self.assertEqual(self.client.post(self.url, payload).status_code, 302)
        # Another legitimate payment happens before the original form is retried.
        self.receive([second], '5')
        self.assertEqual(self.client.post(self.url, payload).status_code, 302)
        self.assertEqual(CashEntry.objects.count(), 3)
        self.assertEqual(ledger_summary()['receipts'], Decimal('40'))

    def test_stale_confirmation_rejects_all_selected_payments(self):
        first, second = self.sale(), self.sale('20', quote=False)
        _, payload = self.confirmation([first, second])
        record_cash(sale=first, kind='receipt', amount=Decimal('5'), holder='business',
                    date=timezone.localdate(), method='cash', reference='', notes='', request_id=uuid.uuid4(), actor=self.user)
        response = self.client.post(self.url, payload)
        self.assertContains(response, 'outstanding balance changed')
        self.assertEqual(CashEntry.objects.count(), 1)
        self.assertEqual(Sale.objects.get(pk=second.pk).outstanding, Decimal('20'))

    def test_invalid_payments_are_atomic(self):
        first = self.sale(sale_date=timezone.localdate() - timedelta(days=1))
        second = self.sale('20')
        for amount in ('0', '-1', '50.01'):
            with self.assertRaises(ValueError):
                self.receive([first, second], amount)
        with self.assertRaises(ValueError):
            self.receive([first, second], date=timezone.localdate() - timedelta(days=1))
        self.assertFalse(CashEntry.objects.exists())

    def test_sale_detail_links_full_purchase_and_prefills_individual_balance(self):
        first, second = self.sale(), self.sale('20')
        response = self.client.get(reverse('sale_detail', args=[first.pk]))
        self.assertContains(response, 'Receive €50.00')
        self.assertEqual(response.context['form']['amount'].value(), Decimal('30'))
        self.assertEqual(response.context['purchase']['outstanding'], Decimal('50'))

    def test_dashboard_groups_checkout_and_keeps_paid_filter_and_search(self):
        first, second = self.sale(), self.sale('20')
        Sale.objects.filter(pk=second.pk).update(game_name='Distinctive second game')
        paid = self.sale('10', quote=False)
        self.receive([paid])
        response = self.client.get(reverse('finance_dashboard'), {'q': 'Distinctive'})
        self.assertEqual(len(response.context['purchases']), 1)
        self.assertEqual(len(response.context['purchases'][0]['sales']), 2)
        self.assertContains(response, 'Receive €50.00')
        self.assertContains(response, 'Select Buyer for bulk receipt')
        response = self.client.get(reverse('finance_dashboard'), {'status': 'paid'})
        self.assertEqual([p['sale'].pk for p in response.context['purchases']], [paid.pk])
        response = self.client.get(reverse('finance_dashboard'), {'status': 'all'})
        self.assertEqual(len(response.context['purchases']), 2)

    def test_purchase_is_not_split_across_pages(self):
        for _ in range(25):
            self.sale('1')
        response = self.client.get(reverse('finance_dashboard'))
        self.assertEqual(response.context['page_obj'].paginator.count, 1)
        self.assertEqual(len(response.context['purchases'][0]['sales']), 25)

    def test_same_customer_does_not_merge_independent_sales(self):
        first, second = self.sale(quote=False), self.sale(quote=False)
        response, _ = self.confirmation([first])
        self.assertEqual(response.context['total'], Decimal('30'))
        purchases = group_purchases(Sale.objects.select_related('reservation').prefetch_related('entries'))
        self.assertEqual(len(purchases), 2)

    def test_legacy_promotion_bundle_is_grouped_without_checkout(self):
        first, second = self.sale(), self.sale('20')
        StockReservation.objects.update(customer_quote=None, quote_group=uuid.uuid4())
        response, _ = self.confirmation([first])
        self.assertEqual(response.context['total'], Decimal('50'))
        self.assertEqual(len(response.context['purchases']), 1)

    def test_paid_purchase_cannot_be_received_again_with_new_form(self):
        sale = self.sale()
        self.receive([sale])
        self.assertRedirects(self.client.get(self.url, {'sale': sale.pk}), reverse('finance_dashboard'))
        self.assertEqual(CashEntry.objects.count(), 1)

    def test_invalid_or_tampered_selection_creates_no_entries(self):
        sale = self.sale()
        _, payload = self.confirmation([sale])
        payload['selection'] += 'tampered'
        self.assertEqual(self.client.post(self.url, payload).status_code, 400)
        self.assertEqual(self.client.get(self.url, {'sale': 'invalid'}).status_code, 400)
        self.assertRedirects(self.client.get(self.url), reverse('finance_dashboard'))
        self.assertRedirects(self.client.get(self.url, {'sale': 999999}), reverse('finance_dashboard'))
        self.assertFalse(CashEntry.objects.exists())

    def test_payment_forms_reject_future_dates_and_overpayments(self):
        sale = self.sale()
        _, payload = self.confirmation([sale])
        payload['date'] = str(timezone.localdate() + timedelta(days=1))
        self.assertContains(self.client.post(self.url, payload), 'today or an earlier date')
        payload['date'] = str(timezone.localdate())
        payload['amount'] = '30.01'
        self.assertContains(self.client.post(self.url, payload), 'no more than €30.00')
        self.assertFalse(CashEntry.objects.exists())

    def test_receipt_requires_admin_group_and_csrf(self):
        sale = self.sale()
        _, payload = self.confirmation([sale])
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        self.assertEqual(csrf_client.post(self.url, payload).status_code, 403)
        self.user.groups.clear()
        self.assertEqual(self.client.get(self.url, {'sale': sale.pk}).status_code, 403)
        self.assertEqual(self.client.post(self.url, payload).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.post(self.url, payload).status_code, 302)
        self.assertFalse(CashEntry.objects.exists())
