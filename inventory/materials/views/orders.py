"""Orders: the staff dashboard and actions, plus the customer-facing quote form."""

import logging
import os
import uuid
from decimal import Decimal

from django.conf import settings
from django.core.mail import EmailMessage
from django.utils import timezone
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.http import Http404, HttpResponse, JsonResponse
from django.urls import reverse
from django.views.decorators.http import require_POST

from ..models import ProductType, ProductCode, Customer, CompanyChangeRequest, Query, Order, GradeOption
from ..forms import CompanyDetailsForm, CustomerOrderForm, OrderEditForm, OrderItemFormSet, StaffOrderForm
from ..order_pdf import generate_order_summary_pdf
from ..pdf import generate_quotation_pdf
from ..decorators import redirect_to_admin_login, staff_required
from ..product_codes import grade_key
from . import whatsapp
from .common import _first_form_error, _first_formset_error, _match_product_code
from .quotations import _public_quote_base_url

logger = logging.getLogger(__name__)


def _clean_phone(value):
    """The phone box starts with '+91 '; left like that it means no phone was entered."""
    value = value.strip()
    return '' if value.replace(' ', '') == '+91' else value


def _send_order_confirmation_email(order, base_url=''):
    """Emails the customer that staff have confirmed their order, with what was ordered:
    product type, grade, width x thickness, quantity, product code and delivery details.
    Returns 'sent', 'no_email' (nothing on file for the customer), 'not_configured' (no
    mail settings) or 'failed' — never raises, so confirming an order can't be blocked by
    mail trouble (a failure is logged)."""
    customer = order.customer
    if not customer.email:
        return 'no_email'
    if not settings.EMAIL_HOST_USER:
        return 'not_configured'
    lines = [f"  {order.spec_text() or 'Item'}" + (f" — {order.quantity:.0f} kg" if order.quantity is not None else '')]
    details = []
    if order.product_code_id:
        details.append(f"Product code: {order.product_code.item_code}")
    if order.delivery_form:
        details.append(f"Delivery form: {order.delivery_detail_text()}")
    if order.delivery_date:
        details.append(f"Expected delivery: {order.delivery_date:%d %b %Y}")
    lines += [f"  {detail}" for detail in details]
    if order.tolerance_lines():
        lines.append("  Tolerance: " + "; ".join(order.tolerance_lines()))
    if order.drawing_file:
        lines.append("  Drawing: received")
    contact = ' or '.join(part for part in (settings.COMPANY_PHONE, settings.COMPANY_EMAIL) if part)
    portal = (f"Your orders are always here, and you can place a repeat order from the same page:\n"
              f"{base_url}{reverse('portal_home', args=[customer.portal_token])}\n\n") if base_url else ''
    try:
        email = EmailMessage(
            subject=f"Order confirmed — {settings.COMPANY_NAME}",
            body=(
                f"Dear {customer.name},\n\n"
                f"Your order has been confirmed. Production will start shortly.\n\n"
                f"Order details:\n" + '\n'.join(lines) + "\n\n"
                "A summary of your order is attached.\n\n"
                + portal
                + (f"If anything needs correcting, please contact us at {contact}.\n\n" if contact else '')
                + f"Regards,\n{settings.COMPANY_NAME}"
            ),
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[customer.email],
        )
        email.attach("Order summary.pdf", generate_order_summary_pdf(
            [order], customer, quotation=order.source_query.latest_sent_quotation() if order.source_query else None,
            placed_at=order.created_at, confirmed_at=timezone.now()), "application/pdf")
        email.send()
        return 'sent'
    except Exception:
        logger.warning("Order confirmation email to %s failed", customer.email, exc_info=True)
        return 'failed'


