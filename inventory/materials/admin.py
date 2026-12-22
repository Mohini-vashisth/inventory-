from django.contrib import admin
from django.utils import timezone
from django.contrib.admin.widgets import RelatedFieldWidgetWrapper
from django.utils.html import format_html
from django.urls import reverse
from decimal import Decimal

from django.db import models
from django.db.models import DecimalField, F, Q, Sum, Value
from django.db.models.functions import Coalesce
from django import forms
from .product_codes import canonical_grade, find_product_code, item_code_for, reserve_grade_number
from .models import AssistantExchange, QueryItem, GateEntry, GateEntryCharge, GateEntryLot, NonCoilEntry, NonCoilBillLine, NonCoilEntryCharge, Material, OrderCoilPick, GradeOption, SizeOption, ProductType, ProductCode, AllowedCoilSpec, ProcessStep, ProductionJob, ProductionPart, StepLog, Customer, Query, Quotation, QuotationLineItem, Order


class GateEntryLotInline(admin.TabularInline):
    model = GateEntryLot
    extra = 0
    readonly_fields = ['company', 'grade', 'size', 'no_of_coils', 'weight']

    def has_add_permission(self, request, obj=None):
        return False  # lots are added via the employee portal, one at a time


class NonCoilBillLineInline(admin.TabularInline):
    model = NonCoilBillLine
    extra = 0


class NonCoilEntryChargeInline(admin.TabularInline):
    model = NonCoilEntryCharge
    extra = 0


@admin.register(NonCoilEntry)
class NonCoilEntryAdmin(admin.ModelAdmin):
    inlines = [NonCoilBillLineInline, NonCoilEntryChargeInline]
    list_display = ['id', 'category', 'company', 'arrived_at', 'bill_status']
    search_fields = ['category', 'company']
    ordering = ['-arrived_at']

    def bill_status(self, obj):
        return 'Uploaded' if obj.has_bill() else 'Waiting for bill'
    bill_status.short_description = 'Bill'


class GateEntryChargeInline(admin.TabularInline):
    model = GateEntryCharge
    extra = 0


@admin.register(GateEntry)
class GateEntryAdmin(admin.ModelAdmin):
    list_display = [
        'id', 'date', 'vehicle_no', 'vendor', 'invoice_no',
        'total_weight', 'no_of_coils', 'weight_per_coil', 'coils_registered', 'status_badge', 'bill_status',
    ]
    list_filter = ['vendor']
    search_fields = ['vehicle_no', 'vendor', 'invoice_no']
    ordering = ['-created_at']
    inlines = [GateEntryLotInline, GateEntryChargeInline]

    def bill_status(self, obj):
        return 'Uploaded' if obj.has_bill() else 'Waiting for bill'
    bill_status.short_description = 'Bill'

    def status_badge(self, obj):
        if obj.is_complete():
            bg, text, label = '#dcfce7', '#166534', 'Complete'
        else:
            bg, text, label = '#fef3c7', '#92400e', f'{obj.coils_remaining()} left'
        return format_html(
            '<span style="background:{};color:{};padding:2px 10px;'
            'border-radius:999px;font-size:12px;font-weight:600;">{}</span>',
            bg, text, label,
        )
    status_badge.short_description = 'Status'


@admin.register(GateEntryLot)
class GateEntryLotAdmin(admin.ModelAdmin):
    list_display = ['id', 'gate_entry', 'company', 'grade', 'size', 'no_of_coils', 'weight', 'coils_registered', 'status_badge']
    list_filter = ['grade', 'size']
    search_fields = ['gate_entry__vehicle_no', 'gate_entry__vendor', 'company']

    def status_badge(self, obj):
        if obj.is_complete():
            bg, text, label = '#dcfce7', '#166534', 'Complete'
        else:
            bg, text, label = '#fef3c7', '#92400e', f'{obj.coils_remaining()} left'
        return format_html(
            '<span style="background:{};color:{};padding:2px 10px;'
            'border-radius:999px;font-size:12px;font-weight:600;">{}</span>',
            bg, text, label,
        )
    status_badge.short_description = 'Status'


@admin.register(GradeOption)
class GradeOptionAdmin(admin.ModelAdmin):
    list_display = ['name', 'number']
    ordering = ['name']


