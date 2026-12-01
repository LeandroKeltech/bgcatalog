import csv
from decimal import Decimal

from django.contrib import messages
from django.core import signing
from .access import admin_group_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render

from .finance import (group_purchases, ledger_summary, purchase_sales, record_cash,
                      record_purchase_receipt, record_sale, record_transfer)
from .forms import CashForm, PurchaseReceiptForm, SaleForm, TransferForm
from .models import CashEntry, PartnerTransfer, Sale


@admin_group_required
def finance_dashboard(request):
    sales = Sale.objects.select_related('game', 'reservation').prefetch_related('entries')
    all_sales = list(sales)
    outstanding = sum((sale.outstanding for sale in all_sales), Decimal('0.00'))
    purchases = group_purchases(all_sales)
    status = request.GET.get('status', 'outstanding')
    if status not in ('outstanding', 'paid', 'all'):
        status = 'outstanding'
    query = request.GET.get('q', '').strip()
    if query:
        purchases = [p for p in purchases if any(query.casefold() in
            f'{sale.customer_name} {sale.game_name} {sale.reference} {sale.pk}'.casefold()
            for sale in p['sales'])]
    if status != 'all':
        purchases = [p for p in purchases if (p['outstanding'] > 0) == (status == 'outstanding')]
    page = Paginator(purchases, 24).get_page(request.GET.get('page'))
    return render(request, 'catalog/finance_dashboard.html', {
        'summary': ledger_summary(), 'outstanding': outstanding, 'purchases': page.object_list,
        'status': status, 'query': query,
        'page_obj': page, 'transfers': PartnerTransfer.objects.select_related('recorded_by')[:30],
        'recent_entries': CashEntry.objects.select_related('sale', 'recorded_by')[:30],
    })


@admin_group_required
def new_sale(request):
    initial = {'game': request.GET.get('game')}
    form = SaleForm(request.POST or None, initial=initial)
    if request.method == 'POST' and form.is_valid():
        try:
            sale = record_sale(**form.cleaned_data, actor=request.user)
        except (ValueError, ValidationError) as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, 'Sale recorded. Add a payment when the money is received.')
            return redirect('sale_detail', sale_id=sale.pk)
    return render(request, 'catalog/ledger_form.html', {
        'form': form, 'title': 'Record a sale', 'submit_label': 'Record sale',
        'explanation': 'This records the sale and optionally deducts stock. It does not mark money as received.',
    })


@admin_group_required
def sale_detail(request, sale_id):
    sale = get_object_or_404(Sale.objects.select_related('reservation').prefetch_related('entries'), pk=sale_id)
    form = CashForm(request.POST if request.method == 'POST' else None,
                    initial={'amount': sale.outstanding if sale.outstanding > 0 else None})
    if request.method == 'POST' and form.is_valid():
        try:
            record_cash(sale=sale, **form.cleaned_data, actor=request.user)
        except (ValueError, ValidationError) as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, 'Cash entry recorded and partner reconciliation updated.')
            return redirect('sale_detail', sale_id=sale.pk)
    bundle_sales = Sale.objects.none()
    if sale.reservation_id and sale.reservation.quote_group:
        bundle_sales = Sale.objects.filter(reservation__quote_group=sale.reservation.quote_group).select_related('reservation').prefetch_related('entries').order_by('pk')
    purchase = group_purchases(purchase_sales(sale))[0]
    return render(request, 'catalog/sale_detail.html', {
        'sale': sale, 'form': form, 'bundle_sales': bundle_sales, 'purchase': purchase,
    })


