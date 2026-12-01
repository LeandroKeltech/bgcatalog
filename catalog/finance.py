"""Atomic inventory sales and a cash-based, 50/50 partner ledger."""

from decimal import Decimal, ROUND_HALF_UP
from datetime import timedelta
import uuid

from django.db import transaction
from django.db.models import Sum, Q
from django.utils import timezone

from .models import BoardGame, CashEntry, CustomerQuote, FinanceAccount, PartnerTransfer, Sale, StockReservation

ZERO = Decimal('0.00')


def purchase_key(sale):
    """Use checkout identity, never a customer's name, to group a purchase."""
    if sale.reservation_id:
        if sale.reservation.customer_quote_id:
            return ('quote', sale.reservation.customer_quote_id)
        if sale.reservation.quote_group:
            return ('bundle', sale.reservation.quote_group)
    return ('sale', sale.pk)


def purchase_sales(sale):
    key, value = purchase_key(sale)
    sales = Sale.objects.select_related('reservation').prefetch_related('entries')
    if key == 'quote':
        return sales.filter(reservation__customer_quote_id=value)
    if key == 'bundle':
        return sales.filter(reservation__quote_group=value)
    return sales.filter(pk=value)


def group_purchases(sales):
    purchases = {}
    for sale in sales:
        key = purchase_key(sale)
        if key not in purchases:
            purchases[key] = {'sale': sale, 'sales': [], 'total': ZERO, 'received': ZERO, 'outstanding': ZERO}
        purchase = purchases[key]
        purchase['sales'].append(sale)
        purchase['total'] += sale.total
        purchase['received'] += sale.received
        purchase['outstanding'] += sale.outstanding
    return list(purchases.values())


def lock_ledger():
    account, _ = FinanceAccount.objects.get_or_create(name='main')
    return FinanceAccount.objects.select_for_update().get(pk=account.pk)