@admin.register(SizeOption)
class SizeOptionAdmin(admin.ModelAdmin):
    list_display = ['value']
    ordering = ['value']


# ── Inline steps inside ProductCode ─────────────────────────

class ProcessStepInline(admin.TabularInline):
    model = ProcessStep
    extra = 3
    ordering = ['order']


class AllowedCoilSpecInline(admin.TabularInline):
    model = AllowedCoilSpec
    extra = 2
    fields = ['order_width', 'order_thickness', 'size', 'raw_material_ratio', 'notes']
    verbose_name = "Allowed Coil Spec"
    verbose_name_plural = "Allowed Coil Specs"


# ── ProductCode ──────────────────────────────────────────────

@admin.register(ProductType)
class ProductTypeAdmin(admin.ModelAdmin):
    """The product types (Round Bright Bar, Key Steel, ...): a product code is one of
    these in a particular grade and size."""
    list_display = ['name', 'code', 'position', 'code_count']
    list_editable = ['position']

    @admin.display(description='Product codes')
    def code_count(self, obj):
        return obj.product_codes.count()


class ProductCodeAdminForm(forms.ModelForm):
    """Leave Item Code blank and it's generated from the product type and grade
    in the agreed format (see product_codes.py); type one yourself to override it."""

    class Meta:
        model = ProductCode
        fields = ['item_code', 'product_type', 'grade', 'description']

    # The grade is picked from the grade list (add a new one with the + beside it), like the product type.
    grade = forms.ModelChoiceField(queryset=GradeOption.objects.order_by('name'), label='Grade')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.generated_code = False
        self.fields['grade'].label_from_instance = lambda option: option.name
        if self.instance.pk and self.instance.grade and not self.is_bound:
            option = GradeOption.objects.filter(name=self.instance.grade).first()
            self.initial['grade'] = option.pk if option else None
        for name in ('product_type', 'grade'):   # optional on the model only for older codes
            self.fields[name].required = True
        item_code = self.fields['item_code']
        item_code.required = False
        item_code.help_text = ("Leave blank: it is generated from the product type and grade "
                               "(e.g. FBB009). It fills in as you pick them.")
        item_code.widget.attrs['data-lookup-url'] = reverse('product_code_lookup')

    def clean_grade(self):
        option = self.cleaned_data.get('grade')
        return canonical_grade(option.name) if option else ''

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get('item_code'):
            code, reason = item_code_for(
                cleaned.get('product_type'), cleaned.get('grade') or '', self.instance.pk)
            if reason:
                raise forms.ValidationError(reason)
            cleaned['item_code'] = code
            self.generated_code = True
        return cleaned


@admin.register(ProductCode)
class ProductCodeAdmin(admin.ModelAdmin):
    form = ProductCodeAdminForm
    inlines = [ProcessStepInline, AllowedCoilSpecInline]
    list_display = ['item_code', 'product_type', 'grade', 'step_count', 'allowed_spec_summary']
    list_filter = ['product_type']
    fields = ['item_code', 'product_type', 'grade', 'description']

    class Media:
        js = ('materials/admin_product_code.js',)

    def get_form(self, request, obj=None, change=False, **kwargs):
        form = super().get_form(request, obj, change=change, **kwargs)
        # Show the grade box the way Django shows a foreign key (the product type above it): a dropdown
        # with the add / edit / delete / view icons beside it, managing the grade list.
        rel = models.ForeignKey(GradeOption, on_delete=models.PROTECT).remote_field
        field = form.base_fields['grade']
        field.widget = RelatedFieldWidgetWrapper(
            field.widget, rel, self.admin_site,
            can_add_related=True, can_change_related=True, can_delete_related=True, can_view_related=True,
        )
        return form

    def get_changeform_initial_data(self, request):
        initial = super().get_changeform_initial_data(request)
        name = initial.get('grade')   # ?grade=EN8D on the add page (the quote form's link) names a grade
        if name:
            option = GradeOption.objects.filter(name=canonical_grade(name)).first()
            initial['grade'] = option.pk if option else None
        return initial

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if form.generated_code:
            reserve_grade_number(obj.grade)   # the number just used in the code is now taken

    def step_count(self, obj):
        return obj.steps.count()
    step_count.short_description = 'Steps'

    def allowed_spec_summary(self, obj):
        specs = obj.allowed_specs.all()
        if not specs:
            return '— any coil —'
        return ', '.join(str(s) for s in specs)
    allowed_spec_summary.short_description = 'Allowed Coils'


