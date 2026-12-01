from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .finance import reactivate_reservation
from .models import BoardGame, CustomerQuote, Sale, StockReservation


@override_settings(STORAGES={
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class ReservationReactivationTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_user('reactivation-admin')
        self.admin.groups.add(Group.objects.get(name='admin'))
        self.client.force_login(self.admin)
        self.expired_at = timezone.now() - timedelta(days=1)
        self.quote = CustomerQuote.objects.create(expires_at=self.expired_at, snapshot={'total': '45.00'})
        self.games = [BoardGame.objects.create(name=f'Expired game {i}', stock_quantity=1, sale_price=30)
                      for i in range(3)]
        self.reservations = [self.reservation(game=game, customer_quote=self.quote) for game in self.games]
        self.url = reverse('reactivate_reservation', args=[self.reservations[0].pk])

    def reservation(self, **overrides):
        values = dict(game=self.games[0], quantity=1, quoted_unit_price=Decimal('15'),
                      status='expired', expires_at=self.expired_at,
                      customer_name='Buyer', customer_email='buyer@example.com', session_key='test')
        values.update(overrides)
        return StockReservation.objects.create(**values)

    def test_expired_list_shows_button_and_review_get_does_not_change_stock(self):
        response = self.client.get(reverse('reservation_management'), {'status': 'expired'})
        self.assertContains(response, self.url)
        response = self.client.get(self.url)
        self.assertContains(response, 'All items in this order will be reactivated together')
        for game in self.games:
            self.assertContains(response, game.name)
        self.assertEqual(self.quote.reservations.filter(status='expired').count(), 3)
        self.assertEqual([game.available_quantity for game in self.games], [1, 1, 1])

    def test_reactivation_restores_entire_order_and_preserves_prices_and_history(self):
        original_dates = [r.reserved_at for r in self.reservations]
        started = timezone.now()
        self.assertRedirects(self.client.post(self.url), reverse('reservation_management'))
        self.quote.refresh_from_db()
        self.assertTrue(self.quote.is_active)
        self.assertGreaterEqual(self.quote.expires_at, started + timedelta(hours=24))
        self.assertLessEqual(self.quote.expires_at, timezone.now() + timedelta(hours=24))
        for index, reservation in enumerate(self.quote.reservations.order_by('pk')):
            self.assertEqual(reservation.status, 'active')
            self.assertEqual(reservation.expires_at, self.quote.expires_at)
            self.assertEqual(reservation.quoted_unit_price, Decimal('15'))
            self.assertEqual(reservation.reserved_at, original_dates[index])
            self.assertIn(f'by admin #{self.admin.pk}', reservation.admin_notes)
        self.assertEqual(self.quote.snapshot, {'total': '45.00'})
        self.assertEqual([game.available_quantity for game in self.games], [0, 0, 0])
        self.assertEqual(list(BoardGame.objects.values_list('stock_quantity', flat=True)), [1, 1, 1])
        self.assertEqual(StockReservation.objects.count(), 3)
        self.assertEqual(CustomerQuote.objects.count(), 1)
        self.assertFalse(Sale.objects.exists())
        response = self.client.get(reverse('reservation_management'))
        self.assertNotContains(response, self.url)

    def test_competing_reservation_prevents_all_three_items_from_reactivating(self):
        self.reservation(game=self.games[-1], status='active', expires_at=timezone.now() + timedelta(hours=1))
        response = self.client.post(self.url)
        self.assertContains(response, 'No items were reactivated', status_code=400)
        self.assertEqual(self.quote.reservations.filter(status='expired').count(), 3)
        self.quote.refresh_from_db()
        self.assertEqual(self.quote.expires_at, self.expired_at)

    def test_sold_game_prevents_reactivation_of_order(self):
        BoardGame.objects.filter(pk=self.games[-1].pk).update(is_sold=True)
        self.assertEqual(self.client.post(self.url).status_code, 400)
        self.assertEqual(self.quote.reservations.filter(status='expired').count(), 3)

    def test_split_price_lines_require_combined_stock(self):
        self.reservation(game=self.games[0], customer_quote=self.quote, quoted_unit_price=0)
        with self.assertRaisesMessage(ValueError, 'Not enough available stock'):
            reactivate_reservation(self.reservations[0].pk)
        self.assertEqual(self.quote.reservations.filter(status='expired').count(), 4)

    def test_cancelled_confirmed_or_unexpired_items_block_the_complete_order(self):
        for status in ('cancelled', 'confirmed', 'active'):
            StockReservation.objects.filter(pk=self.reservations[-1].pk).update(
                status=status, expires_at=timezone.now() + timedelta(hours=1) if status == 'active' else self.expired_at,
            )
            with self.subTest(status=status), self.assertRaisesMessage(ValueError, 'Only fully expired'):
                reactivate_reservation(self.reservations[0].pk)
            self.assertEqual(self.quote.reservations.filter(status='expired').count(), 2)

    def test_active_status_with_elapsed_expiry_can_be_reactivated(self):
        self.quote.reservations.update(status='active')
        reactivate_reservation(self.reservations[0].pk, minutes=60)
        self.quote.refresh_from_db()
        self.assertTrue(self.quote.is_active)
        self.assertLessEqual(self.quote.expires_at, timezone.now() + timedelta(hours=1))

    def test_repeated_post_does_not_extend_or_duplicate_reactivated_order(self):
        self.client.post(self.url)
        self.quote.refresh_from_db()
        expires_at = self.quote.expires_at
        self.assertEqual(self.client.post(self.url).status_code, 400)
        self.quote.refresh_from_db()
        self.assertEqual(self.quote.expires_at, expires_at)
        self.assertEqual(StockReservation.objects.count(), 3)

    def test_invalid_duration_is_rejected_without_changing_reservations(self):
        for minutes in ('invalid', '1.5', '0', '-1', '1441'):
            with self.subTest(minutes=minutes):
                response = self.client.post(self.url, {'minutes': minutes})
                self.assertContains(response, 'between 1 and 1440 minutes', status_code=400)
                self.assertEqual(self.quote.reservations.filter(status='expired').count(), 3)

    def test_standalone_and_legacy_promotion_reservations_remain_supported(self):
        game = BoardGame.objects.create(name='Legacy stock', stock_quantity=3, sale_price=10)
        group = uuid4()
        first = self.reservation(game=game, quote_group=group)
        second = self.reservation(game=game, quote_group=group)
        standalone = self.reservation(game=game)
        self.assertEqual(len(reactivate_reservation(first.pk)), 2)
        second.refresh_from_db()
        self.assertEqual(second.status, 'active')
        standalone.refresh_from_db()
        self.assertEqual(standalone.status, 'expired')
        self.assertEqual(len(reactivate_reservation(standalone.pk)), 1)
        self.assertEqual(game.available_quantity, 0)

    def test_post_requires_csrf_even_for_admin(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        self.assertEqual(client.post(self.url).status_code, 403)
        self.assertEqual(self.quote.reservations.filter(status='expired').count(), 3)