def ledger_summary():
    totals = CashEntry.objects.aggregate(
        receipts=Sum('amount', filter=Q(kind='receipt')),
        refunds=Sum('amount', filter=Q(kind='refund')),
        partner_receipts=Sum('amount', filter=Q(kind='receipt', holder='partner')),
        partner_refunds=Sum('amount', filter=Q(kind='refund', holder='partner')),
    )
    receipts, refunds = totals['receipts'] or ZERO, totals['refunds'] or ZERO
    net = receipts - refunds
    partner_share = (net / Decimal('2')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    held = (totals['partner_receipts'] or ZERO) - (totals['partner_refunds'] or ZERO)
    transfers = PartnerTransfer.objects.aggregate(
        paid=Sum('amount', filter=Q(direction='to_partner')),
        returned=Sum('amount', filter=Q(direction='from_partner')),
    )
    paid = (transfers['paid'] or ZERO) - (transfers['returned'] or ZERO)
    balance = partner_share - held - paid
    return {
        'receipts': receipts, 'refunds': refunds, 'net_received': net,
        'partner_share': partner_share, 'business_share': net - partner_share,
        'partner_held': held, 'partner_transferred': paid, 'partner_balance': balance,
        'owed_to_partner': max(balance, ZERO), 'owed_by_partner': max(-balance, ZERO),
    }


@transaction.atomic
def record_sale(*, game, quantity, unit_price, customer_name, reference, sale_date,
                deduct_stock, request_id, actor=None, reservation=None):
    lock_ledger()
    existing = Sale.objects.filter(request_id=request_id).first()
    if existing:
        return existing
    game = BoardGame.objects.select_for_update().get(pk=game.pk)
    if deduct_stock:
        if game.is_sold or quantity > game.available_quantity:
            raise ValueError('Not enough unreserved stock. For a historical sale, clear "Deduct from current stock".')
        game.stock_quantity -= quantity
        game.is_sold = game.stock_quantity == 0
        game.save()
    sale = Sale(game=game, game_name=game.name, quantity=quantity, unit_price=unit_price,
                customer_name=customer_name, reference=reference, sale_date=sale_date,
                stock_deducted=deduct_stock, request_id=request_id, recorded_by=actor,
                reservation=reservation)
    sale.full_clean()
    sale.save()
    return sale


@transaction.atomic
def confirm_reserved_sale(reservation_id, actor=None):
    lock_ledger()
    games, reservations = lock_reservation_group(reservation_id)
    if any(r.status != 'active' or r.expires_at <= timezone.now() for r in reservations):
        raise ValueError('Only active, unexpired reservations can be confirmed.')
    needed = {}
    for reservation in reservations:
        needed[reservation.game_id] = needed.get(reservation.game_id, 0) + reservation.quantity
    for game_id, quantity in needed.items():
        if games[game_id].is_sold or games[game_id].stock_quantity < quantity:
            raise ValueError('Insufficient stock to confirm this reservation bundle.')
    sales = {}
    for reservation in reservations:
        game = games[reservation.game_id]
        unit_price = reservation.quoted_unit_price if reservation.quoted_unit_price is not None else game.final_price
        if unit_price is None:
            raise ValueError('Set a selling price before confirming the sale.')
        sale = Sale.objects.create(
            game=game, game_name=game.name, quantity=reservation.quantity, unit_price=unit_price,
            customer_name=reservation.customer_name, reference=f'Reservation #{reservation.pk}',
            reservation=reservation, recorded_by=actor,
        )
        sales[reservation.pk] = sale
        reservation.status = 'confirmed'
        reservation.confirmed_at = timezone.now()
        reservation.save()
    for game_id, quantity in needed.items():
        game = games[game_id]
        game.stock_quantity -= quantity
        game.is_sold = game.stock_quantity == 0
        game.save()
    return sales[reservation_id]


def lock_reservation_group(reservation_id, *, whole_quote=False):
    """Caller holds the ledger lock; lock stock before reservation rows in stable order."""
    initial = StockReservation.objects.get(pk=reservation_id)
    if whole_quote:
        related = initial.reactivation_reservations
    else:
        related = StockReservation.objects.filter(quote_group=initial.quote_group) if initial.quote_group else StockReservation.objects.filter(pk=reservation_id)
    games = {game.pk: game for game in BoardGame.objects.select_for_update().filter(
        pk__in=related.values('game_id')).order_by('pk')}
    reservations = list(related.select_for_update().order_by('pk'))
    return games, reservations


@transaction.atomic
def update_reservation(reservation_id, *, cancel=False, minutes=1440):
    lock_ledger()
    games, reservations = lock_reservation_group(reservation_id)
    if any(r.status != 'active' for r in reservations):
        raise ValueError('Only active reservations can be cancelled or extended.')
    now = timezone.now()
    if not cancel and (any(r.expires_at <= now for r in reservations) or not 1 <= minutes <= 1440):
        raise ValueError('Only unexpired reservations can be extended, by 1 to 1440 minutes.')
    for reservation in reservations:
        if cancel:
            reservation.status = 'cancelled'
            reservation.cancelled_at = now
        else:
            reservation.expires_at = now + timedelta(minutes=minutes)
        reservation.save()


@transaction.atomic
def reactivate_reservation(reservation_id, *, minutes=1440, actor=None):
    """Restore an expired order only if every game's stock is still available."""
    if not isinstance(minutes, int) or not 1 <= minutes <= 1440:
        raise ValueError('Choose a reservation duration between 1 and 1440 minutes.')
    lock_ledger()
    games, reservations = lock_reservation_group(reservation_id, whole_quote=True)
    now = timezone.now()
    if any(r.status not in ('active', 'expired') or r.expires_at > now for r in reservations):
        raise ValueError('Only fully expired reservations can be reactivated. Cancelled or confirmed items cannot be restored.')
    needed = {}
    for reservation in reservations:
        needed[reservation.game_id] = needed.get(reservation.game_id, 0) + reservation.quantity
    for game_id, quantity in needed.items():
        game = games[game_id]
        if game.is_sold or quantity > game.available_quantity:
            raise ValueError(f'Not enough available stock for {game.name}. No items were reactivated.')
    expires_at = now + timedelta(minutes=minutes)
    actor_note = f' by admin #{actor.pk}' if actor else ''
    note = f'Reactivated at {now.isoformat()}{actor_note}; expires at {expires_at.isoformat()}.'
    for reservation in reservations:
        reservation.status = 'active'
        reservation.expires_at = expires_at
        reservation.admin_notes = '\n'.join(filter(None, (reservation.admin_notes, note)))
        reservation.save(update_fields=['status', 'expires_at', 'admin_notes'])
    quote_ids = {r.customer_quote_id for r in reservations if r.customer_quote_id}
    CustomerQuote.objects.filter(pk__in=quote_ids).update(expires_at=expires_at)
    return reservations


@transaction.atomic
def record_cash(*, sale, kind, holder, amount, date, method, reference, notes, request_id, actor=None):
    lock_ledger()
    existing = CashEntry.objects.filter(request_id=request_id).first()
    if existing:
        return existing
    sale = Sale.objects.select_for_update().get(pk=sale.pk)
    if date < sale.sale_date:
        raise ValueError('The payment or refund date cannot be before the sale date.')
    if kind == 'receipt' and amount > sale.outstanding:
        raise ValueError(f'The payment exceeds the outstanding balance of €{sale.outstanding:.2f}.')
    if kind == 'refund' and amount > sale.received:
        raise ValueError('A refund cannot exceed the net payments received for this sale.')
    entry = CashEntry(sale=sale, kind=kind, holder=holder, amount=amount, date=date,
                      method=method, reference=reference, notes=notes, request_id=request_id, recorded_by=actor)
    entry.full_clean()
    entry.save()
    return entry


@transaction.atomic
def record_purchase_receipt(*, sale_ids, amount, expected_total, holder, date, method,
                            reference, notes, request_id, actor=None):
    """Allocate one confirmed receipt, atomically, across the selected unpaid lines."""
    lock_ledger()
    request_id = uuid.UUID(str(request_id))
    sale_ids = set(sale_ids)
    # The first allocation keeps the form token. Other allocations have stable
    # derived tokens, so retrying the same confirmation cannot collect twice.
    tokens = [request_id] + [uuid.uuid5(request_id, str(pk)) for pk in sale_ids]
    if CashEntry.objects.filter(request_id=request_id).exists():
        return list(CashEntry.objects.filter(request_id__in=tokens).order_by('sale_id'))
    sales = list(Sale.objects.select_for_update().filter(pk__in=sale_ids)
                 .prefetch_related('entries').order_by('sale_date', 'pk'))
    if not sales or len(sales) != len(sale_ids):
        raise ValueError('Some selected sales are no longer available. Review your selection.')
    total = sum((sale.outstanding for sale in sales), ZERO)
    if total != expected_total:
        raise ValueError('The outstanding balance changed. Go back and review the current amounts before recording payment.')
    if amount <= ZERO or amount > total:
        raise ValueError(f'Enter a payment greater than zero and no more than €{total:.2f}.')
    unpaid = [sale for sale in sales if sale.outstanding > ZERO]
    if any(date < sale.sale_date for sale in unpaid):
        raise ValueError('The payment date cannot be before any selected unpaid sale date.')
    remaining = amount
    entries = []
    for sale in unpaid:
        allocated = min(remaining, sale.outstanding)
        entry = CashEntry(sale=sale, kind='receipt', holder=holder, amount=allocated,
                          date=date, method=method, reference=reference, notes=notes,
                          request_id=request_id if not entries else uuid.uuid5(request_id, str(sale.pk)),
                          recorded_by=actor)
        entry.full_clean()
        entry.save()
        entries.append(entry)
        remaining -= allocated
        if remaining == ZERO:
            break
    return entries


@transaction.atomic
def record_transfer(*, direction, amount, date, reference, notes, request_id, actor=None):
    lock_ledger()
    existing = PartnerTransfer.objects.filter(request_id=request_id).first()
    if existing:
        return existing
    summary = ledger_summary()
    allowed = summary['owed_to_partner'] if direction == 'to_partner' else summary['owed_by_partner']
    if amount > allowed:
        raise ValueError(f'The transfer exceeds the current reconciliation balance of €{allowed:.2f}.')
    entry = PartnerTransfer(direction=direction, amount=amount, date=date, reference=reference,
                            notes=notes, request_id=request_id, recorded_by=actor)
    entry.full_clean()
    entry.save()
    return entry