# ── OrderCoilPick ────────────────────────────────────────────

@admin.register(OrderCoilPick)
class OrderCoilPickAdmin(admin.ModelAdmin):
    """Created only through the employee coil-picking flow — this is a
    read view of that history, not a manual-entry screen."""
    list_display = ['coil', 'order', 'weight_allocated', 'picked_at', 'job_count']
    list_filter = ['picked_at']
    search_fields = ['coil__coil_no', 'order__customer__name']

    def job_count(self, obj):
        return obj.jobs.count()
    job_count.short_description = 'Jobs'


# ── StepLog inline inside ProductionJob ─────────────────────

class StepLogInline(admin.TabularInline):
    model = StepLog
    extra = 0
    readonly_fields = ['part', 'step', 'status', 'updated_by', 'timestamp', 'notes']
    can_delete = False
    ordering = ['-timestamp']
    max_num = 0  # no adding via inline — only through the job_detail view

    def has_add_permission(self, request, obj=None):
        return False


class ProductionPartInline(admin.TabularInline):
    """The parts a job's material was divided into (read-only: made by the employee portal's split)."""
    model = ProductionPart
    extra = 0
    fields = ['label', 'parent', 'weight', 'scrap_weight', 'split_at_step']
    readonly_fields = fields
    can_delete = False
    show_change_link = False

    def has_add_permission(self, request, obj=None):
        return False


# ── ProductionJob ────────────────────────────────────────────