def _send_order_confirmation_whatsapp(order, base_url):
    """WhatsApp twin of the confirmation email: the approved template with the company name, what was ordered and
    the portal link, to the number on file. Returns 'sent', 'no_phone' or 'failed' — never raises, so confirming
    can't be blocked (a failure is logged)."""
    customer = order.customer
    phone = whatsapp.customer_whatsapp_number(customer)
    if not phone:
        return 'no_phone'
    link = f"{base_url}{reverse('portal_home', args=[customer.portal_token])}"
    try:
        whatsapp._send_whatsapp_template_message(
            phone, whatsapp.WHATSAPP_ORDER_CONFIRMED_TEMPLATE, language='en',
            body_params=[customer.name, order.spec_text() or 'your order', link])
        return 'sent'
    except whatsapp.WhatsAppSendError:
        logger.warning("Order confirmation WhatsApp to %s failed", phone, exc_info=True)
        return 'failed'


def quote_quotation_pdf(request, token):
    """The latest sent quotation as a PDF, for the link in the WhatsApp message. Public like the order form it sits
    beside: the order-form token is the credential, so it stops working once the order is placed."""
    customer = get_object_or_404(Customer, quote_token=token)
    quotation = customer.quotations.filter(status='sent').order_by('-quotation_no').first()
    if quotation is None:
        raise Http404
    response = HttpResponse(generate_quotation_pdf(quotation), content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="{quotation.formatted_no()}.pdf"'
    return response


@staff_required(on_denied=redirect_to_admin_login)
def order_detail(request, pk):
    """Everything about one order on one page: who and what, the delivery and tolerances, the
    requirements and attachments, the quote and query it came from, and the coils picked for it —
    with the same Confirm / Reject / Dispatch actions as the Orders list."""
    order = get_object_or_404(
        Order.objects.select_related('customer', 'product_code__product_type', 'source_query'), pk=pk)
    # Staff correct an order right on this page (a wrong grade or size, a missing product code, a changed quantity
    # or delivery date...). Who ordered it, its status and its source stay as they are; a completed or cancelled
    # order is read-only.
    editable = order.status not in ('completed', 'cancelled')
    form, edit_open = None, False
    if editable:
        form = OrderEditForm(request.POST or None, request.FILES or None, instance=order)
        edit_open = request.GET.get('edit') == '1'
        if request.method == 'POST':
            if form.is_valid():
                saved = form.save(commit=False)
                # Type or grade changed and the code left alone (or none yet): follow the catalogue's code for the
                # new type + grade, as on the other forms; a code picked by hand is kept.
                retyped = {'product_type', 'grade'} & set(form.changed_data)
                if saved.product_type_id and (saved.product_code_id is None or (retyped and 'product_code' not in form.changed_data)):
                    saved.product_code = _match_product_code(saved.grade, saved.product_type)
                if saved.product_code_id and saved.product_code.product_type_id:
                    saved.product_type = saved.product_code.product_type
                saved.save()
                messages.success(request, f"ORD-{saved.order_no:04d} updated.")
                return redirect('order_detail', pk=saved.pk)
            edit_open = True
            # the form has already copied the typed values onto `order`; show the stored order in the read-only cards
            order = get_object_or_404(
                Order.objects.select_related('customer', 'product_code__product_type', 'source_query'), pk=pk)
    elif request.GET.get('edit') == '1':
        messages.error(request, f"A {order.get_status_display().lower()} order can't be edited.")
    picks = list(order.coil_picks.select_related('coil').order_by('pk'))
    weight_picked = sum((pick.weight_allocated for pick in picks), Decimal('0'))
    position = order.stock_position()
    shortfall = order.stock_shortfall(position=position)
    in_stock = order.stock_in_hand(position=position)
    outlook = order.stock_outlook() if order.status == 'pending' else None
    return render(request, 'materials/order_detail.html', {
        'order': order,
        'outlook': outlook,
        'outlook_unchecked': order.status == 'pending' and outlook is None,
        'picks': picks,
        'weight_picked': weight_picked,
        'shortfall': shortfall,
        'in_stock': in_stock,
        'quotation': order.source_query.latest_sent_quotation() if order.source_query else None,
        'form': form,
        'edit_open': edit_open,
        'has_picks': bool(picks),
        'grade_options': list(GradeOption.objects.values_list('name', flat=True)),
        'code_map': {f"{c.product_type_id}|{grade_key(c.grade)}": c.pk for c in ProductCode.objects.exclude(product_type=None)},
    })


@staff_required(on_denied=redirect_to_admin_login)
def order_dashboard(request):

    orders = (Order.objects
              .select_related('customer', 'product_code__product_type')
              .annotate(weight_cut=Sum('coil_picks__weight_allocated'))
              .order_by('-created_at'))
    # Open orders all show; of the finished ones only the latest 50, so the page doesn't grow with the history.
    finished = list(Order.objects.filter(status__in=('completed', 'cancelled')).order_by('-created_at').values_list('pk', flat=True)[:50])
    orders = orders.filter(~Q(status__in=('completed', 'cancelled')) | Q(pk__in=finished))
    product_codes = ProductCode.objects.order_by('item_code')
    product_code_data = {
        str(pt.pk): {'grade': pt.grade, 'product_type': pt.product_type_id}
        for pt in product_codes
    }
    error = None

    if request.method == 'POST':
        customer_name = request.POST.get('name', '').strip().upper()
        form = StaffOrderForm(request.POST, request.FILES)

        # The product type (one of the 7) and the product code: a code picked by hand wins; with only a
        # type and a grade the catalogue's code for that pair is used, as on the quote form.
        product_type = ProductType.objects.filter(pk=request.POST.get('product_type') or None).first()
        chosen_code = ProductCode.objects.filter(pk=request.POST.get('product_code') or None).first()
        if chosen_code is None and product_type is not None:
            chosen_code = _match_product_code(request.POST.get('grade', ''), product_type)

        if not customer_name:
            error = "Company name is required."
        elif product_type and chosen_code and chosen_code.product_type_id != product_type.pk:
            error = f"{chosen_code.item_code} is not a {product_type.name} code. Pick a matching product code."
        elif not form.is_valid():
            error = _first_form_error(form)
        else:
            customer, _ = Customer.objects.get_or_create(name=customer_name)
            email = request.POST.get('email', '').strip()
            phone = _clean_phone(request.POST.get('phone', ''))
            if email or phone:
                if email:
                    customer.email = email
                if phone:
                    customer.phone = phone
                customer.save(update_fields=['email', 'phone'])

            order = form.save(commit=False)
            order.customer = customer
            order.product_code = chosen_code
            order.product_type = product_type or (chosen_code.product_type if chosen_code else None)
            order.status = 'confirmed'
            order.save()
            return redirect('order_dashboard')

    # Persistent low-stock badge (with how short it is) for orders already committed to
    # production — a one-time warning at confirm time can get missed, so
    # this stays visible for as long as it's actually true. Pending orders
    # instead get a stock outlook tag (what is left for them after the
    # accepted orders); completed/cancelled orders get nothing.
    #
    # available_raw_material_output() depends on the order's product code,
    # grade and size (not on the individual order), so it's cached on those
    # — several orders for one item (the common case) reuse one result
    # instead of each re-running its own set of aggregate queries.
    raw_material_output_cache = {}
    for order in orders:
        order.shortfall = None
        order.in_stock = None
        order.outlook = None
        if order.status not in ('confirmed', 'in_production', 'pending'):
            continue
        # The cache key includes the size: which specs apply can depend on the order's width and thickness.
        cache_key = (order.product_code_id, order.grade, order.width, order.thickness)
        if cache_key not in raw_material_output_cache:
            raw_material_output_cache[cache_key] = order.available_raw_material_output()
        available = raw_material_output_cache[cache_key]
        if order.status == 'pending':
            order.outlook = order.stock_outlook(available=available)
            order.outlook_unchecked = available is None
            continue
        position = order.stock_position(available=available)
        order.shortfall = order.stock_shortfall(position=position)
        # An accepted order whose steel is in stock says how much (nothing is short, so no warning above).
        order.in_stock = order.stock_in_hand(position=position)

    return render(request, 'materials/order_dashboard.html', {
        'orders': orders,
        'product_codes': product_codes,
        'product_types': ProductType.objects.all(),
        'product_code_data': product_code_data,
        'grade_options': list(GradeOption.objects.values_list('name', flat=True)),
        'error': error,
        'post': request.POST if error else {},
    })


@staff_required(on_denied=redirect_to_admin_login)
def company_dashboard(request):
    """The companies, on their own page of the owners' dashboard: each company's order form link, portal link
    (copy or reset) and a button to send the order form again."""
    return render(request, 'materials/company_dashboard.html', {
        'customers': Customer.objects.annotate(order_count=Count('orders')).order_by('name'),
        'change_requests': CompanyChangeRequest.objects.filter(status='pending').select_related('customer').order_by('created_at'),
        'quote_base_url': _public_quote_base_url(request),
    })


@staff_required(on_denied=redirect_to_admin_login)
def company_detail(request, pk):
    """One company on one page: its details, current and earlier orders with the price quoted for each, and every
    quotation sent to it."""
    customer = get_object_or_404(Customer, pk=pk)
    quotations = list(customer.quotations.filter(status='sent').prefetch_related('line_items').order_by('-quotation_no'))
    rows = [{'order': order, 'price': order.price()}
            for order in customer.orders.select_related('product_code__product_type', 'product_type', 'quotation_line__quotation').order_by('-created_at')]
    return render(request, 'materials/company_detail.html', {
        'customer': customer,
        'current': [r for r in rows if r['order'].status in ('pending', 'confirmed', 'in_production')],
        'past': [r for r in rows if r['order'].status in ('completed', 'cancelled')],
        'quotations': quotations,
        'waiting_requests': customer.change_requests.filter(status='pending').count(),
    })


def _back_to(request):
    """Where a company action returns to: the companies page when it came from there, else the Orders page."""
    return redirect('company_dashboard' if request.POST.get('next') == 'company_dashboard' else 'order_dashboard')


@staff_required(on_denied=redirect_to_admin_login)
def order_edit(request, pk):
    """The old edit page's address: editing now happens on the order's own page."""
    return redirect(f"{reverse('order_detail', args=[pk])}?edit=1")


@staff_required
@require_POST
def change_request_decide(request, pk):
    """Approve (apply the new details to the company) or reject a company's change request."""
    change = get_object_or_404(CompanyChangeRequest, pk=pk, status='pending')
    customer = change.customer
    if request.POST.get('decision') == 'approve':
        new_name = change.changes.get('name')
        if new_name and Customer.objects.filter(name=new_name).exclude(pk=customer.pk).exists():
            messages.error(request, f"Another company is already named {new_name}, so {customer.name}'s request can't be approved. Reject it or sort out the duplicate first.")
            return redirect('company_dashboard')
        for field, value in change.changes.items():
            setattr(customer, field, value)
        customer.save()
        change.status = 'approved'
        messages.success(request, f"{customer.name}'s details were updated.")
    else:
        change.status = 'rejected'
        messages.success(request, f"{customer.name}'s request was rejected.")
    change.resolved_at = timezone.now()
    change.save(update_fields=['status', 'resolved_at'])
    return redirect('company_dashboard')


@staff_required
@require_POST
def reset_portal_link(request, pk):
    """Gives a company a new portal link; the old one stops working at once (use it if a link was shared by mistake)."""
    customer = get_object_or_404(Customer, pk=pk)
    customer.portal_token = uuid.uuid4()
    customer.save(update_fields=['portal_token'])
    messages.success(request, f"{customer.name} has a new portal link. The old one no longer works.")
    return _back_to(request)


@staff_required
@require_POST
def send_order_form(request):
    """'Send Form to Them' on the Orders dashboard: emails the customer the order-form link on its own, with no
    quotation (some orders come without one). The form then asks for the whole order (product, grade, size)
    and nothing is locked. With no email on file the link is shown so staff can pass it on."""
    name = request.POST.get('name', '').strip().upper()
    email = request.POST.get('email', '').strip()
    phone = _clean_phone(request.POST.get('phone', ''))
    if not name:
        messages.error(request, "Company name is required.")
        return _back_to(request)
    customer, _ = Customer.objects.get_or_create(name=name)
    if email:
        customer.email = email
    if phone:
        customer.phone = phone
    customer.open_order_link = True
    customer.save()
    link = f"{_public_quote_base_url(request)}{reverse('quote_form', kwargs={'token': customer.quote_token})}"
    if not customer.email:
        messages.warning(request, f"No email for {customer.name}. Send them this link yourself: {link}")
    elif not settings.EMAIL_HOST_USER:
        messages.error(request, f"Email is not configured, so nothing was sent. The link for {customer.name} is {link}")
    else:
        try:
            EmailMessage(
                subject=f"Please place your order — {settings.COMPANY_NAME}",
                body=(f"Dear {customer.name},\n\nPlease use the link below to give us the details of your order, "
                      f"and attach your own Purchase Order there if you have one:\n\n{link}\n\n"
                      f"This link is personal to your company and can be used once.\n\nRegards,\n{settings.COMPANY_NAME}"),
                from_email=settings.DEFAULT_FROM_EMAIL,
                to=[customer.email],
            ).send()
            messages.success(request, f"Order form sent to {customer.email}.")
        except Exception as e:
            logger.warning("Order form email to %s failed: %s", customer.email, e)
            messages.error(request, f"Failed to send email: {e}. The link is {link}")
    return _back_to(request)


@staff_required(on_denied=lambda request: JsonResponse([], safe=False))
def customer_autocomplete(request):
    q = request.GET.get('q', '').strip()
    if not q:
        return JsonResponse([], safe=False)
    results = list(
        Customer.objects.filter(name__icontains=q)
        .values('name', 'email', 'phone', 'quote_token')[:8]
    )
    for r in results:
        r['quote_token'] = str(r['quote_token'])
    return JsonResponse(results, safe=False)


@staff_required
def order_confirm(request, pk):
    if request.method != 'POST':
        return redirect('order_dashboard')
    order = get_object_or_404(Order, pk=pk)
    if order.status != 'pending':
        return redirect('order_dashboard')
    if not order.product_code_id:
        messages.error(request, f"ORD-{order.order_no:04d} cannot be confirmed without a product type. Edit the order to assign one.")
        return redirect('order_dashboard')
    if order.price() is None:
        messages.error(request, f"ORD-{order.order_no:04d} has no price yet. Add the rate agreed with {order.customer.name} (Edit) before confirming.")
        return redirect('order_dashboard')
    order.status = 'confirmed'
    order.save(update_fields=['status'])
    messages.success(request, f"ORD-{order.order_no:04d} confirmed.")
    emailed = _send_order_confirmation_email(order, base_url=_public_quote_base_url(request))
    if emailed == 'sent':
        messages.success(request, f"Confirmation email sent to {order.customer.email}.")
    elif emailed == 'no_email':
        messages.warning(request, f"No email on file for {order.customer.name}, so no confirmation email was sent.")
    else:
        messages.warning(request, "The confirmation email could not be sent" + (" (email is not configured)." if emailed == 'not_configured' else " — check the mail settings."))
    texted = _send_order_confirmation_whatsapp(order, _public_quote_base_url(request))
    if texted == 'sent':
        messages.success(request, f"Confirmation sent on WhatsApp to {order.customer.phone}.")
    elif texted == 'no_phone':
        messages.warning(request, f"No phone number on file for {order.customer.name}, so no WhatsApp confirmation was sent.")
    else:
        messages.warning(request, "The WhatsApp confirmation could not be sent — check the WhatsApp settings and that the template is approved.")
    if order.has_sufficient_raw_material() is False:
        available = order.available_raw_material_output()
        messages.warning(
            request,
            f"⚠️ Raw material for ORD-{order.order_no:04d} looks short — only "
            f"{available:.0f} kg of the {order.quantity:.0f} kg needed is currently in stock. "
            f"Consider ordering more."
        )
    return redirect('order_dashboard')


@staff_required
def order_dispatch(request, pk):
    if request.method != 'POST':
        return redirect('order_dashboard')
    order = get_object_or_404(Order, pk=pk)
    if order.status == 'in_production':
        order.status = 'completed'
        order.save(update_fields=['status'])
        messages.success(request, f"ORD-{order.order_no:04d} marked as dispatched.")
    return redirect('order_dashboard')


@staff_required
def order_reject(request, pk):
    if request.method != 'POST':
        return redirect('order_dashboard')
    order = get_object_or_404(Order, pk=pk)
    if order.status != 'pending':
        return redirect('order_dashboard')
    order.status = 'cancelled'
    order.save(update_fields=['status'])
    return redirect('order_dashboard')


def quote_form(request, token):
    """The customer-facing order form, reached from the link in the quote email.

    The customer never chooses a product code. When a quotation has been sent
    to them, each quoted item gets its own block with its product code, grade
    and width and thickness shown but locked — the server reads those from the quotation line
    item, never from the posted data — and submitting creates one order per
    quoted item. With no quotation to read from (an old link sent before
    quotes existed), the form falls back to a single free-form order, and the
    product code is matched from the grade they type."""
    customer = get_object_or_404(Customer, quote_token=token)
    # The query (if any) that led to this quote being sent.
    query = Query.objects.filter(customer=customer, status='quote_sent').order_by('-created_at').first()
    # '?open=1' on the link (what the Orders page's Copy Link copies) asks for the plain order form like a sent-on-its-own link.
    open_form = customer.open_order_link or request.GET.get('open') == '1'
    quotation = None if open_form else customer.quotations.filter(status='sent').order_by('-quotation_no').first()
    items = list(quotation.line_items.select_related('product_code__product_type', 'product_type').order_by('order')) if quotation else []
    for item in items:
        # What the customer is shown (and what the order gets): the quoted code, else the catalogue's
        # code for the item's type + grade; the type from the line, else from that code.
        item.shown_code = item.product_code or _match_product_code(item.grade, item.product_type)
        item.shown_type = item.product_type or (item.shown_code.product_type if item.shown_code else None)
    error = None

    # A company that has never ordered is asked for its details (GST number and address, plus email and phone);
    # one that has ordered before is not asked again (it can ask for a change from its portal).
    company_form = None
    if not customer.orders.exists():
        known = query or Query()   # what the WhatsApp intake already collected, so it isn't asked twice
        company_form = CompanyDetailsForm(request.POST or None, prefix='company', initial={
            'email': customer.email or known.contact_email, 'phone': customer.phone or known.contact_phone,
            'gst_number': customer.gst_number or known.gst_number, 'gst_address': customer.gst_address or known.gst_address})

    def _save_company_details():
        if company_form:
            for field, value in company_form.cleaned_data.items():
                if value:
                    setattr(customer, field, value)
            customer.save(update_fields=list(company_form.cleaned_data))

    def _finish(created_orders_query):
        if created_orders_query:
            query.status = 'converted'
            query.save(update_fields=['status'])
        # Invalidate this link — regenerate token so the URL becomes a 404
        customer.quote_token = uuid.uuid4()
        customer.open_order_link = False
        customer.save(update_fields=['quote_token', 'open_order_link'])
        return render(request, 'materials/quote_submitted.html', {'customer': customer})

    # What the customer already told us on WhatsApp, so they aren't asked twice. The
    # query keeps delivery form as "Coil"/"Bar"; the order's choices are lower-case.
    query_items = list(query.items.order_by('position', 'pk')) if query else []
    from_query = {}   # per-product answers (end use, drawing) are read from each query item below

    if items:
        # The delivery form was asked per product, so line k takes it from the query's product k (a prefill only).
        initial = [{'line_item': item.pk, 'quantity': item.quantity, **from_query,
                    'delivery_form': query_items[k].delivery_form.lower() if k < len(query_items) else '',
                    'end_usage': query_items[k].end_use if k < len(query_items) else ''}
                   for k, item in enumerate(items)]
        formset = (OrderItemFormSet(request.POST, request.FILES, prefix='item') if request.method == 'POST'
                   else OrderItemFormSet(initial=initial, prefix='item'))
        if request.method == 'POST':
            if not formset.is_valid():
                error = _first_formset_error(formset, 'Item')
            elif [f.cleaned_data.get('line_item') for f in formset.forms] != [item.pk for item in items]:
                error = "This order form is out of date — please reload the page and try again."
            elif company_form and not company_form.is_valid():
                error = _first_form_error(company_form)
            else:
                po = request.FILES.get('purchase_order')
                po_bytes = po.read() if po else None
                # A drawing the customer already sent on WhatsApp for that product is used for any item
                # they attach none to.
                query_drawings = []
                for k in range(len(items)):
                    drawing = query_items[k].drawing if k < len(query_items) else None
                    if drawing:
                        with drawing.open('rb') as handle:
                            query_drawings.append((os.path.basename(drawing.name), handle.read()))
                    else:
                        query_drawings.append(None)
                with transaction.atomic():
                    for k, (item_form, item) in enumerate(zip(formset.forms, items)):
                        query_drawing = query_drawings[k]
                        order = item_form.save(commit=False)
                        order.customer = customer
                        order.source_query = query
                        order.product_code = item.shown_code
                        order.product_type = item.shown_type
                        order.grade = item.grade
                        order.width = item.width
                        order.thickness = item.thickness
                        order.quotation_line = item
                        order.status = 'pending'
                        if not order.drawing_file and query_drawing:
                            order.drawing_file.save(query_drawing[0], ContentFile(query_drawing[1]), save=False)
                        order.save()
                        if po_bytes is not None:
                            order.purchase_order.save(po.name, ContentFile(po_bytes), save=True)
                    _save_company_details()
                    return _finish(query)
        return render(request, 'materials/quote_form.html', {
            'customer': customer,
            'item_forms': list(zip(formset.forms, items)),
            'formset': formset,
            'company_form': company_form,
            'error': error,
        })

    if request.method == 'POST':
        form = CustomerOrderForm(request.POST, request.FILES)
        if not form.is_valid():
            error = _first_form_error(form)
        elif company_form and not company_form.is_valid():
            error = _first_form_error(company_form)
        else:
            order = form.save(commit=False)
            order.customer = customer
            order.source_query = query
            order.product_type = ProductType.objects.filter(pk=request.POST.get('product_type') or 0).first()
            order.product_code = _match_product_code(order.grade, order.product_type)
            order.status = 'pending'
            order.save()
            _save_company_details()
            return _finish(query)

    initial = {}
    if query and not error:
        first = query_items[0] if query_items else None
        initial = {
            **from_query,
            'delivery_form': first.delivery_form.lower() if first else '',
            'product_type': str(first.product_type_id or '') if first else '',
            'grade': first.grade if first else '',
            'end_usage': first.end_use if first else '',
            'width': str(first.width) if first and first.width is not None else '',
            'thickness': str(first.thickness) if first and first.thickness is not None else '',
            'quantity': str(first.quantity) if first and first.quantity is not None else '',
            'notes': query.notes,
        }

    return render(request, 'materials/quote_form.html', {
        'customer': customer,
        'product_types': ProductType.objects.all(),
        'grade_options': list(GradeOption.objects.values_list('name', flat=True)),
        'company_form': company_form,
        'error': error,
        'post': request.POST if error else initial,
    })