@admin_group_required
def receive_payment(request):
    if request.method == 'POST':
        try:
            selection = signing.loads(request.POST.get('selection', ''), salt='purchase-receipt')
            sale_ids = selection['sales']
            expected_total = Decimal(selection['total'])
        except (signing.BadSignature, KeyError, TypeError, ValueError):
            return HttpResponseBadRequest('Invalid payment selection. Go back and select the purchases again.')
        sales = list(Sale.objects.filter(pk__in=sale_ids).select_related('reservation').prefetch_related('entries'))
    else:
        try:
            selected_ids = {int(value) for value in request.GET.getlist('sale')}
        except ValueError:
            return HttpResponseBadRequest('Invalid sale selection.')
        selected = list(Sale.objects.filter(pk__in=selected_ids).select_related('reservation'))
        if not selected or len(selected) != len(selected_ids):
            messages.error(request, 'Select at least one purchase to receive.')
            return redirect('finance_dashboard')
        sale_ids = set()
        for sale in selected:
            sale_ids.update(purchase_sales(sale).values_list('pk', flat=True))
        sales = list(Sale.objects.filter(pk__in=sale_ids).select_related('reservation').prefetch_related('entries'))
        expected_total = sum((sale.outstanding for sale in sales), Decimal('0.00'))
        if expected_total <= 0:
            messages.info(request, 'These purchases have already been paid.')
            return redirect('finance_dashboard')
        selection = {'sales': sorted(sale_ids), 'total': str(expected_total)}
    purchases = group_purchases(sales)
    bulk = len(purchases) > 1
    form = PurchaseReceiptForm(
        request.POST if request.method == 'POST' else None, total=expected_total, bulk=bulk,
        initial={'selection': signing.dumps(selection, salt='purchase-receipt')},
    )
    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data.copy()
        data.pop('selection')
        try:
            entries = record_purchase_receipt(sale_ids=sale_ids, expected_total=expected_total,
                                              actor=request.user, **data)
        except (ValueError, ValidationError) as exc:
            form.add_error(None, exc)
        else:
            total = sum((entry.amount for entry in entries), Decimal('0.00'))
            messages.success(request, f'Payment of €{total:.2f} recorded. Purchase balances and partner reconciliation updated.')
            return redirect('finance_dashboard')
    return render(request, 'catalog/receive_payment.html', {
        'form': form, 'purchases': purchases, 'total': expected_total, 'bulk': bulk,
    })


@admin_group_required
def partner_transfer(request):
    form = TransferForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        try:
            record_transfer(**form.cleaned_data, actor=request.user)
        except (ValueError, ValidationError) as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, 'Partner transfer recorded.')
            return redirect('finance_dashboard')
    return render(request, 'catalog/ledger_form.html', {
        'form': form, 'title': 'Record a partner transfer', 'submit_label': 'Record completed transfer',
        'explanation': 'Record money already transferred between you and your partner. This does not move money or create a new sale.',
        'summary': ledger_summary(),
    })


def csv_safe(value):
    value = str(value)
    return "'" + value if value.lstrip().startswith(('=', '+', '-', '@')) else value


@admin_group_required
def finance_export(request):
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="partner-reconciliation.csv"'
    writer = csv.writer(response)
    writer.writerow(['Date', 'Type', 'Sale ID', 'Game', 'Customer', 'Handled by', 'Amount EUR', 'Reference', 'Recorded by', 'Recorded at'])
    for entry in CashEntry.objects.select_related('sale', 'recorded_by').order_by('date', 'id'):
        writer.writerow([entry.date, entry.get_kind_display(), entry.sale_id, csv_safe(entry.sale.game_name),
                         csv_safe(entry.sale.customer_name), entry.get_holder_display(), entry.signed_amount,
                         csv_safe(entry.reference), csv_safe(entry.recorded_by or ''), entry.created_at.isoformat()])
    for entry in PartnerTransfer.objects.select_related('recorded_by').order_by('date', 'id'):
        writer.writerow([entry.date, entry.get_direction_display(), '', '', '', 'Partner transfer', entry.signed_amount,
                         csv_safe(entry.reference), csv_safe(entry.recorded_by or ''), entry.created_at.isoformat()])
    writer.writerow([])
    writer.writerow(['All-time reconciliation (EUR)', 'Amount'])
    for key, value in ledger_summary().items():
        writer.writerow([key.replace('_', ' ').title(), value])
    return response