@admin.register(ProductionJob)
class ProductionJobAdmin(admin.ModelAdmin):
    list_display = [
        'job_no',
        'coil_link',
        'order',
        'product_code',
        'progress_bar',
        'status_badge',
        'created_at',
    ]
    list_filter  = ['status', 'product_code', 'created_at']
    search_fields = ['job_no', 'pick__coil__coil_no']
    readonly_fields = ['job_no', 'progress_bar', 'status_badge', 'created_at', 'updated_at']
    inlines = [ProductionPartInline, StepLogInline]

    # ── Custom columns ───────────────────────────────────────
    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related(
            'step_logs', 'product_code__steps'
        )

    actions = ['mark_completed', 'mark_on_hold']

    def mark_completed(self, request, queryset):
        """Writes a completed StepLog for every step still missing one, then
        lets recalculate_status derive 'completed' from that — a raw
        queryset.update(status='completed') would leave the job's own
        step_logs looking untouched, so the very next StepLog change
        anywhere on that job (recalculate_status runs on every StepLog
        add/change/delete) would silently revert the status this action
        just set."""
        for job in queryset.prefetch_related('product_code__steps'):
            for part in job.active_parts():   # a split job: every part still being worked on
                done = {step_id for step_id, log in part.latest_logs_by_step().items() if log.status == 'completed'}
                for step in job.product_code.steps.all():
                    if step.id not in done:
                        StepLog.objects.create(
                            job=job, part=part, step=step, status='completed', updated_by=request.user,
                            notes='Marked completed via admin bulk action.',
                        )
            job.recalculate_status()
    mark_completed.short_description = 'Mark selected jobs as completed'

    def mark_on_hold(self, request, queryset):
        """recalculate_status only ever derives on_hold from a 'failed'
        StepLog — writes one against the job's current step (or its first
        step, for a job with no logs yet) so the hold actually sticks
        instead of being overwritten by the next unrelated StepLog change."""
        for job in queryset.prefetch_related('product_code__steps'):
            current_log = job.step_logs.order_by('-timestamp').first()
            steps = list(job.product_code.steps.all())
            target_step = current_log.step if current_log else (steps[0] if steps else None)
            if target_step is None:
                continue
            StepLog.objects.create(
                job=job, part=current_log.part if current_log else None, step=target_step, status='failed',
                updated_by=request.user, notes='Marked on hold via admin bulk action.',
            )
            job.recalculate_status()
    mark_on_hold.short_description = 'Mark selected jobs as on hold'
    def coil_link(self, obj):
        coil = obj.pick.coil
        url = reverse('admin:materials_material_change', args=[coil.pk])
        return format_html('<a href="{}">{}</a>', url, coil.formatted_coil())
    coil_link.short_description = 'Coil'

    def progress_bar(self, obj):
        steps = list(obj.product_code.steps.all())  # uses prefetch
        total_steps = len(steps)
        if total_steps == 0:
            return '—'

        # Group prefetched logs by step, newest first
        logs_by_step = {}
        for log in sorted(obj.step_logs.all(), key=lambda entry: entry.timestamp, reverse=True):
            logs_by_step.setdefault(log.step_id, log)

        completed = 0
        in_progress = 0
        for step in steps:
            latest = logs_by_step.get(step.id)
            if latest:
                if latest.status == 'completed':
                    completed += 1
                elif latest.status == 'in_progress':
                    in_progress += 1

        completed_pct  = int((completed / total_steps) * 100)
        inprogress_pct = int((in_progress / total_steps) * 100)

        return format_html(
            '''
            <div style="width:180px;">
              <div style="
                background:#e5e7eb;
                border-radius:999px;
                height:10px;
                overflow:hidden;
                display:flex;
              ">
                <div style="width:{}%; background:#16a34a; height:100%;"></div>
                <div style="width:{}%; background:#f59e0b; height:100%;"></div>
              </div>
              <div style="font-size:11px; color:#6b7280; margin-top:3px;">
                {}/{} steps done
              </div>
            </div>
            ''',
            completed_pct,
            inprogress_pct,
            completed,
            total_steps,
        )
    progress_bar.short_description = 'Progress'

    def status_badge(self, obj):
        colors = {
            'pending':     ('#fef3c7', '#92400e'),
            'in_progress': ('#dbeafe', '#1e40af'),
            'on_hold':     ('#fee2e2', '#991b1b'),
            'completed':   ('#dcfce7', '#166534'),
        }
        bg, text = colors.get(obj.status, ('#f3f4f6', '#374151'))
        return format_html(
            '<span style="'
            'background:{};color:{};'
            'padding:3px 10px;border-radius:999px;'
            'font-size:12px;font-weight:600;'
            '">{}</span>',
            bg, text,
            obj.get_status_display()
        )
    status_badge.short_description = 'Status'

    # ── Allow status to be changed directly from the detail page ──

    fieldsets = (
        ('Job info', {
            'fields': ('job_no', 'pick', 'order', 'product_code', 'created_at', 'updated_at')
        }),
        ('Status', {
            'fields': ('status', 'progress_bar', 'notes')
        }),
    )


# ── StepLog — standalone so admin can see full history ───────

@admin.register(StepLog)
class StepLogAdmin(admin.ModelAdmin):
    list_display  = ['job', 'part', 'step', 'status_badge', 'updated_by', 'timestamp', 'notes']
    list_filter   = ['status', 'step__product_code', 'updated_by']
    search_fields = ['job__job_no', 'step__name']
    readonly_fields = ['timestamp']

    # Job status is a rollup of its StepLogs' statuses (see
    # ProductionJob.recalculate_status) — the employee portal keeps it in
    # sync on its own, but a StepLog added, changed, or deleted directly
    # here (e.g. marking a step 'failed', which only exists as an admin/API
    # concept — the portal never logs it) needs the same recalculation or
    # the job's status silently goes stale.
    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        obj.job.recalculate_status()

    def delete_model(self, request, obj):
        job = obj.job
        super().delete_model(request, obj)
        job.recalculate_status()

    def delete_queryset(self, request, queryset):
        jobs = {log.job for log in queryset}
        super().delete_queryset(request, queryset)
        for job in jobs:
            job.recalculate_status()

    def status_badge(self, obj):
        colors = {
            'pending':     ('#fef3c7', '#92400e'),
            'in_progress': ('#dbeafe', '#1e40af'),
            'completed':   ('#dcfce7', '#166534'),
            'failed':      ('#fee2e2', '#991b1b'),
        }
        bg, text = colors.get(obj.status, ('#f3f4f6', '#374151'))
        return format_html(
            '<span style="background:{};color:{};padding:3px 10px;'
            'border-radius:999px;font-size:12px;font-weight:600;">{}</span>',
            bg, text, obj.get_status_display()
        )
    status_badge.short_description = 'Status'


class UsedStatusFilter(admin.SimpleListFilter):
    """Filters against the _weight_used annotation MaterialAdmin already adds
    to its queryset — no per-row Python computation, just SQL."""
    title = 'used status'
    parameter_name = 'used_status'

    def lookups(self, request, model_admin):
        return [('used', 'Fully used'), ('unused', 'Has stock remaining')]

    def queryset(self, request, queryset):
        if self.value() == 'used':
            return queryset.filter(quantity__gt=0, _weight_used__gte=F('quantity'))
        if self.value() == 'unused':
            return queryset.filter(
                Q(quantity__isnull=True) | Q(quantity=0) | Q(_weight_used__lt=F('quantity'))
            )
        return queryset


class ArchivedFilter(admin.SimpleListFilter):
    """Archived coils are hidden by default so mistaken entries don't clutter
    the day-to-day list — but nothing is ever lost, just a filter click away."""
    title = 'archived'
    parameter_name = 'archived'

    def lookups(self, request, model_admin):
        return [('yes', 'Archived only'), ('all', 'All (including archived)')]

    def queryset(self, request, queryset):
        if self.value() == 'yes':
            return queryset.filter(archived_at__isnull=False)
        if self.value() == 'all':
            return queryset
        return queryset.filter(archived_at__isnull=True)


@admin.register(Material)
class MaterialAdmin(admin.ModelAdmin):
    list_display = [
        'formatted_coil', 'date', 'grade', 'size',
        'company', 'vendor', 'quantity', 'invoice_weight', 'heat_no', 'lot',
        'picks_count', 'weight_remaining', 'status_badge', 'archived_badge', 'qr_tag',
    ]
    readonly_fields = ['qr_tag']

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        field = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == 'heat_no':   # shown in capitals as it is typed; Material.save() upper-cases it too
            field.widget.attrs.update({'style': 'text-transform: uppercase;', 'autocapitalize': 'characters'})
        return field
    list_filter   = ['grade', 'size', 'company', UsedStatusFilter, ArchivedFilter]
    search_fields = ['coil_no', 'heat_no', 'vendor', 'company', 'lot__gate_entry__vehicle_no']
    ordering = ['-coil_no']
    actions = ['archive_coils', 'unarchive_coils']

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            _weight_used=Coalesce(Sum('order_picks__weight_allocated'), Value(Decimal('0')), output_field=DecimalField())
                         + F('legacy_used_weight'),
        ).select_related('lot__gate_entry').prefetch_related('order_picks')

    def picks_count(self, obj):
        return obj.order_picks.count()
    picks_count.short_description = 'Picks'

    def qr_tag(self, obj):
        """Opens the printable QR tag for this coil (to reprint a lost or missed one)."""
        if not obj.pk:
            return '—'
        return format_html('<a href="{}" target="_blank">🏷 QR tag</a>', reverse('coil_tag', args=[obj.pk]))
    qr_tag.short_description = 'QR tag'

    def weight_remaining(self, obj):
        if not obj.quantity:
            return '—'
        used = float(obj._weight_used or 0)
        remaining = float(obj.quantity) - used
        color = '#dc2626' if remaining <= 0 else '#166534'
        return format_html(
            '<span style="color:{}; font-weight:600;">{} kg</span>',
            color, f'{remaining:.1f}',
        )
    weight_remaining.short_description = 'Remaining'

    def status_badge(self, obj):
        if not obj.quantity:
            return format_html('<span style="color:#aaa;">—</span>')
        used_up = float(obj._weight_used or 0) >= float(obj.quantity)
        bg, text, label = ('#fee2e2', '#991b1b', 'Used') if used_up else ('#dcfce7', '#166534', 'Unused')
        return format_html(
            '<span style="background:{};color:{};padding:2px 10px;'
            'border-radius:999px;font-size:12px;font-weight:600;">{}</span>',
            bg, text, label,
        )
    status_badge.short_description = 'Status'

    def archived_badge(self, obj):
        if not obj.archived_at:
            return ''
        return format_html(
            '<span style="background:#f3f4f6;color:#6b7280;padding:2px 10px;'
            'border-radius:999px;font-size:12px;font-weight:600;">Archived {}</span>',
            obj.archived_at.strftime('%d %b %Y'),
        )
    archived_badge.short_description = 'Archived'

    def archive_coils(self, request, queryset):
        count = queryset.filter(archived_at__isnull=True).update(archived_at=timezone.now())
        self.message_user(request, f"Archived {count} coil(s).")
    archive_coils.short_description = "Archive selected coils"

    def unarchive_coils(self, request, queryset):
        count = queryset.filter(archived_at__isnull=False).update(archived_at=None)
        self.message_user(request, f"Unarchived {count} coil(s).")
    unarchive_coils.short_description = "Unarchive selected coils"


# ── Customer & Order ─────────────────────────────────────────

class OrderInline(admin.TabularInline):
    model = Order
    extra = 0
    readonly_fields = ['created_at']
    fields = ['grade', 'quantity', 'delivery_form', 'frequency', 'delivery_date', 'status', 'created_at']


@admin.register(Customer)
class CustomerAdmin(admin.ModelAdmin):
    list_display  = ['name', 'email', 'phone', 'order_count', 'created_at']
    search_fields = ['name', 'email', 'phone']
    inlines       = [OrderInline]

    def order_count(self, obj):
        return obj.orders.count()
    order_count.short_description = 'Orders'


class QueryItemInline(admin.TabularInline):
    """The products a query asks about — one row each."""
    model = QueryItem
    extra = 0
    fields = ['position', 'product_type', 'product_code', 'grade', 'width', 'thickness', 'quantity', 'delivery_form',
              'drawing', 'drawing_notes', 'technical_requirements', 'end_use']

    class Media:
        js = ('materials/admin_follow_code.js',)


@admin.register(Query)
class QueryAdmin(admin.ModelAdmin):
    inlines = [QueryItemInline]
    list_display  = ['display_name', 'source', 'status', 'product_summary', 'has_drawing', 'created_at']
    list_filter   = ['source', 'status']
    search_fields = ['company_name', 'contact_email', 'contact_phone']
    ordering      = ['-created_at']

    @admin.display(description='Company / Contact')
    def display_name(self, obj):
        return obj.company_name or obj.contact_phone or f"Query #{obj.pk}"

    @admin.display(description='Products')
    def product_summary(self, obj):
        return ' | '.join(item.summary_text() for item in obj.item_list()) or '—'

    @admin.display(description='Drawing', boolean=True)
    def has_drawing(self, obj):
        return any(item.drawing for item in obj.item_list())


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display  = ['order_number', 'customer', 'product_type_label', 'item_code_column', 'grade', 'quantity', 'delivery_form', 'frequency', 'delivery_date', 'status_badge', 'created_at']
    list_filter   = ['status', 'product_code__product_type', 'delivery_form', 'frequency', 'customer']
    search_fields = ['customer__name', 'grade', 'mill_make', 'product_code__item_code']
    ordering      = ['-created_at']
    list_select_related = ['customer', 'product_code__product_type']
    readonly_fields = ['purchase_order_link', 'drawing_link']

    class Media:
        js = ('materials/admin_follow_code.js',)
    fieldsets = (
        ('Order Info', {
            'fields': ('customer', 'product_type', 'product_code', 'status', 'delivery_date', 'frequency', 'notes')
        }),
        ('Material Requirements', {
            'fields': ('grade', 'width', 'thickness', 'mill_make', 'drawing_dimensions', 'drawing_file', 'drawing_link', 'mechanical_properties', 'processes', 'end_usage')
        }),
        ('Tolerances', {
            'fields': (('width_tol_from', 'width_tol_to'), ('thickness_tol_from', 'thickness_tol_to'), 'other_tolerances')
        }),
        ('Quantity & Delivery', {
            'fields': ('quantity', 'delivery_form', 'bar_length', ('length_tol_from', 'length_tol_to'), 'coil_weight')
        }),
        ('Customer Purchase Order', {
            'fields': ('purchase_order_link',)
        }),
    )

    def save_model(self, request, obj, form, change):
        # Type + grade with no code picked: use the catalogue's code; a code always decides the type.
        if obj.product_code_id is None and obj.product_type_id:
            obj.product_code = find_product_code(obj.product_type, obj.grade)
        if obj.product_code_id and obj.product_code.product_type_id:
            obj.product_type = obj.product_code.product_type
        super().save_model(request, obj, form, change)

    def product_type_label(self, obj):
        """The product type (e.g. Flat Bright Bar), taken from the order's product code."""
        return obj.product_type_name() or '—'
    product_type_label.short_description = 'Product type'

    def item_code_column(self, obj):
        return obj.product_code.item_code if obj.product_code_id else '—'
    item_code_column.short_description = 'Product code'
    item_code_column.admin_order_field = 'product_code__item_code'

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'product_code':   # label the dropdown the way the screens say it
            kwargs['label'] = 'Product code'
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def purchase_order_link(self, obj):
        if not obj.purchase_order:
            return 'No PO attached'
        return format_html('<a href="{}" target="_blank">Download PO</a>', obj.purchase_order.url)
    purchase_order_link.short_description = 'Purchase Order'

    def drawing_link(self, obj):
        if not obj.drawing_file:
            return 'No drawing attached'
        return format_html('<a href="{}" target="_blank">Open drawing</a>', obj.drawing_file.url)
    drawing_link.short_description = 'Attached drawing'

    def order_number(self, obj):
        return f'ORD-{obj.order_no:04d}'
    order_number.short_description = 'Order #'

    def status_badge(self, obj):
        colors = {
            'pending':       ('#fef3c7', '#92400e'),
            'confirmed':     ('#dbeafe', '#1e40af'),
            'in_production': ('#d1fae5', '#065f46'),
            'completed':     ('#dcfce7', '#166534'),
            'cancelled':     ('#fee2e2', '#991b1b'),
        }
        bg, text = colors.get(obj.status, ('#f3f4f6', '#374151'))
        return format_html(
            '<span style="background:{};color:{};padding:3px 10px;'
            'border-radius:999px;font-size:12px;font-weight:600;">{}</span>',
            bg, text, obj.get_status_display()
        )
    status_badge.short_description = 'Status'


class QuotationLineItemInline(admin.TabularInline):
    model = QuotationLineItem
    extra = 0
    can_delete = False
    readonly_fields = [
        'order', 'description', 'product_code', 'grade', 'width', 'thickness', 'quantity', 'unit',
        'rate_per_kg', 'discount_pct', 'hsn_sac', 'gst_pct', 'tool_cost', 'moq',
    ]

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Quotation)
class QuotationAdmin(admin.ModelAdmin):
    """Read-only history of what's actually been quoted — a Quotation is
    never edited after creation (once sent), so there's no manual-entry
    screen here. Drafts show up too (status='draft', quotation_no blank)
    but are only really editable through the app's own quotation_form
    (edit mode) / quotation_drafts pages, not here."""
    list_display  = ['formatted_no', 'customer', 'status', 'subtotal', 'total_amount', 'updated_at']
    list_filter   = ['status', 'same_state_as_us', 'created_at']
    search_fields = ['customer__name', 'quotation_no', 'ref_no']
    ordering      = ['-updated_at']
    inlines       = [QuotationLineItemInline]
    readonly_fields = [
        'quotation_no', 'status', 'customer', 'source_query', 'created_at', 'updated_at',
        'ref_no', 'rev_no', 'rev_date', 'sales_person', 'kind_attn', 'subject', 'customer_address',
        'same_state_as_us', 'freight_amount', 'pf_amount',
        'price_basis', 'gst_terms', 'insurance_terms', 'freight_terms',
        'payment_terms', 'delivery_terms', 'validity_terms',
    ]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

@admin.register(AssistantExchange)
class AssistantExchangeAdmin(admin.ModelAdmin):
    """The assistant's log. Read-only: a log that can be edited is not a log."""
    list_display = ['created_at', 'user', 'question', 'input_tokens', 'output_tokens', 'error']
    search_fields = ['question', 'answer']
    list_filter = ['user']

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
